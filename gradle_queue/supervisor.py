"""The process behind one job: waits for its turn, runs the command, pauses it, ends it.

It is detached from the agent that submitted the job and lives exactly as long as the job. It keeps a
lock on the job's `alive` file, so everybody can see whether it still exists.
"""

import os
import re
import signal
import subprocess
import sys
import time
import traceback
from typing import Dict, List, Optional

from . import metrics, procs
from .budget import Run
from .config import Config, ConfigError
from .decide import (
    CANCELLED,
    FAILED,
    PAUSE,
    PAUSED,
    QUEUED,
    RESUME,
    RUNNING,
    START,
    SUCCEEDED,
    Load,
    builds,
    next_action,
    why_waiting,
)
from .store import Store, is_locked, view, write_json

GRACE_SECONDS = 10
# The shell's code for a command that could not be started.
NOT_FOUND = 127

_POLL = 0.2
# Gradle keeps the locks of its shared caches until another build asks for them, and that build gives up
# after a minute without an answer. So a paused build wakes up this often for this long: enough to hand
# over a lock, and about 5% of the CPU it had.
_WAKE_EVERY, _WAKE_SECONDS = 2.0, 0.1
_LOOK_EVERY = 5  # ticks between two looks at the processes of the build

# Options of Gradle that take their value from the next argument.
_WITH_VALUE = {"-b", "-c", "-F", "-g", "-I", "-M", "-p", "-x", "--args", "--build-file", "--configuration",
               "--console", "--exclude-task", "--gradle-user-home", "--include-build", "--init-script", "--max-workers",
               "--priority", "--project-cache-dir", "--project-dir", "--settings-file", "--tests", "--warning-mode"}


def task_name(command: List[str]) -> Optional[str]:
    """The last task on a Gradle command line, without its project path."""
    name, skip = None, False
    for arg in command[1:]:
        if skip:
            skip = False
        elif arg in _WITH_VALUE:
            skip = True
        elif re.fullmatch(r":?[A-Za-z][\w-]*(:[\w-]+)*", arg):
            name = arg.rsplit(":", 1)[-1]
    return name


def job_environment(env: Dict[str, str], token: str, kotlin_dir: str, workers_max: int) -> Dict[str, str]:
    """No Gradle daemon, so the memory comes back when the build ends; a limited number of workers unless
    the caller chose one; a Kotlin daemon that no other directory uses."""
    options = [o for o in env.get("GRADLE_OPTS", "").split() if not o.startswith("-Dorg.gradle.daemon=")]
    options.append("-Dorg.gradle.daemon=false")
    if not any(o.startswith("-Dorg.gradle.workers.max=") for o in options):
        options.append(f"-Dorg.gradle.workers.max={workers_max}")
    # GRADLE_QUEUE is the same for every job on purpose: Gradle's configuration cache depends on it.
    return {**env, "GRADLE_OPTS": " ".join(options), "GRADLE_QUEUE": "1", "GRADLE_QUEUE_KOTLIN_DIR": kotlin_dir,
            procs.TOKEN_ENV: token}


class Supervisor:
    def __init__(self, store: Store, id: int):
        self.store = store
        self.id = id
        self.config: Config = store.config()
        self.tick = min(1.0, self.config.settle_seconds / 4)
        self.job = store.load(id)
        self.token = self.job["token"]
        self.child: Optional[subprocess.Popen] = None
        self.stop_reason = ""  # why the job is to be cancelled
        self.known: List[procs.Proc] = []
        self.ran = 0.0  # seconds, without pauses
        self.log_at = 0
        # For the budget: how long all allowed builds ran side by side, and the load of that time.
        self.full_budget, self.full_seconds, self.full_load = 0, 0.0, 0.0

    def main(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, self._on_signal)
        self.job["supervisor"] = os.getpid()
        self.store.save(self.job)
        try:
            if self._wait_for_turn():
                self._run()
            else:
                self._finish(CANCELLED, self.stop_reason, None)
        except Exception:
            traceback.print_exc()
            self._finish(FAILED, "the queue itself failed, see supervisor.log of the job", None)

    def _on_signal(self, sig: int, frame: object) -> None:
        self.stop_reason = self.stop_reason or "the queue process of the job was told to stop"

    def _asked_to_stop(self) -> bool:
        if not self.stop_reason:
            if os.path.exists(self.store.path(self.id, "cancel")):
                self.stop_reason = "cancelled"
            elif self.job["attached"] and not is_locked(self.store.path(self.id, "client")):
                self.stop_reason = "the command that waited for the job is gone"
        return bool(self.stop_reason)

    def _wait_for_turn(self) -> bool:
        while not self._asked_to_stop():
            if self._decide() == START:
                return True
            self._sleep(self.tick)
        return False

    def _sleep(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end and not self._asked_to_stop() and (self.child is None or self.child.poll() is None):
            time.sleep(_POLL)

    # Decisions

    def _decide(self) -> Optional[str]:
        """Ask what the queue does next. When that is about this job, write it down and return it."""
        try:
            self.config = self.store.config()
        except ConfigError as e:
            print(f"keeping the previous configuration: {e}", file=sys.stderr, flush=True)
        with self.store.lock():
            self.store.reap(self.config)
            load = self.store.measure(self.config, every=self.tick / 2)
            jobs = [view(r) for r in self.store.active()]
            limits = self.store.limits(self.config)
            action = next_action(jobs, load, limits)
            verb = action[0] if action and action[1] == self.id else None
            if verb is None:
                if self.job["state"] == QUEUED:
                    self._save(waiting=why_waiting(view(self.job), jobs, load, limits))
                elif self.job["state"] == RUNNING:
                    self._note_load(len(builds(jobs, RUNNING)), load)
                return None
            if verb == START:
                self._save(state=RUNNING, started=time.time(), waiting="")
            elif verb == PAUSE:
                self._save(state=PAUSED, pauses=self.job["pauses"] + 1,
                           waiting=f"paused: the computer is at {load.peak if load else 0:.0f}%")
            elif verb == RESUME:
                self._save(state=RUNNING, waiting="")
            self.store.event()
            return verb

    def _save(self, **changes: object) -> None:
        if any(self.job[k] != v for k, v in changes.items()):
            self.job.update(changes)
            self.store.save(self.job)

    def _note_load(self, running: int, load: Optional[Load]) -> None:
        budget = self.store.current_budget(self.config)["budget"]
        if budget != self.full_budget:
            self.full_budget, self.full_seconds, self.full_load = budget, 0.0, 0.0
        if running == budget and load and not self.job["serving"]:
            self.full_seconds += self.tick
            self.full_load += self.tick * load.peak

    # The build

    def _run(self) -> None:
        kotlin_dir = os.path.join(self.store.state, "kotlin", re.sub(r"\W+", "-", self.job["dir"]).strip("-")[-100:])
        os.makedirs(kotlin_dir, mode=0o700, exist_ok=True)
        env = job_environment(dict(os.environ), self.token, kotlin_dir, self.config.workers_max)
        try:
            with open(self.store.path(self.id, "output.log"), "ab") as log:
                self.child = subprocess.Popen(self.job["command"], cwd=self.job["cwd"], env=env, stdin=subprocess.DEVNULL,
                                              stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as e:
            self._finish(FAILED, f"could not start {self.job['command'][0]}: {e.strerror}", NOT_FOUND)
            return
        limit = self.job["limit_minutes"]
        if limit is None:
            limit = None if self.job["service"] else self.config.job_minutes
        task = task_name(self.job["command"])
        ticks, last, woke = 0, metrics.clock(), 0.0
        while self.child.poll() is None and not self._asked_to_stop():
            if ticks % _LOOK_EVERY == 0 and self.job["state"] == RUNNING:
                self._look()
            verb = self._decide()
            if verb == PAUSE:
                self._pause()
                woke = last
            elif verb == RESUME:
                self._remember(procs.resume(self.token, self.known, self.config.keep_processes))
            if self.job["service"] and not self.job["serving"] and self._task_started(task):
                self._save(serving=True)
            self._sleep(self.tick)
            ticks, now = ticks + 1, metrics.clock()
            if self.job["state"] == PAUSED and now - woke >= _WAKE_EVERY:
                procs.send(self.known, signal.SIGCONT)
                time.sleep(_WAKE_SECONDS)
                self._pause()
                woke = now
            if self.job["state"] == RUNNING:
                self.ran += now - last
            last = now
            if limit is not None and self.ran > limit * 60 and self.child.poll() is None:
                self._finish(FAILED, f"stopped at its time limit of {limit:g} minutes", None)
                return
        code = self.child.poll()
        if code is None:
            self._finish(CANCELLED, self.stop_reason, None)
        elif code == 0:
            self._finish(SUCCEEDED, "", 0)
        elif code < 0:
            self._finish(FAILED, f"ended by signal {-code}", 128 - code)
        else:
            self._finish(FAILED, f"exit code {code}", code)

    def _pause(self) -> None:
        self._remember(procs.pause(self.token, self.known, self.config.keep_processes))

    def _look(self) -> None:
        self._remember(procs.members(self.token, self.known, self.config.keep_processes))

    def _remember(self, found: List[procs.Proc]) -> None:
        """Written down, so that whoever closes the job after a crash finds the orphans too."""
        if {(p.pid, p.start) for p in found} != {(p.pid, p.start) for p in self.known}:
            write_json(self.store.path(self.id, "procs.json"), procs.to_json(found))
        self.known = found

    def _task_started(self, task: Optional[str]) -> bool:
        """The task of a service prints its header, or a continuous build starts to wait for changes."""
        with open(self.store.path(self.id, "output.log"), "rb") as f:
            f.seek(self.log_at)
            text = f.read()
        self.log_at += text.rfind(b"\n") + 1
        header = rb"|^> Task (?:\S*:)?" + re.escape(task.encode()) + rb"\s*$" if task else b""
        return re.search(rb"^Waiting for changes to input files" + header, text, re.M) is not None

    def _finish(self, state: str, reason: str, exit_code: Optional[int]) -> None:
        if self.child is not None:
            left = procs.stop(self.token, self.known, self.config.keep_processes, GRACE_SECONDS)
            if left:
                print("could not stop", left, file=sys.stderr, flush=True)
            self.child.wait()
        with self.store.lock():
            if self.job["started"] and not self.job["service"]:
                load = self.full_load / self.full_seconds if self.full_seconds else 0.0
                self.store.record_run(self.config, Run(load, self.full_seconds, self.job["pauses"] > 0))
            self.store.close(self.job, state, reason, exit_code)

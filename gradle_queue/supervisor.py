"""The process behind one job: waits for its turn, runs the command, pauses it, ends it.

It is detached from the agent that submitted the job and lives exactly as long as the job. It keeps a
lock on the job's `alive` file, so everybody can see whether it still exists.
"""

import contextlib
import hashlib
import os
import re
import signal
import subprocess
import sys
import time
import traceback
from typing import Callable, Dict, List, Optional

from . import jvms, metrics, procs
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
from .store import Record, Store, is_locked, view, write_json

GRACE_SECONDS = 10
# The shell's code for a command that could not be started.
NOT_FOUND = 127
# The code of timeout(1), for a build that hangs.
HUNG = 124

_POLL = 0.2
# Gradle keeps the locks of its shared caches until another build asks for them, and that build gives up
# after a minute without an answer. So a paused build wakes up this often for this long: enough to hand
# over a lock, and about 5% of the CPU it had.
_WAKE_EVERY, _WAKE_SECONDS = 2.0, 0.1
_LOOK_EVERY = 5  # ticks between two looks at the processes of the build

# A service that never says it is up (`--quiet`, a script) is taken for up after this long. Builds that
# take longer than this are rare, and a directory that stays taken for good is worse.
_SERVICE_BUILD_SECONDS = float(os.environ.get("GRADLE_QUEUE_TEST_SERVICE_SECONDS", 15 * 60))
_CLOSE_ATTEMPTS = 60

# Options of Gradle that take their value from the next argument.
_WITH_VALUE = {"-b", "-c", "-D", "-F", "-g", "-I", "-M", "-P", "-p", "-x", "--args", "--build-file", "--configuration",
               "--console", "--dependency-verification", "--exclude-task", "--gradle-user-home", "--include-build",
               "--init-script", "--max-workers", "--priority", "--project-cache-dir", "--project-dir", "--project-prop",
               "--settings-file", "--system-prop", "--tests", "--warning-mode", "--write-verification-metadata"}
# Long options that take none.
_FLAGS = {"--build-cache", "--configuration-cache", "--configure-on-demand", "--continue", "--continuous", "--daemon",
          "--debug", "--debug-jvm", "--dry-run", "--export-keys", "--foreground", "--full-stacktrace", "--info",
          "--offline", "--parallel", "--problems-report", "--profile", "--quiet", "--refresh-dependencies",
          "--refresh-keys", "--rerun", "--rerun-tasks", "--scan", "--stacktrace", "--warn", "--watch-fs", "--write-locks"}


def _takes_value(arg: str) -> Optional[bool]:
    """Is the next argument the value of this one? None: an option of a task, so nobody knows."""
    if arg in _WITH_VALUE:
        return True
    if not arg.startswith("--") or "=" in arg or arg in _FLAGS or arg.startswith("--no-"):
        return False
    return None


def _task_names(command: List[str]) -> List[str]:
    """The last task on a Gradle command line, without its project path. A word that may be the value of
    an option comes with the task before it."""
    names: List[str] = []
    value: Optional[bool] = False
    for arg in command[1:]:
        if value is not True and re.fullmatch(r":?[A-Za-z][\w-]*(:[\w-]+)*", arg):
            name = arg.rsplit(":", 1)[-1]
            names = [name] if value is False else [*names, name]
            value = False
        else:
            value = False if value is True else _takes_value(arg)
    return names


def serving_pattern(command: List[str]) -> bytes:
    """What a service prints when it is up: the header of its last task, or that a continuous build waits
    for changes. Gradle takes `hR` for `hotRun`, and prints the whole name."""
    headers = ("".join(re.escape(hump) + "[a-z0-9]*" for hump in re.findall(r"[A-Z]?[^A-Z]+|[A-Z]", name))
               for name in _task_names(command))
    return "|".join([r"^Waiting for changes to input files", *(rf"^> Task (?:\S*:)?{h}\s*$" for h in headers)]).encode()


def silent_minutes(job: Record, config: Config) -> float:
    """How long the job may print nothing. 0: for ever."""
    own = job.get("silent_minutes")
    return config.silent_minutes if own is None else own


def kotlin_dir_name(dir: str) -> str:
    """Readable, and different for every directory."""
    return re.sub(r"\W+", "-", dir).strip("-")[-80:] + "-" + hashlib.sha256(os.fsencode(dir)).hexdigest()[:10]


def job_environment(env: Dict[str, str], token: str, kotlin_dir: str, workers_max: int) -> Dict[str, str]:
    """No Gradle daemon, so the memory comes back when the build ends; a limited number of workers unless
    the caller chose one; a Kotlin daemon that no other directory uses."""
    options = [o for o in env.get("GRADLE_OPTS", "").split() if not o.startswith("-Dorg.gradle.daemon=")]
    options.append("-Dorg.gradle.daemon=false")
    if not any(o.startswith("-Dorg.gradle.workers.max=") for o in options):
        options.append(f"-Dorg.gradle.workers.max={workers_max}")
    # GRADLE_QUEUE is the same for every job on purpose: Gradle's configuration cache depends on it.
    env = {k: v for k, v in env.items() if k != procs.SUPERVISOR_ENV}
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
        self.group = 0  # the process group of the command
        self.asleep = False  # its processes are stopped, or some of them
        self.trouble = ""
        self.ran = 0.0  # seconds, without pauses
        self.log_at = 0
        self.log_size = 0
        self.silent = 0.0  # seconds since the output last grew, without pauses
        self.builds = not self.job["service"]  # its output tells that it is still building
        # For the budget: how long all allowed builds ran side by side, and the load of that time.
        self.full_budget, self.full_seconds, self.full_load = 0, 0.0, 0.0

    def main(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, self._on_signal)
        # Whoever ran gradleq may ignore or block these; the exit code of the build depends on the first.
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        signal.pthread_sigmask(signal.SIG_SETMASK, ())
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
            if self._guarded(self._decide) == START:
                return True
            self._sleep(self.tick)
        return False

    def _sleep(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end and not self._asked_to_stop() and (self.child is None or self.child.poll() is None):
            time.sleep(_POLL)

    def _guarded(self, step: Callable[[], Optional[str]]) -> Optional[str]:
        """A full disk or a computer without a free process must not end a build: the next tick tries again."""
        try:
            return step()
        except Exception:
            self._complain(traceback.format_exc())
            return None

    def _complain(self, text: str) -> None:
        if text != self.trouble:
            self.trouble = text
            with contextlib.suppress(OSError):
                print(text, file=sys.stderr, flush=True)

    # Decisions

    def _decide(self) -> Optional[str]:
        """Ask what the queue does next. When that is about this job, write it down and return it."""
        try:
            self.config = self.store.config()
        except ConfigError as e:
            self._complain(f"keeping the previous configuration: {e}")
        with self.store.lock():
            self.store.reap(self.config)
            load = self.store.measure(self.config, every=self.tick / 2)
            jobs = [view(r) for r in self.store.active()]
            limits = self.store.limits(self.config)
            held = self.store.held_dirs(jobs)
            action = next_action(jobs, load, limits, held)
            verb = action[0] if action and action[1] == self.id else None
            if verb is None:
                if self.job["state"] == QUEUED:
                    self._save(waiting=why_waiting(view(self.job), jobs, load, limits, held))
                elif self.job["state"] == RUNNING:
                    self._note_load(len(builds(jobs, RUNNING)), load)
                return None
            if verb == START:
                self._save(state=RUNNING, started=time.time(), waiting="")
            elif verb == PAUSE:
                self._save(state=PAUSED, pauses=self.job["pauses"] + 1,
                           waiting=f"paused: the computer is at {load.peak if load else 0:.0f}%")
                self.asleep = True
                self._put_to_sleep()
            elif verb == RESUME:
                self._save(state=RUNNING, waiting="")
            self.store.event()
            return verb

    def _save(self, **changes: object) -> None:
        new = {**self.job, **changes}
        if new != self.job:
            self.store.save(new)
            self.job = new

    def _note_load(self, running: int, load: Optional[Load]) -> None:
        budget = self.store.current_budget(self.config)["budget"]
        if budget != self.full_budget:
            self.full_budget, self.full_seconds, self.full_load = budget, 0.0, 0.0
        if running == budget and load and not self.job["serving"]:
            self.full_seconds += self.tick
            self.full_load += self.tick * load.peak

    # The build

    def _run(self) -> None:
        kotlin_dir = os.path.join(self.store.state, "kotlin", kotlin_dir_name(self.job["dir"]))
        os.makedirs(kotlin_dir, mode=0o700, exist_ok=True)
        env = job_environment(dict(os.environ), self.token, kotlin_dir, self.config.workers_max)
        try:
            with open(self.store.path(self.id, "output.log"), "ab") as log:
                self.child = subprocess.Popen(self.job["command"], cwd=self.job["cwd"], env=env, stdin=subprocess.DEVNULL,
                                              stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as e:
            self._finish(FAILED, f"could not start {self.job['command'][0]}: {e.strerror}", NOT_FOUND)
            return
        self.group = self.child.pid
        self._guarded(self._look)  # at once: a crash from here on must not lose the build
        limit = self.job["limit_minutes"]
        if limit is None:
            limit = None if self.job["service"] else self.config.job_minutes
        ticks, last, woke = 0, metrics.clock(), 0.0
        while self.child.poll() is None and not self._asked_to_stop():
            if ticks % _LOOK_EVERY == 0 and not self.asleep:
                self._guarded(self._look)
            was = self.job["state"]
            self._guarded(self._decide)
            if self.job["state"] == PAUSED and was != PAUSED:
                woke = last
            if self.asleep and self.job["state"] == RUNNING:
                self._guarded(self._wake_up)
            if self.job["service"] and not self.job["serving"]:
                self._guarded(self._note_serving)
            self._sleep(self.tick)
            ticks, now = ticks + 1, metrics.clock()
            if self.job["state"] == PAUSED and now - woke >= _WAKE_EVERY:
                woke = now
                self._guarded(self._wake_for_a_moment)
            if self.job["state"] == RUNNING:
                self.ran += now - last
                self.silent += now - last
            last = now
            if self._has_printed():
                self.silent = 0.0
            if limit is not None and self.ran > limit * 60 and self.child.poll() is None:
                self._finish(FAILED, f"stopped at its time limit of {limit:g} minutes", None)
                return
            hung = self._hung()
            if hung and self.child.poll() is None:
                self._guarded(self._dump)
                # It may have been cancelled in the meantime, or have succeeded after all.
                if self.child.poll() != 0 and not self._asked_to_stop():
                    self._finish(FAILED, hung, HUNG)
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

    def _has_printed(self) -> bool:
        """Since the last call. When nobody can tell, yes: it must not end a build."""
        try:
            size = os.path.getsize(self.store.path(self.id, "output.log"))
        except OSError:
            return True
        grown, self.log_size = size != self.log_size, size
        return grown

    def _hung(self) -> str:
        """Why the build counts as hung; empty when it does not."""
        limit = silent_minutes(self.job, self.config)
        watched = self.builds and not self.job["serving"] and self.job["state"] == RUNNING and not self.asleep
        return f"no output for {limit:g} minutes" if watched and 0 < limit * 60 < self.silent else ""

    def _dump(self) -> None:
        """Leave in the output what its JVMs are doing."""
        def stop() -> bool:
            return self.child is None or self.child.poll() is not None or self._asked_to_stop()

        self._look()
        with open(self.store.path(self.id, "output.log"), "ab") as log:
            log.write(f"\ngradleq: {self._hung()}, so the build counts as hung and is stopped. When it is quiet on "
                      "purpose: --silent-minutes MINUTES, 0 for no limit\n".encode())
            log.flush()
            jvms.dump(self.known, log, stop)

    def _put_to_sleep(self) -> None:
        """Only with the lock held: a process of the build may be a gradleq that holds it itself, and a
        stopped process never gives it back."""
        self._remember(procs.pause(self.token, self.known, self.config.keep_processes, self.group))

    def _wake_for_a_moment(self) -> None:
        procs.send(self.known, signal.SIGCONT)
        time.sleep(_WAKE_SECONDS)
        with self.store.lock():
            self._put_to_sleep()

    def _wake_up(self) -> None:
        self._remember(procs.resume(self.token, self.known, self.config.keep_processes, self.group))
        self.asleep = False

    def _look(self) -> None:
        self._remember(procs.members(self.token, self.known, self.config.keep_processes, self.group))

    def _remember(self, found: List[procs.Proc]) -> None:
        """Written down, so that whoever closes the job after a crash finds the orphans too."""
        if {(p.pid, p.start) for p in found} != {(p.pid, p.start) for p in self.known}:
            write_json(self.store.path(self.id, "procs.json"), procs.to_json(found))
        self.known = found

    def _note_serving(self) -> None:
        with open(self.store.path(self.id, "output.log"), "rb") as f:
            f.seek(self.log_at)
            text = f.read()
        self.log_at += text.rfind(b"\n") + 1
        # Without the headers of Gradle's tasks, or without a task to look for, nobody can tell a service that
        # hangs from one that is up and has nothing to say.
        if _task_names(self.job["command"]) and re.search(rb"^> Task ", text, re.M):
            self.builds = True
        if self.ran > _SERVICE_BUILD_SECONDS or re.search(serving_pattern(self.job["command"]), text, re.M):
            self._save(serving=True)

    def _finish(self, state: str, reason: str, exit_code: Optional[int]) -> None:
        def close() -> str:
            self._close(state, reason, exit_code)
            return "closed"

        for _ in range(_CLOSE_ATTEMPTS):
            if self._guarded(close):
                return
            time.sleep(1)
        # The next one who looks at the queue closes the job. Its processes end now.
        if self.child is not None and self.child.poll() is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self.group, signal.SIGKILL)

    def _close(self, state: str, reason: str, exit_code: Optional[int]) -> None:
        if self.child is not None:
            left = procs.stop(self.token, self.known, self.config.keep_processes, GRACE_SECONDS, self.group)
            if left:
                reason = f"{reason}; could not stop {', '.join(f'{p.name} ({p.pid})' for p in left)}".lstrip("; ")
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.child.wait(timeout=5)
            self.group = 0
        with self.store.lock():
            self.store.close(self.job, state, reason, exit_code)
            if self.job["started"] and not self.job["service"]:
                load = self.full_load / self.full_seconds if self.full_seconds else 0.0
                try:
                    self.store.record_run(self.config, Run(load, self.full_seconds, self.job["pauses"] > 0))
                except OSError as e:
                    self._complain(f"this run does not count for the budget: {e}")

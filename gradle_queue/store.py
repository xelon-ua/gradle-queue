"""The files of the queue, and the locks that hold it together.

    config.json            limits of this computer
    state/lock             the global lock: whoever changes or decides anything holds it, briefly
    state/load.json        recent readings, and when the last event (start, end, pause, resume) was
    state/budget.json      how many builds may run side by side, and why
    state/active/<id>      an empty file per unfinished job
    state/dirs/<hash>      locked while a job builds in a directory that is not its own
    state/jobs/<id>/       job.json, output.log, supervisor.log, procs.json,
                           alive (locked by the supervisor), client (locked by an attached `run`),
                           cancel (its presence asks the supervisor to stop)

Locks are flock(2) locks: the kernel drops them when their holder dies, however it dies. A holder that is
stopped keeps them, so a build is paused only by whoever holds the global lock: it may be using gradleq.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import random
import shutil
import signal
import sys
import time
from typing import Any, Dict, FrozenSet, Iterator, List, Optional

from . import budget, metrics, procs
from .config import Config, ConfigError
from .decide import FAILED, FINISHED, QUEUED, Job, Limits, Load

Record = Dict[str, Any]

BATTERY_SECONDS = 30


class NoSuchJob(Exception):
    pass


def default_home() -> str:
    return os.environ.get("GRADLEQ_HOME") or os.path.expanduser("~/.gradle-queue")


def take_lock(path: str) -> Optional[int]:
    """Lock a file for as long as the returned descriptor, or a copy of it, is open. None: taken."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def is_locked(path: str) -> bool:
    try:
        fd = os.open(path, os.O_RDWR)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


class Store:
    def __init__(self, home: Optional[str] = None):
        self.home = os.path.abspath(home or default_home())
        self.state = os.path.join(self.home, "state")
        for d in (self.home, self.state, *(os.path.join(self.state, n) for n in ("active", "jobs", "dirs"))):
            os.makedirs(d, mode=0o700, exist_ok=True)
        self._boot: Optional[str] = None
        self._config: Optional[Config] = None

    # Files

    def config(self) -> Config:
        self._config = Config.load(os.path.join(self.home, "config.json"))
        return self._config

    def last_config(self) -> Optional[Config]:
        """While somebody is editing the file: what it said before. None: this process never read it."""
        try:
            return self.config()
        except ConfigError:
            return self._config

    def path(self, id: int, name: str = "") -> str:
        return os.path.join(self.state, "jobs", f"{id:06d}", name)

    def _state_path(self, name: str) -> str:
        return os.path.join(self.state, name)

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        fd = os.open(self._state_path("lock"), os.O_RDWR | os.O_CREAT, 0o600)
        # Ctrl-Z has to wait: a stopped holder would hold up everybody.
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTSTP})
        try:
            # Asked for again and again rather than waited for: a waiter that is stopped inside flock(2)
            # could be handed the lock.
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(random.uniform(0.002, 0.012))
            yield
        finally:
            os.close(fd)
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)

    # Directories

    def _dir_path(self, dir: str) -> str:
        return os.path.join(self._state_path("dirs"), hashlib.sha256(os.fsencode(dir)).hexdigest()[:32])

    def hold_dir(self, dir: str) -> Optional[int]:
        """Lock a directory for a build inside another job; None when somebody builds there. Call with the
        lock held."""
        if any(r["dir"] == dir and r["state"] != QUEUED and not r["serving"] for r in self.active()):
            return None
        return take_lock(self._dir_path(dir))

    def held_dirs(self, jobs: List[Job]) -> FrozenSet[str]:
        """The directories queued jobs wait for that are locked like this."""
        return frozenset(j.dir for j in jobs if j.state == QUEUED and is_locked(self._dir_path(j.dir)))

    # Jobs

    def create(self, record: Record) -> int:
        """Give a new job its number and its directory. Call with the lock held."""
        path = self._state_path("next-id")
        try:
            with open(path) as f:
                id = int(f.read())
        except (FileNotFoundError, ValueError):
            # A lost counter must not hand out a number twice.
            id = max([0, *(int(n) for n in os.listdir(self._state_path("jobs")) if n.isdigit())]) + 1
        with open(path, "w") as f:
            f.write(str(id + 1))
        os.mkdir(self.path(id), 0o700)
        record["id"] = id
        return id

    def activate(self, record: Record) -> None:
        self.save(record)
        with open(os.path.join(self._state_path("active"), str(record["id"])), "w"):
            pass

    def save(self, record: Record) -> None:
        write_json(self.path(record["id"], "job.json"), record)

    def load(self, id: int) -> Record:
        record = read_json(self.path(id, "job.json"))
        if record is None:
            raise NoSuchJob(f"there is no job {id}")
        return record

    def active(self) -> List[Record]:
        ids = sorted(int(n) for n in os.listdir(self._state_path("active")) if n.isdigit())
        records = (read_json(self.path(i, "job.json")) for i in ids)
        return [r for r in records if r and r["state"] not in FINISHED]

    def finished(self, limit: int) -> List[Record]:
        """The last finished jobs, newest first."""
        found: List[Record] = []
        for name in sorted((n for n in os.listdir(self._state_path("jobs")) if n.isdigit()), reverse=True):
            record = read_json(self.path(int(name), "job.json"))
            if record and record["state"] in FINISHED:
                found.append(record)
                if len(found) == limit:
                    break
        return found

    def close(self, record: Record, state: str, reason: str, exit_code: Optional[int]) -> None:
        """The job is over. Call with the lock held, when none of its processes is left."""
        record.update(state=state, reason=reason, exit_code=exit_code, finished=time.time(), waiting="")
        self.save(record)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(os.path.join(self._state_path("active"), str(record["id"])))
        if record["started"]:
            self.event()

    def prune(self, keep_days: float) -> None:
        """Forget jobs that ended long ago. Call with the lock held."""
        for name in os.listdir(self._state_path("jobs")):
            record = read_json(self.path(int(name), "job.json")) if name.isdigit() else None
            if record and record["state"] in FINISHED and record["finished"] < time.time() - keep_days * 86400:
                shutil.rmtree(self.path(int(name)), ignore_errors=True)

    def reap(self, config: Config) -> None:
        """Close the jobs whose supervisor is gone, after a crash or a reboot. Call with the lock held."""
        for record in self.active():
            if is_locked(self.path(record["id"], "alive")):
                continue
            procs.stop(record["token"], self.known(record["id"]), config.keep_processes, grace=0)
            was = record["state"]
            self.close(record, FAILED, f"its queue process died while the job was {was} (a crash or a reboot)", None)

    def known(self, id: int) -> List[procs.Proc]:
        return procs.from_json(read_json(self.path(id, "procs.json")))

    # Load

    def boot(self) -> str:
        if self._boot is None:
            self._boot = metrics.boot_id()
        return self._boot

    def _load_data(self) -> Dict[str, Any]:
        data = read_json(self._state_path("load.json"))
        return data if isinstance(data, dict) and data.get("boot") == self.boot() else {}

    def event(self) -> None:
        """Something changed what the computer does: what was measured before no longer counts."""
        try:
            data = self._load_data()
            write_json(self._state_path("load.json"), {**data, "boot": self.boot(), "items": data.get("items", []),
                                                       "event": metrics.clock()})
        except OSError as e:  # a full disk must not keep a job from being closed
            print(f"could not write down that the load has changed: {e}", file=sys.stderr, flush=True)

    def measure(self, config: Config, every: float) -> Optional[Load]:
        """Take a reading unless there is a fresh one, and average since the last event. Call with the
        lock held."""
        now = metrics.clock()
        data = self._load_data()
        readings = metrics.Readings.from_json(data, self.boot(), now)
        event = data.get("event", 0.0)
        event = event if event <= now else 0.0
        last = readings.items[-1] if readings.items else None
        if last is None or last.t < event or now - last.t >= every:
            readings.add(metrics.read_fake(config.fake_load, last, now) if config.fake_load else metrics.read(),
                         keep=config.settle_seconds * 2 + 10)
            at, battery = data.get("battery", [None, False])
            if config.fake_load:
                at, battery = now, metrics.fake_battery(config.fake_load)
            elif at is None or not 0 <= now - at < BATTERY_SECONDS:
                at, battery = now, metrics.on_battery()
            write_json(self._state_path("load.json"), {**readings.to_json(), "event": event, "battery": [at, battery]})
        return readings.window(metrics.clock(), event, config.settle_seconds)

    def readings(self) -> metrics.Readings:
        return metrics.Readings.from_json(self._load_data(), self.boot(), metrics.clock())

    def load_now(self, config: Config) -> Optional[Load]:
        """The load the queue decides by, from the readings that are there. None: nobody takes any."""
        return self.readings().window(metrics.clock(), self._load_data().get("event", 0.0), config.settle_seconds)

    def on_battery(self) -> bool:
        return bool(self._load_data().get("battery", [0, False])[1])

    # Budget

    def current_budget(self, config: Config) -> Dict[str, Any]:
        state = read_json(self._state_path("budget.json"))
        if not isinstance(state, dict) or not isinstance(state.get("budget"), int):
            return budget.fresh(config)
        return {**state, "budget": max(config.budget_min, min(state["budget"], config.budget_max))}

    def record_run(self, config: Config, run: budget.Run) -> None:
        """Call with the lock held."""
        write_json(self._state_path("budget.json"), budget.record(self.current_budget(config), run, config))

    def limits(self, config: Config, on_battery: Optional[bool] = None) -> Limits:
        most = self.current_budget(config)["budget"]
        if self.on_battery() if on_battery is None else on_battery:
            most = min(most, config.battery_max_running)
        return Limits(config.start_percent, config.pause_percent, most, config.settle_seconds)


def view(record: Record) -> Job:
    return Job(id=record["id"], dir=record["dir"], state=record["state"], started=record["started"] or 0.0,
               service=record["service"], serving=record["serving"])


def public(record: Record) -> Record:
    return {k: v for k, v in record.items() if k != "token"}


def new_record(command: List[str], cwd: str, dir: str, service: bool, attached: bool, limit_minutes: Optional[float],
               owner: str, token: str, silent_minutes: Optional[float] = None) -> Record:
    return {"id": 0, "state": QUEUED, "command": command, "cwd": cwd, "dir": dir, "service": service, "serving": False,
            "attached": attached, "limit_minutes": limit_minutes, "silent_minutes": silent_minutes,
            "owner": owner, "token": token, "created": time.time(), "started": None, "finished": None,
            "waiting": "", "reason": "", "exit_code": None, "pauses": 0, "supervisor": None}


def write_json(path: str, data: Any) -> None:
    """Readers see the old file or the new one, never half of it."""
    new = f"{path}.{os.getpid()}.new"
    fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(new, path)


def read_json(path: str) -> Any:
    """None when the file is missing or was torn by a power cut."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return None

"""The processes of a job: finding all of them, pausing, resuming and stopping them.

A Gradle build is a client, a build JVM, a Kotlin daemon, test workers and whatever its tasks start,
in several process groups. A process belongs to a job when the job's token is in its environment, when
it descends from such a process, or when it shares a process group with one. The environment alone is
not enough: macOS hides that of system programs, and a task may start a program with an empty one.
"""

import contextlib
import ctypes
import os
import signal
import struct
import subprocess
import sys
import time
from typing import Dict, Iterable, List, NamedTuple, Optional, Set, Tuple

from . import metrics

TOKEN_ENV = "GRADLE_QUEUE_JOB"
# In the environment of a supervisor, with the token of its job.
SUPERVISOR_ENV = "GRADLE_QUEUE_SUPERVISOR"

_KILL_SECONDS = 5


class Proc(NamedTuple):
    pid: int
    ppid: int
    pgid: int
    uid: int
    stat: str
    # With the pid this names one process: a pid is used again, a pid with its start time is not.
    start: str
    name: str

    @property
    def stopped(self) -> bool:
        return self.stat.startswith("T")


def table() -> Dict[int, Proc]:
    """Every living process, by pid."""
    for delay in (0.1, 0.2, 0.4, 0.8):
        try:
            return _read_table()
        except (OSError, subprocess.SubprocessError):  # "no more processes" of an overloaded computer
            time.sleep(delay)
    return _read_table()


def _read_table() -> Dict[int, Proc]:
    return _read_ps() if metrics.MACOS else _read_proc()


def _read_proc() -> Dict[int, Proc]:
    procs = {}
    boot = metrics.boot_id()
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", encoding="utf-8", errors="replace") as f:
                # pid (name) state ppid pgrp ... starttime; the name may hold spaces and brackets.
                head, tail = f.read().rsplit(")", 1)
            with open(f"/proc/{name}/status", encoding="utf-8", errors="replace") as f:
                uid = next(int(line.split()[2]) for line in f if line.startswith("Uid:"))
        except (OSError, ValueError, StopIteration):  # it has just ended
            continue
        v = tail.split()
        if v[0] not in "ZX":
            procs[int(name)] = Proc(int(name), int(v[1]), int(v[2]), uid, v[0], f"{v[19]} {boot}", head.split("(", 1)[1])
    return procs


def _read_ps() -> Dict[int, Proc]:
    out = subprocess.run(["/bin/ps", "-axo", "pid=,ppid=,pgid=,uid=,stat=,lstart=,comm="], stdout=subprocess.PIPE,
                         env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"}, check=True).stdout
    procs = {}
    for line in out.decode(errors="replace").splitlines():
        f = line.split(None, 10)
        if len(f) < 11 or f[4].startswith("Z"):
            continue
        p = Proc(int(f[0]), int(f[1]), int(f[2]), int(f[3]), f[4], " ".join(f[5:10]), os.path.basename(f[10].strip()))
        procs[p.pid] = p
    return procs


if sys.platform == "darwin":
    _libc = ctypes.CDLL(None, use_errno=True)
    _buffer = ctypes.create_string_buffer(1 << 20)  # KERN_ARGMAX

    def _started_with(pid: int) -> Tuple[List[bytes], List[bytes]]:
        """The arguments and the environment."""
        mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
        size = ctypes.c_size_t(len(_buffer))
        if _libc.sysctl(mib, 3, _buffer, ctypes.byref(size), None, 0) != 0 or size.value < 4:
            return [], []
        # argc, the path of the program, padding, the arguments, the environment.
        raw = ctypes.string_at(_buffer, size.value)
        argc = struct.unpack_from("i", raw)[0]
        end = raw.find(b"\0", 4)
        strings = raw[end:].lstrip(b"\0").split(b"\0") if end > 0 else []
        return strings[:argc], strings[argc:]

    def environment(pid: int) -> List[bytes]:
        """The environment a process was started with; empty when it cannot be read."""
        return _started_with(pid)[1]

    def arguments(pid: int) -> List[str]:
        """The command line of a process; empty when it cannot be read."""
        return [os.fsdecode(a) for a in _started_with(pid)[0]]

    def program(pid: int) -> str:
        """The file a process runs; empty when it cannot be told."""
        path = ctypes.create_string_buffer(4096)  # PROC_PIDPATHINFO_MAXSIZE
        return os.fsdecode(path.value) if _libc.proc_pidpath(pid, path, len(path)) > 0 else ""
else:
    def environment(pid: int) -> List[bytes]:
        """The environment a process was started with; empty when it cannot be read."""
        try:
            with open(f"/proc/{pid}/environ", "rb") as f:
                return f.read().split(b"\0")
        except OSError:
            return []

    def arguments(pid: int) -> List[str]:
        """The command line of a process; empty when it cannot be read."""
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                return [os.fsdecode(a) for a in f.read().split(b"\0")[:-1]]
        except OSError:
            return []

    def program(pid: int) -> str:
        """The file a process runs; empty when it cannot be told."""
        try:
            return os.readlink(f"/proc/{pid}/exe")
        except OSError:
            return ""


def members(token: str, known: Iterable[Proc], keep: Iterable[str], group: int = 0) -> List[Proc]:
    """The living processes of a job. `known` are processes seen before: one of them may have lost its
    parent since. `group` is the process group of the job's command, for whoever can be sure that it is
    still the same one. Left out are programs named in `keep`, the supervisors of other jobs, and
    whatever those started."""
    procs = {pid: p for pid, p in table().items() if p.uid == os.getuid() and pid != os.getpid()}
    mine, supervisor = f"{TOKEN_ENV}={token}".encode(), f"{SUPERVISOR_ENV}=".encode()
    # Linux cuts the name of a process after 15 characters.
    names = {name if metrics.MACOS else name[:15] for name in keep}
    found, apart = set(), {p.pid for p in procs.values() if p.name in names}
    for pid in procs:
        for entry in environment(pid):
            if entry == mine:
                found.add(pid)
            elif entry.startswith(supervisor) and entry != supervisor + token.encode():
                apart.add(pid)
    _spread(procs, apart)
    found |= {k.pid for k in known if k.pid in procs and procs[k.pid].start == k.start}
    found |= {p.pid for p in procs.values() if group and p.pgid == group}
    found -= apart
    others = {pid: p for pid, p in procs.items() if pid not in apart}
    _spread(others, found, groups=True, but=os.getpgrp())
    return [procs[pid] for pid in sorted(found)]


def _spread(procs: Dict[int, Proc], found: Set[int], groups: bool = False, but: int = 0) -> None:
    """Add the descendants of what was found, and with `groups` whoever shares a process group with it."""
    while True:
        shared = {procs[pid].pgid for pid in found} - {but} if groups else set()
        more = {p.pid for p in procs.values() if p.pid not in found and (p.ppid in found or p.pgid in shared)}
        if not more:
            return
        found |= more


def send(processes: Iterable[Proc], sig: int) -> None:
    for p in processes:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(p.pid, sig)


def pause(token: str, known: Iterable[Proc], keep: Iterable[str], group: int = 0) -> List[Proc]:
    """Stop every process. One may have been started between the look and the signal: look again."""
    known = list(known)
    for _ in range(10):
        found = members(token, known, keep, group)
        awake = [p for p in found if not p.stopped]
        if not awake:
            break
        send(awake, signal.SIGSTOP)
        time.sleep(0.02)
    return found


def resume(token: str, known: Iterable[Proc], keep: Iterable[str], group: int = 0) -> List[Proc]:
    found = members(token, known, keep, group)
    send(found, signal.SIGCONT)
    return found


def stop(token: str, known: Iterable[Proc], keep: Iterable[str], grace: float, group: int = 0) -> List[Proc]:
    """End every process: ask, wait up to `grace` seconds, then kill. Returns what is still alive."""
    seen = {(p.pid, p.start): p for p in known}

    def look() -> List[Proc]:
        nonlocal group
        found = members(token, seen.values(), keep, group)
        if all(p.pgid != group for p in found):
            group = 0  # it is empty, so its number may be used again
        seen.update({(p.pid, p.start): p for p in found})
        return found

    left = look()
    if grace > 0:
        send(left, signal.SIGTERM)
        send(left, signal.SIGCONT)  # a stopped process gets no SIGTERM
        end = time.monotonic() + grace
        while left and time.monotonic() < end:
            time.sleep(0.1)
            left = look()
    end = time.monotonic() + _KILL_SECONDS
    while left and time.monotonic() < end:
        send(left, signal.SIGKILL)
        time.sleep(0.05)
        left = look()
    return left


def to_json(processes: Iterable[Proc]) -> List[list]:
    return [list(p) for p in processes]


def from_json(data: Optional[Iterable[list]]) -> List[Proc]:
    return [Proc(*p) for p in data or []]

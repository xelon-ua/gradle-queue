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
from typing import Dict, Iterable, List, NamedTuple, Optional

TOKEN_ENV = "GRADLE_QUEUE_JOB"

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

    def environment(pid: int) -> List[bytes]:
        """The environment a process was started with; empty when it cannot be read."""
        mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
        size = ctypes.c_size_t(len(_buffer))
        if _libc.sysctl(mib, 3, _buffer, ctypes.byref(size), None, 0) != 0 or size.value < 4:
            return []
        # argc, the path of the program, padding, the arguments, the environment.
        raw = ctypes.string_at(_buffer, size.value)
        argc = struct.unpack_from("i", raw)[0]
        end = raw.find(b"\0", 4)
        return raw[end:].lstrip(b"\0").split(b"\0")[argc:] if end > 0 else []
else:
    def environment(pid: int) -> List[bytes]:
        """The environment a process was started with; empty when it cannot be read."""
        try:
            with open(f"/proc/{pid}/environ", "rb") as f:
                return f.read().split(b"\0")
        except OSError:
            return []


def members(token: str, known: Iterable[Proc], keep: Iterable[str]) -> List[Proc]:
    """The living processes of a job. `known` are processes seen before: one of them may have lost its
    parent since. Programs named in `keep`, and what they started, are left out."""
    procs = table()
    mine, me = os.getuid(), procs.get(os.getpid())
    keep = set(keep)
    marker = f"{TOKEN_ENV}={token}".encode()
    found = {p.pid for p in procs.values() if p.uid == mine and p.name not in keep and marker in environment(p.pid)}
    found |= {k.pid for k in known if k.pid in procs and procs[k.pid].start == k.start}
    while True:
        groups = {procs[pid].pgid for pid in found} - {me.pgid if me else 0}
        more = {p.pid for p in procs.values() if p.pid not in found and p.name not in keep and p.uid == mine
                and (p.ppid in found or p.pgid in groups)}
        if not more:
            break
        found |= more
    kept = {p.pid for p in procs.values() if p.name in keep}
    while True:
        more = {p.pid for p in procs.values() if p.ppid in kept and p.pid not in kept}
        if not more:
            break
        kept |= more
    return [procs[pid] for pid in sorted(found - kept - {os.getpid()})]


def send(processes: Iterable[Proc], sig: int) -> None:
    for p in processes:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(p.pid, sig)


def pause(token: str, known: Iterable[Proc], keep: Iterable[str]) -> List[Proc]:
    """Stop every process. One may have been started between the look and the signal: look again."""
    known = list(known)
    for _ in range(10):
        found = members(token, known, keep)
        awake = [p for p in found if not p.stopped]
        if not awake:
            break
        send(awake, signal.SIGSTOP)
        time.sleep(0.02)
    return found


def resume(token: str, known: Iterable[Proc], keep: Iterable[str]) -> List[Proc]:
    found = members(token, known, keep)
    send(found, signal.SIGCONT)
    return found


def stop(token: str, known: Iterable[Proc], keep: Iterable[str], grace: float) -> List[Proc]:
    """End every process: ask, wait up to `grace` seconds, then kill. Returns what is still alive."""
    seen = {(p.pid, p.start): p for p in known}

    def look() -> List[Proc]:
        found = members(token, seen.values(), keep)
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

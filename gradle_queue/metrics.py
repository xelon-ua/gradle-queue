"""Readings of this computer: CPU counters, memory, battery, boot id, and averages over them."""

import ctypes
import os
import re
import subprocess
import sys
import time
from typing import Any, List, NamedTuple, Optional

from .decide import Load

MACOS = sys.platform == "darwin"

# A window whose last reading is older than this says nothing about now.
STALE_SECONDS = 5


class Reading(NamedTuple):
    t: float
    # Counters since boot; only differences mean something.
    busy: float
    idle: float
    # Percent.
    mem: float


def clock() -> float:
    """Seconds since boot that the computer was awake. The same for every process."""
    if sys.platform == "darwin":
        return time.clock_gettime(time.CLOCK_UPTIME_RAW)
    return time.clock_gettime(time.CLOCK_MONOTONIC)


class Readings:
    def __init__(self, boot: str, items: List[Reading]):
        self.boot = boot
        self.items = items

    @classmethod
    def from_json(cls, data: Any, boot: str, now: float) -> "Readings":
        """Counters and the clock start again at boot, so readings of another boot are worthless."""
        if not isinstance(data, dict) or data.get("boot") != boot:
            return cls(boot, [])
        return cls(boot, [r for r in (Reading(*i) for i in data["items"]) if r.t <= now])

    def to_json(self) -> Any:
        return {"boot": self.boot, "items": [list(r) for r in self.items]}

    def add(self, reading: Reading, keep: float) -> None:
        self.items = [r for r in self.items if r.t >= reading.t - keep] + [reading]

    def window(self, now: float, since: float, seconds: float) -> Optional[Load]:
        """The average of the last `seconds`, of less when `since` was less long ago."""
        items = [r for r in self.items if r.t >= since]
        if not items or now - items[-1].t > STALE_SECONDS:
            return None
        # Start at the last reading that makes the window long enough, else at the first one. Counted from
        # the newest reading, not from now: whoever uses a reading of somebody else would otherwise get a
        # window that is always a little too short.
        items = items[max((i for i, r in enumerate(items) if r.t <= items[-1].t - seconds), default=0):]
        if len(items) < 2:
            return None
        first, last = items[0], items[-1]
        cpu = between(first, last)
        if cpu is None:
            return None
        return Load(cpu=cpu, mem=sum(r.mem for r in items) / len(items), span=last.t - first.t)


def between(first: Reading, last: Reading) -> Optional[float]:
    """CPU use between two readings, in percent."""
    busy, idle = _delta(first.busy, last.busy), _delta(first.idle, last.idle)
    return 100.0 * busy / (busy + idle) if busy + idle > 0 else None


def _delta(a: float, b: float) -> float:
    """The growth of a counter. Those of macOS wrap at 32 bits; iowait of Linux may go back a little."""
    if b >= a:
        return b - a
    wrapped = b - a + 2**32
    return wrapped if wrapped < 2**31 else 0.0


# macOS

_libc = ctypes.CDLL(None, use_errno=True)
_host = None

_CPU_LOAD_INFO, _VM_INFO64 = 3, 4


class _VmStatistics64(ctypes.Structure):
    # <mach/vm_statistics.h>, up to the last field that is read.
    _fields_ = (
        [(n, ctypes.c_uint32) for n in ("free", "active", "inactive", "wire")]
        + [(n, ctypes.c_uint64) for n in ("zero_fill", "reactivations", "pageins", "pageouts", "faults",
                                          "cow_faults", "lookups", "hits", "purges")]
        + [(n, ctypes.c_uint32) for n in ("purgeable", "speculative")]
        + [(n, ctypes.c_uint64) for n in ("decompressions", "compressions", "swapins", "swapouts")]
        + [(n, ctypes.c_uint32) for n in ("compressor", "throttled", "external", "internal")]
        + [("total_uncompressed", ctypes.c_uint64)]
        + [("later_additions", ctypes.c_uint32 * 64)]
    )


def _host_port() -> int:
    global _host
    if _host is None:
        _libc.mach_host_self.restype = ctypes.c_uint
        _host = _libc.mach_host_self()
    return _host


def _read_macos(now: float) -> Reading:
    ticks, count = (ctypes.c_uint32 * 4)(), ctypes.c_uint(4)
    if _libc.host_statistics(_host_port(), _CPU_LOAD_INFO, ticks, ctypes.byref(count)) != 0:
        raise OSError("host_statistics(HOST_CPU_LOAD_INFO) failed")
    user, system, idle, nice = ticks
    vm = _VmStatistics64()
    count = ctypes.c_uint(ctypes.sizeof(vm) // 4)
    if _libc.host_statistics64(_host_port(), _VM_INFO64, ctypes.byref(vm), ctypes.byref(count)) != 0:
        raise OSError("host_statistics64(HOST_VM_INFO64) failed")
    # "Memory Used" of Activity Monitor: app memory, wired and compressed.
    used = vm.internal - vm.purgeable + vm.wire + vm.compressor
    return Reading(now, user + system + nice, idle, 100.0 * used / os.sysconf("SC_PHYS_PAGES"))


# Linux

def _read_linux(now: float) -> Reading:
    with open("/proc/stat") as f:
        ticks = [int(v) for v in f.readline().split()[1:9]]  # user nice system idle iowait irq softirq steal
    idle = ticks[3] + ticks[4]
    with open("/proc/meminfo") as f:
        mem = {k: int(v.split()[0]) for k, v in (line.split(":") for line in f)}
    return Reading(now, sum(ticks) - idle, idle, 100.0 * (mem["MemTotal"] - mem["MemAvailable"]) / mem["MemTotal"])


def read() -> Reading:
    return _read_macos(clock()) if MACOS else _read_linux(clock())


def boot_id() -> str:
    if MACOS:
        value, size = ctypes.create_string_buffer(64), ctypes.c_size_t(64)
        if _libc.sysctlbyname(b"kern.bootsessionuuid", value, ctypes.byref(size), None, 0) != 0:
            raise OSError("sysctl kern.bootsessionuuid failed")
        return value.value.decode()
    with open("/proc/sys/kernel/random/boot_id") as f:
        return f.read().strip()


def on_battery() -> bool:
    if MACOS:
        try:
            out = subprocess.run(["/usr/bin/pmset", "-g", "batt"], stdout=subprocess.PIPE, text=True).stdout
        except OSError:  # no more processes: ask again later
            return False
        return "'Battery Power'" in out
    base = "/sys/class/power_supply"
    states = []
    for name in os.listdir(base) if os.path.isdir(base) else []:
        try:
            with open(os.path.join(base, name, "type")) as f:
                if f.read().strip() != "Mains":
                    continue
            with open(os.path.join(base, name, "online")) as f:
                states.append(f.read().strip())
        except OSError:
            continue
    return bool(states) and "1" not in states


# Tests: a file with "<cpu> <memory> [battery]".

def read_fake(path: str, previous: Optional[Reading], now: float) -> Reading:
    with open(path) as f:
        cpu, mem = (float(v) for v in re.findall(r"[\d.]+", f.read())[:2])
    if previous is None:
        return Reading(now, 0.0, 0.0, mem)
    span = now - previous.t
    return Reading(now, previous.busy + cpu * span, previous.idle + (100 - cpu) * span, mem)


def fake_battery(path: str) -> bool:
    with open(path) as f:
        return "battery" in f.read()

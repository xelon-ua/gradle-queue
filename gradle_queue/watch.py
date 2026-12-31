"""What `gradleq watch` prints: the whole queue as one JSON object, again and again, for a user interface.

It reads the files of the queue and writes none of them. It does not take the global lock either, so the
queue works the same whether anybody watches or not. What a supervisor would measure or clean up is only
worked out here: readings of its own while no job is there to take them, and jobs that lost their
supervisor.
"""

import contextlib
import time
from typing import Any, Dict, List, Optional

from . import metrics
from .config import Config, ConfigError
from .decide import FINISHED, Load
from .store import BATTERY_SECONDS, NoSuchJob, Record, Store, is_locked, public

# Goes up when a field changes its meaning or goes away, not when one is added.
VERSION = 1

_FINISHED_JOBS = 20


class Watcher:
    def __init__(self, store: Store, every: float):
        self.store = store
        self.every = every
        self.config: Config = store.config()
        self.own: Optional[metrics.Readings] = None
        self.battery_at, self.battery = float("-inf"), False

    def snapshot(self) -> Dict[str, Any]:
        store, config = self.store, self._read_config()
        first = self.own is None
        queue = store.readings()
        own = self.own = self.own or metrics.Readings(store.boot(), [])
        last = own.items[-1] if own.items else None
        now = metrics.clock()
        own.add(metrics.read_fake(config.fake_load, last, now) if config.fake_load else metrics.read(),
                keep=max(config.settle_seconds, 3 * self.every))
        load = store.load_now(config) or own.window(metrics.clock(), 0.0, config.settle_seconds)
        on_battery = self._on_battery(config, now)
        jobs = self._active()
        # One that has ended since then is still among them, and comes as finished with the next look.
        ids = {r["id"] for r in jobs}
        return {"version": VERSION, "time": time.time(), "load": _load(load),
                "readings": _shares(queue.items if first else own.items[-2:]),
                "budget": store.current_budget(config), "limits": store.limits(config, on_battery)._asdict(),
                "on_battery": on_battery, "jobs": jobs,
                "finished": [self._job(r) for r in store.finished(_FINISHED_JOBS) if r["id"] not in ids]}

    def _read_config(self) -> Config:
        """While somebody is editing the file: what it said before."""
        with contextlib.suppress(ConfigError):
            self.config = self.store.config()
        return self.config

    def _on_battery(self, config: Config, now: float) -> bool:
        if config.fake_load:
            return metrics.fake_battery(config.fake_load)
        if now - self.battery_at >= BATTERY_SECONDS:
            self.battery_at, self.battery = now, metrics.on_battery()
        return self.battery

    def _active(self) -> List[Record]:
        found = []
        for record in self.store.active():
            lost = not is_locked(self.store.path(record["id"], "alive"))
            if lost:
                # Or it has ended since it was read.
                try:
                    record = self.store.load(record["id"])
                except NoSuchJob:
                    continue
                if record["state"] in FINISHED:
                    continue
            found.append({**self._job(record), "lost": lost})
        return found

    def _job(self, record: Record) -> Record:
        return {**public(record), "output": self.store.path(record["id"], "output.log")}


def _load(load: Optional[Load]) -> Optional[Dict[str, float]]:
    return {"cpu": round(load.cpu, 1), "mem": round(load.mem, 1)} if load else None


def _shares(items: List[metrics.Reading]) -> List[List[float]]:
    """[time, cpu, memory] of every reading after the first: CPU is known only between two."""
    shift = time.time() - metrics.clock()
    found = []
    for before, after in zip(items, items[1:]):
        load = metrics.between(before, after)
        if load is not None:
            found.append([round(after.t + shift, 1), round(load, 1), round(after.mem, 1)])
    return found

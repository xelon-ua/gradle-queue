"""The limits of this computer: config.json over defaults worked out from its cores and memory."""

import json
import os
import re
from typing import List, NamedTuple, Optional


class ConfigError(Exception):
    pass


class Config(NamedTuple):
    # A build starts while the load is at or below start_percent. Above pause_percent the build that
    # started last is paused, unless it is the only one.
    start_percent: int
    pause_percent: int
    # How long the load is averaged, and how long a new build has to show its weight.
    settle_seconds: int
    # How many builds may run side by side: learned, between min and max. min = max pins it.
    budget_initial: int
    budget_min: int
    budget_max: int
    # The cap while the computer runs on battery.
    battery_max_running: int
    # org.gradle.workers.max of every queued build that does not set it itself.
    workers_max: int
    # A build that runs longer is stopped. Services have no limit.
    job_minutes: int
    # A build that prints nothing for this long counts as hung and is stopped. 0: never.
    silent_minutes: int
    keep_days: int
    # A process with one of these variables was started by an agent.
    agent_env: List[str]
    # Programs shared by the whole computer: never paused and never killed with a build.
    keep_processes: List[str]
    # Tests only: a file with "<cpu> <memory> [battery]" that replaces the real readings.
    fake_load: Optional[str]

    @classmethod
    def defaults(cls, cores: int, ram_gb: int) -> "Config":
        budget_max = max(1, min(ram_gb // 10, cores // 3))
        return cls(
            start_percent=70,
            pause_percent=90,
            settle_seconds=20,
            budget_initial=min(2, budget_max),
            budget_min=1,
            budget_max=budget_max,
            battery_max_running=1,
            workers_max=max(1, round(cores * 0.6)),
            job_minutes=120,
            silent_minutes=10,
            keep_days=7,
            agent_env=["CLAUDECODE", "AGENTSROOM_AGENT_ID", "CODEX_THREAD_ID", "GEMINI_CLI", "CURSOR_AGENT"],
            keep_processes=["adb"],
            fake_load=None,
        )

    @classmethod
    def load(cls, path: str, cores: Optional[int] = None, ram_gb: Optional[int] = None) -> "Config":
        if cores is None:
            cores = os.cpu_count() or 1
        if ram_gb is None:
            ram_gb = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // 2**30
        config = cls.defaults(cores, ram_gb)
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return config
        except ValueError as e:
            raise ConfigError(f"{path} is not valid JSON: {e}") from None
        if not isinstance(data, dict):
            raise ConfigError(f"{path} must hold a JSON object")
        for key, value in data.items():
            _check(path, key, value)
        config = config._replace(**data)
        if "budget_initial" not in data:
            low, high = config.budget_min, config.budget_max
            config = config._replace(budget_initial=max(low, min(config.budget_initial, high)))
        _check_order(path, config)
        return config


_LISTS = ("agent_env", "keep_processes")


def _check(path: str, key: str, value: object) -> None:
    if key not in Config._fields:
        raise ConfigError(f"{path}: unknown setting {key} (known: {', '.join(Config._fields)})")
    if key == "fake_load":
        ok, want = value is None or isinstance(value, str), "a path or null"
    elif key in _LISTS:
        # agent_env ends up inside a Groovy script, so only plain names get through.
        ok = isinstance(value, list) and all(isinstance(v, str) and re.fullmatch(r"[\w.+-]+", v) for v in value)
        want = "a list of plain names"
    else:
        least = 0 if key == "silent_minutes" else 1
        ok, want = type(value) is int and value >= least, f"a whole number of at least {least}"
    if not ok:
        raise ConfigError(f"{path}: {key} must be {want}, got {json.dumps(value)}")


def _check_order(path: str, c: Config) -> None:
    if not c.start_percent < c.pause_percent <= 100:
        raise ConfigError(f"{path}: pause_percent ({c.pause_percent}) must be above start_percent "
                          f"({c.start_percent}) and at most 100")
    if not c.budget_min <= c.budget_initial <= c.budget_max:
        raise ConfigError(f"{path}: budget_min ({c.budget_min}) <= budget_initial ({c.budget_initial}) "
                          f"<= budget_max ({c.budget_max}) does not hold")

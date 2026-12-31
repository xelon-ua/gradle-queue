"""The gradleq command."""

import argparse
import contextlib
import fcntl
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import time
from typing import Any, Dict, List, NoReturn, Optional

from . import __version__, install, procs
from .config import Config, ConfigError
from .decide import CANCELLED, FAILED, FINISHED, RUNNING, SUCCEEDED, Load, builds
from .store import NoSuchJob, Record, Store, default_home, new_record, public, take_lock, view
from .supervisor import GRACE_SECONDS, Supervisor, silent_minutes
from .watch import Watcher

USAGE, STILL_RUNNING, INTERRUPTED = 2, 75, 130

_REMIND_SECONDS = 300

HELP = """\
One queue per computer for Gradle builds.

  gradleq run -- ./gradlew test          wait for a turn, stream the output, exit with Gradle's code
  gradleq submit -- ./gradlew build      the same in the background: prints the number of the job
  gradleq submit --service -- ./gradlew :app:run
                                         a task that never ends by itself: a server, hot reload
  gradleq status [JOB]                   the load, the budget, the jobs and what they wait for
  gradleq log JOB [-f]                   the output
  gradleq wait JOB [--timeout SECONDS]   exit with the job's code, or 75 when it still runs
  gradleq cancel JOB...                  a queued job or a running one, with all its processes
  gradleq watch [--every SECONDS]        all of it as a line of JSON every 2 seconds, for a user interface
  gradleq setup [--agents] [--check]     install the command, the guard and the agents' instructions

One build runs per directory, a git worktree being a directory of its own. When the command that waits
in `run` is killed, its job is cancelled; use `submit` for a build that should outlive it.
"""


def main(argv: Optional[List[str]] = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return args.do(args)
    except (ConfigError, NoSuchJob, install.SetupError) as e:
        return _error(str(e))
    except KeyboardInterrupt:
        return INTERRUPTED
    except BrokenPipeError:
        # `gradleq status | head`
        os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
        return 0


def _error(message: str) -> int:
    print(f"gradleq: {message}", file=sys.stderr)
    return USAGE


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gradleq", description=HELP, formatter_class=argparse.RawDescriptionHelpFormatter,
                                     usage="gradleq COMMAND ...", add_help=True)
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name: str, do: Any, help: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help)
        p.set_defaults(do=do)
        return p

    for name, do, help in (("run", _run, "queue a command, wait for it, stream its output"),
                           ("submit", _submit, "queue a command in the background")):
        p = command(name, do, help)
        p.add_argument("--service", action="store_true", help="a task that never ends by itself; its directory is free "
                                                              "again once the task has started")
        p.add_argument("--limit", type=float, metavar="MINUTES", help="stop the build after this long, pauses not counted")
        p.add_argument("--silent-minutes", type=float, metavar="MINUTES",
                       help="stop the build as hung after this long without output, pauses not counted; 0: never")
        p.add_argument("-C", dest="cwd", default=".", metavar="DIR", help="run in this directory")
        p.add_argument("argv", nargs=argparse.REMAINDER, metavar="-- COMMAND", help="the command to run")
    p = command("status", _status, "what runs, what waits, and why")
    p.add_argument("job", nargs="?", type=int)
    p.add_argument("--all", action="store_true", help="with the last 20 finished jobs")
    p.add_argument("--json", action="store_true")
    p = command("watch", _watch, "the whole queue as a line of JSON, again and again; changes nothing")
    p.add_argument("--every", type=float, default=2.0, metavar="SECONDS", help="between two lines (default: 2)")
    p = command("log", _log, "the output of a job")
    p.add_argument("job", type=int)
    p.add_argument("-f", "--follow", action="store_true", help="until the job ends")
    p = command("wait", _wait, "wait for a job and exit with its code")
    p.add_argument("job", type=int)
    p.add_argument("--timeout", type=float, metavar="SECONDS")
    p = command("cancel", _cancel, "end a job and all its processes")
    p.add_argument("jobs", nargs="+", type=int, metavar="job")
    p = command("setup", _setup, "install for this user, or --remove")
    p.add_argument("--agents", action="store_true", help="also tell the agents that are installed: a block in "
                                                         "~/.claude/CLAUDE.md, ~/.codex/AGENTS.md, ~/.gemini/GEMINI.md")
    p.add_argument("--bin-dir", default="~/.local/bin", metavar="DIR", help="where the command goes (default: ~/.local/bin)")
    p.add_argument("--check", action="store_true", help="only tell what would change")
    p.add_argument("--remove", action="store_true", help="take everything back; jobs and settings stay")
    p = sub.add_parser("_supervise")
    p.set_defaults(do=_supervise)
    p.add_argument("job", type=int)
    return parser


# Submitting

def project_dir(cwd: str, command: List[str]) -> str:
    """What "one build per directory" is about: the nearest directory with a gradlew, from the project
    directory given to Gradle or from the working directory up."""
    start = cwd
    for i, arg in enumerate(command):
        value = None
        if arg in ("-p", "--project-dir") and i + 1 < len(command):
            value = command[i + 1]
        elif arg.startswith("--project-dir="):
            value = arg.split("=", 1)[1]
        if value and os.path.isdir(os.path.join(cwd, value)):
            start = os.path.join(cwd, value)
    start = _true_case(os.path.realpath(start))
    for marker in ("gradlew", "settings.gradle.kts", "settings.gradle"):
        d = start
        while True:
            if os.path.isfile(os.path.join(d, marker)):
                return d
            if d == os.path.dirname(d):
                break
            d = os.path.dirname(d)
    return start


def _true_case(path: str) -> str:
    """macOS opens Shop as shop too, and that must not make it two directories."""
    if sys.platform == "darwin":
        with contextlib.suppress(OSError):
            fd = os.open(path, os.O_RDONLY)
            try:
                return os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0])
            finally:
                os.close(fd)
    return path


def caller_environment() -> Dict[str, str]:
    """The environment gradleq was called with. /usr/bin/python3 of macOS is a stub that adds the paths of
    the macOS SDK to it, and a build for iOS would trip over them."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GRADLE_QUEUE") or k.startswith("GRADLE_QUEUE_TEST_")}
    if sys.platform == "darwin":
        sdk = env.get("SDKROOT", "")
        for name, added in (("SDKROOT", sdk.endswith("/SDKs/MacOSX.sdk")),
                            ("CPATH", env.get("CPATH") == "/usr/local/include"),
                            ("LIBRARY_PATH", env.get("LIBRARY_PATH") == "/usr/local/lib"),
                            ("MANPATH", bool(sdk) and env.get("MANPATH", "").startswith(sdk + "/"))):
            if added:
                env.pop(name, None)
    return env


class Submitted:
    def __init__(self, id: int, client: Optional[int]):
        self.id = id
        self.client = client  # keeps the job's `client` file locked while this process lives


def submit(store: Store, config: Config, args: argparse.Namespace, attached: bool) -> Submitted:
    env = caller_environment()
    record = new_record(args.argv, args.cwd, project_dir(args.cwd, args.argv), args.service, attached, args.limit,
                        env.get("AGENTSROOM_AGENT_ID", ""), secrets.token_hex(16), args.silent_minutes)
    env[procs.SUPERVISOR_ENV] = record["token"]
    with store.lock():
        store.prune(config.keep_days)
        id = store.create(record)
        # The supervisor is born with its lock held, so nobody can take it for dead before it is up.
        alive = take_lock(store.path(id, "alive"))
        client = take_lock(store.path(id, "client")) if attached else None
        assert alive is not None
        try:
            with open(store.path(id, "supervisor.log"), "ab") as log:
                open(store.path(id, "output.log"), "ab").close()
                store.activate(record)
                subprocess.Popen([sys.executable, os.path.realpath(sys.argv[0]), "_supervise", str(id)], cwd="/", env=env,
                                 stdin=subprocess.DEVNULL, stdout=log, stderr=log, pass_fds=(alive,),
                                 start_new_session=True)
        finally:
            os.close(alive)
    return Submitted(id, client)


def _check_command(args: argparse.Namespace) -> Optional[str]:
    if args.argv[:1] == ["--"]:
        args.argv = args.argv[1:]
    if not args.argv:
        return "what should run? gradleq run -- ./gradlew test"
    if not os.path.isdir(args.cwd):
        return f"there is no directory {args.cwd}"
    if args.limit is not None and args.limit <= 0:
        return "--limit must be above 0"
    if args.silent_minutes is not None and args.silent_minutes < 0:
        return "--silent-minutes must be at least 0"
    args.cwd = os.path.abspath(args.cwd)
    return None


def _submit(args: argparse.Namespace) -> int:
    problem = _check_command(args)
    if problem:
        return _error(problem)
    store = Store()
    print(submit(store, store.config(), args, attached=False).id)
    return 0


def _run(args: argparse.Namespace) -> int:
    problem = _check_command(args)
    if problem:
        return _error(problem)
    store = Store()
    config = store.config()
    token = os.environ.get(procs.TOKEN_ENV)
    outer = next((r for r in store.active() if r["token"] == token), None) if token else None
    if outer:
        return _run_inside(store, config, outer, args)
    job = submit(store, config, args, attached=True)

    def interrupted(sig: int, frame: object) -> NoReturn:
        raise KeyboardInterrupt

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, interrupted)
    try:
        record = follow(store, job.id, tell=True)
    except KeyboardInterrupt:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)
        cancel(store, [job.id])
        return INTERRUPTED
    if record["state"] != SUCCEEDED:
        _say(f"job {job.id} {record['state']}: {record['reason']}")
    return exit_code(record)


def _run_inside(store: Store, config: Config, outer: Record, args: argparse.Namespace) -> int:
    """A `gradleq run` inside a job is part of that job: waiting for a turn, or for the job's own
    directory, would never end. Another directory has to be free, and is taken until the command ends."""
    dir = project_dir(args.cwd, args.argv)
    # Said again and again: this waiting is part of the output of the job, and silence would pass for a hang.
    every, said_at = min(_REMIND_SECONDS, silent_minutes(outer, config) * 60 / 3 or _REMIND_SECONDS), None
    while dir != outer["dir"]:
        with store.lock():
            fd = store.hold_dir(dir)
        if fd is not None:
            os.set_inheritable(fd, True)  # the lock lives as long as the command
            break
        if said_at is None or time.monotonic() - said_at >= every:
            _say(f"another build is running in {dir}, waiting for it")
            said_at = time.monotonic()
        time.sleep(0.5)
    env = {**caller_environment(), **{k: v for k, v in os.environ.items() if k.startswith("GRADLE_QUEUE")}}
    os.chdir(args.cwd)
    try:
        os.execvpe(args.argv[0], args.argv, env)
    except OSError as e:
        print(f"gradleq: could not start {args.argv[0]}: {e.strerror}", file=sys.stderr)
        return 127


def _say(text: str) -> None:
    print(f"gradleq: {text}", file=sys.stderr, flush=True)


def _supervise(args: argparse.Namespace) -> int:
    Supervisor(Store(), args.job).main()
    return 0


# Following

def exit_code(record: Record) -> int:
    if record["state"] == CANCELLED:
        return INTERRUPTED
    return 1 if record["exit_code"] is None else record["exit_code"]


def follow(store: Store, id: int, tell: bool) -> Record:
    """Copy the output to stdout until the job ends. `tell`: say on stderr what it waits for."""
    said, said_at, reaped, writing = "", 0.0, time.monotonic(), True
    with open(store.path(id, "output.log"), "rb") as log:
        while True:
            record = store.load(id)  # before the output: what was printed last is not missed
            while writing:
                chunk = log.read(1 << 16)
                if not chunk:
                    break
                try:
                    sys.stdout.buffer.write(chunk)
                    sys.stdout.buffer.flush()
                except BrokenPipeError:
                    # `| head`: like Gradle itself, the build goes on without a reader.
                    writing = False
                    os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
            if record["state"] in FINISHED:
                return record
            now = time.monotonic()
            # The reader is an agent that pays for every line: a new percentage is no news. A line now and
            # then tells that this is not a hang.
            reason = re.sub(r"\d+", "", record["waiting"])
            if tell and reason and (reason != said or now - said_at > _REMIND_SECONDS):
                said, said_at = reason, now
                _say(f"job {id}: {record['waiting']}")
            elif tell and said and not record["waiting"]:
                _say(f"job {id} is running")
                said = ""
            if now - reaped > 3:
                reaped = now
                _reap(store)
            time.sleep(0.5)


def _reap(store: Store) -> None:
    """Whatever goes wrong here must not end the wait: the caller may be a `run`, and its build with it."""
    try:
        config = store.last_config()
        if config:
            with store.lock():
                store.reap(config)
    except (OSError, subprocess.SubprocessError) as e:
        _say(f"could not look for dead jobs: {e}")


def _log(args: argparse.Namespace) -> int:
    store = Store()
    store.load(args.job)
    if args.follow:
        follow(store, args.job, tell=False)
        return 0
    with open(store.path(args.job, "output.log"), "rb") as f:
        while True:
            chunk = f.read(1 << 16)
            if not chunk:
                return 0
            sys.stdout.buffer.write(chunk)


def _wait(args: argparse.Namespace) -> int:
    store = Store()
    end = None if args.timeout is None else time.monotonic() + args.timeout
    while True:
        _reap(store)
        for _ in range(15):
            record = store.load(args.job)
            if record["state"] in FINISHED:
                print(f"job {args.job} {record['state']}" + (f": {record['reason']}" if record["reason"] else ""))
                return exit_code(record)
            if end is not None and time.monotonic() >= end:
                print(f"job {args.job} is {record['state']}" + (f": {record['waiting']}" if record["waiting"] else ""))
                return STILL_RUNNING
            time.sleep(0.2)


def _cancel(args: argparse.Namespace) -> int:
    store = Store()
    for id in args.jobs:
        store.load(id)
    left = cancel(store, args.jobs)
    for id in args.jobs:
        print(f"job {id} {store.load(id)['state']}")
    return 1 if left else 0


def cancel(store: Store, ids: List[int]) -> List[int]:
    """Ask the supervisors to end their jobs, and wait until they have. Returns what did not end."""
    ids = [i for i in ids if store.load(i)["state"] not in FINISHED]
    for id in ids:
        open(store.path(id, "cancel"), "w").close()
    end = time.monotonic() + GRACE_SECONDS + 15
    while ids and time.monotonic() < end:
        _reap(store)
        time.sleep(0.2)
        ids = [i for i in ids if store.load(i)["state"] not in FINISHED]
    return ids


# Installing

def _setup(args: argparse.Namespace) -> int:
    # Taking the guard back must work with a broken configuration too.
    config = Config.defaults(1, 1) if args.remove else Config.load(os.path.join(default_home(), "config.json"))
    lines = install.setup(config, args.agents, args.remove, args.check, args.bin_dir)
    print("\n".join(lines) if lines else "up to date")
    if not args.remove and not install.on_path(args.bin_dir):
        _say(f"{args.bin_dir} is not on PATH: add it, or agents will not find gradleq")
    return 0


# Status

def _status(args: argparse.Namespace) -> int:
    store = Store()
    config = store.config()
    with store.lock():
        store.reap(config)
        load = store.measure(config, every=0.5)
    if args.job is not None:
        record = store.load(args.job)
        if args.json:
            print(json.dumps(public(record), ensure_ascii=False, indent=2))
        else:
            _print_job(store, record)
        return 0
    if load is None:
        # Nobody was measuring: take a second reading.
        time.sleep(1.1)
        with store.lock():
            load = store.measure(config, every=0.5)
    jobs, budget, limits = store.active(), store.current_budget(config), store.limits(config)
    finished = store.finished(20) if args.all else []
    if args.json:
        print(json.dumps({"load": load._asdict() if load else None, "budget": budget, "limits": limits._asdict(),
                          "on_battery": store.on_battery(), "jobs": [public(r) for r in jobs],
                          "finished": [public(r) for r in finished]}, ensure_ascii=False, indent=2))
        return 0
    running = len(builds([view(r) for r in jobs], RUNNING))
    print(f"load    {_load(load)}; builds start at {limits.start_percent}% or less, "
          f"pause above {limits.pause_percent}%")
    print(f"builds  {running} running, budget {budget['budget']} ({budget['why']})"
          + (f", {limits.budget} on battery" if store.on_battery() else ""))
    _print_table(jobs + finished)
    return 0


def _watch(args: argparse.Namespace) -> int:
    if not 0.5 <= args.every <= 60:
        return _error("--every must be between 0.5 and 60 seconds")
    watcher = Watcher(Store(), args.every)
    trouble = ""
    while True:
        try:
            line = json.dumps(watcher.snapshot(), ensure_ascii=False)
        except (OSError, subprocess.SubprocessError) as e:  # the next look may work again
            if str(e) != trouble:
                trouble = str(e)
                _say(f"could not read the queue: {e}")
        else:
            trouble = ""
            print(line, flush=True)
        time.sleep(args.every)


def _load(load: Optional[Load]) -> str:
    return f"cpu {load.cpu:.0f}%, memory {load.mem:.0f}%" if load else "not measured yet"


def _print_table(jobs: List[Record]) -> None:
    if not jobs:
        print("no jobs")
        return
    print()
    print(f"{'JOB':>5}  {'STATE':<9}  {'TIME':>7}  {'DIRECTORY':<44}  COMMAND")
    for r in jobs:
        state = "serving" if r["serving"] and r["state"] == RUNNING else r["state"]
        where, what = _shorten(_home(r["dir"]), 44), _shorten(_line(r), 90, end=False)
        print(f"{r['id']:>5}  {state:<9}  {_age(r):>7}  {where:<44}  {what}")
        note = r["waiting"] or (r["reason"] if r["state"] in (FAILED, CANCELLED) else "")
        if note:
            print(f"{'':>5}  {'':<9}  {'':>7}  {note}")


def _print_job(store: Store, r: Record) -> None:
    print(f"job {r['id']}: {r['state']}" + (" (serving)" if r["serving"] and r["state"] == RUNNING else ""))
    rows = [("command", _line(r)), ("directory", _home(r["dir"])), ("time", _age(r)), ("waiting", r["waiting"]),
            ("reason", r["reason"]), ("exit code", r["exit_code"]), ("pauses", r["pauses"] or None),
            ("agent", r["owner"]), ("output", _home(store.path(r["id"], "output.log")))]
    for name, value in rows:
        if value not in (None, ""):
            print(f"  {name:<10} {value}")


def _line(r: Record) -> str:
    return " ".join(r["command"])


def _age(r: Record) -> str:
    seconds = int((r["finished"] or time.time()) - (r["started"] or r["created"]))
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes}m{seconds:02}s" if minutes < 60 else f"{minutes // 60}h{minutes % 60:02}m"


def _home(path: str) -> str:
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path.startswith(home + "/") else path


def _shorten(text: str, width: int, end: bool = True) -> str:
    """Cut to the width; `end` keeps the end, which is what tells worktrees apart."""
    if len(text) <= width:
        return text
    return "…" + text[1 - width:] if end else text[:width - 1] + "…"

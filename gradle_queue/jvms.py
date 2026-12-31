"""What the JVMs of a build are doing: a thread dump and a heap summary of each, for a build that hangs."""

import contextlib
import os
import shutil
import signal
import subprocess
import tempfile
import time
from typing import IO, BinaryIO, Callable, Dict, Iterable, List, Optional, Tuple

from . import procs

# A JVM that is stuck may never answer.
ANSWER_SECONDS = float(os.environ.get("GRADLE_QUEUE_TEST_ANSWER_SECONDS", 30))

# The threads first: they tell more, and a JVM that keeps them to itself is not asked again.
_QUESTIONS = ("Thread.print", "GC.heap_info")

# Options of java that take their value from the next argument.
_WITH_VALUE = {"-cp", "-classpath", "--class-path", "-p", "--module-path", "--upgrade-module-path", "--add-modules",
               "--limit-modules", "--add-reads", "--add-exports", "--add-opens", "--patch-module"}


def dump(processes: Iterable[procs.Proc], log: BinaryIO, stop: Callable[[], bool]) -> None:
    """Write the state of every JVM among the processes to the log. All of them are asked at once, so many
    take no longer than one: at most twice ANSWER_SECONDS. `stop`: give up now."""
    asked: Dict[str, List[str]] = {}
    jvms = [p for p in processes if p.name == "java"]
    for p in jvms:
        who = f"{main_class(procs.arguments(p.pid))} ({p.pid})"
        jcmd = find_jcmd(procs.program(p.pid))
        if jcmd:
            asked[who] = [jcmd, str(p.pid)]
        else:
            _write(log, f"no dump of {who}: there is no jcmd next to its java, in JAVA_HOME or on PATH")
    if not jvms:
        _write(log, "no dump: the build has no JVM")
    for question in _QUESTIONS:
        answers = _ask({who: [*call, question] for who, call in asked.items()}, stop)
        if stop():
            return
        for who, (answered, text) in answers.items():
            _write(log, f"{question} of {who}:", text)
            if not answered:
                _write(log, f"{who} gave no answer to {question} in {ANSWER_SECONDS:g} seconds")
                del asked[who]


def find_jcmd(java: str) -> Optional[str]:
    """The one that came with this java, else that of any JDK."""
    homes = [os.path.dirname(os.path.realpath(java))] if java else []
    if os.environ.get("JAVA_HOME"):
        homes.append(os.path.join(os.environ["JAVA_HOME"], "bin"))
    for home in homes:
        path = os.path.join(home, "jcmd")
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return shutil.which("jcmd")


def main_class(arguments: List[str]) -> str:
    """Which JVM this is, in a word: GradleDaemon, KotlinCompileDaemon, gradle-wrapper.jar."""
    rest = iter(arguments[1:])
    for arg in rest:
        if arg in _WITH_VALUE:
            next(rest, None)
        elif not arg.startswith(("-", "@")):
            name = os.path.basename(arg)
            return name if name.endswith(".jar") else name.rsplit(".", 1)[-1]
    return "java"


def _ask(calls: Dict[str, List[str]], stop: Callable[[], bool]) -> Dict[str, Tuple[bool, bytes]]:
    """Run the commands side by side. For each: did it end in time, and what did it print?"""
    # Options for the JVM of the caller, a debugger port for one, are not for jcmd.
    env = {k: v for k, v in os.environ.items() if k not in ("JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS")}
    results: Dict[str, Tuple[bool, bytes]] = {}
    running: Dict[str, Tuple[subprocess.Popen, IO[bytes]]] = {}
    with contextlib.ExitStack() as files:
        try:
            for who, call in calls.items():
                out: IO[bytes] = files.enter_context(tempfile.TemporaryFile())
                try:
                    running[who] = (subprocess.Popen(call, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                                     stderr=subprocess.STDOUT, start_new_session=True), out)
                except OSError as e:
                    results[who] = (True, f"could not start {call[0]}: {e.strerror}\n".encode())
            end = time.monotonic() + ANSWER_SECONDS
            while any(p.poll() is None for p, _ in running.values()) and time.monotonic() < end and not stop():
                time.sleep(0.05)
        finally:
            ended = {who: p.poll() is not None for who, (p, _) in running.items()}
            for who, (p, _) in running.items():
                # Not when it has ended: its number may be used again.
                if not ended[who]:
                    # The whole group: jcmd may be a script that starts the real one.
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.killpg(p.pid, signal.SIGKILL)
                    p.wait()
        for who, (_, out) in running.items():
            out.seek(0)
            results[who] = (ended[who], out.read())
    return results


def _write(log: BinaryIO, line: str, text: bytes = b"") -> None:
    log.write(f"\ngradleq: {line}\n".encode() + text)
    log.flush()

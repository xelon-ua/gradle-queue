"""gradleq setup: the command on PATH, the guard in Gradle's init.d, the instructions for agents."""

import os
import re
import shutil
from typing import List, NamedTuple, Optional

from .config import Config

HERE = os.path.dirname(os.path.abspath(__file__))
LAUNCHER = os.path.join(os.path.dirname(HERE), "bin", "gradleq")

MARK = "Managed by gradle-queue"
BEGIN, END = "<!-- gradle-queue:begin (written by `gradleq setup --agents`) -->", "<!-- gradle-queue:end -->"
_BLOCK = re.compile(r"\n*<!-- gradle-queue:begin.*?<!-- gradle-queue:end -->\n?", re.S)

# The file each agent CLI reads in every session, if the CLI is there.
AGENT_FILES = (("~/.claude", "CLAUDE.md"), ("~/.codex", "AGENTS.md"), ("~/.gemini", "GEMINI.md"))


class SetupError(Exception):
    pass


class Change(NamedTuple):
    path: str
    # The new text, None to remove the file; `link` instead of text for the command.
    text: Optional[str] = None
    link: Optional[str] = None

    def apply(self) -> None:
        # A linked file (dotfiles) stays a link; its target is written.
        path = self.path if self.link or self.text is None else os.path.realpath(self.path)
        if self.link is None and self.text is None:
            os.unlink(path)
            return
        os.makedirs(os.path.dirname(path), exist_ok=True)
        new = path + ".gradle-queue-new"
        if self.link is not None:
            if os.path.lexists(new):
                os.unlink(new)
            os.symlink(self.link, new)
        else:
            with open(new, "w", encoding="utf-8") as f:
                f.write(self.text or "")
            if os.path.exists(path):
                shutil.copymode(path, new)
        os.replace(new, path)


def plan(config: Config, agents: bool, bin_dir: str) -> List[Change]:
    link, guard = _link_path(bin_dir), _guard_path()
    changes = []
    if os.path.lexists(link) and not _is_our_link(link):
        raise SetupError(f"{link} exists and is not from gradle-queue: move it away first")
    if not (os.path.islink(link) and os.readlink(link) == LAUNCHER):
        changes.append(Change(link, link=LAUNCHER))
    old = _read(guard)
    if old is not None and MARK not in old:
        raise SetupError(f"{guard} exists and is not from gradle-queue: move it away first")
    text = _package_file("guard.gradle").replace("@AGENT_ENV@", "[" + ", ".join(f"'{n}'" for n in config.agent_env) + "]")
    if old != text:
        changes.append(Change(guard, text))
    if agents:
        block = f"{BEGIN}\n{_package_file('agents.md').strip()}\n{END}\n"
        for path in _agent_files():
            old = _read(path) or ""
            if _BLOCK.search(old):
                new = _BLOCK.sub(lambda m: ("\n\n" if m.start() else "") + block, old, count=1)
            else:
                new = (old.rstrip("\n") + "\n\n" if old.strip() else "") + block
            if new != old:
                changes.append(Change(path, new))
    return changes


def plan_removal(bin_dir: str) -> List[Change]:
    link, guard = _link_path(bin_dir), _guard_path()
    changes = []
    if os.path.lexists(link) and _is_our_link(link):
        changes.append(Change(link))
    if MARK in (_read(guard) or ""):
        changes.append(Change(guard))
    for path in _agent_files():
        old = _read(path) or ""
        found = _BLOCK.search(old)
        if found:
            before, after = old[:found.start()], old[found.end():]
            new = before + ("\n" if before else "") + after
            changes.append(Change(path, new if new.strip() else None))
    return changes


def setup(config: Config, agents: bool, remove: bool, check: bool, bin_dir: str) -> List[str]:
    """What was changed, or would be with `check`, a line each."""
    changes = plan_removal(bin_dir) if remove else plan(config, agents, bin_dir)
    lines = []
    for c in changes:
        if not check:
            c.apply()
        gone = c.text is None and c.link is None
        if gone:
            done, would = "removed", "remove"
        elif remove:
            done, would = "removed the instructions from", "remove the instructions from"
        else:
            done, would = ("linked", "link") if c.link else ("wrote", "write")
        lines.append(f"would {would} {c.path}" if check else f"{done} {c.path}")
    return lines


def on_path(bin_dir: str) -> bool:
    want = os.path.realpath(os.path.expanduser(bin_dir))
    return any(os.path.realpath(d) == want for d in os.environ.get("PATH", "").split(os.pathsep) if d)


def _link_path(bin_dir: str) -> str:
    return os.path.join(os.path.abspath(os.path.expanduser(bin_dir)), "gradleq")


def _guard_path() -> str:
    gradle = os.environ.get("GRADLE_USER_HOME") or os.path.expanduser("~/.gradle")
    return os.path.join(gradle, "init.d", "gradle-queue.init.gradle")


def _agent_files() -> List[str]:
    return [os.path.join(os.path.expanduser(d), name) for d, name in AGENT_FILES if os.path.isdir(os.path.expanduser(d))]


def _is_our_link(path: str) -> bool:
    """A link to the launcher of any checkout, also of one that was moved or deleted since."""
    return os.path.islink(path) and os.readlink(path).endswith(os.path.join("bin", "gradleq"))


def _package_file(name: str) -> str:
    with open(os.path.join(HERE, name), encoding="utf-8") as f:
        return f.read()


def _read(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return None


import os
import subprocess
import sys
import tempfile
import unittest

from .harness import GRADLEQ, ROOT


class SetupTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = os.path.realpath(tmp.name)
        self.link = self.path(".local/bin/gradleq")
        self.guard = self.path(".gradle/init.d/gradle-queue.init.gradle")
        self.claude = self.path(".claude/CLAUDE.md")

    def path(self, *parts):
        return os.path.join(self.home, *parts)

    def setup_(self, *args, code=0):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GRADLE")}
        r = subprocess.run([sys.executable, GRADLEQ, "setup", *args], env={**env, "HOME": self.home},
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        return r.stdout + r.stderr

    def read(self, path):
        with open(path) as f:
            return f.read()

    def write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def snapshot(self):
        # Without the bytecode cache of Apple's Python.
        return {os.path.join(d, f): (os.readlink(p) if os.path.islink(p) else self.read(p))
                for d, _, files in os.walk(self.home) if "/Library/Caches" not in d
                for f in files for p in [os.path.join(d, f)]}

    def test_installs_the_command_and_the_guard(self):
        self.setup_()
        self.assertEqual(os.path.realpath(self.link), os.path.join(ROOT, "bin", "gradleq"))
        guard = self.read(self.guard)
        self.assertIn("'CLAUDECODE'", guard)
        self.assertNotIn("@", guard.replace("@Suppress", ""))
        self.assertFalse(os.path.exists(self.claude), "instructions are written only when asked for")

    def test_the_second_time_nothing_changes(self):
        os.mkdir(self.path(".claude"))
        self.setup_("--agents")
        before = self.snapshot()
        self.assertIn("up to date", self.setup_("--agents"))
        self.assertEqual(self.snapshot(), before)

    def test_check_only_tells(self):
        os.mkdir(self.path(".claude"))
        out = self.setup_("--agents", "--check")
        for word in ("gradleq", "gradle-queue.init.gradle", "CLAUDE.md"):
            self.assertIn(word, out)
        self.assertEqual(self.snapshot(), {})

    def test_instructions_go_to_the_agents_that_are_there_and_keep_the_rest(self):
        self.write(self.claude, "# Mine\n\nkeep me\n")
        os.mkdir(self.path(".codex"))
        self.setup_("--agents")
        text = self.read(self.claude)
        self.assertTrue(text.startswith("# Mine\n\nkeep me\n\n<!-- gradle-queue:begin"))
        self.assertIn("gradleq run -- ./gradlew", text)
        self.assertIn("gradleq run -- ./gradlew", self.read(self.path(".codex/AGENTS.md")))
        self.assertFalse(os.path.exists(self.path(".gemini")))

    def test_an_older_block_is_replaced_in_place(self):
        self.write(self.claude, "a\n\n<!-- gradle-queue:begin -->\nold\n<!-- gradle-queue:end -->\n\nb\n")
        self.setup_("--agents")
        text = self.read(self.claude)
        self.assertNotIn("old", text)
        self.assertTrue(text.startswith("a\n\n<!-- gradle-queue:begin") and text.endswith("end -->\n\nb\n"), text)
        self.assertEqual(text.count("gradle-queue:begin"), 1)

    def test_a_linked_file_stays_a_link(self):
        self.write(self.path("dotfiles/CLAUDE.md"), "x\n")
        os.mkdir(self.path(".claude"))
        os.symlink(self.path("dotfiles/CLAUDE.md"), self.claude)
        self.setup_("--agents")
        self.assertTrue(os.path.islink(self.claude))
        self.assertIn("gradleq", self.read(self.path("dotfiles/CLAUDE.md")))

    def test_remove_takes_back_exactly_what_was_installed(self):
        self.write(self.claude, "# Mine\n\nkeep me\n")
        self.write(self.path(".gradle/init.d/other.gradle"), "// other\n")
        before = self.snapshot()
        self.setup_("--agents")
        self.assertIn("removed", self.setup_("--remove"))
        self.assertEqual(self.snapshot(), before)
        self.assertIn("up to date", self.setup_("--remove"))

    def test_foreign_files_are_not_overwritten(self):
        self.write(self.link, "#!/bin/sh\n")
        self.assertIn(self.link, self.setup_(code=2))
        os.unlink(self.link)
        self.write(self.guard, "// mine\n")
        self.assertIn(self.guard, self.setup_(code=2))
        self.assertEqual(self.read(self.guard), "// mine\n")

    def test_the_guard_follows_the_configuration(self):
        self.write(self.path(".gradle-queue/config.json"), '{"agent_env": ["MY_AGENT"]}')
        self.setup_()
        self.assertIn("['MY_AGENT']", self.read(self.guard))

"""Builds that hang: silence, what does not count as silence, and the dumps."""

import shutil
import tempfile

from .harness import *

# Prints a line every half second, for as many seconds as told.
CHATTY = "import sys, time\nfor i in range(int(sys.argv[1]) * 2): print(i, flush=True); time.sleep(0.5)"
# 0.05 minutes are 3 seconds.
SILENT = ("--silent-minutes", "0.05")
JAVA = """
public class Hang {
    public static void main(String[] args) throws Exception {
        System.out.println("up");
        Thread.currentThread().setName("the-one-that-hangs");
        Thread.sleep(120_000);
    }
}
"""


class HangTest(QueueCase):
    def log(self, id):
        return self.gradleq("log", str(id)).stdout

    def jdk(self, jcmd):
        """A `java` that sleeps for a minute, and a script for jcmd next to it."""
        bin = os.path.join(self.tmp, "jdk", "bin")
        os.makedirs(bin)
        # A copy, because the jcmd next to the real file comes first, and Ubuntu has one in /usr/bin. macOS does not
        # run copies of its programs, and has none in /bin.
        (os.symlink if sys.platform == "darwin" else shutil.copy)("/bin/sh", os.path.join(bin, "java"))
        with open(os.path.join(bin, "jcmd"), "w") as f:
            f.write(f"#!/bin/sh\n{jcmd}\n")
        os.chmod(os.path.join(bin, "jcmd"), 0o755)
        # The name of a process is its argv[0] on macOS and its file on Linux.
        code = f"import subprocess; subprocess.run(['java', '-c', 'sleep 60; :'], executable={os.path.join(bin, 'java')!r})"
        return [sys.executable, "-c", code]

    def java_home(self):
        return os.path.join(self.tmp, "jdk")

    def test_a_silent_build_is_stopped_with_its_processes(self):
        c = self.client(self.project("a"), *self.jdk('echo "answer to $2"'), options=SILENT,
                        JAVA_HOME=self.java_home())
        out, err = c.communicate(timeout=30)
        self.assertEqual(c.returncode, 124, out + err)
        self.assertIn("answer to Thread.print", out)
        self.assertIn("answer to GC.heap_info", out)
        self.assertIn("--silent-minutes", out)
        job = self.job(1)
        self.assertEqual((job["state"], job["exit_code"], job["reason"]), ("failed", 124, "no output for 0.05 minutes"))
        self.assertIn("answer to Thread.print", self.log(1))
        self.assertEqual(self.gradleq("wait", "1").returncode, 124)
        self.assertEqual(self.living(1), [])

    def test_a_jvm_that_does_not_answer_does_not_hold_up_the_stop(self):
        i = self.submit(self.project("a"), *self.jdk("sleep 60"), options=SILENT,
                        JAVA_HOME=self.java_home(), GRADLE_QUEUE_TEST_ANSWER_SECONDS="2")
        self.until_state(i, "failed", seconds=15)
        self.assertEqual(self.job(i)["exit_code"], 124)
        self.assertIn("gave no answer", self.log(i))
        self.assertEqual(self.living(i), [])

    def test_a_build_can_be_cancelled_during_the_dump(self):
        i = self.submit(self.project("a"), *self.jdk("sleep 60"), options=SILENT, JAVA_HOME=self.java_home())
        self.until(lambda: "counts as hung" in self.log(i), "the dump")
        began = time.monotonic()
        self.gradleq("cancel", str(i), check=True)
        self.assertLess(time.monotonic() - began, 8)
        self.assertEqual(self.state(i), "cancelled")

    def test_the_setting_and_how_to_turn_it_off(self):
        self.configure(silent_minutes=0)
        a = self.submit(self.project("a"), "./gradlew", "5")
        b = self.submit(self.project("b"), "./gradlew", "5", options=["--silent-minutes", "0"])
        self.until_state(b, "running")
        self.configure(silent_minutes=1)
        self.assertIsNone(self.job(a)["silent_minutes"])
        self.until_state(a, "succeeded")
        self.until_state(b, "succeeded")
        self.assertEqual(self.gradleq("run", "--silent-minutes", "-1", "--", "x").returncode, 2)

    def test_a_build_that_prints_now_and_then_goes_on(self):
        i = self.submit(self.project("a"), sys.executable, "-c", CHATTY, "7", options=SILENT)
        self.until_state(i, "succeeded", "failed")
        self.assertEqual(self.state(i), "succeeded")

    def test_a_pause_is_not_silence(self):
        self.submit(self.project("a"), "./gradlew", "60")
        # Four seconds of its own time: the short wake-ups of a pause do not finish it.
        code = "import time\nfor _ in range(20): time.sleep(0.2)"
        b = self.submit(self.project("b"), sys.executable, "-c", code, options=["--silent-minutes", "0.12"])  # 7.2 s
        self.until_state(b, "running")
        self.load(100)
        self.until_state(b, "paused")
        time.sleep(8)
        self.assertEqual(self.state(b), "paused")
        self.load(10)
        self.until_state(b, "succeeded", "failed")
        self.assertEqual(self.state(b), "succeeded")

    def test_a_service_is_watched_until_its_task_has_started(self):
        def service(name, *lines):
            return self.submit(self.project(name), "./gradlew", "60", "0", *lines, ":app:run",
                               options=["--service", *SILENT])

        self.configure(budget_initial=3)
        up = service("a", "> Task :app:compile", "> Task :app:run")
        building = service("b", "> Task :app:compile")
        # Without a header of Gradle (--quiet, a script) nobody can tell whether it is up.
        unknown = self.submit(self.project("c"), sys.executable, "-c", "import time; time.sleep(60)",
                              options=["--service", *SILENT])
        self.until_state(unknown, "running")
        self.until_state(building, "failed")
        self.assertEqual(self.job(building)["exit_code"], 124)
        time.sleep(3)
        self.assertEqual((self.state(up), self.state(unknown)), ("running", "running"))

    def test_waiting_for_another_directory_inside_a_job_is_not_silence(self):
        a, b = self.project("a"), self.project("b")
        first = self.submit(b, "./gradlew", "7")
        self.until_state(first, "running")
        outer = self.submit(a, sys.executable, GRADLEQ, "run", "-C", b, "--", "./gradlew", "0", options=SILENT)
        self.until_state(outer, "succeeded", "failed")
        self.assertEqual(self.state(outer), "succeeded", self.log(outer))

    def test_a_real_jvm(self):
        java, tmp = shutil.which("java"), tempfile.mkdtemp(dir=self.tmp)
        # macOS has a java without a JDK that only tells where to get one.
        if not java or subprocess.run([java, "-version"], capture_output=True).returncode:
            self.skipTest("there is no Java")
        source = os.path.join(tmp, "Hang.java")
        with open(source, "w") as f:
            f.write(JAVA)
        i = self.submit(self.project("a"), java, source, options=["--silent-minutes", "0.1"])
        self.until_state(i, "failed", seconds=50)
        log = self.log(i)
        self.assertEqual(self.job(i)["exit_code"], 124)
        self.assertIn('"the-one-that-hangs"', log)
        self.assertRegex(log, r"(?i)heap .*used")
        self.assertEqual(self.living(i), [])

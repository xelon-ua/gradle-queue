"""Ending: waiting, cancelling, crashes, time limits, leftovers."""

import contextlib
import glob

from .harness import *


class EndTest(QueueCase):
    def test_wait_gives_the_exit_code_or_says_that_it_still_runs(self):
        a = self.project("a")
        i = self.submit(a, "./gradlew", "3", "9")
        self.assertEqual(self.gradleq("wait", str(i), "--timeout", "1").returncode, 75)
        self.assertEqual(self.gradleq("wait", str(i)).returncode, 9)

    def test_cancelling_a_queued_job(self):
        self.load(99)
        i = self.submit(self.project("a"))
        self.assertEqual(self.gradleq("cancel", str(i)).returncode, 0)
        self.assertEqual(self.state(i), "cancelled")
        self.assertEqual(self.events(), [])

    def test_cancelling_a_running_build_ends_its_processes_and_frees_the_directory(self):
        a = self.project("a")
        # A child in a session of its own, with an empty environment, that ignores SIGTERM.
        child = "import signal, time; signal.signal(15, signal.SIG_IGN); time.sleep(120)"
        code = (f"import subprocess, sys, time; c = subprocess.Popen([sys.executable, '-c', {child!r}], env={{}}, "
                "start_new_session=True); print('child', c.pid, flush=True); time.sleep(120)")
        i = self.submit(a, sys.executable, "-c", code)
        self.until(lambda: "child" in self.gradleq("log", str(i)).stdout, "the child")
        pid = int(self.gradleq("log", str(i)).stdout.split("child ")[1])
        time.sleep(1.5)
        self.assertEqual(self.gradleq("cancel", str(i)).returncode, 0)
        job = self.job(i)
        self.assertEqual((job["state"], job["exit_code"]), ("cancelled", None))
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertEqual(self.gradleq("run", "--", "./gradlew", "0", cwd=a).returncode, 0)

    def test_cancelling_twice_or_too_late_is_harmless(self):
        i = self.submit(self.project("a"))
        self.until_state(i, "succeeded")
        r = self.gradleq("cancel", str(i))
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.state(i), "succeeded")
        self.assertEqual(self.gradleq("cancel", "999").returncode, 2)

    def test_interrupting_run_cancels_its_job(self):
        c = self.client(self.project("a"), "./gradlew", "60")
        self.until_state(1, "running")
        c.send_signal(signal.SIGTERM)
        self.assertEqual(c.wait(timeout=15), 130)
        self.assertEqual(self.state(1), "cancelled")
        self.assertEqual(self.living(1), [])

    def test_killing_run_cancels_its_job(self):
        c = self.client(self.project("a"), "./gradlew", "60")
        self.until_state(1, "running")
        c.kill()
        self.until_state(1, "cancelled")
        self.assertEqual(self.living(1), [])

    def test_killing_the_supervisor_of_a_paused_build_does_not_block_the_queue(self):
        a, b = self.project("a"), self.project("b")
        self.submit(b, "./gradlew", "60")
        i = self.submit(a, "./gradlew", "60")
        self.until_state(i, "running")
        self.load(99)
        self.until_state(i, "paused")
        os.kill(self.supervisor_pid(i), signal.SIGKILL)
        self.load(10)
        nxt = self.submit(a, "./gradlew", "0")
        self.until_state(nxt, "succeeded")
        job = self.job(i)
        self.assertEqual(job["state"], "failed")
        self.assertIn("died", job["reason"])
        self.assertEqual(self.living(i), [])

    def test_a_job_of_an_earlier_boot_is_closed(self):
        a = self.project("a")
        i = self.submit(a, "./gradlew", "60")
        self.until_state(i, "running")
        # What a power cut leaves: no process at all, and readings of the other boot.
        os.kill(self.supervisor_pid(i), signal.SIGKILL)
        for p in self.living(i):
            os.kill(p.pid, signal.SIGKILL)
        path = os.path.join(self.home, "state", "load.json")
        with open(path) as f:
            data = json.load(f)
        with open(path, "w") as f:
            json.dump({**data, "boot": "another", "event": 1e12}, f)
        self.assertEqual(self.gradleq("run", "--", "./gradlew", "0", cwd=a).returncode, 0)
        self.assertEqual(self.state(i), "failed")

    def test_what_a_build_leaves_behind_is_stopped(self):
        code = ("import subprocess, sys; c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], "
                "start_new_session=True, stdout=subprocess.DEVNULL); print('left', c.pid)")
        r = self.gradleq("run", "--", sys.executable, "-c", code, cwd=self.project("a"))
        self.assertEqual(r.returncode, 0)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(r.stdout.split("left ")[1]), 0)

    def test_the_time_limit(self):
        i = self.submit(self.project("a"), "./gradlew", "60", options=["--limit", "0.03"])
        self.until_state(i, "failed")
        self.assertIn("time limit", self.job(i)["reason"])
        self.assertEqual(self.living(i), [])

    def test_status_reads_like_a_table(self):
        i = self.submit(self.project("a"), "./gradlew", "60")
        self.until_state(i, "running")
        self.load(95)
        self.submit(self.project("b"), "./gradlew", "0")
        time.sleep(1.5)
        out = self.gradleq("status").stdout
        self.assertRegex(out, r"cpu +\d+%")
        self.assertRegex(out, r"budget 2")
        self.assertRegex(out, r"(?m)^ +1 +running .*\./gradlew 60")
        self.assertRegex(out, r"(?m)^ +2 +queued ")
        self.assertIn("the computer is busy", out)

    def test_mistakes(self):
        for args in (["status", "77"], ["log", "77"], ["wait", "77"], ["run"], ["submit", "--"],
                     ["run", "-C", "/none", "--", "x"]):
            with self.subTest(args=args):
                r = self.gradleq(*args)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertNotIn("Traceback", r.stderr)
        self.configure(start_percent=200)
        r = self.gradleq("status")
        self.assertEqual(r.returncode, 2)
        self.assertIn("pause_percent", r.stderr)
        self.configure()

    def sleeping(self, seconds):
        """Is there a `sleep` with this very argument?"""
        if sys.platform == "darwin":
            return subprocess.run(["pgrep", "-f", f"^sleep {seconds}$"], stdout=subprocess.DEVNULL).returncode == 0
        for path in glob.glob("/proc/[0-9]*/cmdline"):
            with contextlib.suppress(OSError), open(path) as f:
                if f.read() == f"sleep\0{seconds}\0":
                    return True
        return False

    def test_a_script_of_system_programs_can_be_cancelled(self):
        a = self.project("a")
        first = self.submit(a, "/bin/sh", "-c", "sleep 61.371; sleep 61.372")
        self.until(lambda: self.sleeping("61.371"), "the script")
        began = time.monotonic()
        self.gradleq("cancel", str(first), check=True)
        self.assertLess(time.monotonic() - began, 8)
        self.assertEqual(self.state(first), "cancelled")
        self.assertFalse(self.sleeping("61.371") or self.sleeping("61.372"))

    def test_what_a_script_of_system_programs_leaves_behind_is_stopped(self):
        job = self.submit(self.project("a"), "/bin/sh", "-c", "sleep 61.373 & exit 0")
        self.until_state(job, "succeeded")
        self.assertFalse(self.sleeping("61.373"))

    def test_a_script_of_system_programs_ends_with_its_supervisor(self):
        a = self.project("a")
        job = self.submit(a, "/bin/sh", "-c", "sleep 61.374; sleep 61.375")
        self.until(lambda: self.sleeping("61.374"), "the script")
        time.sleep(0.3)
        os.kill(self.supervisor_pid(job), signal.SIGKILL)
        after = self.submit(a, "./gradlew", "0")
        self.until_state(after, "succeeded")
        self.assertEqual(self.state(job), "failed")
        self.assertFalse(self.sleeping("61.374") or self.sleeping("61.375"))

    def test_a_mistake_in_the_configuration_does_not_end_a_build(self):
        c = self.client(self.project("a"), "./gradlew", "5")
        self.until_state(1, "running")
        with open(os.path.join(self.home, "config.json"), "w") as f:
            f.write("{ start_percent: 70")
        out, err = c.communicate(timeout=30)
        self.configure()
        self.assertEqual(c.returncode, 0, out + err)

    def test_a_build_survives_trouble_of_the_queue(self):
        job = self.submit(self.project("a"), "./gradlew", "3")
        self.until_state(job, "running")
        load = os.path.join(self.home, "state", "load.json")
        os.unlink(load)
        os.mkdir(load)  # every reading fails now, like on a full disk
        r = self.gradleq("wait", str(job), "--timeout", "15")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.events(), ["start a", "end a"])
        os.rmdir(load)

    def test_the_exit_code_when_the_caller_ignores_its_children(self):
        p = subprocess.run([sys.executable, GRADLEQ, "run", "--", "./gradlew", "0", "7"], cwd=self.project("a"),
                           env=self.env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30,
                           preexec_fn=lambda: signal.signal(signal.SIGCHLD, signal.SIG_IGN))
        self.assertEqual(p.returncode, 7)

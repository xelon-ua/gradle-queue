import contextlib
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from gradle_queue import procs

PY = sys.executable
SLEEP = "import time; time.sleep(60)"


class ProcsTest(unittest.TestCase):
    def setUp(self):
        self.token = f"test-{os.getpid()}-{time.time_ns()}"
        self.started = []

    def tearDown(self):
        for p in self.started:
            with contextlib.suppress(ProcessLookupError, PermissionError):  # macOS: EPERM for a zombie
                os.killpg(p.pid, signal.SIGKILL)
            p.wait()

    def spawn(self, code, *args, token=True, **kw):
        env = dict(os.environ)
        if token:
            env[procs.TOKEN_ENV] = self.token
        p = subprocess.Popen([PY, "-c", code, *args], env=env, start_new_session=True,
                             **{"stdout": subprocess.DEVNULL, **kw})
        self.started.append(p)
        return p

    def members(self, known=(), keep=()):
        return procs.members(self.token, known, keep)

    def wait_for(self, check, seconds=10):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if check():
                return
            time.sleep(0.05)
        self.fail("timed out")

    def test_finds_the_process_and_its_children(self):
        code = ("import subprocess, sys, time\n"
                f"subprocess.Popen([sys.executable, '-c', {SLEEP!r}], env={{}})\n"
                "time.sleep(60)")
        p = self.spawn(code)
        self.wait_for(lambda: len(self.members()) == 2)
        self.assertIn(p.pid, [m.pid for m in self.members()])

    def test_tells_the_program_and_its_arguments(self):
        p = self.spawn(SLEEP, "one two", "ü", "")
        self.wait_for(lambda: procs.arguments(p.pid)[3:] == ["one two", "ü", ""])
        # Python may start itself once more under another path.
        self.wait_for(lambda: procs.program(p.pid) == procs.program(os.getpid()) != "")
        gone = subprocess.Popen(["true"])
        gone.wait()
        self.assertEqual((procs.arguments(gone.pid), procs.program(gone.pid)), ([], ""))

    def test_the_token_in_the_arguments_is_not_the_token_in_the_environment(self):
        p = self.spawn(SLEEP, f"{procs.TOKEN_ENV}={self.token}", token=False)
        self.wait_for(lambda: p.pid in procs.table())
        time.sleep(0.3)
        self.assertEqual(self.members(), [])

    def test_an_orphan_without_the_token_is_found_through_what_was_known(self):
        code = ("import subprocess, sys, time\n"
                f"subprocess.Popen([sys.executable, '-c', {SLEEP!r}], env={{}}, start_new_session=True)\n"
                "time.sleep(60)")
        p = self.spawn(code)
        self.wait_for(lambda: len(self.members()) == 2)
        known = self.members()
        p.kill()
        p.wait()
        orphan = [m.pid for m in known if m.pid != p.pid]
        self.assertEqual(self.members(), [])
        self.assertEqual([m.pid for m in self.members(known)], orphan)
        procs.stop(self.token, known, (), grace=0)
        self.assertEqual(self.members(known), [])

    def test_a_reused_pid_is_not_taken_for_a_known_process(self):
        p = self.spawn(SLEEP, token=False)
        self.wait_for(lambda: p.pid in procs.table())
        real = procs.table()[p.pid]
        self.assertEqual([m.pid for m in self.members([real])], [p.pid])
        self.assertEqual(self.members([real._replace(start="Thu Jan  1 00:00:00 1970")]), [])

    def test_a_shared_program_is_left_alone(self):
        with tempfile.TemporaryDirectory() as d:
            # The real one is a binary: a script would show up under the name of its interpreter.
            adb = os.path.join(d, "adb")
            os.symlink("/bin/sh", adb)
            code = ("import subprocess, sys, time\n"
                    "subprocess.Popen([sys.argv[1], '-c', 'sleep 60; :'], start_new_session=True)\n"
                    "time.sleep(60)")
            p = self.spawn(code, adb)
            self.wait_for(lambda: len(self.members()) == 3)
            try:
                self.assertEqual([m.pid for m in self.members(keep=["adb"])], [p.pid])
            finally:
                procs.stop(self.token, (), (), grace=0)

    def test_pause_and_resume(self):
        p = self.spawn(SLEEP)
        self.wait_for(lambda: self.members())
        procs.pause(self.token, (), ())
        self.assertTrue(self.members()[0].stopped)
        procs.resume(self.token, (), ())
        self.wait_for(lambda: not self.members()[0].stopped)
        self.assertIsNone(p.poll())

    def test_stop_ends_a_paused_process_that_ignores_sigterm(self):
        code = "import signal, time; signal.signal(15, signal.SIG_IGN); print('up', flush=True); time.sleep(60)"
        p = self.spawn(code, stdout=subprocess.PIPE)
        self.assertEqual(p.stdout.readline(), b"up\n")
        p.stdout.close()
        procs.pause(self.token, (), ())
        t = time.monotonic()
        procs.stop(self.token, (), (), grace=0.5)
        self.assertEqual(p.wait(timeout=5), -signal.SIGKILL)
        self.assertLess(time.monotonic() - t, 5)
        self.assertEqual(self.members(), [])

    def test_stop_lets_a_process_clean_up(self):
        code = "import signal, sys, time; signal.signal(15, lambda *a: sys.exit(7)); print('up', flush=True); time.sleep(60)"
        p = self.spawn(code, stdout=subprocess.PIPE)
        self.assertEqual(p.stdout.readline(), b"up\n")
        p.stdout.close()
        procs.stop(self.token, (), (), grace=5)
        self.assertEqual(p.wait(timeout=5), 7)

    def test_system_programs_are_found_through_the_group_of_the_command(self):
        # macOS hides the environment of its own programs, a shell for one.
        p = subprocess.Popen(["/bin/sh", "-c", "sleep 60 & exit 0"], start_new_session=True)
        self.started.append(p)
        p.wait()
        found = procs.members(self.token, (), (), group=p.pid)
        self.assertEqual([m.name for m in found], ["sleep"])
        self.assertEqual(procs.stop(self.token, (), (), grace=2, group=p.pid), [])
        self.assertNotIn(found[0].pid, procs.table())

    def test_the_supervisor_of_another_job_is_not_part_of_this_one(self):
        # `gradleq submit` inside a job: for a moment the new supervisor is a child of this job.
        inner = f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {SLEEP!r}]); time.sleep(60)"
        code = ("import os, subprocess, sys, time\n"
                "env = {**os.environ, 'GRADLE_QUEUE_SUPERVISOR': 'another'}\n"
                "del env['GRADLE_QUEUE_JOB']\n"
                f"p = subprocess.Popen([sys.executable, '-c', {inner!r}], env=env, start_new_session=True)\n"
                "print(p.pid, flush=True); time.sleep(60)")
        p = self.spawn(code, stdout=subprocess.PIPE)
        self.addCleanup(p.stdout.close)
        other = int(p.stdout.readline())
        self.addCleanup(os.killpg, other, signal.SIGKILL)
        self.wait_for(lambda: sum(q.pgid == other for q in procs.table().values()) == 2)
        self.assertEqual([m.pid for m in self.members()], [p.pid])

    def test_a_failing_look_is_repeated(self):
        real, failures = procs._read_table, [OSError(35, "no more processes")] * 2

        def flaky():
            if failures:
                raise failures.pop()
            return real()

        procs._read_table = flaky
        self.addCleanup(setattr, procs, "_read_table", real)
        self.assertIn(os.getpid(), procs.table())

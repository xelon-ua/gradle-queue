import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from gradle_queue import cli
from gradle_queue.config import Config
from gradle_queue.decide import CANCELLED, SUCCEEDED
from gradle_queue.store import Store, new_record

from .harness import ROOT


class StoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.store = Store(os.path.join(self.tmp, "home"))
        self.config = Config.defaults(8, 32)._replace(settle_seconds=1)

    def job(self, **changes):
        record = {**new_record(["x"], "/", "/", False, False, None, "", "t"), **changes}
        self.store.create(record)
        self.store.activate(record)
        return record

    def averaged(self):
        """Is there an average of the time before this moment?"""
        load = self.store.measure(self.config, every=0)
        return load is not None and load.span >= 0.2

    def test_closing_a_job_that_never_started_does_not_restart_the_average(self):
        self.store.measure(self.config, every=0)
        time.sleep(0.3)
        self.store.close(self.job(), CANCELLED, "", None)
        self.assertTrue(self.averaged())
        self.store.close(self.job(started=time.time()), SUCCEEDED, "", 0)
        self.assertFalse(self.averaged())

    def test_ctrl_z_waits_until_the_lock_is_given_back(self):
        code = ("import sys, time; sys.path.insert(0, sys.argv[1])\n"
                "from gradle_queue.store import Store\n"
                "with Store(sys.argv[2]).lock():\n"
                "    print('locked', flush=True); time.sleep(1)\n"
                "time.sleep(30)")
        p = subprocess.Popen([sys.executable, "-c", code, ROOT, self.store.home], stdout=subprocess.PIPE)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        p.stdout.readline()
        os.kill(p.pid, signal.SIGTSTP)
        signal.alarm(10)  # instead of a hang
        self.addCleanup(signal.alarm, 0)
        with self.store.lock():
            pass

    def test_a_job_can_be_closed_when_the_readings_cannot_be_written(self):
        record = self.job(started=time.time())
        os.mkdir(os.path.join(self.store.state, "load.json"))
        self.store.close(record, SUCCEEDED, "", 0)
        self.assertEqual(self.store.active(), [])


class ProjectDirTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)

    def test_the_case_of_the_letters_does_not_make_another_directory(self):
        os.mkdir(os.path.join(self.tmp, "Shop"))
        open(os.path.join(self.tmp, "Shop", "gradlew"), "w").close()
        other = os.path.join(self.tmp, "shop")
        if not os.path.exists(other):
            self.skipTest("this file system tells upper from lower case")
        self.assertEqual(cli.project_dir(other, ["./gradlew"]), os.path.join(self.tmp, "Shop"))


class CallerEnvironmentTest(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "darwin", "only Apple's python3 changes the environment")
    def test_what_the_python_of_apple_adds_does_not_reach_the_build(self):
        code = ("import json, os, sys; sys.path.insert(0, sys.argv[1])\n"
                "from gradle_queue import cli\n"
                "print(json.dumps([sorted(os.environ), sorted(cli.caller_environment())]))")
        r = subprocess.run(["/usr/bin/python3", "-B", "-c", code, ROOT], env={"HOME": self.id(), "MINE": "1"},
                           stdout=subprocess.PIPE, text=True, check=True)
        import json
        before, after = json.loads(r.stdout)
        self.assertIn("MINE", after)
        for name in ("SDKROOT", "CPATH", "LIBRARY_PATH", "MANPATH"):
            self.assertNotIn(name, after, before)

    def test_what_the_caller_set_is_kept(self):
        old = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(old)))
        os.environ.update(SDKROOT="/sdks/iPhoneOS.sdk", CPATH="/mine", LIBRARY_PATH="/mine")
        env = cli.caller_environment()
        self.assertEqual((env["SDKROOT"], env["CPATH"], env["LIBRARY_PATH"]), ("/sdks/iPhoneOS.sdk", "/mine", "/mine"))

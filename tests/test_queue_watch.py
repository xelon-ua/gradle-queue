"""`gradleq watch`: what a user interface reads. It shows everything and changes nothing."""

import fcntl
import queue
import threading

from .harness import *


class WatchTest(QueueCase):
    def watch(self, every="0.5"):
        """Start it; its lines, parsed, arrive in `p.lines`, and None when it has ended."""
        p = subprocess.Popen([sys.executable, GRADLEQ, "watch", "--every", every], cwd=self.tmp, env=self.env(),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(p.communicate)
        self.addCleanup(p.kill)
        p.lines = queue.Queue()

        def read():
            for line in p.stdout:
                p.lines.put(json.loads(line))
            p.lines.put(None)

        threading.Thread(target=read, daemon=True).start()
        return p

    def line(self, p, wanted=lambda line: True, seconds=15):
        """The next line that is like this."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            line = p.lines.get(timeout=seconds)
            if line is None:
                self.fail("watch ended")
            if wanted(line):
                return line
        self.fail("no such line")

    def files(self):
        found = {}
        for root, _, names in os.walk(self.home):
            for name in names:
                s = os.stat(os.path.join(root, name))
                found[os.path.join(root, name)] = (s.st_mtime_ns, s.st_ino, s.st_size)
        return found

    def test_it_shows_the_load_the_budget_and_all_jobs(self):
        done = self.submit(self.project("a"), "./gradlew", "0", "3")
        self.until_state(done, "failed")
        running = self.submit(self.project("b"), "./gradlew", "60", AGENTSROOM_AGENT_ID="agent-1")
        self.until_state(running, "running")
        self.load(95, 40)
        waiting = self.submit(self.project("c"))
        p = self.watch()
        line = self.line(p, lambda x: len(x["jobs"]) == 2 and "busy" in x["jobs"][1]["waiting"])
        self.assertEqual(line["version"], 1)
        self.assertAlmostEqual(line["time"], time.time(), delta=5)
        self.assertGreater(line["load"]["cpu"], 70)
        self.assertEqual((line["limits"]["start_percent"], line["limits"]["pause_percent"]), (70, 90))
        self.assertEqual((line["limits"]["budget"], line["on_battery"]), (2, False))
        self.assertEqual((line["budget"]["budget"], line["budget"]["why"]), (2, "starting value"))
        self.assertEqual([(j["id"], j["state"], j["lost"]) for j in line["jobs"]],
                         [(running, "running", False), (waiting, "queued", False)])
        self.assertEqual(line["jobs"][0]["owner"], "agent-1")
        self.assertEqual([(j["id"], j["state"], j["exit_code"]) for j in line["finished"]], [(done, "failed", 3)])
        for job in line["jobs"] + line["finished"]:
            self.assertNotIn("token", job)
            self.assertTrue(os.path.isfile(job["output"]))

    def test_it_follows_a_job_to_its_end(self):
        p = self.watch()
        self.assertEqual(self.line(p)["jobs"], [])
        job = self.submit(self.project("a"), "./gradlew", "2")
        self.line(p, lambda x: [j["state"] for j in x["jobs"]] == ["running"])
        line = self.line(p, lambda x: x["finished"])
        self.assertEqual((line["jobs"], line["finished"][0]["id"]), ([], job))

    def test_readings_without_any_job(self):
        self.load(35, 45)
        p = self.watch()
        self.assertEqual(self.line(p)["readings"], [])
        line = self.line(p)
        self.assertEqual(len(line["readings"]), 1)
        at, cpu, mem = line["readings"][0]
        self.assertAlmostEqual(at, time.time(), delta=5)
        self.assertEqual((round(cpu), round(mem)), (35, 45))
        self.assertEqual((round(line["load"]["cpu"]), round(line["load"]["mem"])), (35, 45))
        self.load(35, 45, battery=True)
        self.assertEqual(self.line(self.watch())["limits"]["budget"], 1)

    def test_the_first_line_brings_the_readings_of_the_queue(self):
        self.load(50)
        i = self.submit(self.project("a"), "./gradlew", "60")
        self.until_state(i, "running")
        time.sleep(2)
        readings = self.line(self.watch())["readings"]
        self.assertGreater(len(readings), 3)
        self.assertEqual(readings, sorted(readings))
        self.assertEqual({round(cpu) for _, cpu, _ in readings}, {50})

    def test_it_changes_nothing_and_does_not_wait_for_the_lock(self):
        i = self.submit(self.project("a"), "./gradlew", "0")
        self.until_state(i, "succeeded")
        time.sleep(0.5)
        before = self.files()
        with open(os.path.join(self.home, "state", "lock")) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            p = self.watch()
            for _ in range(4):
                self.line(p)
        self.assertEqual(self.files(), before)

    def test_killing_it_leaves_the_builds_alone(self):
        i = self.submit(self.project("a"), "./gradlew", "4")
        self.until_state(i, "running")
        p = self.watch()
        self.line(p)
        p.kill()
        self.assertEqual(self.gradleq("wait", str(i)).returncode, 0)

    def test_it_ends_with_its_reader(self):
        r, w = os.pipe()
        p = subprocess.Popen([sys.executable, GRADLEQ, "watch", "--every", "0.5"], env=self.env(), stdout=w,
                             stderr=subprocess.PIPE, text=True)
        os.close(w)
        os.read(r, 10)
        os.close(r)
        _, err = p.communicate(timeout=10)
        self.assertEqual((p.returncode, err), (0, ""))

    def test_a_job_without_its_supervisor_is_lost_but_not_closed(self):
        i = self.submit(self.project("a"), "./gradlew", "60")
        self.until_state(i, "running")
        p = self.watch()
        self.assertFalse(self.line(p)["jobs"][0]["lost"])
        os.kill(self.supervisor_pid(i), signal.SIGKILL)
        self.line(p, lambda x: x["jobs"][0]["lost"])
        with open(os.path.join(self.home, "state", "jobs", f"{i:06d}", "job.json")) as f:
            self.assertEqual(json.load(f)["state"], "running")

    def test_a_mistake_in_the_configuration_does_not_end_it(self):
        p = self.watch()
        self.line(p)
        with open(os.path.join(self.home, "config.json"), "w") as f:
            f.write("{ start_percent: 70")
        for _ in range(3):
            self.assertEqual(self.line(p)["limits"]["start_percent"], 70)
        self.assertEqual(self.gradleq("watch").returncode, 2)
        self.configure(start_percent=60)
        self.line(p, lambda x: x["limits"]["start_percent"] == 60)

    def test_a_file_that_cannot_be_read_does_not_end_it(self):
        p = self.watch()
        self.line(p)
        load = os.path.join(self.home, "state", "load.json")
        os.mkdir(load)
        time.sleep(1.5)
        os.rmdir(load)
        while not p.lines.empty():
            p.lines.get()
        self.line(p)

    def test_the_interval(self):
        p = self.watch("2")
        self.line(p)
        began = time.monotonic()
        self.line(p)
        self.assertGreater(time.monotonic() - began, 1.5)
        for wrong in ("0", "0.1", "-1", "61", "nan", "x"):
            r = self.gradleq("watch", "--every", wrong)
            self.assertEqual(r.returncode, 2, wrong)
            self.assertNotIn("Traceback", r.stderr)

"""Overload: pausing, resuming, and the budget that follows from it."""

import socket

from .harness import *


class PauseTest(QueueCase):
    def two_running(self):
        ids = [self.submit(self.project(n), "./gradlew", "4") for n in "ab"]
        self.until_state(ids[1], "running")
        return ids

    def test_the_last_build_is_paused_and_finishes_after_the_load_has_fallen(self):
        a, b = self.two_running()
        self.load(97)
        self.until_state(b, "paused")
        self.until(lambda: self.living(b) and all(p.stopped for p in self.living(b)), "its processes to be stopped")
        self.assertEqual(self.state(a), "running")
        c = self.submit(self.project("c"), "./gradlew", "0")
        self.load(20)
        self.until_state(b, "running")
        self.assertEqual(self.state(c), "queued", "a paused build goes before a new one")
        for i in (a, b, c):
            self.until_state(i, "succeeded")
        self.assertEqual(self.job(b)["pauses"], 1)

    def test_a_paused_build_still_answers_other_builds(self):
        # Gradle keeps the locks of its shared caches until another build asks for them over UDP. A build
        # that never answered would make the other one fail after a minute.
        code = ("import socket; s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(('127.0.0.1', 0))\n"
                "print('port', s.getsockname()[1], flush=True)\n"
                "while True: m, a = s.recvfrom(9); s.sendto(m, a)")
        self.submit(self.project("a"), "./gradlew", "60")
        b = self.submit(self.project("b"), sys.executable, "-c", code)
        self.until(lambda: "port" in self.gradleq("log", str(b)).stdout, "the port")
        port = int(self.gradleq("log", str(b)).stdout.split("port ")[1])
        self.load(97)
        self.until_state(b, "paused")
        self.until(lambda: all(p.stopped for p in self.living(b)), "its processes to be stopped")
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(8)
            for _ in range(3):
                s.sendto(b"ping", ("127.0.0.1", port))
                self.assertEqual(s.recvfrom(9)[0], b"ping")
        self.assertEqual(self.state(b), "paused")
        # It is still a pause: asleep nearly all the time.
        asleep = 0
        for _ in range(20):
            asleep += all(p.stopped for p in self.living(b))
            time.sleep(0.13)
        self.assertGreater(asleep, 14)

    def test_a_paused_build_that_uses_the_queue_does_not_block_it(self):
        code = ("import sys, time; sys.path.insert(0, sys.argv[1])\n"
                "from gradle_queue.store import Store\n"
                "store = Store(sys.argv[2])\n"
                "while True:\n"
                "    with store.lock(): time.sleep(0.05)\n"
                "    time.sleep(0.03)")
        a = self.submit(self.project("a"), "./gradlew", "60")
        b = self.submit(self.project("b"), sys.executable, "-c", code, ROOT, self.home)
        self.until_state(b, "running")
        for _ in range(3):
            self.load(97)
            self.until_state(b, "paused")
            time.sleep(2.5)  # with one of its short wake-ups
            self.load(10)
            self.until_state(b, "running")
        self.gradleq("cancel", str(a), str(b), check=True)

    def test_a_lone_build_is_never_paused(self):
        i = self.submit(self.project("a"), "./gradlew", "4")
        self.until_state(i, "running")
        self.load(100, mem=100)
        self.until_state(i, "succeeded")
        self.assertEqual(self.job(i)["pauses"], 0)

    def test_the_paused_build_goes_on_when_the_other_has_ended_even_under_load(self):
        a, b = self.two_running()
        self.load(100)
        self.until_state(b, "paused")
        self.until_state(a, "succeeded")
        self.until_state(b, "succeeded")

    def test_a_paused_build_can_be_cancelled(self):
        _, b = self.two_running()
        self.load(100)
        self.until_state(b, "paused")
        self.assertEqual(self.gradleq("cancel", str(b)).returncode, 0)
        self.assertEqual(self.state(b), "cancelled")
        self.assertEqual(self.living(b), [])

    def test_a_pause_does_not_use_up_the_time_limit(self):
        self.submit(self.project("a"), "./gradlew", "9")
        b = self.submit(self.project("b"), "./gradlew", "1.5", options=["--limit", "0.08"])  # 4.8 s
        self.until_state(b, "running")
        self.load(100)
        self.until_state(b, "paused")
        time.sleep(5)
        self.load(10)
        self.until_state(b, "succeeded")

    def test_regular_pauses_shrink_the_budget(self):
        path = os.path.join(self.home, "state", "budget.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump({"budget": 2, "runs": [[80, True], [80, True]], "why": ""}, f)
        a, b = self.two_running()
        self.load(97)
        self.until_state(b, "paused")
        self.until_state(b, "succeeded")
        budget = json.loads(self.gradleq("status", "--json").stdout)["budget"]
        self.assertEqual(budget["budget"], 1)
        self.assertIn("down from 2", budget["why"])
        self.assertIn("budget 1", self.gradleq("status").stdout)

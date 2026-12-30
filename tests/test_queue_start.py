"""Starting: one build per directory, the load, the budget, services."""

from .harness import *


class StartTest(QueueCase):
    def test_a_free_computer_starts_at_once_and_reports_output_and_exit_code(self):
        a = self.project("a")
        t = time.monotonic()
        r = self.gradleq("run", "--", "./gradlew", "0", "3", "hello from gradle", cwd=a)
        self.assertEqual(r.returncode, 3)
        self.assertIn("hello from gradle", r.stdout)
        self.assertLess(time.monotonic() - t, 6)
        job = self.job(1)
        self.assertEqual((job["state"], job["exit_code"]), ("failed", 3))
        self.assertIn("hello from gradle", self.gradleq("log", "1").stdout)

    def test_two_builds_of_one_directory_never_overlap(self):
        a = self.project("a")
        ids = [self.submit(a, "./gradlew", "1") for _ in range(3)]
        for i in ids:
            self.until_state(i, "succeeded")
        self.assertEqual(self.events(), ["start a", "end a"] * 3)

    def test_a_subdirectory_is_the_same_project_and_a_worktree_is_not(self):
        a = self.project("a")
        os.mkdir(os.path.join(a, "module"))
        nested = self.project("a/.worktrees/x")
        first = self.submit(a, "./gradlew", "4")
        self.until_state(first, "running")
        same = self.submit(os.path.join(a, "module"), "../gradlew", "0")
        other = self.submit(nested, "./gradlew", "4")
        self.until_state(other, "running")
        self.assertEqual(self.state(first), "running")
        self.assertIn(f"job {first} is running in this directory", self.job(same)["waiting"])

    def test_builds_of_different_directories_run_side_by_side_up_to_the_budget(self):
        ids = [self.submit(self.project(n), "./gradlew", "5") for n in "abc"]
        self.until(lambda: self.events()[:2] == ["start a", "start b"], "two builds")
        time.sleep(1.5)
        self.assertEqual([self.state(i) for i in ids], ["running", "running", "queued"])
        self.assertIn("2 of 2 builds", self.job(ids[2])["waiting"])

    def test_a_busy_computer_holds_the_job_until_the_load_falls(self):
        self.load(71)
        i = self.submit(self.project("a"))
        time.sleep(3)
        job = self.job(i)
        self.assertEqual(job["state"], "queued")
        self.assertIn("cpu 71%", job["waiting"])
        self.load(69)
        self.until_state(i, "succeeded")

    def test_waiting_is_told_once_and_not_at_every_percent(self):
        self.load(71)
        c = self.client(self.project("a"), "./gradlew", "2")
        for cpu in (75, 80, 85, 90):
            time.sleep(0.8)
            self.load(cpu)
        self.load(5)
        _, err = c.communicate(timeout=20)
        self.assertEqual(err.count("the computer is busy"), 1, err)
        self.assertIn("job 1 is running", err)

    def test_the_threshold_comes_from_the_configuration(self):
        self.configure(start_percent=50)
        self.load(60)
        i = self.submit(self.project("a"))
        time.sleep(3)
        self.assertEqual(self.state(i), "queued")

    def test_full_memory_holds_it_too(self):
        self.load(5, mem=80)
        i = self.submit(self.project("a"))
        time.sleep(3)
        self.assertIn("memory 80%", self.job(i)["waiting"])

    def test_on_battery_one_build_at_a_time(self):
        self.load(10, battery=True)
        ids = [self.submit(self.project(n), "./gradlew", "3") for n in "ab"]
        self.until_state(ids[0], "running")
        time.sleep(1.8)
        self.assertEqual(self.state(ids[1]), "queued")

    def test_a_started_service_frees_its_directory(self):
        a = self.project("a")
        s = self.submit(a, "./gradlew", "60", "0", "> Task :app:compile", options=["--service"])
        self.until_state(s, "running")
        i = self.submit(a, "./gradlew", "0")
        time.sleep(2.5)
        self.assertEqual(self.state(i), "queued", "a service that is still building holds the directory")
        self.gradleq("cancel", str(s))
        # The last task named on the command line is the service.
        s = self.submit(a, "./gradlew", "60", "0", "> Task :app:run", ":app:run", options=["--service"])
        self.until(lambda: self.job(s).get("serving"), "the service to be up")
        self.until_state(self.submit(a, "./gradlew", "0"), "succeeded")
        self.assertEqual(self.state(s), "running")

    def test_the_environment_of_the_job(self):
        code = ("import os, json; print('ENV', json.dumps({k: os.environ.get(k) for k in "
                "('GRADLE_QUEUE', 'GRADLE_OPTS', 'GRADLE_QUEUE_KOTLIN_DIR', 'SECRET')}))")
        a = self.project("a")
        self.configure(workers_max=5)
        out = self.gradleq("run", "--", sys.executable, "-c", code, cwd=a, SECRET="s3cret",
                           GRADLE_OPTS="-Xmx1g -Dorg.gradle.daemon=true").stdout
        env = json.loads(out.split("ENV ")[1])
        self.assertEqual(env["GRADLE_QUEUE"], "1")
        self.assertEqual(env["GRADLE_OPTS"], "-Xmx1g -Dorg.gradle.daemon=false -Dorg.gradle.workers.max=5")
        self.assertTrue(os.path.isdir(env["GRADLE_QUEUE_KOTLIN_DIR"]))
        self.assertEqual(env["SECRET"], "s3cret")
        for d, _, files in os.walk(self.home):
            for f in files:
                if f != "output.log":
                    with open(os.path.join(d, f), errors="replace") as fh:
                        self.assertNotIn("s3cret", fh.read(), f)

    def test_a_job_inside_a_job_does_not_wait_for_itself(self):
        a = self.project("a")
        r = self.gradleq("run", "--", sys.executable, GRADLEQ, "run", "--", "./gradlew", "0", "4", "inner", cwd=a)
        self.assertEqual(r.returncode, 4)
        self.assertIn("inner", r.stdout)
        self.assertEqual(len(self.jobs()), 0)

    def test_a_command_that_does_not_exist(self):
        r = self.gradleq("run", "--", "./no-such-thing", cwd=self.tmp)
        self.assertEqual(r.returncode, 127)
        self.assertIn("no-such-thing", r.stderr)

    def test_a_job_that_builds_elsewhere_too_waits_for_that_directory(self):
        a, b = self.project("a"), self.project("b")
        self.submit(b, "./gradlew", "2")
        self.until(lambda: "start b" in self.events(), "the build in b")
        outer = self.submit(a, sys.executable, GRADLEQ, "run", "-C", b, "--", "./gradlew", "2")
        self.until_state(outer, "running")
        self.until(lambda: self.events().count("start b") == 2, "the second build in b")
        self.assertEqual(self.events(), ["start b", "end b", "start b"])
        last = self.submit(b, "./gradlew", "0")
        self.until(lambda: self.job(last)["waiting"], "a reason")
        self.assertIn("in this directory", self.job(last)["waiting"])
        self.until_state(last, "succeeded")
        self.assertEqual(self.events(), ["start b", "end b"] * 3)

    def test_a_service_that_never_says_so_counts_as_started_after_a_while(self):
        a = self.project("a")
        service = self.submit(a, sys.executable, "-c", "import time; time.sleep(60)", options=["--service"],
                              GRADLE_QUEUE_TEST_SERVICE_SECONDS="1")
        self.until(lambda: self.job(service)["serving"], "the service")

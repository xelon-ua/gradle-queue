import re
import unittest

from gradle_queue import supervisor


class TaskTest(unittest.TestCase):
    def serves(self, command, line):
        return re.search(supervisor.serving_pattern(command.split()), line.encode(), re.M) is not None

    def test_the_last_task_says_that_a_service_is_up(self):
        self.assertTrue(self.serves("./gradlew :app:run", "> Task :app:run\n"))
        self.assertTrue(self.serves("./gradlew clean run", "> Task :app:run\n"))
        self.assertFalse(self.serves("./gradlew clean run", "> Task :clean\n"))
        self.assertFalse(self.serves("./gradlew :app:run", "> Task :app:runtimeJar\n"[:0] + "> Task :app:runKtlint\n"))
        self.assertFalse(self.serves("./gradlew :app:run", "> Task :app:run FAILED\n"))

    def test_the_value_of_an_option_is_not_a_task(self):
        for options in ("--mainClass MainKt", "--args serve", "-x lint", "-P x", "--tests Foo"):
            with self.subTest(options=options):
                self.assertTrue(self.serves(f"./gradlew :app:hotRun {options}", "> Task :app:hotRun\n"))

    def test_a_flag_has_no_value(self):
        for flag in ("--rerun-tasks", "--no-daemon", "-q", "-Pkey=value", "-Dkey", "--info"):
            with self.subTest(flag=flag):
                self.assertFalse(self.serves(f"./gradlew clean {flag} run", "> Task :clean\n"))
                self.assertTrue(self.serves(f"./gradlew clean {flag} run", "> Task :run\n"))

    def test_abbreviated_names(self):
        self.assertTrue(self.serves("./gradlew :app:hR", "> Task :app:hotRun\n"))
        self.assertFalse(self.serves("./gradlew :app:hR", "> Task :app:hotReload\n"[:-7] + "Swap\n"))

    def test_a_continuous_build_is_up_when_it_waits(self):
        self.assertTrue(self.serves("./gradlew test --continuous", "Waiting for changes to input files... (ctrl-d)\n"))


class KotlinDirTest(unittest.TestCase):
    def test_every_directory_has_a_daemon_of_its_own(self):
        names = {supervisor.kotlin_dir_name(d) for d in ("/w/shop/cart", "/w/shop-cart", "/w/shop_cart", "/w/" + "x" * 300)}
        self.assertEqual(len(names), 4)
        self.assertLess(max(map(len, names)), 120)

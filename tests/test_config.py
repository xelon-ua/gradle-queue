import json
import os
import tempfile
import unittest

from gradle_queue.config import Config, ConfigError


class ConfigTest(unittest.TestCase):
    def load(self, data=None, cores=14, ram_gb=64):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "config.json")
            if data is not None:
                with open(path, "w") as f:
                    f.write(data if isinstance(data, str) else json.dumps(data))
            return Config.load(path, cores=cores, ram_gb=ram_gb)

    def test_defaults_follow_the_hardware(self):
        big, small, tiny = self.load(), self.load(cores=12, ram_gb=32), self.load(cores=2, ram_gb=8)
        self.assertEqual((big.workers_max, big.budget_max), (8, 4))
        self.assertEqual((small.workers_max, small.budget_max), (7, 3))
        self.assertEqual((tiny.workers_max, tiny.budget_max), (1, 1))
        self.assertEqual((big.start_percent, big.pause_percent, big.settle_seconds), (70, 90, 20))
        self.assertEqual((big.budget_initial, big.budget_min, big.battery_max_running), (2, 1, 1))
        self.assertEqual(big.keep_processes, ["adb"])

    def test_initial_budget_fits_a_small_computer(self):
        self.assertEqual(self.load(cores=2, ram_gb=8).budget_initial, 1)

    def test_a_set_value_wins(self):
        c = self.load({"start_percent": 60, "workers_max": 4})
        self.assertEqual((c.start_percent, c.workers_max, c.pause_percent), (60, 4, 90))

    def test_the_watchdog_can_be_turned_off(self):
        self.assertEqual(self.load().silent_minutes, 10)
        self.assertEqual(self.load({"silent_minutes": 0}).silent_minutes, 0)

    def test_mistakes_are_named(self):
        for data, word in [
            ({"start_procent": 60}, "start_procent"),
            ({"start_percent": "60"}, "start_percent"),
            ({"start_percent": True}, "start_percent"),
            ({"start_percent": 95}, "pause_percent"),
            ({"budget_min": 3, "budget_max": 2}, "budget_max"),
            ({"budget_min": 0}, "budget_min"),
            ({"silent_minutes": -1}, "silent_minutes"),
            ({"job_minutes": 0}, "job_minutes"),
            ({"agent_env": "CLAUDECODE"}, "agent_env"),
            ({"agent_env": ["A'B"]}, "agent_env"),
            ("{", "config.json"),
            ("[]", "config.json"),
        ]:
            with self.subTest(data=data), self.assertRaisesRegex(ConfigError, word):
                self.load(data)

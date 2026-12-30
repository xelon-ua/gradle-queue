import os
import tempfile
import unittest

from gradle_queue import metrics
from gradle_queue.metrics import Reading, Readings


def reading(t, busy, idle, mem=40.0):
    return Reading(t=float(t), busy=busy, idle=idle, mem=mem)


class WindowTest(unittest.TestCase):
    def test_cpu_is_the_busy_share_and_memory_the_average(self):
        r = Readings("b", [reading(0, 0, 0, 30), reading(10, 300, 100, 50)])
        load = r.window(now=10, since=0, seconds=20)
        self.assertEqual((load.cpu, load.mem, load.span), (75.0, 40.0, 10.0))

    def test_readings_before_the_last_event_do_not_count(self):
        r = Readings("b", [reading(0, 0, 0), reading(10, 1000, 0), reading(12, 1000, 100), reading(14, 1000, 200)])
        load = r.window(now=14, since=10, seconds=20)
        self.assertEqual((load.cpu, load.span), (0.0, 4.0))

    def test_only_the_last_seconds_count(self):
        r = Readings("b", [reading(t, 100 * min(t, 10), 100 * max(0, t - 10)) for t in range(0, 41)])
        load = r.window(now=40, since=0, seconds=20)
        self.assertEqual((load.cpu, load.span), (0.0, 20.0))

    def test_a_window_is_long_enough_when_readings_come_unevenly(self):
        r = Readings("b", [reading(0, 0, 0), reading(19.4, 1, 1), reading(21.2, 2, 2)])
        self.assertGreaterEqual(r.window(now=21.3, since=0, seconds=20).span, 20)

    def test_readings_taken_by_somebody_else_a_moment_ago_are_long_enough_too(self):
        # Two supervisors in step: one always reads, the other always finds a reading that is 0.1 s old.
        r = Readings("b", [reading(t * 0.21, t, t) for t in range(0, 30)])
        self.assertGreaterEqual(r.window(now=29 * 0.21 + 0.12, since=0, seconds=2).span, 2)

    def test_a_counter_of_linux_that_goes_back_is_not_a_wrap(self):
        # proc(5): iowait may decrease.
        r = Readings("b", [reading(0, 1000, 5000), reading(2, 1800, 4990)])
        self.assertEqual(r.window(now=2, since=0, seconds=20).cpu, 100.0)

    def test_too_few_readings_give_no_load(self):
        self.assertIsNone(Readings("b", []).window(now=1, since=0, seconds=20))
        self.assertIsNone(Readings("b", [reading(1, 0, 0)]).window(now=1, since=0, seconds=20))

    def test_a_stale_window_gives_no_load(self):
        r = Readings("b", [reading(0, 0, 0), reading(10, 1, 1)])
        self.assertIsNone(r.window(now=16, since=0, seconds=20))

    def test_the_counters_of_macos_wrap_at_32_bits(self):
        r = Readings("b", [reading(0, 2**32 - 100, 0), reading(2, 200, 100)])
        self.assertEqual(r.window(now=2, since=0, seconds=20).cpu, 75.0)

    def test_readings_of_another_boot_or_from_the_future_are_dropped(self):
        old = Readings("b", [reading(5, 0, 0), reading(500, 1, 1)]).to_json()
        self.assertEqual(Readings.from_json(old, boot="other", now=6).items, [])
        self.assertEqual([r.t for r in Readings.from_json(old, boot="b", now=6).items], [5.0])
        self.assertEqual(Readings.from_json(None, boot="b", now=6).items, [])

    def test_old_readings_are_forgotten(self):
        r = Readings("b", [])
        for t in range(0, 300):
            r.add(reading(t, t, 0), keep=60)
        self.assertEqual(r.items[0].t, 239.0)


class RealTest(unittest.TestCase):
    def test_this_computer_can_be_read(self):
        a = metrics.read()
        for _ in range(3_000_000):
            pass
        b = metrics.read()
        self.assertGreater(b.t, a.t)
        self.assertGreaterEqual(b.busy + b.idle, a.busy + a.idle)
        self.assertTrue(1 < b.mem < 100, b.mem)
        self.assertTrue(metrics.boot_id())
        self.assertIn(metrics.on_battery(), (True, False))


class FakeTest(unittest.TestCase):
    def test_a_file_stands_in_for_the_computer(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write("83 41 battery\n")
        self.addCleanup(os.unlink, f.name)
        r = Readings("b", [])
        r.add(metrics.read_fake(f.name, None, now=1.0), keep=60)
        r.add(metrics.read_fake(f.name, r.items[-1], now=3.0), keep=60)
        load = r.window(now=3.0, since=0, seconds=20)
        self.assertAlmostEqual(load.cpu, 83, places=1)
        self.assertEqual(load.mem, 41)
        self.assertTrue(metrics.fake_battery(f.name))

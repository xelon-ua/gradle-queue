import unittest

from gradle_queue.decide import Job, Limits, Load, next_action, why_waiting

# ruff: noqa: B008

LIMITS = Limits(start_percent=70, pause_percent=90, budget=2, settle_seconds=20)


def q(id, dir="/d"):
    return Job(id=id, dir=dir + str(id), state="queued")


def r(id, started=None, dir="/d", **kw):
    return Job(id=id, dir=dir + str(id), state="running", started=started or id, **kw)


def p(id, started=None):
    return Job(id=id, dir="/d" + str(id), state="paused", started=started or id)


def load(cpu, mem=40, span=20):
    return Load(cpu=cpu, mem=mem, span=span)


class StartTest(unittest.TestCase):
    def act(self, jobs, ld=load(10), limits=LIMITS):
        return next_action(jobs, ld, limits)

    def test_free_computer_starts_at_once(self):
        self.assertEqual(self.act([q(1)], load(10, span=1)), ("start", 1))

    def test_no_reading_yet_waits(self):
        self.assertIsNone(self.act([q(1)], None))
        self.assertIsNone(self.act([q(1)], load(10, span=0.5)))

    def test_seventy_percent_is_still_fine_and_more_is_not(self):
        self.assertEqual(self.act([q(1)], load(70)), ("start", 1))
        self.assertIsNone(self.act([q(1)], load(70.1)))
        self.assertIsNone(self.act([q(1)], load(5, mem=71)))

    def test_the_oldest_starts_first(self):
        self.assertEqual(self.act([q(2), q(1)]), ("start", 1))

    def test_one_build_per_directory(self):
        same = Job(id=2, dir="/d1", state="queued")
        self.assertIsNone(self.act([r(1), same]))

    def test_a_busy_directory_does_not_hold_up_the_others(self):
        same = Job(id=2, dir="/d1", state="queued")
        self.assertEqual(self.act([r(1), same, q(3)]), ("start", 3))

    def test_a_second_build_waits_until_the_first_has_shown_its_weight(self):
        self.assertIsNone(self.act([r(1), q(2)], load(10, span=19)))
        self.assertEqual(self.act([r(1), q(2)], load(10, span=20)), ("start", 2))

    def test_the_budget_is_a_ceiling(self):
        self.assertIsNone(self.act([r(1), r(2), q(3)]))
        self.assertEqual(self.act([r(1), r(2), q(3)], limits=LIMITS._replace(budget=3)), ("start", 3))

    def test_a_started_service_takes_neither_directory_nor_budget(self):
        service = r(1, service=True, serving=True)
        same = Job(id=3, dir="/d1", state="queued")
        self.assertEqual(self.act([service, r(2), same]), ("start", 3))

    def test_a_service_that_is_still_building_takes_both(self):
        same = Job(id=2, dir="/d1", state="queued")
        self.assertIsNone(self.act([r(1, service=True), same]))
        self.assertIsNone(self.act([r(1, service=True), r(2), q(3)]))

    def test_nothing_starts_while_a_build_is_paused(self):
        self.assertIsNone(self.act([r(1), p(2), q(3)], load(80)))


class PauseTest(unittest.TestCase):
    def act(self, jobs, ld, limits=LIMITS):
        return next_action(jobs, ld, limits)

    def test_the_build_that_started_last_is_paused(self):
        self.assertEqual(self.act([r(1, started=50), r(2, started=40)], load(91)), ("pause", 1))
        self.assertEqual(self.act([r(1), r(2)], load(20, mem=91)), ("pause", 2))

    def test_ninety_percent_is_not_an_overload(self):
        self.assertIsNone(self.act([r(1), r(2)], load(90)))

    def test_a_short_spike_is_not_an_overload(self):
        self.assertIsNone(self.act([r(1), r(2)], load(100, span=19)))

    def test_a_lone_build_is_never_paused(self):
        self.assertIsNone(self.act([r(1)], load(100, mem=100)))
        self.assertIsNone(self.act([r(1), r(2, service=True, serving=True)], load(100)))
        self.assertIsNone(self.act([r(1), p(2)], load(100)))

    def test_a_service_is_never_paused(self):
        self.assertEqual(self.act([r(1), r(2, service=True)], load(100)), ("pause", 1))
        self.assertIsNone(self.act([r(1, service=True), r(2, service=True)], load(100)))

    def test_a_third_build_is_paused_too_when_one_was_not_enough(self):
        self.assertEqual(self.act([r(1), r(2), p(3)], load(95)), ("pause", 2))


class ResumeTest(unittest.TestCase):
    def test_after_the_load_has_fallen_the_oldest_comes_back_first(self):
        jobs = [r(1), p(2, started=9), p(3, started=8), q(4)]
        self.assertEqual(next_action(jobs, load(70), LIMITS), ("resume", 3))
        self.assertIsNone(next_action(jobs, load(75), LIMITS))
        self.assertIsNone(next_action(jobs, load(10, span=19), LIMITS))

    def test_a_paused_build_left_alone_is_resumed_whatever_the_load(self):
        self.assertEqual(next_action([p(2), q(4)], load(100, mem=99), LIMITS), ("resume", 2))
        self.assertEqual(next_action([p(2)], None, LIMITS), ("resume", 2))


class WhyTest(unittest.TestCase):
    def why(self, job, jobs, ld=load(10), limits=LIMITS):
        return why_waiting(job, jobs, ld, limits)

    def test_the_reason_is_the_one_that_holds_the_job(self):
        same = Job(id=2, dir="/d1", state="queued")
        self.assertIn("job 1 is running in this directory", self.why(same, [r(1), same]))
        self.assertIn("2 of 2 builds", self.why(q(3), [r(1), r(2), q(3)]))
        self.assertIn("job 2 is paused", self.why(q(3), [r(1), p(2), q(3)]))
        self.assertIn("cpu 83%", self.why(q(1), [q(1)], load(83)))
        self.assertIn("memory 75%", self.why(q(1), [q(1)], load(10, mem=75)))
        self.assertIn("job 1 is ahead", self.why(q(2), [q(1), q(2)]))
        self.assertIn("measuring", self.why(q(1), [q(1)], None))
        self.assertIn("settle", self.why(q(2), [r(1), q(2)], load(10, span=3)))

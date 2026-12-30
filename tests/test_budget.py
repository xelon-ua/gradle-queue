import unittest

from gradle_queue.budget import Run, fresh, record
from gradle_queue.config import Config

CFG = Config.defaults(cores=14, ram_gb=64)._replace(budget_max=4)
CALM = Run(load=55, full_seconds=60, paused=False)
BUSY = Run(load=80, full_seconds=60, paused=False)
PAUSED = Run(load=85, full_seconds=60, paused=True)


def after(*runs, state=None):
    state = state or fresh(CFG)
    for run in runs:
        state = record(state, run, CFG)
    return state


class BudgetTest(unittest.TestCase):
    def test_starts_at_two(self):
        self.assertEqual(fresh(CFG)["budget"], 2)

    def test_ten_calm_runs_add_a_build(self):
        self.assertEqual(after(*[CALM] * 9)["budget"], 2)
        grown = after(*[CALM] * 10)
        self.assertEqual((grown["budget"], grown["runs"]), (3, []))

    def test_one_busy_run_among_ten_keeps_the_budget(self):
        state = after(*[CALM] * 5, BUSY, *[CALM] * 9)
        self.assertEqual(state["budget"], 2)
        self.assertEqual(record(state, CALM, CFG)["budget"], 3)

    def test_the_threshold_itself_is_not_below_it(self):
        self.assertEqual(after(*[CALM._replace(load=70)] * 10)["budget"], 2)

    def test_regular_pauses_take_a_build_away(self):
        self.assertEqual(after(PAUSED, PAUSED)["budget"], 2)
        shrunk = after(PAUSED, CALM, CALM, PAUSED, CALM, PAUSED)
        self.assertEqual((shrunk["budget"], shrunk["runs"]), (1, []))

    def test_rare_pauses_do_not(self):
        self.assertEqual(after(*([PAUSED] + [BUSY] * 9) * 5)["budget"], 2)

    def test_bounds(self):
        self.assertEqual(after(*[PAUSED] * 30)["budget"], 1)
        self.assertEqual(after(*[CALM] * 100)["budget"], 4)

    def test_a_run_too_short_to_tell_is_ignored_unless_it_was_paused(self):
        self.assertEqual(after(*[CALM._replace(full_seconds=29)] * 20)["runs"], [])
        self.assertEqual(len(after(PAUSED._replace(full_seconds=0))["runs"]), 1)

    def test_a_stored_budget_is_brought_back_within_changed_bounds(self):
        state = dict(fresh(CFG), budget=4)
        self.assertEqual(record(state, BUSY, CFG._replace(budget_max=3))["budget"], 3)

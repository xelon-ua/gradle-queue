"""How many builds may run side by side, learned from how the computer copes with them.

The state is plain JSON: {"budget": 2, "runs": [[load, paused], ...], "why": "..."}. `runs` holds the
last builds that ran at the current budget.
"""

from typing import Any, Dict, NamedTuple

from .config import Config

WINDOW = 10
SHRINK_AT = 3
MIN_SECONDS = 30


class Run(NamedTuple):
    # Average load while as many builds as the budget allows were running, and for how long that was.
    load: float
    full_seconds: float
    paused: bool


def fresh(config: Config) -> Dict[str, Any]:
    return {"budget": config.budget_initial, "runs": [], "why": "starting value"}


def record(state: Dict[str, Any], run: Run, config: Config) -> Dict[str, Any]:
    """The state after one more finished build."""
    budget = max(config.budget_min, min(state["budget"], config.budget_max))
    runs = list(state["runs"]) if budget == state["budget"] else []
    why = state.get("why", "")
    if run.paused or run.full_seconds >= MIN_SECONDS:
        runs = (runs + [[round(run.load, 1), run.paused]])[-WINDOW:]
    pauses = sum(1 for _, paused in runs if paused)
    if pauses >= SHRINK_AT:
        if budget > config.budget_min:
            why = f"down from {budget}: {pauses} of the last {len(runs)} builds had to be paused"
            budget -= 1
        runs = []
    elif len(runs) == WINDOW and not pauses and all(load < config.start_percent for load, _ in runs):
        if budget < config.budget_max:
            why = f"up from {budget}: the last {WINDOW} builds stayed below {config.start_percent}%"
            budget += 1
        runs = []
    return {"budget": budget, "runs": runs, "why": why}

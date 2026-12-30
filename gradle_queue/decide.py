"""What the queue does next. Pure: no clock, no files, no processes.

Every supervisor computes the same answer from the same input, and only the supervisor of the job
that is named acts on it.
"""

from typing import FrozenSet, List, NamedTuple, Optional, Tuple

QUEUED, RUNNING, PAUSED = "queued", "running", "paused"
SUCCEEDED, FAILED, CANCELLED = "succeeded", "failed", "cancelled"
FINISHED = (SUCCEEDED, FAILED, CANCELLED)

START, PAUSE, RESUME = "start", "pause", "resume"

# With nothing running there is nobody whose weight is unknown: this much reading is enough.
MIN_SPAN = 1.0


class Job(NamedTuple):
    id: int
    dir: str
    state: str
    started: float = 0.0
    service: bool = False
    # A service whose task has started: no longer a build.
    serving: bool = False


class Load(NamedTuple):
    """Averages in percent, over the last `span` seconds since the last event."""

    cpu: float
    mem: float
    span: float

    @property
    def peak(self) -> float:
        return max(self.cpu, self.mem)


class Limits(NamedTuple):
    start_percent: float
    pause_percent: float
    # How many builds may run now: the budget, or less on battery.
    budget: int
    settle_seconds: float


def builds(jobs: List[Job], state: str) -> List[Job]:
    """Builds in a state, oldest start first. A service counts until its task has started."""
    return sorted((j for j in jobs if j.state == state and not j.serving), key=lambda j: (j.started, j.id))


def next_action(jobs: List[Job], load: Optional[Load], limits: Limits,
                held: FrozenSet[str] = frozenset()) -> Optional[Tuple[str, int]]:
    """`held`: directories in which a job builds besides its own."""
    running, paused = builds(jobs, RUNNING), builds(jobs, PAUSED)
    if paused and not running:
        return RESUME, paused[0].id
    if load is None:
        return None
    settled = load.span >= limits.settle_seconds
    if len(running) >= 2 and settled and load.peak > limits.pause_percent:
        pausable = [j for j in running if not j.service]
        return (PAUSE, pausable[-1].id) if pausable else None
    if load.peak > limits.start_percent or load.span < MIN_SPAN or (running and not settled):
        return None
    if paused:
        return RESUME, paused[0].id
    if len(running) >= limits.budget:
        return None
    job = next_queued(jobs, held)
    return (START, job.id) if job else None


def next_queued(jobs: List[Job], held: FrozenSet[str] = frozenset()) -> Optional[Job]:
    """The oldest queued job whose directory no build holds."""
    busy = held | {j.dir for j in builds(jobs, RUNNING) + builds(jobs, PAUSED)}
    return min((j for j in jobs if j.state == QUEUED and j.dir not in busy), key=lambda j: j.id, default=None)


def why_waiting(job: Job, jobs: List[Job], load: Optional[Load], limits: Limits,
                held: FrozenSet[str] = frozenset()) -> str:
    running, paused = builds(jobs, RUNNING), builds(jobs, PAUSED)
    for other in running + paused:
        if other.dir == job.dir:
            return f"job {other.id} is {other.state} in this directory"
    if job.dir in held:
        return "a job of another directory is building in this directory"
    if paused:
        return f"job {paused[0].id} is paused and goes first"
    if len(running) >= limits.budget:
        return f"{len(running)} of {limits.budget} builds are running"
    if load is None or load.span < MIN_SPAN:
        return "measuring the load"
    if load.peak > limits.start_percent:
        what = "cpu" if load.cpu >= load.mem else "memory"
        return f"the computer is busy: {what} {load.peak:.0f}%, starts at {limits.start_percent:.0f}% or less"
    if running and load.span < limits.settle_seconds:
        return "letting the build before it settle"
    first = next_queued(jobs, held)
    return f"job {first.id} is ahead" if first and first.id != job.id else "about to start"

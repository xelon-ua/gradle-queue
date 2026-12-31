# gradle-queue

One queue per computer for the Gradle builds of coding agents.

When several agents (Claude Code, Codex, Gemini CLI, Cursor...) work side by side, each in its own git
worktree, each starts Gradle whenever it likes. Together they take every core and all the memory: the
builds slow down, the computer overheats, and sometimes it runs out of memory and crashes.

With `gradle-queue` an agent runs `gradleq run -- ./gradlew test` instead of `./gradlew test`:

- **A free computer starts the build at once.** Above 70% CPU or memory it waits for its turn.
- **One build per directory.** Every git worktree is a directory of its own.
- **Overload pauses the build that started last** and resumes it when the load has fallen. A build that
  runs alone is never paused.
- **The number of parallel builds is learned** from how your computer copes with them.
- **A build that hangs is stopped.** After 10 minutes without a line of output its thread dumps go into the
  log, and the next build gets its turn.
- **A crash or a reboot never blocks the queue**, and cancelling a build leaves no process behind.
- **Agents cannot forget it.** A Gradle init script stops a build that an agent starts past the queue and
  prints the right command. Builds from your IDE and your terminal are not touched.

It needs macOS or Linux, Python 3.9 or newer (the one that comes with Apple's Command Line Tools is
enough) and nothing else. There is no service to run. Windows is not supported.

## Install

```bash
git clone https://github.com/xelon-ua/gradle-queue.git ~/.local/share/gradle-queue
~/.local/share/gradle-queue/bin/gradleq setup --agents
```

| What `setup` writes | |
|---|---|
| `~/.local/bin/gradleq` | a link to the command; the directory must be on `PATH` (`--bin-dir` picks another) |
| `~/.gradle/init.d/gradle-queue.init.gradle` | the guard that stops builds past the queue |
| with `--agents`: a marked block in `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`, `~/.gemini/GEMINI.md` | how to use the queue; only for the CLIs you have |

`--check` only tells what would change. Agents that are already running learn about the queue from the
guard, at their next build.

**Update:** `git -C ~/.local/share/gradle-queue pull`, then the same `setup` again.
**Remove:** `gradleq setup --remove`. Jobs and settings stay in `~/.gradle-queue`.

## Use

```
gradleq run -- ./gradlew test          wait for a turn, stream the output, exit with Gradle's code
gradleq submit -- ./gradlew build      the same in the background: prints the number of the job
gradleq submit --service -- ./gradlew :app:run
                                       a task that never ends by itself: a server, hot reload
gradleq status [JOB]                   the load, the budget, the jobs and what they wait for
gradleq log JOB [-f]                   the output
gradleq wait JOB [--timeout SECONDS]   exit with the job's code, or 75 when it still runs
gradleq cancel JOB...                  a queued job or a running one, with all its processes
gradleq watch [--every SECONDS]        all of it as a line of JSON every 2 seconds, for a user interface
```

```
$ gradleq status
load    cpu 64%, memory 58%; builds start at 70% or less, pause above 90%
builds  2 running, budget 2 (starting value)

  JOB  STATE         TIME  DIRECTORY                      COMMAND
   41  running      3m12s  ~/work/shop                    ./gradlew check
   42  running        48s  ~/work/shop/.worktrees/cart    ./gradlew :cart:test
   43  queued         20s  ~/work/shop/.worktrees/cart    ./gradlew :cart:lint
                           job 42 is running in this directory
```

- When the command that waits in `run` is killed, its job is cancelled, like a Gradle that was started
  directly. A build that should outlive its caller goes through `submit`.
- A script that calls Gradle is queued as a whole: `gradleq run -- tools/check.sh`. A `gradleq run`
  inside a job is part of that job and runs directly, once the directory it builds in is free.
- Exit codes of `run` and `wait`: the build's own; 124 it printed nothing for too long; 130 cancelled; 127 the
  command could not be started; 1 the job was closed after a crash or at its time limit; 75
  (`wait --timeout`) still running; 2 wrong usage.
- `--limit MINUTES` changes the time limit of one build. Services have none.
- `--silent-minutes MINUTES` changes how long one build may print nothing, 0 turns the check off. It is for
  builds that are quiet on purpose: a long test task without test logging, `--quiet`, or a script that sends the
  output of Gradle to a file. A service is watched only while it is still building.
- The output of a job, its command line and its directory are kept for 7 days in `~/.gradle-queue`, readable
  only by you, so keep secrets out of the command line. The environment is not written down (but for
  `AGENTSROOM_AGENT_ID`, shown as the agent of the job).

## Watch it from the menu bar

[gradle-queue-bar](https://github.com/xelon-ua/gradle-queue-bar) is a macOS app that shows the queue in the
menu bar: the load of the last minutes, the budget, what runs, what waits and why, the output of a job, and a
button to cancel it. It is a project of its own; the queue works the same without it.

Something else can be built on `gradleq watch`, on Linux too. It prints the whole queue as one JSON object per
line until its reader is gone. It writes nothing and does not take the lock of the queue, so watching never
gets in the way of a build, and with 20 jobs it takes 0.1 to 0.3% of a core. The fields are in
[docs/design.md](docs/design.md#watching).

## Configure

Nothing has to be configured. `~/.gradle-queue/config.json` holds what should differ, and is read again
while the queue works:

```json
{ "start_percent": 60, "budget_max": 3 }
```

| Setting | Default | |
|---|---|---|
| `start_percent` | 70 | a build starts at or below this load |
| `pause_percent` | 90 | above it the build that started last is paused |
| `settle_seconds` | 20 | how long the load is averaged, and the least time between two starts |
| `budget_initial` | 2 | how many builds may run side by side, before anything was learned |
| `budget_min`, `budget_max` | 1, by cores and memory | the bounds of learning; the same number twice pins the budget |
| `battery_max_running` | 1 | the most builds side by side on battery |
| `workers_max` | 60% of the cores | `org.gradle.workers.max` of a build that does not set its own |
| `job_minutes` | 120 | a build is stopped after this long, pauses not counted |
| `silent_minutes` | 10 | a build that prints nothing for this long counts as hung and is stopped, pauses not counted; 0 turns it off |
| `keep_days` | 7 | how long finished jobs are kept |
| `agent_env` | `CLAUDECODE`, `AGENTSROOM_AGENT_ID`, `CODEX_THREAD_ID`, `GEMINI_CLI`, `CURSOR_AGENT` | a build with one of these variables was started by an agent; run `gradleq setup` after a change |
| `keep_processes` | `adb` | programs shared by the whole computer, never paused or killed with a build |

The load is the higher of CPU use and memory use. Memory is what Activity Monitor calls "Memory Used" on
macOS, and everything but `MemAvailable` on Linux.

## Good to know

- **A pause frees the CPU, not the memory.** The memory stops growing, that is all.
- **A test that measures time can fail after a pause.** `gradleq status JOB` tells how often a build was
  paused.
- Queued builds run without the Gradle daemon, so their memory comes back when they end.
- The guard is a reminder, not a security boundary.

How it works inside, and why: [docs/design.md](docs/design.md).

## Develop

```bash
make check                  # lint and all tests, about half a minute
tests/run.py queue_pause    # the tests with this in their name
```

The tests use a fake `gradlew`, a fake load and a temporary home. Nothing outside of it is touched.

## License

[MIT](LICENSE)

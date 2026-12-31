# gradle-queue: design

## Why

Several coding agents work on one computer, each in its own git worktree, and each of them starts
Gradle builds and tests whenever it needs to. Together they take all the CPU and memory: every build
slows down, the computer overheats, and sometimes it runs out of memory and crashes.

`gradle-queue` gives the computer one shared queue for Gradle. It decides when a build may start, how
many builds may run side by side, and which one has to wait when the computer is overloaded.

## Goals

- An agent puts a Gradle command in the queue and gets back its output and its exit code.
- A free computer starts the command at once. A computer loaded above 70% makes it wait.
- One working directory never runs two builds at the same time. Every worktree is a directory of its own.
- An overloaded computer pauses the build that started last and resumes it later. A build that runs
  alone is never paused.
- The number of parallel builds (the budget) is learned from how the computer copes.
- A crash or a reboot never leaves the queue blocked, and neither does a build that hangs.
- It works the same for any agent CLI, and installs with nothing but Python 3.9 and git.

## Non-goals

- Spreading builds over several computers. Each computer has its own independent queue.
- Queueing the builds a person starts from an IDE or a terminal. They are not touched, but the load
  they cause is measured like any other.
- Windows. Pausing and locking rely on POSIX signals and `flock`.

## Approaches considered

1. **No central service (chosen).** Every job has a small supervisor process of its own. Supervisors
   agree through files and a lock. There is no service that can die and stop everybody, and upgrading
   the tool does not touch running builds.
2. **One daemon** (launchd, systemd). Easier to picture, but a crash or an upgrade of the daemon hits
   every build, and it has to adopt running builds again after a restart.
3. **An existing queue** such as `pueue`. It knows nothing about the load, so starting by load, pausing
   and the budget would still have to be written around it.

## How it works

```
agent ── gradleq run -- ./gradlew test
            │ writes the job, starts its supervisor, streams the log
            ▼
       supervisor (one per job, detached) ── every second:
            │   take the lock, drop dead jobs, read the load, ask decide.next_action()
            │   the answer names one job; only that job's supervisor acts on it
            ▼
       ./gradlew test   (own session, GRADLE_QUEUE_JOB=<token> in its environment)
```

`decide.next_action()` is a pure function of the jobs, the load, the limits and the budget. Every
supervisor computes the same answer, so no leader is needed.

### Load

The load is the higher of two numbers:

- **CPU**: the busy share of all cores;
- **memory**: on macOS what Activity Monitor calls "Memory Used" (app memory, wired and compressed),
  on Linux everything but `MemAvailable`.

Both are averaged over the last `settle_seconds` (20), counted only from the last event: a job that
started, finished, was paused or was resumed. So a build that has just started has 20 seconds to show
its weight before the next decision, and a short spike does not count. When nothing is running, one
second of readings is enough, and a job on a free computer starts almost at once.

### Starting, pausing, resuming

| Decision | When |
|---|---|
| start the oldest queued job whose directory is free | load ≤ `start_percent` (70), running builds < budget, nothing is paused |
| pause the build that started last | load > `pause_percent` (90) and at least two builds are running |
| resume the oldest paused build | load ≤ `start_percent`, or nothing else is running |

A job that waits for its directory does not hold up jobs of other directories.

Pausing sends `SIGSTOP` to every process of the build. The CPU is freed at once. The memory is not: it
stops growing, and the system may compress it. A test that measures wall-clock time can fail after a
pause.

A paused build wakes up for a tenth of a second every two seconds. Gradle keeps the locks of its shared
caches (`~/.gradle/caches`) until another build asks for them over UDP, and that build fails after a
minute without an answer ("Timeout waiting to lock journal cache"). A build that is simply stopped takes
the others down with it; this was seen with Gradle 9.9. The short moments are enough to hand a lock over.

The same goes for the queue's own lock, because a build may call `gradleq`. So a build is stopped only by
a supervisor that holds that lock: then nobody inside the build can be holding it.

### Budget

The budget is the number of builds that may run side by side. It starts at `budget_initial` (2), stays
between `budget_min` and `budget_max`, and is kept across reboots.

- Every finished build that ran for at least 30 seconds while the budget was full is remembered with
  the average load of that time, and with whether it was paused.
- The last 10 of them all stayed below `start_percent` and none was paused: the budget grows by one.
- 3 of the last 10 were paused: the budget shrinks by one.
- After a change the count starts again.

On battery at most `battery_max_running` (1) builds run, whatever the budget is.

### Processes of a build

A Gradle build is a client, a build JVM, a Kotlin daemon, test workers and whatever the tasks start.
They do not share a process group. A process belongs to a job when it is the command of the job or in its
process group, when the job's token is in its environment, when it descends from such a process, or when it
shares a process group with one. The environment alone is not enough: macOS hides that of its own programs,
a shell for one. The set is written down while the job runs, so processes that lose their parent are still
found. The supervisor of a job that was submitted from inside another job belongs to neither.

- Cancelling sends `SIGTERM`, waits 10 seconds, then sends `SIGKILL`.
- When a build ends, whatever it left behind is stopped the same way.
- `adb` is left alone: one adb server is shared by everything on the computer.
- A full disk or a computer that cannot start another process does not end a build. Its supervisor says so
  in `supervisor.log` and tries again a second later.

Every queued build runs without the Gradle daemon, so its memory is given back when it ends, and with at
most `workers_max` workers. Each directory has its own Kotlin daemon: a shared one would freeze or die
together with somebody else's build.

A build gets the environment `gradleq` was called with. `/usr/bin/python3` of macOS adds the paths of the
macOS SDK to it (`SDKROOT`, `CPATH`, `LIBRARY_PATH`); they are taken out again, because a build for iOS would
trip over them.

### Jobs inside jobs

A `gradleq run` inside a job is part of that job and starts at once: waiting for a turn would never end.
When it builds in another directory, that directory has to be free first, and is taken until the command
ends.

### Services

`--service` is for tasks that never end by themselves: a server, hot reload, `--continuous`. A service
waits for its turn like a build. When its task has started, it stops counting as a build: its directory
is free again, it is not paused, and it has no time limit. Gradle's output tells when that is: the header of
the last task on the command line, or that a continuous build waits for changes. A service that prints
neither, because of `--quiet` for one, counts as started after 15 minutes.

### Builds that hang

A build can hang without another line of output. A typical case is a Kotlin daemon that is stuck in garbage
collection after an `OutOfMemoryError`, while Gradle waits for it forever. So the supervisor watches the size of
`output.log`. When it has not changed for `silent_minutes` (10; `--silent-minutes` for one job; 0 turns it off):

1. Every JVM of the job is asked for a thread dump and a heap summary with `jcmd`, and the answers go into the
   output. The `jcmd` next to the JVM's own `java` comes first, then the one in `JAVA_HOME`, then `PATH`.
   Without any, the output says so.
2. The build is stopped with all its processes, as `gradleq cancel` does.
3. The job is `failed` with exit code 124, the code of `timeout`.

- A stuck JVM may never answer. All JVMs are asked at once, each question has 30 seconds, and a JVM that did not
  answer the first one is not asked the second. So the stop is held up for a minute at most. Cancelling the job
  ends the wait at once.
- Silence is measured like the running time of a build: neither a pause nor the sleep of the computer counts.
- Only the job's own JVMs are touched. They are known (see [Processes of a build](#processes-of-a-build)), and
  the Kotlin daemon is not shared with another directory.
- A service is watched from the first header of a Gradle task until the header of its own task. When it prints
  no headers, because of `--quiet` for one, nobody can tell a service that hangs from one that is up and has
  nothing to say. It is left alone, and counts as started after 15 minutes as before.
- A `gradleq run` inside a job that waits for another directory repeats what it waits for, often enough not to
  pass for a hang.
- Only what reaches `output.log` counts. A script that sends the output of Gradle to a file looks like a hang and
  needs `--silent-minutes`.

### Crashes

A supervisor holds a lock on its job for as long as it lives, and the kernel releases the lock when the
process dies. Anyone who looks at the queue and finds an unfinished job without a supervisor kills what
is left of the build and marks the job failed. That covers a killed supervisor and a reboot alike.

A build that runs longer than `job_minutes` (120, pauses not counted) is stopped.

Readings use a clock that stands still while the computer sleeps, so sleep counts neither as load nor as
running time.

### Watching

`gradleq watch` is what a user interface reads, such as
[gradle-queue-bar](https://github.com/xelon-ua/gradle-queue-bar). It is one process that prints a line of JSON
every `--every` seconds (2; from 0.5 to 60) and ends when nobody reads it any more. Asking `gradleq status`
as often would start Python each time and take the lock.

It only reads. Supervisors take readings of the load while there are jobs; without any, `watch` takes its own
and keeps them to itself. A job whose supervisor has died is shown as `lost`, and closed by the next `gradleq`
that works with the queue.

| Field | |
|---|---|
| `version` | 1; goes up when a field changes its meaning or goes away |
| `time` | when the line was made, in seconds since 1970, like all times here |
| `load` | `cpu` and `mem` in percent, averaged the way decisions are made; `null` before the second reading |
| `readings` | `[time, cpu, mem]` since the line before; the first line brings what the queue has, up to a minute |
| `limits` | `start_percent`, `pause_percent`, `settle_seconds`, and `budget`: how many builds may run now |
| `budget` | `budget`: what was learned, and `why` it changed last |
| `on_battery` | then `limits.budget` is lowered |
| `jobs` | the unfinished ones: the fields of `gradleq status JOB --json`, `output` (the path of the log), `lost` |
| `finished` | the last 20, newest first, with `output` |

The history of the load is up to the reader.

### Keeping agents in the queue

An init script in `~/.gradle/init.d` runs at the start of every Gradle build of the user. When the build
was started by an agent (an environment variable such as `CLAUDECODE` tells) and did not come from the
queue, the script stops it and prints the command to use instead. That works inside scripts and for any
agent CLI. A configuration cache entry does not get around it: Gradle records that the script read the
variable, and does not reuse the entry when the variable changes.

It is a guard rail against forgetting, not a security boundary.

## State

Everything is in `~/.gradle-queue` (`GRADLEQ_HOME`), readable by its owner only:

```
config.json              limits of this computer; what is missing is worked out from cores and memory
state/lock               the global lock, held for milliseconds
state/load.json          recent readings
state/budget.json        the budget and the runs it was learned from
state/active/<id>        one empty file per unfinished job
state/jobs/<id>/         job.json, output.log, supervisor.log, procs.json, lock files
```

The environment of a job may hold secrets. It is passed from process to process and never written down,
but for `AGENTSROOM_AGENT_ID`, which `gradleq status` shows as the agent of the job.
Finished jobs are removed after `keep_days` (7).

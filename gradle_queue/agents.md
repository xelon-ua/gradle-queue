## Gradle goes through the queue

Agents share this computer, so every Gradle command goes through `gradleq`, never directly:
`gradleq run -- ./gradlew <tasks>` instead of `./gradlew <tasks>`. Queue a script that calls Gradle the
same way: `gradleq run -- <script>`. This overrides a plain `./gradlew` in the docs of a project.

- `gradleq run` waits for a turn, streams the output and exits with Gradle's exit code. Waiting can outlast
  the time limit of a foreground command, and a killed `run` cancels its build. Run it in the background, or
  use `gradleq submit -- ./gradlew <tasks>`, which prints a job number, and then
  `gradleq wait JOB --timeout 300` (75: still running) and `gradleq log JOB`.
- Do other work while a job waits. `gradleq status` says what it waits for. Never start the same build
  twice, and cancel one that is no longer needed: `gradleq cancel JOB`.
- One build runs per directory. A git worktree is a directory of its own.
- A server, hot reload or `--continuous`: `gradleq submit --service -- ./gradlew :app:run`. Stop it with
  `gradleq cancel JOB`, not with `kill`.
- A build that prints nothing for a while (10 minutes by default) counts as hung: it is stopped with exit code
  124, and its log ends with thread dumps. For one that is quiet on purpose, or that writes its output to a
  file: `gradleq run --silent-minutes 40 -- ...`, 0 for no limit.
- A build can be paused while the computer is overloaded. When a test that measures time fails, look for
  pauses in `gradleq status JOB` before looking for a bug.

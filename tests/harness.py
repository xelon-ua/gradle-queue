"""A queue of its own in a temporary home, a fake load, and projects with a fake gradlew."""

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GRADLEQ = os.path.join(ROOT, "bin", "gradleq")

# ./gradlew <seconds> [exit code] [lines...]: notes its start and end in ../events, prints the lines.
GRADLEW = """#!{python}
import os, sys, time
name = os.path.basename(os.getcwd())
def note(what):
    with open(os.path.join(os.path.dirname(os.getcwd()), "events"), "a") as f:
        f.write("%s %s\\n" % (what, name))
note("start")
print("> Task :fake", flush=True)
for line in sys.argv[3:]:
    print(line, flush=True)
end = time.monotonic() + float(sys.argv[1])
while time.monotonic() < end:
    time.sleep(0.05)
note("end")
sys.exit(int(sys.argv[2]) if len(sys.argv) > 2 else 0)
"""


class QueueCase(unittest.TestCase):
    config = {}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.home = os.path.join(self.tmp, "home")
        os.mkdir(self.home)
        self.load_file = os.path.join(self.tmp, "load")
        self.load(10)
        self.configure(**self.config)
        self.clients = []
        self.addCleanup(self.stop_everything)

    def configure(self, **settings):
        settings = {"settle_seconds": 1, "budget_max": 4, "budget_initial": 2, "fake_load": self.load_file, **settings}
        with open(os.path.join(self.home, "config.json"), "w") as f:
            json.dump(settings, f)

    def load(self, cpu, mem=20, battery=False):
        with open(self.load_file + ".new", "w") as f:
            f.write(f"{cpu} {mem}{' battery' if battery else ''}\n")
        os.replace(self.load_file + ".new", self.load_file)

    def stop_everything(self):
        ids = [str(j["id"]) for j in self.jobs()]
        if ids:
            self.gradleq("cancel", *ids)
        for p in self.clients:
            if p.poll() is None:
                p.kill()
            p.communicate()

    def project(self, name):
        path = os.path.join(self.tmp, name)
        os.makedirs(path, exist_ok=True)
        gradlew = os.path.join(path, "gradlew")
        with open(gradlew, "w") as f:
            f.write(GRADLEW.format(python=sys.executable))
        os.chmod(gradlew, 0o755)
        return path

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GRADLE")}
        return {**env, "GRADLEQ_HOME": self.home, **extra}

    def gradleq(self, *args, cwd=None, check=False, **env):
        r = subprocess.run([sys.executable, GRADLEQ, *args], cwd=cwd or self.tmp, env=self.env(**env),
                           capture_output=True, text=True, timeout=60)
        if check and r.returncode != 0:
            self.fail(f"gradleq {args}: {r.returncode}\n{r.stdout}{r.stderr}")
        return r

    def submit(self, project, *command, options=(), **env):
        r = self.gradleq("submit", *options, "--", *(command or ("./gradlew", "0")), cwd=project, check=True, **env)
        return int(r.stdout)

    def client(self, project, *command, options=(), **env):
        """`gradleq run` in the background."""
        p = subprocess.Popen([sys.executable, GRADLEQ, "run", *options, "--", *command], cwd=project,
                             env=self.env(**env), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.clients.append(p)
        return p

    def job(self, id):
        return json.loads(self.gradleq("status", str(id), "--json", check=True).stdout)

    def jobs(self):
        return json.loads(self.gradleq("status", "--json", check=True).stdout)["jobs"]

    def state(self, id):
        """None while a `gradleq run` in the background has not made its job yet."""
        r = self.gradleq("status", str(id), "--json")
        return json.loads(r.stdout)["state"] if r.returncode == 0 else None

    def events(self):
        try:
            with open(os.path.join(self.tmp, "events")) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def until(self, check, what="", seconds=20):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if check():
                return
            time.sleep(0.1)
        state = self.gradleq("status", "--all").stdout
        self.fail(f"timed out waiting for {what or check}\nevents: {self.events()}\n{state}")

    def until_state(self, id, *states, seconds=20):
        self.until(lambda: self.state(id) in states, f"job {id} to be {states}", seconds)

    def supervisor_pid(self, id):
        return self.job(id)["supervisor"]

    def living(self, id):
        """Processes of a job that still run, asked from outside of the queue."""
        sys.path.insert(0, ROOT)
        from gradle_queue import procs
        with open(os.path.join(self.home, "state", "jobs", f"{id:06d}", "job.json")) as f:
            token = json.load(f)["token"]
        return procs.members(token, (), ())


__all__ = ["QueueCase", "GRADLEQ", "ROOT", "json", "os", "re", "signal", "subprocess", "sys", "time", "unittest"]

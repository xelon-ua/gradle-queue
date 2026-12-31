import contextlib
import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from gradle_queue import jvms, procs


class MainClassTest(unittest.TestCase):
    def test_names_the_jvm(self):
        for line, name in [
            ("java -Xmx1g -cp /x/gradle-daemon.jar org.gradle.launcher.daemon.bootstrap.GradleDaemon 9.9", "GradleDaemon"),
            ("java -Xmx64m -jar /w/gradle/wrapper/gradle-wrapper.jar --no-daemon test", "gradle-wrapper.jar"),
            ("java @/tmp/cp.txt -Dx=y worker.org.gradle.GradleWorkerMain 'Gradle Test Executor 1'", "GradleWorkerMain"),
            ("java --add-opens java.base/java.lang=ALL-UNNAMED a.Main", "Main"),
            ("java -version", "java"),
            ("", "java"),
        ]:
            with self.subTest(line=line):
                self.assertEqual(jvms.main_class(line.split()), name)


class DumpTest(unittest.TestCase):
    """A sleeping process passes for the JVM, and a script for jcmd."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.jvms = [self.jvm(), self.jvm()]
        self.environ = mock.patch.dict(os.environ, {"JAVA_HOME": self.tmp, "PATH": "/nowhere"})
        self.environ.start()
        self.addCleanup(self.environ.stop)
        # Next to the Python that passes for the JVM there may be a real jcmd: /usr/bin of Ubuntu.
        program = mock.patch.object(procs, "program", return_value="")
        program.start()
        self.addCleanup(program.stop)

    def jvm(self):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return procs.table()[p.pid]._replace(name="java")

    def jcmd(self, script):
        path = os.path.join(self.tmp, "bin", "jcmd")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(f"#!/bin/sh\n{script}\n")
        os.chmod(path, 0o755)

    def dump(self, processes=None, stop=lambda: False):
        log = io.BytesIO()
        jvms.dump(self.jvms if processes is None else processes, log, stop)
        return log.getvalue().decode()

    def test_every_jvm_is_asked_for_its_threads_and_its_memory(self):
        self.jcmd('echo "answer to $*"')
        out = self.dump()
        for p in self.jvms:
            self.assertIn(f"answer to {p.pid} Thread.print\n", out)
            self.assertIn(f"answer to {p.pid} GC.heap_info\n", out)

    def test_other_programs_are_left_alone(self):
        self.jcmd('echo "answer to $*"')
        out = self.dump([self.jvms[0]._replace(name="node")])
        self.assertNotIn("answer", out)
        self.assertIn("no JVM", out)

    def test_a_jvm_that_does_not_answer_holds_nobody_up(self):
        stuck, fine = self.jvms
        # The child of the script keeps the output open, as the real jcmd behind a wrapper would.
        child = f"/bin/sleep 61.{os.getpid()}"
        self.jcmd(f'echo "half of $*"; if [ "$1" = {stuck.pid} ]; then {child}; fi')
        began = time.monotonic()
        with mock.patch.object(jvms, "ANSWER_SECONDS", 2):
            out = self.dump()
        self.assertLess(time.monotonic() - began, 4, "it is asked once, and at the same time as the others")
        self.assertIn(f"half of {stuck.pid} Thread.print", out)
        self.assertRegex(out, rf"\({stuck.pid}\) gave no answer to Thread.print in 2 seconds")
        self.assertIn(f"half of {fine.pid} GC.heap_info", out)
        everything = subprocess.run(["/bin/ps", "-axo", "args="], capture_output=True, text=True).stdout.splitlines()
        self.assertFalse(child in everything, "the child of the script still runs")

    def test_it_can_be_interrupted(self):
        self.jcmd("/bin/sleep 60")
        began = time.monotonic()
        out = self.dump(stop=lambda: time.monotonic() - began > 0.5)
        self.assertLess(time.monotonic() - began, 5)
        self.assertNotIn("no answer", out)

    def test_without_a_jdk_it_says_why_there_is_no_dump(self):
        self.assertEqual(self.dump().count("there is no jcmd"), 2)

    def test_a_jcmd_that_cannot_be_started(self):
        self.jcmd("")
        with open(os.path.join(self.tmp, "bin", "jcmd"), "w") as f:
            f.write("#!/none/such\n")
        self.assertIn("could not start", self.dump())

    def test_the_jcmd_of_the_jvm_itself_comes_first(self):
        self.jcmd("")
        own = os.path.join(self.tmp, "own")
        os.mkdir(own)
        for name in ("java", "jcmd"):
            os.close(os.open(os.path.join(own, name), os.O_CREAT, 0o755))
        os.symlink(os.path.join(own, "java"), os.path.join(self.tmp, "java"))
        self.assertEqual(jvms.find_jcmd(os.path.join(self.tmp, "java")), os.path.join(own, "jcmd"))
        os.unlink(os.path.join(own, "jcmd"))
        self.assertEqual(jvms.find_jcmd(os.path.join(own, "java")), os.path.join(self.tmp, "bin", "jcmd"))
        with mock.patch.dict(os.environ, {"JAVA_HOME": "", "PATH": os.path.join(self.tmp, "bin")}):
            self.assertEqual(jvms.find_jcmd(""), os.path.join(self.tmp, "bin", "jcmd"))

    def test_a_jvm_that_has_just_ended(self):
        p = subprocess.Popen([sys.executable, "-c", ""])
        gone = procs.table().get(p.pid) or self.jvms[0]._replace(pid=p.pid)
        p.wait()
        self.jcmd('echo "no process $1"; exit 1')
        with contextlib.suppress(ProcessLookupError):
            self.assertIn(f"no process {p.pid}", self.dump([gone._replace(name="java")]))

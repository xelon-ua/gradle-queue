#!/usr/bin/env python3
"""Run the tests side by side, each in a process of its own: most of them mostly wait.

    tests/run.py                # all
    tests/run.py queue_pause    # those with this in their name
"""

import concurrent.futures
import os
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def names(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from names(item)
        else:
            yield item.id()


def run(name):
    start = time.monotonic()
    # A file and not a pipe: a process that a broken test leaves behind must not hold up the run.
    with tempfile.TemporaryFile() as out:
        code = subprocess.run([sys.executable, "-m", "unittest", name], cwd=ROOT, stdin=subprocess.DEVNULL,
                              stdout=out, stderr=out).returncode
        out.seek(0)
        return name, code, time.monotonic() - start, out.read().decode(errors="replace")


def main():
    wanted = sys.argv[1:]
    found = [n for n in names(unittest.defaultTestLoader.discover(os.path.join(ROOT, "tests"), top_level_dir=ROOT))
             if not wanted or any(w in n for w in wanted)]
    failed = 0
    with concurrent.futures.ThreadPoolExecutor(int(os.environ.get("TEST_JOBS", "8"))) as pool:
        for name, code, seconds, out in pool.map(run, found):
            if code:
                failed += 1
                print(f"FAILED {name} ({seconds:.1f}s)\n{out}")
    print(f"{len(found) - failed} of {len(found)} tests passed on Python {sys.version.split()[0]}")
    return 1 if failed or not found else 0


if __name__ == "__main__":
    sys.exit(main())

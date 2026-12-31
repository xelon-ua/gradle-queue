"""The part of `gradleq watch` that needs no queue."""

import os
import tempfile
import unittest
from unittest import mock

from gradle_queue import metrics
from gradle_queue.metrics import Reading
from gradle_queue.store import Store, new_record
from gradle_queue.watch import Watcher


class WatcherTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name)

    def test_a_long_interval_still_has_a_reading_in_every_line(self):
        watcher = Watcher(self.store, every=60)
        lines = []
        for i in range(4):
            with mock.patch.object(metrics, "clock", return_value=1000.0 + 60 * i), \
                    mock.patch.object(metrics, "read", return_value=Reading(1000.0 + 60 * i, 25.0 * i, 75.0 * i, 40.0)):
                lines.append(watcher.snapshot())
        self.assertEqual([[r[1:] for r in line["readings"]] for line in lines], [[], [[25.0, 40.0]], [[25.0, 40.0]],
                                                                                 [[25.0, 40.0]]])
        self.assertEqual(lines[3]["load"], {"cpu": 25.0, "mem": 40.0})

    def test_a_job_that_ends_during_the_look_is_shown_once(self):
        record = new_record(["./gradlew"], "/a", "/a", False, False, None, "", "secret")
        with self.store.lock():
            self.store.create(record)
            self.store.activate(record)
        watcher = Watcher(self.store, every=1)
        finished = self.store.finished

        def close_first(limit):
            with self.store.lock():
                self.store.close(record, "succeeded", "", 0)
            return finished(limit)

        with mock.patch.object(self.store, "finished", close_first):
            line = watcher.snapshot()
        self.assertEqual((len(line["jobs"]), line["finished"]), (1, []))
        line = watcher.snapshot()
        self.assertEqual((line["jobs"], [r["id"] for r in line["finished"]]), ([], [record["id"]]))
        self.assertEqual(line["finished"][0]["output"], os.path.join(self.store.state, "jobs", "000001", "output.log"))

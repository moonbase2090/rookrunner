# SPDX-License-Identifier: MIT

"""An idle worker finds queued runs through an index and waits longer between empty polls."""

import itertools
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

from execution_core.cli import call
from execution_core.worker import _QUEUED_ROWS, Worker


class IdlePollTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="idle-poll-")
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.state = self.root / "state"
        self.processes = []

    def tearDown(self):
        for process in self.processes:
            if process.poll() is None:
                process.terminate()
            process.communicate(timeout=5)
        self.tmp.cleanup()

    def start_worker(self):
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "execution_core",
                "--state",
                str(self.state),
                "worker",
                "--repository",
                str(self.repo),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.processes.append(process)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if process.poll() is not None:
                self.fail(process.communicate()[1].decode())
            try:
                self.rpc("worker.describe", {})
                return process
            except (OSError, ValueError):
                time.sleep(0.01)
        self.fail("worker did not become ready")

    def stop_worker(self, process):
        process.terminate()
        process.communicate(timeout=5)

    def rpc(self, method, params):
        reply = call(self.state, method, params)
        self.assertNotIn("error", reply, reply)
        return reply["result"]

    def submit(self, key, delay_ms=0):
        return self.rpc(
            "run.submit",
            {
                "version": 0,
                "submission_key": key,
                "backend": "development",
                "fixture": {"delay_ms": delay_ms},
            },
        )

    def fill_finished_runs(self, count):
        db = sqlite3.connect(self.state / "runs.sqlite3")
        try:
            with db:
                for index in range(count):
                    run_id = f"finished-{index}"
                    record = {"run_id": run_id, "state": "succeeded"}
                    db.execute(
                        "INSERT INTO runs(id, submission_key, request, record, log) "
                        "VALUES (?, ?, '{}', ?, ?)",
                        (run_id, run_id, json.dumps(record), b"x" * 4096),
                    )
        finally:
            db.close()

    def test_queued_lookup_uses_the_state_index_on_an_existing_database(self):
        worker = self.start_worker()
        self.stop_worker(worker)
        db = sqlite3.connect(self.state / "runs.sqlite3")
        try:
            with db:
                db.execute("DROP INDEX runs_state_sequence")
        finally:
            db.close()
        self.fill_finished_runs(50)
        # Reopening an older database adds the index.
        self.start_worker()
        db = sqlite3.connect(self.state / "runs.sqlite3")
        try:
            plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + _QUEUED_ROWS)]
        finally:
            db.close()
        self.assertTrue(any("USING INDEX runs_state_sequence" in step for step in plan), plan)
        self.assertFalse(any(step.startswith("SCAN runs") for step in plan), plan)

    def test_idle_worker_polls_less_often_the_longer_it_stays_idle(self):
        reads = []

        def trace(statement):
            if statement == _QUEUED_ROWS:
                reads.append(time.monotonic())

        # Count the idle polls of a worker in this process through SQLite's trace hook.
        idle = Worker(self.repo, self.root / "idle-state")
        idle.start()
        try:
            idle.db.set_trace_callback(trace)
            time.sleep(6)
            idle.db.set_trace_callback(None)
        finally:
            idle.close()
        self.assertTrue(reads)
        span = reads[-1] - reads[0]
        # A fixed 20 ms wait polls about 50 times a second, about 300 times in 6 s.
        self.assertLess(len(reads), 30, len(reads))
        gaps = [b - a for a, b in itertools.pairwise(reads)]
        self.assertGreater(max(gaps), 0.5, gaps)
        self.assertGreater(span, 4, span)

    def test_submission_wakes_an_idle_worker_without_waiting_out_the_idle_wait(self):
        self.start_worker()
        # Let the idle wait grow to its maximum before submitting.
        time.sleep(4)
        delays = []
        for index in range(3):
            started = time.monotonic()
            run = self.submit(f"wake-{index}")
            deadline = started + 5
            while True:
                record = self.rpc("run.get", {"run_id": run["run_id"]})
                if record["state"] != "queued":
                    break
                if time.monotonic() > deadline:
                    self.fail("submitted run stayed queued")
                time.sleep(0.005)
            delays.append(time.monotonic() - started)
            time.sleep(4)
        # Without the wake-up, a slot waiting 1 s picks up a run after up to 1 s.
        self.assertLess(max(delays), 0.5, delays)


if __name__ == "__main__":
    unittest.main()

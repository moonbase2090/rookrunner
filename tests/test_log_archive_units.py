# SPDX-License-Identifier: MIT

"""In-process checks of the log archive's smaller paths.

`test_log_archive` drives real worker processes end to end. These tests run
the worker, the archive client, the journal reader and the dashboard in this
process, against the same fake S3 server, to cover each branch directly.
"""

import base64
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from execution_core.cli import call
from execution_core.dashboard import Dashboard
from execution_core.log_archive import ArchiveError, LogArchive, journal_window, make_config
from execution_core.worker import Worker, cursor
from test_log_archive import BUCKET, READER, WRITER, start_fake_s3, write_credentials

# 2026-12-11T00:00:00Z
DAY = 1796947200


def fake_journalctl(directory, script):
    path = Path(directory) / "journalctl"
    path.write_text("#!/bin/sh\n" + script)
    path.chmod(0o755)
    return str(directory)


class JournalWindowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="journal-")
        self.bin = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def window(self, script, **kwargs):
        path = fake_journalctl(self.bin, script) if script is not None else str(self.bin)
        with mock.patch.dict(os.environ, {"PATH": f"{path}:/usr/bin:/bin"}):
            return journal_window(
                4242,
                kwargs.pop("started", "2026-12-11T00:00:00Z"),
                kwargs.pop("finished", "2026-12-11T00:00:05Z"),
                **kwargs,
            )

    def test_reads_the_worker_pid_for_the_run_window(self):
        data, note = self.window('echo "$@"\n')
        self.assertEqual(
            data.decode().split(),
            [
                "_PID=4242",
                f"--since=@{DAY}",
                f"--until=@{DAY + 6}",
                "--output=short-iso",
                "--no-pager",
                "--quiet",
            ],
        )
        self.assertIsNone(note)

    def test_a_missing_journalctl_is_a_note(self):
        if Path("/usr/bin/journalctl").exists() or Path("/bin/journalctl").exists():
            self.skipTest("this host has journalctl in /usr/bin or /bin")
        self.assertEqual(self.window(None), (b"", "journalctl is not installed"))

    def test_a_failed_journalctl_is_a_note(self):
        self.assertEqual(self.window("echo partial\nexit 3\n"), (b"", "journalctl exited 3"))

    def test_long_output_keeps_its_end(self):
        data, note = self.window("printf 'aaaaabbbbbccccc'\n", max_bytes=5)
        self.assertEqual((data, note), (b"ccccc", "kept the last 5 bytes"))

    def test_a_run_without_times_reads_nothing(self):
        self.assertEqual(
            self.window('echo "$@"\n', started=None), (b"", "run has no start or finish time")
        )
        self.assertEqual(
            self.window('echo "$@"\n', finished="not a time"),
            (b"", "run has no start or finish time"),
        )

    def test_a_slow_journalctl_is_a_note(self):
        def slow(*_args, **_kwargs):
            raise subprocess.TimeoutExpired("journalctl", 10)

        data, note = journal_window(1, "2026-12-11T00:00:00Z", "2026-12-11T00:00:01Z", run=slow)
        self.assertEqual((data, note), (b"", "journalctl did not finish: TimeoutExpired"))


class ArchiveClientTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="archive-client-")
        root = Path(self.tmp.name)
        self.s3 = start_fake_s3()
        endpoint = f"http://127.0.0.1:{self.s3.server_address[1]}"
        self.archive = LogArchive(
            make_config(
                endpoint,
                BUCKET,
                str(write_credentials(root / "w.json", WRITER)),
                read_credentials=str(write_credentials(root / "r.json", READER)),
            )
        )

    def tearDown(self):
        self.s3.shutdown()
        self.s3.server_close()
        self.tmp.cleanup()

    def store(self, run_id, manifest):
        body = manifest if isinstance(manifest, bytes) else json.dumps(manifest).encode()
        self.s3.store["objects"][f"runs/{run_id}/manifest.json"] = body

    def test_a_good_manifest_is_returned(self):
        self.store("r1", {"format": 1, "record": {"run_id": "r1"}, "output_bytes": 4})
        self.assertEqual(self.archive.manifest("r1")["output_bytes"], 4)

    def test_a_manifest_that_is_not_a_run_copy_is_refused(self):
        cases = {
            "not JSON": b"{",
            "not a run copy": {"format": 2, "record": {"run_id": "r1"}, "output_bytes": 4},
        }
        for name, manifest in {
            **cases,
            "other run": {"format": 1, "record": {"run_id": "r2"}, "output_bytes": 4},
            "negative size": {"format": 1, "record": {"run_id": "r1"}, "output_bytes": -1},
            "size not int": {"format": 1, "record": {"run_id": "r1"}, "output_bytes": "4"},
            "record not object": {"format": 1, "record": [], "output_bytes": 4},
        }.items():
            with self.subTest(name):
                self.store("r1", manifest)
                expected = "not JSON" if name == "not JSON" else "not a run copy"
                with self.assertRaisesRegex(ArchiveError, expected):
                    self.archive.manifest("r1")

    def test_an_oversized_manifest_is_refused_before_parsing(self):
        self.store("r1", b" " * ((1 << 20) + 1))
        with self.assertRaisesRegex(ArchiveError, "too large"):
            self.archive.manifest("r1")

    def test_a_run_id_that_could_escape_its_folder_names_no_object(self):
        for run_id in ("../other", "a/b", "", "x" * 129):
            with self.subTest(run_id), self.assertRaisesRegex(ArchiveError, "cannot name"):
                self.archive.key(run_id, "output.log")

    def test_a_refused_read_is_an_error_not_a_missing_object(self):
        self.archive.put("k", b"data", "text/plain")
        writer_only = LogArchive(
            make_config(
                self.archive.config.endpoint,
                BUCKET,
                str(write_credentials(Path(self.tmp.name) / "w2.json", WRITER)),
            )
        )
        with self.assertRaisesRegex(ArchiveError, "HTTP 403"):
            writer_only.get("k")

    def test_an_unreachable_endpoint_is_an_error_without_the_secret(self):
        self.s3.shutdown()
        self.s3.server_close()
        with self.assertRaises(ArchiveError) as caught:
            self.archive.put("k", b"x", "text/plain")
        self.assertNotIn(WRITER.secret_access_key, str(caught.exception))
        self.s3 = start_fake_s3()


class InProcessWorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="archive-worker-")
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.state = self.root / "state"
        self.s3 = start_fake_s3()
        self.config = make_config(
            f"http://127.0.0.1:{self.s3.server_address[1]}",
            BUCKET,
            str(write_credentials(self.root / "w.json", WRITER)),
            read_credentials=str(write_credentials(self.root / "r.json", READER)),
        )
        self.worker = None
        self.thread = None

    def tearDown(self):
        self.stop_worker()
        self.s3.shutdown()
        self.s3.server_close()
        self.tmp.cleanup()

    def start_worker(self, archive=True):
        self.worker = Worker(self.repo, self.state, log_archive=self.config if archive else None)
        self.thread = threading.Thread(target=self.worker.serve, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                call(self.state, "worker.describe", {})
                return self.worker
            except (OSError, ValueError):
                time.sleep(0.01)
        self.fail("worker did not become ready")

    def stop_worker(self):
        if self.worker is None:
            return
        self.worker.stop.set()
        self.worker.archive_wake.set()
        if self.worker.server is not None:
            self.worker.server.close()
        self.thread.join(timeout=10)
        self.worker = None

    def rpc(self, method, params):
        reply = call(self.state, method, params)
        self.assertNotIn("error", reply, reply)
        return reply["result"]

    def submit(self, key, **fixture):
        return self.rpc(
            "run.submit",
            {"version": 0, "submission_key": key, "backend": "development", "fixture": fixture},
        )

    def wait_for(self, predicate, what):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.02)
        self.fail(f"timed out waiting for {what}")

    def archive_rows(self):
        with sqlite3.connect(self.state / "runs.sqlite3") as db:
            return {
                row[0]: row[1:]
                for row in db.execute(
                    "SELECT run_id, state, attempts, next_at, error, generation FROM log_archive"
                )
            }

    def describe(self):
        return self.rpc("worker.describe", {})["log_archive"]

    def test_a_finished_run_is_uploaded_once(self):
        self.start_worker()
        run = self.submit("one", exit_code=1, output="oops\n")
        self.wait_for(lambda: self.describe()["archived"] == 1, "the copy")
        state, attempts, _next, error, generation = self.archive_rows()[run["run_id"]]
        self.assertEqual((state, attempts, error, generation), ("archived", 0, None, 0))
        objects = self.s3.store["objects"]
        self.assertEqual(objects[f"runs/{run['run_id']}/output.log"], b"oops\n")

    def test_a_failed_upload_backs_off_and_keeps_its_error(self):
        self.s3.store["fail_puts"] = True
        self.start_worker()
        run = self.submit("two", exit_code=0, output="fine\n")
        before = time.time()
        self.wait_for(lambda: self.describe()["retrying"] == 1, "the retry")
        state, attempts, next_at, error, _gen = self.archive_rows()[run["run_id"]]
        self.assertEqual((state, attempts), ("pending", 1))
        self.assertIn("HTTP 500", error)
        # The first retry waits 30 s; nothing is retried in a tight loop.
        self.assertGreaterEqual(next_at, before + 29)
        self.assertEqual(self.describe()["archived"], 0)

    def test_a_copy_owed_for_a_run_that_is_gone_is_dropped(self):
        worker = self.start_worker()
        with worker.guard, worker.db:
            worker.db.execute(
                "INSERT INTO log_archive (run_id, state, next_at) VALUES ('ghost', 'pending', 0)"
            )
        worker.archive_wake.set()
        self.wait_for(lambda: "ghost" not in self.archive_rows(), "the orphan row to go")
        self.assertEqual(self.s3.store["objects"], {})

    def test_a_second_terminal_save_owes_a_new_copy(self):
        worker = self.start_worker()
        run = self.submit("three", exit_code=0, output="x\n")
        self.wait_for(lambda: self.describe()["archived"] == 1, "the first copy")
        with worker.guard, worker.db:
            record = worker.get(run["run_id"])
            record["cleanup"] = "confirmed_no_external_resources"
            worker.save(record)
        rows = self.wait_for(
            lambda: (r := self.archive_rows()[run["run_id"]])[0] == "archived" and r[4] == 1 and r,
            "the second copy",
        )
        self.assertEqual(rows[4], 1)

    def test_archived_log_pages_and_cursors(self):
        self.start_worker()
        empty = self.submit("empty", exit_code=1, output="")
        full = self.submit("full", exit_code=1, output="abcdef")
        self.wait_for(lambda: self.describe()["archived"] == 2, "both copies")
        self.stop_worker()
        shutil.rmtree(self.state)
        self.start_worker()
        page = self.rpc("run.logs", {"run_id": empty["run_id"]})
        self.assertEqual((page["data_base64"], page["end_of_stream"]), ("", True))
        first = self.rpc("run.logs", {"run_id": full["run_id"], "limit": 4})
        self.assertEqual(base64.b64decode(first["data_base64"]), b"abcd")
        self.assertFalse(first["end_of_stream"])
        rest = self.rpc("run.logs", {"run_id": full["run_id"], "cursor": first["next_cursor"]})
        self.assertEqual(
            (base64.b64decode(rest["data_base64"]), rest["end_of_stream"]), (b"ef", True)
        )
        foreign = call(
            self.state, "run.logs", {"run_id": empty["run_id"], "cursor": first["next_cursor"]}
        )
        self.assertEqual(foreign["error"]["data"]["kind"], "CURSOR_EXPIRED")
        self.assertIn("another query", foreign["error"]["message"])
        past = call(
            self.state,
            "run.logs",
            {"run_id": full["run_id"], "cursor": cursor("logs", full["run_id"], 7)},
        )
        self.assertEqual(past["error"]["data"]["kind"], "CURSOR_EXPIRED")
        self.assertIn("exceeds available output", past["error"]["message"])

    def test_dashboard_open_run_shows_a_note_for_an_unknown_run(self):
        self.start_worker(archive=False)
        board = Dashboard(str(self.state))
        board.open_run("nobody")
        self.assertEqual(board.screen, "queue")
        self.assertTrue(any("RUN_NOT_FOUND" in note for note in board.notes), board.notes)

    def test_dashboard_open_run_shows_the_run_and_its_log(self):
        self.start_worker(archive=False)
        run = self.submit("shown", exit_code=4, output="the log line\n")
        self.wait_for(
            lambda: self.rpc("run.get", {"run_id": run["run_id"]})["state"] == "failed", "failure"
        )
        board = Dashboard(str(self.state))
        board.open_run(run["run_id"])
        self.assertEqual((board.screen, board.detail["run_id"]), ("detail", run["run_id"]))
        self.assertIn("the log line", board.render())


if __name__ == "__main__":
    unittest.main()

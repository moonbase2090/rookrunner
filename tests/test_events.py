# SPDX-License-Identifier: MIT

import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid

from execution_core import run as run_mod
from execution_core.cli import call
from execution_core.commands import register_mask
from execution_core.events import (
    MAX_LOG_LINE_BYTES,
    MAX_TEST_NAME_CHARS,
    EventBus,
    TestProgressParser,
)
from execution_core.protocol import Fault, canonical
from schema_support import validate_response, validator


def _open_subscribe(state, params=None):
    sock = socket.socket(socket.AF_UNIX)
    sock.settimeout(5.0)
    sock.connect(str(Path(state) / "worker.sock"))
    req = {"jsonrpc": "2.0", "id": 1, "method": "events.subscribe"}
    if params is not None:
        req["params"] = params
    sock.sendall((canonical(req) + "\n").encode())
    stream = sock.makefile("rb")
    first = json.loads(stream.readline().decode("utf-8"))
    return sock, stream, first


class TestProgressParserTests(unittest.TestCase):
    def test_cargo_test_and_ansi_stripping(self):
        parser = TestProgressParser()
        self.assertEqual(
            parser.feed_line("     Running unittests src/lib.rs (target/debug/deps/foo)"), []
        )
        self.assertEqual(
            parser.feed_line("test \x1b[32malpha::one\x1b[0m ... \x1b[32mok\x1b[0m"),
            [("test.passed", {"name": "alpha::one", "suite": "src/lib.rs"})],
        )
        self.assertEqual(
            parser.feed_line("test alpha::two ... FAILED"),
            [("test.failed", {"name": "alpha::two", "suite": "src/lib.rs"})],
        )
        self.assertEqual(
            parser.feed_line("test alpha::three ... ignored"),
            [("test.skipped", {"name": "alpha::three", "suite": "src/lib.rs"})],
        )
        self.assertEqual(
            parser.feed_line("test result: ok. 1 passed; 1 failed; 1 ignored; 0 measured"),
            [],
        )

    def test_nextest_pytest_go_unittest_tap_and_shell(self):
        parser = TestProgressParser()
        self.assertEqual(
            parser.feed_line("        PASS [   0.042s] bright::pane render_ok"),
            [("test.passed", {"name": "render_ok", "suite": "bright::pane", "duration_ms": 42})],
        )
        self.assertEqual(
            parser.feed_line("tests/test_api.py::test_auth PASSED [ 50%]"),
            [("test.passed", {"name": "tests/test_api.py::test_auth"})],
        )
        self.assertEqual(
            parser.feed_line("tests/test_api.py::test_fail FAILED"),
            [("test.failed", {"name": "tests/test_api.py::test_fail"})],
        )
        self.assertEqual(
            parser.feed_line("tests/test_api.py::test_skip SKIPPED"),
            [("test.skipped", {"name": "tests/test_api.py::test_skip"})],
        )
        self.assertEqual(
            parser.feed_line("=== RUN   TestSocket"),
            [("test.started", {"name": "TestSocket"})],
        )
        self.assertEqual(
            parser.feed_line("--- PASS: TestSocket (0.12s)"),
            [("test.passed", {"name": "TestSocket", "duration_ms": 120})],
        )
        self.assertEqual(
            parser.feed_line("--- FAIL: TestBad (0.05s)"),
            [("test.failed", {"name": "TestBad", "duration_ms": 50})],
        )
        self.assertEqual(
            parser.feed_line("test_a (tests.test_mod.Suite) ... ok"),
            [("test.passed", {"name": "test_a (tests.test_mod.Suite)"})],
        )
        self.assertEqual(
            parser.feed_line("test_b (tests.test_mod.Suite) ... ERROR"),
            [("test.failed", {"name": "test_b (tests.test_mod.Suite)"})],
        )
        self.assertEqual(
            parser.feed_line("ok 1 - tap passes"),
            [("test.passed", {"name": "tap passes"})],
        )
        self.assertEqual(
            parser.feed_line("ok 2 - tap skipped # SKIP no docker"),
            [("test.skipped", {"name": "tap skipped # SKIP no docker"})],
        )
        self.assertEqual(
            parser.feed_line("not ok 3 - tap fails"),
            [("test.failed", {"name": "tap fails"})],
        )
        self.assertEqual(
            parser.feed_line("ok   installed monitor path"),
            [("test.passed", {"name": "installed monitor path"})],
        )
        self.assertEqual(
            parser.feed_line("FAIL  installed monitor path"),
            [("test.failed", {"name": "installed monitor path"})],
        )

    def test_long_names_and_nul_are_bounded(self):
        parser = TestProgressParser()
        long_name = "a" * (MAX_TEST_NAME_CHARS + 200)
        parsed = parser.feed_line(f"test {long_name}\x00 ... ok")
        self.assertEqual(len(parsed), 1)
        self.assertEqual(len(parsed[0][1]["name"]), MAX_TEST_NAME_CHARS)
        self.assertNotIn("\x00", parsed[0][1]["name"])


class EventBusTests(unittest.TestCase):
    def test_ring_cursor_replay_and_expiry(self):
        bus = EventBus(ring_size=5, max_subscribers=4, subscriber_queue=8)
        run_id = str(uuid.uuid4())
        for index in range(8):
            bus.publish(
                "step.started", run_id=run_id, repository="acme/repo", data={"index": index}
            )
        # Ring now holds seq 4..8 (oldest=4). after_seq=3 is exact boundary (no gap).
        sub, snap = bus.subscribe(after_seq=3)
        self.assertEqual(snap["seq"], 8)
        self.assertEqual([e["seq"] for e in snap["events"]], [4, 5, 6, 7, 8])
        bus.unsubscribe(sub)

        with self.assertRaises(Fault) as older:
            bus.subscribe(after_seq=2)
        self.assertEqual(older.exception.kind, "CURSOR_EXPIRED")

        with self.assertRaises(Fault) as ahead:
            bus.subscribe(after_seq=9)
        self.assertEqual(ahead.exception.kind, "CURSOR_EXPIRED")

    def test_filtering_and_include_logs_default_false(self):
        bus = EventBus()
        run_a = str(uuid.uuid4())
        run_b = str(uuid.uuid4())
        sub_default, _ = bus.subscribe(run_id=run_a)
        sub_logs, _ = bus.subscribe(run_id=run_a, include_logs=True)
        sub_repo, _ = bus.subscribe(repository="acme/b")

        bus.publish("run.started", run_id=run_a, repository="acme/a", data={"job_id": "check"})
        bus.publish("run.started", run_id=run_b, repository="acme/b", data={"job_id": "check"})
        bus.emit_log_line(
            run_id=run_a,
            repository="acme/a",
            job_id="check",
            step_index=0,
            step_name="Test",
            line="test smoke::works ... ok",
        )
        bus.emit_log_line(
            run_id=run_a,
            repository="acme/a",
            job_id="check",
            step_index=0,
            step_name="Test",
            line="plain line " + ("x" * (MAX_LOG_LINE_BYTES + 100)),
        )

        # Default subscriber sees run.started + test.passed, NOT log.line.
        seen_default = []
        while True:
            kind, ev = sub_default.pop(timeout=0.05)
            if kind != "event":
                break
            seen_default.append(ev["type"])
        self.assertEqual(seen_default, ["run.started", "test.passed"])

        # include_logs=True subscriber sees log.line (bounded to MAX_LOG_LINE_BYTES) + test.passed.
        seen_logs = []
        while True:
            kind, ev = sub_logs.pop(timeout=0.05)
            if kind != "event":
                break
            seen_logs.append(ev)
        self.assertEqual(
            [e["type"] for e in seen_logs], ["run.started", "log.line", "test.passed", "log.line"]
        )
        self.assertLessEqual(len(seen_logs[-1]["data"]["line"].encode("utf-8")), MAX_LOG_LINE_BYTES)

        # Repo-filtered subscriber only sees run_b.
        kind, ev = sub_repo.pop(timeout=0.05)
        self.assertEqual(kind, "event")
        self.assertEqual(ev["run_id"], run_b)

        progress = bus.progress(run_a)
        self.assertEqual(progress["tests"], {"passed": 1, "failed": 0, "skipped": 0})
        self.assertEqual(progress["current_test"], "smoke::works")

        bus.unsubscribe(sub_default)
        bus.unsubscribe(sub_logs)
        bus.unsubscribe(sub_repo)

    def test_slow_subscriber_drops_with_cursor_expired_without_blocking(self):
        bus = EventBus(max_subscribers=2, subscriber_queue=3)
        slow, _ = bus.subscribe()
        fast, _ = bus.subscribe()
        with self.assertRaises(Fault) as full:
            bus.subscribe()
        self.assertEqual(full.exception.kind, "QUEUE_FULL")

        run_id = str(uuid.uuid4())
        received_fast = []
        for idx in range(6):
            bus.publish("step.started", run_id=run_id, data={"index": idx})
            kind, ev = fast.pop(timeout=0.1)
            self.assertEqual(kind, "event")
            received_fast.append(ev["seq"])
        self.assertEqual(len(received_fast), 6)

        kind, reason = slow.pop(timeout=0.1)
        self.assertEqual((kind, reason), ("closed", "CURSOR_EXPIRED"))
        bus.unsubscribe(slow)
        bus.unsubscribe(fast)
        self.assertEqual(bus.subscriber_count(), 0)

    def test_status_view_enriches_running_run_with_live_progress(self):
        from execution_core.worker import Worker

        with tempfile.TemporaryDirectory(prefix="rr-status-prog-") as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            state = root / "state"
            worker = Worker(repo, state)
            worker.start()
            worker.stop.set()
            worker.scheduler.join(timeout=5)
            worker.stop.clear()
            try:
                run_id = str(uuid.uuid4())
                started = "2026-10-09T00:00:00.000000+00:00"
                record = {
                    "run_id": run_id,
                    "worker_id": worker.worker_id,
                    "submission_key": "live-progress-test",
                    "state": "running",
                    "exit_code": None,
                    "input": {
                        "kind": "workflow_job",
                        "digest": "11" * 32,
                        "snapshot_id": str(uuid.uuid4()),
                        "workflow": ".github/workflows/check.yml",
                        "workflow_digest": "33" * 32,
                        "plan_digest": "44" * 32,
                        "job_id": "checks",
                        "event_digest": "55" * 32,
                        "image_digest": "sha256:" + "66" * 32,
                        "image_reference": "example@sha256:" + "66" * 32,
                    },
                    "accepted_at": started,
                    "started_at": started,
                    "finished_at": None,
                    "concurrency": [],
                }
                req = {"event": {"repository": {"full_name": "acme/demo"}}}
                with worker.db:
                    worker.db.execute(
                        "INSERT INTO runs(id, submission_key, request, record, log) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (run_id, record["submission_key"], canonical(req), canonical(record), b""),
                    )
                worker.events.publish(
                    "run.started",
                    run_id=run_id,
                    repository="acme/demo",
                    data={"workflow": ".github/workflows/check.yml", "job_id": "checks"},
                )
                worker.events.publish(
                    "job.started",
                    run_id=run_id,
                    repository="acme/demo",
                    data={"job_id": "checks", "step_count": 3, "steps": []},
                )
                worker.events.publish(
                    "step.started",
                    run_id=run_id,
                    repository="acme/demo",
                    data={"job_id": "checks", "index": 1, "name": "Unit tests", "step_count": 3},
                )
                worker.events.emit_log_line(
                    run_id=run_id,
                    repository="acme/demo",
                    job_id="checks",
                    step_index=1,
                    step_name="Unit tests",
                    line="test suite::alpha ... ok",
                )

                reply = worker.response(
                    canonical(
                        {"jsonrpc": "2.0", "id": 1, "method": "status.view", "params": {}}
                    ).encode()
                )
                validate_response("status.view", reply)
                validator("StatusView").validate(reply["result"])
                row = reply["result"]["runs"][0]
                self.assertEqual(row["run_id"], run_id)
                self.assertEqual(
                    row["progress"],
                    {
                        "step_index": 1,
                        "step_count": 3,
                        "current_step": "Unit tests",
                        "current_test": "suite::alpha",
                        "tests": {"passed": 1, "failed": 0, "skipped": 0},
                    },
                )
            finally:
                worker.close()


class StreamingMaskingTests(unittest.TestCase):
    def test_streaming_step_masks_secrets_add_mask_and_token_prefixes(self):
        with tempfile.TemporaryDirectory(prefix="rr-stream-mask-") as tmp:
            root = Path(tmp)
            workspace = root / "workspace"
            workspace.mkdir()
            commands = root / "commands"
            commands.mkdir()
            fake_docker = root / "fake-docker"
            # Emit an injected secret split across flushes, ::add-mask::, a GitHub token,
            # and a test line containing the secret on stdout + stderr.
            fake_docker.write_text(
                f"#!{sys.executable}\n"
                "import sys\n"
                "sys.stdout.write('before INJECTED_')\n"
                "sys.stdout.flush()\n"
                "sys.stdout.write('SECRET_42 after\\n')\n"
                "sys.stdout.write('::add-mask::DYNAMIC_MASK_77\\n')\n"
                "sys.stdout.write('leak DYNAMIC_MASK_77 and ghp_AbCdEf0123456789\\n')\n"
                "sys.stdout.write('test case_INJECTED_SECRET_42 ... ok\\n')\n"
                "sys.stdout.flush()\n"
                "sys.stderr.write('err INJECTED_SECRET_42 and github_pat_11AA_22BB\\n')\n"
                "sys.stderr.flush()\n"
            )
            fake_docker.chmod(0o755)

            bus = EventBus()
            run_id = str(uuid.uuid4())
            bus.publish("run.started", run_id=run_id, repository="acme/demo", data={"job_id": "t"})
            emitted = []

            def sink(event_type, data):
                emitted.append((event_type, data))
                if event_type == "log.line":
                    bus.emit_log_line(
                        run_id=run_id,
                        repository="acme/demo",
                        job_id=data.get("job_id"),
                        step_index=data.get("step_index"),
                        step_name=data.get("step_name"),
                        stream=data.get("stream", "stdout"),
                        line=data.get("line", ""),
                    )

            runtime = run_mod._JobRuntime()
            register_mask(runtime.masks, "INJECTED_SECRET_42", secret=True, name="API_KEY")
            step = {"index": 0, "id": "s0", "name": "Secret step", "run": "echo hi", "env": {}}
            defaults = {"shell": None, "working_directory": None}
            workflow = {"env": {}, "defaults": defaults}
            job = {"id": "t", "env": {}, "defaults": defaults, "steps": [step]}

            token = run_mod._EVENT_SINK.set(sink)
            try:
                result_stream = run_mod._run_step(
                    str(fake_docker),
                    "fake-container",
                    step,
                    workflow,
                    job,
                    workspace,
                    True,
                    30,
                    time.monotonic() + 30,
                    "step-0",
                    "t",
                    runtime,
                    commands,
                )
            finally:
                run_mod._EVENT_SINK.reset(token)

            # Verify stored output matches non-streaming execution byte-for-byte.
            runtime_plain = run_mod._JobRuntime()
            register_mask(runtime_plain.masks, "INJECTED_SECRET_42", secret=True, name="API_KEY")
            result_plain = run_mod._run_step(
                str(fake_docker),
                "fake-container",
                step,
                workflow,
                job,
                workspace,
                True,
                30,
                time.monotonic() + 30,
                "step-0-plain",
                "t",
                runtime_plain,
                commands,
            )
            self.assertEqual(result_stream["stdout"], result_plain["stdout"])
            self.assertEqual(result_stream["stderr"], result_plain["stderr"])

            # Verify ZERO secrets appear in any streamed event or parsed test name.
            serialized = json.dumps(emitted) + json.dumps(bus.progress(run_id))
            for forbidden in (
                "INJECTED_SECRET_42",
                "DYNAMIC_MASK_77",
                "ghp_AbCdEf0123456789",
                "github_pat_11AA_22BB",
            ):
                self.assertNotIn(forbidden, serialized)
            self.assertIn("***", serialized)
            progress = bus.progress(run_id)
            self.assertEqual(progress["tests"]["passed"], 1)
            self.assertEqual(progress["current_test"], "case_***")

    def test_streaming_timeout_raises_step_timeout(self):
        with tempfile.TemporaryDirectory(prefix="rr-stream-to-") as tmp:
            root = Path(tmp)
            workspace = root / "workspace"
            workspace.mkdir()
            commands = root / "commands"
            commands.mkdir()
            fake_docker = root / "fake-docker"
            fake_docker.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(5)\n")
            fake_docker.chmod(0o755)
            runtime = run_mod._JobRuntime()
            step = {"index": 0, "id": "s0", "name": "Slow", "run": "sleep 5", "env": {}}
            defaults = {"shell": None, "working_directory": None}
            token = run_mod._EVENT_SINK.set(lambda _t, _d: None)
            try:
                with self.assertRaises(run_mod._StepTimedOut):
                    run_mod._run_step(
                        str(fake_docker),
                        "fake-container",
                        step,
                        {"env": {}, "defaults": defaults},
                        {"id": "t", "env": {}, "defaults": defaults, "steps": [step]},
                        workspace,
                        True,
                        0.2,
                        time.monotonic() + 30,
                        "step-0",
                        "t",
                        runtime,
                        commands,
                    )
            finally:
                run_mod._EVENT_SINK.reset(token)


class RealtimeSocketIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rr-events-int-")
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.state = self.root / "state"
        self.process = subprocess.Popen(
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
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                self.fail(self.process.communicate()[1].decode())
            try:
                call(self.state, "worker.describe", {})
                return
            except (OSError, ValueError):
                time.sleep(0.01)
        self.fail("worker did not become ready")

    def tearDown(self):
        if self.process.poll() is None:
            self.process.terminate()
        self.process.communicate(timeout=5)
        self.tmp.cleanup()

    def test_subscribe_stream_concurrent_rpc_progress_and_reconnect(self):
        # 1. Open subscriber socket
        sock, stream, initial = _open_subscribe(self.state, {"include_logs": False})
        try:
            validate_response("events.subscribe", initial)
            self.assertNotIn("error", initial)
            self.assertEqual(initial["result"]["seq"], 0)
            self.assertEqual(initial["result"]["active_runs"], [])
            self.assertEqual(initial["result"]["events"], [])

            # 2. Submit a fixture run while subscriber stays open (proves accept loop never stalls)
            submit = call(
                self.state,
                "run.submit",
                {
                    "version": 0,
                    "submission_key": "live-1",
                    "backend": "development",
                    "fixture": {"delay_ms": 200, "exit_code": 0},
                },
            )
            run_id = submit["result"]["run_id"]

            # Read run.started notification
            note1 = json.loads(stream.readline().decode("utf-8"))
            self.assertEqual(note1["method"], "events.update")
            self.assertEqual(note1["params"]["type"], "run.started")
            self.assertEqual(note1["params"]["run_id"], run_id)
            started_seq = note1["params"]["seq"]

            # 3. Concurrently call run.progress & status.view while run is running and stream open
            prog = call(self.state, "run.progress", {"run_id": run_id})
            validate_response("run.progress", prog)
            self.assertEqual(prog["result"]["run_id"], run_id)
            self.assertIn(prog["result"]["state"], {"running", "succeeded"})

            view = call(self.state, "status.view", {})
            validate_response("status.view", view)
            validator("StatusView").validate(view["result"])
            matching = [row for row in view["result"]["runs"] if row["run_id"] == run_id]
            self.assertEqual(len(matching), 1)
            if matching[0]["state"] == "running":
                self.assertIn("progress", matching[0])
                self.assertEqual(
                    matching[0]["progress"]["tests"], {"passed": 0, "failed": 0, "skipped": 0}
                )

            # Read run.finished notification
            note2 = json.loads(stream.readline().decode("utf-8"))
            self.assertEqual(note2["method"], "events.update")
            self.assertEqual(note2["params"]["type"], "run.finished")
            self.assertEqual(note2["params"]["run_id"], run_id)
            self.assertEqual(note2["params"]["data"]["state"], "succeeded")
            finished_seq = note2["params"]["seq"]
            self.assertGreater(finished_seq, started_seq)
        finally:
            stream.close()
            sock.close()

        # 4. Reconnect with after_seq=started_seq -> replays only run.finished
        sock2, stream2, replay = _open_subscribe(self.state, {"after_seq": started_seq})
        try:
            validate_response("events.subscribe", replay)
            self.assertEqual(replay["result"]["seq"], finished_seq)
            self.assertEqual([e["type"] for e in replay["result"]["events"]], ["run.finished"])
        finally:
            stream2.close()
            sock2.close()

        # 5. Stale/ahead cursor returns CURSOR_EXPIRED; invalid params return INVALID_PARAMS
        bad_cursor = call(self.state, "events.subscribe", {"after_seq": finished_seq + 10})
        validate_response("events.subscribe", bad_cursor)
        self.assertEqual(bad_cursor["error"]["data"]["kind"], "CURSOR_EXPIRED")

        bad_params = call(self.state, "events.subscribe", {"include_logs": "yes"})
        validate_response("events.subscribe", bad_params)
        self.assertEqual(bad_params["error"]["data"]["kind"], "INVALID_PARAMS")

        missing_prog = call(
            self.state, "run.progress", {"run_id": "00000000-0000-4000-8000-000000000099"}
        )
        validate_response("run.progress", missing_prog)
        self.assertEqual(missing_prog["error"]["data"]["kind"], "RUN_NOT_FOUND")

    def test_worker_shutdown_sends_events_closed(self):
        sock, stream, initial = _open_subscribe(self.state, {})
        try:
            self.assertNotIn("error", initial)
            received = []

            def _reader():
                line = stream.readline()
                if line:
                    received.append(json.loads(line.decode("utf-8")))

            t = threading.Thread(target=_reader, daemon=True)
            t.start()
            self.process.terminate()
            self.process.communicate(timeout=5)
            t.join(timeout=3)
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0]["method"], "events.closed")
            self.assertEqual(received[0]["params"]["reason"], "WORKER_STOPPING")
        finally:
            stream.close()
            sock.close()

    def test_idle_disconnect_releases_subscriber_slots(self):
        # Connect and close more than MAX_SUBSCRIBERS sockets sequentially and verify
        # every disconnected idle client frees its slot within ~1s.
        sockets = []
        try:
            for _ in range(16):
                sock, stream, initial = _open_subscribe(self.state, {})
                self.assertNotIn("error", initial)
                sockets.append((sock, stream))
            # 17th subscriber must be rejected with QUEUE_FULL
            overflow = call(self.state, "events.subscribe", {})
            self.assertEqual(overflow["error"]["data"]["kind"], "QUEUE_FULL")
            # Close one idle client and verify slot frees promptly
            sock0, stream0 = sockets.pop(0)
            stream0.close()
            sock0.close()
            deadline = time.monotonic() + 3.0
            accepted = None
            while time.monotonic() < deadline:
                sock_new, stream_new, reply = _open_subscribe(self.state, {})
                if "error" not in reply:
                    accepted = (sock_new, stream_new)
                    break
                stream_new.close()
                sock_new.close()
                time.sleep(0.1)
            self.assertIsNotNone(accepted, "freed slot was not reclaimed after idle disconnect")
            sockets.append(accepted)
        finally:
            for sock, stream in sockets:
                stream.close()
                sock.close()


if __name__ == "__main__":
    unittest.main()

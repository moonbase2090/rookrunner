# SPDX-License-Identifier: MIT

import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse

from execution_core.cli import call
from execution_core.log_archive import (
    EMPTY_SHA256,
    Credentials,
    LogArchive,
    make_config,
    sign,
    uri_encode,
)
from schema_support import validate_response

WRITER = Credentials("writer-key", "writer-secret")
READER = Credentials("reader-key", "reader-secret")
BUCKET = "run-logs"


class FakeS3(BaseHTTPRequestHandler):
    """A path-style S3 endpoint for one bucket.

    It recomputes each request's Signature Version 4 from what arrived on the
    wire, so a header or path that was signed differently from how it was sent
    is refused. The writer key may only PUT and the reader key may only GET,
    like a write-only upload token and a read token.
    """

    server_version = "FakeS3"

    def log_message(self, *args):
        pass

    def _authorized(self, body):
        store = self.server.store
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("AWS4-HMAC-SHA256 "):
            return None
        fields = dict(part.strip().split("=", 1) for part in auth[17:].split(","))
        key_id, date, region, service, terminal = fields["Credential"].split("/")
        creds = {WRITER.access_key_id: WRITER, READER.access_key_id: READER}.get(key_id)
        if creds is None or service != "s3" or terminal != "aws4_request" or region != "auto":
            return None
        payload = self.headers.get("x-amz-content-sha256")
        if payload != hashlib.sha256(body).hexdigest():
            return None
        names = fields["SignedHeaders"].split(";")
        headers = {name: self.headers.get(name) for name in names}
        if None in headers.values() or not {"host", "x-amz-date"} <= set(names):
            return None
        path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        expected = sign(
            self.command,
            headers["host"],
            path,
            {},
            headers,
            payload,
            creds,
            region,
            headers["x-amz-date"],
        )
        if expected != auth:
            store["bad_signatures"] += 1
            return None
        return key_id

    def _object(self):
        path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        bucket, _, key = path.lstrip("/").partition("/")
        return bucket, key

    def _reply(self, status, body=b"", headers=()):
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_PUT(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        store = self.server.store
        if self._authorized(body) != WRITER.access_key_id:
            return self._reply(403)
        if store["fail_puts"]:
            return self._reply(500)
        bucket, key = self._object()
        if bucket != BUCKET:
            return self._reply(404)
        store["objects"][key] = body
        return self._reply(200)

    def do_GET(self):
        store = self.server.store
        if self._authorized(b"") != READER.access_key_id:
            return self._reply(403)
        bucket, key = self._object()
        body = store["objects"].get(key)
        if bucket != BUCKET or body is None:
            return self._reply(404)
        wanted = self.headers.get("Range")
        if wanted is None:
            return self._reply(200, body)
        start, end = (int(x) for x in wanted.removeprefix("bytes=").split("-"))
        store["ranges"].append((key, start, end))
        if start >= len(body):
            return self._reply(416)
        end = min(end, len(body) - 1)
        return self._reply(
            206, body[start : end + 1], [("Content-Range", f"bytes {start}-{end}/{len(body)}")]
        )


def start_fake_s3():
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeS3)
    server.store = {"objects": {}, "fail_puts": False, "ranges": [], "bad_signatures": 0}
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def write_credentials(path, creds):
    path.write_text(
        json.dumps(
            {"access_key_id": creds.access_key_id, "secret_access_key": creds.secret_access_key}
        )
    )
    path.chmod(0o600)
    return path


class SigningTests(unittest.TestCase):
    def test_signature_matches_the_published_get_object_example(self):
        # The GET Object example in the S3 Signature Version 4 documentation
        # ("Signature Calculations for the Authorization Header").
        headers = {
            "host": "examplebucket.s3.amazonaws.com",
            "range": "bytes=0-9",
            "x-amz-content-sha256": EMPTY_SHA256,
            "x-amz-date": "20130524T000000Z",
        }
        auth = sign(
            "GET",
            "examplebucket.s3.amazonaws.com",
            "/test.txt",
            {},
            headers,
            EMPTY_SHA256,
            Credentials("AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"),
            "us-east-1",
            "20130524T000000Z",
        )
        self.assertEqual(
            auth,
            "AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request, "
            "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date, "
            "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41",
        )

    def test_object_paths_are_percent_encoded_except_unreserved_and_slash(self):
        self.assertEqual(uri_encode("/b/runs/a b+c~é", True), "/b/runs/a%20b%2Bc~%C3%A9")
        self.assertEqual(uri_encode("a/b", False), "a%2Fb")


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="archive-config-")
        self.root = Path(self.tmp.name)
        self.creds = write_credentials(self.root / "creds.json", WRITER)

    def tearDown(self):
        self.tmp.cleanup()

    def test_nothing_given_means_no_archive(self):
        self.assertIsNone(make_config(None, None, None))

    def test_partial_settings_are_refused(self):
        for args in (
            ("https://s3.example", None, None),
            (None, BUCKET, str(self.creds)),
            ("https://s3.example", BUCKET, None),
        ):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, "together"):
                make_config(*args)

    def test_plain_http_is_only_for_loopback(self):
        with self.assertRaisesRegex(ValueError, "https"):
            make_config("http://s3.example", BUCKET, str(self.creds))
        config = make_config("http://127.0.0.1:9000", BUCKET, str(self.creds))
        self.assertEqual(config.endpoint, "http://127.0.0.1:9000")

    def test_endpoint_with_a_path_is_refused(self):
        with self.assertRaisesRegex(ValueError, "scheme, host and port"):
            make_config("https://s3.example/run-logs", BUCKET, str(self.creds))

    def test_shared_credentials_file_is_refused(self):
        self.creds.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "group or world"):
            make_config("https://s3.example", BUCKET, str(self.creds))

    def test_secret_stays_out_of_repr_and_the_public_report(self):
        config = make_config("https://s3.example", BUCKET, str(self.creds), prefix="ci/")
        self.assertNotIn(WRITER.secret_access_key, repr(config))
        public = json.dumps(config.public())
        self.assertNotIn(WRITER.secret_access_key, public)
        self.assertNotIn(WRITER.access_key_id, public)
        self.assertEqual(config.public()["read_credentials"], "same_as_write")


class ArchiveTests(unittest.TestCase):
    """Real workers, a fake S3 endpoint, and a stand-in journalctl on PATH."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="archive-test-")
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.state = self.root / "state"
        self.s3 = start_fake_s3()
        self.endpoint = f"http://127.0.0.1:{self.s3.server_address[1]}"
        self.writer = write_credentials(self.root / "writer.json", WRITER)
        self.reader = write_credentials(self.root / "reader.json", READER)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        journal = self.bin / "journalctl"
        journal.write_text('#!/bin/sh\necho "journal for $*"\n')
        journal.chmod(0o755)
        self.processes = []

    def tearDown(self):
        for process in self.processes:
            if process.poll() is None:
                process.terminate()
            process.communicate(timeout=10)
        self.s3.shutdown()
        self.s3.server_close()
        self.tmp.cleanup()

    def start_worker(self, *archive_args, path=None):
        env = dict(os.environ)
        env["PATH"] = path if path is not None else f"{self.bin}{os.pathsep}{env['PATH']}"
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
                *archive_args,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        self.processes.append(process)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if process.poll() is not None:
                self.fail(process.communicate()[1].decode())
            try:
                self.rpc("worker.describe", {})
                return process
            except (OSError, ValueError):
                time.sleep(0.02)
        self.fail("worker did not become ready")

    def stop_worker(self, process):
        process.terminate()
        process.communicate(timeout=10)

    def archive_args(self, read=True):
        args = [
            "--log-archive-endpoint",
            self.endpoint,
            "--log-archive-bucket",
            BUCKET,
            "--log-archive-prefix",
            "ci/",
            "--log-archive-credentials",
            str(self.writer),
        ]
        if read:
            args += ["--log-archive-read-credentials", str(self.reader)]
        return args

    def call(self, method, params):
        reply = call(self.state, method, params)
        validate_response(method, reply)
        return reply

    def rpc(self, method, params):
        reply = self.call(method, params)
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
            time.sleep(0.05)
        self.fail(f"timed out waiting for {what}")

    def dashboard(self, run_id):
        done = subprocess.run(
            [
                sys.executable,
                "-m",
                "execution_core",
                "--state",
                str(self.state),
                "dashboard",
                "--run",
                run_id,
            ],
            capture_output=True,
            text=True,
            timeout=30,
            stdin=subprocess.DEVNULL,
            check=True,
        )
        return done.stdout

    def read_log(self, run_id, limit):
        data, params = bytearray(), {"run_id": run_id, "limit": limit}
        while True:
            page = self.rpc("run.logs", params)
            data.extend(base64.b64decode(page["data_base64"]))
            if page["end_of_stream"]:
                return bytes(data)
            params = {"run_id": run_id, "limit": limit, "cursor": page["next_cursor"]}

    def test_failed_run_log_opens_after_the_state_directory_is_lost(self):
        output = "step 1 ok\nstep 2: download timed out after 300 s\n" * 40
        worker = self.start_worker(*self.archive_args())
        run = self.submit("failing", exit_code=3, output=output)
        report = self.wait_for(
            lambda: (r := self.rpc("worker.describe", {})["log_archive"])["archived"] == 1 and r,
            "the run's copy",
        )
        self.assertEqual(report["state"], "configured")
        self.assertEqual(report["read_credentials"], "separate")
        self.assertEqual(
            (report["pending"], report["retrying"], report["last_error"]), (0, 0, None)
        )
        objects = self.s3.store["objects"]
        prefix = f"ci/runs/{run['run_id']}/"
        self.assertEqual(objects[prefix + "output.log"], output.encode())
        manifest = json.loads(objects[prefix + "manifest.json"])
        self.assertEqual(manifest["record"]["state"], "failed")
        self.assertEqual(manifest["record"]["exit_code"], 3)
        self.assertEqual(manifest["output_bytes"], len(output.encode()))
        journal = objects[prefix + "worker.log"].decode()
        self.assertIn(f"_PID={worker.pid} ", journal)
        self.assertRegex(journal, r"--since=@\d+ --until=@\d+ ")
        self.assertIsNone(manifest["worker_log_note"])
        self.assertEqual(self.s3.store["bad_signatures"], 0)

        self.stop_worker(worker)
        shutil.rmtree(self.state)
        self.start_worker(*self.archive_args())
        record = self.rpc("run.get", {"run_id": run["run_id"]})
        self.assertEqual(record["state"], "failed")
        self.assertEqual(record["exit_code"], 3)
        self.assertEqual(self.read_log(run["run_id"], 500), output.encode())
        # Pages are byte ranges of the stored object, not whole downloads.
        ranges = [r for r in self.s3.store["ranges"] if r[0] == prefix + "output.log"]
        self.assertEqual(ranges[0][1:], (0, 499))
        self.assertGreater(len(ranges), 1)
        # The dashboard opens it by the id a GitHub check names.
        shown = self.dashboard(run["run_id"])
        self.assertIn("step 2: download timed out after 300 s", shown)
        self.assertIn(run["run_id"], shown)
        missing = self.call("run.get", {"run_id": "no-such-run"})
        self.assertEqual(missing["error"]["data"]["kind"], "RUN_NOT_FOUND")

    def test_without_an_archive_nothing_is_uploaded_and_lost_state_stays_lost(self):
        worker = self.start_worker()
        self.assertEqual(self.rpc("worker.describe", {})["log_archive"], {"state": "unconfigured"})
        run = self.submit("plain", exit_code=1, output="boom\n")
        self.wait_for(
            lambda: self.rpc("run.get", {"run_id": run["run_id"]})["state"] == "failed",
            "the run to fail",
        )
        self.assertEqual(self.read_log(run["run_id"], 100), b"boom\n")
        self.stop_worker(worker)
        self.assertEqual(self.s3.store["objects"], {})
        shutil.rmtree(self.state)
        self.start_worker()
        reply = self.call("run.get", {"run_id": run["run_id"]})
        self.assertEqual(reply["error"]["data"]["kind"], "RUN_NOT_FOUND")
        shown = self.dashboard(run["run_id"])
        self.assertIn("RUN_NOT_FOUND", shown)
        self.assertNotIn("boom", shown)

    def test_failed_upload_leaves_the_run_alone_and_is_reported(self):
        self.s3.store["fail_puts"] = True
        self.start_worker(*self.archive_args())
        run = self.submit("unlucky", exit_code=0, output="all good\n")
        report = self.wait_for(
            lambda: (r := self.rpc("worker.describe", {})["log_archive"])["retrying"] == 1 and r,
            "the failed upload to be reported",
        )
        self.assertEqual((report["pending"], report["archived"]), (1, 0))
        self.assertIn("HTTP 500", report["last_error"])
        record = self.rpc("run.get", {"run_id": run["run_id"]})
        self.assertEqual((record["state"], record["exit_code"]), ("succeeded", 0))
        self.assertEqual(self.read_log(run["run_id"], 100), b"all good\n")
        self.assertEqual(self.s3.store["objects"], {})

    def test_write_only_token_cannot_read_back_and_says_so(self):
        worker = self.start_worker(*self.archive_args(), path="/usr/bin:/bin")
        run = self.submit("kept", exit_code=2, output="trace\n")
        self.wait_for(
            lambda: self.rpc("worker.describe", {})["log_archive"]["archived"] == 1, "the copy"
        )
        manifest = json.loads(self.s3.store["objects"][f"ci/runs/{run['run_id']}/manifest.json"])
        if shutil.which("journalctl", path="/usr/bin:/bin") is None:
            self.assertEqual(manifest["worker_log_note"], "journalctl is not installed")
        self.stop_worker(worker)
        shutil.rmtree(self.state)
        self.start_worker(*self.archive_args(read=False))
        reply = self.call("run.get", {"run_id": run["run_id"]})
        self.assertEqual(reply["error"]["data"]["kind"], "RUN_NOT_FOUND")
        self.assertIn("HTTP 403", reply["error"]["message"])

    def test_archive_client_reads_ranges_and_missing_objects(self):
        config = make_config(
            self.endpoint, BUCKET, str(self.writer), read_credentials=str(self.reader)
        )
        archive = LogArchive(config)
        archive.put("ci/x", b"0123456789", "text/plain")
        self.assertEqual(archive.get("ci/x", 2, 5), b"2345")
        self.assertEqual(archive.get("ci/x", 20, 25), b"")
        self.assertIsNone(archive.get("ci/missing"))
        self.assertIsNone(archive.manifest("missing-run"))


if __name__ == "__main__":
    unittest.main()

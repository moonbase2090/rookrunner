# SPDX-License-Identifier: MIT

"""Placement across configured workers.

Tests drive a real poll pass. A stand-in ssh is first on PATH for the
ssh place. No test contacts GitHub or opens a listen port.
"""

from datetime import datetime, UTC
import json
import os
from argparse import Namespace
from http.server import ThreadingHTTPServer
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from execution_core.cli import _places_from_args, _run_poll
from execution_core.poll import Pass, PollError, poll_once
from execution_core.protocol import canonical
from execution_core.submissions import retry_submission, stored_request
from execution_core.worker import Worker
from test_poll import TOKEN, _Handler, _git

X86 = "sha256:" + "cd" * 32
ARM = "sha256:" + "ab" * 32
JOB = (".github/workflows/check.yml", "check")
LINT = (".github/workflows/check.yml", "lint")
WORKFLOW = """\
name: check
on:
  push:
  pull_request:
jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - run: echo hi
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: echo lint
"""
SSH = """\
#!/usr/bin/env python3
import os
import sys

path = os.environ["SSH_ARGV_FILE"]
with open(path, "ab") as handle:
    handle.write(b"\\0".join(os.fsencode(arg) for arg in sys.argv[1:]))
    handle.write(b"\\0\\0")
if "--" not in sys.argv:
    sys.exit(2)
index = sys.argv.index("--")
args = sys.argv[index + 1 :]
remote = os.environ.get("SSH_REMOTE_PATH")
local = os.environ.get("SSH_LOCAL_PATH")
if remote and local:
    args = [local if arg == remote else arg for arg in args]
os.execvp(args[0], args)
"""


def _commands(path):
    raw = Path(path).read_bytes() if Path(path).exists() else b""
    records = []
    for chunk in raw.split(b"\0\0"):
        if chunk:
            records.append([part.decode() for part in chunk.split(b"\0")])
    return records


def _request(method, params):
    return (
        canonical({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}) + "\n"
    ).encode()


class PlacementTests(unittest.TestCase):
    def setUp(self):
        self.old_path = os.environ.get("PATH", "")
        self.tmp = tempfile.TemporaryDirectory(prefix="placement-")
        self.root = Path(self.tmp.name)
        self.argv_path = self.root / "ssh-argv"
        os.environ["SSH_ARGV_FILE"] = str(self.argv_path)
        os.environ.pop("SSH_REMOTE_PATH", None)
        os.environ.pop("SSH_LOCAL_PATH", None)
        bindir = self.root / "bin"
        bindir.mkdir()
        ssh = bindir / "ssh"
        ssh.write_text(SSH)
        ssh.chmod(0o755)
        docker = bindir / "docker"
        docker.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "if sys.argv[1:3] != ['image', 'inspect']: sys.exit(2)\n"
            f"print(json.dumps({{'Id': {X86!r}, 'RepoDigests': [], 'Os': 'linux', 'Architecture': 'amd64'}}))\n"
        )
        docker.chmod(0o755)
        os.environ["PATH"] = str(bindir) + os.pathsep + self.old_path
        self.remote = self.root / "origin.git"
        subprocess.run(
            ["git", "init", "--bare", "-b", "main", str(self.remote)],
            check=True,
            capture_output=True,
        )
        self.seed = self.root / "seed"
        self.seed.mkdir()
        _git(self.seed, "init", "-b", "main")
        workflow = self.seed / ".github/workflows/check.yml"
        workflow.parent.mkdir(parents=True)
        workflow.write_text(WORKFLOW)
        _git(self.seed, "add", ".")
        _git(
            self.seed,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            "fixture",
        )
        _git(self.seed, "remote", "add", "origin", str(self.remote))
        _git(self.seed, "push", "-u", "origin", "main")
        self.clone = self.root / "clone"
        subprocess.run(
            ["git", "clone", str(self.remote), str(self.clone)],
            check=True,
            capture_output=True,
        )
        self.poll_state = self.root / "poll-state"
        self.poll_state.mkdir()
        self.credential = self.root / "credential"
        self.credential.write_text(TOKEN + "\n")
        os.chmod(self.credential, 0o600)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.requests = []
        self.server.branches = [{"name": "main", "commit": {"sha": self._tip()}}]
        self.server.pulls = []
        self.server.remaining = 40
        self.server.remaining_by_kind = {}
        self.server.repository = {
            "id": 5150,
            "full_name": "ignored/name",
            "default_branch": "main",
        }
        self.server.authors = {}
        self.server.etags = {"branches": "branches-1", "pulls": "pulls-1"}
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.workers = []
        self.sockets = []

    def tearDown(self):
        os.environ["PATH"] = self.old_path
        os.environ.pop("SSH_ARGV_FILE", None)
        os.environ.pop("SSH_REMOTE_PATH", None)
        os.environ.pop("SSH_LOCAL_PATH", None)
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()
        for worker in self.workers:
            worker.close()
        for thread in self.sockets:
            thread.join(timeout=5)
        self.tmp.cleanup()

    def _tip(self):
        return _git(self.remote, "rev-parse", "refs/heads/main").stdout.strip()

    def _advance(self):
        name = f"next-{len(list(self.seed.glob('next-*.txt')))}.txt"
        (self.seed / name).write_text(name + "\n")
        _git(self.seed, "add", name)
        _git(
            self.seed,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            name,
        )
        _git(self.seed, "push", "origin", "main")
        tip = self._tip()
        self.server.etags["branches"] = "branches-" + tip[:12]
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        return tip

    def _serve_socket(self, worker):
        while not worker.stop.is_set():
            try:
                client, _ = worker.server.accept()
            except TimeoutError:
                continue
            with client:
                client.settimeout(1)
                try:
                    with client.makefile("rb") as stream:
                        raw = stream.readline(1024 * 1024 + 1)
                    if raw:
                        reply = worker.response(raw)
                        client.sendall((canonical(reply) + "\n").encode())
                except (OSError, ValueError):
                    continue

    def _worker(
        self, name, origin="https://github.com/acme/demo.git", runner_image=None, accept=False
    ):
        repo = self.root / name
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        (repo / "README").write_text("local only\n")
        _git(repo, "add", "README")
        _git(
            repo,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            "worker",
        )
        _git(repo, "remote", "add", "origin", origin)
        worker = Worker(repo, self.root / f"state-{name}", runner_image=runner_image)
        worker.start()
        worker.stop.set()
        worker.scheduler.join(timeout=5)
        if worker.scheduler.is_alive():
            self.fail("scheduler did not stop")
        worker.stop.clear()
        if accept:
            thread = threading.Thread(target=self._serve_socket, args=(worker,), daemon=True)
            thread.start()
            self.sockets.append(thread)
        self.workers.append(worker)
        return worker

    def _caller(self, worker, repository=None):
        def caller(method, params):
            reply = worker.response(_request(method, params))
            if "error" in reply:
                data = reply["error"].get("data") or {}
                message = reply["error"].get("message") or "worker refused the poll request"
                raise PollError(data.get("kind") or "WORKER_ERROR", message)
            result = reply["result"]
            if method == "worker.describe" and repository is not None:
                result = dict(result)
                result["repository"] = repository
            return result

        return caller

    def _place(self, name, worker, cap=1, image=X86, ssh=None, caller=None, jobs=None):
        place = {
            "name": name,
            "state": str(worker.state),
            "cap": cap,
            "image": image,
            "caller": caller or self._caller(worker),
        }
        if ssh is not None:
            place["ssh"] = ssh
        if jobs is not None:
            place["jobs"] = jobs
        return place

    def _poll(self, places, image=X86, jobs=None, clock=None):
        return poll_once(
            repository="acme/demo",
            clone=self.clone,
            jobs=jobs or [JOB],
            image=image,
            credential_file=self.credential,
            api_base=self.base,
            state=self.poll_state,
            caller=None,
            places=places,
            clock=clock,
        )

    def _fill(self, worker):
        reply = worker.response(
            _request(
                "run.submit",
                {
                    "version": 0,
                    "submission_key": "fill-capacity",
                    "backend": "development",
                    "fixture": {"output": "fill\n"},
                },
            )
        )
        self.assertNotIn("error", reply)
        self.assertEqual(reply["result"]["state"], "queued")
        return reply["result"]["run_id"]

    def _succeed(self, worker, run_id):
        record = worker.get(run_id)
        record["state"] = "succeeded"
        record["exit_code"] = 0
        record["finished_at"] = "2026-10-09T00:00:02+00:00"
        with worker.guard, worker.db:
            worker.save(record)

    def _runs(self, worker):
        return worker.db.execute("SELECT count(*) FROM runs").fetchone()[0]

    def _saved(self):
        return json.loads((self.poll_state / "poll.json").read_text())

    def commands(self):
        return _commands(self.argv_path)

    def test_json_place_uses_the_local_socket(self):
        worker = self._worker("mac", accept=True)
        text = json.dumps({"name": "mac", "state": str(worker.state), "cap": 1, "image": X86})
        args = Namespace(
            repository="acme/demo",
            clone=self.clone,
            job=[JOB],
            image=X86,
            credential_file=self.credential,
            app_key=None,
            api_base=self.base,
            state=self.poll_state,
            place=[text],
            ssh_host=None,
            remote_state=None,
        )

        def mint(*_args):
            self.fail("list mint is not used")

        def revoke(*_args):
            self.fail("list revoke is not used")

        places = _places_from_args(args)
        result = _run_poll(args, None, mint, revoke, places)
        self.assertEqual(result["submitted"][0]["host"], "mac")
        self.assertEqual(self._runs(worker), 1)
        self.assertEqual(self._saved()["submissions"][0]["host"], "mac")
        self.assertEqual(_git(worker.repository, "rev-parse", "HEAD").stdout.strip(), self._tip())
        self.assertEqual(self.commands(), [])

    def test_a_place_admits_a_job_on_its_allow_list(self):
        alpha = self._worker("alpha")
        beta = self._worker("beta")
        result = self._poll(
            [self._place("alpha", alpha, jobs=["check"]), self._place("beta", beta)]
        )
        self.assertEqual([item["host"] for item in result["submitted"]], ["alpha"])
        record = alpha.get(result["submitted"][0]["run_id"])
        self.assertEqual(record["input"]["job_id"], "check")
        self.assertEqual(self._runs(beta), 0)

    def test_json_job_allow_list_routes_unlisted_jobs_to_the_next_place(self):
        alpha = self._worker("alpha", accept=True)
        beta = self._worker("beta", accept=True)
        args = Namespace(
            place=[
                json.dumps(
                    {
                        "name": "alpha",
                        "state": str(alpha.state),
                        "cap": 2,
                        "image": X86,
                        "jobs": ["lint"],
                    }
                ),
                json.dumps({"name": "beta", "state": str(beta.state), "cap": 2, "image": X86}),
            ],
            job=[JOB, LINT],
            ssh_host=None,
            remote_state=None,
        )
        result = self._poll(_places_from_args(args), jobs=[JOB, LINT])
        self.assertEqual([item["host"] for item in result["submitted"]], ["beta", "alpha"])
        check, lint = result["submitted"]
        self.assertEqual(beta.get(check["run_id"])["input"]["job_id"], "check")
        self.assertEqual(alpha.get(lint["run_id"])["input"]["job_id"], "lint")
        self.assertEqual(self._runs(alpha), 1)
        self.assertEqual(self._runs(beta), 1)

    def test_places_without_job_allow_lists_keep_the_first_eligible_order(self):
        alpha = self._worker("alpha")
        beta = self._worker("beta")
        result = self._poll(
            [self._place("alpha", alpha, cap=2), self._place("beta", beta, cap=2)],
            jobs=[JOB, LINT],
        )
        self.assertEqual([item["host"] for item in result["submitted"]], ["alpha", "alpha"])
        self.assertEqual(
            [alpha.get(item["run_id"])["input"]["job_id"] for item in result["submitted"]],
            ["check", "lint"],
        )
        self.assertEqual(self._runs(beta), 0)

    def test_waiting_job_skips_a_freed_place_that_excludes_it(self):
        alpha = self._worker("alpha")
        beta = self._worker("beta")
        alpha_fill, beta_fill = self._fill(alpha), self._fill(beta)
        places = [self._place("alpha", alpha, jobs=["lint"]), self._place("beta", beta)]
        first = self._poll(places, jobs=[JOB, LINT])
        self.assertEqual(first["submitted"], [])
        self.assertEqual([item["job_id"] for item in first["waiting"]], ["check", "lint"])

        self._succeed(alpha, alpha_fill)
        second = self._poll(places, jobs=[JOB, LINT])
        self.assertEqual([item["host"] for item in second["submitted"]], ["alpha"])
        self.assertEqual(alpha.get(second["submitted"][0]["run_id"])["input"]["job_id"], "lint")
        self.assertEqual([item["job_id"] for item in second["waiting"]], ["check"])
        self.assertEqual(self._runs(beta), 1)

        self._succeed(beta, beta_fill)
        third = self._poll(places, jobs=[JOB, LINT])
        self.assertEqual([item["host"] for item in third["submitted"]], ["beta"])
        self.assertEqual(beta.get(third["submitted"][0]["run_id"])["input"]["job_id"], "check")
        self.assertEqual(third["waiting"], [])
        self.assertEqual(self._runs(alpha), 2)

    def test_an_excluded_full_place_does_not_create_a_capacity_wait(self):
        alpha = self._worker("alpha")
        self._fill(alpha)
        result = self._poll([self._place("alpha", alpha, jobs=["lint"])], jobs=[JOB, LINT])
        self.assertEqual([item["job_id"] for item in result["waiting"]], ["lint"])
        no_host = [item for item in result["skipped"] if item["reason"] == "no_host"]
        self.assertEqual([item["job_id"] for item in no_host], ["check"])
        self.assertEqual(self._runs(alpha), 1)

    def test_an_excluded_recorded_claim_is_held_without_resubmission_or_redirection(self):
        alpha = self._worker("alpha")
        beta = self._worker("beta")

        def lose_reply(method, params):
            result = self._caller(alpha)(method, params)
            if method == "run.submit":
                raise PollError("WORKER_ERROR", "accepted reply lost")
            return result

        with self.assertRaisesRegex(PollError, "accepted reply lost"):
            self._poll(
                [self._place("alpha", alpha, cap=2, caller=lose_reply), self._place("beta", beta)],
                jobs=[JOB, LINT],
            )
        original = self._saved()["submissions"][0]
        self.assertNotIn("run_id", original)
        result = self._poll(
            [self._place("alpha", alpha, cap=2, jobs=["lint"]), self._place("beta", beta)],
            jobs=[JOB, LINT],
        )
        held = next(item for item in self._saved()["submissions"] if item["key"] == original["key"])
        self.assertEqual(held["host"], "alpha")
        self.assertNotIn("run_id", held)
        self.assertEqual([item["host"] for item in result["submitted"]], ["alpha"])
        self.assertEqual(alpha.get(result["submitted"][0]["run_id"])["input"]["job_id"], "lint")
        self.assertEqual(self._runs(alpha), 2)
        self.assertEqual(self._runs(beta), 0)

    def test_invalid_job_allow_lists_are_refused_before_admission(self):
        worker = self._worker("alpha")
        for jobs in (
            None,
            [],
            "check",
            {},
            [1],
            [True],
            [""],
            ["check", "check"],
            ["unknown"],
            ["check", "unknown"],
        ):
            with self.subTest(jobs=jobs):
                place = {**self._place("alpha", worker), "jobs": jobs}
                with self.assertRaises(PollError) as raised:
                    self._poll([place], jobs=[JOB, LINT])
                self.assertEqual(raised.exception.kind, "INVALID_PARAMS")
                self.assertEqual(self._runs(worker), 0)
                self.assertFalse((self.poll_state / "poll.json").exists())

    def test_order_skips_a_stopped_worker_and_a_full_cap(self):
        alpha = self._worker("alpha")
        beta = self._worker("beta")
        gamma = self._worker("gamma")
        alpha.stop.set()
        result = self._poll(
            [
                self._place("alpha", alpha),
                self._place("beta", beta),
                self._place("gamma", gamma),
            ],
            jobs=[JOB, LINT],
        )
        self.assertEqual([item["host"] for item in result["submitted"]], ["beta", "gamma"])
        self.assertEqual(self._runs(alpha), 0)
        self.assertEqual(self._runs(beta), 1)
        self.assertEqual(self._runs(gamma), 1)
        self.assertEqual(
            result["skipped"],
            [
                {"reason": "not_ready", "host": "alpha"},
                {"reason": "host_full", "host": "beta"},
            ],
        )
        self.assertEqual([item["host"] for item in self._saved()["submissions"]], ["beta", "gamma"])

    def test_unresolved_worker_is_skipped_until_container_disappears(self):
        alpha = self._worker("alpha")
        beta = self._worker("beta")
        name = "rookrunner-0123456789abcdef"
        alpha.unresolved["attempt-stuck"] = name
        with patch("execution_core.worker.owned_container_present", return_value=True):
            first = self._poll([self._place("alpha", alpha), self._place("beta", beta)])
        self.assertEqual([item["host"] for item in first["submitted"]], ["beta"])
        self.assertEqual(self._runs(alpha), 0)
        self.assertEqual(self._runs(beta), 1)
        self.assertIn({"reason": "not_ready", "host": "alpha"}, first["skipped"])
        self._advance()
        with patch("execution_core.worker.owned_container_present", return_value=False):
            second = self._poll([self._place("alpha", alpha), self._place("beta", beta)])
        self.assertEqual([item["host"] for item in second["submitted"]], ["alpha"])
        self.assertFalse(alpha.unresolved)
        self.assertEqual(self._runs(alpha), 1)

    def test_a_queued_run_fills_the_cap_on_the_next_pass(self):
        alpha = self._worker("alpha")
        beta = self._worker("beta")
        places = [self._place("alpha", alpha), self._place("beta", beta)]
        first = self._poll(places)
        self.assertEqual(first["submitted"][0]["host"], "alpha")
        self._advance()
        second = self._poll([self._place("alpha", alpha), self._place("beta", beta)])
        self.assertEqual(second["submitted"][0]["host"], "beta")
        self.assertIn({"reason": "host_full", "host": "alpha"}, second["skipped"])
        self.assertEqual(self._runs(alpha), 1)
        self.assertEqual(self._runs(beta), 1)
        self.assertEqual([item["host"] for item in self._saved()["submissions"]], ["alpha", "beta"])

    def test_an_image_mismatch_does_not_connect(self):
        calls = []

        def boom(_method, _params):
            calls.append(_method)
            raise PollError("WORKER_ERROR", "worker ssh call failed")

        x86 = self._worker("x86")
        result = self._poll(
            [
                {
                    "name": "arm",
                    "state": "/arm-state",
                    "cap": 1,
                    "image": ARM,
                    "ssh": "arm-host",
                    "caller": boom,
                },
                self._place("x86", x86),
            ]
        )
        self.assertEqual(calls, [])
        self.assertEqual(self.commands(), [])
        self.assertEqual(result["submitted"][0]["host"], "x86")
        self.assertIn({"reason": "image", "host": "arm"}, result["skipped"])
        self.assertEqual(self._runs(x86), 1)

    def test_an_omitted_image_matches_the_worker_runner_image(self):
        arm = self._worker("arm", runner_image=X86)
        x86 = self._worker("x86", runner_image=X86)
        result = self._poll(
            [self._place("arm", arm, image=ARM), self._place("x86", x86, image=X86)],
            image=None,
        )
        self.assertEqual(result["submitted"][0]["host"], "x86")
        self.assertEqual(self._runs(arm), 0)
        self.assertEqual(self._runs(x86), 1)
        self.assertIn({"reason": "image", "host": "arm"}, result["skipped"])

    def test_a_missing_runner_image_is_skipped_before_submission(self):
        worker = self._worker("fixture", runner_image=X86)
        (self.root / "bin" / "docker").write_text("#!/bin/sh\nexit 1\n")
        result = self._poll([self._place("fixture", worker)], image=None)
        self.assertEqual(result["submitted"], [])
        self.assertEqual(self._runs(worker), 0)
        self.assertIn({"reason": "not_ready", "host": "fixture"}, result["skipped"])

    def test_a_name_at_digest_matches_the_place_image(self):
        worker = self._worker("mac")
        result = self._poll([self._place("mac", worker)], image="example.invalid/runner@" + X86)
        self.assertEqual(result["submitted"][0]["host"], "mac")
        self.assertEqual(self._runs(worker), 1)

    def _restrict_pushes_to(self, branch):
        """Commit a workflow whose push trigger lists only ``branch``, and advance main."""

        path = self.seed / ".github/workflows/check.yml"
        path.write_text(WORKFLOW.replace("  push:\n", f"  push:\n    branches: [{branch}]\n"))
        _git(self.seed, "add", ".")
        _git(
            self.seed,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            "restrict pushes",
        )
        _git(self.seed, "push", "origin", "main")
        tip = self._tip()
        self.server.etags["branches"] = "branches-" + tip[:12]
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        return tip

    def test_a_push_the_workflow_does_not_list_never_waits_for_capacity(self):
        alpha = self._worker("alpha")
        self._fill(alpha)
        self._restrict_pushes_to("release")
        result = self._poll([self._place("alpha", alpha)], jobs=[JOB, LINT])
        self.assertEqual(result["waiting"], [])
        self.assertEqual(
            result["submitted"],
            [
                {"event": "push", "ref": "refs/heads/main", "triggered": False},
                {"event": "push", "ref": "refs/heads/main", "triggered": False},
            ],
        )
        self.assertFalse([item for item in self._saved()["submissions"] if "waiting" in item])
        reasons = [item.get("reason") for item in result["skipped"]]
        self.assertEqual(reasons.count("not_triggered"), 2)
        self.assertEqual(self._saved()["tips"]["refs/heads/main"], self._tip())

    def test_a_push_the_workflow_lists_still_waits_for_capacity(self):
        alpha = self._worker("alpha")
        self._fill(alpha)
        self._restrict_pushes_to("main")
        result = self._poll([self._place("alpha", alpha)], jobs=[JOB, LINT])
        self.assertEqual(result["submitted"], [])
        self.assertEqual([item["job_id"] for item in result["waiting"]], ["check", "lint"])

    def test_capacity_pressure_waits_once_and_admits_the_oldest_job_first(self):
        alpha = self._worker("alpha")
        filled = self._fill(alpha)
        first_clock = datetime(2026, 10, 9, tzinfo=UTC)
        later_clock = datetime(2026, 10, 9, 0, 5, tzinfo=UTC)
        places = [self._place("alpha", alpha)]
        first = self._poll(places, jobs=[JOB, LINT], clock=first_clock)
        self.assertEqual(first["submitted"], [])
        self.assertEqual(first["skipped"], [{"reason": "host_full", "host": "alpha"}])
        self.assertEqual(
            first["waiting"],
            [
                {
                    "reason": "capacity",
                    "since": "2026-10-09T00:00:00+00:00",
                    "event": "push",
                    "ref": "refs/heads/main",
                    "workflow": JOB[0],
                    "job_id": "check",
                },
                {
                    "reason": "capacity",
                    "since": "2026-10-09T00:00:00+00:00",
                    "event": "push",
                    "ref": "refs/heads/main",
                    "workflow": LINT[0],
                    "job_id": "lint",
                },
            ],
        )
        self.assertNotIn(str(self.poll_state), json.dumps(first["waiting"]))
        saved = self._saved()
        self.assertEqual(saved["tips"]["refs/heads/main"], self._tip())
        waiting = [item for item in saved["submissions"] if "waiting" in item]
        self.assertEqual(
            [item["waiting"]["request"]["job_id"] for item in waiting], ["check", "lint"]
        )
        self.assertEqual(waiting[0]["waiting"]["since"], "2026-10-09T00:00:00+00:00")
        self.assertEqual(waiting[0]["waiting"]["reason"], "capacity")
        self.assertNotIn("host", waiting[0])

        second = self._poll(places, jobs=[JOB, LINT], clock=later_clock)
        self.assertEqual(second["submitted"], [])
        self.assertNotIn("no_host", [item.get("reason") for item in second["skipped"]])
        self.assertEqual(second["skipped"], [{"reason": "host_full", "host": "alpha"}])
        self.assertEqual(second["waiting"], first["waiting"])
        self.assertEqual(len(self._saved()["submissions"]), 2)

        self._succeed(alpha, filled)
        third = self._poll(places, jobs=[JOB, LINT], clock=later_clock)
        self.assertEqual(len(third["submitted"]), 1)
        self.assertEqual(third["submitted"][0]["host"], "alpha")
        self.assertEqual([item["job_id"] for item in third["waiting"]], ["lint"])
        self.assertEqual(third["waiting"][0]["since"], "2026-10-09T00:00:00+00:00")
        self.assertNotIn("no_host", [item.get("reason") for item in third["skipped"]])
        admitted = next(
            item
            for item in self._saved()["submissions"]
            if item.get("run_id") == third["submitted"][0]["run_id"]
        )
        self.assertEqual(admitted.get("waiting"), None)
        self.assertNotIn("waiting", admitted)
        still = [item for item in self._saved()["submissions"] if "waiting" in item]
        self.assertEqual(still[0]["waiting"]["request"]["job_id"], "lint")

        self._succeed(alpha, third["submitted"][0]["run_id"])
        fourth = self._poll(places, jobs=[JOB, LINT], clock=later_clock)
        self.assertEqual(len(fourth["submitted"]), 1)
        self.assertEqual(fourth["waiting"], [])
        self.assertNotIn("no_host", [item.get("reason") for item in fourth["skipped"]])
        self.assertEqual([item for item in self._saved()["submissions"] if "waiting" in item], [])
        self.assertEqual(self._runs(alpha), 3)

    def _shared_worker(self, name="shared", runner_image=None):
        ssh_helper = self.root / f"fetch-{name}.py"
        ssh_helper.write_text(
            f"#!{sys.executable}\n"
            "import os\n"
            f"os.execvp('git-upload-pack', ['git-upload-pack', {str(self.remote)!r}])\n"
        )
        ssh_helper.chmod(0o755)
        _git(self.clone, "remote", "set-url", "origin", "git@fixture:acme/demo.git")
        _git(self.clone, "config", "core.sshCommand", shlex.quote(str(ssh_helper)))
        worker = Worker(self.clone, self.root / f"state-{name}", runner_image=runner_image)
        worker.start()
        worker.stop.set()
        worker.scheduler.join(timeout=5)
        if worker.scheduler.is_alive():
            self.fail("scheduler did not stop")
        worker.stop.clear()
        self.workers.append(worker)
        return worker

    def test_a_waiting_job_is_checked_out_again_when_it_shares_the_worker_clone(self):
        # A job that waited for capacity is submitted after later passes moved the
        # clone the worker snapshots. The worker would capture the wrong commit.
        tip = self._tip()
        elsewhere = self._advance()
        _git(self.clone, "fetch", "--quiet", "origin")
        _git(self.clone, "checkout", "--detach", "--force", "--quiet", elsewhere)
        pending = Pass.__new__(Pass)
        pending.clone = self.clone
        pending.ssh_host = None
        pending.remote_repository = str(self.clone)
        pending._place_checkout(tip)
        self.assertEqual(_git(self.clone, "rev-parse", "HEAD").stdout.strip(), tip)

    def test_waiting_job_on_shared_clone_submits_and_reports_tested_commit_after_clone_moves(self):
        first_tip = self._tip()
        shared = self._shared_worker("shared-wait")
        filled = self._fill(shared)
        places = [self._place("shared", shared, cap=1)]

        first_clock = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
        second_clock = datetime(2026, 11, 22, 12, 1, tzinfo=UTC)
        third_clock = datetime(2026, 11, 22, 12, 2, tzinfo=UTC)

        # Pass 1: capacity is full, so first_tip is queued in waiting backlog.
        pass1 = self._poll(places, jobs=[JOB], clock=first_clock)
        self.assertEqual(pass1["submitted"], [])
        self.assertEqual(len(pass1["waiting"]), 1)

        # Pass 2: another commit moves the shared clone while capacity is still full.
        second_tip = self._advance()
        pass2 = self._poll(places, jobs=[JOB], clock=second_clock)
        self.assertEqual(pass2["submitted"], [])
        self.assertEqual(_git(self.clone, "rev-parse", "HEAD").stdout.strip(), second_tip)

        # Pass 3: capacity frees up; waiting job for first_tip must snapshot first_tip, not second_tip.
        self._succeed(shared, filled)
        pass3 = self._poll(places, jobs=[JOB], clock=third_clock)
        self.assertEqual(len(pass3["submitted"]), 1)
        run_id = pass3["submitted"][0]["run_id"]
        record = shared.get(run_id)
        manifest = json.loads(
            (
                shared.state / "snapshots" / record["input"]["snapshot_id"] / "manifest.json"
            ).read_text()
        )
        self.assertEqual(manifest["base_commit"], first_tip)

        self._succeed(shared, run_id)
        pass4 = self._poll(places, jobs=[JOB], clock=third_clock)
        self.assertNotIn("errors", pass4)
        self.assertIn(
            {"run_id": run_id, "state": "success", "action": "posted"},
            pass4["statuses"],
        )

    def test_submissions_retry_checks_out_tested_commit_on_moved_shared_clone(self):
        first_tip = self._tip()
        shared = self._shared_worker("shared-retry")
        places = [self._place("shared", shared, cap=2)]

        first_pass = self._poll(places, jobs=[JOB])
        original_run_id = first_pass["submitted"][0]["run_id"]
        original_entry = next(
            row for row in self._saved()["submissions"] if row.get("run_id") == original_run_id
        )
        # Fail the original run with a setup error, then move the shared clone to second_tip.
        failed = shared.get(original_run_id)
        failed.update(
            state="failed",
            exit_code=None,
            error={"kind": "SETUP_FAILED", "message": "worker storage is full"},
        )
        with shared.guard, shared.db:
            shared.save(failed)

        second_tip = self._advance()
        self._poll(places, jobs=[JOB])
        self.assertEqual(_git(self.clone, "rev-parse", "HEAD").stdout.strip(), second_tip)

        # Operator retries the failed run on first_tip while shared clone sits on second_tip.
        db_path = shared.state / "runs.sqlite3"
        retried = retry_submission(
            self.poll_state,
            original_entry["key"],
            caller=self._caller(shared),
            request_for=lambda run_id: stored_request(db_path, run_id),
            clone=self.clone,
            host=original_entry["host"],
        )
        self.assertEqual(retried["action"], "submitted")
        new_run_id = retried["run_id"]
        self.assertEqual(_git(self.clone, "rev-parse", "HEAD").stdout.strip(), first_tip)
        new_record = shared.get(new_run_id)
        manifest = json.loads(
            (
                shared.state / "snapshots" / new_record["input"]["snapshot_id"] / "manifest.json"
            ).read_text()
        )
        self.assertEqual(manifest["base_commit"], first_tip)

        self._succeed(shared, new_run_id)
        decision = self._caller(shared)(
            "run.status",
            {
                "run_id": new_run_id,
                "tested_commit": first_tip,
                "status_sha": first_tip,
                "context": original_entry["context"],
            },
        )
        self.assertEqual(decision, {"action": "post", "state": "success"})

    def test_worker_submit_refuses_mismatched_commit_for_push_and_pull_request(self):
        first_tip = self._tip()
        second_tip = self._advance()
        _git(self.clone, "fetch", "--quiet", "origin")
        _git(self.clone, "checkout", "--detach", "--force", "--quiet", second_tip)
        shared = self._shared_worker("shared-guard")
        caller = self._caller(shared)
        snapshots_dir = shared.state / "snapshots"

        for event_name, extra in (
            ("push", {"ref": "refs/heads/main", "after": first_tip}),
            (
                "pull_request",
                {"ref": "refs/pull/1/merge", "after": first_tip, "action": "opened"},
            ),
        ):
            params = {
                "version": 1,
                "submission_key": f"mismatch-{event_name}",
                "workflow": JOB[0],
                "job_id": JOB[1],
                "event_name": event_name,
                "event": extra,
                "image": X86,
            }
            if event_name == "pull_request":
                params["activity_type"] = "opened"
            with self.assertRaises(PollError) as raised:
                caller("run.submit", params)
            self.assertEqual(raised.exception.kind, "SOURCE_UNSTABLE")
            self.assertIn("HEAD does not match the submitted commit", str(raised.exception))

        self.assertEqual(self._runs(shared), 0)
        published = list(snapshots_dir.iterdir()) if snapshots_dir.exists() else []
        self.assertEqual(published, [])

        # Once the clone is checked out to first_tip, submission succeeds with matching base_commit.
        _git(self.clone, "checkout", "--detach", "--force", "--quiet", first_tip)
        accepted = caller(
            "run.submit",
            {
                "version": 1,
                "submission_key": "matched-push",
                "workflow": JOB[0],
                "job_id": JOB[1],
                "event_name": "push",
                "event": {"ref": "refs/heads/main", "after": first_tip},
                "image": X86,
            },
        )
        manifest = json.loads(
            (snapshots_dir / accepted["input"]["snapshot_id"] / "manifest.json").read_text()
        )
        self.assertEqual(manifest["base_commit"], first_tip)

    def test_no_ready_place_records_nothing(self):
        alpha = self._worker("alpha")
        alpha.stop.set()
        result = self._poll([self._place("alpha", alpha)])
        self.assertEqual(result["submitted"], [])
        self.assertEqual(self._runs(alpha), 0)
        self.assertEqual(self._saved()["submissions"], [])
        self.assertEqual([item["reason"] for item in result["skipped"]], ["not_ready", "no_host"])
        self.assertEqual(result["skipped"][1]["workflow"], JOB[0])
        self.assertEqual(result["skipped"][1]["job_id"], JOB[1])
        self.assertEqual(result["skipped"][1]["event"], "push")

    def test_a_recorded_place_is_not_moved(self):
        alpha = self._worker("alpha")
        beta = self._worker("beta")
        first = self._poll([self._place("alpha", alpha), self._place("beta", beta)])
        run_id = first["submitted"][0]["run_id"]
        alpha.stop.set()
        self._advance()
        second = self._poll([self._place("alpha", alpha), self._place("beta", beta)])
        self.assertEqual(second["submitted"][0]["host"], "beta")
        saved = self._saved()
        old = next(item for item in saved["submissions"] if item["run_id"] == run_id)
        self.assertEqual(old["host"], "alpha")
        self.assertEqual(self._runs(alpha), 1)
        self.assertEqual(self._runs(beta), 1)

    def test_a_lost_run_is_posted_on_its_place(self):
        alpha = self._worker("alpha")
        beta = self._worker("beta")
        first = self._poll([self._place("alpha", alpha), self._place("beta", beta)])
        run_id = first["submitted"][0]["run_id"]
        record = alpha.get(run_id)
        record["state"] = "lost"
        record["exit_code"] = None
        with alpha.guard, alpha.db:
            alpha.save(record)
        self.server.requests.clear()
        second = self._poll([self._place("alpha", alpha), self._place("beta", beta)])
        self.assertEqual(second["submitted"], [])
        self.assertEqual(self._runs(alpha), 1)
        self.assertEqual(self._runs(beta), 0)
        posts = [item for item in self.server.requests if item["method"] == "POST"]
        self.assertEqual(json.loads(posts[0]["body"])["state"], "error")
        self.assertEqual(self._saved()["submissions"][0]["host"], "alpha")
        self.assertEqual(self._saved()["submissions"][0]["run_id"], run_id)
        saved = self._saved()
        self.assertNotIn(saved["submissions"][0]["key"], saved["completed"])
        third = self._poll([self._place("alpha", alpha), self._place("beta", beta)])
        self.assertEqual(
            third["statuses"],
            [
                {"run_id": run_id, "state": "error", "action": "skip"},
            ],
        )
        self.assertEqual(self._saved()["submissions"], saved["submissions"])
        self.assertEqual(self._runs(alpha), 1)
        self.assertEqual(self._runs(beta), 0)

    def test_an_unknown_host_is_left(self):
        alpha = self._worker("alpha")
        first = self._poll([self._place("alpha", alpha, cap=2)])
        run_id = first["submitted"][0]["run_id"]
        saved = self._saved()
        saved["submissions"][0]["host"] = "retired"
        (self.poll_state / "poll.json").write_text(json.dumps(saved) + "\n")
        self._advance()
        second = self._poll([self._place("alpha", alpha, cap=2)])
        self.assertEqual(second["submitted"][0]["host"], "alpha")
        again = self._saved()
        retired = next(item for item in again["submissions"] if item["host"] == "retired")
        self.assertEqual(retired["run_id"], run_id)
        self.assertIn({"reason": "host_unknown", "host": "retired"}, second["skipped"])
        self.assertEqual(self._runs(alpha), 2)

    def test_an_unreachable_claim_is_not_moved(self):
        alpha = self._worker("alpha")
        beta = self._worker("beta")
        failing = {"on": False}

        def caller(method, params):
            if failing["on"]:
                raise PollError("WORKER_ERROR", "worker ssh call failed")
            return self._caller(alpha)(method, params)

        self._poll([self._place("alpha", alpha, caller=caller), self._place("beta", beta)])
        saved = self._saved()
        self.assertEqual(saved["submissions"][0]["host"], "alpha")
        saved["submissions"][0].pop("run_id")
        saved["tips"] = {}
        (self.poll_state / "poll.json").write_text(json.dumps(saved) + "\n")
        failing["on"] = True
        self.server.etags["branches"] = "branches-again"
        result = self._poll([self._place("alpha", alpha, caller=caller), self._place("beta", beta)])
        self.assertEqual(result["submitted"], [])
        self.assertEqual(self._runs(beta), 0)
        self.assertEqual(self._runs(alpha), 1)
        again = self._saved()
        self.assertEqual(again["submissions"][0]["host"], "alpha")
        self.assertNotIn("run_id", again["submissions"][0])
        self.assertIn({"reason": "unreachable", "host": "alpha"}, result["skipped"])

    def _stale_claim_setup(self, claimed_at, keep_tips=False):
        alpha = self._worker("alpha")
        beta = self._worker("beta")
        failing = {"on": False}

        def caller(method, params):
            if failing["on"]:
                raise PollError("WORKER_ERROR", "worker ssh call failed")
            return self._caller(alpha)(method, params)

        self._poll([self._place("alpha", alpha, caller=caller), self._place("beta", beta)])
        saved = self._saved()
        self.assertEqual(saved["submissions"][0]["host"], "alpha")
        saved["submissions"][0].pop("run_id")
        saved["submissions"][0]["state"] = "claimed"
        saved["submissions"][0]["pending"] = False
        if claimed_at is not None:
            saved["submissions"][0]["claimed_at"] = claimed_at
        if keep_tips:
            self.assertIn(saved["submissions"][0]["tested_commit"], saved["tips"].values())
        else:
            saved["tips"] = {}
        (self.poll_state / "poll.json").write_text(json.dumps(saved) + "\n")
        failing["on"] = True
        self.server.etags["branches"] = "branches-again"
        return alpha, beta, caller

    def test_a_claim_that_never_got_a_run_is_released_and_placed_again(self):
        alpha, beta, caller = self._stale_claim_setup("2020-01-01T00:00:00+00:00")
        result = self._poll([self._place("alpha", alpha, caller=caller), self._place("beta", beta)])
        released = [item for item in result["skipped"] if item.get("reason") == "claim_released"]
        self.assertEqual(len(released), 1)
        self.assertEqual(released[0]["host"], "alpha")
        self.assertGreater(released[0]["age_seconds"], 600)
        self.assertEqual(self._runs(beta), 1)
        again = self._saved()
        self.assertEqual([item["host"] for item in again["submissions"]], ["beta"])
        self.assertIn("run_id", again["submissions"][0])
        self.assertEqual(result["submitted"][0]["host"], "beta")

    def test_a_released_claim_on_a_tip_already_seen_is_placed_again(self):
        alpha, beta, caller = self._stale_claim_setup("2020-01-01T00:00:00+00:00", keep_tips=True)
        result = self._poll([self._place("alpha", alpha, caller=caller), self._place("beta", beta)])
        self.assertEqual(self._runs(beta), 1)
        self.assertEqual(result["submitted"][0]["host"], "beta")
        again = self._saved()
        self.assertEqual([item["host"] for item in again["submissions"]], ["beta"])

    def test_a_young_claim_is_left_alone_and_a_new_one_is_stamped(self):
        alpha, beta, caller = self._stale_claim_setup(None)
        result = self._poll([self._place("alpha", alpha, caller=caller), self._place("beta", beta)])
        self.assertFalse(
            [item for item in result["skipped"] if item.get("reason") == "claim_released"]
        )
        self.assertEqual(self._runs(beta), 0)
        kept = self._saved()["submissions"][0]
        self.assertEqual(kept["host"], "alpha")
        self.assertNotIn("run_id", kept)
        self.assertIsInstance(kept["claimed_at"], str)

    def _remote_place(self, name, worker, fail_submit):
        os.environ["SSH_REMOTE_PATH"] = "/remote/worker"
        os.environ["SSH_LOCAL_PATH"] = str(worker.repository)
        base = self._caller(worker, repository="/remote/worker")
        calls = {"submit": 0}

        def caller(method, params):
            if method == "run.submit":
                calls["submit"] += 1
                if fail_submit["on"]:
                    if fail_submit.get("lose_response"):
                        base(method, params)
                    raise PollError("WORKER_ERROR", "worker ssh call failed")
            return base(method, params)

        return self._place(name, worker, ssh="worker-host", caller=caller), calls

    def _pinned(self):
        return [
            item
            for item in self._saved()["submissions"]
            if "waiting" in item and item["waiting"].get("pin") == "alpha"
        ]

    def test_a_failed_host_call_does_not_end_the_pass(self):
        alpha = self._worker("alpha")
        beta = self._worker("beta")
        fail = {"on": True}
        remote, calls = self._remote_place("alpha", alpha, fail)
        result = self._poll([remote, self._place("beta", beta)], jobs=[JOB, LINT])
        self.assertEqual(calls["submit"], 1)
        self.assertIn({"reason": "unreachable", "host": "alpha"}, result["skipped"])
        self.assertEqual(self._runs(alpha), 0)
        self.assertEqual(self._runs(beta), 1)
        self.assertEqual([item["host"] for item in result["submitted"]], ["beta"])
        for entry in self._saved()["submissions"]:
            self.assertTrue("run_id" in entry or entry["waiting"]["pin"] == "alpha")
        self.assertEqual(len(self._pinned()), 1)

        fail["on"] = False
        again = self._poll([remote, self._place("beta", beta)], jobs=[JOB, LINT])
        self.assertEqual(self._runs(alpha), 1)
        self.assertEqual(self._runs(beta), 1)
        self.assertEqual(again["submitted"][0]["host"], "alpha")
        self.assertEqual(self._pinned(), [])

    def test_a_submit_whose_answer_was_lost_is_never_sent_to_another_worker(self):
        alpha = self._worker("alpha")
        beta = self._worker("beta")
        fail = {"on": True, "lose_response": True}
        remote, _calls = self._remote_place("alpha", alpha, fail)
        self._poll([remote, self._place("beta", beta)], jobs=[JOB, LINT])
        self.assertEqual(self._runs(alpha), 1)
        self.assertEqual(self._runs(beta), 1)
        key = self._pinned()[0]["key"]

        fail["on"] = False
        again = self._poll([remote, self._place("beta", beta)], jobs=[JOB, LINT])
        self.assertEqual(self._runs(alpha), 1)
        self.assertEqual(self._runs(beta), 1)
        self.assertEqual(again["submitted"][0]["host"], "alpha")
        entry = next(item for item in self._saved()["submissions"] if item["key"] == key)
        self.assertEqual(entry["host"], "alpha")
        self.assertIn("run_id", entry)

    def test_a_job_that_waited_stays_pinned_to_the_host_that_failed(self):
        alpha = self._worker("alpha")
        filled = self._fill(alpha)
        fail = {"on": True}
        remote, calls = self._remote_place("alpha", alpha, fail)
        first = self._poll([remote])
        self.assertEqual(first["submitted"], [])
        since = first["waiting"][0]["since"]
        self._succeed(alpha, filled)
        second = self._poll([remote])
        self.assertEqual(calls["submit"], 1)
        self.assertIn({"reason": "unreachable", "host": "alpha"}, second["skipped"])
        waiting = self._pinned()
        self.assertEqual(len(waiting), 1)
        self.assertNotIn("host", waiting[0])
        self.assertNotIn("run_id", waiting[0])
        self.assertEqual(waiting[0]["waiting"]["since"], since)
        fail["on"] = False
        third = self._poll([remote])
        self.assertEqual(self._runs(alpha), 2)
        self.assertEqual(third["submitted"][0]["host"], "alpha")

    def test_a_repository_mismatch_uses_the_next_place(self):
        alpha = self._worker("alpha", origin="https://github.com/other/name.git")
        beta = self._worker("beta")
        result = self._poll([self._place("alpha", alpha), self._place("beta", beta)])
        self.assertEqual(result["submitted"][0]["host"], "beta")
        self.assertEqual(self._runs(alpha), 0)
        self.assertEqual(self._runs(beta), 1)
        self.assertIn({"reason": "repository", "host": "alpha"}, result["skipped"])

    def test_ssh_place_records_the_place_name(self):
        worker = self._worker("remote")
        os.environ["SSH_REMOTE_PATH"] = "/remote/worker"
        os.environ["SSH_LOCAL_PATH"] = str(worker.repository)
        result = self._poll(
            [
                self._place(
                    "linux-1",
                    worker,
                    ssh="worker-host",
                    caller=self._caller(worker, repository="/remote/worker"),
                )
            ]
        )
        self.assertEqual(result["submitted"][0]["host"], "linux-1")
        saved = self._saved()
        self.assertEqual(saved["submissions"][0]["host"], "linux-1")
        self.assertNotIn("worker-host", json.dumps(saved["submissions"]))
        self.assertNotIn("/remote/worker", json.dumps(saved))
        tip = self._tip()
        repo = Path(worker.repository)
        self.assertEqual(_git(repo, "rev-parse", "HEAD").stdout.strip(), tip)
        self.assertEqual((repo / ".github/workflows/check.yml").read_text(), WORKFLOW)
        self.assertFalse((repo / "README").exists())
        posts = [item for item in self.server.requests if item["method"] == "POST"]
        self.assertEqual(json.loads(posts[0]["body"])["state"], "pending")
        flat = [arg for command in self.commands() for arg in command]
        self.assertIn("BatchMode=yes", flat)
        self.assertIn("worker-host", flat)
        self.assertIn("/remote/worker", flat)
        self.assertIn("unpack-objects", flat)
        self.assertNotIn("fetch", flat)
        for command in self.commands():
            self.assertEqual(command[:2], ["-o", "BatchMode=yes"])
            self.assertNotIn("--docker-socket", command)
            self.assertNotIn("--app-key", command)
            for flag in ("-L", "-R", "-D", "-W", "-N"):
                self.assertNotIn(flag, command)


class PlaceFlagTests(unittest.TestCase):
    def test_invalid_job_allow_lists_are_refused_by_the_place_parser(self):
        base = {"name": "first", "state": "/state", "cap": 1, "image": X86}
        for jobs in (
            None,
            [],
            "check",
            {},
            [1],
            [True],
            [""],
            ["check", "check"],
            ["unknown"],
            ["check", "unknown"],
        ):
            with self.subTest(jobs=jobs):
                args = Namespace(
                    place=[json.dumps({**base, "jobs": jobs})],
                    job=[JOB, LINT],
                    ssh_host=None,
                    remote_state=None,
                )
                with self.assertRaises(PollError) as raised:
                    _places_from_args(args)
                self.assertEqual(raised.exception.kind, "INVALID_PARAMS")

    def test_unknown_job_is_refused_before_the_cli_reads_an_app_key(self):
        with tempfile.TemporaryDirectory(prefix="place-jobs-") as directory:
            root = Path(directory)
            place = json.dumps(
                {
                    "name": "first",
                    "ssh": "worker-host",
                    "state": "/state",
                    "cap": 1,
                    "image": X86,
                    "jobs": ["unknown"],
                }
            )
            env = os.environ.copy()
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "execution_core",
                    "--state",
                    str(root),
                    "poll",
                    "--repository",
                    "acme/demo",
                    "--clone",
                    str(root),
                    "--job",
                    *JOB,
                    "--app-key",
                    str(root / "missing-key.pem"),
                    "--place",
                    place,
                ],
                capture_output=True,
                text=True,
                timeout=10,
                env=env,
                check=False,
            )
            self.assertEqual(result.returncode, 1)
            error = json.loads(result.stderr)["error"]
            self.assertEqual(error["kind"], "INVALID_PARAMS")
            self.assertIn("jobs", error["message"])

    def test_a_bad_place_is_refused(self):
        base = {"name": "mac", "state": "/state", "cap": 1, "image": X86}
        samples = [
            "-",
            "{",
            "[]",
            json.dumps({**base, "name": "-mac"}),
            json.dumps({**base, "cap": 0}),
            json.dumps({**base, "cap": True}),
            json.dumps({**base, "cap": 101}),
            json.dumps({**base, "image": "ubuntu:latest"}),
            json.dumps({**base, "extra": 1}),
            json.dumps({**base, "state": "-state"}),
            json.dumps({**base, "ssh": "-host"}),
            json.dumps({**base, "state": "remote\nstate"}),
        ]
        for text in samples:
            with self.subTest(text=text):
                args = Namespace(place=[text], ssh_host=None, remote_state=None)
                with self.assertRaises(PollError) as raised:
                    _places_from_args(args)
                self.assertEqual(raised.exception.kind, "INVALID_PARAMS")
                self.assertEqual(str(raised.exception), "place is not accepted")

    def test_a_repeated_place_name_is_refused(self):
        text = json.dumps({"name": "mac", "state": "/state", "cap": 1, "image": X86})
        args = Namespace(place=[text, text], ssh_host=None, remote_state=None)
        with self.assertRaises(PollError) as raised:
            _places_from_args(args)
        self.assertEqual(str(raised.exception), "place is not accepted")

    def test_place_and_ssh_flags_are_refused_before_ssh_runs(self):
        tmp = tempfile.TemporaryDirectory(prefix="place-flag-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        marker = root / "ssh-ran"
        bindir = root / "bin"
        bindir.mkdir()
        ssh = bindir / "ssh"
        ssh.write_text("#!/bin/sh\necho ran > " + shlex.quote(str(marker)) + "\nexit 9\n")
        ssh.chmod(0o755)
        env = os.environ.copy()
        env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        place = json.dumps({"name": "mac", "state": "/state", "cap": 1, "image": X86})
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "execution_core",
                "--state",
                str(root),
                "poll",
                "--repository",
                "acme/demo",
                "--clone",
                str(root),
                "--job",
                ".github/workflows/check.yml",
                "check",
                "--credential-file",
                str(root / "token"),
                "--place",
                place,
                "--ssh-host",
                "worker-host",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
            cwd=Path(__file__).resolve().parents[1],
            check=False,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("place and ssh host are set separately", result.stderr)
        self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()

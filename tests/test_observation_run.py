# SPDX-License-Identifier: MIT
"""Observation jobs run in real containers and are reported by a real worker.

The unit tests in test_policy and test_status_view build step records by hand.
These run each job in Docker through an in-process worker and ask the worker
for the reporting decision, so the record shape the policy reads is the one a
run actually leaves behind.
"""

from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from dockerutil import reconcile_worker_state
from execution_core import test_policy
from execution_core.checks import post_commit_status
from execution_core.protocol import canonical
from execution_core.worker import Worker
from schema_support import validate_response, validator

JOB = "observe-latency"
REPOSITORY = "acme/sample"
CONTEXT = f"rookrunner/observations.yml/{JOB}"
RULE = {"policy": "advisory", "review": "acme/sample#10"}

# The fixture stands in for Node: it runs the action entry as a shell script.
NODE = """\
#!/bin/sh
if [ "$1" = "--version" ]; then
  printf '%s\\n' v24.0.0
  exit 0
fi
exec /bin/sh "$@"
"""
ACTION = """\
name: Cleanup
description: main and post
inputs:
  post:
    description: exit code of the post entry
    default: "0"
runs:
  using: node24
  main: main.js
  post: post.js
"""
MAIN_JS = "#!/bin/sh\nprintf '%s\\n' main\n"
POST_JS = "#!/bin/sh\nprintf '%s\\n' post\nexit \"$INPUT_POST\"\n"


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", repo, *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo, message):
    _git(repo, "add", ".")
    _git(
        repo,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-m",
        message,
    )
    return _git(repo, "rev-parse", "HEAD")


def _workflow(*steps):
    lines = [
        "on: pull_request",
        "jobs:",
        f"  {JOB}:",
        "    runs-on: ubuntu-latest",
        "    steps:",
    ]
    for step in steps:
        lines.extend(step)
    return "\n".join(lines) + "\n"


def _run(command, step_id=None):
    head = f"      - id: {step_id}" if step_id else "      - name: setup"
    return [head, f"        run: {command}"]


class ObservationRunTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if shutil.which("docker") is None:
            raise AssertionError("Docker is required")
        cls.image_root = tempfile.TemporaryDirectory(prefix="observation-image-")
        root = Path(cls.image_root.name)
        (root / "Dockerfile").write_text("FROM python:3.12-slim\n")
        cls.tag = "rookrunner-observation-fixture"
        subprocess.run(
            ["docker", "build", "--quiet", "-t", cls.tag, str(root)],
            check=True,
            capture_output=True,
        )
        cls.image = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{.Id}}", cls.tag],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    @classmethod
    def tearDownClass(cls):
        subprocess.run(["docker", "rmi", "-f", cls.tag], capture_output=True)
        cls.image_root.cleanup()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="observation-run-")
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.state = self.root / "state"
        self.remote = self.root / "remote"
        self.repo.mkdir()
        self.remote.mkdir()
        _git(self.repo, "init", "--initial-branch=main")
        binary = self.root / "node24" / "bin" / "node"
        binary.parent.mkdir(parents=True)
        binary.write_text(NODE)
        binary.chmod(0o755)
        self.node = self.root / "node24"
        action = self.remote / "acme" / "cleanup.git"
        action.mkdir(parents=True)
        _git(action, "init", "--initial-branch=main")
        _git(action, "config", "uploadpack.allowReachableSHA1InWant", "true")
        _git(action, "config", "uploadpack.allowAnySHA1InWant", "true")
        (action / "action.yml").write_text(ACTION)
        (action / "main.js").write_text(MAIN_JS)
        (action / "post.js").write_text(POST_JS)
        self.pin = _commit(action, "cleanup")
        self.worker = None
        self.keys = 0

    def tearDown(self):
        if self.worker is not None:
            self.gate.set()
            self.worker.close()
        reconcile_worker_state(self.repo, self.state)
        self.tmp.cleanup()

    def _uses(self, post):
        return [
            "      - id: cleanup",
            f"        uses: acme/cleanup@{self.pin}",
            "        with:",
            f'          post: "{post}"',
        ]

    def _start(self, workflow):
        path = self.repo / test_policy.WORKFLOW
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(workflow)
        self.commit = _commit(self.repo, "observation")
        self.worker = Worker(
            self.repo,
            self.state,
            action_remote=str(self.remote),
            node24=self.node,
        )
        # Hold the queue so the pending decision is read before the job runs.
        self.gate = threading.Event()
        execute = self.worker.execute_queue

        def held():
            self.gate.wait()
            execute()

        self.worker.execute_queue = held
        self.worker.start()

    def _rpc(self, method, params):
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        validator("Request").validate(body)
        reply = self.worker.response(canonical(body).encode())
        validate_response(method, reply)
        self.assertNotIn("error", reply, reply)
        return reply["result"]

    def _submit(self):
        self.keys += 1
        return self._rpc(
            "run.submit",
            {
                "version": 1,
                "submission_key": f"key-{self.keys}",
                "workflow": test_policy.WORKFLOW,
                "job_id": JOB,
                "event": {"kind": "local", "repository": {"full_name": REPOSITORY}},
                "image": self.image,
            },
        )

    def _decision(self, run_id, context=CONTEXT):
        decision = self._rpc(
            "run.status",
            {
                "run_id": run_id,
                "tested_commit": self.commit,
                "status_sha": self.commit,
                "context": context,
                "checks": True,
            },
        )
        validator("StatusResult").validate(decision)
        return decision

    def _finish(self, run_id):
        self.gate.set()
        deadline = time.monotonic() + 120
        record = None
        while time.monotonic() < deadline:
            record = self._rpc("run.get", {"run_id": run_id})
            if record["state"] in {"succeeded", "failed", "cancelled", "lost"}:
                return record
            time.sleep(0.05)
        self.fail(f"run did not finish: {record}")

    def _observe(self, workflow, *, registered=True):
        """Run the job once with the reviewed rule in place, or without it.

        Returns the pending decision, the finished record and the final decision.
        """
        self._start(workflow)
        baseline = self._submit()
        self.assertNotIn("test_policy", baseline)
        key = (REPOSITORY, JOB, baseline["input"]["plan_digest"])
        rules = {key: RULE} if registered else {}
        with patch.dict(test_policy.REVIEWED, rules):
            accepted = self._submit()
        self.assertEqual(accepted.get("test_policy"), RULE if registered else None)
        pending = self._decision(accepted["run_id"])
        self.assertEqual(pending["state"], "pending")
        self._finish(baseline["run_id"])
        record = self._finish(accepted["run_id"])
        return pending, record, self._decision(accepted["run_id"])

    def test_failed_assertion_with_a_matching_rule_is_neutral(self):
        pending, record, final = self._observe(
            _workflow(_run("echo ready"), _run("echo slow; exit 1", "test"))
        )
        # The raw result is kept: only the check conclusion changes.
        self.assertEqual((record["state"], record["exit_code"]), ("failed", 1))
        self.assertIsNone(record["error"])
        self.assertEqual([s["status"] for s in record["steps"]], ["succeeded", "failed"])
        self.assertEqual(record["steps"][-1]["id"], "test")
        self.assertTrue(test_policy.assertion_failure(record))
        self.assertEqual(final["state"], "failure")
        self.assertEqual(final["check_conclusion"], "neutral")
        self.assertTrue(final["check_summary"].startswith("advisory: "))
        self.assertIn("slow", final["check_text"])
        # No commit status is posted at either end, so none is left pending.
        self.assertTrue(pending["check_only"])
        self.assertFalse(post_commit_status(pending))
        self.assertFalse(post_commit_status(final))
        # Another context of the same run is not excused.
        other = self._decision(record["run_id"], "rookrunner/release.yml/test")
        self.assertEqual(other["check_conclusion"], "failure")
        self.assertTrue(post_commit_status(other))

    def test_the_same_failure_without_a_rule_blocks(self):
        pending, record, final = self._observe(_workflow(_run("exit 1", "test")), registered=False)
        self.assertTrue(test_policy.assertion_failure(record))
        self.assertNotIn("check_only", pending)
        self.assertTrue(post_commit_status(pending))
        self.assertEqual(final["check_conclusion"], "failure")
        self.assertTrue(post_commit_status(final))

    def test_a_passing_observation_clears_with_a_success_status(self):
        pending, record, final = self._observe(_workflow(_run("exit 0", "test")))
        self.assertEqual(record["state"], "succeeded")
        self.assertFalse(post_commit_status(pending))
        self.assertEqual((final["state"], final["check_conclusion"]), ("success", "success"))

    def _blocks(self, workflow):
        _pending, record, final = self._observe(workflow)
        self.assertEqual(record["state"], "failed")
        self.assertFalse(test_policy.assertion_failure(record))
        self.assertEqual(final["check_conclusion"], "failure")
        self.assertTrue(post_commit_status(final))
        return record

    def test_failed_setup_blocks(self):
        record = self._blocks(_workflow(_run("exit 1"), _run("exit 0", "test")))
        self.assertEqual([s["status"] for s in record["steps"]], ["failed", "skipped"])

    def test_a_tool_error_blocks(self):
        self.assertEqual(self._blocks(_workflow(_run("exit 2", "test")))["exit_code"], 2)

    # A post step's record follows the test step, so a job that uses an action
    # with a post step never qualifies. That fails closed in both directions.

    def test_failed_cleanup_after_a_passing_test_blocks(self):
        record = self._blocks(_workflow(self._uses(1), _run("exit 0", "test")))
        self.assertEqual(record["exit_code"], 1)
        self.assertEqual([s["id"] for s in record["steps"]], ["cleanup", "test", "cleanup"])
        self.assertEqual(
            [s["status"] for s in record["steps"]], ["succeeded", "succeeded", "failed"]
        )

    def test_failed_test_before_a_clean_cleanup_blocks(self):
        record = self._blocks(_workflow(self._uses(0), _run("exit 1", "test")))
        self.assertEqual(record["exit_code"], 1)
        self.assertEqual([s["id"] for s in record["steps"]], ["cleanup", "test", "cleanup"])
        self.assertEqual(
            [s["status"] for s in record["steps"]], ["succeeded", "failed", "succeeded"]
        )


if __name__ == "__main__":
    unittest.main()

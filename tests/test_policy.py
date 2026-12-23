# SPDX-License-Identifier: MIT
from datetime import date
import unittest
from unittest.mock import patch

from execution_core import test_policy
from execution_core.plan import plan_workflow

WORKFLOW = b"""on: pull_request
jobs:
  observe-latency:
    runs-on: ubuntu-latest
    steps:
      - id: test
        run: ./check-latency
"""


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.job = "observe-latency"
        self.repo = "acme/sample"
        self.today = date(2026, 12, 23)
        planned = plan_workflow(WORKFLOW, self.job)
        self.plan = planned["plan"]
        self.inputs = dict(
            workflow=".github/workflows/observations.yml",
            job_id=self.job,
            plan_digest=planned["digest"],
        )
        self.key = (self.repo, self.job, planned["digest"])

    def select(self, rule, **changes):
        with patch.dict(test_policy.REVIEWED, {self.key: rule}):
            return test_policy.select(self.repo, self.inputs | changes, self.plan, self.today)

    def test_only_explicit_review_for_exact_observation(self):
        for policy in ("experimental", "quarantined", "advisory"):
            rule = dict(policy=policy, review="acme/sample#10")
            if policy == "quarantined":
                rule.update(ticket="CI-59", expires="2026-12-24")
            self.assertEqual(self.select(rule), rule)
            self.assertIsNone(self.select(rule | dict(review="")))
            self.assertIsNone(self.select(rule, plan_digest="f" * 64))
            self.assertIsNone(self.select(rule, workflow=".github/workflows/release-check.yml"))
            self.assertIsNone(self.select(rule, job_id="security"))
        self.assertIsNone(self.select(dict(policy="ignored", review="acme/sample#10")))
        for prop in ("if", "strategy", "needs"):
            self.plan["job"][prop] = "conditional"
            self.assertIsNone(self.select(rule))
            self.plan["job"].pop(prop)
        self.plan["job"]["steps"][-1]["id"] = "build"
        self.assertIsNone(self.select(rule))

    def test_quarantine_expires_at_start_of_utc_date(self):
        rule = dict(policy="quarantined", review="acme/sample#10")
        self.assertIsNone(self.select(rule | dict(expires="2026-12-24")))
        for expires in ("", "bad", "2026-12-22", "2026-12-23"):
            self.assertIsNone(self.select(rule | dict(ticket="CI-12", expires=expires)))
        record = dict(test_policy=rule | dict(ticket="CI-12", expires="2026-12-23"))
        self.assertEqual(test_policy.effective(record, self.today), "required")

    def test_failed_setup_is_not_a_test_failure(self):
        step = dict(status="failed", exit_code=1, id="test")
        result = dict(steps=[step], exit_code=1, state="failed")
        self.assertTrue(test_policy.assertion_failure(result))
        for changes in (
            dict(steps=[]),
            dict(exit_code=127),
            dict(error="setup"),
            dict(state="cancelled"),
            dict(steps=[step, step]),
            dict(steps=[step | dict(id="compile")]),
        ):
            self.assertFalse(test_policy.assertion_failure(result | changes))

    def test_finished_quarantine_is_stable_across_expiry(self):
        rule = dict(
            policy="quarantined", review="acme/sample#10", ticket="CI-12", expires="2026-12-23"
        )
        record = dict(test_policy=rule, finished_at="2026-12-22T23:59:59Z")
        self.assertEqual(test_policy.effective(record, self.today), "quarantined")
        record["finished_at"] = "2026-12-22T23:59:59-01:00"
        self.assertEqual(test_policy.effective(record, self.today), "required")
        for value in ("20261224", None, "2027-03-32"):
            self.assertIsNone(self.select(rule | dict(expires=value)))

    def test_submission_uses_installed_policy(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from execution_core.worker import Worker
        from test_runner_image import _init, _write, _commit, NAMED
        from schema_support import validate_response

        with TemporaryDirectory() as root:
            repo = Path(root) / "repo"
            _init(repo)
            _write(repo, test_policy.WORKFLOW, WORKFLOW.decode())
            _commit(repo, "observation")
            worker = Worker(repo, Path(root) / "state", runner_image=NAMED)
            worker.execute_queue = lambda: worker.stop.wait()
            worker.start()
            try:
                params = dict(
                    version=1,
                    submission_key="one",
                    workflow=test_policy.WORKFLOW,
                    job_id=self.job,
                    event={"kind": "local", "repository": {"full_name": self.repo}},
                )
                baseline = worker.submit_workflow(params)
                self.assertNotIn("test_policy", baseline)
                rule = dict(policy="advisory", review="acme/sample#10")
                with patch.dict(test_policy.REVIEWED, {self.key: rule}):
                    accepted = worker.submit_workflow(params | dict(submission_key="two"))
                self.assertEqual(accepted["test_policy"], rule)
                validate_response("run.get", {"jsonrpc": "2.0", "id": 1, "result": accepted})
            finally:
                worker.close()

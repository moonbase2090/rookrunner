# SPDX-License-Identifier: MIT
"""Reviewed exceptions apply only to individual observation jobs.

The registry ships with the worker. Never read policy from a submitted checkout,
event, step output, or environment. A plan change requires fresh approval.
"""

from datetime import UTC, date, datetime
import re

WORKFLOW = ".github/workflows/observations.yml"
OPTIONAL = ("advisory", "experimental", "quarantined")

# (repository, observation job id, plan digest) -> reviewed exception.
# A downgrade is a trunk change in this repository. See docs/test-policy.md.
REVIEWED = {}


def select(repository, inputs, plan, today):
    if inputs["workflow"] != WORKFLOW:
        return None
    job = plan["job"]
    name = inputs["job_id"]
    if (
        not re.fullmatch(r"observe-[a-z0-9-]+", name)
        or job["id"] != name
        or len(plan["jobs"]) != 1
        or job.get("strategy")
        or job.get("needs")
        or job.get("if")
    ):
        return None
    steps = job.get("steps", [])
    if (
        not steps
        or steps[-1].get("id") != "test"
        or not steps[-1].get("run")
        or steps[-1].get("if")
    ):
        return None
    rule = REVIEWED.get((repository, name, inputs["plan_digest"]))
    return dict(rule) if _valid(rule, today) else None


def _valid(rule, today):
    if not isinstance(rule, dict) or not all(isinstance(v, str) for v in rule.values()):
        return False
    if rule.get("policy") not in OPTIONAL or not re.fullmatch(
        r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[1-9][0-9]*", rule.get("review", "")
    ):
        return False
    if rule["policy"] != "quarantined":
        return set(rule) == {"policy", "review"}
    if set(rule) != {"policy", "review", "ticket", "expires"} or not re.fullmatch(
        r"[A-Z][A-Z0-9]*-[1-9][0-9]*", rule.get("ticket", "")
    ):
        return False
    try:
        expiry = date.fromisoformat(rule["expires"])
    except ValueError:
        return False
    return expiry.isoformat() == rule["expires"] and today < expiry


def effective(record, today):
    rule = record.get("test_policy")
    if not rule:
        return "required"
    if record.get("finished_at"):
        try:
            finished = datetime.fromisoformat(record["finished_at"])
            if finished.tzinfo is None:
                return "required"
            today = finished.astimezone(UTC).date()
        except (TypeError, ValueError):
            return "required"
    return rule["policy"] if _valid(rule, today) else "required"


def assertion_failure(record):
    """Only an explicit test result can be non-blocking. Never excuse setup."""
    steps = record.get("steps") or []
    return bool(
        record.get("state") == "failed"
        and record.get("exit_code") == 1
        and not record.get("error")
        and steps
        and steps[-1].get("id") == "test"
        and steps[-1].get("status") == "failed"
        and steps[-1].get("exit_code") == 1
        and not steps[-1].get("error")
        and all(s.get("status") == "succeeded" for s in steps[:-1])
    )


def annotate(runs, recent, today):
    """Compare only observed test results on this worker, never across projects."""
    groups = {}
    observations = []
    for row, (record, _) in zip(runs, recent, strict=True):
        if (
            not row["repository"]
            or row["workflow"] != WORKFLOW
            or not re.fullmatch(r"observe-[a-z0-9-]+", row["job_id"] or "")
        ):
            continue
        policy = effective(record, today)
        row["test_policy"] = policy
        failed = assertion_failure(record)
        if failed and policy in OPTIONAL:
            row["non_blocking"] = True
        inputs = record.get("input") or {}
        if not inputs.get("plan_digest") or not inputs.get("image_digest"):
            continue
        key = (row["repository"], row["job_id"], inputs["plan_digest"], inputs["image_digest"])
        observations.append((row, key))
        if not failed and (
            row["state"] != "succeeded"
            or row["exit_code"] != 0
            or not record.get("steps")
            or record["steps"][-1].get("id") != "test"
            or record["steps"][-1].get("status") != "succeeded"
        ):
            continue
        stats = groups.setdefault(key, {"runs": 0, "failures": 0, "revisions": {}})
        stats["runs"] += 1
        stats["failures"] += int(failed)
        revision = inputs.get("tested_commit")
        if revision:
            stats["revisions"].setdefault(revision, set()).add(failed)
    for row, key in observations:
        stats = groups.get(key)
        if stats:
            row["test_samples"] = stats["runs"]
            row["test_failures"] = stats["failures"]
            if row["test_policy"] == "required" and any(
                len(s) > 1 for s in stats["revisions"].values()
            ):
                row["suggest_quarantine"] = True

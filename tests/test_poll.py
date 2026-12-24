# SPDX-License-Identifier: MIT

"""One poll pass against a local Git remote and a local HTTP stub.

No test contacts GitHub. The scheduler is stopped so a submitted run stays
queued until the test changes it or the 24-hour rule cancels it.
"""

import contextlib
import io
import json
import hashlib
import os
import shutil
from datetime import datetime, timedelta, UTC
from types import SimpleNamespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.parse

import execution_core.poll as poll_module
from execution_core.checks import list_token_body
from execution_core.poll import (
    PollError,
    _absent_reason,
    allowlist_matches,
    poll_once,
    queue_expired,
    submission_key,
)
from execution_core.protocol import canonical
from execution_core.status import StatusError
from execution_core.submissions import abandon_submission
from execution_core.worker import Worker


IMAGE = "sha256:" + "cd" * 32
OTHER = "sha256:" + "ab" * 32
TOKEN = "token-ns42-secret-value"
APP_CLIENT = "Iv1.fixtureclient"
APP_INSTALLATION = "424242"
APP_TOKEN = "ghs_fixture_installation_token"
APP_CHECK_ID = 901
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
"""
JOB = (".github/workflows/check.yml", "check")
SCHEDULE = """\
name: check
on:
  schedule:
    - cron: "*/5 * * * *"
jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - run: echo hi
"""


def _request(method, params):
    return (
        canonical({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}) + "\n"
    ).encode()


_WEB_FLOW_ID = 19864447


def _commit_user(login, ident):
    """A commit author or committer as GitHub's commits API returns it.

    GitHub sends no ``author_association`` there. None is a commit whose
    email has no GitHub account. A dict is sent as given.
    """

    if login is None or isinstance(login, dict):
        return login
    ident = _WEB_FLOW_ID if login == "web-flow" else ident
    return {"login": login, "id": ident, "email": "hidden@example.invalid"}


def _commit_record(server, sha):
    """One commit. Author and committer default to Mona, who can write.

    A server another test module built without these fields gets the defaults.
    """

    return {
        "sha": sha,
        "author": _commit_user(getattr(server, "authors", {}).get(sha, "Mona"), 1),
        "committer": _commit_user(getattr(server, "committers", {}).get(sha, "Mona"), 2),
        "commit": {
            "message": "hidden-message",
            "verification": {"verified": sha in getattr(server, "verified", set())},
        },
    }


def _pull_shas(server, number):
    """The commits a listed pull request's head has and its base does not reach."""

    if getattr(server, "remote", None) is None:
        return []
    for item in server.pulls:
        if item.get("number") != number:
            continue
        listed = subprocess.run(
            [
                "git",
                "-C",
                str(server.remote),
                "rev-list",
                "--reverse",
                f"{item['base']['sha']}..{item['head']['sha']}",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if listed.returncode == 0:
            return listed.stdout.split()
    return []


def _git(repo, *args, check=True):
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if check and result.returncode != 0:
        raise AssertionError(result.stderr or result.stdout)
    return result


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        forced = getattr(self.server, "forced_status", None)
        if forced is not None:
            self.server.requests.append(
                {
                    "method": "GET",
                    "path": self.path,
                    "authorization": self.headers.get("Authorization"),
                    "if_none_match": self.headers.get("If-None-Match"),
                }
            )
            self._send(forced, getattr(self.server, "forced_body", b""), None)
            return
        path = self.path.split("?", 1)[0]
        if path.endswith("/branches"):
            kind = "branches"
        elif path.endswith("/pulls"):
            kind = "pulls"
        elif "/pulls/" in path and path.rsplit("/", 1)[-1].isdigit():
            kind = "pull"
        elif "/pulls/" in path and path.endswith("/commits"):
            kind = "pull_commits"
        elif "/pulls/" in path and path.endswith("/reviews"):
            kind = "pull_reviews"
        elif "/collaborators/" in path and path.endswith("/permission"):
            kind = "permission"
        elif "/commits/" in path:
            kind = "commit"
        elif path.startswith("/repos/") and path.count("/") == 3:
            kind = "repository"
        else:
            kind = None
        self.server.requests.append(
            {
                "method": "GET",
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "if_none_match": self.headers.get("If-None-Match"),
            }
        )
        remaining = getattr(self.server, "remaining_by_kind", {}).get(kind, self.server.remaining)
        if kind in ("branches", "pulls"):
            etag = self.server.etags[kind]
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("x-ratelimit-remaining", str(remaining))
                self.end_headers()
                return
            listed = self.server.branches if kind == "branches" else self.server.pulls
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            size = int(query.get("per_page", ["30"])[0])
            page = int(query.get("page", ["1"])[0])
            body = json.dumps(listed[(page - 1) * size : page * size]).encode()
            self._send(200, body, etag, remaining)
            return
        if kind == "pull":
            number = int(path.rsplit("/", 1)[-1])
            hook = getattr(self.server, "on_pull_read", None)
            if hook is not None:
                hook(number)
            found = [item for item in self.server.pulls if item["number"] == number]
            if not found:
                self._send(404, b"{}", None, remaining)
                return
            self._send(200, json.dumps(found[0]).encode(), None, remaining)
            return
        if kind == "commit":
            sha = path.rsplit("/", 1)[-1]
            record = _commit_record(self.server, sha)
            files = getattr(self.server, "commit_files", {}).get(sha)
            if files is not None:
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                if "per_page" in query:
                    files = files[: int(query["per_page"][0])]
                record["files"] = files
            self._send(200, json.dumps(record).encode(), None, remaining)
            return
        if kind == "pull_commits":
            number = int(path.rsplit("/", 2)[-2])
            listed = getattr(self.server, "pull_commits", {}).get(number)
            if listed is None:
                listed = [
                    _commit_record(self.server, sha) for sha in _pull_shas(self.server, number)
                ]
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            size = int(query.get("per_page", ["30"])[0])
            page = int(query.get("page", ["1"])[0])
            body = json.dumps(listed[(page - 1) * size : page * size]).encode()
            self._send(200, body, None, remaining)
            return
        if kind == "pull_reviews":
            number = int(path.rsplit("/", 2)[-2])
            listed = getattr(self.server, "reviews", {}).get(number, [])
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            size = int(query.get("per_page", ["30"])[0])
            page = int(query.get("page", ["1"])[0])
            self._send(
                200, json.dumps(listed[(page - 1) * size : page * size]).encode(), None, remaining
            )
            return
        if kind == "permission":
            login = urllib.parse.unquote(path.rsplit("/", 2)[-2])
            permission = getattr(self.server, "permissions", {}).get(login, "write")
            if isinstance(permission, int):
                self._send(permission, b'{"message": "refused"}', None, remaining)
                return
            body = json.dumps({"permission": permission, "role_name": permission}).encode()
            self._send(200, body, None, remaining)
            return
        if kind == "repository":
            self._send(200, json.dumps(self.server.repository).encode(), None, remaining)
            return
        self._send(404, b"", None, remaining)

    def do_POST(self):
        self._accept_write("POST")

    def do_PATCH(self):
        self._accept_write("PATCH")

    def _accept_write(self, method):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        self.server.requests.append(
            {
                "method": method,
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "body": body,
            }
        )
        if self.path.endswith("/access_tokens"):
            code = 201
            response = json.dumps({"token": APP_TOKEN}).encode()
        elif "/check-runs" in self.path:
            code = 201 if method == "POST" else 200
            response = json.dumps({"id": APP_CHECK_ID}).encode()
        else:
            code = getattr(self.server, "post_status", 201)
            response = b"{}"
        self._send(code, response, None)

    def _send(self, code, body, etag, remaining=None):
        if remaining is None:
            remaining = self.server.remaining
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("x-ratelimit-remaining", str(remaining))
        if etag is not None:
            self.send_header("ETag", etag)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return


class QueueTests(unittest.TestCase):
    def test_twenty_four_hours_cancels_and_one_microsecond_less_does_not(self):
        clock = datetime(2026, 10, 5, tzinfo=UTC)
        self.assertTrue(queue_expired((clock - timedelta(hours=24)).isoformat(), clock))
        self.assertFalse(
            queue_expired(
                (clock - timedelta(hours=24) + timedelta(microseconds=1)).isoformat(),
                clock,
            )
        )
        self.assertFalse(queue_expired("not-a-time", clock))

    def test_the_submission_key_is_built_from_the_five_fields(self):
        first = submission_key("acme/demo", "push", "ab" * 20, JOB[0], JOB[1])
        self.assertEqual(first, submission_key("acme/demo", "push", "ab" * 20, JOB[0], JOB[1]))
        self.assertNotEqual(
            first, submission_key("acme/demo", "pull_request", "ab" * 20, JOB[0], JOB[1])
        )
        self.assertTrue(first.startswith("poll-"))
        self.assertLessEqual(len(first), 128)
        self.assertEqual(
            first, submission_key("acme/demo", "push", "ab" * 20, JOB[0], JOB[1], None)
        )
        self.assertNotEqual(
            first,
            submission_key(
                "acme/demo",
                "push",
                "ab" * 20,
                JOB[0],
                JOB[1],
                "2026-10-08T12:15:00+00:00",
            ),
        )

    def test_capability_block_unblocks_only_after_engine_identity_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            entry = {
                "key": "poll-" + "ab" * 32,
                "state": "blocked",
                "blocked": {
                    "engine": {"version": "0.1.24"},
                    "unblock": "engine_changed",
                },
            }
            passed = poll_module.Pass.__new__(poll_module.Pass)
            passed.state_dir = state_dir
            passed.state = {
                "version": 1,
                "repository": "acme/demo",
                "submissions": [entry],
                "completed": {},
            }

            self.assertTrue(passed._blocked_for_engine(entry, {"version": "0.1.24"}))
            self.assertFalse(passed._blocked_for_engine(entry, {"version": "0.1.32"}))
            self.assertEqual(entry["state"], "claimed")
            saved = json.loads((state_dir / "poll.json").read_text())
            self.assertEqual(saved["submissions"][0]["state"], "claimed")


class UnneededWaitTests(unittest.TestCase):
    def _pass(self, directory, entries):
        passed = poll_module.Pass.__new__(poll_module.Pass)
        passed.state_dir = Path(directory)
        passed.clock = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
        passed.result = {"skipped": []}
        passed.state = {
            "version": 1,
            "repository": "acme/demo",
            "submissions": entries,
            "completed": {},
        }
        return passed

    def _wait(self, name, ref, commit, since, context="ci/test", **extra):
        return {
            "key": "poll-" + name * 64,
            "state": "discovered",
            "event": "pull_request" if "/pull/" in ref else "push",
            "context": context,
            "tested_commit": commit * 40,
            "pending": False,
            "waiting": {"since": since, "reason": "capacity", "ref": ref, "request": {}},
            **extra,
        }

    def _names(self, passed):
        return [item["key"][5] for item in passed.state["submissions"]]

    def _reasons(self, passed):
        return [(row["reason"], row["key"][5]) for row in passed.result["skipped"]]

    def test_a_job_waiting_for_a_closed_pull_request_is_dropped_and_reported(self):
        entries = [
            self._wait("a", "refs/pull/5/merge", "1", "2026-11-28T10:00:00+00:00"),
            self._wait("b", "refs/pull/6/merge", "2", "2026-11-28T10:00:00+00:00"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            passed = self._pass(directory, entries)
            passed._drop_unneeded_waits(open_numbers={"6"})
            self.assertEqual(self._names(passed), ["b"])
            self.assertEqual(self._reasons(passed), [("waiting_pull_closed", "a")])
            saved = json.loads((Path(directory) / "poll.json").read_text())
            self.assertEqual([item["key"][5] for item in saved["submissions"]], ["b"])

    def test_a_job_waiting_for_a_deleted_branch_is_dropped_and_reported(self):
        entries = [
            self._wait("a", "refs/heads/gone", "1", "2026-11-28T10:00:00+00:00"),
            self._wait("b", "refs/heads/main", "2", "2026-11-28T10:00:00+00:00"),
            self._wait("c", "refs/pull/5/merge", "3", "2026-11-28T10:00:00+00:00"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            passed = self._pass(directory, entries)
            passed._drop_unneeded_waits(listed_refs={"refs/heads/main"})
            # A pull request ref is not a branch and is judged by the open list only.
            self.assertEqual(self._names(passed), ["b", "c"])
            self.assertEqual(self._reasons(passed), [("waiting_branch_deleted", "a")])

    def test_an_older_waiting_head_is_dropped_when_a_newer_one_waits_for_the_same_ref(self):
        entries = [
            self._wait("a", "refs/pull/5/merge", "1", "2026-11-28T10:00:00+00:00"),
            self._wait("b", "refs/pull/5/merge", "2", "2026-11-28T11:00:00+00:00"),
            # Another context of the older head also goes; the same commit stays.
            self._wait("c", "refs/pull/5/merge", "1", "2026-11-28T10:00:00+00:00", "ci/other"),
            self._wait("d", "refs/pull/5/merge", "2", "2026-11-28T11:00:00+00:00", "ci/other"),
            self._wait("e", "refs/pull/6/merge", "3", "2026-11-28T09:00:00+00:00"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            passed = self._pass(directory, entries)
            passed._drop_unneeded_waits()
            self.assertEqual(self._names(passed), ["b", "d", "e"])
            self.assertEqual(
                self._reasons(passed), [("waiting_superseded", "a"), ("waiting_superseded", "c")]
            )

    def test_waiting_pushes_of_one_branch_all_stay_because_each_commit_wants_a_result(self):
        entries = [
            self._wait("a", "refs/heads/main", "1", "2026-11-28T10:00:00+00:00"),
            self._wait("b", "refs/heads/main", "2", "2026-11-28T11:00:00+00:00"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            passed = self._pass(directory, entries)
            passed._drop_unneeded_waits(listed_refs={"refs/heads/main"})
            self.assertEqual(self._names(passed), ["a", "b"])
            self.assertEqual(passed.result["skipped"], [])

    def test_an_entry_that_is_not_waiting_is_never_dropped(self):
        entries = [
            self._wait("a", "refs/pull/5/merge", "1", "x", state="claimed", run_id="r1"),
            self._wait("b", "refs/pull/5/merge", "1", "x"),
        ]
        entries[0].pop("waiting")
        with tempfile.TemporaryDirectory() as directory:
            passed = self._pass(directory, entries)
            passed._drop_unneeded_waits(open_numbers=set(), listed_refs=set())
            self.assertEqual(self._names(passed), ["a"])
            self.assertEqual(self._reasons(passed), [("waiting_pull_closed", "b")])

    def test_the_pass_drops_the_waits_when_it_prunes_closed_pull_requests_and_deleted_branches(
        self,
    ):
        entries = [
            self._wait("a", "refs/pull/5/merge", "1", "2026-11-28T10:00:00+00:00"),
            self._wait("b", "refs/heads/gone", "2", "2026-11-28T10:00:00+00:00"),
            self._wait("c", "refs/pull/6/merge", "3", "2026-11-28T10:00:00+00:00"),
        ]
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(io.StringIO()):
            passed = self._pass(directory, entries)
            passed.state["pulls"] = {"5": {}, "6": {}}
            passed.state["tips"] = {"refs/heads/gone": "9" * 40}
            passed._prune_closed_pulls({"6"})
            self.assertEqual(self._names(passed), ["b", "c"])
            passed._prune_deleted_tips({"refs/heads/main"})
            self.assertEqual(self._names(passed), ["c"])
            self.assertEqual(
                self._reasons(passed),
                [("waiting_pull_closed", "a"), ("waiting_branch_deleted", "b")],
            )

    def test_nothing_is_dropped_without_a_reason_and_nothing_is_saved(self):
        entries = [self._wait("a", "refs/pull/5/merge", "1", "2026-11-28T10:00:00+00:00")]
        with tempfile.TemporaryDirectory() as directory:
            passed = self._pass(directory, entries)
            passed._drop_unneeded_waits(open_numbers={"5"}, listed_refs={"refs/heads/main"})
            self.assertEqual(self._names(passed), ["a"])
            self.assertEqual(passed.result["skipped"], [])
            self.assertFalse((Path(directory) / "poll.json").exists())


class StaleClaimTests(unittest.TestCase):
    def _pass(self, directory, entries, now):
        passed = poll_module.Pass.__new__(poll_module.Pass)
        passed.state_dir = Path(directory)
        passed.clock = now
        passed.result = {"skipped": []}
        passed.state = {
            "version": 1,
            "repository": "acme/demo",
            "submissions": entries,
            "completed": {},
        }
        return passed

    def _claim(self, suffix, **extra):
        return {"key": "poll-" + suffix * 64, "state": "claimed", "host": "alpha", **extra}

    def test_only_a_run_less_claim_older_than_the_limit_is_released(self):
        now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
        old = (now - timedelta(seconds=poll_module.CLAIM_STALE_SECONDS)).isoformat()
        young = (now - timedelta(seconds=poll_module.CLAIM_STALE_SECONDS - 1)).isoformat()
        entries = [
            self._claim("a", claimed_at=old),
            self._claim("b", claimed_at=young),
            self._claim("c", claimed_at=old, run_id="run-1"),
            {**self._claim("d", claimed_at=old), "state": "blocked"},
            {**self._claim("e", claimed_at=old), "waiting": {"since": old}},
            {**self._claim("f", claimed_at=old), "state": "reporting"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            passed = self._pass(directory, entries, now)
            with contextlib.redirect_stderr(io.StringIO()) as log:
                passed._release_stale_claims()
            kept = [item["key"][5] for item in passed.state["submissions"]]
            self.assertEqual(kept, ["b", "c", "d", "e", "f"])
            row = passed.result["skipped"][0]
            self.assertEqual(
                (row["reason"], row["key"], row["host"], row["age_seconds"]),
                ("claim_released", "poll-" + "a" * 64, "alpha", poll_module.CLAIM_STALE_SECONDS),
            )
            self.assertEqual(len(passed.result["skipped"]), 1)
            self.assertIn('"claim_released"', log.getvalue())
            saved = json.loads((Path(directory) / "poll.json").read_text())
            self.assertEqual([item["key"][5] for item in saved["submissions"]], kept)

    def test_a_released_claim_makes_its_pull_request_and_tip_look_new(self):
        now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
        old = (now - timedelta(seconds=poll_module.CLAIM_STALE_SECONDS)).isoformat()
        merge, other = "1" * 40, "2" * 40
        entries = [
            self._claim("a", claimed_at=old, tested_commit=merge),
            self._claim("b", claimed_at=old, tested_commit=None),
        ]
        with tempfile.TemporaryDirectory() as directory:
            passed = self._pass(directory, entries, now)
            passed.state["pulls"] = {
                "7": {"head": "h", "base": "b", "merge": merge},
                "8": {"head": "h", "base": "b", "merge": other},
            }
            passed.state["tips"] = {"refs/heads/x": merge, "refs/heads/y": other}
            with contextlib.redirect_stderr(io.StringIO()):
                passed._release_stale_claims()
            # The pull request is walked again (no head or base to match), and
            # its record keeps only the action its first submission used.
            self.assertEqual(
                passed.state["pulls"],
                {
                    "7": {"action": "synchronize", "released": merge},
                    "8": {"head": "h", "base": "b", "merge": other},
                },
            )
            self.assertEqual(passed.state["tips"], {"refs/heads/y": other})
            saved = json.loads((Path(directory) / "poll.json").read_text())
            self.assertEqual(saved["pulls"]["7"], {"action": "synchronize", "released": merge})

    def test_a_released_claim_keeps_the_action_its_first_submission_sent(self):
        now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
        old = (now - timedelta(seconds=poll_module.CLAIM_STALE_SECONDS)).isoformat()
        opened, pushed, legacy = "1" * 40, "2" * 40, "3" * 40
        entries = [
            self._claim(letter, claimed_at=old, tested_commit=commit)
            for letter, commit in (("a", opened), ("b", pushed), ("c", legacy))
        ]
        with tempfile.TemporaryDirectory() as directory:
            passed = self._pass(directory, entries, now)
            passed.state["pulls"] = {
                "7": {"head": "h", "base": "b", "merge": opened, "action": "opened"},
                "8": {"head": "h", "base": "b", "merge": pushed, "action": "synchronize"},
                "9": {"head": "h", "base": "b", "merge": legacy},
            }
            with contextlib.redirect_stderr(io.StringIO()):
                passed._release_stale_claims()
            pulls = passed.state["pulls"]
            self.assertEqual(poll_module._pull_activity(pulls["7"], opened), "opened")
            # A later merge commit on the same pull request is a push.
            self.assertEqual(poll_module._pull_activity(pulls["7"], "4" * 40), "synchronize")
            self.assertEqual(poll_module._pull_activity(pulls["8"], pushed), "synchronize")
            self.assertEqual(poll_module._pull_activity(pulls["9"], legacy), "synchronize")

    def test_a_released_claim_makes_the_lists_answer_in_full_next_pass(self):
        now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
        old = (now - timedelta(seconds=poll_module.CLAIM_STALE_SECONDS)).isoformat()
        with tempfile.TemporaryDirectory() as directory:
            passed = self._pass(directory, [self._claim("a", claimed_at=old)], now)
            passed.state["etags"] = {"pulls": "p", "branches": "b", "pulls_paged": False}
            with contextlib.redirect_stderr(io.StringIO()):
                passed._release_stale_claims()
            self.assertEqual(passed.state["etags"], {"pulls_paged": False})

    def test_a_pull_request_activity_is_opened_only_when_it_was_never_seen(self):
        self.assertEqual(poll_module._pull_activity(None), "opened")
        # A later push to a pull request first seen as opened is a synchronize.
        saved = {"head": "h", "base": "b", "merge": "m", "action": "opened"}
        self.assertEqual(poll_module._pull_activity(saved), "synchronize")

    def test_a_retired_record_carries_the_ref_and_the_next_sequence_number(self):
        now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
        first = self._claim("a", event="push", context="ci/a", ref="refs/heads/x", run_id="r1")
        second = self._claim("b", event="push", context="ci/a", ref="refs/heads/x", run_id="r2")
        with tempfile.TemporaryDirectory() as directory:
            passed = self._pass(directory, [first, second], now)
            passed.completed = passed.state["completed"]
            passed._retire_submission(second)
            passed._retire_submission(first)
            records = passed.state["completed"]
            self.assertEqual(
                [
                    (records[key]["seq"], records[key]["ref"])
                    for key in (second["key"], first["key"])
                ],
                [(1, "refs/heads/x"), (2, "refs/heads/x")],
            )
            saved = json.loads((Path(directory) / "poll.json").read_text())
            self.assertEqual(saved["completed"][first["key"]]["seq"], 2)

    def test_a_young_claim_keeps_its_pull_request_and_tip(self):
        now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
        young = (now - timedelta(seconds=poll_module.CLAIM_STALE_SECONDS - 1)).isoformat()
        merge = "1" * 40
        with tempfile.TemporaryDirectory() as directory:
            passed = self._pass(
                directory, [self._claim("a", claimed_at=young, tested_commit=merge)], now
            )
            passed.state["pulls"] = {"7": {"merge": merge}}
            passed.state["tips"] = {"refs/heads/x": merge}
            passed._release_stale_claims()
            self.assertEqual(list(passed.state["pulls"]), ["7"])
            self.assertEqual(passed.state["tips"], {"refs/heads/x": merge})

    def test_a_claim_without_a_stamp_is_stamped_not_released(self):
        now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
        for stamp in (None, "not a time", "2026-11-28T11:00:00"):
            entry = self._claim("a")
            if stamp is not None:
                entry["claimed_at"] = stamp
            with tempfile.TemporaryDirectory() as directory:
                passed = self._pass(directory, [entry], now)
                passed._release_stale_claims()
                self.assertEqual(len(passed.state["submissions"]), 1)
                self.assertEqual(entry["claimed_at"], now.isoformat())
                self.assertEqual(passed.result["skipped"], [])

    def test_the_release_is_recorded_in_the_diagnostic_journal(self):
        now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
        old = (now - timedelta(hours=1)).isoformat()
        with tempfile.TemporaryDirectory() as directory:
            passed = self._pass(directory, [self._claim("a", claimed_at=old)], now)
            with contextlib.redirect_stderr(io.StringIO()):
                passed._release_stale_claims()
            lines = (Path(directory) / "skip-journal.jsonl").read_text().splitlines()
            record = json.loads(lines[-1])
            self.assertEqual(record["reason"], "claim_released")
            self.assertEqual(record["host"], "alpha")
            self.assertEqual(record["submission_key"], "poll-" + "a" * 64)
            self.assertIn("never started a run", record["detail"])


class PollTests(unittest.TestCase):
    def setUp(self):
        delay = patch("execution_core.poll._RECHECK_DELAY_SECONDS", 0)
        delay.start()
        self.addCleanup(delay.stop)
        self.tmp = tempfile.TemporaryDirectory(prefix="poll-")
        self.root = Path(self.tmp.name)
        self.remote = self.root / "origin.git"
        subprocess.run(
            ["git", "init", "--bare", "-b", "main", str(self.remote)],
            check=True,
            capture_output=True,
        )
        self.seed = self.root / "seed"
        self.seed.mkdir()
        _git(self.seed, "init", "-b", "main")
        self._write(WORKFLOW)
        _git(self.seed, "remote", "add", "origin", str(self.remote))
        _git(self.seed, "push", "-u", "origin", "main")
        self.clone = self.root / "clone"
        subprocess.run(
            ["git", "clone", str(self.remote), str(self.clone)],
            check=True,
            capture_output=True,
        )
        self.state = self.root / "state"
        self.credential = self.root / "credential"
        self.credential.write_text(TOKEN + "\n")
        os.chmod(self.credential, 0o600)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.requests = []
        self.server.branches = []
        self.server.pulls = []
        self.server.remaining = 40
        self.server.remaining_by_kind = {}
        self.server.repository = {
            "id": 5150,
            "full_name": "ignored/name",
            "default_branch": "main",
        }
        self.server.authors = {}
        self.server.committers = {}
        self.server.commit_files = {}
        self.server.verified = set()
        self.server.permissions = {}
        self.server.pull_commits = {}
        self.server.reviews = {}
        self.server.remote = self.remote
        self.server.etags = {"branches": "branches-1", "pulls": "pulls-1"}
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.worker = Worker(self.clone, self.state)
        self.worker.start()
        self.worker.stop.set()
        self.worker.scheduler.join(timeout=5)
        if self.worker.scheduler.is_alive():
            self.fail("scheduler did not stop")
        self.worker.stop.clear()
        self.submits = []
        self.place_workers = []

    def tearDown(self):
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()
        self.worker.close()
        for worker in self.place_workers:
            worker.close()
        self.tmp.cleanup()

    def _write(self, text):
        path = self.seed / ".github/workflows/check.yml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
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

    def _tip(self, ref="refs/heads/main"):
        return _git(self.remote, "rev-parse", ref).stdout.strip()

    def caller(self, method, params):
        if method == "run.submit":
            self.submits.append(params)
        reply = self.worker.response(_request(method, params))
        if "error" in reply:
            raise PollError(reply["error"]["data"]["kind"], reply["error"]["message"])
        if (
            method == "run.submit"
            and params.get("event_name") == "schedule"
            and getattr(self, "lose_schedule_reply", False)
        ):
            raise PollError("WORKER_ERROR", "run.submit reply was lost")
        return reply["result"]

    def poll(self, clock=None, jobs=None, **extra):
        return poll_once(
            repository="acme/demo",
            clone=self.clone,
            jobs=[JOB] if jobs is None else jobs,
            image=IMAGE,
            credential_file=self.credential,
            api_base=self.base,
            state=self.state,
            caller=self.caller,
            clock=clock,
            **extra,
        )

    def _merged_head(self, number):
        tip = self._tip()
        name = f"feature-{number}"
        feature = self.seed / f"{name}.txt"
        feature.write_text("feature\n")
        _git(self.seed, "checkout", "-b", name)
        _git(self.seed, "add", ".")
        _git(
            self.seed,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            "feature",
        )
        _git(self.seed, "push", "origin", name)
        head = _git(self.seed, "rev-parse", name).stdout.strip()
        _git(self.seed, "checkout", "main")
        _git(
            self.seed,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "merge",
            "--no-ff",
            name,
            "-m",
            "merge",
        )
        _git(self.seed, "push", "origin", f"HEAD:refs/pull/{number}/merge")
        return tip, head

    def _publish_feature(self, number, mutate):
        tip = self._tip()
        name = f"feature-{number}"
        _git(self.seed, "checkout", "-b", name)
        mutate(self.seed)
        _git(self.seed, "add", "-A")
        _git(
            self.seed,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            "feature",
        )
        _git(self.seed, "push", "origin", name)
        head = _git(self.seed, "rev-parse", name).stdout.strip()
        _git(self.seed, "checkout", "main")
        _git(
            self.seed,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "merge",
            "--no-ff",
            name,
            "-m",
            "merge",
        )
        _git(self.seed, "push", "origin", f"HEAD:refs/pull/{number}/merge")
        return tip, head

    def _open_feature(self, number, mutate, association="COLLABORATOR", base=None):
        tip, head = self._publish_feature(number, mutate)
        item = {
            "number": number,
            "user": {"login": "Mona"},
            "head": {
                "sha": head,
                "ref": f"feature-{number}",
                "repo": {"id": 5150, "full_name": "acme/demo"},
            },
            "base": {
                "sha": tip if base is None else base,
                "ref": "main",
                "repo": {"id": 5150, "full_name": "acme/demo"},
            },
        }
        if association is not None:
            item["author_association"] = association
        self.server.pulls = [item]
        self.server.etags["pulls"] = "pulls-2"
        return tip, head

    def _assert_workflow_refused(
        self, result, head, message, reason="workflow_changed", posted=True
    ):
        self.assertFalse(any(item.get("event_name") == "pull_request" for item in self.submits))
        self.assertEqual(self.runs(), 0)
        self.assert_trust_posts(head, [("failure", "refused: " + message)] if posted else [])
        self.assertEqual(result["skipped"], [{"reason": reason, "number": 9}])
        self.assertEqual(
            result["warnings"],
            [
                {
                    "number": 9,
                    "sha": head,
                    "action": "refused",
                    "reason": reason,
                    "message": message,
                }
            ],
        )
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertNotIn("allow_pr_workflow", saved)
        self.assertNotIn("pulls", saved["etags"])
        self.assertEqual(
            saved["workflow_refusals"],
            [{"number": 9, "head_sha": head, "reason": reason}],
        )

    def assert_trust_posts(self, head, expected):
        """Every POST is a rookrunner/trust status on head, in this order."""

        self.assertEqual(
            [item["path"] for item in self.posts()],
            [f"/repos/acme/demo/statuses/{head}"] * len(expected),
        )
        self.assertEqual(
            [json.loads(item["body"]) for item in self.posts()],
            [
                {"context": "rookrunner/trust", "state": state, "description": text[:140]}
                for state, text in expected
            ],
        )

    def posts(self):
        return [item for item in self.server.requests if item["method"] == "POST"]

    def runs(self):
        return self.worker.db.execute("SELECT count(*) FROM runs").fetchone()[0]

    def state_bytes(self):
        chunks = []
        for path in self.state.rglob("*"):
            if path.is_symlink() or not path.is_file():
                continue
            chunks.append(path.read_bytes())
        return b"".join(chunks)

    def test_a_push_and_a_pull_request_post_pending_then_one_final_status(self):
        tip = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        first = self.poll()
        self.assertFalse(first["stopped"])
        self.assertEqual(self.runs(), 1)
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertNotIn("host", saved["submissions"][0])
        self.assertEqual(self.submits[0]["event"]["before"], "0" * 40)
        self.assertIs(self.submits[0]["diff_unavailable"], True)
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual(self.posts()[0]["path"], f"/repos/acme/demo/statuses/{tip}")
        self.assertEqual(
            json.loads(self.posts()[0]["body"]),
            {
                "context": "rookrunner/check.yml/check",
                "state": "pending",
            },
        )
        self.assertEqual(self.posts()[0]["authorization"], "Bearer " + TOKEN)
        self.assertTrue(
            all(
                item["authorization"] is None
                for item in self.server.requests
                if item["method"] == "GET"
            )
        )
        self.assertNotIn(TOKEN.encode(), self.state_bytes())
        run_id = first["submitted"][0]["run_id"]

        self.credential.unlink()
        self.server.requests.clear()
        second = self.poll()
        self.assertEqual(second["submitted"], [])
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.runs(), 1)
        self.assertTrue(any(item["if_none_match"] == "branches-1" for item in self.server.requests))

        self.credential.write_text(TOKEN + "\n")
        os.chmod(self.credential, 0o600)
        record = self.worker.get(run_id)
        record["state"] = "succeeded"
        record["exit_code"] = 0
        with self.worker.guard, self.worker.db:
            self.worker.save(record)
        self.server.requests.clear()
        third = self.poll()
        self.assertEqual(third["submitted"], [])
        self.assertEqual(json.loads(self.posts()[0]["body"])["state"], "success")
        self.server.requests.clear()
        fourth = self.poll()
        self.assertEqual(self.posts(), [])
        self.assertEqual(fourth["statuses"], [])

        feature = self.seed / "feature.txt"
        feature.write_text("feature\n")
        _git(self.seed, "checkout", "-b", "feature")
        _git(self.seed, "add", ".")
        _git(
            self.seed,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            "feature",
        )
        _git(self.seed, "push", "origin", "feature")
        head = _git(self.seed, "rev-parse", "feature").stdout.strip()
        _git(self.seed, "checkout", "main")
        _git(
            self.seed,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "merge",
            "--no-ff",
            "feature",
            "-m",
            "merge",
        )
        merge = _git(self.seed, "rev-parse", "HEAD").stdout.strip()
        _git(self.seed, "push", "origin", "HEAD:refs/pull/7/merge")
        self.server.pulls = [
            {
                "number": 7,
                "author_association": "COLLABORATOR",
                "head": {
                    "sha": head,
                    "ref": "feature",
                    "repo": {"id": 5150, "full_name": "acme/demo"},
                },
                "base": {"sha": tip, "ref": "main", "repo": {"id": 5150, "full_name": "acme/demo"}},
            }
        ]
        self.server.etags["pulls"] = "pulls-2"
        self.server.requests.clear()
        self.submits.clear()
        opened = self.poll()
        pull = [item for item in opened["submitted"] if item["event"] == "pull_request"]
        self.assertEqual(len(pull), 1)
        self.assertEqual(self.runs(), 2)
        self.assertEqual(self.submits[0]["activity_type"], "opened")
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved["pulls"]["7"]["action"], "opened")
        posted = json.loads(self.posts()[0]["body"])
        self.assertEqual(posted["state"], "pending")
        self.assertTrue(self.posts()[0]["path"].endswith("/" + head))
        manifest = json.loads(
            (
                self.state
                / "snapshots"
                / self.worker.get(pull[0]["run_id"])["input"]["snapshot_id"]
                / "manifest.json"
            ).read_text()
        )
        self.assertEqual(manifest["base_commit"], merge)
        self.assertIs(manifest["dirty"], False)
        self.assertEqual(manifest["included"], [])
        self.credential.unlink()
        self.server.requests.clear()
        repeated = self.poll()
        self.assertEqual(
            [item for item in repeated["submitted"] if item.get("event") == "pull_request"],
            [],
        )
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.runs(), 2)

    def test_a_failed_worker_check_text_reaches_the_check_run(self):
        tip = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]

        key_dir = (self.root / "app-key").resolve()
        key_dir.mkdir(mode=0o700)
        key_path = key_dir / "private-key.pem"
        subprocess.run(
            ["openssl", "genrsa", "-out", str(key_path), "2048"],
            check=True,
            capture_output=True,
        )
        os.chmod(key_path, 0o600)
        (key_dir / "client-id").write_text(APP_CLIENT + "\n")
        os.chmod(key_dir / "client-id", 0o600)
        (key_dir / "installation-id").write_text(APP_INSTALLATION + "\n")
        os.chmod(key_dir / "installation-id", 0o600)

        self.credential = None
        first = self.poll(app_key=str(key_path), key_dir=str(key_dir))
        self.assertEqual(len(first["submitted"]), 1)
        run_id = first["submitted"][0]["run_id"]

        record = self.worker.get(run_id)
        record["state"] = "failed"
        record["exit_code"] = 1
        log = "failure output: €\n".encode()
        with self.worker.guard, self.worker.db:
            self.worker.save(record)
            self.worker.db.execute("UPDATE runs SET log=? WHERE id=?", (log, run_id))

        self.server.requests.clear()
        second = self.poll(app_key=str(key_path), key_dir=str(key_dir))

        self.assertEqual(second["statuses"][0]["state"], "failure")
        updates = [
            request
            for request in self.server.requests
            if request["method"] == "PATCH" and "/check-runs/" in request["path"]
        ]
        self.assertEqual(len(updates), 1)
        check = json.loads(updates[0]["body"])
        self.assertEqual(check["output"]["text"], "failure output: €\n")

    def test_a_newer_push_keeps_the_older_run_and_supplies_the_diff(self):
        tip = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        first = self.poll()
        older = first["submitted"][0]["run_id"]
        note = self.seed / "note.txt"
        note.write_text("note\n")
        _git(self.seed, "add", ".")
        _git(
            self.seed,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            "note",
        )
        _git(self.seed, "push", "origin", "main")
        new = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": new}}]
        self.server.etags["branches"] = "branches-2"
        self.submits.clear()
        second = self.poll()
        self.assertEqual(len(second["submitted"]), 1)
        self.assertEqual(self.runs(), 2)
        self.assertEqual(self.worker.get(older)["state"], "queued")
        self.assertEqual(self.worker.get(second["submitted"][0]["run_id"])["state"], "queued")
        self.assertEqual(self.submits[0]["changed_files"], ["note.txt"])
        self.assertEqual(self.submits[0]["commit_count"], 1)
        self.assertNotIn("diff_unavailable", self.submits[0])
        self.assertEqual(self.submits[0]["event"]["before"], tip)
        self.assertEqual(self.submits[0]["event"]["after"], new)

    def _commit_on_main(self, name):
        (self.seed / name).write_text(name + "\n")
        _git(self.seed, "add", ".")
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
        return self._tip()

    def _a_hundred_known_branches_before_main(self, tip):
        """Branches that sort before main and are already polled, so only main's tip is news."""

        saved = json.loads((self.state / "poll.json").read_text())
        names = [f"a-{number:03d}" for number in range(100)]
        for name in names:
            saved["tips"][f"refs/heads/{name}"] = tip
        (self.state / "poll.json").write_text(json.dumps(saved))
        return [{"name": name, "commit": {"sha": tip}} for name in names]

    def test_a_branch_on_the_second_page_of_the_list_is_polled(self):
        old = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": old}}]
        self.poll()
        fillers = self._a_hundred_known_branches_before_main(old)
        new = self._commit_on_main("second-page.txt")
        self.server.branches = [*fillers, {"name": "main", "commit": {"sha": new}}]
        self.server.etags["branches"] = "branches-2"
        self.submits.clear()
        summary = self.poll()
        self.assertEqual([item["ref"] for item in summary["submitted"]], ["refs/heads/main"])
        self.assertEqual(self.submits[0]["event"]["after"], new)
        self.assertEqual(self.submits[0]["event"]["before"], old)

    def test_a_change_on_a_later_page_is_seen_although_the_first_page_is_unchanged(self):
        old = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": old}}]
        self.poll()
        fillers = self._a_hundred_known_branches_before_main(old)
        first = self._commit_on_main("second-page-1.txt")
        self.server.branches = [*fillers, {"name": "main", "commit": {"sha": first}}]
        self.server.etags["branches"] = "branches-2"
        self.poll()
        # The first page keeps its validator while only the second page changes.
        second = self._commit_on_main("second-page-2.txt")
        self.server.branches = [*fillers, {"name": "main", "commit": {"sha": second}}]
        self.submits.clear()
        summary = self.poll()
        self.assertEqual([item["ref"] for item in summary["submitted"]], ["refs/heads/main"])
        self.assertEqual(self.submits[0]["event"]["after"], second)

    def test_a_truncated_branch_list_leaves_its_prefix_and_cache_unapplied(self):
        old = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": old}}]
        self.poll()
        saved = json.loads((self.state / "poll.json").read_text())
        names = [f"a-{number:04d}" for number in range(2000)]
        saved["tips"].update({f"refs/heads/{name}": old for name in names})
        (self.state / "poll.json").write_text(json.dumps(saved))
        new = self._commit_on_main("truncated-branches.txt")
        _git(self.seed, "push", "origin", f"HEAD:refs/heads/{names[0]}")
        self.server.branches = [
            {"name": name, "commit": {"sha": new if number == 0 else old}}
            for number, name in enumerate(names)
        ] + [{"name": "main", "commit": {"sha": new}}]
        self.server.etags["branches"] = "branches-2"
        self.submits.clear()

        summary = self.poll()

        self.assertIn({"reason": "list_truncated", "list": "branches"}, summary["skipped"])
        self.assertEqual(summary["submitted"], [])
        self.assertEqual(self.submits, [])
        self.assertEqual(self.runs(), 1)
        after = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(after["tips"], saved["tips"])
        self.assertEqual(after["etags"], saved["etags"])

    def test_a_truncated_pull_list_leaves_its_prefix_and_cache_unapplied(self):
        self.poll()
        base, head = self._open_feature(
            2001, lambda seed: (seed / "truncated-pulls.txt").write_text("feature\n")
        )
        item = self.server.pulls[0]
        merge = self._tip("refs/pull/2001/merge")
        saved = json.loads((self.state / "poll.json").read_text())
        saved["pulls"] = {
            str(number): {"head": head, "base": base, "merge": merge, "commits": "trusted"}
            for number in range(1, 2001)
        }
        (self.state / "poll.json").write_text(json.dumps(saved))
        self.server.pulls = [
            item,
            *[
                {**item, "number": number, "head": {**item["head"], "ref": f"feature-{number}"}}
                for number in range(2000, 0, -1)
            ],
        ]

        summary = self.poll()

        self.assertIn({"reason": "list_truncated", "list": "pulls"}, summary["skipped"])
        self.assertEqual(summary["submitted"], [])
        self.assertEqual(self.submits, [])
        self.assertEqual(self.runs(), 0)
        after = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(after["pulls"], saved["pulls"])
        self.assertEqual(after["etags"], saved["etags"])

    def test_a_validator_saved_before_the_paging_flag_still_reads_every_page(self):
        old = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": old}}]
        self.poll()
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertIn("branches", saved["etags"])
        # An older engine saved the page-one validator with no paging flag.
        del saved["etags"]["branches_paged"]
        del saved["etags"]["pulls_paged"]
        (self.state / "poll.json").write_text(json.dumps(saved))
        fillers = self._a_hundred_known_branches_before_main(old)
        new = self._commit_on_main("legacy-validator.txt")
        # Page one is unchanged, so GitHub would answer 304 to its old validator.
        self.server.branches = [*fillers, {"name": "main", "commit": {"sha": new}}]
        self.submits.clear()
        summary = self.poll()
        self.assertEqual([item["ref"] for item in summary["submitted"]], ["refs/heads/main"])
        self.assertEqual(self.submits[0]["event"]["after"], new)
        after = json.loads((self.state / "poll.json").read_text())["etags"]
        self.assertIs(after["branches_paged"], True)

    def test_a_branch_that_cannot_be_fetched_does_not_stop_the_other_branches(self):
        tip = self._tip()
        self.server.branches = [
            {"name": "gone", "commit": {"sha": tip}},
            {"name": "main", "commit": {"sha": tip}},
        ]
        summary = self.poll()
        self.assertEqual(len(summary["submitted"]), 1)
        self.assertEqual(summary["submitted"][0]["ref"], "refs/heads/main")
        self.assertIn(
            {"reason": "branch_fetch_failed", "ref": "refs/heads/gone", "sha": tip},
            summary["skipped"],
        )
        self.assertNotIn(
            "refs/heads/gone", json.loads((self.state / "poll.json").read_text())["tips"]
        )
        self.assertNotIn("branches", json.loads((self.state / "poll.json").read_text())["etags"])

    def test_a_branch_that_moved_after_it_was_listed_is_skipped_and_retried(self):
        old = self._tip()
        (self.seed / "moved.txt").write_text("moved\n")
        _git(self.seed, "add", ".")
        _git(
            self.seed,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            "moved",
        )
        _git(self.seed, "push", "origin", "main")
        new = self._tip()
        self.assertNotEqual(old, new)
        self.server.branches = [{"name": "main", "commit": {"sha": old}}]
        summary = self.poll()
        self.assertEqual(summary["submitted"], [])
        self.assertIn(
            {"reason": "branch_tip_moved", "ref": "refs/heads/main", "sha": old},
            summary["skipped"],
        )
        self.assertNotIn(
            "refs/heads/main", json.loads((self.state / "poll.json").read_text())["tips"]
        )
        self.server.branches = [{"name": "main", "commit": {"sha": new}}]
        again = self.poll()
        self.assertEqual(len(again["submitted"]), 1)
        self.assertEqual(
            json.loads((self.state / "poll.json").read_text())["tips"]["refs/heads/main"], new
        )

    def test_adjacent_terminal_runs_are_both_posted_locally(self):
        self._assert_adjacent_terminal_posts(placed=False)

    def test_adjacent_terminal_runs_are_both_posted_on_their_place(self):
        self._assert_adjacent_terminal_posts(placed=True)

    def _assert_adjacent_terminal_posts(self, *, placed):
        self._write(
            WORKFLOW + "\n  lint:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo lint\n"
        )
        _git(self.seed, "push", "origin", "main")
        self.server.branches = [{"name": "main", "commit": {"sha": self._tip()}}]
        worker = self._place_worker("adjacent") if placed else self.worker
        extra = {}
        if placed:
            place = self._place("adjacent", worker, self._bound(worker, []))
            place["cap"] = 2
            extra["places"] = [place]
        jobs = [JOB, (JOB[0], "lint")]
        first = self.poll(jobs=jobs, **extra)
        self.assertEqual(len(first["submitted"]), 2)
        left, right = [entry["run_id"] for entry in first["submitted"]]
        for run_id in (left, right):
            record = worker.get(run_id)
            record.update(state="failed", exit_code=1)
            with worker.guard, worker.db:
                worker.save(record)
        self.server.requests.clear()
        # Each pass receives fresh placement dictionaries, just like CLI invocations.
        if placed:
            place = self._place("adjacent", worker, self._bound(worker, []))
            place["cap"] = 2
            extra["places"] = [place]
        finished = self.poll(jobs=jobs, **extra)
        self.assertEqual(
            finished["statuses"],
            [
                {"run_id": left, "state": "failure", "action": "posted"},
                {"run_id": right, "state": "failure", "action": "posted"},
            ],
        )
        self.assertEqual(
            [json.loads(row["body"])["state"] for row in self.posts()], ["failure", "failure"]
        )
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved["submissions"], [])
        self.assertEqual(len(saved["completed"]), 2)

    def test_a_rate_limited_terminal_post_keeps_the_submission_for_retry(self):
        tip = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        run_id = self.poll()["submitted"][0]["run_id"]
        record = self.worker.get(run_id)
        record["state"] = "cancelled"
        record["exit_code"] = None
        with self.worker.guard, self.worker.db:
            self.worker.save(record)
        self.server.post_status = 429
        limited = self.poll()
        self.assertTrue(limited["stopped"])
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual([entry["run_id"] for entry in saved["submissions"]], [run_id])
        self.assertEqual(saved.get("completed", {}), {})
        self.server.post_status = 201
        retried = self.poll()
        self.assertEqual(
            retried["statuses"],
            [
                {"run_id": run_id, "state": "error", "action": "posted"},
            ],
        )
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved["submissions"], [])
        self.assertEqual(len(saved["completed"]), 1)

    def test_an_already_reported_legacy_submission_is_retired(self):
        tip = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        run_id = self.poll()["submitted"][0]["run_id"]
        record = self.worker.get(run_id)
        record["state"] = "succeeded"
        record["exit_code"] = 0
        with self.worker.guard, self.worker.db:
            self.worker.save(record)
        saved = json.loads((self.state / "poll.json").read_text())
        saved.pop("completed", None)
        (self.state / "poll.json").write_text(canonical(saved))
        entry = saved["submissions"][0]
        self.caller(
            "run.status",
            {
                "run_id": run_id,
                "tested_commit": tip,
                "status_sha": tip,
                "context": entry["context"],
                "record": "success",
            },
        )
        self.server.requests.clear()
        migrated = self.poll()
        self.assertEqual(
            migrated["statuses"],
            [
                {"run_id": run_id, "state": "success", "action": "skip"},
            ],
        )
        self.assertEqual(self.posts(), [])
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved["submissions"], [])
        self.assertEqual(list(saved["completed"]), [entry["key"]])
        self.assertEqual(saved["completed"][entry["key"]]["run_id"], run_id)

    def test_finished_submissions_are_pruned_without_resubmitting_an_old_tip(self):
        tip = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        submitted = self.poll()["submitted"][0]["run_id"]
        record = self.worker.get(submitted)
        record["state"] = "failed"
        record["exit_code"] = 1
        with self.worker.guard, self.worker.db:
            self.worker.save(record)
        finished = self.poll()
        self.assertEqual(
            finished["statuses"],
            [
                {"run_id": submitted, "state": "failure", "action": "posted"},
            ],
        )
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved["submissions"], [])
        self.assertEqual(len(saved["completed"]), 1)
        # Simulate rediscovery after a branch cursor is lost. The compact key
        # must prevent another submit, including placement on another worker.
        saved["tips"] = {}
        saved["etags"] = {}
        (self.state / "poll.json").write_text(canonical(saved))
        self.submits.clear()
        self.server.requests.clear()
        repeated = self.poll()
        self.assertEqual(repeated["submitted"], [])
        self.assertEqual(repeated["statuses"], [])
        self.assertEqual(self.submits, [])
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.runs(), 1)
        other = self._place_worker("other")
        calls = []
        saved = json.loads((self.state / "poll.json").read_text())
        saved["tips"] = {}
        saved["etags"] = {}
        (self.state / "poll.json").write_text(canonical(saved))
        self._places([self._place("other", other, self._bound(other, calls))], datetime.now(UTC))
        self.assertEqual(other.db.execute("SELECT count(*) FROM runs").fetchone()[0], 0)
        self.assertNotIn("run.submit", calls)

    def test_old_poll_state_blocks_a_capability_refusal_after_one_worker_call(self):
        tip = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        self.state.mkdir(exist_ok=True)
        (self.state / "poll.json").write_text(
            canonical(
                {
                    "version": 1,
                    "repository": "acme/demo",
                    "etags": {},
                    "tips": {},
                    "pulls": {},
                    "submissions": [],
                    "completed": {},
                    "forks": [],
                    "merge_absent": [],
                }
            )
        )
        original = self.caller
        submit_calls = []

        def refusing(method, params):
            if method == "run.submit":
                submit_calls.append(params["submission_key"])
                raise PollError(
                    "CAPABILITY_UNSUPPORTED",
                    "jobs.check.timeout-minutes: capability is unsupported",
                )
            return original(method, params)

        self.caller = refusing
        try:
            first_at = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
            first = self.poll(clock=first_at)
            saved = json.loads((self.state / "poll.json").read_text())
            blocked = saved["submissions"][0]
            self.assertEqual(blocked["state"], "blocked")
            self.assertEqual(blocked["blocked"]["first_seen"], first_at.isoformat())
            self.assertEqual(blocked["blocked"]["last_seen"], first_at.isoformat())
            self.assertEqual(blocked["blocked"]["count"], 1)
            self.assertEqual(blocked["blocked"]["kind"], "CAPABILITY_UNSUPPORTED")
            self.assertRegex(blocked["blocked"]["fingerprint"], r"^sha256:[0-9a-f]{64}$")
            self.assertIsInstance(blocked["blocked"]["engine"], dict)
            self.assertEqual(blocked["blocked"]["unblock"], "engine_changed")
            self.assertEqual(first["blocked"], [blocked["key"]])

            # Replay discovery from the legacy cursors. The blocked key is
            # durable, so the worker is not asked a second time.
            saved["tips"] = {}
            saved["etags"] = {}
            (self.state / "poll.json").write_text(canonical(saved))
            second = self.poll(clock=first_at + timedelta(minutes=5))
            self.assertEqual(second["submitted"], [])
            self.assertEqual(submit_calls, [blocked["key"]])
            replayed = json.loads((self.state / "poll.json").read_text())["submissions"][0]
            self.assertEqual(replayed["blocked"], blocked["blocked"])

            poll_path = self.state / "poll.json"
            with poll_path.open() as old_poll:
                abandoned = abandon_submission(
                    self.state,
                    blocked["key"],
                    caller=refusing,
                    post=None,
                    reason="workflow needs a newer engine",
                )
                old_poll.seek(0)
                self.assertEqual(json.load(old_poll)["submissions"][0]["state"], "blocked")
            self.assertEqual(abandoned["action"], "abandoned")
            tombstone = json.loads(poll_path.read_text())
            self.assertEqual(tombstone["submissions"], [])
            self.assertEqual(tombstone["completed"][blocked["key"]]["state"], "abandoned")
            self.assertEqual(
                tombstone["completed"][blocked["key"]]["abandon_reason"],
                "workflow needs a newer engine",
            )

            tombstone["tips"] = {}
            tombstone["etags"] = {}
            poll_path.write_text(canonical(tombstone))
            self.poll(clock=first_at + timedelta(minutes=10))
            self.assertEqual(submit_calls, [blocked["key"]])
        finally:
            self.caller = original

    def test_tested_commit_mismatch_blocks_after_the_first_reporting_pass(self):
        tip = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        submitted = self.poll()["submitted"][0]["run_id"]
        record = self.worker.get(submitted)
        snapshot = self.state / "snapshots" / record["input"]["snapshot_id"]
        manifest_path = snapshot / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["base_commit"] = "0" * 40
        encoded = canonical(manifest).encode()
        manifest_path.write_bytes(encoded)
        record["input"]["digest"] = hashlib.sha256(encoded).hexdigest()
        record["state"] = "succeeded"
        record["exit_code"] = 0
        with self.worker.guard, self.worker.db:
            self.worker.save(record)

        original = self.caller
        status_calls = []

        def counted(method, params):
            if method == "run.status" and "record" not in params:
                status_calls.append(params["run_id"])
            return original(method, params)

        self.caller = counted
        try:
            first = self.poll(clock=datetime(2026, 11, 22, 13, 0, tzinfo=UTC))
            saved = json.loads((self.state / "poll.json").read_text())
            entry = saved["submissions"][0]
            self.assertEqual(first["blocked"], [entry["key"]])
            self.assertEqual(entry["state"], "blocked")
            self.assertEqual(entry["blocked"]["kind"], "STATUS_REFUSED")
            self.assertEqual(entry["blocked"]["unblock"], "retry_or_abandon")

            # The automatic retry has used its whole allowance, so the entry
            # stays blocked for an operator as it always did.
            held = json.loads((self.state / "poll.json").read_text())
            held["submissions"][0]["retry_attempt"] = poll_module.AUTO_RETRY_LIMIT
            (self.state / "poll.json").write_text(canonical(held))
            second = self.poll(clock=datetime(2026, 11, 22, 13, 5, tzinfo=UTC))
            self.assertEqual(second["blocked"], [])
            self.assertEqual(status_calls, [submitted])
            self.assertEqual(self.runs(), 1)
            unchanged = json.loads((self.state / "poll.json").read_text())["submissions"][0]
            self.assertEqual(unchanged["blocked"], entry["blocked"])
        finally:
            self.caller = original

    def _block_on_base_mismatch(self):
        tip = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        submitted = self.poll()["submitted"][0]["run_id"]
        record = self.worker.get(submitted)
        snapshot = self.state / "snapshots" / record["input"]["snapshot_id"]
        manifest_path = snapshot / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["base_commit"] = "0" * 40
        encoded = canonical(manifest).encode()
        manifest_path.write_bytes(encoded)
        record["input"]["digest"] = hashlib.sha256(encoded).hexdigest()
        record["state"] = "succeeded"
        record["exit_code"] = 0
        with self.worker.guard, self.worker.db:
            self.worker.save(record)
        first = self.poll(clock=datetime(2026, 11, 22, 13, 0, tzinfo=UTC))
        entry = json.loads((self.state / "poll.json").read_text())["submissions"][0]
        self.assertEqual(first["blocked"], [entry["key"]])
        return tip, submitted, entry

    def _status_posts(self):
        found = []
        for post in self.posts():
            path = post["path"].split("?", 1)[0]
            if "/statuses/" not in path:
                continue
            body = json.loads(post["body"])
            found.append(
                {
                    "sha": path.rsplit("/", 1)[-1],
                    "state": body.get("state"),
                    "description": body.get("description"),
                }
            )
        return found

    def _auto_lines(self, log):
        return [
            json.loads(line)["auto_retry"]
            for line in log.getvalue().splitlines()
            if line.startswith('{"auto_retry"')
        ]

    def test_a_base_commit_refusal_is_retried_on_its_own_at_the_same_commit(self):
        tip, first_run, entry = self._block_on_base_mismatch()
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            second = self.poll(clock=datetime(2026, 11, 22, 13, 5, tzinfo=UTC))
        self.assertEqual(len(second["submitted"]), 1)
        self.assertNotEqual(second["submitted"][0]["run_id"], first_run)
        self.assertEqual(self.runs(), 2)
        saved = json.loads((self.state / "poll.json").read_text())
        successor = saved["submissions"][0]
        self.assertEqual(len(saved["submissions"]), 1)
        self.assertEqual(successor["retry_of"], entry["key"])
        self.assertEqual(successor["retry_attempt"], 1)
        self.assertEqual(successor["tested_commit"], entry["tested_commit"])
        retired = saved["completed"][entry["key"]]
        self.assertIs(retired["superseded"], True)
        self.assertNotIn("abandoned", retired)
        lines = self._auto_lines(log)
        self.assertEqual([item["outcome"] for item in lines], ["retry", "submitted"])
        for item in lines:
            self.assertEqual(item["tested_commit"], entry["tested_commit"])
            self.assertEqual(item["status_sha"], entry["status_sha"])
            self.assertEqual((item["attempt"], item["limit"]), (1, poll_module.AUTO_RETRY_LIMIT))
        # Nothing was posted as a success for the commit that was not tested.
        self.assertFalse([post for post in self._status_posts() if post["state"] == "success"])

    def test_a_retry_that_is_refused_again_is_retried_until_the_limit_and_then_left_blocked(self):
        _tip, _first_run, entry = self._block_on_base_mismatch()
        for attempt in range(1, poll_module.AUTO_RETRY_LIMIT + 1):
            log = io.StringIO()
            with contextlib.redirect_stderr(log):
                self.poll(clock=datetime(2026, 11, 22, 13, 5 * attempt, tzinfo=UTC))
            saved = json.loads((self.state / "poll.json").read_text())
            current = saved["submissions"][0]
            self.assertEqual(current["retry_attempt"], attempt)
            self.assertEqual(self.runs(), 1 + attempt)
            record = self.worker.get(current["run_id"])
            snapshot = self.state / "snapshots" / record["input"]["snapshot_id"]
            manifest = json.loads((snapshot / "manifest.json").read_text())
            manifest["base_commit"] = "0" * 40
            encoded = canonical(manifest).encode()
            (snapshot / "manifest.json").write_bytes(encoded)
            record["input"]["digest"] = hashlib.sha256(encoded).hexdigest()
            record["state"] = "succeeded"
            record["exit_code"] = 0
            with self.worker.guard, self.worker.db:
                self.worker.save(record)
            self.poll(clock=datetime(2026, 11, 22, 13, 5 * attempt + 2, tzinfo=UTC))
            blocked = json.loads((self.state / "poll.json").read_text())["submissions"][0]
            self.assertEqual(blocked["state"], "blocked")
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            self.poll(clock=datetime(2026, 11, 22, 14, 30, tzinfo=UTC))
        self.assertEqual(self.runs(), 1 + poll_module.AUTO_RETRY_LIMIT)
        self.assertEqual([item["outcome"] for item in self._auto_lines(log)], ["limit"])
        still = json.loads((self.state / "poll.json").read_text())["submissions"][0]
        self.assertEqual(still["state"], "blocked")
        self.assertEqual(still["retry_attempt"], poll_module.AUTO_RETRY_LIMIT)

    def _refuse_run(self, run_id):
        record = self.worker.get(run_id)
        snapshot = self.state / "snapshots" / record["input"]["snapshot_id"]
        manifest = json.loads((snapshot / "manifest.json").read_text())
        manifest["base_commit"] = "0" * 40
        encoded = canonical(manifest).encode()
        (snapshot / "manifest.json").write_bytes(encoded)
        record["input"]["digest"] = hashlib.sha256(encoded).hexdigest()
        record["state"] = "succeeded"
        record["exit_code"] = 0
        with self.worker.guard, self.worker.db:
            self.worker.save(record)

    def test_a_refused_pull_request_run_is_superseded_when_the_pull_request_has_closed(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        _tip, head = self._open_feature(9, mutate)
        run_id = self.poll()["submitted"][0]["run_id"]
        self._refuse_run(run_id)
        blocked = self.poll(clock=datetime(2026, 11, 22, 13, 0, tzinfo=UTC))
        entry = json.loads((self.state / "poll.json").read_text())["submissions"][0]
        self.assertEqual(blocked["blocked"], [entry["key"]])
        # The pull request closes. State still remembers its head.
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved["pulls"]["9"]["head"], head)
        self.server.pulls = []
        self.server.etags["pulls"] = "pulls-closed"
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            self.poll(clock=datetime(2026, 11, 22, 13, 5, tzinfo=UTC))
        after = json.loads((self.state / "poll.json").read_text())
        retired = after["completed"][entry["key"]]
        self.assertIs(retired["superseded"], True)
        self.assertEqual(retired["state"], "abandoned")
        self.assertEqual(after["submissions"], [])
        latest = [post for post in self._status_posts() if post["sha"] == head][-1]
        self.assertEqual(latest["state"], "error")
        self.assertEqual(latest["description"], poll_module.SUPERSEDED_TEXT)
        self.assertEqual(self.runs(), 1)
        self.assertEqual(
            [item["outcome"] for item in self._auto_lines(log)], ["retry", "superseded"]
        )

    def test_a_refused_pull_request_run_stays_deferred_while_its_pull_request_is_open(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        _tip, head = self._open_feature(9, mutate)
        run_id = self.poll()["submitted"][0]["run_id"]
        self._refuse_run(run_id)
        self.poll(clock=datetime(2026, 11, 22, 13, 0, tzinfo=UTC))
        entry = json.loads((self.state / "poll.json").read_text())["submissions"][0]
        self.assertEqual(entry["state"], "blocked")
        # Same head, still open: the retry is submitted rather than superseded.
        second = self.poll(clock=datetime(2026, 11, 22, 13, 5, tzinfo=UTC))
        self.assertEqual(self.runs(), 2)
        self.assertEqual(len(second["submitted"]), 1)
        self.assertFalse(
            [
                post
                for post in self._status_posts()
                if post["description"] == poll_module.SUPERSEDED_TEXT
            ]
        )
        self.assertEqual(
            json.loads((self.state / "poll.json").read_text())["pulls"]["9"]["head"], head
        )

    def test_the_currency_check_ignores_state_and_unknown_means_current(self):
        passed = poll_module.Pass.__new__(poll_module.Pass)
        passed.state = {"pulls": {"9": {"head": "a" * 40}}, "tips": {"refs/heads/main": "b" * 40}}
        pull = {"event": "pull_request", "status_sha": "a" * 40}
        push = {"event": "push", "status_sha": "b" * 40}
        passed.open_pull_heads = None
        passed.listed_tips = None
        self.assertTrue(passed._still_current(pull))
        self.assertTrue(passed._still_current(push))
        passed.open_pull_heads = set()
        passed.listed_tips = set()
        self.assertFalse(passed._still_current(pull))
        self.assertFalse(passed._still_current(push))
        passed.open_pull_heads = {"a" * 40}
        passed.listed_tips = {"b" * 40}
        self.assertTrue(passed._still_current(pull))
        self.assertTrue(passed._still_current(push))

    def test_a_base_commit_refusal_for_a_commit_that_was_replaced_is_retired_as_superseded(self):
        tip, first_run, entry = self._block_on_base_mismatch()
        (self.seed / "newer.txt").write_text("newer\n")
        self._commit_all("newer")
        _git(self.seed, "push", "origin", "main")
        newer = self._tip()
        self.assertNotEqual(newer, tip)
        self.server.branches = [{"name": "main", "commit": {"sha": newer}}]
        self.server.etags["branches"] = "branches-newer"
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            second = self.poll(clock=datetime(2026, 11, 22, 13, 5, tzinfo=UTC))
        saved = json.loads((self.state / "poll.json").read_text())
        retired = saved["completed"][entry["key"]]
        self.assertIs(retired["superseded"], True)
        self.assertIs(retired["abandoned"], True)
        self.assertEqual(retired["state"], "abandoned")
        old = [post for post in self._status_posts() if post["sha"] == entry["status_sha"]]
        self.assertEqual(old[-1]["state"], "error")
        self.assertEqual(old[-1]["description"], poll_module.SUPERSEDED_TEXT)
        self.assertFalse([post for post in old if post["state"] == "success"])
        # The newer commit gets its own run through the normal loop.
        self.assertEqual(len(second["submitted"]), 1)
        self.assertEqual(self.runs(), 2)
        self.assertEqual(
            [item["outcome"] for item in self._auto_lines(log)], ["retry", "superseded"]
        )

    def test_app_reporting_retires_an_unreadable_terminal_snapshot_once(self):
        tip = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        run_id = self.poll()["submitted"][0]["run_id"]
        record = self.worker.get(run_id)
        record["state"] = "failed"
        record["exit_code"] = None
        with self.worker.guard, self.worker.db:
            self.worker.save(record)
        shutil.rmtree(self.state / "snapshots" / record["input"]["snapshot_id"])

        def app_poll():
            return poll_once(
                repository="acme/demo",
                clone=self.clone,
                jobs=[JOB],
                image=IMAGE,
                credential_file=None,
                app_key="unused-key",
                api_base=self.base,
                state=self.state,
                caller=self.caller,
            )

        self.server.requests.clear()
        first = app_poll()
        self.assertEqual(first["skipped"], [{"reason": "snapshot_unreadable", "run_id": run_id}])
        self.assertEqual(first["statuses"], [])
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved["submissions"], [])
        self.assertEqual(len(saved["completed"]), 1)
        second = app_poll()
        self.assertEqual(second["skipped"], [])
        self.assertEqual(second["statuses"], [])
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.runs(), 1)

    def test_placed_terminal_submissions_are_retired(self):
        tip = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        worker = self._place_worker("alpha")
        clock = datetime.now(UTC)
        calls = []
        first = self._places([self._place("alpha", worker, self._bound(worker, calls))], clock)
        run_id = first["submitted"][0]["run_id"]
        record = worker.get(run_id)
        record["state"] = "failed"
        record["exit_code"] = 1
        with worker.guard, worker.db:
            worker.save(record)
        second = self._places([self._place("alpha", worker, self._bound(worker, calls))], clock)
        self.assertEqual(
            second["statuses"],
            [
                {"run_id": run_id, "state": "failure", "action": "posted"},
            ],
        )
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved["submissions"], [])
        self.assertEqual(len(saved["completed"]), 1)
        third = self._places([self._place("alpha", worker, self._bound(worker, calls))], clock)
        self.assertEqual(third["statuses"], [])
        self.assertEqual(third["submitted"], [])
        self.assertEqual(worker.db.execute("SELECT count(*) FROM runs").fetchone()[0], 1)

    def test_a_missing_snapshot_does_not_stop_a_later_terminal_post(self):
        tip = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        first = self.poll()
        older = first["submitted"][0]["run_id"]
        record = self.worker.get(older)
        record["state"] = "succeeded"
        record["exit_code"] = 0
        with self.worker.guard, self.worker.db:
            self.worker.save(record)
        snapshot = self.state / "snapshots" / record["input"]["snapshot_id"]
        self.assertTrue(snapshot.is_dir())
        shutil.rmtree(snapshot)

        note = self.seed / "later.txt"
        note.write_text("later\n")
        _git(self.seed, "add", ".")
        _git(
            self.seed,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            "later",
        )
        _git(self.seed, "push", "origin", "main")
        new = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": new}}]
        self.server.etags["branches"] = "branches-2"
        second = self.poll()
        self.assertEqual(
            [item for item in second["skipped"] if item["reason"] == "snapshot_unreadable"],
            [{"reason": "snapshot_unreadable", "run_id": older}],
        )
        newer = second["submitted"][0]["run_id"]
        self.assertEqual(self.runs(), 2)
        record = self.worker.get(newer)
        record["state"] = "succeeded"
        record["exit_code"] = 0
        with self.worker.guard, self.worker.db:
            self.worker.save(record)
        self.server.requests.clear()
        third = self.poll()
        self.assertEqual(
            [json.loads(item["body"]) for item in self.posts()],
            [{"context": "rookrunner/check.yml/check", "state": "success"}],
        )
        self.assertTrue(self.posts()[0]["path"].endswith("/" + new))
        self.assertEqual(third["skipped"], [])
        self.assertEqual(
            third["statuses"],
            [
                {"run_id": newer, "state": "success", "action": "posted"},
            ],
        )
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved["submissions"], [])
        self.assertEqual(len(saved["completed"]), 2)
        self.server.requests.clear()
        fourth = self.poll()
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.runs(), 2)
        self.assertEqual(fourth["skipped"], [])
        self.assertEqual(fourth["statuses"], [])

    def test_a_fork_and_a_missing_merge_ref_run_nothing(self):
        self.server.pulls = [
            {
                "number": 4,
                "head": {
                    "sha": "ab" * 20,
                    "ref": "feature",
                    "repo": {"id": 9, "full_name": "other/demo"},
                },
                "base": {"sha": "cd" * 20, "ref": "main", "repo": {"id": 5150}},
            },
            {
                "number": 8,
                "author_association": "COLLABORATOR",
                "head": {
                    "sha": "ef" * 20,
                    "ref": "feature",
                    "repo": {"id": 5150, "full_name": "acme/demo"},
                },
                "base": {"sha": "12" * 20, "ref": "main", "repo": {"id": 5150}},
            },
        ]
        result = self.poll()
        self.assertEqual(self.runs(), 0)
        self.assertEqual(self.posts(), [])
        self.assertEqual(
            [item["reason"] for item in result["skipped"]],
            ["fork", "merge_ref_absent"],
        )
        self.server.requests.clear()
        self.credential.unlink()
        again = self.poll()
        self.assertEqual(again["skipped"], [])
        self.assertEqual(self.runs(), 0)
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(len(saved["forks"]), 1)
        self.assertEqual(len(saved["merge_absent"]), 1)
        self.assertNotIn(TOKEN.encode(), self.state_bytes())

    def test_a_rate_limit_stops_the_pass_and_the_next_pass_resumes(self):
        tip = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        self.server.remaining = 0
        stopped = self.poll()
        self.assertTrue(stopped["stopped"])
        self.assertEqual(self.runs(), 0)
        self.assertEqual(self.posts(), [])
        self.assertFalse(any("/pulls" in item["path"] for item in self.server.requests))
        self.server.remaining = 40
        self.server.requests.clear()
        resumed = self.poll()
        self.assertFalse(resumed["stopped"])
        self.assertEqual(self.runs(), 1)
        self.assertEqual(json.loads(self.posts()[0]["body"])["state"], "pending")

    def test_a_run_queued_for_twenty_four_hours_is_cancelled_and_posted_as_error(self):
        tip = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        created = self.poll()
        run_id = created["submitted"][0]["run_id"]
        clock = datetime(2026, 10, 5, 12, tzinfo=UTC)
        record = self.worker.get(run_id)
        record["accepted_at"] = (clock - timedelta(hours=24) + timedelta(seconds=1)).isoformat()
        with self.worker.guard, self.worker.db:
            self.worker.save(record)
        self.server.requests.clear()
        young = self.poll(clock=clock)
        self.assertEqual(self.worker.get(run_id)["state"], "queued")
        self.assertEqual(self.posts(), [])
        self.assertEqual(young["statuses"], [])
        record = self.worker.get(run_id)
        record["accepted_at"] = (clock - timedelta(hours=24)).isoformat()
        with self.worker.guard, self.worker.db:
            self.worker.save(record)
        self.server.requests.clear()
        expired = self.poll(clock=clock)
        self.assertEqual(self.worker.get(run_id)["state"], "cancelled")
        self.assertEqual(json.loads(self.posts()[0]["body"])["state"], "error")
        self.assertEqual(expired["statuses"][0]["action"], "posted")

    def test_the_credential_is_read_only_when_a_status_is_posted(self):
        tip = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        self.credential.unlink()
        with self.assertRaises(StatusError) as caught:
            self.poll()
        self.assertEqual(caught.exception.kind, "CREDENTIAL_UNREADABLE")
        self.assertNotIn(TOKEN, str(caught.exception))
        self.assertEqual(self.runs(), 1)
        self.assertEqual(self.posts(), [])
        self.credential.write_text(TOKEN + "\n")
        os.chmod(self.credential, 0o600)
        self.server.requests.clear()
        resumed = self.poll()
        self.assertEqual(self.runs(), 1)
        self.assertEqual(json.loads(self.posts()[0]["body"])["state"], "pending")
        self.assertIn("run_id", resumed["submitted"][0])

    def test_a_null_head_and_a_different_repository_id_run_nothing(self):
        self.server.pulls = [
            {
                "number": 4,
                "head": {"sha": "ab" * 20, "ref": "feature", "repo": None},
                "base": {"sha": "cd" * 20, "ref": "main", "repo": {"id": 5150}},
            },
            {
                "number": 5,
                "head": {
                    "sha": "ef" * 20,
                    "ref": "feature",
                    "repo": {"id": 9, "full_name": "acme/demo"},
                },
                "base": {
                    "sha": "12" * 20,
                    "ref": "main",
                    "repo": {"id": 5150, "full_name": "acme/demo"},
                },
            },
            {
                "number": 6,
                "head": {
                    "sha": "34" * 20,
                    "ref": "feature",
                    "repo": {"id": True, "full_name": "acme/demo"},
                },
                "base": {"sha": "56" * 20, "ref": "main", "repo": {"id": 5150}},
            },
            {
                "number": 11,
                "head": {
                    "sha": "78" * 20,
                    "ref": "feature",
                    "repo": {"id": 5150, "full_name": "acme/demo"},
                },
                "base": {"sha": "90" * 20, "ref": "main"},
            },
        ]
        result = self.poll()
        self.assertEqual(self.runs(), 0)
        self.assertEqual(self.posts(), [])
        self.assertEqual(
            [item["reason"] for item in result["skipped"]],
            ["fork", "fork", "fork", "fork"],
        )
        self.assertFalse(any("/commits/" in item["path"] for item in self.server.requests))
        self.assertFalse(
            any(
                item["path"].split("?", 1)[0] == "/repos/acme/demo" for item in self.server.requests
            )
        )
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual([row["number"] for row in saved["forks"]], [4, 5, 6, 11])
        self.assertIsNone(saved["forks"][0]["repository"])
        self.assertEqual(saved["forks"][1]["repository"], "acme/demo")
        self.server.requests.clear()
        self.credential.unlink()
        again = self.poll()
        self.assertEqual(again["skipped"], [])
        self.assertEqual(self.runs(), 0)
        self.assertNotIn(TOKEN.encode(), self.state_bytes())

    def test_equal_repository_ids_run_when_the_full_name_differs(self):
        tip = self._tip()
        feature = self.seed / "feature.txt"
        feature.write_text("feature\n")
        _git(self.seed, "checkout", "-b", "feature")
        _git(self.seed, "add", ".")
        _git(
            self.seed,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            "feature",
        )
        _git(self.seed, "push", "origin", "feature")
        head = _git(self.seed, "rev-parse", "feature").stdout.strip()
        _git(self.seed, "checkout", "main")
        _git(
            self.seed,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "merge",
            "--no-ff",
            "feature",
            "-m",
            "merge",
        )
        _git(self.seed, "push", "origin", "HEAD:refs/pull/9/merge")
        self.server.pulls = [
            {
                "number": 9,
                "author_association": "COLLABORATOR",
                "user": {"login": "Mona", "id": 3, "email": "hidden@example.invalid"},
                "head": {
                    "sha": head,
                    "ref": "feature",
                    "repo": {"id": 5150, "full_name": "other/demo", "private": True},
                },
                "base": {
                    "sha": tip,
                    "ref": "main",
                    "repo": {"id": 5150, "full_name": "acme/demo", "private": True},
                },
            }
        ]
        self.server.etags["pulls"] = "pulls-2"
        opened = self.poll()
        self.assertEqual(self.runs(), 1)
        self.assertEqual(opened["skipped"], [{"reason": "signoff_absent"}])
        event = self.submits[0]["event"]
        self.assertEqual(
            event["repository"],
            {"full_name": "acme/demo", "id": 5150, "default_branch": "main"},
        )
        self.assertIs(type(event["repository"]["id"]), int)
        self.assertEqual(event["pull_request"]["user"], {"login": "Mona"})
        # Cold start: first observation synthesizes action opened, but
        # that alone grants no actor trust.
        self.assertEqual(event["action"], "opened")
        self.assertEqual(
            event["pull_request"]["head"]["repo"],
            {"id": 5150, "full_name": "other/demo"},
        )
        self.assertIs(type(event["pull_request"]["head"]["repo"]["id"]), int)
        self.assertEqual(
            event["pull_request"]["base"]["repo"],
            {"id": 5150, "full_name": "acme/demo"},
        )
        encoded = json.dumps(event)
        self.assertNotIn("hidden@example.invalid", encoded)
        self.assertNotIn("private", encoded)
        self.assertFalse(allowlist_matches(event, [], [], "pull_request"))
        # First observation is not verified opened-by-author: no
        # eligibility through the request author even on cold start.
        self.assertFalse(allowlist_matches(event, [], ["mona"], "pull_request"))
        self.assertTrue(allowlist_matches(event, ["refs/pull/9/merge"], [], "pull_request"))
        self.assertTrue(
            all(
                item["authorization"] is None
                for item in self.server.requests
                if item["method"] == "GET"
            )
        )

    def test_a_push_copies_the_repository_and_the_commit_login(self):
        tip = self._tip()
        self.server.authors[tip] = "octocat"
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        self.poll()
        event = self.submits[0]["event"]
        self.assertEqual(event["repository"]["full_name"], "acme/demo")
        self.assertEqual(event["repository"]["id"], 5150)
        self.assertIs(type(event["repository"]["id"]), int)
        self.assertEqual(event["repository"]["default_branch"], "main")
        self.assertEqual(event["commits"], [{"author": {"login": "octocat"}}])
        encoded = json.dumps(event)
        self.assertNotIn("hidden@example.invalid", encoded)
        self.assertNotIn("hidden-message", encoded)
        self.assertNotIn("ignored/name", encoded)
        self.assertTrue(allowlist_matches(event, [], [], "push"))
        self.assertTrue(allowlist_matches(event, ["refs/heads/other"], ["nobody"], "push"))

        note = self.seed / "dev.txt"
        note.write_text("dev\n")
        _git(self.seed, "checkout", "-b", "dev")
        _git(self.seed, "add", ".")
        _git(
            self.seed,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            "dev",
        )
        _git(self.seed, "push", "origin", "dev")
        dev = self._tip("refs/heads/dev")
        self.server.authors[dev] = None
        self.server.branches = [{"name": "dev", "commit": {"sha": dev}}]
        self.server.etags["branches"] = "branches-2"
        self.submits.clear()
        self.poll(allow_untrusted=[dev])
        dev_event = self.submits[0]["event"]
        self.assertEqual(dev_event["ref"], "refs/heads/dev")
        self.assertNotIn("commits", dev_event)
        self.assertEqual(dev_event["repository"]["default_branch"], "main")
        self.assertFalse(allowlist_matches(dev_event, [], [], "push"))
        self.assertFalse(allowlist_matches(dev_event, [], ["octocat"], "push"))
        self.assertTrue(allowlist_matches(dev_event, ["refs/heads/dev"], [], "push"))
        self.assertFalse(allowlist_matches(dev_event, ["refs/heads/Dev"], [], "push"))

    def test_an_exhausted_repository_response_submits_nothing(self):
        tip = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        self.server.authors[tip] = "octocat"
        self.server.remaining_by_kind = {"repository": 0}
        stopped = self.poll()
        self.assertTrue(stopped["stopped"])
        self.assertEqual(self.runs(), 0)
        self.assertEqual(self.posts(), [])
        self.assertFalse(any("/commits/" in item["path"] for item in self.server.requests))
        self.server.remaining_by_kind = {}
        self.server.requests.clear()
        self.submits.clear()
        resumed = self.poll()
        self.assertFalse(resumed["stopped"])
        self.assertEqual(self.runs(), 1)
        self.assertEqual(self.submits[0]["event"]["commits"], [{"author": {"login": "octocat"}}])

    def _commit_all(self, message):
        _git(self.seed, "add", "-A")
        _git(
            self.seed,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            message,
        )

    def test_a_missing_workflow_file_is_skipped_and_later_branches_still_submit(self):
        main = self._tip()
        _git(self.seed, "checkout", "-b", "bare")
        (self.seed / ".github/workflows/check.yml").unlink()
        self._commit_all("drop workflow")
        _git(self.seed, "push", "origin", "bare")
        _git(self.seed, "checkout", "main")
        bare = self._tip("refs/heads/bare")
        self.server.branches = [
            {"name": "bare", "commit": {"sha": bare}},
            {"name": "main", "commit": {"sha": main}},
        ]
        result = self.poll()
        self.assertEqual(
            result["skipped"],
            [
                {
                    "reason": "workflow_absent",
                    "event": "push",
                    "ref": "refs/heads/bare",
                    "workflow": JOB[0],
                    "job_id": JOB[1],
                }
            ],
        )
        self.assertEqual([item["ref"] for item in result["submitted"]], ["refs/heads/main"])
        self.assertIn("run_id", result["submitted"][0])
        self.assertEqual(self.runs(), 1)
        self.server.etags["branches"] = "branches-2"
        self.submits.clear()
        again = self.poll()
        self.assertEqual(again["skipped"], [])
        self.assertEqual(again["submitted"], [])
        self.assertEqual(self.runs(), 1)

    def test_a_branch_whose_workflow_lacks_the_job_skips_it_and_the_pass_continues(self):
        main = self._tip()
        _git(self.seed, "checkout", "-b", "older")
        (self.seed / ".github/workflows/check.yml").write_text(
            WORKFLOW.replace("  check:", "  other:")
        )
        self._commit_all("rename job")
        _git(self.seed, "push", "origin", "older")
        _git(self.seed, "checkout", "main")
        older = self._tip("refs/heads/older")
        self.server.branches = [
            {"name": "older", "commit": {"sha": older}},
            {"name": "main", "commit": {"sha": main}},
        ]
        result = self.poll()
        self.assertFalse(result["stopped"])
        self.assertEqual(
            result["skipped"],
            [
                {
                    "reason": "job_absent",
                    "event": "push",
                    "ref": "refs/heads/older",
                    "workflow": JOB[0],
                    "job_id": JOB[1],
                }
            ],
        )
        self.assertEqual([item["ref"] for item in result["submitted"]], ["refs/heads/main"])
        self.assertEqual(self.runs(), 1)

    def test_a_branch_whose_planner_rejects_the_job_skips_it_and_the_pass_continues(self):
        main = self._tip()
        _git(self.seed, "checkout", "-b", "invalid")
        (self.seed / ".github/workflows/check.yml").write_text(
            WORKFLOW.replace(
                "    runs-on: ubuntu-latest\n",
                "    if: ${{ secrets.TOKEN != '' }}\n    runs-on: ubuntu-latest\n",
            )
        )
        self._commit_all("reject the job")
        _git(self.seed, "push", "origin", "invalid")
        _git(self.seed, "checkout", "main")
        invalid = self._tip("refs/heads/invalid")
        self.server.branches = [
            {"name": "invalid", "commit": {"sha": invalid}},
            {"name": "main", "commit": {"sha": main}},
        ]
        result = self.poll()
        self.assertFalse(result["stopped"])
        self.assertEqual(
            result["skipped"],
            [
                {
                    "reason": "workflow_invalid",
                    "event": "push",
                    "ref": "refs/heads/invalid",
                    "workflow": JOB[0],
                    "job_id": JOB[1],
                }
            ],
        )
        self.assertEqual([item["ref"] for item in result["submitted"]], ["refs/heads/main"])
        self.assertEqual(self.runs(), 1)

    def _invalid_branch(self, name, text):
        _git(self.seed, "checkout", "-b", name)
        (self.seed / ".github/workflows/check.yml").write_text(text)
        self._commit_all(f"invalid {name}")
        _git(self.seed, "push", "origin", name)
        _git(self.seed, "checkout", "main")
        return self._tip(f"refs/heads/{name}")

    def test_a_branch_whose_workflow_yaml_cannot_be_parsed_skips_it_and_the_pass_continues(self):
        main = self._tip()
        broken = self._invalid_branch("broken", WORKFLOW + "      - run: echo a: b: c\n")
        self.server.branches = [
            {"name": "broken", "commit": {"sha": broken}},
            {"name": "main", "commit": {"sha": main}},
        ]
        result = self.poll()
        self.assertFalse(result["stopped"])
        self.assertEqual([item["reason"] for item in result["skipped"]], ["workflow_invalid"])
        self.assertEqual(result["skipped"][0]["ref"], "refs/heads/broken")
        self.assertEqual([item["ref"] for item in result["submitted"]], ["refs/heads/main"])
        self.assertEqual(self.runs(), 1)

    def test_a_branch_where_another_job_is_rejected_skips_it_and_the_pass_continues(self):
        main = self._tip()
        other = self._invalid_branch(
            "other-job",
            WORKFLOW
            + "  other:\n    if: ${{ secrets.TOKEN != '' }}\n    runs-on: ubuntu-latest\n"
            + "    steps:\n      - run: echo hi\n",
        )
        self.server.branches = [
            {"name": "main", "commit": {"sha": main}},
            {"name": "other-job", "commit": {"sha": other}},
        ]
        result = self.poll()
        self.assertFalse(result["stopped"])
        self.assertEqual([item["reason"] for item in result["skipped"]], ["workflow_invalid"])
        self.assertEqual(result["skipped"][0]["ref"], "refs/heads/other-job")
        self.assertEqual([item["ref"] for item in result["submitted"]], ["refs/heads/main"])

    def test_a_workflow_file_that_is_not_regular_still_stops_the_pass(self):
        main = self._tip()
        _git(self.seed, "checkout", "-b", "linked")
        _git(self.seed, "config", "core.symlinks", "true")
        workflow = self.seed / ".github/workflows/check.yml"
        workflow.unlink()
        (self.seed / ".github/workflows/target.txt").write_text("not a workflow\n")
        workflow.symlink_to("target.txt")
        self._commit_all("link workflow")
        mode = _git(self.seed, "ls-files", "-s", ".github/workflows/check.yml").stdout.split()[0]
        self.assertEqual(mode, "120000")
        _git(self.seed, "push", "origin", "linked")
        _git(self.seed, "checkout", "main")
        linked = self._tip("refs/heads/linked")
        self.server.branches = [
            {"name": "linked", "commit": {"sha": linked}},
            {"name": "main", "commit": {"sha": main}},
        ]
        with self.assertRaises(PollError) as raised:
            self.poll()
        self.assertEqual(raised.exception.kind, "INVALID_PARAMS")
        self.assertEqual(str(raised.exception), "workflow must be a captured regular file")
        self.assertEqual(self.runs(), 0)

    def test_a_list_token_is_sent_on_gets_and_is_absent_from_state(self):
        token = "list-token-distinct-from-status"
        tip = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        result = poll_once(
            repository="acme/demo",
            clone=self.clone,
            jobs=[JOB],
            image=IMAGE,
            credential_file=self.credential,
            api_base=self.base,
            state=self.state,
            caller=self.caller,
            list_token=token,
        )
        gets = [item for item in self.server.requests if item["method"] == "GET"]
        self.assertGreater(len(gets), 0)
        self.assertTrue(all(item["authorization"] == "Bearer " + token for item in gets))
        self.assertNotIn(token.encode(), self.state_bytes())
        self.assertNotIn(token, json.dumps(result))
        self.assertEqual(self.posts()[0]["authorization"], "Bearer " + TOKEN)
        self.assertEqual(self.runs(), 1)

    def test_a_refused_list_does_not_echo_the_list_token(self):
        token = "list-token-must-stay-unprinted"
        self.server.forced_status = 403
        self.server.forced_body = token.encode()
        with self.assertRaises(PollError) as raised:
            poll_once(
                repository="acme/demo",
                clone=self.clone,
                jobs=[JOB],
                image=IMAGE,
                credential_file=self.credential,
                api_base=self.base,
                state=self.state,
                caller=self.caller,
                list_token=token,
            )
        self.assertEqual(raised.exception.kind, "API_REJECTED")
        self.assertNotIn(token, str(raised.exception))
        self.assertEqual(self.runs(), 0)

    def test_the_poll_command_sends_a_minted_list_token_and_revokes_it(self):
        from execution_core.cli import _run_poll

        token = "minted-list-token"
        revoked = []
        received = []

        def mint(*_args, key_dir=None):
            received.append(key_dir)
            return token

        def revoke(_api_base, value):
            revoked.append(value)
            return True

        args = SimpleNamespace(
            repository="acme/demo",
            clone=self.clone,
            job=[JOB],
            image=IMAGE,
            credential_file=None,
            app_key="unused-key-path",
            api_base=self.base,
            state=self.state,
            key_dir="/run/keys",
        )
        result = _run_poll(args, self.caller, mint, revoke)
        self.assertEqual(received, ["/run/keys"])
        gets = [item for item in self.server.requests if item["method"] == "GET"]
        self.assertGreater(len(gets), 0)
        self.assertTrue(all(item["authorization"] == "Bearer " + token for item in gets))
        self.assertEqual(revoked, [token])
        self.assertNotIn(token, json.dumps(result))
        self.assertNotIn(token.encode(), self.state_bytes())
        self.assertEqual(self.runs(), 0)

    def test_a_schedule_baselines_then_fires_once_on_the_default_tip(self):
        self._write(SCHEDULE)
        _git(self.seed, "push", "origin", "main")
        tip = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        baseline = self.poll(clock=datetime(2026, 10, 8, 12, 2, tzinfo=UTC))
        self.assertEqual(self.runs(), 0)
        self.assertEqual(
            [item for item in baseline["submitted"] if item.get("event") == "schedule"],
            [],
        )
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved["schedules"][JOB[0]], "2026-10-08T12:00:00+00:00")
        self.assertEqual(saved["tips"]["refs/heads/main"], tip)

        feature = self.seed / "feature.txt"
        feature.write_text("feature\n")
        _git(self.seed, "checkout", "-b", "feature")
        _git(self.seed, "add", ".")
        _git(
            self.seed,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            "feature",
        )
        _git(self.seed, "push", "origin", "feature")
        head = _git(self.seed, "rev-parse", "feature").stdout.strip()
        _git(self.seed, "checkout", "main")
        _git(
            self.seed,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "merge",
            "--no-ff",
            "feature",
            "-m",
            "merge",
        )
        _git(self.seed, "push", "origin", "HEAD:refs/pull/7/merge")
        self.server.pulls = [
            {
                "number": 7,
                "author_association": "COLLABORATOR",
                "head": {
                    "sha": head,
                    "ref": "feature",
                    "repo": {"id": 5150, "full_name": "acme/demo"},
                },
                "base": {
                    "sha": tip,
                    "ref": "main",
                    "repo": {"id": 5150, "full_name": "acme/demo"},
                },
            }
        ]
        self.server.etags["pulls"] = "pulls-2"
        self.server.requests.clear()
        self.submits.clear()
        fired = self.poll(clock=datetime(2026, 10, 8, 12, 17, tzinfo=UTC))
        self.assertTrue(
            any(item.get("if_none_match") == "branches-1" for item in self.server.requests)
        )
        self.assertEqual(self.runs(), 1)
        schedule = [item for item in self.submits if item.get("event_name") == "schedule"]
        self.assertEqual(len(schedule), 1)
        self.assertEqual(schedule[0]["event"]["schedule"], "*/5 * * * *")
        self.assertEqual(schedule[0]["event"]["ref"], "refs/heads/main")
        self.assertNotIn("commits", schedule[0]["event"])
        self.assertEqual(
            [json.loads(item["body"]) for item in self.posts()],
            [{"context": "rookrunner/check.yml/check/schedule", "state": "pending"}],
        )
        self.assertTrue(self.posts()[0]["path"].endswith("/" + tip))
        run_id = next(
            item["run_id"] for item in fired["submitted"] if item.get("event") == "schedule"
        )
        manifest = json.loads(
            (
                self.state
                / "snapshots"
                / self.worker.get(run_id)["input"]["snapshot_id"]
                / "manifest.json"
            ).read_text()
        )
        self.assertEqual(manifest["base_commit"], tip)
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved["schedules"][JOB[0]], "2026-10-08T12:15:00+00:00")
        tick = "2026-10-08T12:15:00+00:00\0*/5 * * * *"
        keyed = submission_key("acme/demo", "schedule", tip, JOB[0], JOB[1], tick)
        self.assertEqual(saved["submissions"][0]["key"], keyed)
        self.assertNotEqual(keyed, submission_key("acme/demo", "schedule", tip, JOB[0], JOB[1]))
        self.assertEqual(saved["submissions"][0]["context"], "rookrunner/check.yml/check/schedule")

        self.submits.clear()
        again = self.poll(clock=datetime(2026, 10, 8, 12, 17, tzinfo=UTC))
        self.assertEqual(self.runs(), 1)
        self.assertEqual(self.submits, [])
        self.assertEqual(
            [item for item in again["submitted"] if item.get("event") == "schedule"],
            [],
        )

    def test_a_lost_schedule_reply_retries_the_same_tick_after_the_tip_moves(self):
        self._write(SCHEDULE)
        _git(self.seed, "push", "origin", "main")
        tip = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        self.poll(clock=datetime(2026, 10, 8, 12, 2, tzinfo=UTC))
        self.assertEqual(self.runs(), 0)
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved["schedules"][JOB[0]], "2026-10-08T12:00:00+00:00")

        self.lose_schedule_reply = True
        with self.assertRaises(PollError) as raised:
            self.poll(clock=datetime(2026, 10, 8, 12, 17, tzinfo=UTC))
        self.assertEqual(raised.exception.kind, "WORKER_ERROR")
        self.assertEqual(str(raised.exception), "run.submit reply was lost")
        self.assertEqual(self.runs(), 1)
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved["schedules"][JOB[0]], "2026-10-08T12:00:00+00:00")
        pending = saved["schedule_pending"][JOB[0]]
        self.assertEqual(pending["sha"], tip)
        self.assertEqual(pending["ref"], "refs/heads/main")
        self.assertEqual(pending["tick"], "2026-10-08T12:15:00+00:00")
        self.assertEqual(pending["crons"], ["*/5 * * * *"])

        later = self.seed / "later.txt"
        later.write_text("later\n")
        _git(self.seed, "add", "later.txt")
        _git(
            self.seed,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            "later",
        )
        _git(self.seed, "push", "origin", "main")
        moved = self._tip()
        self.assertNotEqual(moved, tip)
        self.server.branches = [{"name": "main", "commit": {"sha": moved}}]
        self.server.etags["branches"] = "branches-2"
        self.lose_schedule_reply = False
        self.submits.clear()
        again = self.poll(clock=datetime(2026, 10, 8, 12, 17, tzinfo=UTC))
        self.assertEqual(self.runs(), 1)
        schedule = [item for item in self.submits if item.get("event_name") == "schedule"]
        self.assertEqual(len(schedule), 1)
        tick = "2026-10-08T12:15:00+00:00\0*/5 * * * *"
        expected = submission_key("acme/demo", "schedule", tip, JOB[0], JOB[1], tick)
        self.assertEqual(schedule[0]["submission_key"], expected)
        self.assertNotEqual(
            schedule[0]["submission_key"],
            submission_key("acme/demo", "schedule", moved, JOB[0], JOB[1], tick),
        )
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved["schedules"][JOB[0]], "2026-10-08T12:15:00+00:00")
        self.assertNotIn(JOB[0], saved.get("schedule_pending") or {})
        run_id = next(
            item["run_id"] for item in again["submitted"] if item.get("event") == "schedule"
        )
        manifest = json.loads(
            (
                self.state
                / "snapshots"
                / self.worker.get(run_id)["input"]["snapshot_id"]
                / "manifest.json"
            ).read_text()
        )
        self.assertEqual(manifest["base_commit"], tip)

    def _assert_same_repository_association_runs(self, association):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        self._open_feature(9, mutate, association=association)
        result = self.poll()
        self.assertEqual(self.runs(), 1)
        self.assertEqual(result["warnings"], [])
        record = self.worker.get(result["submitted"][0]["run_id"])
        self.assertNotIn("untrusted_override", record)

    def test_a_same_repository_contributor_runs_when_its_commits_can_write(self):
        # GitHub reports an organization owner or member as CONTRIBUTOR
        # when the app cannot read organization membership.
        self._assert_same_repository_association_runs("CONTRIBUTOR")

    def test_a_same_repository_app_pull_request_runs_when_its_commits_can_write(self):
        # GitHub reports a pull request opened by an app as NONE.
        self._assert_same_repository_association_runs("NONE")

    def test_a_same_repository_non_collaborator_author_is_refused_by_a_reader_commit(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        _tip, head = self._open_feature(9, mutate, association="NONE")
        self.server.authors[head] = "outsider"
        self.server.permissions = {"outsider": "read"}
        refused = self.poll()
        self.assertEqual(self.runs(), 0)
        self.assert_trust_posts(
            head,
            [("failure", "refused: untrusted code: commit author cannot write to the repository")],
        )
        self.assertEqual(refused["skipped"], [{"reason": "untrusted", "number": 9}])
        self.assertEqual(
            refused["warnings"],
            [
                {
                    "number": 9,
                    "sha": head,
                    "action": "refused",
                    "reason": "commit author cannot write to the repository",
                    "message": (
                        "untrusted code refused: commit author cannot write to the repository"
                    ),
                }
            ],
        )
        self.assertFalse((self.clone / "feature-9.txt").exists())

    def test_a_refused_pull_posts_without_a_bound_placement_caller(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        _tip, head = self._open_feature(9, mutate, association="NONE")
        self.server.authors[head] = "outsider"
        self.server.permissions = {"outsider": "read"}
        result = poll_once(
            repository="acme/demo",
            clone=self.clone,
            jobs=[JOB],
            image=IMAGE,
            credential_file=self.credential,
            api_base=self.base,
            state=self.state,
            caller=None,
            places=[self._place("fixture", self.worker, self.caller, image=OTHER)],
        )
        self.assertEqual(self.runs(), 0)
        self.assertEqual(result["submitted"], [])
        self.assert_trust_posts(
            head,
            [("failure", "refused: untrusted code: commit author cannot write to the repository")],
        )
        self.assertIn({"reason": "untrusted", "number": 9}, result["skipped"])
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved["trust_statuses"]["9"]["state"], "failure")
        self.assertEqual(saved["trust_statuses"]["9"]["head"], head)

    def _merge_commit(self, first, second, message):
        tree = _git(self.seed, "rev-parse", f"{first}^{{tree}}").stdout.strip()
        return _git(
            self.seed,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit-tree",
            tree,
            "-p",
            first,
            "-p",
            second,
            "-m",
            message,
        ).stdout.strip()

    def test_a_merge_built_on_a_moved_base_is_used_when_the_listed_base_is_stale(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        _tip, head = self._open_feature(9, mutate)
        (self.seed / "later.txt").write_text("later\n")
        self._commit_all("later")
        _git(self.seed, "push", "origin", "main")
        moved = self._tip()
        merge = self._merge_commit(moved, head, "merge moved base")
        _git(self.seed, "push", "--force", "origin", f"{merge}:refs/pull/9/merge")
        result = self.poll()
        self.assertNotIn(
            "merge_commit_mismatch", [item.get("reason") for item in result["skipped"]]
        )
        pulls = [item for item in self.submits if item.get("event_name") == "pull_request"]
        self.assertEqual(len(pulls), 1)
        self.assertEqual(self.runs(), 1)
        self.assertTrue((self.clone / "feature-9.txt").exists())

    def _advance_feature(self, number, filename):
        name = f"feature-{number}"
        _git(self.seed, "checkout", "-q", name)
        (self.seed / filename).write_text("more\n")
        self._commit_all("more")
        _git(self.seed, "push", "origin", name)
        head = _git(self.seed, "rev-parse", "HEAD").stdout.strip()
        _git(self.seed, "checkout", "-q", "main")
        return head

    def _publish_merge(self, number, base, head, message):
        merge = self._merge_commit(base, head, message)
        _git(self.seed, "push", "--force", "origin", f"{merge}:refs/pull/{number}/merge")
        return merge

    def _recheck_lines(self, text):
        found = []
        for line in text.splitlines():
            if line.startswith('{"trust_recheck"'):
                found.append(json.loads(line)["trust_recheck"])
        return found

    def _poll_logged(self, **extra):
        log = io.StringIO()
        with (
            patch("execution_core.poll._RECHECK_DELAY_SECONDS", 0),
            contextlib.redirect_stderr(log),
        ):
            result = self.poll(**extra)
        return result, self._recheck_lines(log.getvalue())

    def _pull_reads(self):
        return [
            request["path"]
            for request in self.server.requests
            if request["path"].split("?", 1)[0].endswith("/pulls/9")
        ]

    def test_closed_pull_requests_and_deleted_branches_leave_the_state(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        _tip, head = self._open_feature(9, mutate)
        tip = self._tip()
        self.server.branches = [
            {"name": "main", "commit": {"sha": tip}},
            {"name": "feature-9", "commit": {"sha": head}},
        ]
        self.server.etags["branches"] = "branches-1"
        self.poll()
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertIn("9", saved["pulls"])
        self.assertIn("refs/heads/feature-9", saved["tips"])
        completed = dict(saved["completed"])
        # A pull request that closed long ago and a branch that was deleted are
        # still remembered. Neither is listed any more.
        saved["pulls"]["3"] = {
            "head": "1" * 40,
            "base": "2" * 40,
            "merge": "3" * 40,
            "commits": "trusted",
        }
        saved["tips"]["refs/heads/gone"] = "4" * 40
        saved["tips"]["refs/tags/keep"] = "5" * 40
        (self.state / "poll.json").write_text(canonical(saved))
        self.server.pulls = [item for item in self.server.pulls if item["number"] == 9]
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        self.server.pulls = []
        self.server.etags["pulls"] = "pulls-closed"
        self.server.etags["branches"] = "branches-2"
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            self.poll()
        after = json.loads((self.state / "poll.json").read_text())
        self.assertNotIn("9", after["pulls"])
        self.assertNotIn("3", after["pulls"])
        self.assertNotIn("refs/heads/feature-9", after["tips"])
        self.assertNotIn("refs/heads/gone", after["tips"])
        self.assertIn("refs/heads/main", after["tips"])
        self.assertEqual(after["tips"]["refs/tags/keep"], "5" * 40)
        self.assertEqual(after["completed"], completed)
        counts = [
            json.loads(line)["state_pruned"]
            for line in log.getvalue().splitlines()
            if line.startswith('{"state_pruned"')
        ]
        self.assertIn({"pulls": 2}, counts)
        self.assertIn({"tips": 2}, counts)

    def test_open_pull_requests_and_listed_branches_stay_in_the_state(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        _tip, head = self._open_feature(9, mutate)
        tip = self._tip()
        self.server.branches = [
            {"name": "main", "commit": {"sha": tip}},
            {"name": "feature-9", "commit": {"sha": head}},
        ]
        self.poll()
        before = json.loads((self.state / "poll.json").read_text())
        self.server.etags["pulls"] = "pulls-again"
        self.server.etags["branches"] = "branches-again"
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            self.poll()
        after = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(after["pulls"], before["pulls"])
        self.assertEqual(after["tips"], before["tips"])
        self.assertNotIn('{"state_pruned"', log.getvalue())

    def test_a_pull_request_left_out_of_one_list_by_a_page_shift_is_read_as_new_without_a_second_run(
        self,
    ):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        _tip, head = self._open_feature(9, mutate)
        listed = list(self.server.pulls)
        run_id = self.poll()["submitted"][0]["run_id"]
        # Finish the run and report it, so its submission is retired into the
        # completed map and nothing in flight can hide a second submission.
        record = self.worker.get(run_id)
        record["state"] = "succeeded"
        record["exit_code"] = 0
        with self.worker.guard, self.worker.db:
            self.worker.save(record)
        self.server.etags["pulls"] = "pulls-reported"
        self.poll()
        before = json.loads((self.state / "poll.json").read_text())
        self.assertIn("9", before["pulls"])
        self.assertEqual(before["submissions"], [])
        self.assertEqual(len(before["completed"]), 1)
        runs = self.runs()
        # A pull request opened or closed between two pages can leave an open
        # pull request out of one pass's list. It is pruned from the state.
        self.server.pulls = []
        self.server.etags["pulls"] = "pulls-shifted"
        self.poll()
        pruned = json.loads((self.state / "poll.json").read_text())
        self.assertNotIn("9", pruned["pulls"])
        self.assertEqual(len(pruned["completed"]), 1)
        # The next pass lists it again and reads it as new. The completed
        # record for the same commits keeps it from running a second time.
        self.server.pulls = listed
        self.server.etags["pulls"] = "pulls-back"
        again = self.poll()
        self.assertEqual(self.runs(), runs)
        self.assertEqual(again["submitted"], [])
        after = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(after["submissions"], [])
        self.assertEqual(len(after["completed"]), 1)
        self.assertIn("9", after["pulls"])

    def test_a_pass_that_did_not_list_pull_requests_or_branches_prunes_nothing(self):
        tip = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        self.poll()
        saved = json.loads((self.state / "poll.json").read_text())
        saved["pulls"]["3"] = {
            "head": "1" * 40,
            "base": "2" * 40,
            "merge": "3" * 40,
            "commits": "trusted",
        }
        saved["tips"]["refs/heads/gone"] = "4" * 40
        (self.state / "poll.json").write_text(canonical(saved))
        # Same validators: GitHub answers 304 for both lists, so nothing is listed.
        self.poll()
        after = json.loads((self.state / "poll.json").read_text())
        self.assertIn("3", after["pulls"])
        self.assertIn("refs/heads/gone", after["tips"])

    def test_a_pull_request_that_moved_to_a_new_head_mid_check_is_rechecked_at_the_new_head(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        tip, head1 = self._open_feature(9, mutate)
        head2 = self._advance_feature(9, "more-9.txt")
        self._publish_merge(9, tip, head2, "merge two")

        def moved(_number):
            self.server.pulls[0]["head"]["sha"] = head2

        self.server.on_pull_read = moved
        first, lines = self._poll_logged()
        self.assertIn({"reason": "pull_request_moved", "number": 9}, first["skipped"])
        self.assertEqual(first["warnings"], [])
        self.assertFalse(any(item.get("event_name") == "pull_request" for item in self.submits))
        self.assert_trust_posts(head1, [])
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertNotIn("9", saved.get("merge_mismatches", {}))
        self.assertNotIn("pulls", saved["etags"])
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["listed"], {"base": tip, "head": head1})
        self.assertEqual(lines[0]["current"], {"base": tip, "head": head2})
        self.assertEqual(lines[0]["outcome"], "moved")
        second, _lines = self._poll_logged()
        self.assertEqual(second["warnings"], [])
        pulls = [item for item in self.submits if item.get("event_name") == "pull_request"]
        self.assertEqual(len(pulls), 1)
        self.assertEqual(pulls[0]["event"]["pull_request"]["head"]["sha"], head2)
        self.assertEqual(self.runs(), 1)

    def test_a_base_that_moved_again_mid_check_is_rechecked_at_the_new_base(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        tip, head = self._open_feature(9, mutate)
        (self.seed / "second.txt").write_text("two\n")
        self._commit_all("second")
        _git(self.seed, "push", "origin", "main")
        second_base = self._tip()
        self._publish_merge(9, second_base, head, "merge on the second base")
        (self.seed / "third.txt").write_text("three\n")
        self._commit_all("third")
        _git(self.seed, "push", "origin", "main")
        third_base = self._tip()

        def moved(_number):
            self.server.pulls[0]["base"]["sha"] = third_base
            self._publish_merge(9, third_base, head, "merge on the third base")

        self.server.on_pull_read = moved
        first, lines = self._poll_logged()
        self.assertIn({"reason": "pull_request_moved", "number": 9}, first["skipped"])
        self.assertFalse(any(item.get("event_name") == "pull_request" for item in self.submits))
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertNotIn("9", saved.get("merge_mismatches", {}))
        self.assertEqual(lines[0]["listed"], {"base": tip, "head": head})
        self.assertEqual(lines[0]["current"], {"base": third_base, "head": head})
        second, _lines = self._poll_logged()
        self.assertEqual(second["warnings"], [])
        pulls = [item for item in self.submits if item.get("event_name") == "pull_request"]
        self.assertEqual(len(pulls), 1)
        self.assertEqual(pulls[0]["event"]["pull_request"]["base"]["sha"], third_base)
        self.assertEqual(self.runs(), 1)

    def test_a_merge_that_settles_during_the_recheck_is_used_in_the_same_pass(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        tip, head = self._open_feature(9, mutate)
        _git(self.seed, "checkout", "-q", "-b", "side", tip)
        (self.seed / "side.txt").write_text("side\n")
        self._commit_all("side")
        side = _git(self.seed, "rev-parse", "HEAD").stdout.strip()
        _git(self.seed, "checkout", "-q", "main")
        self._publish_merge(9, side, head, "stale merge")
        real = self._merge_commit(tip, head, "settled merge")

        def settle(_number):
            _git(self.seed, "push", "--force", "origin", f"{real}:refs/pull/9/merge")

        self.server.on_pull_read = settle
        result, lines = self._poll_logged()
        self.assertEqual(result["warnings"], [])
        self.assertNotIn(
            "merge_commit_mismatch", [item.get("reason") for item in result["skipped"]]
        )
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["outcome"], "unchanged")
        self.assertEqual(self.runs(), 1)

    def test_a_merge_that_never_settles_is_rechecked_a_bounded_number_of_times_then_counted(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        tip, head = self._open_feature(9, mutate)
        _git(self.seed, "checkout", "-q", "-b", "side", tip)
        (self.seed / "side.txt").write_text("side\n")
        self._commit_all("side")
        side = _git(self.seed, "rev-parse", "HEAD").stdout.strip()
        _git(self.seed, "checkout", "-q", "main")
        self._publish_merge(9, side, head, "stale merge")
        first, lines = self._poll_logged()
        self.assertEqual(len(self._pull_reads()), 3)
        self.assertEqual([line["attempt"] for line in lines], [1, 2, 3])
        self.assertEqual({line["limit"] for line in lines}, {3})
        self.assertEqual({line["outcome"] for line in lines}, {"unchanged"})
        self.assertEqual(lines[0]["merge_parents"][0], side)
        self.assertEqual(first["skipped"], [{"reason": "merge_commit_mismatch", "number": 9}])
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved["merge_mismatches"], {"9": {"head": head, "count": 1}})
        self.assert_trust_posts(head, [])
        self.assertEqual(self.runs(), 0)

    def test_a_workflow_change_by_an_untrusted_author_is_still_refused_after_the_head_moved(self):
        _tip, head1 = self._open_feature(9, self._workflow_edit, association="CONTRIBUTOR")
        head2 = self._advance_feature(9, "more-9.txt")
        _git(self.seed, "checkout", "-q", "main")
        self._publish_merge(9, _tip, head2, "merge two")
        for sha in (head1, head2):
            self.server.authors[sha] = "writer"
            self.server.committers[sha] = "writer"
        self.server.permissions = {"Mona": "read", "writer": "write"}

        def moved(_number):
            self.server.pulls[0]["head"]["sha"] = head2

        self.server.on_pull_read = moved
        first, _lines = self._poll_logged(allow_pr_workflow=["OWNER"])
        self.assertIn({"reason": "pull_request_moved", "number": 9}, first["skipped"])
        self.assertEqual(self.runs(), 0)
        second, _lines = self._poll_logged(allow_pr_workflow=["OWNER"])
        self.assertEqual(self.runs(), 0)
        self.assertFalse(any(item.get("event_name") == "pull_request" for item in self.submits))
        self.assertEqual(second["skipped"], [{"reason": "workflow_changed", "number": 9}])
        self.assertEqual(second["warnings"][0]["sha"], head2)
        self.assertIn("author cannot write to the repository", second["warnings"][0]["message"])

    def test_a_merge_ref_built_on_an_older_base_is_refused_with_an_actionable_message(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        tip, head = self._open_feature(9, mutate)
        self._publish_merge(9, tip, head, "merge on the old base")
        (self.seed / "later.txt").write_text("later\n")
        self._commit_all("later")
        _git(self.seed, "push", "origin", "main")
        newer = self._tip()
        self.assertNotEqual(newer, tip)
        self.server.pulls[0]["base"]["sha"] = newer
        message = "merge ref is behind the base; merge the base into the branch"
        for expected_count in (1, 2):
            result = self.poll()
            self.assertEqual(result["skipped"], [{"reason": "merge_commit_mismatch", "number": 9}])
            self.assertEqual(result["warnings"], [])
            self.assert_trust_posts(head, [])
            saved = json.loads((self.state / "poll.json").read_text())
            self.assertEqual(
                saved["merge_mismatches"], {"9": {"head": head, "count": expected_count}}
            )
        third = self.poll()
        self.assertEqual(
            third["warnings"],
            [
                {
                    "number": 9,
                    "sha": head,
                    "action": "refused",
                    "reason": "merge_commit_mismatch",
                    "message": message,
                }
            ],
        )
        self.assert_trust_posts(head, [("error", "refused: " + message)])
        self.assertFalse(any(item.get("event_name") == "pull_request" for item in self.submits))
        self.assertEqual(self.runs(), 0)

    def test_a_merge_ref_that_catches_up_with_the_base_passes_after_the_recheck(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        tip, head = self._open_feature(9, mutate)
        self._publish_merge(9, tip, head, "merge on the old base")
        (self.seed / "later.txt").write_text("later\n")
        self._commit_all("later")
        _git(self.seed, "push", "origin", "main")
        newer = self._tip()
        self.server.pulls[0]["base"]["sha"] = newer
        refreshed = self._merge_commit(newer, head, "merge on the new base")

        def refresh(_number):
            _git(self.seed, "push", "--force", "origin", f"{refreshed}:refs/pull/9/merge")

        self.server.on_pull_read = refresh
        result, lines = self._poll_logged()
        self.assertEqual(result["warnings"], [])
        self.assertEqual(len(lines), 1)
        self.assertEqual(self.runs(), 1)
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertNotIn("9", saved.get("merge_mismatches", {}))

    def test_a_merge_on_neither_base_is_refused_and_posts_an_error_status(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        _tip, head = self._open_feature(9, mutate)
        _git(self.seed, "checkout", "-q", "-b", "side", _tip)
        (self.seed / "side.txt").write_text("side\n")
        self._commit_all("side")
        side = _git(self.seed, "rev-parse", "HEAD").stdout.strip()
        merge = self._merge_commit(side, head, "merge side")
        _git(self.seed, "push", "--force", "origin", f"{merge}:refs/pull/9/merge")
        for expected_count in (1, 2):
            result = self.poll()
            self.assertEqual(result["skipped"], [{"reason": "merge_commit_mismatch", "number": 9}])
            self.assertEqual(result["warnings"], [])
            self.assertFalse(any(item.get("event_name") == "pull_request" for item in self.submits))
            self.assertEqual(self.runs(), 0)
            self.assert_trust_posts(head, [])
            saved = json.loads((self.state / "poll.json").read_text())
            self.assertNotIn("pulls", saved["etags"])
            self.assertEqual(saved.get("workflow_refusals", []), [])
            self.assertEqual(
                saved["merge_mismatches"], {"9": {"head": head, "count": expected_count}}
            )
        third = self.poll()
        self.assertEqual(third["skipped"], [{"reason": "merge_commit_mismatch", "number": 9}])
        self.assertEqual(
            third["warnings"],
            [
                {
                    "number": 9,
                    "sha": head,
                    "action": "refused",
                    "reason": "merge_commit_mismatch",
                    "message": "fetched merge commit does not match the listed head",
                }
            ],
        )
        self.assertFalse(any(item.get("event_name") == "pull_request" for item in self.submits))
        self.assertEqual(self.runs(), 0)
        self.assert_trust_posts(
            head,
            [("error", "refused: fetched merge commit does not match the listed head")],
        )
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(
            saved["workflow_refusals"],
            [{"number": 9, "head_sha": head, "reason": "merge_commit_mismatch"}],
        )
        self.assertEqual(saved["merge_mismatches"], {"9": {"head": head, "count": 3}})
        fourth = self.poll()
        self.assertEqual(fourth["warnings"], [])
        self.assert_trust_posts(
            head,
            [("error", "refused: fetched merge commit does not match the listed head")],
        )

    def test_a_transient_stale_merge_ref_retries_and_runs_without_posting_error(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        tip, head = self._open_feature(9, mutate)
        _git(self.seed, "checkout", "-q", "-b", "side", tip)
        (self.seed / "side.txt").write_text("side\n")
        self._commit_all("side")
        side = _git(self.seed, "rev-parse", "HEAD").stdout.strip()
        stale = self._merge_commit(side, head, "stale merge")
        _git(self.seed, "push", "--force", "origin", f"{stale}:refs/pull/9/merge")
        first = self.poll()
        self.assertEqual(first["skipped"], [{"reason": "merge_commit_mismatch", "number": 9}])
        self.assertEqual(self.runs(), 0)
        self.assert_trust_posts(head, [])
        # Even if the saved pulls validator already matches GitHub's ETag, a
        # retryable mismatch still refetches the pull list and merge ref.
        path = self.state / "poll.json"
        saved = json.loads(path.read_text())
        saved["etags"]["pulls"] = self.server.etags["pulls"]
        saved["etags"]["pulls_paged"] = False
        path.write_text(json.dumps(saved))
        good = self._merge_commit(tip, head, "merge listed base")
        _git(self.seed, "push", "--force", "origin", f"{good}:refs/pull/9/merge")
        second = self.poll()
        self.assertNotIn(
            "merge_commit_mismatch", [item.get("reason") for item in second["skipped"]]
        )
        self.assertEqual(self.runs(), 1)
        trust = [
            json.loads(item["body"])
            for item in self.posts()
            if json.loads(item["body"]).get("context") == "rookrunner/trust"
        ]
        self.assertEqual(trust, [])
        after = json.loads(path.read_text())
        self.assertEqual(after.get("merge_mismatches", {}), {})
        self.assertEqual(after.get("workflow_refusals", []), [])

    def test_a_new_push_resets_the_merge_mismatch_retry_count(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("first\n")

        tip, first_head = self._open_feature(9, mutate)
        _git(self.seed, "checkout", "-q", "-b", "side", tip)
        (self.seed / "side.txt").write_text("side\n")
        self._commit_all("side")
        side = _git(self.seed, "rev-parse", "HEAD").stdout.strip()
        stale = self._merge_commit(side, first_head, "stale merge")
        _git(self.seed, "push", "--force", "origin", f"{stale}:refs/pull/9/merge")
        self.poll()
        self.poll()
        self.assert_trust_posts(first_head, [])
        _git(self.seed, "checkout", "-q", "feature-9")
        (self.seed / "feature-9.txt").write_text("second\n")
        self._commit_all("second feature commit")
        second_head = _git(self.seed, "rev-parse", "HEAD").stdout.strip()
        self.server.pulls[0]["head"]["sha"] = second_head
        self.server.etags["pulls"] = "pulls-2"
        third = self.poll()
        self.assertEqual(third["skipped"], [{"reason": "merge_commit_mismatch", "number": 9}])
        self.assert_trust_posts(second_head, [])
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved["merge_mismatches"], {"9": {"head": second_head, "count": 1}})
        self.assertEqual(saved.get("workflow_refusals", []), [])
        good = self._merge_commit(tip, second_head, "merge second head")
        _git(self.seed, "push", "--force", "origin", f"{good}:refs/pull/9/merge")
        fourth = self.poll()
        self.assertNotIn(
            "merge_commit_mismatch", [item.get("reason") for item in fourth["skipped"]]
        )
        self.assertEqual(self.runs(), 1)
        trust = [
            json.loads(item["body"])
            for item in self.posts()
            if json.loads(item["body"]).get("context") == "rookrunner/trust"
        ]
        self.assertEqual(trust, [])

    def test_closing_a_pull_request_prunes_its_merge_mismatch_count(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        tip, head = self._open_feature(9, mutate)
        _git(self.seed, "checkout", "-q", "-b", "side", tip)
        (self.seed / "side.txt").write_text("side\n")
        self._commit_all("side")
        side = _git(self.seed, "rev-parse", "HEAD").stdout.strip()
        stale = self._merge_commit(side, head, "stale merge")
        _git(self.seed, "push", "--force", "origin", f"{stale}:refs/pull/9/merge")
        self.poll()
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved["merge_mismatches"], {"9": {"head": head, "count": 1}})
        self.server.pulls = []
        self.server.etags["pulls"] = "pulls-closed"
        self.poll()
        after = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(after.get("merge_mismatches", {}), {})
        self.assertEqual(after["etags"]["pulls"], "pulls-closed")

    def test_a_merge_mismatch_error_clears_once_the_merge_ref_matches_the_head(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        tip, head = self._open_feature(9, mutate)
        _git(self.seed, "checkout", "-q", "-b", "side", tip)
        (self.seed / "side.txt").write_text("side\n")
        self._commit_all("side")
        side = _git(self.seed, "rev-parse", "HEAD").stdout.strip()
        stale = self._merge_commit(side, head, "stale merge")
        _git(self.seed, "push", "--force", "origin", f"{stale}:refs/pull/9/merge")
        for _ in range(3):
            failed = self.poll()
            self.assertEqual(failed["skipped"], [{"reason": "merge_commit_mismatch", "number": 9}])
        good = self._merge_commit(tip, head, "merge listed base")
        _git(self.seed, "push", "--force", "origin", f"{good}:refs/pull/9/merge")
        settled = self.poll()
        self.assertNotIn(
            "merge_commit_mismatch", [item.get("reason") for item in settled["skipped"]]
        )
        self.assertEqual(self.runs(), 1)
        trust = [
            json.loads(item["body"])
            for item in self.posts()
            if json.loads(item["body"]).get("context") == "rookrunner/trust"
        ]
        self.assertEqual(
            trust,
            [
                {
                    "context": "rookrunner/trust",
                    "state": "error",
                    "description": "refused: fetched merge commit does not match the listed head",
                },
                {
                    "context": "rookrunner/trust",
                    "state": "success",
                    "description": "allowed to run",
                },
            ],
        )
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved["trust_statuses"]["9"]["state"], "success")
        self.assertEqual(saved.get("workflow_refusals", []), [])
        self.assertEqual(saved.get("merge_mismatches", {}), {})

    def test_a_head_that_already_ran_clears_a_mismatch_error_left_on_it(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        _tip, head = self._open_feature(9, mutate)
        self.poll()
        self.assertEqual(self.runs(), 1)
        path = self.state / "poll.json"
        saved = json.loads(path.read_text())
        saved["trust_statuses"] = {
            "9": {
                "head": head,
                "state": "error",
                "description": "refused: fetched merge commit does not match the listed head",
            }
        }
        saved["workflow_refusals"] = [
            {"number": 9, "head_sha": head, "reason": "merge_commit_mismatch"}
        ]
        saved["etags"] = {}
        path.write_text(json.dumps(saved))
        before = len(self.posts())
        self.poll()
        trust = [
            json.loads(item["body"])
            for item in self.posts()[before:]
            if json.loads(item["body"]).get("context") == "rookrunner/trust"
        ]
        self.assertEqual(
            trust,
            [{"context": "rookrunner/trust", "state": "success", "description": "allowed to run"}],
        )
        after = json.loads(path.read_text())
        self.assertEqual(after["trust_statuses"]["9"]["state"], "success")
        self.assertEqual(after["workflow_refusals"], [])

    def test_a_fork_by_a_non_collaborator_is_still_refused_before_any_fetch(self):
        tip = self._tip()
        head = "ab" * 20
        self.server.pulls = [
            {
                "number": 9,
                "user": {"login": "Mona"},
                "author_association": "CONTRIBUTOR",
                "head": {
                    "sha": head,
                    "ref": "feature",
                    "repo": {"id": 77, "full_name": "mona/demo"},
                },
                "base": {
                    "sha": tip,
                    "ref": "main",
                    "repo": {"id": 5150, "full_name": "acme/demo"},
                },
            }
        ]
        result = self.poll()
        self.assertEqual(self.runs(), 0)
        self.assertEqual(self.posts(), [])
        self.assertEqual(result["skipped"], [{"reason": "fork", "number": 9}])
        self.assertEqual(
            self._messages(result),
            ["untrusted code refused: head repository is not the owner repository"],
        )

    def test_a_different_head_repository_names_that_reason(self):
        head = "ef" * 20
        self.server.pulls = [
            {
                "number": 5,
                "head": {
                    "sha": head,
                    "ref": "feature",
                    "repo": {"id": 9, "full_name": "acme/demo"},
                },
                "base": {
                    "sha": "12" * 20,
                    "ref": "main",
                    "repo": {"id": 5150, "full_name": "acme/demo"},
                },
            }
        ]
        result = self.poll()
        self.assertEqual(self.runs(), 0)
        self.assertEqual(result["skipped"], [{"reason": "fork", "number": 5}])
        self.assertEqual(
            result["warnings"][0]["message"],
            "untrusted code refused: head repository is not the owner repository",
        )

    def test_a_missing_head_repository_names_the_fork(self):
        head = "ab" * 20
        self.server.pulls = [
            {
                "number": 4,
                "head": {"sha": head, "ref": "feature", "repo": None},
                "base": {"sha": "cd" * 20, "ref": "main", "repo": {"id": 5150}},
            }
        ]
        result = self.poll()
        self.assertEqual(self.runs(), 0)
        self.assertEqual(
            result["warnings"][0]["message"],
            "untrusted code refused: pull request is from a fork",
        )
        self.assertEqual(result["warnings"][0]["sha"], head)

    def test_a_collaborator_association_still_runs_without_an_override(self):
        tip, head = self._merged_head(9)
        self.server.pulls = [
            {
                "number": 9,
                "user": {"login": "Mona"},
                "author_association": "COLLABORATOR",
                "head": {
                    "sha": head,
                    "ref": "feature-9",
                    "repo": {"id": 5150, "full_name": "acme/demo"},
                },
                "base": {
                    "sha": tip,
                    "ref": "main",
                    "repo": {"id": 5150, "full_name": "acme/demo"},
                },
            }
        ]
        self.server.etags["pulls"] = "pulls-2"
        result = self.poll()
        self.assertEqual(self.runs(), 1)
        self.assertEqual(result["warnings"], [])
        record = self.worker.get(result["submitted"][0]["run_id"])
        self.assertNotIn("untrusted_override", record)

    def _replace_merge_with_workflow_edit(self, number):
        name = f"feature-{number}"
        _git(self.seed, "checkout", name)
        (self.seed / ".github/workflows/check.yml").write_text(WORKFLOW + "# raced\n")
        _git(self.seed, "add", "-A")
        _git(
            self.seed,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            "race",
        )
        _git(self.seed, "checkout", "main")
        _git(
            self.seed,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "merge",
            "--no-ff",
            name,
            "-m",
            "merge",
        )
        _git(self.seed, "push", "origin", f"HEAD:refs/pull/{number}/merge")

    def test_a_merge_ref_moved_after_the_listing_is_not_checked_out(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("safe\n")

        _tip, head = self._open_feature(9, mutate)
        moved = False
        original = poll_module._fetch_sha

        def fetch(clone, ref):
            nonlocal moved
            if ref == "refs/pull/9/merge" and not moved:
                moved = True
                self._replace_merge_with_workflow_edit(9)
            return original(clone, ref)

        poll_module._fetch_sha = fetch
        try:
            result = self.poll()
        finally:
            poll_module._fetch_sha = original
        self.assertTrue(moved)
        self.assertFalse(any(item.get("event_name") == "pull_request" for item in self.submits))
        self.assertEqual(self.runs(), 0)
        self.assertNotIn("# raced", (self.clone / ".github/workflows/check.yml").read_text())
        self.assertEqual(result["skipped"], [{"reason": "merge_commit_mismatch", "number": 9}])
        self.assertEqual(result["warnings"], [])
        self.assert_trust_posts(head, [])
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertNotIn("pulls", saved["etags"])
        self.assertEqual(saved.get("workflow_refusals", []), [])
        self.assertEqual(saved["merge_mismatches"], {"9": {"head": head, "count": 1}})
        new_base = _git(self.seed, "rev-parse", "HEAD^1").stdout.strip()
        new_head = _git(self.seed, "rev-parse", "HEAD^2").stdout.strip()
        self.server.pulls[0]["base"]["sha"] = new_base
        self.server.pulls[0]["head"]["sha"] = new_head
        self.server.etags["pulls"] = "pulls-3"
        caught = self.poll()
        self.assertEqual(self.runs(), 0)
        self.assertFalse(any(item.get("event_name") == "pull_request" for item in self.submits))
        self.assertNotIn("# raced", (self.clone / ".github/workflows/check.yml").read_text())
        self.assertEqual(caught["skipped"], [{"reason": "workflow_changed", "number": 9}])
        self.assertEqual(caught["warnings"][0]["sha"], new_head)
        self.assertEqual(caught["warnings"][0]["reason"], "workflow_changed")
        self.assertIn(".github/workflows/check.yml", caught["warnings"][0]["message"])
        after = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(after.get("merge_mismatches", {}), {})

    def test_a_collaborator_workflow_edit_is_refused_until_that_association_is_named(self):
        def mutate(seed):
            path = seed / ".github/workflows/check.yml"
            path.write_text(WORKFLOW + "# edited\n")

        _tip, head = self._open_feature(9, mutate)
        refused = self.poll()
        self._assert_workflow_refused(
            refused,
            head,
            "pull request changes a workflow file: .github/workflows/check.yml",
        )
        self.assertNotIn("# edited", (self.clone / ".github/workflows/check.yml").read_text())
        again = self.poll()
        self.assertEqual(again["warnings"], [])
        self.assertEqual(again["skipped"], [])
        self.assertEqual(self.runs(), 0)
        allowed = self.poll(allow_pr_workflow=["COLLABORATOR"])
        self.assertEqual(self.runs(), 1)
        self.assertEqual(allowed["submitted"][0]["event"], "pull_request")
        record = self.worker.get(allowed["submitted"][0]["run_id"])
        self.assertIs(record["untrusted_override"], True)
        self.assertEqual(
            record["untrusted_reason"], "pull request workflow change allowed for COLLABORATOR"
        )
        self.assertEqual(
            allowed["warnings"],
            [
                {
                    "number": 9,
                    "sha": head,
                    "action": "allowed",
                    "reason": "workflow_changed",
                    "message": (
                        "pull request workflow change allowed for COLLABORATOR: "
                        ".github/workflows/check.yml"
                    ),
                }
            ],
        )
        self.assertIn("# edited", (self.clone / ".github/workflows/check.yml").read_text())
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertNotIn("allow_pr_workflow", saved)
        self.server.etags["pulls"] = "pulls-3"
        repeat = self.poll()
        self.assertEqual(self.runs(), 1)
        self.assertEqual(repeat["warnings"], [])

    def test_an_exact_head_override_runs_that_head_and_records_the_owner_reason(self):
        # The agents App shows as CONTRIBUTOR and cannot pass by association.
        _tip, head = self._open_feature(9, self._workflow_edit, association="CONTRIBUTOR")
        refused = self.poll()
        self._assert_workflow_refused(
            refused, head, "pull request changes a workflow file: .github/workflows/check.yml"
        )
        allowed = self.poll(allow_pr_workflow_sha=[head])
        self.assertEqual(self.runs(), 1)
        self.assertEqual(allowed["submitted"][0]["event"], "pull_request")
        record = self.worker.get(allowed["submitted"][0]["run_id"])
        self.assertIs(record["untrusted_override"], True)
        self.assertEqual(
            record["untrusted_reason"],
            "pull request workflow change allowed by owner for this head SHA",
        )
        self.assertEqual(
            allowed["warnings"],
            [
                {
                    "number": 9,
                    "sha": head,
                    "action": "allowed",
                    "reason": "workflow_changed",
                    "message": (
                        "pull request workflow change allowed by owner for this head SHA: "
                        ".github/workflows/check.yml"
                    ),
                }
            ],
        )
        self.assertIn("# edited", (self.clone / ".github/workflows/check.yml").read_text())

    def test_an_override_for_another_sha_does_not_admit_the_workflow_edit(self):
        _tip, head = self._open_feature(9, self._workflow_edit, association="CONTRIBUTOR")
        other = "0" * 40
        self.assertNotEqual(other, head)
        refused = self.poll(allow_pr_workflow_sha=[other])
        self._assert_workflow_refused(
            refused, head, "pull request changes a workflow file: .github/workflows/check.yml"
        )
        self.assertEqual(self.runs(), 0)
        self.assertNotIn("# edited", (self.clone / ".github/workflows/check.yml").read_text())

    def test_the_sha_override_does_not_widen_associations(self):
        _tip, head = self._open_feature(9, self._workflow_edit, association="CONTRIBUTOR")
        self.server.permissions = {"Mona": "read"}
        self.poll(allow_pr_workflow=["OWNER", "MEMBER", "COLLABORATOR"])
        self.assertFalse(any(item.get("event_name") == "pull_request" for item in self.submits))
        self.assertEqual(self.runs(), 0)
        self.assertNotIn("# edited", (self.clone / ".github/workflows/check.yml").read_text())

    AUTHOR_APP = 777
    REVIEWER_APP = 888

    def _app_pull(self, number=9, **user):
        """Open a workflow-editing pull request authored by the agents App."""

        _tip, head = self._open_feature(number, self._workflow_edit, association="NONE")
        self.server.pulls[0]["user"] = {
            "login": "agents[bot]",
            "id": self.AUTHOR_APP,
            "type": "Bot",
            **user,
        }
        return head

    def _review(self, head, state="APPROVED", user_id=None, login="reviewers[bot]", kind="Bot"):
        return {
            "state": state,
            "commit_id": head,
            "user": {
                "login": login,
                "id": self.REVIEWER_APP if user_id is None else user_id,
                "type": kind,
            },
        }

    def _poll_app(self, **extra):
        return self.poll(
            workflow_app_author_id=self.AUTHOR_APP,
            workflow_app_reviewer_id=self.REVIEWER_APP,
            **extra,
        )

    def _review_requests(self):
        return [item["path"] for item in self.server.requests if "/reviews" in item["path"]]

    def _edit_applied(self):
        return "# edited" in (self.clone / ".github/workflows/check.yml").read_text()

    def test_an_app_workflow_edit_runs_on_a_sandboxed_worker_without_a_review(self):
        head = self._app_pull()
        result = self._poll_app()
        self.assertEqual(self.runs(), 1)
        record = self.worker.get(result["submitted"][0]["run_id"])
        self.assertIs(record["untrusted_override"], True)
        self.assertEqual(
            record["untrusted_reason"],
            "pull request workflow change allowed for the configured App on a sandboxed worker",
        )
        self.assertEqual(
            result["warnings"],
            [
                {
                    "number": 9,
                    "sha": head,
                    "action": "allowed",
                    "reason": "workflow_changed",
                    "message": (
                        "pull request workflow change allowed for the configured App on a "
                        "sandboxed worker: .github/workflows/check.yml"
                    ),
                }
            ],
        )
        self.assertEqual(self._review_requests(), [])
        self.assertTrue(self._edit_applied())

    def _assert_review_warning(self, head, wording, result=None):
        if result is None:
            result = self._poll_app()
        self.assertEqual(self.runs(), 1)
        self.assertTrue(self._edit_applied())
        record = self.worker.get(result["submitted"][0]["run_id"])
        self.assertIs(record["untrusted_override"], True)
        self.assertIn(wording, record["untrusted_reason"])
        warning = next(w for w in result["warnings"] if w["reason"] == "workflow_changed")
        self.assertEqual(warning["action"], "allowed")
        self.assertEqual(warning["sha"], head)
        self.assertIn(wording, warning["message"])
        self.assertIn(".github/workflows/check.yml", warning["message"])
        trust = [
            json.loads(item["body"])
            for item in self.posts()
            if json.loads(item["body"])["context"] == "rookrunner/trust"
        ]
        self.assertEqual([post["state"] for post in trust], ["success"])
        self.assertIn(wording, trust[0]["description"])

    def test_privileged_app_workflow_warns_and_submits_once_before_review(self):
        head = self._app_pull()
        self.worker.network = "bridge"
        self._assert_review_warning(head, "no exact-head approval by the reviewers App")
        self.server.reviews[9] = [self._review(head)]
        self._poll_app()
        self.assertEqual(self.runs(), 1)

    def test_prior_workflow_refusal_is_cleared_without_a_new_push(self):
        self._app_pull()
        self.worker.network = "bridge"
        self.poll()
        self.assertEqual(self.runs(), 0)
        self._poll_app()
        self.assertEqual(self.runs(), 1)
        trust = [
            json.loads(item["body"])["state"]
            for item in self.posts()
            if json.loads(item["body"])["context"] == "rookrunner/trust"
        ]
        self.assertEqual(trust, ["failure", "success"])

    def test_unusable_review_data_warns_without_blocking_the_app(self):
        head = self._app_pull()
        self.worker.network = "bridge"
        self.server.reviews[9] = ["invalid"]
        self._assert_review_warning(head, "could not read the reviewers App verdict")

    def test_approved_app_workflow_records_the_exact_head_approval(self):
        head = self._app_pull()
        self.worker.network = "bridge"
        self.server.reviews[9] = [self._review(head)]
        self._assert_approved_workflow()

    def _assert_approved_workflow(self):
        result = self._poll_app()
        record = self.worker.get(result["submitted"][0]["run_id"])
        self.assertEqual(
            record["untrusted_reason"],
            "pull request workflow change allowed after the reviewers App approved this head SHA",
        )
        self.assertTrue(record["untrusted_override"])

    def test_an_approval_of_an_older_head_warns_on_the_new_head(self):
        head = self._app_pull()
        self.worker.network = "bridge"
        self.server.reviews[9] = [self._review("1" * 40)]
        self._assert_review_warning(head, "no exact-head approval by the reviewers App")

    def test_changes_requested_after_an_approval_at_the_head_warns(self):
        head = self._app_pull()
        self.worker.network = "bridge"
        self.server.reviews[9] = [self._review(head), self._review(head, "CHANGES_REQUESTED")]
        self._assert_review_warning(head, "the reviewers App requested changes at this head")

    def test_changes_requested_on_a_late_page_of_reviews_warns(self):
        head = self._app_pull()
        self.worker.network = "bridge"
        noise = [self._review(head, "COMMENTED") for _ in range(1000)]
        self.server.reviews[9] = [
            self._review(head),
            *noise,
            self._review(head, "CHANGES_REQUESTED"),
        ]
        self._assert_review_warning(head, "the reviewers App requested changes at this head")
        pages = [path for path in self._review_requests() if "page=11" in path]
        self.assertEqual(len(pages), 1)

    def test_an_approval_on_a_late_page_of_reviews_runs_the_head(self):
        head = self._app_pull()
        self.worker.network = "bridge"
        noise = [self._review(head, "COMMENTED") for _ in range(1000)]
        self.server.reviews[9] = [*noise, self._review(head)]
        self._assert_approved_workflow()

    def test_more_reviews_than_the_page_limit_are_not_read_as_an_approval(self):
        head = self._app_pull()
        self.worker.network = "bridge"
        self.server.reviews[9] = [self._review(head)] + [
            self._review(head, "COMMENTED") for _ in range(100 * 100)
        ]
        self._assert_review_warning(head, "the pull request has more reviews than can be read")

    def test_an_approval_after_changes_requested_runs_the_head(self):
        head = self._app_pull()
        self.worker.network = "bridge"
        self.server.reviews[9] = [self._review(head, "CHANGES_REQUESTED"), self._review(head)]
        self._assert_approved_workflow()

    def test_a_dismissed_or_comment_review_does_not_approve(self):
        head = self._app_pull()
        self.worker.network = "bridge"
        self.server.reviews[9] = [self._review(head, "DISMISSED"), self._review(head, "COMMENTED")]
        self._assert_review_warning(head, "no exact-head approval by the reviewers App")

    def test_an_approval_from_the_author_app_does_not_count(self):
        head = self._app_pull()
        self.worker.network = "bridge"
        self.server.reviews[9] = [self._review(head, user_id=self.AUTHOR_APP)]
        self._assert_review_warning(head, "no exact-head approval by the reviewers App")

    def test_author_configured_as_reviewer_still_warns(self):
        head = self._app_pull()
        self.worker.network = "bridge"
        self.server.reviews[9] = [self._review(head, user_id=self.AUTHOR_APP)]
        result = self.poll(
            workflow_app_author_id=self.AUTHOR_APP, workflow_app_reviewer_id=self.AUTHOR_APP
        )
        self._assert_review_warning(head, "no exact-head approval by the reviewers App", result)

    def test_a_reviewer_that_copies_the_reviewers_login_is_not_the_reviewers_app(self):
        head = self._app_pull()
        self.worker.network = "bridge"
        self.server.reviews[9] = [
            self._review(head, user_id=4242),
            self._review(head, kind="User"),
        ]
        self._assert_review_warning(head, "no exact-head approval by the reviewers App")

    def test_a_privileged_worker_without_a_configured_reviewers_app_warns(self):
        head = self._app_pull()
        self.worker.network = "bridge"
        self.server.reviews[9] = [self._review(head)]
        result = self.poll(workflow_app_author_id=self.AUTHOR_APP)
        self._assert_review_warning(head, "no reviewers App is configured", result)

    def test_an_unknown_worker_privilege_is_treated_as_privileged(self):
        head = self._app_pull()
        calls = []

        def caller(method, params):
            result = self.caller(method, params)
            if method == "worker.describe":
                calls.append(method)
                result = {key: value for key, value in result.items() if key != "privileges"}
            return result

        result = poll_once(
            repository="acme/demo",
            clone=self.clone,
            jobs=[JOB],
            image=IMAGE,
            credential_file=self.credential,
            api_base=self.base,
            state=self.state,
            caller=caller,
            workflow_app_author_id=self.AUTHOR_APP,
            workflow_app_reviewer_id=self.REVIEWER_APP,
        )
        self.assertTrue(calls)
        self._assert_review_warning(head, "no exact-head approval by the reviewers App", result)

    def test_every_privilege_the_worker_holds_makes_it_privileged(self):
        for name, value in (
            ("passwordless_sudo", True),
            ("job_privileges", True),
            ("network", "bridge"),
        ):
            with self.subTest(name):
                held = getattr(self.worker, name)
                setattr(self.worker, name, value)
                try:
                    self.assertNotEqual(self.caller("worker.describe", {})["privileges"], [])
                finally:
                    setattr(self.worker, name, held)
        self.assertEqual(self.caller("worker.describe", {})["privileges"], [])

    def _assert_author_refused(self, **user):
        head = self._app_pull(**user)
        refused = self._poll_app()
        self._assert_workflow_refused(
            refused, head, "pull request changes a workflow file: .github/workflows/check.yml"
        )
        self.assertEqual(self._review_requests(), [])

    def test_a_workflow_edit_from_another_app_stays_refused_on_a_sandbox(self):
        self._assert_author_refused(id=9001)

    def test_a_person_with_the_apps_id_and_a_copied_login_stays_refused(self):
        self._assert_author_refused(type="User")

    def test_the_app_path_is_off_without_a_configured_author_id(self):
        head = self._app_pull()
        refused = self.poll(workflow_app_reviewer_id=self.REVIEWER_APP)
        self._assert_workflow_refused(
            refused,
            head,
            "pull request changes a workflow file: .github/workflows/check.yml",
        )

    def test_an_app_pull_request_from_a_fork_never_runs(self):
        self._app_pull()
        self.server.pulls[0]["head"]["repo"] = {"id": 6000, "full_name": "fork/demo"}
        self._poll_app()
        self.assertEqual(self.runs(), 0)
        self.assertFalse(self._edit_applied())

    def test_an_app_workflow_edit_does_not_skip_the_commit_identity_check(self):
        head = self._app_pull()
        self.server.authors[head] = "outsider"
        self.server.permissions = {"outsider": "read"}
        self._poll_app()
        self.assertEqual(self.runs(), 0)
        self.assertFalse(self._edit_applied())

    def test_the_poll_command_hands_the_app_ids_to_the_pass(self):
        from execution_core.cli import _run_poll

        self._app_pull()
        args = SimpleNamespace(
            repository="acme/demo",
            clone=self.clone,
            job=[JOB],
            image=IMAGE,
            credential_file=self.credential,
            app_key=None,
            api_base=self.base,
            state=self.state,
            workflow_app_author_id=self.AUTHOR_APP,
            workflow_app_reviewer_id=self.REVIEWER_APP,
        )
        _run_poll(args, self.caller, None, None)
        self.assertEqual(self.runs(), 1)

    def test_the_app_ids_must_be_positive_integers(self):
        for value in (0, -1, True, "777", 1.5):
            for name in ("workflow_app_author_id", "workflow_app_reviewer_id"):
                with self.subTest(name=name, value=value), self.assertRaises(PollError) as caught:
                    self.poll(**{name: value})
                self.assertEqual(caught.exception.kind, "INVALID_PARAMS")

    def test_allow_pr_workflow_sha_rejects_values_that_are_not_commit_shas(self):
        for value in ("main", "6192c3b", "A" * 40, ""):
            with self.assertRaises(PollError) as caught:
                self.poll(allow_pr_workflow_sha=[value])
            self.assertEqual(caught.exception.kind, "INVALID_PARAMS")
            self.assertEqual(str(caught.exception), "allow-pr-workflow-sha must be a commit SHA")
        with self.assertRaises(PollError) as caught:
            self.poll(allow_pr_workflow_sha="0" * 40)
        self.assertEqual(
            str(caught.exception), "allow-pr-workflow-sha must be a list of commit SHAs"
        )

    def _workflow_edit(self, seed):
        (seed / ".github/workflows/check.yml").write_text(WORKFLOW + "# edited\n")

    def _permission_requests(self):
        return [
            item["path"]
            for item in self.server.requests
            if item["method"] == "GET"
            and item["path"].endswith("/permission")
            and "/collaborators/Mona/" in item["path"]
        ]

    def test_a_contributor_with_write_permission_runs_a_workflow_edit_under_the_flag(self):
        # GitHub reports an owner or member to an app as CONTRIBUTOR.
        _tip, head = self._open_feature(9, self._workflow_edit, association="CONTRIBUTOR")
        self.server.permissions = {"Mona": "write"}
        refused = self.poll()
        message = "pull request changes a workflow file: .github/workflows/check.yml"
        self._assert_workflow_refused(refused, head, message)
        self.assertNotIn("# edited", (self.clone / ".github/workflows/check.yml").read_text())
        allowed = self.poll(allow_pr_workflow=["OWNER"])
        self.assertEqual(self.runs(), 1)
        self.assertEqual(allowed["submitted"][0]["event"], "pull_request")
        record = self.worker.get(allowed["submitted"][0]["run_id"])
        self.assertIs(record["untrusted_override"], True)
        self.assertEqual(
            record["untrusted_reason"],
            "pull request workflow change allowed for write permission",
        )
        self.assertEqual(
            [item["message"] for item in allowed["warnings"]],
            [
                "pull request workflow change allowed for write permission: "
                ".github/workflows/check.yml"
            ],
        )
        trust = [
            json.loads(item["body"])
            for item in self.posts()
            if json.loads(item["body"])["context"] == "rookrunner/trust"
        ]
        self.assertEqual(
            trust,
            [
                {
                    "context": "rookrunner/trust",
                    "state": "failure",
                    "description": "refused: " + message,
                },
                {
                    "context": "rookrunner/trust",
                    "state": "success",
                    "description": "allowed to run",
                },
            ],
        )
        self.assertIn("# edited", (self.clone / ".github/workflows/check.yml").read_text())

    def test_a_contributor_without_write_permission_is_refused_and_asked_again_next_pass(self):
        _tip, head = self._open_feature(9, self._workflow_edit, association="CONTRIBUTOR")
        # The commits are by a writer; only the pull request author is a reader.
        self.server.authors[head] = "writer"
        self.server.committers[head] = "writer"
        self.server.permissions = {"Mona": "read", "writer": "write"}
        message = (
            "pull request changes a workflow file: .github/workflows/check.yml; "
            "author cannot write to the repository"
        )
        first = self.poll(allow_pr_workflow=["OWNER"])
        self.assertEqual(self.runs(), 0)
        self.assertEqual(first["skipped"], [{"reason": "workflow_changed", "number": 9}])
        self.assertEqual([item["message"] for item in first["warnings"]], [message])
        self.assert_trust_posts(head, [("failure", "refused: " + message)])
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved.get("workflow_refusals", []), [])
        self.assertNotIn("pulls", saved["etags"])
        asked = len(self._permission_requests())
        second = self.poll(allow_pr_workflow=["OWNER"])
        self.assertEqual(self.runs(), 0)
        self.assertEqual([item["message"] for item in second["warnings"]], [message])
        self.assertGreater(len(self._permission_requests()), asked)
        # The same refusal is not posted twice.
        self.assert_trust_posts(head, [("failure", "refused: " + message)])
        # Granting write on the same head runs it without a new commit.
        self.server.permissions = {"Mona": "write", "writer": "write"}
        third = self.poll(allow_pr_workflow=["OWNER"])
        self.assertEqual(self.runs(), 1)
        self.assertEqual(third["submitted"][0]["event"], "pull_request")

    def test_an_unreadable_author_permission_refuses_a_workflow_edit(self):
        _tip, head = self._open_feature(9, self._workflow_edit, association="CONTRIBUTOR")
        self.server.authors[head] = "writer"
        self.server.committers[head] = "writer"
        self.server.permissions = {"Mona": 404, "writer": "write"}
        result = self.poll(allow_pr_workflow=["MEMBER"])
        self.assertEqual(self.runs(), 0)
        self.assertEqual(result["skipped"], [{"reason": "workflow_changed", "number": 9}])
        self.assertEqual(
            [item["message"] for item in result["warnings"]],
            [
                "pull request changes a workflow file: .github/workflows/check.yml; "
                "author permission is not readable"
            ],
        )

    def test_a_contributor_workflow_edit_is_refused_without_the_flag_and_asks_nothing(self):
        _tip, head = self._open_feature(9, self._workflow_edit, association="CONTRIBUTOR")
        self.server.permissions = {"Mona": "admin"}
        result = self.poll()
        self._assert_workflow_refused(
            result, head, "pull request changes a workflow file: .github/workflows/check.yml"
        )

    def test_a_fork_workflow_edit_is_never_allowed_by_permission(self):
        _tip, head = self._open_feature(9, self._workflow_edit, association="CONTRIBUTOR")
        self.server.pulls[0]["head"]["repo"] = {"id": 77, "full_name": "mona/demo"}
        self.server.permissions = {"Mona": "admin"}
        result = self.poll(allow_pr_workflow=["OWNER"], allow_untrusted=[head])
        self.assertEqual(self.runs(), 0)
        self.assertFalse(any(item.get("event_name") == "pull_request" for item in self.submits))
        self.assertIn({"reason": "workflow_changed", "number": 9}, result["skipped"])
        self.assertIn(
            "pull request changes a workflow file: .github/workflows/check.yml",
            [item["message"] for item in result["warnings"]],
        )
        self.assertNotIn("# edited", (self.clone / ".github/workflows/check.yml").read_text())

    def test_another_workflow_file_and_a_yaml_suffix_are_refused(self):
        def mutate(seed):
            for name in ("other.yml", "other.yaml"):
                path = seed / ".github/workflows" / name
                path.write_text("name: other\n")

        _tip, head = self._open_feature(9, mutate)
        result = self.poll()
        self._assert_workflow_refused(
            result,
            head,
            "pull request changes a workflow file: "
            ".github/workflows/other.yaml, .github/workflows/other.yml",
        )
        self.assertFalse((self.clone / ".github/workflows/other.yml").exists())

    def test_a_nested_workflow_path_still_runs(self):
        def mutate(seed):
            path = seed / ".github/workflows/nested/other.yml"
            path.parent.mkdir(parents=True)
            path.write_text("name: nested\n")

        self._open_feature(9, mutate)
        result = self.poll()
        self.assertEqual(self.runs(), 1)
        self.assertEqual(result["warnings"], [])
        self.assertTrue((self.clone / ".github/workflows/nested/other.yml").is_file())

    def test_renaming_a_workflow_file_out_of_the_directory_is_refused(self):
        def mutate(seed):
            (seed / "docs").mkdir()
            _git(seed, "mv", ".github/workflows/check.yml", "docs/check.yml")

        _tip, head = self._open_feature(9, mutate)
        result = self.poll()
        self._assert_workflow_refused(
            result,
            head,
            "pull request changes a workflow file: .github/workflows/check.yml",
        )
        self.assertTrue((self.clone / ".github/workflows/check.yml").is_file())

    def test_deleting_a_workflow_file_is_refused(self):
        def mutate(seed):
            (seed / ".github/workflows/check.yml").unlink()

        _tip, head = self._open_feature(9, mutate)
        result = self.poll()
        self._assert_workflow_refused(
            result,
            head,
            "pull request changes a workflow file: .github/workflows/check.yml",
        )
        self.assertTrue((self.clone / ".github/workflows/check.yml").is_file())

    def test_a_configured_job_path_outside_the_workflows_directory_is_refused(self):
        def mutate(seed):
            path = seed / "ci/job.yml"
            path.parent.mkdir()
            path.write_text("name: job\n")

        _tip, head = self._open_feature(9, mutate)
        result = self.poll(jobs=[("ci/job.yml", "check")])
        self._assert_workflow_refused(
            result,
            head,
            "pull request changes a workflow file: ci/job.yml",
        )
        self.assertFalse((self.clone / "ci/job.yml").exists())

    def test_a_missing_association_is_refused_and_does_not_match_allow_pr_workflow(self):
        def mutate(seed):
            path = seed / ".github/workflows/check.yml"
            path.write_text(WORKFLOW + "# edited\n")

        _tip, head = self._open_feature(9, mutate, association=None)
        refused = self.poll(allow_pr_workflow=["OWNER"])
        self.assertEqual(self.runs(), 0)
        self.assertEqual(refused["skipped"], [{"reason": "untrusted", "number": 9}])
        self.assertEqual(
            [item["message"] for item in refused["warnings"]],
            ["untrusted code refused: author association is missing"],
        )
        overridden = self.poll(allow_pr_workflow=["OWNER"], allow_untrusted=[head])
        self.assertEqual(self.runs(), 0)
        self.assertEqual(overridden["skipped"], [{"reason": "workflow_changed", "number": 9}])
        self.assertEqual(
            [item["message"] for item in overridden["warnings"]],
            [
                "untrusted code allowed by override: author association is missing",
                "pull request changes a workflow file: .github/workflows/check.yml",
            ],
        )

    def test_an_unrecognized_association_is_refused(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        _tip, head = self._open_feature(9, mutate, association="MAINTAINER")
        refused = self.poll()
        self.assertEqual(self.runs(), 0)
        self.assertEqual(refused["skipped"], [{"reason": "untrusted", "number": 9}])
        self.assertEqual(
            [item["message"] for item in refused["warnings"]],
            ["untrusted code refused: author association is not recognized"],
        )
        self.assertEqual(refused["warnings"][0]["sha"], head)

    def test_a_listed_base_that_is_stale_passes_the_merge_check_and_fails_on_its_commits(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        self._open_feature(9, mutate, base="ab" * 20)
        result = self.poll()
        self.assertNotIn(
            "merge_commit_mismatch", [item.get("reason") for item in result["skipped"]]
        )
        self.assertEqual(result["skipped"], [{"reason": "untrusted", "number": 9}])
        self.assertEqual(
            [item["reason"] for item in result["warnings"]],
            ["pull request commits are not readable"],
        )
        self.assertFalse(any(item.get("event_name") == "pull_request" for item in self.submits))
        self.assertFalse((self.clone / "feature-9.txt").exists())

    def test_a_pull_request_whose_workflow_diff_is_unavailable_is_refused(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        _tip, head = self._open_feature(9, mutate)

        def unavailable(_clone, _before, _after):
            return None

        original = poll_module._diff
        poll_module._diff = unavailable
        try:
            result = self.poll()
        finally:
            poll_module._diff = original
        self._assert_workflow_refused(
            result,
            head,
            "pull request workflow diff is not available",
            "workflow_diff_unavailable",
        )
        self.assertFalse((self.clone / "feature-9.txt").exists())

    def test_six_workflow_paths_are_capped_in_the_warning(self):
        names = [f".github/workflows/{letter}.yml" for letter in "abcdef"]

        def mutate(seed):
            for name in names:
                path = seed / name
                path.write_text("name: extra\n")

        _tip, head = self._open_feature(9, mutate)
        result = self.poll()
        shown = ", ".join(names[:5]) + ", ..."
        self._assert_workflow_refused(
            result,
            head,
            f"pull request changes a workflow file: {shown}",
        )

    def test_allow_pr_workflow_rejects_an_unknown_association(self):
        for value in ("owner", "CONTRIBUTOR", "collaborator", ""):
            with self.assertRaises(PollError) as caught:
                self.poll(allow_pr_workflow=[value])
            self.assertEqual(caught.exception.kind, "INVALID_PARAMS")
            self.assertEqual(str(caught.exception), "allow-pr-workflow association is not accepted")
        with self.assertRaises(PollError) as caught:
            self.poll(allow_pr_workflow=5)
        self.assertEqual(str(caught.exception), "allow-pr-workflow association is not accepted")
        result = self.poll(allow_pr_workflow=["OWNER", "MEMBER", "COLLABORATOR", "OWNER"])
        self.assertEqual(result["warnings"], [])
        self.assertEqual(self.runs(), 0)

    def _release_and_poll_again(self, previous, legacy=False, push=False):
        """Poll one pull request, lose its run id as a stale claim, poll again.

        ``previous`` is a stored record for the pull request before it is first
        walked, so the first submission carries ``synchronize``; None makes it
        ``opened``. ``legacy`` removes the saved action, as state written
        before it was kept has none. ``push`` moves the pull request to a new
        head between the release and the second poll. Returns the action of
        each of the two submitted events. The pull request list answers 304 on
        the second poll, as it does when nothing changed on GitHub.
        """

        tip, head = self._merged_head(9)
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        self.poll()
        self.submits.clear()
        if previous is not None:
            saved = json.loads((self.state / "poll.json").read_text())
            saved["pulls"]["9"] = previous
            (self.state / "poll.json").write_text(json.dumps(saved))
        pull = {
            "number": 9,
            "user": {"login": "Mona"},
            "author_association": "MEMBER",
            "head": {
                "sha": head,
                "ref": "feature-9",
                "repo": {"id": 5150, "full_name": "acme/demo"},
            },
            "base": {"sha": tip, "ref": "main", "repo": {"id": 5150, "full_name": "acme/demo"}},
        }
        self.server.pulls = [pull]
        self.server.etags["pulls"] = "pulls-2"
        self.poll(allow_pr_workflow=["MEMBER"])
        pulled = [item for item in self.submits if item["event_name"] == "pull_request"]
        self.assertEqual(len(pulled), 1)
        first = pulled[0]["event"]["action"]
        # The worker holds the run, but the poll state never got its id.
        saved = json.loads((self.state / "poll.json").read_text())
        for entry in saved["submissions"]:
            entry.pop("run_id", None)
            entry.pop("pending", None)
            entry["state"] = "claimed"
            entry["claimed_at"] = "2026-11-28T12:00:00+00:00"
        saved["completed"] = {}
        if legacy:
            saved["pulls"]["9"].pop("action")
        (self.state / "poll.json").write_text(json.dumps(saved))
        self.submits.clear()
        if push:
            _, moved = self._merged_head(11)
            moved_base = _git(self.seed, "rev-parse", "HEAD^1").stdout.strip()
            _git(self.seed, "push", "--force", "origin", "HEAD:refs/pull/9/merge")
            pull["head"]["sha"] = moved
            pull["base"]["sha"] = moved_base
            self.server.etags["pulls"] = "pulls-3"
        later = datetime(2026, 11, 28, 14, 0, tzinfo=UTC)
        self.poll(clock=later, allow_pr_workflow=["MEMBER"])
        again = [item for item in self.submits if item["event_name"] == "pull_request"]
        # A first guess the worker refuses is followed by one it accepts.
        self.assertIn(len(again), (1, 2))
        return first, again[-1]["event"]["action"]

    def test_a_released_claim_places_an_opened_pull_request_as_opened_again(self):
        self.assertEqual(self._release_and_poll_again(None), ("opened", "opened"))
        # The branch run and the pull request run; the re-place made no third.
        self.assertEqual(self.runs(), 2)

    def test_a_released_claim_places_a_synchronized_pull_request_as_synchronize_again(self):
        old = "0" * 40
        previous = {"head": old, "base": old, "merge": old, "commits": "trusted"}
        self.assertEqual(self._release_and_poll_again(previous), ("synchronize", "synchronize"))
        self.assertEqual(self.runs(), 2)

    def test_state_without_a_saved_action_still_recovers_an_opened_run(self):
        # The first guess is synchronize; the worker holds the run as opened.
        self.assertEqual(self._release_and_poll_again(None, legacy=True), ("opened", "opened"))
        self.assertEqual(self.runs(), 2)

    def test_state_without_a_saved_action_still_recovers_a_synchronize_run(self):
        old = "0" * 40
        previous = {"head": old, "base": old, "merge": old, "commits": "trusted"}
        actions = self._release_and_poll_again(previous, legacy=True)
        self.assertEqual(actions, ("synchronize", "synchronize"))
        self.assertEqual(self.runs(), 2)

    def test_a_push_after_the_release_is_a_synchronize_not_the_released_action(self):
        self.assertEqual(self._release_and_poll_again(None, push=True), ("opened", "synchronize"))

    def test_a_feature_file_does_not_warn_when_the_workflow_flag_is_set(self):
        tip, head = self._merged_head(9)
        self.server.pulls = [
            {
                "number": 9,
                "user": {"login": "Mona"},
                "author_association": "MEMBER",
                "head": {
                    "sha": head,
                    "ref": "feature-9",
                    "repo": {"id": 5150, "full_name": "acme/demo"},
                },
                "base": {
                    "sha": tip,
                    "ref": "main",
                    "repo": {"id": 5150, "full_name": "acme/demo"},
                },
            }
        ]
        self.server.etags["pulls"] = "pulls-2"
        result = self.poll(allow_pr_workflow=["MEMBER"])
        self.assertEqual(self.runs(), 1)
        self.assertEqual(result["warnings"], [])

    def test_a_push_of_a_workflow_file_still_runs(self):
        tip = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        self.poll()
        self.assertEqual(self.runs(), 1)
        self._write(WORKFLOW + "# pushed\n")
        _git(self.seed, "push", "origin", "main")
        updated = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": updated}}]
        self.server.etags["branches"] = "branches-2"
        result = self.poll()
        self.assertEqual(self.runs(), 2)
        self.assertEqual(result["warnings"], [])
        self.assertIn("# pushed", (self.clone / ".github/workflows/check.yml").read_text())

    def _push_main(self, name):
        (self.seed / name).write_text(name + "\n")
        self._commit_all(name)
        _git(self.seed, "push", "origin", "main")
        return self._tip()

    def _messages(self, result):
        return [item["message"] for item in result["warnings"]]

    def test_a_pushed_commit_without_a_github_account_is_refused(self):
        tip = self._tip()
        self.server.authors[tip] = None
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        refused = self.poll()
        self.assertEqual(self.runs(), 0)
        self.assertEqual(self.posts(), [])
        self.assertEqual(
            self._messages(refused),
            ["untrusted code refused: commit author is not a GitHub user"],
        )
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertNotIn("refs/heads/main", saved["tips"])

    def test_commit_trust_fetch_pages_the_file_list_to_stay_under_the_body_limit(self):
        tip = self._push_main("large-commit-files.txt")
        self.server.authors[tip] = "writer"
        self.server.committers[tip] = "writer"
        self.server.permissions = {"writer": "write"}
        self.server.commit_files[tip] = [
            {"filename": f"file-{index:03d}.txt", "patch": "x" * 5500} for index in range(213)
        ]
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]

        result = self.poll()

        self.assertEqual(self.runs(), 1)
        self.assertEqual(result["warnings"], [])
        commit_requests = [
            request["path"]
            for request in self.server.requests
            if f"/commits/{tip}" in request["path"]
        ]
        self.assertEqual(commit_requests, [f"/repos/acme/demo/commits/{tip}?per_page=1"])

    def test_an_unreadable_permission_is_refused_and_asked_once_per_login(self):
        tip = self._tip()
        self.server.permissions = {"Mona": 401}
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        refused = self.poll()
        self.assertEqual(self.runs(), 0)
        self.assertEqual(
            self._messages(refused),
            [
                "untrusted code refused: commit author permission is not readable; "
                "commit committer permission is not readable"
            ],
        )
        asked = [item["path"] for item in self.server.requests if "/collaborators/" in item["path"]]
        self.assertEqual(asked, ["/repos/acme/demo/collaborators/Mona/permission"])

    def test_an_exhausted_permission_response_stops_the_pass_without_a_refusal(self):
        tip = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        self.server.remaining_by_kind = {"permission": 0}
        stopped = self.poll()
        self.assertTrue(stopped["stopped"])
        self.assertEqual(self.runs(), 0)
        self.assertEqual(stopped["warnings"], [])
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertNotIn("refs/heads/main", saved["tips"])
        self.assertEqual(saved.get("refusals", []), [])
        self.server.remaining_by_kind = {}
        resumed = self.poll()
        self.assertFalse(resumed["stopped"])
        self.assertEqual(self.runs(), 1)

    def test_a_github_signed_merge_committer_passes_and_its_author_is_checked(self):
        tip = self._tip()
        self.server.committers[tip] = "web-flow"
        self.server.verified.add(tip)
        self.server.permissions = {"Mona": "write", "web-flow": "read", "outsider": "read"}
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        ran = self.poll()
        self.assertEqual(self.runs(), 1)
        self.assertEqual(ran["warnings"], [])
        self.assertFalse(any("/web-flow/" in item["path"] for item in self.server.requests))

        unsigned = self._push_main("unsigned.txt")
        self.server.committers[unsigned] = "web-flow"
        self.server.branches = [{"name": "main", "commit": {"sha": unsigned}}]
        self.server.etags["branches"] = "branches-2"
        self.assertEqual(
            self._messages(self.poll()),
            ["untrusted code refused: commit committer cannot write to the repository"],
        )

        spoofed = self._push_main("spoofed.txt")
        self.server.committers[spoofed] = {"login": "web-flow", "id": 7}
        self.server.verified.add(spoofed)
        self.server.branches = [{"name": "main", "commit": {"sha": spoofed}}]
        self.server.etags["branches"] = "branches-3"
        self.assertEqual(
            self._messages(self.poll()),
            ["untrusted code refused: commit committer cannot write to the repository"],
        )

        merged = self._push_main("merged.txt")
        self.server.authors[merged] = "outsider"
        self.server.committers[merged] = "web-flow"
        self.server.verified.add(merged)
        self.server.branches = [{"name": "main", "commit": {"sha": merged}}]
        self.server.etags["branches"] = "branches-4"
        self.assertEqual(
            self._messages(self.poll()),
            ["untrusted code refused: commit author cannot write to the repository"],
        )
        self.assertEqual(self.runs(), 1)

    def test_an_app_authored_commit_passes_only_when_github_signed_it(self):
        app = {"login": "helper[bot]", "id": 4242, "type": "Bot"}
        tip = self._tip()
        self.server.authors[tip] = app
        self.server.committers[tip] = "web-flow"
        self.server.verified.add(tip)
        self.server.permissions = {"helper[bot]": 404, "helper-bot": 404, "web-flow": "read"}
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        ran = self.poll()
        self.assertEqual(self.runs(), 1)
        self.assertEqual(ran["warnings"], [])
        self.assertFalse(any("helper" in item["path"] for item in self.server.requests))

        unsigned = self._push_main("unsigned.txt")
        self.server.authors[unsigned] = app
        self.server.committers[unsigned] = "web-flow"
        self.server.branches = [{"name": "main", "commit": {"sha": unsigned}}]
        self.server.etags["branches"] = "branches-2"
        self.assertEqual(
            self._messages(self.poll()),
            [
                "untrusted code refused: commit author permission is not readable; "
                "commit committer cannot write to the repository"
            ],
        )

        pushed = self._push_main("pushed.txt")
        self.server.authors[pushed] = app
        self.server.branches = [{"name": "main", "commit": {"sha": pushed}}]
        self.server.etags["branches"] = "branches-3"
        self.assertEqual(
            self._messages(self.poll()),
            ["untrusted code refused: commit author permission is not readable"],
        )

        named = self._push_main("named.txt")
        self.server.authors[named] = {"login": "helper-bot", "id": 4243, "type": "User"}
        self.server.committers[named] = "web-flow"
        self.server.verified.add(named)
        self.server.branches = [{"name": "main", "commit": {"sha": named}}]
        self.server.etags["branches"] = "branches-4"
        self.assertEqual(
            self._messages(self.poll()),
            ["untrusted code refused: commit author permission is not readable"],
        )
        self.assertEqual(self.runs(), 1)

    def test_a_pull_request_commit_by_a_reader_is_refused_until_that_sha_is_named(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        _tip, head = self._open_feature(9, mutate)
        self.server.authors[head] = "outsider"
        self.server.permissions = {"outsider": "read"}
        refused = self.poll()
        self.assertEqual(self.runs(), 0)
        self.assertEqual(refused["skipped"], [{"reason": "untrusted", "number": 9}])
        self.assertEqual(
            self._messages(refused),
            ["untrusted code refused: commit author cannot write to the repository"],
        )
        self.assertFalse((self.clone / "feature-9.txt").exists())
        allowed = self.poll(allow_untrusted=[head])
        self.assertEqual(self.runs(), 1)
        record = self.worker.get(allowed["submitted"][0]["run_id"])
        self.assertIs(record["untrusted_override"], True)
        self.assertEqual(record["untrusted_reason"], "commit author cannot write to the repository")

    def test_an_override_records_the_author_and_commit_reasons(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        _tip, head = self._open_feature(9, mutate, association="NONE")
        self.server.authors[head] = "outsider"
        self.server.permissions = {"outsider": "read"}
        allowed = self.poll(allow_untrusted=[head])
        self.assertEqual(self.runs(), 1)
        self.assertEqual(
            self._messages(allowed),
            [
                "untrusted code allowed by override: commit author cannot write to the repository",
            ],
        )
        record = self.worker.get(allowed["submitted"][0]["run_id"])
        self.assertEqual(record["untrusted_reason"], "commit author cannot write to the repository")

    def test_an_exhausted_pull_commit_list_stops_the_pass_without_a_refusal(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        self._open_feature(9, mutate)
        self.server.remaining_by_kind = {"pull_commits": 0}
        stopped = self.poll()
        self.assertTrue(stopped["stopped"])
        self.assertEqual(self.runs(), 0)
        self.assertEqual(stopped["warnings"], [])
        self.assertNotIn({"reason": "untrusted", "number": 9}, stopped["skipped"])
        self.server.remaining_by_kind = {}
        resumed = self.poll()
        self.assertFalse(resumed["stopped"])
        self.assertEqual(self.runs(), 1)

    def test_a_commit_list_that_leaves_out_a_commit_is_refused(self):
        def mutate(seed):
            (seed / "feature-9.txt").write_text("feature\n")

        _tip, head = self._open_feature(9, mutate)
        self.server.pull_commits[9] = []
        refused = self.poll()
        self.assertEqual(self.runs(), 0)
        self.assertEqual(
            self._messages(refused),
            ["untrusted code refused: pull request commits do not match the listed head"],
        )
        self.assertEqual(refused["warnings"][0]["sha"], head)

    def test_more_commits_than_github_lists_is_refused(self):
        def mutate(seed):
            (seed / "first.txt").write_text("first\n")
            self._commit_all("first")
            (seed / "second.txt").write_text("second\n")

        original = poll_module._PULL_COMMIT_LIMIT
        poll_module._PULL_COMMIT_LIMIT = 1
        try:
            self._open_feature(9, mutate)
            refused = self.poll()
        finally:
            poll_module._PULL_COMMIT_LIMIT = original
        self.assertEqual(self.runs(), 0)
        self.assertEqual(
            self._messages(refused),
            ["untrusted code refused: pull request has more commits than GitHub lists"],
        )
        self.assertFalse(any("/pulls/9/commits" in item["path"] for item in self.server.requests))

    def test_a_committer_without_write_is_refused_until_that_sha_is_named(self):
        tip = self._tip()
        self.server.authors[tip] = "octocat"
        self.server.committers[tip] = "outsider"
        self.server.permissions = {"octocat": "admin", "outsider": "read"}
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        refused = self.poll()
        self.assertEqual(self.runs(), 0)
        self.assertEqual(self.posts(), [])
        self.assertEqual(
            refused["warnings"][0]["message"],
            "untrusted code refused: commit committer cannot write to the repository",
        )
        self.assertNotIn("commit author", refused["warnings"][0]["message"])
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertNotIn("refs/heads/main", saved["tips"])
        self.assertNotIn("allow_untrusted", saved)
        allowed = self.poll(allow_untrusted=[tip])
        self.assertEqual(self.runs(), 1)
        record = self.worker.get(allowed["submitted"][0]["run_id"])
        self.assertIs(record["untrusted_override"], True)
        self.assertEqual(
            record["untrusted_reason"],
            "commit committer cannot write to the repository",
        )
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved["tips"]["refs/heads/main"], tip)
        self.assertNotIn("allow_untrusted", saved)
        repeat = self.poll()
        self.assertEqual(self.runs(), 1)
        self.assertEqual(repeat["warnings"], [])

    def test_an_override_runs_only_the_named_sha_and_is_not_sticky(self):
        tip, head = self._merged_head(9)
        other = "ab" * 20
        self.server.pulls = [
            {
                "number": 9,
                "user": {"login": "Mona"},
                "author_association": "NONE",
                "head": {
                    "sha": head,
                    "ref": "feature-9",
                    "repo": {"id": 5150, "full_name": "acme/demo"},
                },
                "base": {
                    "sha": tip,
                    "ref": "main",
                    "repo": {"id": 5150, "full_name": "acme/demo"},
                },
            },
            {
                "number": 4,
                "head": {
                    "sha": other,
                    "ref": "feature",
                    "repo": {"id": 9, "full_name": "other/demo"},
                },
                "base": {"sha": tip, "ref": "main", "repo": {"id": 5150}},
            },
        ]
        self.server.etags["pulls"] = "pulls-2"
        self.server.authors[head] = "outsider"
        self.server.permissions = {"outsider": "read"}
        refused = self.poll()
        self.assertEqual(self.runs(), 0)
        self.assertEqual(
            [item["message"] for item in refused["warnings"]],
            [
                "untrusted code refused: commit author cannot write to the repository",
                "untrusted code refused: head repository is not the owner repository",
            ],
        )
        allowed = self.poll(allow_untrusted=[head])
        self.assertEqual(self.runs(), 1)
        record = self.worker.get(allowed["submitted"][0]["run_id"])
        self.assertIs(record["untrusted_override"], True)
        self.assertEqual(record["untrusted_reason"], "commit author cannot write to the repository")
        self.assertEqual(
            [item["message"] for item in allowed["warnings"]],
            ["untrusted code allowed by override: commit author cannot write to the repository"],
        )
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertNotIn("allow_untrusted", saved)
        self.server.pulls = [
            {
                "number": 12,
                "author_association": "CONTRIBUTOR",
                "head": {
                    "sha": "cd" * 20,
                    "ref": "else",
                    "repo": {"id": 9, "full_name": "other/demo"},
                },
                "base": {
                    "sha": tip,
                    "ref": "main",
                    "repo": {"id": 5150, "full_name": "acme/demo"},
                },
            }
        ]
        self.server.etags["pulls"] = "pulls-3"
        stuck = self.poll()
        self.assertEqual(self.runs(), 1)
        self.assertEqual(
            stuck["warnings"][0]["message"],
            "untrusted code refused: head repository is not the owner repository",
        )
        self.assertEqual(stuck["warnings"][0]["sha"], "cd" * 20)

    def _watch(self, seen, on_record=None):
        original = PollTests.caller

        def wrapped(method, params):
            seen.append((method, params))
            if method == "poll.record" and on_record is not None:
                on_record(params)
            return original(self, method, params)

        self.caller = wrapped

    def _meta(self, key, worker=None):
        row = (
            (worker or self.worker)
            .db.execute("SELECT value FROM metadata WHERE key = ?", (key,))
            .fetchone()
        )
        return None if row is None else row[0]

    def _place_worker(self, name, origin="https://github.com/acme/demo.git", runner_image=None):
        repo = self.root / name
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        (repo / "README").write_text("local\n")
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
        self.place_workers.append(worker)
        return worker

    def _bound(self, worker, calls, *, fail_describe=False, fail_record=False):
        def caller(method, params):
            calls.append(method)
            if fail_describe and method == "worker.describe":
                raise PollError("WORKER_ERROR", "worker describe failed")
            if fail_record and method == "poll.record":
                raise PollError("METHOD_NOT_FOUND", "method is not implemented")
            reply = worker.response(_request(method, params))
            if "error" in reply:
                raise PollError(reply["error"]["data"]["kind"], reply["error"]["message"])
            return reply["result"]

        return caller

    def _place(self, name, worker, caller, image=IMAGE):
        return {
            "name": name,
            "state": str(worker.state),
            "cap": 1,
            "image": image,
            "caller": caller,
        }

    def _places(self, places, clock, image=IMAGE):
        def unused(method, _params):
            raise AssertionError(method)

        return poll_once(
            repository="acme/demo",
            clone=self.clone,
            jobs=[JOB],
            image=image,
            credential_file=self.credential,
            api_base=self.base,
            state=self.state,
            caller=unused,
            clock=clock,
            places=places,
        )

    def test_a_finished_pass_records_one_poll(self):
        tip = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        clock = datetime(2026, 10, 9, tzinfo=UTC)
        seen = []
        self._watch(seen)
        result = self.poll(clock=clock)
        records = [params for method, params in seen if method == "poll.record"]
        self.assertEqual(
            records,
            [
                {
                    "completed_at": "2026-10-09T00:00:00+00:00",
                    "repository": "acme/demo",
                }
            ],
        )
        parsed = datetime.fromisoformat(records[0]["completed_at"])
        self.assertEqual(parsed.utcoffset(), timedelta(0))
        methods = [method for method, _params in seen]
        self.assertEqual(methods.count("poll.record"), 1)
        self.assertGreater(methods.index("poll.record"), methods.index("run.submit"))
        self.assertEqual(self.runs(), 1)
        self.assertEqual(self._meta("poll_completed_at"), "2026-10-09T00:00:00+00:00")
        self.assertEqual(self._meta("poll_repository"), "acme/demo")
        self.assertNotIn("poll_stamp", [item.get("reason") for item in result["skipped"]])
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved["repository"], "acme/demo")

    def test_a_pass_that_raises_before_posts_records_nothing(self):
        self.server.branches = ["not-a-branch"]
        seen = []
        self._watch(seen)
        with self.assertRaises(PollError) as raised:
            self.poll()
        self.assertEqual(raised.exception.kind, "API_REJECTED")
        self.assertIn("worker.describe", [method for method, _params in seen])
        self.assertNotIn("poll.record", [method for method, _params in seen])
        self.assertIsNone(self._meta("poll_completed_at"))
        self.assertEqual(self.runs(), 0)

    def test_a_missing_poll_method_on_the_caller_still_saves_the_pass(self):
        tip = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        seen = []

        def refuse(_params):
            raise PollError("METHOD_NOT_FOUND", "method is not implemented")

        self._watch(seen, refuse)
        result = self.poll(clock=datetime(2026, 10, 9, tzinfo=UTC))
        records = [params for method, params in seen if method == "poll.record"]
        self.assertEqual(
            records,
            [
                {
                    "completed_at": "2026-10-09T00:00:00+00:00",
                    "repository": "acme/demo",
                }
            ],
        )
        stamps = [item for item in result["skipped"] if item.get("reason") == "poll_stamp"]
        self.assertEqual(stamps, [{"reason": "poll_stamp"}])
        self.assertEqual(len(result["submitted"]), 1)
        self.assertFalse(result["stopped"])
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved["repository"], "acme/demo")
        self.assertEqual(saved["tips"]["refs/heads/main"], tip)
        self.assertIsNone(self._meta("poll_completed_at"))

    def test_a_missing_poll_method_on_one_place_names_that_host(self):
        worker = self._place_worker("alpha")
        calls = []
        clock = datetime(2026, 10, 9, tzinfo=UTC)
        result = self._places(
            [self._place("alpha", worker, self._bound(worker, calls, fail_record=True))],
            clock,
        )
        stamps = [item for item in result["skipped"] if item.get("reason") == "poll_stamp"]
        self.assertEqual(stamps, [{"reason": "poll_stamp", "host": "alpha"}])
        self.assertEqual(calls.count("poll.record"), 1)
        self.assertEqual(result["submitted"], [])
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved["repository"], "acme/demo")
        self.assertIsNone(self._meta("poll_completed_at", worker))

    def test_a_pass_with_no_place_keeps_the_tip_unsaved_until_the_job_is_placed(self):
        worker = self._place_worker("alpha")
        tip = self._tip()
        self.server.branches = [{"name": "main", "commit": {"sha": tip}}]
        clock = datetime(2026, 10, 9, tzinfo=UTC)
        full_calls = []
        bound = self._bound(worker, full_calls)

        def unlisted(method, params):
            if method == "run.list":
                raise PollError("WORKER_ERROR", "run list refused")
            return bound(method, params)

        full = self._place("alpha", worker, unlisted)
        first = self._places([full], clock)
        self.assertEqual(
            [item for item in first["skipped"] if item["reason"] == "no_host"],
            [
                {
                    "reason": "no_host",
                    "event": "push",
                    "ref": "refs/heads/main",
                    "workflow": JOB[0],
                    "job_id": JOB[1],
                }
            ],
        )
        self.assertNotIn("run.submit", full_calls)
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertNotIn("refs/heads/main", saved["tips"])

        ready_calls = []
        ready = self._place("alpha", worker, self._bound(worker, ready_calls))
        second = self._places([ready], clock)
        self.assertEqual(ready_calls.count("run.submit"), 1)
        self.assertNotIn("no_host", [item.get("reason") for item in second["skipped"]])
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved["tips"]["refs/heads/main"], tip)

    def test_two_places_record_each_reached_origin(self):
        alpha = self._place_worker("alpha")
        beta = self._place_worker("beta")
        gamma = self._place_worker("gamma")
        clock = datetime(2026, 10, 9, tzinfo=UTC)
        alpha_calls = []
        beta_calls = []
        gamma_calls = []
        first = self._places(
            [
                self._place("alpha", alpha, self._bound(alpha, alpha_calls)),
                self._place("beta", beta, self._bound(beta, beta_calls)),
                self._place("gamma", gamma, self._bound(gamma, gamma_calls), image=OTHER),
            ],
            clock,
        )
        self.assertEqual(alpha_calls.count("poll.record"), 1)
        self.assertEqual(beta_calls.count("poll.record"), 1)
        self.assertEqual(gamma_calls, [])
        self.assertEqual(self._meta("poll_completed_at", alpha), "2026-10-09T00:00:00+00:00")
        self.assertEqual(self._meta("poll_repository", alpha), "acme/demo")
        self.assertEqual(self._meta("poll_completed_at", beta), "2026-10-09T00:00:00+00:00")
        self.assertEqual(self._meta("poll_repository", beta), "acme/demo")
        self.assertIsNone(self._meta("poll_completed_at", gamma))
        self.assertNotIn("poll_stamp", [item.get("reason") for item in first["skipped"]])
        self.assertIn({"reason": "image", "host": "gamma"}, first["skipped"])

        (self.state / "poll.json").unlink()
        alpha_again = []
        beta_again = []
        second = self._places(
            [
                self._place("alpha", alpha, self._bound(alpha, alpha_again)),
                self._place("beta", beta, self._bound(beta, beta_again, fail_describe=True)),
            ],
            clock,
        )
        self.assertEqual(alpha_again.count("poll.record"), 1)
        self.assertEqual(beta_again, ["worker.describe"])
        self.assertIn({"reason": "unreachable", "host": "beta"}, second["skipped"])
        self.assertNotIn(
            {"reason": "poll_stamp", "host": "beta"},
            second["skipped"],
        )
        saved = json.loads((self.state / "poll.json").read_text())
        self.assertEqual(saved["repository"], "acme/demo")
        self.assertEqual(
            alpha.db.execute("SELECT count(*) FROM runs").fetchone()[0],
            0,
        )

    def test_an_image_mismatch_records_only_a_matching_origin(self):
        matched = "example.invalid/runner@" + IMAGE
        image_bad = self._place_worker("image-bad", origin="https://github.com/other/name.git")
        image_ok = self._place_worker("image-ok")
        ready_bad = self._place_worker(
            "ready-bad",
            origin="https://github.com/other/name.git",
            runner_image=matched,
        )
        ready_ok = self._place_worker("ready-ok", runner_image=matched)
        ready_bad.stop.set()
        ready_ok.stop.set()
        calls = {name: [] for name in ("image-bad", "image-ok", "ready-bad", "ready-ok")}
        workers = {
            "image-bad": image_bad,
            "image-ok": image_ok,
            "ready-bad": ready_bad,
            "ready-ok": ready_ok,
        }
        result = self._places(
            [
                self._place(name, workers[name], self._bound(workers[name], calls[name]))
                for name in ("image-bad", "image-ok", "ready-bad", "ready-ok")
            ],
            datetime(2026, 10, 9, tzinfo=UTC),
            image=None,
        )
        self.assertEqual(calls["image-bad"].count("poll.record"), 0)
        self.assertEqual(calls["ready-bad"].count("poll.record"), 0)
        self.assertEqual(calls["image-ok"].count("poll.record"), 1)
        self.assertEqual(calls["ready-ok"].count("poll.record"), 1)
        self.assertIsNone(self._meta("poll_completed_at", image_bad))
        self.assertIsNone(self._meta("poll_completed_at", ready_bad))
        self.assertEqual(self._meta("poll_completed_at", image_ok), "2026-10-09T00:00:00+00:00")
        self.assertEqual(self._meta("poll_repository", image_ok), "acme/demo")
        self.assertEqual(self._meta("poll_completed_at", ready_ok), "2026-10-09T00:00:00+00:00")
        self.assertEqual(self._meta("poll_repository", ready_ok), "acme/demo")
        self.assertIn({"reason": "image", "host": "image-bad"}, result["skipped"])
        self.assertIn({"reason": "image", "host": "image-ok"}, result["skipped"])
        self.assertIn({"reason": "not_ready", "host": "ready-bad"}, result["skipped"])
        self.assertIn({"reason": "not_ready", "host": "ready-ok"}, result["skipped"])
        self.assertNotIn("poll_stamp", [item.get("reason") for item in result["skipped"]])
        self.assertIn("worker.describe", calls["image-bad"])
        self.assertIn("worker.describe", calls["image-ok"])


class AbsentReasonTests(unittest.TestCase):
    def test_a_planner_rejection_of_any_job_or_the_yaml_skips_the_configured_job(self):
        named = PollError("INVALID_PARAMS", "jobs.check.if: context is not available: secrets")
        other = PollError("INVALID_PARAMS", "jobs.other.env.PGPORT must be a string")
        colon = PollError("INVALID_PARAMS", "jobs.other: needs names an unknown job")
        yaml_text = PollError("INVALID_PARAMS", "workflow YAML is not accepted")
        self.assertEqual(_absent_reason(named, "check"), "workflow_invalid")
        self.assertEqual(_absent_reason(other, "check"), "workflow_invalid")
        self.assertEqual(_absent_reason(colon, "check"), "workflow_invalid")
        self.assertEqual(_absent_reason(yaml_text, "check"), "workflow_invalid")

    def test_other_errors_still_stop_the_pass(self):
        refused = PollError("WORKER_ERROR", "jobs.check.if: context is not available: secrets")
        unrelated = PollError("INVALID_PARAMS", "place is not accepted")
        loose = PollError("INVALID_PARAMS", "the jobs.check list is not accepted")
        self.assertIsNone(_absent_reason(refused, "check"))
        self.assertIsNone(_absent_reason(unrelated, "check"))
        self.assertIsNone(_absent_reason(loose, "check"))


class AllowlistTests(unittest.TestCase):
    def test_only_the_default_push_or_a_listed_ref_matches(self):
        default = {
            "ref": "refs/heads/main",
            "repository": {"id": 5150, "full_name": "acme/demo", "default_branch": "main"},
            "commits": [{"author": {"login": "octocat"}}],
        }
        other = {
            "ref": "refs/heads/dev",
            "repository": {"id": 5150, "full_name": "acme/demo", "default_branch": "main"},
            "commits": [{"author": {"login": "OctoCat"}}],
        }
        local = {"ref": "refs/heads/main", "repository": {"full_name": "acme/demo"}}
        pull = {
            "ref": "refs/pull/9/merge",
            "repository": {"id": 5150, "default_branch": "main"},
            "action": "opened",
            "pull_request": {"user": {"login": "Mona"}},
        }
        bare_pull = {
            "ref": "refs/pull/4/merge",
            "repository": {"id": 5150, "default_branch": "main"},
            "pull_request": {"head": {"repo": {"id": 5150}}},
        }

        self.assertTrue(allowlist_matches(default, [], [], "push"))
        self.assertTrue(allowlist_matches(default, ["refs/heads/dev"], ["nobody"], "push"))
        self.assertFalse(allowlist_matches(other, [], [], "push"))
        self.assertFalse(allowlist_matches(local, [], [], "push"))
        self.assertFalse(allowlist_matches(default, [], [], None))
        self.assertFalse(allowlist_matches(default, [], [], "pull_request"))
        self.assertTrue(allowlist_matches(other, ["refs/heads/dev"], [], "push"))
        self.assertFalse(allowlist_matches(other, ["refs/heads/Dev"], [], "push"))
        self.assertFalse(allowlist_matches(other, [], ["octocat"], "push"))
        self.assertFalse(allowlist_matches(other, [], ["octocat "], "push"))
        self.assertFalse(
            allowlist_matches(
                {
                    "ref": "refs/heads/dev",
                    "repository": {"default_branch": "main"},
                    "commits": [{"author": {"login": "İ"}}],
                },
                [],
                ["i"],
                "push",
            )
        )
        self.assertFalse(allowlist_matches(other, [], ["octocat"], "workflow_dispatch"))
        self.assertFalse(allowlist_matches({"ref": "refs/heads/dev"}, [], ["octocat"], "push"))
        self.assertFalse(allowlist_matches(pull, [], [], "pull_request"))
        # No polled event carries a verifiable actor: the request author
        # grants nothing even on an opened event.
        self.assertFalse(allowlist_matches(pull, [], ["mona"], "pull_request"))
        self.assertTrue(allowlist_matches(pull, ["refs/pull/9/merge"], [], "pull_request"))
        self.assertFalse(allowlist_matches(bare_pull, [], ["mona"], "pull_request"))
        self.assertFalse(allowlist_matches(bare_pull, [], [""], "pull_request"))


class CliPollTests(unittest.TestCase):
    def test_the_command_records_a_fork_and_does_not_read_the_credential(self):
        with tempfile.TemporaryDirectory(prefix="poll-cli-") as directory:
            root = Path(directory)
            clone = root / "clone"
            clone.mkdir()
            _git(clone, "init", "-b", "main")
            state = root / "state"
            server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
            server.requests = []
            server.branches = []
            server.pulls = [
                {
                    "number": 3,
                    "head": {
                        "sha": "ab" * 20,
                        "ref": "feature",
                        "repo": {"id": 9, "full_name": "other/demo"},
                    },
                    "base": {"sha": "cd" * 20, "ref": "main", "repo": {"id": 5150}},
                }
            ]
            server.remaining = 20
            server.etags = {"branches": "branches-1", "pulls": "pulls-1"}
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            worker = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "execution_core",
                    "--state",
                    str(state),
                    "worker",
                    "--repository",
                    str(clone),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if worker.poll() is not None:
                        self.fail(worker.stderr.read().decode())
                    if (state / "worker.sock").exists():
                        break
                    time.sleep(0.01)
                else:
                    self.fail("worker did not become ready")
                result = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "execution_core",
                        "--state",
                        str(state),
                        "poll",
                        "--repository",
                        "acme/demo",
                        "--clone",
                        str(clone),
                        "--job",
                        JOB[0],
                        JOB[1],
                        "--image",
                        IMAGE,
                        "--credential-file",
                        str(root / "missing-credential"),
                        "--api-base",
                        f"http://127.0.0.1:{server.server_address[1]}",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    json.loads(result.stdout)["skipped"], [{"number": 3, "reason": "fork"}]
                )
                self.assertIn(
                    "untrusted code refused: head repository is not the owner repository",
                    result.stderr,
                )
                self.assertNotIn(TOKEN, result.stdout)
                self.assertFalse(any(item["method"] == "POST" for item in server.requests))
            finally:
                server.shutdown()
                thread.join(timeout=5)
                server.server_close()
                if worker.poll() is None:
                    worker.terminate()
                worker.communicate(timeout=5)


class ListTokenBodyTests(unittest.TestCase):
    def test_the_body_names_the_repository_and_omits_permissions(self):
        self.assertEqual(list_token_body("moonbase2090/lunatui"), {"repositories": ["lunatui"]})


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: MIT

"""The poll state must stay readable: a save never writes more than a load accepts."""

import json
import tempfile
import unittest
from pathlib import Path

import execution_core.poll as poll
from execution_core.poll import PollError, _load_state, _save_state

REPO = "owner/repo"


def commit(n):
    return f"{n:040x}"


def entry(n):
    return {
        "context": "ci/test",
        "event": "push",
        "status_sha": commit(n),
        "tested_commit": commit(n),
    }


def state(completed, **extra):
    base = {
        "version": 1,
        "repository": REPO,
        "etags": {},
        "tips": {},
        "pulls": {},
        "submissions": [],
        "completed": completed,
        "forks": [],
        "merge_absent": [],
    }
    base.update(extra)
    return base


class StateSizeTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "poll.json"

    def over_cap_completed(self, live):
        """Enough completed entries to pass the read cap; the first `live` are still named."""
        count = poll._MAX_BODY // 150
        completed = {f"poll-{n:064x}": entry(n) for n in range(count)}
        tips = {f"branch-{n}": commit(n) for n in range(live)}
        return state(completed, tips=tips)

    def test_a_state_over_the_read_cap_is_pruned_and_reads_back(self):
        payload = self.over_cap_completed(live=5)
        self.assertGreater(len(json.dumps(payload, separators=(",", ":"))), poll._MAX_BODY)
        _save_state(self.path, payload)
        self.assertLessEqual(self.path.stat().st_size, poll._MAX_BODY)
        loaded = _load_state(self.path, REPO)
        kept = {meta["status_sha"] for meta in loaded["completed"].values()}
        self.assertEqual(kept, {commit(n) for n in range(5)})

    def stale_tip_state(self):
        """Every completed entry is named by a branch tip, so naming alone keeps all of them."""
        count = poll._MAX_BODY // 200
        completed = {f"poll-{n:064x}": entry(n) for n in range(count)}
        tips = {f"refs/heads/branch-{n}": commit(n) for n in range(count)}
        tips["refs/heads/main"] = commit(3)
        pulls = {"7": {"head": commit(0), "base": commit(2), "merge": commit(1)}}
        running = {
            "key": "poll-run",
            "state": "claimed",
            "tested_commit": commit(4),
            "status_sha": commit(4),
        }
        return state(
            completed,
            tips=tips,
            pulls=pulls,
            submissions=[running],
            default_branch="main",
        )

    def test_a_commit_only_a_branch_tip_names_is_dropped_when_the_state_is_too_big(self):
        payload = self.stale_tip_state()
        self.assertGreater(len(json.dumps(payload, separators=(",", ":"))), poll._MAX_BODY)
        _save_state(self.path, payload)
        self.assertLessEqual(self.path.stat().st_size, poll._MAX_BODY)
        loaded = _load_state(self.path, REPO)
        kept = {meta["status_sha"] for meta in loaded["completed"].values()}
        # The open pull request (head, base, merge), the default branch tip and
        # the unretired submission keep their records; stale branch tips do not.
        self.assertEqual(kept, {commit(n) for n in range(5)})
        # The tips themselves stay: they are how a pass knows it has seen a push.
        self.assertEqual(len(loaded["tips"]), len(payload["tips"]))

    def test_the_newest_records_of_each_context_and_ref_survive_a_trim(self):
        payload = self.stale_tip_state()
        completed = payload["completed"]
        # Ten numbered records for two refs of one context and for another context.
        groups = [
            ("ci/test", "refs/heads/a"),
            ("ci/test", "refs/heads/b"),
            ("ci/other", "refs/heads/a"),
        ]
        keys = {}
        for g, (context, ref) in enumerate(groups):
            for n in range(10):
                key = f"poll-tail-{g}-{n:02d}"
                number = 900000 + g * 10 + n
                completed[key] = {
                    "context": context,
                    "ref": ref,
                    "status_sha": commit(number),
                    "tested_commit": commit(number),
                    "seq": n + 1,
                }
                keys[(g, n)] = key
        _save_state(self.path, payload)
        kept = set(_load_state(self.path, REPO)["completed"])
        newest = {keys[(g, n)] for g in range(3) for n in (7, 8, 9)}
        older = {keys[(g, n)] for g in range(3) for n in range(7)}
        self.assertTrue(newest <= kept)
        self.assertFalse(older & kept)

    def test_a_tail_too_big_for_the_limit_gives_up_its_oldest_records(self):
        # Enough distinct refs that three records each cannot all fit.
        groups = poll._MAX_BODY // 300
        completed = {}
        number = 0
        for g in range(groups):
            for n in range(poll.COMPLETED_TAIL):
                number += 1
                completed[f"poll-t-{g}-{n}"] = {
                    "context": "ci/test",
                    "ref": f"refs/heads/branch-{g}",
                    "status_sha": commit(number),
                    "tested_commit": commit(number),
                    "seq": number,
                }
        payload = state(completed)
        self.assertGreater(len(json.dumps(payload, separators=(",", ":"))), poll._MAX_BODY)
        _save_state(self.path, payload)
        self.assertLessEqual(self.path.stat().st_size, poll._MAX_BODY)
        kept = _load_state(self.path, REPO)["completed"]
        self.assertTrue(kept)
        # The oldest records go first: whatever stayed is newer than whatever went.
        left = sorted(meta["seq"] for meta in kept.values())
        self.assertEqual(left, list(range(number - len(left) + 1, number + 1)))

    def test_an_anchored_record_survives_when_the_tail_gives_up_records(self):
        groups = poll._MAX_BODY // 300
        completed = {}
        for n in range(groups * poll.COMPLETED_TAIL):
            completed[f"poll-t-{n}"] = {
                "context": "ci/test",
                "ref": f"refs/heads/branch-{n // poll.COMPLETED_TAIL}",
                "status_sha": commit(n + 10),
                "tested_commit": commit(n + 10),
                "seq": n + 1,
            }
        pulls = {"7": {"head": commit(10), "base": commit(1), "merge": commit(2)}}
        _save_state(self.path, state(completed, pulls=pulls))
        kept = {meta["status_sha"] for meta in _load_state(self.path, REPO)["completed"].values()}
        # The oldest record is the open pull request head: it stays.
        self.assertIn(commit(10), kept)

    def test_a_record_without_a_sequence_number_is_not_in_the_tail(self):
        completed = {
            "poll-old": {"context": "ci/test", "ref": "refs/heads/a", **entry(1)},
            "poll-new": {"context": "ci/test", "ref": "refs/heads/a", "seq": 1, **entry(2)},
        }
        self.assertEqual(poll._newest_records(completed), {"poll-new"})

    def test_a_state_under_the_cap_keeps_records_that_only_a_branch_tip_names(self):
        completed = {f"poll-{n:064x}": entry(n) for n in range(50)}
        tips = {f"refs/heads/branch-{n}": commit(n) for n in range(50)}
        _save_state(self.path, state(completed, tips=tips, default_branch="main"))
        self.assertEqual(len(_load_state(self.path, REPO)["completed"]), 50)

    def test_pruning_changes_the_dict_the_pass_already_holds(self):
        payload = self.over_cap_completed(live=3)
        held = payload["completed"]
        _save_state(self.path, payload)
        self.assertIs(payload["completed"], held)
        self.assertEqual(len(held), 3)

    def test_a_state_under_the_cap_is_written_whole(self):
        payload = state({f"poll-{n:064x}": entry(n) for n in range(50)})
        _save_state(self.path, payload)
        self.assertEqual(len(_load_state(self.path, REPO)["completed"]), 50)

    def test_a_state_that_cannot_shrink_leaves_the_last_readable_file(self):
        good = state({"poll-a": entry(1)}, tips={"main": commit(1)})
        _save_state(self.path, good)
        before = self.path.read_bytes()
        names = {f"branch-{n}": commit(n) for n in range(poll._MAX_BODY // 40)}
        with self.assertRaises(PollError) as raised:
            _save_state(self.path, state({}, tips=names))
        self.assertEqual(raised.exception.kind, "STATE_INVALID")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(_load_state(self.path, REPO)["tips"], {"main": commit(1)})


if __name__ == "__main__":
    unittest.main()

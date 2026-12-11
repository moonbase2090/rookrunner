# SPDX-License-Identifier: MIT

from pathlib import Path
import runpy
import unittest

ROOT = Path(__file__).resolve().parents[1]
M = runpy.run_path(str(ROOT / "deploy/mac-tart-runner/mac-tart-runner.py"))
plan = M["plan_launches"]
count_macos = M["count_macos"]
is_ci_vm = M["is_ci_vm"]
JobScanner = M["JobScanner"]
LABEL = M["LABEL"]
queued_without_waiters = M["queued_without_waiters"]


class PlanTests(unittest.TestCase):
    def test_starts_one_vm_for_a_queued_job(self):
        self.assertEqual(plan([1], 0, 1, 0, 50.0, 12), (1, ""))

    def test_nothing_queued_starts_nothing(self):
        self.assertEqual(plan([], 0, 1, 0, 50.0, 12), (0, ""))

    def test_ci_cap_holds(self):
        self.assertEqual(plan([1, 2, 3], 1, 1, 1, 50.0, 12), (0, "CI slots full"))
        self.assertEqual(plan([1, 2, 3], 0, 2, 0, 50.0, 12)[0], 2)

    def test_two_macos_vms_block_ci(self):
        n, why = plan([1], 0, 1, 2, 50.0, 12)
        self.assertEqual(n, 0)
        self.assertIn("two macOS VMs", why)

    def test_one_proof_vm_leaves_one_slot(self):
        self.assertEqual(plan([1, 2], 0, 2, 1, 50.0, 12)[0], 1)

    def test_unknown_vm_count_fails_closed(self):
        self.assertEqual(plan([1], 0, 1, None, 50.0, 12)[0], 0)

    def test_low_disk_blocks(self):
        n, why = plan([1], 0, 1, 0, 11.9, 12)
        self.assertEqual(n, 0)
        self.assertIn("disk", why)


class QueuedJobTests(unittest.TestCase):
    def test_no_waiting_vm_leaves_every_queued_job_for_a_runner(self):
        self.assertEqual(queued_without_waiters([11, 12, 13], [], "owner/repo"), [11, 12, 13])

    def test_one_waiting_vm_covers_one_queued_job(self):
        waiting = [{"repo": "owner/repo", "busy": False}]
        self.assertEqual(queued_without_waiters([11, 12, 13], waiting, "owner/repo"), [12, 13])

    def test_more_waiting_vms_than_jobs_leaves_no_uncovered_job(self):
        waiting = [{"repo": "owner/repo", "busy": False} for _ in range(3)]
        self.assertEqual(queued_without_waiters([11, 12], waiting, "owner/repo"), [])

    def test_busy_vm_does_not_cover_a_queued_job(self):
        busy = [{"repo": "owner/repo", "busy": True}]
        self.assertEqual(queued_without_waiters([11, 12], busy, "owner/repo"), [11, 12])


class SpdxTests(unittest.TestCase):
    def test_runner_script_has_the_mit_spdx_header(self):
        lines = (ROOT / "deploy/mac-tart-runner/mac-tart-runner.py").read_text().splitlines()
        header = lines[1] if lines and lines[0].startswith("#!") else lines[0]
        self.assertEqual(header, "# SPDX-License-Identifier: MIT")


class CountTests(unittest.TestCase):
    def test_linux_guests_do_not_count(self):
        vms = [
            {"Name": "a", "State": "running"},
            {"Name": "b", "State": "running"},
            {"Name": "c", "State": "stopped"},
        ]
        kinds = {"a": "linux", "b": "darwin", "c": "darwin"}
        self.assertEqual(count_macos(vms, kinds.get), 1)

    def test_unknown_os_counts(self):
        vms = [{"Name": "a", "State": "running"}]
        self.assertEqual(count_macos(vms, lambda _n: "darwin"), 1)


class FakeGh:
    def __init__(self, runs, jobs):
        self.runs, self.jobs, self.calls = runs, jobs, []

    def __call__(self, path, method="GET", fields=None):
        self.calls.append(path)
        if "/jobs?" in path:
            rid = int(path.split("/runs/")[1].split("/")[0])
            return {"jobs": self.jobs[rid]}
        status = path.split("status=")[1].split("&")[0]
        return {"workflow_runs": self.runs.get(status, [])}


def job(jid, status="queued", labels=None):
    return {
        "id": jid,
        "status": status,
        "labels": labels if labels is not None else [LABEL],
        "created_at": "2026-12-11T19:00:00Z",
    }


class ScannerTests(unittest.TestCase):
    def test_only_queued_jobs_with_the_label(self):
        gh = FakeGh(
            {"queued": [{"id": 7, "updated_at": "t1"}]},
            {7: [job(1), job(2, "in_progress"), job(3, labels=["macos-latest"])]},
        )
        self.assertEqual(JobScanner(gh).queued("o/r"), [(1, "2026-12-11T19:00:00Z")])

    def test_unchanged_run_is_not_read_again(self):
        gh = FakeGh({"queued": [{"id": 7, "updated_at": "t1"}]}, {7: [job(1)]})
        sc = JobScanner(gh)
        sc.queued("o/r")
        n = sum("/jobs?" in c for c in gh.calls)
        self.assertEqual(sc.queued("o/r"), [(1, "2026-12-11T19:00:00Z")])
        self.assertEqual(sum("/jobs?" in c for c in gh.calls), n)

    def test_changed_run_is_read_again(self):
        gh = FakeGh({"queued": [{"id": 7, "updated_at": "t1"}]}, {7: [job(1)]})
        sc = JobScanner(gh)
        sc.queued("o/r")
        gh.runs["queued"] = [{"id": 7, "updated_at": "t2"}]
        gh.jobs[7] = [job(1, "in_progress")]
        self.assertEqual(sc.queued("o/r"), [])

    def test_finished_runs_are_forgotten(self):
        gh = FakeGh({"queued": [{"id": 7, "updated_at": "t1"}]}, {7: [job(1)]})
        sc = JobScanner(gh)
        sc.queued("o/r")
        gh.runs["queued"] = []
        self.assertEqual(sc.queued("o/r"), [])
        self.assertEqual(sc.seen, {})


class NameTests(unittest.TestCase):
    def test_only_exact_ci_names_are_reaped(self):
        self.assertTrue(is_ci_vm("ci-mac-20261211120223-32416"))
        self.assertFalse(is_ci_vm("ci-mac-proof"))
        self.assertFalse(is_ci_vm("macos-tahoe-base"))
        self.assertFalse(is_ci_vm("ci-mac-2026121112022-1"))


class ParseTimeTests(unittest.TestCase):
    def test_github_timestamps_become_epoch_seconds(self):
        self.assertEqual(M["parse_time"]("1970-01-01T00:10:00Z"), 600)


if __name__ == "__main__":
    unittest.main()


class FallbackDecisionTests(unittest.TestCase):
    decide = staticmethod(M["fallback_decision"])

    def jobs(self, mine="queued", other="completed"):
        return [
            {"id": 1, "status": mine},
            {"id": 2, "status": other},
        ]

    def test_long_wait_with_nothing_running_falls_back(self):
        self.assertTrue(self.decide(self.jobs(), 1, 601, False, True, 600))

    def test_short_wait_is_left_alone(self):
        self.assertFalse(self.decide(self.jobs(), 1, 599, False, True, 600))

    def test_run_with_a_running_job_is_not_cancelled(self):
        self.assertFalse(self.decide(self.jobs(other="in_progress"), 1, 900, False, True, 600))

    def test_failed_switch_does_not_cancel(self):
        self.assertFalse(self.decide(self.jobs(), 1, 900, False, False, 600))

    def test_job_already_moved_is_not_moved_again(self):
        self.assertFalse(self.decide(self.jobs(), 1, 900, True, True, 600))

    def test_job_that_started_meanwhile_is_not_cancelled(self):
        self.assertFalse(self.decide(self.jobs(mine="in_progress"), 1, 900, False, True, 600))

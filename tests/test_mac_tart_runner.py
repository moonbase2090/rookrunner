# SPDX-License-Identifier: MIT

from pathlib import Path
import json
import runpy
import shutil
import subprocess
import tempfile
import unittest
import unittest.mock
from unittest.mock import patch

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
    def __init__(self, runs, jobs, pulls=None):
        self.runs, self.jobs, self.pulls, self.calls = runs, jobs, pulls or {}, []

    def __call__(self, path, method="GET", fields=None):
        self.calls.append(path)
        if "/pulls/" in path:
            number = int(path.rsplit("/", 1)[1])
            if number not in self.pulls:
                raise RuntimeError("not found")
            return self.pulls[number]
        if "/jobs?" in path:
            rid = int(path.split("/runs/")[1].split("/")[0])
            return {"jobs": self.jobs[rid]}
        status = path.split("status=")[1].split("&")[0]
        return {"workflow_runs": self.runs.get(status, [])}


def run(rid, updated, head="o/r"):
    return {"id": rid, "updated_at": updated, "head_repository": {"full_name": head}}


def job(jid, status="queued", labels=None):
    return {
        "id": jid,
        "status": status,
        "labels": labels if labels is not None else [LABEL],
        "created_at": "2026-12-11T19:00:00Z",
    }


def pr_run(rid, sha, number=5, event="pull_request"):
    return {
        "id": rid,
        "updated_at": "t1",
        "head_sha": sha,
        "event": event,
        "head_repository": {"full_name": "o/r"},
        "pull_requests": [{"number": number}] if event == "pull_request" else [],
    }


def pull(sha, state="open"):
    return {"state": state, "head": {"sha": sha}}


class SupersededTests(unittest.TestCase):
    def scan(self, runs, pulls, jobs=None):
        gh = FakeGh({"queued": runs}, jobs or {r["id"]: [job(r["id"] * 10)] for r in runs}, pulls)
        sc = JobScanner(gh)
        sc.queued("o/r")
        return sc, gh

    def test_a_run_for_an_older_commit_of_a_pull_request_is_superseded(self):
        sc, _ = self.scan([pr_run(7, "old"), pr_run(8, "new")], {5: pull("new")})
        self.assertEqual(sc.superseded("o/r"), [7])

    def test_the_current_head_is_kept(self):
        sc, _ = self.scan([pr_run(8, "new")], {5: pull("new")})
        self.assertEqual(sc.superseded("o/r"), [])

    def test_a_push_that_landed_since_the_last_read_is_not_taken_for_a_stale_run(self):
        sc, gh = self.scan([pr_run(7, "old")], {5: pull("old")})
        self.assertEqual(sc.superseded("o/r"), [])  # remembers head "old"
        gh.pulls[5] = pull("new")
        gh.runs["queued"] = [pr_run(7, "old"), pr_run(9, "new")]
        gh.jobs[9] = [job(90)]
        sc.queued("o/r")
        # run 9 is for the new head although the remembered head is "old": it is
        # kept, and the remembered head is replaced by the fresh read
        first = sc.superseded("o/r")
        self.assertNotIn(9, first)
        # run 7 may wait one more poll on the remembered head, then it is cancelled
        self.assertEqual(sc.superseded("o/r"), [7])

    def test_runs_that_are_not_pull_requests_are_never_cancelled(self):
        sc, _ = self.scan([pr_run(7, "old", event="push")], {})
        self.assertEqual(sc.superseded("o/r"), [])

    def test_a_closed_pull_request_is_left_alone(self):
        sc, _ = self.scan([pr_run(7, "old")], {5: pull("new", state="closed")})
        self.assertEqual(sc.superseded("o/r"), [])

    def test_a_pull_request_that_cannot_be_read_is_left_alone(self):
        sc, _ = self.scan([pr_run(7, "old")], {})
        self.assertEqual(sc.superseded("o/r"), [])

    def test_a_run_with_nothing_queued_for_the_mac_is_left_alone(self):
        sc, _ = self.scan([pr_run(7, "old")], {5: pull("new")}, jobs={7: [job(70, "in_progress")]})
        self.assertEqual(sc.superseded("o/r"), [])


class ScannerTests(unittest.TestCase):
    def test_only_queued_jobs_with_the_label(self):
        gh = FakeGh(
            {"queued": [run(7, "t1")]},
            {7: [job(1), job(2, "in_progress"), job(3, labels=["macos-latest"])]},
        )
        self.assertEqual(JobScanner(gh).queued("o/r"), [(1, "2026-12-11T19:00:00Z")])

    def test_a_run_from_a_fork_is_never_served(self):
        gh = FakeGh(
            {"queued": [run(7, "t1", head="someone/r"), run(8, "t1")]},
            {7: [job(1)], 8: [job(2)]},
        )
        sc = JobScanner(gh)
        self.assertEqual(sc.queued("o/r"), [(2, "2026-12-11T19:00:00Z")])
        self.assertFalse(any("/runs/7/" in c for c in gh.calls))

    def test_a_fork_run_is_not_moved_from_hosted_to_the_mac(self):
        hosted = job(1, labels=["macos-latest"])
        route = {"id": 9, "status": "completed", "name": M["ROUTE_JOB"], "labels": []}
        gh = FakeGh({"queued": [run(7, "t1", head="someone/r")]}, {7: [route, hosted]})
        self.assertEqual(JobScanner(gh).queued_hosted("o/r"), [])

    def test_a_run_without_a_head_repository_is_refused(self):
        gh = FakeGh({"queued": [{"id": 7, "updated_at": "t1"}]}, {7: [job(1)]})
        self.assertEqual(JobScanner(gh).queued("o/r"), [])

    def test_repository_names_compare_without_case(self):
        gh = FakeGh({"queued": [run(7, "t1", head="O/R")]}, {7: [job(1)]})
        self.assertEqual(JobScanner(gh).queued("o/r"), [(1, "2026-12-11T19:00:00Z")])

    def test_unchanged_run_is_not_read_again(self):
        gh = FakeGh({"queued": [run(7, "t1")]}, {7: [job(1)]})
        sc = JobScanner(gh)
        sc.queued("o/r")
        n = sum("/jobs?" in c for c in gh.calls)
        self.assertEqual(sc.queued("o/r"), [(1, "2026-12-11T19:00:00Z")])
        self.assertEqual(sum("/jobs?" in c for c in gh.calls), n)

    def test_changed_run_is_read_again(self):
        gh = FakeGh({"queued": [run(7, "t1")]}, {7: [job(1)]})
        sc = JobScanner(gh)
        sc.queued("o/r")
        gh.runs["queued"] = [run(7, "t2")]
        gh.jobs[7] = [job(1, "in_progress")]
        self.assertEqual(sc.queued("o/r"), [])

    def test_finished_runs_are_forgotten(self):
        gh = FakeGh({"queued": [run(7, "t1")]}, {7: [job(1)]})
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


class FallbackDecisionTests(unittest.TestCase):
    decide = staticmethod(M["fallback_decision"])

    def jobs(self, mine="queued", other="completed"):
        return [
            {"id": 1, "status": mine},
            {"id": 2, "status": other},
        ]

    def test_long_wait_with_nothing_running_falls_back(self):
        self.assertTrue(self.decide(self.jobs(), 1, 601, False, 600))

    def test_short_wait_is_left_alone(self):
        self.assertFalse(self.decide(self.jobs(), 1, 599, False, 600))

    def test_run_with_a_running_job_is_not_cancelled(self):
        self.assertFalse(self.decide(self.jobs(other="in_progress"), 1, 900, False, 600))

    def test_job_already_moved_is_not_moved_again(self):
        self.assertFalse(self.decide(self.jobs(), 1, 900, True, 600))

    def test_job_that_started_meanwhile_is_not_cancelled(self):
        self.assertFalse(self.decide(self.jobs(mine="in_progress"), 1, 900, False, 600))


Poller = M["Poller"]


class FakeFallbackGh:
    def __init__(self, other_status="completed"):
        self.calls = []
        self.other_status = other_status

    def __call__(self, path, method="GET", fields=None):
        self.calls.append((method, path))
        if path == "repos/o/r/actions/jobs/5":
            return {"run_id": 11}
        if path == "repos/o/r/actions/runs/11/jobs?filter=latest&per_page=100":
            return {
                "jobs": [
                    {"id": 5, "status": "queued"},
                    {"id": 6, "status": self.other_status},
                ]
            }
        if path == "repos/o/r/actions/runs/11":
            return {"status": "completed", "run_attempt": 2}
        raise AssertionError(f"unexpected GitHub request: {method} {path}")


class FallbackFlowTests(unittest.TestCase):
    def poller(self, switch_result):
        poller = Poller("unused-runner.tar.gz")
        switches = []
        poller.set_switch = lambda value: switches.append(value) or switch_result
        return poller, switches

    def run_fallback(self, poller, gh, rerun_rc=0):
        commands = []

        def fake_run(cmd, **_kwargs):
            commands.append(cmd)
            rc = rerun_rc if cmd[:4] == ["gh", "api", "-X", "POST"] else 0
            return subprocess.CompletedProcess(cmd, rc, "", "rerun failed" if rc else "")

        namespace = Poller.fall_back.__globals__
        with (
            patch.dict(namespace, {"gh_json": gh, "run": fake_run}),
            patch.object(M["time"], "time", return_value=1000.0),
            patch.object(M["time"], "sleep"),
        ):
            poller.fall_back("o/r", [(5, "1970-01-01T00:00:00Z")])
        return commands

    def test_running_job_skips_switch_and_cancel(self):
        poller, switches = self.poller(True)
        gh = FakeFallbackGh(other_status="in_progress")

        commands = self.run_fallback(poller, gh)

        self.assertEqual(switches, [])
        self.assertEqual(commands, [])
        self.assertNotIn(5, poller.fallback_sent)

    def test_failed_switch_does_not_cancel_or_rerun(self):
        poller, switches = self.poller(False)
        gh = FakeFallbackGh()

        commands = self.run_fallback(poller, gh)

        self.assertEqual(switches, ["hosted"])
        self.assertEqual(commands, [])
        self.assertFalse(any(c[:4] == ["gh", "api", "-X", "POST"] for c in commands))

    def test_failed_rerun_restores_tart_and_does_not_mark_job_moved(self):
        poller, switches = self.poller(True)
        gh = FakeFallbackGh()

        commands = self.run_fallback(poller, gh, rerun_rc=1)

        self.assertEqual(switches, ["hosted", "tart"])
        self.assertEqual(commands[0], ["gh", "run", "cancel", "11", "--repo", "o/r"])
        self.assertIn(["gh", "api", "-X", "POST", "repos/o/r/actions/runs/11/rerun"], commands)
        self.assertFalse(any("rerun-failed-jobs" in " ".join(c) for c in commands))
        self.assertEqual(poller.hold_hosted_until, 0)
        self.assertNotIn(5, poller.fallback_sent)


class PullDecisionTests(unittest.TestCase):
    decide = staticmethod(M["pull_decision"])

    def jobs(self, labels=("macos-latest",), other="completed", mine="queued"):
        return [
            {"id": 1, "status": mine, "labels": list(labels)},
            {"id": 2, "status": other, "labels": ["ubuntu-latest"]},
        ]

    def test_waited_five_minutes_with_fresh_heartbeat_moves(self):
        self.assertTrue(self.decide(self.jobs(), 1, 300, False, "tart", 30))

    def test_a_busy_mac_does_not_stop_the_move(self):
        # Nothing about the Mac's VMs is an input: the job queues behind them.
        self.assertTrue(self.decide(self.jobs(), 1, 1200, False, "tart", 30))

    def test_under_five_minutes_waits(self):
        self.assertFalse(self.decide(self.jobs(), 1, 299, False, "tart", 30))

    def test_mac_not_taking_jobs_is_left_alone(self):
        self.assertFalse(self.decide(self.jobs(), 1, 900, False, "hosted", 30))
        self.assertFalse(self.decide(self.jobs(), 1, 900, False, "", 30))

    def test_stale_or_missing_heartbeat_is_left_alone(self):
        self.assertFalse(self.decide(self.jobs(), 1, 900, False, "tart", 361))
        self.assertFalse(self.decide(self.jobs(), 1, 900, False, "tart", None))

    def test_already_moved_job_is_not_moved_again(self):
        self.assertFalse(self.decide(self.jobs(), 1, 900, True, "tart", 30))

    def test_run_with_a_running_job_is_left_alone(self):
        self.assertFalse(self.decide(self.jobs(other="in_progress"), 1, 900, False, "tart", 30))

    def test_only_hosted_macos_jobs_are_moved(self):
        self.assertFalse(
            self.decide(
                self.jobs(labels=("self-hosted", "moonbase-mac-tart")), 1, 900, False, "tart", 30
            )
        )
        self.assertFalse(
            self.decide(self.jobs(labels=("windows-latest",)), 1, 900, False, "tart", 30)
        )

    def test_job_that_started_meanwhile_is_left_alone(self):
        self.assertFalse(self.decide(self.jobs(mine="in_progress"), 1, 900, False, "tart", 30))


class PullFlowTests(unittest.TestCase):
    def setUp(self):
        self.poller = Poller("unused-runner.tar.gz")
        self.poller.last_beat = 990.0
        self.poller.scanner.queued_hosted = lambda repo: [(5, "1970-01-01T00:00:00Z", 11)]
        self.commands = []

    def fake_gh(self, path, method="GET", fields=None):
        if path == "repos/o/r/actions/runs/11/jobs?filter=latest&per_page=100":
            return {"jobs": [{"id": 5, "status": "queued", "labels": ["macos-latest"]}]}
        if path == "repos/o/r/actions/runs/11":
            return {"status": "completed"}
        raise AssertionError(f"unexpected GitHub request: {method} {path}")

    def run_pull(self, mode="tart", rerun_rc=0):
        def fake_run(cmd, **_kwargs):
            self.commands.append(cmd)
            if cmd[:3] == ["gh", "variable", "get"]:
                return subprocess.CompletedProcess(cmd, 0, mode + "\n", "")
            rc = rerun_rc if cmd[:4] == ["gh", "api", "-X", "POST"] else 0
            return subprocess.CompletedProcess(cmd, rc, "", "rerun failed" if rc else "")

        namespace = Poller.pull_from_hosted.__globals__
        with (
            patch.dict(namespace, {"gh_json": self.fake_gh, "run": fake_run}),
            patch.object(M["time"], "time", return_value=1000.0),
            patch.object(M["time"], "sleep"),
        ):
            self.poller.pull_from_hosted("o/r")

    def test_cancels_then_reruns_the_whole_run_even_with_ci_vms_active(self):
        self.poller.active = {"ci-mac-x": {"repo": "o/r", "busy": True}}
        self.run_pull()
        self.assertIn(["gh", "run", "cancel", "11", "--repo", "o/r"], self.commands)
        self.assertIn(["gh", "api", "-X", "POST", "repos/o/r/actions/runs/11/rerun"], self.commands)
        self.assertIn(5, self.poller.pulled)

    def test_mac_not_taking_jobs_changes_nothing(self):
        self.run_pull(mode="hosted")
        self.assertFalse(any(c[:2] == ["gh", "run"] for c in self.commands))
        self.assertNotIn(5, self.poller.pulled)

    def test_failed_rerun_does_not_mark_job_as_moved(self):
        self.run_pull(rerun_rc=1)
        self.assertIn(["gh", "run", "cancel", "11", "--repo", "o/r"], self.commands)
        self.assertIn(["gh", "api", "-X", "POST", "repos/o/r/actions/runs/11/rerun"], self.commands)
        self.assertNotIn(5, self.poller.pulled)

    def test_stale_heartbeat_changes_nothing(self):
        self.poller.last_beat = 0.0
        self.run_pull()
        self.assertFalse(any(c[:2] == ["gh", "run"] for c in self.commands))


if __name__ == "__main__":
    unittest.main()


HOOK = ROOT / "deploy/mac-tart-runner/job-started-hook.sh"


def run_hook(
    event, payload, repo="o/r", tmp=None, path="/usr/bin:/bin:/usr/sbin:/sbin", shell=None
):
    env = {"PATH": path, "GITHUB_EVENT_NAME": event}
    if repo is not None:
        env["GITHUB_REPOSITORY"] = repo
    if payload is not None:
        f = Path(tmp) / "event.json"
        f.write_text(json.dumps(payload))
        env["GITHUB_EVENT_PATH"] = str(f)
    cmd = shell or ["/bin/sh"]
    return subprocess.run([*cmd, str(HOOK)], env=env, capture_output=True, text=True)


def pr(head):
    return {"pull_request": {"head": {"repo": head and {"full_name": head}}}}


class JobStartedHookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)

    def hook(self, event, payload, repo="o/r", path="/usr/bin:/bin:/usr/sbin:/sbin"):
        return run_hook(event, payload, repo, self.tmp, path)

    def test_without_plutil_the_python_fallback_decides_the_same_way(self):
        # A PATH with only python3 and the shell's basics, no plutil.
        bindir = Path(self.tmp) / "bin"
        bindir.mkdir()
        for tool in ("python3", "tr", "printf"):
            found = shutil.which(tool)
            if found:
                (bindir / tool).symlink_to(found)
        path = f"{bindir}:/bin"
        self.assertEqual(self.hook("pull_request", pr("someone/r"), path=path).returncode, 1)
        self.assertEqual(self.hook("pull_request", pr("o/r"), path=path).returncode, 0)

    def test_pull_request_from_a_fork_is_refused(self):
        r = self.hook("pull_request", pr("someone/r"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("someone/r", r.stderr)

    def test_the_runner_runs_the_hook_with_bash_e_and_the_answer_is_the_same(self):
        # The runner starts a hook as: bash --noprofile --norc -e -o pipefail <file>
        shell = ["/bin/bash", "--noprofile", "--norc", "-e", "-o", "pipefail"]
        for head, code in (("someone/r", 1), (None, 1), ("o/r", 0)):
            r = run_hook("pull_request", pr(head), "o/r", self.tmp, shell=shell)
            self.assertEqual(r.returncode, code, head)
            if code:
                self.assertIn("refusing", r.stderr, head)

    def test_pull_request_from_the_same_repository_runs(self):
        self.assertEqual(self.hook("pull_request", pr("o/r")).returncode, 0)

    def test_repository_names_compare_without_case(self):
        self.assertEqual(self.hook("pull_request", pr("O/R")).returncode, 0)

    def test_pull_request_whose_head_repository_is_gone_is_refused(self):
        self.assertEqual(self.hook("pull_request", pr(None)).returncode, 1)

    def test_pull_request_without_a_readable_event_file_is_refused(self):
        self.assertEqual(self.hook("pull_request", None).returncode, 1)

    def test_other_pull_request_events_are_checked_too(self):
        for event in ("pull_request_review", "pull_request_review_comment", "pull_request_target"):
            self.assertEqual(self.hook(event, pr("someone/r")).returncode, 1, event)

    def test_events_that_are_not_pull_requests_run(self):
        for event in ("push", "schedule", "workflow_dispatch"):
            self.assertEqual(self.hook(event, {"ref": "refs/heads/main"}).returncode, 0, event)

    def test_the_repository_comes_from_the_event_file_when_the_variable_is_missing(self):
        payload = {**pr("someone/r"), "repository": {"full_name": "someone/r"}}
        self.assertEqual(self.hook("pull_request", payload, repo=None).returncode, 0)
        payload = {**pr("someone/r"), "repository": {"full_name": "o/r"}}
        self.assertEqual(self.hook("pull_request", payload, repo=None).returncode, 1)


class FakeProc:
    def __init__(self, args, alive):
        self.args, self.alive = args, alive
        self.stdin = unittest.mock.MagicMock()
        self.stdout = []

    def poll(self):
        return None if self.alive else 0

    def terminate(self):
        self.alive = False


class ServeHookTests(unittest.TestCase):
    """Runs Poller.serve with the tart, guest and GitHub calls replaced, and looks at
    what it hands to the VM: the files it copies in and the command that starts the runner."""

    def serve(self, install_fails=False):
        guests, popens = [], []

        def fake_guest(name, script, **kw):
            stdin = kw.get("stdin")
            data = stdin.read() if hasattr(stdin, "read") else None
            guests.append((script, data))
            code = 1 if install_fails and "job-started.sh" in script else 0
            return subprocess.CompletedProcess([], code, stdout="", stderr="no")

        def fake_popen(args, **kw):
            popens.append(args)
            # the VM process stays up while it boots; the runner process ends at once
            return FakeProc(args, alive=args[:2] == ["tart", "run"])

        tgz = Path(tempfile.mkdtemp()) / "runner.tgz"
        tgz.write_bytes(b"runner")
        self.addCleanup(shutil.rmtree, tgz.parent)
        ok = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        patches = {
            "run": lambda *a, **k: ok,
            "guest": fake_guest,
            "gh_json": lambda *a, **k: {"encoded_jit_config": "CFG"},
            "remove_runner": lambda *a: None,
            "delete_vm": lambda *a: None,
            "log": lambda *a: None,
        }
        # run_path hands back a copy of the module's globals; the poller's own
        # functions look names up in these, so replace them here.
        live = M["Poller"].serve.__globals__
        saved = {k: live[k] for k in patches}
        live.update(patches)
        self.addCleanup(live.update, saved)
        with unittest.mock.patch.object(live["subprocess"], "Popen", fake_popen):
            M["Poller"](str(tgz)).serve("o/r", "ci-mac-20261211000000-1")
        return guests, popens

    def runner_start(self, popens):
        starts = [p for p in popens if p[:2] == ["tart", "exec"]]
        return starts[0][-1] if starts else None

    def test_the_hook_file_is_copied_in_and_the_runner_starts_with_it(self):
        guests, popens = self.serve()
        installs = [(sc, d) for sc, d in guests if "job-started.sh" in sc]
        self.assertEqual(len(installs), 1)
        self.assertEqual(installs[0][1], HOOK.read_bytes())
        start = self.runner_start(popens)
        self.assertIn('ACTIONS_RUNNER_HOOK_JOB_STARTED="$HOME/hooks/job-started.sh"', start)
        self.assertLess(start.index("ACTIONS_RUNNER_HOOK_JOB_STARTED"), start.index("run.sh"))
        # the file the runner is told to call is the file that was written
        self.assertIn("cat > $HOME/hooks/job-started.sh", installs[0][0])

    def test_no_runner_starts_when_the_hook_cannot_be_installed(self):
        _guests, popens = self.serve(install_fails=True)
        self.assertIsNone(self.runner_start(popens))

    def test_the_hook_file_is_next_to_the_poller(self):
        self.assertEqual(Path(M["HOOK_FILE"]), HOOK)
        self.assertTrue(HOOK.is_file())


class CancelSupersededTests(unittest.TestCase):
    def test_only_the_superseded_run_is_cancelled_through_the_api(self):
        gh = FakeGh(
            {"queued": [pr_run(7, "old"), pr_run(8, "new")]},
            {7: [job(70)], 8: [job(80)]},
            {5: pull("new")},
        )
        poller = M["Poller"]("unused.tgz")
        poller.scanner = JobScanner(gh)
        poller.scanner.queued("o/r")
        calls = []
        live = M["Poller"].cancel_superseded.__globals__
        saved = {k: live[k] for k in ("run", "log")}
        live["run"] = lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(
            cmd, 0, "", ""
        )
        live["log"] = lambda *_: None
        self.addCleanup(live.update, saved)
        poller.cancel_superseded("o/r")
        self.assertEqual(calls, [["gh", "api", "-X", "POST", "repos/o/r/actions/runs/7/cancel"]])
        self.assertNotIn(7, poller.scanner.pr_of)
        self.assertIn(8, poller.scanner.pr_of)


class PollOnceSupersededTests(unittest.TestCase):
    def poll(self, runs, pulls, jobs):
        gh = FakeGh({"queued": runs}, jobs, pulls)
        poller = M["Poller"]("unused.tgz")
        poller.scanner = JobScanner(gh)
        started, cancelled = [], []
        poller.heartbeat = lambda: None
        poller.release_hold = lambda repo: None
        poller.pull_from_hosted = lambda repo: None
        poller.serve = lambda repo, name: started.append((repo, name))

        def fake_run(cmd, **kw):
            cancelled.append(cmd[-1])
            return subprocess.CompletedProcess(cmd, 0, "", "")

        live = M["Poller"].poll_once.__globals__
        patches = {
            "run": fake_run,
            "log": lambda *_: None,
            "REPOS": ["o/r"],
            "running_macos_vms": lambda: 0,
            "free_pct": lambda: 90.0,
            "CI_MAX": 1,
        }
        saved = {k: live[k] for k in patches}
        live.update(patches)
        self.addCleanup(live.update, saved)
        with (
            unittest.mock.patch.object(live["time"], "sleep"),
            unittest.mock.patch.object(live["threading"].Thread, "start", lambda t: t.run()),
        ):
            poller.poll_once()
        return started, cancelled

    def test_no_vm_starts_for_a_run_that_was_just_cancelled(self):
        started, cancelled = self.poll([pr_run(7, "old")], {5: pull("new")}, {7: [job(70)]})
        self.assertEqual(cancelled, ["repos/o/r/actions/runs/7/cancel"])
        self.assertEqual(started, [])

    def test_a_vm_still_starts_for_the_current_run_next_to_a_cancelled_one(self):
        started, cancelled = self.poll(
            [pr_run(7, "old"), pr_run(8, "new")],
            {5: pull("new")},
            {7: [job(70)], 8: [job(80)]},
        )
        self.assertEqual(cancelled, ["repos/o/r/actions/runs/7/cancel"])
        self.assertEqual(len(started), 1)


class VanishedJobTests(unittest.TestCase):
    def test_a_job_cancelled_without_a_runner_is_described(self):
        line = M["describe_vanished"](
            {
                "id": 5,
                "name": "macos-signing-tests",
                "run_id": 9,
                "run_attempt": 2,
                "status": "completed",
                "conclusion": "cancelled",
                "created_at": "c",
                "completed_at": "d",
                "runner_name": None,
            }
        )
        for part in ("5", "macos-signing-tests", "run 9", "attempt 2", "cancelled", "d"):
            self.assertIn(part, line)

    def test_a_job_a_runner_took_is_not_reported(self):
        self.assertIsNone(M["describe_vanished"]({"id": 5, "runner_name": "ci-mac-1"}))

    def poll(self, first, second, jobs):
        calls = []

        class Scan:
            def __init__(s):
                s.gh = lambda path, **kw: jobs[int(path.rsplit("/", 1)[1])]
                s.batches = [first, second]

            def queued(s, repo):
                return s.batches.pop(0)

        poller = M["Poller"]("unused.tgz")
        poller.scanner = Scan()
        live = M["Poller"].report_vanished.__globals__
        saved = live["log"]
        live["log"] = calls.append
        self.addCleanup(live.__setitem__, "log", saved)
        poller.report_vanished("o/r", poller.scanner.queued("o/r"))
        poller.report_vanished("o/r", poller.scanner.queued("o/r"))
        return calls

    def test_only_the_job_that_vanished_unserved_is_logged(self):
        calls = self.poll(
            [(1, "t"), (2, "t"), (3, "t")],
            [(3, "t")],
            {
                1: {
                    "id": 1,
                    "name": "a",
                    "run_id": 7,
                    "status": "completed",
                    "conclusion": "cancelled",
                },
                2: {"id": 2, "name": "b", "runner_name": "ci-mac-1"},
            },
        )
        self.assertEqual(len(calls), 1)
        self.assertIn("queued job 1", calls[0])
        self.assertIn("o/r", calls[0])

    def test_nothing_is_logged_while_the_queue_only_grows(self):
        self.assertEqual(self.poll([(1, "t")], [(1, "t"), (2, "t")], {}), [])

    def test_a_job_that_cannot_be_read_is_still_noted(self):
        calls = self.poll([(1, "t")], [], {})
        self.assertEqual(len(calls), 1)
        self.assertIn("could not read", calls[0])

    def test_a_job_that_is_only_starting_is_not_reported(self):
        self.assertIsNone(
            M["describe_vanished"]({"id": 5, "status": "in_progress", "runner_name": None})
        )
        self.assertIsNone(M["describe_vanished"]({"id": 5, "status": "queued"}))


class PollOnceLaunchTests(unittest.TestCase):
    def poll(self, vanished_read, order=None):
        """One poll with a job that left the queue and one that is waiting."""
        poller = M["Poller"]("unused.tgz")
        started = []
        order = order if order is not None else []

        class Scan:
            def gh(s, path, **kw):
                return vanished_read(path)

            def queued(s, repo):
                return [(2, "t")]

            def superseded(s, repo):
                return []

        poller.scanner = Scan()
        poller.last_queued["o/r"] = {1}
        poller.heartbeat = lambda: None
        poller.release_hold = lambda repo: None
        poller.pull_from_hosted = lambda repo: None
        poller.serve = lambda repo, name: (started.append((repo, name)), order.append("serve"))
        logged = []
        live = M["Poller"].poll_once.__globals__
        patches = {
            "log": logged.append,
            "REPOS": ["o/r"],
            "running_macos_vms": lambda: 0,
            "free_pct": lambda: 90.0,
            "CI_MAX": 1,
        }
        saved = {k: live[k] for k in patches}
        live.update(patches)
        self.addCleanup(live.update, saved)
        with (
            unittest.mock.patch.object(live["time"], "sleep"),
            unittest.mock.patch.object(live["threading"].Thread, "start", lambda t: t.run()),
        ):
            poller.poll_once()
        return started, logged

    def test_a_failing_read_of_a_vanished_job_does_not_stop_a_vm_from_starting(self):
        def broken(path):
            raise RuntimeError("gh hung")

        started, logged = self.poll(broken)
        self.assertEqual(len(started), 1)
        self.assertTrue(any("could not read" in line for line in logged))

    def test_the_vanished_job_is_read_only_after_the_vm_was_started(self):
        order = []

        def read(path):
            order.append("read")
            return {"id": 1, "status": "completed", "conclusion": "cancelled"}

        self.poll(read, order)
        self.assertEqual(order, ["serve", "read"])

#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Ephemeral macOS CI runners in Tart VMs.

Polls repositories for queued workflow jobs that ask for LABEL. For each one
it clones a fresh VM from the base image, registers a single-use (JIT)
GitHub Actions runner inside it, waits for that one job to finish, then stops
and deletes the VM. Nothing from the host is shared into the VM.

Apple allows two macOS VMs at once on one Mac. CI uses at most CI_MAX of them
(default 1) and never starts a VM when two macOS VMs are already running, so
clean-VM proof runs always keep a slot.

The JIT runner config is a credential: it goes to the VM over the Tart guest
agent's stdin and is never logged, printed or written to disk on the host.
"""

import datetime
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time

REPOS = os.environ.get("MAC_CI_REPOS", "moonbase2090/lunatui").split(",")
LABEL = os.environ.get("MAC_CI_LABEL", "moonbase-mac-tart")
BASE = os.environ.get(
    "MAC_CI_BASE",
    "ghcr.io/cirruslabs/macos-tahoe-base@sha256:f747a1980f560701c3f91ea5559371df4d12d2ff78a4b0bf34ba2d48135bb51a",
)
CI_MAX = int(os.environ.get("MAC_CI_MAX", "1"))
MACOS_VM_LIMIT = 2
CPU = os.environ.get("MAC_CI_CPU", "8")
MEM_MB = os.environ.get("MAC_CI_MEM_MB", "12288")
PREFIX = "ci-mac-"
HEARTBEAT_S = int(os.environ.get("MAC_CI_HEARTBEAT_S", "120"))
BUSY_FALLBACK = os.environ.get("MAC_CI_BUSY_FALLBACK", "0") == "1"
HOSTED_WAIT_S = int(os.environ.get("MAC_CI_HOSTED_WAIT_S", "300"))
FALLBACK_WAIT_S = int(os.environ.get("MAC_CI_FALLBACK_WAIT_S", "600"))
ROUTE_JOB = "route-macos"
HEAD_TTL_S = 120  # how long a pull request's head commit is trusted before it is read again
# The job-started hook that refuses fork pull requests. It is copied into every
# VM before the runner starts; a VM that cannot take it is not used.
HOOK_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "job-started-hook.sh")
HOOK_DIR = "$HOME/hooks"
INSTALL_HOOK = (
    f"mkdir -p {HOOK_DIR} && cat > {HOOK_DIR}/job-started.sh && chmod 755 {HOOK_DIR}/job-started.sh"
)
START_RUNNER = (
    "read -r J; cd ~/runner && "
    f'ACTIONS_RUNNER_HOOK_JOB_STARTED="{HOOK_DIR}/job-started.sh" '
    'exec ./run.sh --jitconfig "$J"'
)
NAME_RE = re.compile(r"^ci-mac-\d{14}-\d+$")
POLL_S = int(os.environ.get("MAC_CI_POLL_S", "30"))
REAP_EVERY = 10  # polls
JOB_TIMEOUT_S = int(os.environ.get("MAC_CI_JOB_TIMEOUT_S", str(3 * 3600)))
IDLE_TIMEOUT_S = int(os.environ.get("MAC_CI_IDLE_TIMEOUT_S", "900"))
BOOT_TIMEOUT_S = 240
MIN_FREE_PCT = int(os.environ.get("MAC_CI_MIN_FREE_PCT", "12"))
STATE = os.environ.get(
    "MAC_CI_STATE", os.path.expanduser("~/Library/Application Support/moonbase-mac-ci")
)


class TartError(RuntimeError):
    pass


# ---------------------------------------------------------------- decisions


def plan_launches(queued, n_active, ci_max, macos_running, free_pct, min_free_pct):
    """How many new VMs to start this poll, and why not more.

    queued: queued LABEL jobs not already covered by a VM that is waiting for
    a job. n_active: all CI VMs this poller runs. macos_running: running macOS
    guests, or None when they could not be listed (then nothing starts).
    """
    if macos_running is None:
        return 0, "could not list VMs"
    if free_pct < min_free_pct:
        return 0, f"disk free {free_pct:.1f}% < {min_free_pct}%"
    want = len(queued)
    room_ci = max(0, ci_max - n_active)
    room_mac = max(0, MACOS_VM_LIMIT - macos_running)
    n = min(want, room_ci, room_mac)
    if want and not n:
        if not room_ci:
            return 0, "CI slots full"
        return 0, "two macOS VMs already running"
    return n, ""


def queued_without_waiters(queued, active_vms, repo):
    """Return queued job IDs not covered by idle VMs waiting for a job."""

    waiting_vms = sum(1 for vm in active_vms if vm["repo"] == repo and not vm["busy"])
    covered = min(max(0, waiting_vms), len(queued))
    return queued[covered:]


def count_macos(vms, os_of):
    """Running macOS guests. Linux guests do not count toward Apple's limit."""
    n = 0
    for v in vms:
        if v.get("State") != "running":
            continue
        if os_of(v["Name"]) != "linux":
            n += 1
    return n


def fallback_decision(run_jobs, job_id, waited_s, already_sent, limit_s=None):
    """Whether to cancel and re-run a run so its waiting macOS job goes hosted.

    run_jobs: the run's latest jobs. Never cancels a run in which any job has
    started, a job that is no longer queued, a job already moved once, or a job
    that has not waited long enough.
    """
    limit_s = FALLBACK_WAIT_S if limit_s is None else limit_s
    if already_sent or waited_s < limit_s:
        return False
    me = [j for j in run_jobs if j.get("id") == job_id]
    if not me or me[0].get("status") != "queued":
        return False
    return not any(j.get("status") == "in_progress" for j in run_jobs)


def pull_decision(run_jobs, job_id, waited_s, already_pulled, mode, beat_age_s, wait_s=None):
    """Whether to move a queued hosted macOS job to the Mac.

    The Mac being busy is not a reason to wait on hosted. It must be taking
    jobs: MAC_CI_RUNNER is "tart" and its heartbeat is fresh (6 minutes).
    """
    wait_s = HOSTED_WAIT_S if wait_s is None else wait_s
    if already_pulled or mode != "tart" or waited_s < wait_s:
        return False
    if beat_age_s is None or beat_age_s > 360:
        return False
    me = [j for j in run_jobs if j.get("id") == job_id]
    if not me or me[0].get("status") != "queued":
        return False
    labels = me[0].get("labels") or []
    if "self-hosted" in labels or "macos-latest" not in labels:
        return False
    return not any(j.get("status") == "in_progress" for j in run_jobs)


def parse_time(value):
    return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def is_ci_vm(name):
    return bool(NAME_RE.match(name))


# ---------------------------------------------------------------- process calls


def log(msg):
    sys.stdout.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {msg}\n")
    sys.stdout.flush()


def run(cmd, **kw):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, **kw)
    except (OSError, subprocess.SubprocessError) as e:
        return subprocess.CompletedProcess(cmd, 127, "", str(e))


def gh_json(path, method="GET", fields=None):
    cmd = ["gh", "api", "-X", method, path]
    stdin = None
    if fields is not None:
        cmd += ["--input", "-"]
        stdin = json.dumps(fields)
    r = run(cmd, input=stdin, timeout=60)
    if r.returncode:
        raise RuntimeError(f"gh api {method} {path} failed: {r.stderr.strip()[:200]}")
    return json.loads(r.stdout) if r.stdout.strip() else {}


def tart_vms():
    r = run(["tart", "list", "--format", "json"], timeout=30)
    if r.returncode:
        raise TartError(f"tart list failed: {r.stderr.strip()[:200]}")
    return json.loads(r.stdout)


def tart_os(name):
    r = run(["tart", "get", name, "--format", "json"], timeout=30)
    try:
        return json.loads(r.stdout).get("OS", "darwin")
    except (ValueError, AttributeError):
        return "darwin"  # unknown counts as macOS, the cautious side


def running_macos_vms():
    try:
        return count_macos(tart_vms(), tart_os)
    except (TartError, ValueError) as e:
        log(f"{e}; not starting VMs this poll")
        return None


def free_pct():
    st = os.statvfs(os.path.expanduser("~"))
    return 100.0 * st.f_bavail / st.f_blocks


def from_this_repo(run, repo):
    """True when the run's code comes from `repo` itself, not from a fork.

    A pull request from a fork runs in this repository with the fork's own
    workflow file, so the workflow cannot be trusted to keep its jobs off the
    Mac. This is the check a fork cannot edit. A run with no head repository is
    refused."""
    head = (run.get("head_repository") or {}).get("full_name") or ""
    return head.lower() == repo.lower()


def describe_vanished(job):
    """One log line for a job that was queued for the Mac and is now gone, or None
    when it was simply taken by a runner. A job that ended cancelled without ever
    having a runner was cancelled by someone or something other than the poller;
    the API does not say who, so the run and its triggering context are recorded."""
    if job.get("runner_name") or job.get("status") != "completed":
        return None  # taken by a runner, or just starting
    state = job.get("conclusion") or "unknown"
    return (
        f"queued job {job.get('id')} ({job.get('name')}) of run {job.get('run_id')} "
        f"attempt {job.get('run_attempt')} left the queue without a runner: {state}, "
        f"created {job.get('created_at')}, completed {job.get('completed_at')}"
    )


class JobScanner:
    """Finds queued LABEL jobs. Reads a run's jobs only when the run changed."""

    def __init__(self, gh=None):
        self.gh = gh or gh_json
        self.seen = {}  # run id -> (updated_at, [queued job ids])
        self.hosted = {}  # run id -> [(job id, created_at, run id)] queued on hosted macOS
        self.pr_of = {}  # run id -> (pull request number, head sha) for pull_request runs
        self.pr_heads = {}  # (repo, pull request number) -> (head sha, time read)

    def queued_hosted(self, repo):
        self.queued(repo)
        return [h for hs in self.hosted.values() for h in hs]

    def queued(self, repo):
        out, live = [], set()
        for status in ("queued", "in_progress"):
            runs = self.gh(f"repos/{repo}/actions/runs?status={status}&per_page=100").get(
                "workflow_runs", []
            )
            for wr in runs:
                if not from_this_repo(wr, repo):
                    continue
                live.add(wr["id"])
                prs = wr.get("pull_requests") or []
                if wr.get("event") == "pull_request" and prs and wr.get("head_sha"):
                    self.pr_of[wr["id"]] = (prs[0]["number"], wr["head_sha"])
                cached = self.seen.get(wr["id"])
                if cached and cached[0] == wr["updated_at"]:
                    out += cached[1]
                    continue
                jobs = self.gh(
                    f"repos/{repo}/actions/runs/{wr['id']}/jobs?filter=latest&per_page=100"
                ).get("jobs", [])
                routed = any(j.get("name") == ROUTE_JOB for j in jobs)
                ids = [
                    (j["id"], j.get("created_at") or wr.get("created_at"))
                    for j in jobs
                    if j.get("status") == "queued" and LABEL in (j.get("labels") or [])
                ]
                hosted = [
                    (j["id"], j.get("created_at") or wr.get("created_at"), wr["id"])
                    for j in jobs
                    if routed
                    and j.get("status") == "queued"
                    and "macos-latest" in (j.get("labels") or [])
                    and "self-hosted" not in (j.get("labels") or [])
                ]
                self.hosted[wr["id"]] = hosted
                self.seen[wr["id"]] = (wr["updated_at"], ids)
                out += ids
        for rid in list(self.seen):
            if rid not in live:
                del self.seen[rid]
                self.hosted.pop(rid, None)
                self.pr_of.pop(rid, None)
        return out

    def superseded(self, repo, now=None):
        """Run ids of pull request runs that still wait for the Mac although a newer
        commit has been pushed to the pull request. Nobody needs their result, and a
        runner takes whatever queued job GitHub offers it, so the only way to keep it
        from using the slot is to cancel the run. A pull request whose head cannot be
        read is left alone."""
        now = time.time() if now is None else now
        out = []
        for rid, (number, sha) in self.pr_of.items():
            if not self.seen.get(rid, (None, []))[1]:
                continue  # nothing of this run is queued for the Mac
            key = (repo, number)
            known = self.pr_heads.get(key)
            if known and known[0] == sha and now - known[1] <= HEAD_TTL_S:
                continue  # the run is for the head we read a moment ago
            # A different head is read again before anything is cancelled, so a
            # push that landed since the last read is never taken for a stale run.
            try:
                pr = self.gh(f"repos/{repo}/pulls/{number}")
            except Exception:
                continue
            if pr.get("state") != "open" or not (pr.get("head") or {}).get("sha"):
                continue
            self.pr_heads[key] = (pr["head"]["sha"], now)
            if pr["head"]["sha"] != sha:
                out.append(rid)
        return out


def guest(name, script, **kw):
    # Runs through the Tart guest agent, not ssh, so no login is involved.
    return subprocess.run(["tart", "exec", "-i", name, "/bin/sh", "-c", script], **kw)


def delete_vm(name):
    for _attempt in range(3):
        run(["tart", "stop", name, "--timeout", "30"], timeout=90)
        r = run(["tart", "delete", name], timeout=90)
        if r.returncode == 0:
            log(f"{name}: deleted")
            return True
        time.sleep(5)
    log(f"{name}: delete failed: {r.stderr.strip()[:200]}; the next reap retries it")
    return False


def remove_runner(repo, runner_name):
    try:
        for rn in gh_json(f"repos/{repo}/actions/runners?per_page=100").get("runners", []):
            if rn["name"] == runner_name:
                gh_json(f"repos/{repo}/actions/runners/{rn['id']}", method="DELETE")
    except Exception as e:  # best effort; JIT runners also expire on their own
        log(f"{runner_name}: runner cleanup: {e}")


# ---------------------------------------------------------------- poller


class Poller:
    def __init__(self, runner_tgz):
        self.runner_tgz = runner_tgz
        self.lock = threading.Lock()
        self.active = {}  # vm name -> {"repo", "busy": bool}
        self.stopping = threading.Event()
        self.scanner = JobScanner()
        self.last_beat = 0.0
        self.fallback_sent = set()
        self.pulled = set()
        self.hold_hosted_until = 0
        self.hold_runs = []
        self.wait_reasons = {}
        self.last_queued = {}  # repo -> ids of jobs queued for the Mac on the last poll

    def serve(self, repo, name):
        t0 = time.time()
        proc = None
        try:
            r = run(["tart", "clone", BASE, name], timeout=600)
            if r.returncode:
                raise RuntimeError(f"clone failed: {r.stderr.strip()[:200]}")
            r = run(["tart", "set", name, "--cpu", CPU, "--memory", MEM_MB], timeout=60)
            if r.returncode:
                raise RuntimeError(f"tart set failed: {r.stderr.strip()[:200]}")
            # No --dir: nothing from the host is shared into the VM.
            proc = subprocess.Popen(
                ["tart", "run", name, "--no-graphics"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            deadline = time.time() + BOOT_TIMEOUT_S
            while True:
                if proc.poll() is not None:
                    raise RuntimeError("VM exited during boot (VM limit reached?)")
                try:
                    ok = guest(
                        name, "true", capture_output=True, stdin=subprocess.DEVNULL, timeout=20
                    )
                    if ok.returncode == 0:
                        break
                except subprocess.TimeoutExpired:
                    pass
                if time.time() > deadline:
                    raise RuntimeError("guest agent never came up")
                time.sleep(2)
            log(f"{name}: booted in {time.time() - t0:.0f}s")
            with open(self.runner_tgz, "rb") as f:
                r = guest(
                    name,
                    "rm -rf ~/runner && mkdir -p ~/runner && tar -xzf - -C ~/runner",
                    stdin=f,
                    capture_output=True,
                    timeout=300,
                )
            if r.returncode:
                raise RuntimeError(f"runner copy failed: {r.stderr[:200]!r}")
            with open(HOOK_FILE, "rb") as f:
                r = guest(name, INSTALL_HOOK, stdin=f, capture_output=True, timeout=60)
            if r.returncode:
                raise RuntimeError(f"hook install failed: {r.stderr[:200]!r}")
            jit = gh_json(
                f"repos/{repo}/actions/runners/generate-jitconfig",
                method="POST",
                fields={
                    "name": name,
                    "runner_group_id": 1,
                    "labels": ["self-hosted", "macOS", "ARM64", LABEL],
                    "work_folder": "_work",
                },
            )
            cfg = jit.pop("encoded_jit_config")
            log(f"{name}: registered single-use runner for {repo}")
            p = subprocess.Popen(
                [
                    "tart",
                    "exec",
                    "-i",
                    name,
                    "/bin/sh",
                    "-c",
                    START_RUNNER,
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            p.stdin.write(cfg + "\n")
            p.stdin.close()
            cfg = None
            got_job = threading.Event()

            def reader():
                for line in p.stdout:
                    line = line.rstrip()
                    if "Running job:" in line:
                        got_job.set()
                        with self.lock:
                            if name in self.active:
                                self.active[name]["busy"] = True
                    if any(k in line for k in ("Running job:", "completed with result")):
                        log(f"{name}: {line[-160:]}")

            threading.Thread(target=reader, daemon=True).start()
            start = time.time()
            while p.poll() is None:
                if self.stopping.is_set():
                    p.terminate()
                    break
                el = time.time() - start
                if not got_job.is_set() and el > IDLE_TIMEOUT_S:
                    log(f"{name}: no job after {IDLE_TIMEOUT_S}s, giving up")
                    p.terminate()
                    break
                if el > JOB_TIMEOUT_S:
                    log(f"{name}: job timeout")
                    p.terminate()
                    break
                time.sleep(5)
            log(f"{name}: runner exited after {time.time() - t0:.0f}s total")
        except Exception as e:
            log(f"{name}: failed: {e}")
        finally:
            try:
                remove_runner(repo, name)
                if proc and proc.poll() is None:
                    proc.terminate()
                delete_vm(name)
            except Exception as e:
                log(f"{name}: cleanup error: {e}; the next reap retries it")
            finally:
                with self.lock:
                    self.active.pop(name, None)

    def reap_orphans(self):
        with self.lock:
            mine = set(self.active)
        try:
            vms = tart_vms()
        except (TartError, ValueError) as e:
            log(f"reap skipped: {e}")
            return
        for v in vms:
            if is_ci_vm(v["Name"]) and v["Name"] not in mine:
                log(f"{v['Name']}: left over, deleting")
                delete_vm(v["Name"])

    def set_var(self, name, value):
        for repo in REPOS:
            r = run(["gh", "variable", "set", name, "--repo", repo, "--body", value], timeout=60)
            if r.returncode:
                log(f"{repo}: could not set {name}: {r.stderr.strip()[:200]}")
                return False
        return True

    def set_switch(self, value):
        """Returns True when every repository now has the value."""
        # New macOS jobs go to the Mac only while MAC_CI_RUNNER is "tart" and
        # MAC_CI_HEARTBEAT is recent. Any other value sends them to GitHub-hosted.
        if os.environ.get("MAC_CI_MANAGE_SWITCH", "1") != "1":
            return False
        ok = self.set_var("MAC_CI_RUNNER", value)
        if ok:
            log(f"MAC_CI_RUNNER={value}")
        return ok

    def heartbeat(self):
        # Written every HEARTBEAT_S. If it stops (Mac off, asleep, logged out,
        # poller dead), the routing job sends new macOS jobs to GitHub-hosted.
        if time.time() - self.last_beat < HEARTBEAT_S:
            return
        if self.set_var("MAC_CI_HEARTBEAT", str(int(time.time()))):
            self.last_beat = time.time()

    def release_hold(self, repo):
        if not self.hold_hosted_until:
            return
        if time.time() < self.hold_hosted_until and not self.routing_done(repo):
            return
        self.hold_hosted_until = 0
        self.set_switch("tart")

    def fall_back(self, repo, demand):
        """Move a macOS job that waited too long for the Mac to GitHub-hosted.

        Its run is cancelled and only its cancelled or failed jobs are re-run.
        A run is left alone while any of its jobs is running. The switch stays
        on hosted until the re-run's routing job has finished.
        """
        now = time.time()
        for job_id, created in demand:
            if job_id in self.fallback_sent or not created:
                continue
            waited = now - parse_time(created)
            if waited < FALLBACK_WAIT_S:
                continue
            try:
                job = gh_json(f"repos/{repo}/actions/jobs/{job_id}")
                run_id = job["run_id"]
                run_jobs = gh_json(
                    f"repos/{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100"
                ).get("jobs", [])
                if not fallback_decision(run_jobs, job_id, waited, job_id in self.fallback_sent):
                    continue  # job started, left the queue, or its run is still active
                if not self.set_switch("hosted"):
                    log(f"{repo}: could not switch to hosted; not moving job {job_id}")
                    continue
                self.hold_hosted_until = time.time() + 20 * 60
                self.hold_runs = []
                c = run(["gh", "run", "cancel", str(run_id), "--repo", repo], timeout=60)
                done = False
                for i in range(45):
                    if gh_json(f"repos/{repo}/actions/runs/{run_id}").get("status") == "completed":
                        done = True
                        break
                    if i == 0 and c.returncode:
                        break
                    if i % 5 == 4:
                        self.last_beat = 0.0
                        self.heartbeat()
                    time.sleep(4)
                if not done:
                    log(f"{repo}: run {run_id} did not cancel; leaving it")
                    self.hold_hosted_until = 0
                    self.set_switch("tart")
                    return
                # A full re-run, not rerun-failed-jobs: the routing job already
                # passed with "mac", and re-running only failed jobs keeps that
                # output, which would send the macOS leg back to the Mac.
                r = run(
                    ["gh", "api", "-X", "POST", f"repos/{repo}/actions/runs/{run_id}/rerun"],
                    timeout=60,
                )
                if r.returncode:
                    raise RuntimeError(f"rerun of {run_id} failed: {r.stderr.strip()[:200]}")
                self.fallback_sent.add(job_id)
                time.sleep(5)
                latest = gh_json(f"repos/{repo}/actions/runs/{run_id}")
                self.hold_runs = [(run_id, latest.get("run_attempt", 1))]
                log(
                    f"{repo}: job {job_id} waited {waited / 60:.0f} min for the Mac; re-ran run {run_id} for GitHub-hosted"
                )
            except Exception as e:
                log(f"{repo}: fallback for job {job_id} failed: {e}")
                self.hold_hosted_until = 0
                self.set_switch("tart")
            return  # one at a time

    def routing_done(self, repo):
        for run_id, attempt in getattr(self, "hold_runs", []):
            try:
                jobs = gh_json(
                    f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100"
                ).get("jobs", [])
            except Exception:
                return False
            route = [j for j in jobs if j.get("name") == ROUTE_JOB]
            if not route:
                # Older workflow without the routing job: done once the macOS job started elsewhere.
                mac = [j for j in jobs if j.get("name") == "test (macos-latest)"]
                if mac and mac[0].get("status") != "queued":
                    continue
                return False
            if route[0].get("status") != "completed":
                return False
        return True

    def pull_from_hosted(self, repo):
        """Move a hosted macOS job that waited 5 minutes or more to the Mac.

        The Mac is the preferred macOS runner. The job is queued on the Mac
        behind whatever VM is running; the CI VM cap and the two-VM macOS limit
        still decide when it starts. Only when the Mac is reporting in
        (MAC_CI_RUNNER is tart and the heartbeat is fresh), the run has the
        routing job, and nothing in the run is running. The run is cancelled
        and re-run whole, so the routing job picks the Mac.
        """
        try:
            hosted = self.scanner.queued_hosted(repo)
        except Exception as e:
            log(f"{repo}: hosted scan failed: {e}")
            return
        now = time.time()
        due = [
            h
            for h in hosted
            if h[1] and now - parse_time(h[1]) >= HOSTED_WAIT_S and h[0] not in self.pulled
        ]
        if not due:
            return
        mode = run(
            ["gh", "variable", "get", "MAC_CI_RUNNER", "--repo", repo], timeout=60
        ).stdout.strip()
        beat_age = now - self.last_beat if self.last_beat else None
        for job_id, created, run_id in sorted(due, key=lambda h: h[1]):
            try:
                run_jobs = gh_json(
                    f"repos/{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100"
                ).get("jobs", [])
                waited = now - parse_time(created)
                if not pull_decision(
                    run_jobs, job_id, waited, job_id in self.pulled, mode, beat_age
                ):
                    continue
                c = run(["gh", "run", "cancel", str(run_id), "--repo", repo], timeout=60)
                done = False
                for i in range(45):
                    if gh_json(f"repos/{repo}/actions/runs/{run_id}").get("status") == "completed":
                        done = True
                        break
                    if i == 0 and c.returncode:
                        break
                    if i % 5 == 4:
                        self.last_beat = 0.0
                        self.heartbeat()
                    time.sleep(4)
                if not done:
                    log(f"{repo}: run {run_id} did not cancel; leaving it")
                    return
                r = run(
                    ["gh", "api", "-X", "POST", f"repos/{repo}/actions/runs/{run_id}/rerun"],
                    timeout=60,
                )
                if r.returncode:
                    log(f"{repo}: rerun of {run_id} failed: {r.stderr.strip()[:200]}")
                else:
                    self.pulled.add(job_id)
                    log(
                        f"{repo}: job {job_id} waited {waited / 60:.0f} min for a hosted macOS runner; re-ran run {run_id} for the Mac"
                    )
            except Exception as e:
                log(f"{repo}: moving job {job_id} to the Mac failed: {e}")
            return  # one at a time

    def report_vanished(self, repo, queued):
        """Logs every job that was queued for the Mac on the last poll and is no
        longer, unless a runner took it."""
        now = {q[0] for q in queued}
        gone = self.last_queued.get(repo, set()) - now
        self.last_queued[repo] = now
        for job_id in sorted(gone):
            try:
                line = describe_vanished(self.scanner.gh(f"repos/{repo}/actions/jobs/{job_id}"))
            except Exception as e:
                line = f"queued job {job_id} left the queue; could not read it: {e}"
            if line:
                log(f"{repo}: {line}")

    def cancel_superseded(self, repo):
        """Cancels superseded runs. Returns the ids of their queued jobs, so the
        caller does not start a VM for them."""
        dropped = set()
        for rid in self.scanner.superseded(repo):
            r = run(
                ["gh", "api", "-X", "POST", f"repos/{repo}/actions/runs/{rid}/cancel"], timeout=60
            )
            if r.returncode:
                log(f"{repo}: cancel of superseded run {rid} failed: {r.stderr.strip()[:200]}")
            else:
                log(f"{repo}: cancelled run {rid}, its pull request has a newer commit")
                dropped.update(j[0] for j in self.scanner.seen.get(rid, (None, []))[1])
                self.scanner.seen.pop(rid, None)
                self.scanner.pr_of.pop(rid, None)
        return dropped

    def poll_once(self):
        self.heartbeat()
        for repo in REPOS:
            queued = self.scanner.queued(repo)
            dropped = self.cancel_superseded(repo)
            queued = [q for q in queued if q[0] not in dropped]
            with self.lock:
                active_vms = [dict(vm) for vm in self.active.values()]
                n_active = len(self.active)
            demand = queued_without_waiters(queued, active_vms, repo)
            mac = running_macos_vms() if demand else 0
            n, why = plan_launches(
                [d[0] for d in demand], n_active, CI_MAX, mac, free_pct(), MIN_FREE_PCT
            )
            msg = f"{len(demand)} job(s) waiting: {why}" if why else ""
            if msg and msg != self.wait_reasons.get(repo):
                log(f"{repo}: {msg}")
            if msg:
                self.wait_reasons[repo] = msg
            else:
                self.wait_reasons.pop(repo, None)
            self.release_hold(repo)
            if BUSY_FALLBACK and not self.hold_hosted_until and why and demand:
                self.fall_back(repo, demand)
            self.pull_from_hosted(repo)
            for _ in range(n):
                name = f"{PREFIX}{time.strftime('%Y%m%d%H%M%S')}-{len(self.active)}{int(time.time()) % 1000}"
                with self.lock:
                    self.active[name] = {"repo": repo, "busy": False}
                threading.Thread(target=self.serve, args=(repo, name), daemon=True).start()
                time.sleep(1.1)
            # After launching, so a slow read can never hold up job pickup.
            self.report_vanished(repo, queued)

    def main(self):
        os.makedirs(STATE, exist_ok=True)
        signal.signal(signal.SIGTERM, lambda *_: self.stopping.set())
        signal.signal(signal.SIGINT, lambda *_: self.stopping.set())
        log(f"start: repos={REPOS} label={LABEL} ci_max={CI_MAX} base={BASE.split('@')[0]}")
        self.reap_orphans()
        self.set_switch("tart")
        polls = 0
        while not self.stopping.is_set():
            try:
                with open(os.path.join(STATE, "heartbeat"), "w") as f:
                    f.write(str(int(time.time())))
                self.poll_once()
                polls += 1
                if polls % REAP_EVERY == 0:
                    self.reap_orphans()
            except Exception as e:
                log(f"poll error: {e}")
            self.stopping.wait(POLL_S)
        log("stopping: sending new macOS jobs back to GitHub-hosted runners, cleaning up VMs")
        self.set_switch("hosted")
        deadline = time.time() + 120
        while self.active and time.time() < deadline:
            time.sleep(2)
        self.reap_orphans()


if __name__ == "__main__":
    Poller(os.environ["MAC_CI_RUNNER_TGZ"]).main()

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


class JobScanner:
    """Finds queued LABEL jobs. Reads a run's jobs only when the run changed."""

    def __init__(self, gh=None):
        self.gh = gh or gh_json
        self.seen = {}  # run id -> (updated_at, [queued job ids])

    def queued(self, repo):
        out, live = [], set()
        for status in ("queued", "in_progress"):
            runs = self.gh(f"repos/{repo}/actions/runs?status={status}&per_page=100").get(
                "workflow_runs", []
            )
            for wr in runs:
                live.add(wr["id"])
                cached = self.seen.get(wr["id"])
                if cached and cached[0] == wr["updated_at"]:
                    out += cached[1]
                    continue
                jobs = self.gh(
                    f"repos/{repo}/actions/runs/{wr['id']}/jobs?filter=latest&per_page=100"
                ).get("jobs", [])
                ids = [
                    j["id"]
                    for j in jobs
                    if j.get("status") == "queued" and LABEL in (j.get("labels") or [])
                ]
                self.seen[wr["id"]] = (wr["updated_at"], ids)
                out += ids
        for rid in list(self.seen):
            if rid not in live:
                del self.seen[rid]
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
        self.wait_reasons = {}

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
                    'read -r J; cd ~/runner && exec ./run.sh --jitconfig "$J"',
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

    def set_switch(self, value):
        # The workflow sends macOS jobs here only while MAC_CI_RUNNER is "tart".
        if os.environ.get("MAC_CI_MANAGE_SWITCH", "1") != "1":
            return
        for repo in REPOS:
            r = run(
                ["gh", "variable", "set", "MAC_CI_RUNNER", "--repo", repo, "--body", value],
                timeout=60,
            )
            log(
                f"{repo}: MAC_CI_RUNNER={value}"
                if r.returncode == 0
                else f"{repo}: could not set MAC_CI_RUNNER: {r.stderr.strip()[:200]}"
            )

    def poll_once(self):
        for repo in REPOS:
            queued = self.scanner.queued(repo)
            with self.lock:
                # Snapshot the busy flags so the pure allocation decision is stable.
                active_vms = [dict(vm) for vm in self.active.values()]
                n_active = len(self.active)
            demand = queued_without_waiters(queued, active_vms, repo)
            mac = running_macos_vms() if demand else 0
            n, why = plan_launches(demand, n_active, CI_MAX, mac, free_pct(), MIN_FREE_PCT)
            if why:
                if self.wait_reasons.get(repo) != why:
                    log(f"{repo}: {len(demand)} job(s) waiting: {why}")
                self.wait_reasons[repo] = why
            else:
                self.wait_reasons.pop(repo, None)
            for _ in range(n):
                name = f"{PREFIX}{time.strftime('%Y%m%d%H%M%S')}-{len(self.active)}{int(time.time()) % 1000}"
                with self.lock:
                    self.active[name] = {"repo": repo, "busy": False}
                threading.Thread(target=self.serve, args=(repo, name), daemon=True).start()
                time.sleep(1.1)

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

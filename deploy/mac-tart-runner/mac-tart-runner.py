#!/usr/bin/env python3
"""Ephemeral macOS CI runners in Tart VMs.

Polls a repository for queued workflow jobs that ask for LABEL. For each one
it clones a fresh VM from the base image, registers a single-use (JIT)
GitHub Actions runner inside it, waits for that one job to finish, then stops
and deletes the VM. Nothing from the host is mounted into the VM.

Apple allows two macOS VMs at once on one Mac. CI uses at most CI_MAX of them
(default 1) and never starts a VM when two macOS VMs are already running, so
clean-VM proof runs always keep a slot.

The JIT runner config is a credential: it goes to the VM over the guest agent's stdin and
is never logged, printed or written to disk on the host.
"""
import json, os, signal, subprocess, sys, threading, time

REPOS = os.environ.get("MAC_CI_REPOS", "moonbase2090/lunatui").split(",")
LABEL = os.environ.get("MAC_CI_LABEL", "moonbase-mac-tart")
BASE = os.environ.get("MAC_CI_BASE", "ghcr.io/cirruslabs/macos-tahoe-base@sha256:f747a1980f560701c3f91ea5559371df4d12d2ff78a4b0bf34ba2d48135bb51a")
CI_MAX = int(os.environ.get("MAC_CI_MAX", "1"))
MACOS_VM_LIMIT = 2
CPU = os.environ.get("MAC_CI_CPU", "8")
MEM_MB = os.environ.get("MAC_CI_MEM_MB", "12288")
PREFIX = "ci-mac-"
POLL_S = int(os.environ.get("MAC_CI_POLL_S", "30"))
JOB_TIMEOUT_S = int(os.environ.get("MAC_CI_JOB_TIMEOUT_S", str(3 * 3600)))
IDLE_TIMEOUT_S = int(os.environ.get("MAC_CI_IDLE_TIMEOUT_S", "900"))
MIN_FREE_PCT = int(os.environ.get("MAC_CI_MIN_FREE_PCT", "12"))
HOME = os.path.expanduser("~")
STATE = os.environ.get("MAC_CI_STATE", os.path.join(HOME, "Library/Application Support/moonbase-mac-ci"))
RUNNER_TGZ = os.environ["MAC_CI_RUNNER_TGZ"]  # actions-runner-osx-arm64-<ver>.tar.gz on the host

lock = threading.Lock()
active = {}        # vm name -> {"repo":..., "started":..., "job": job id it was launched for}
served_jobs = set()
stopping = threading.Event()


def log(msg):
    print(time.strftime("%Y-%m-%dT%H:%M:%S%z"), msg, flush=True)


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def gh_json(path, method="GET", fields=None):
    cmd = ["gh", "api", "-X", method, path]
    stdin = None
    if fields is not None:
        cmd += ["--input", "-"]
        stdin = json.dumps(fields)
    r = run(cmd, input=stdin)
    if r.returncode:
        raise RuntimeError(f"gh api {method} {path} failed: {r.stderr.strip()[:200]}")
    return json.loads(r.stdout) if r.stdout.strip() else {}


def tart_vms():
    r = run(["tart", "list", "--format", "json"])
    return json.loads(r.stdout) if r.returncode == 0 else []


def running_macos_vms():
    # Only macOS guests count toward Apple's two-VM limit; Linux guests do not.
    n = 0
    for v in tart_vms():
        if v.get("State") != "running":
            continue
        r = run(["tart", "get", v["Name"], "--format", "json"])
        try:
            os_name = json.loads(r.stdout).get("OS", "darwin")
        except ValueError:
            os_name = "darwin"  # unknown counts, to err toward caution
        if os_name != "linux":
            n += 1
    return n


def free_pct():
    st = os.statvfs(HOME)
    return 100.0 * st.f_bavail / st.f_blocks


def queued_jobs(repo):
    out = []
    for status in ("queued", "in_progress"):
        runs = gh_json(f"repos/{repo}/actions/runs?status={status}&per_page=50").get("workflow_runs", [])
        for wr in runs:
            jobs = gh_json(f"repos/{repo}/actions/runs/{wr['id']}/jobs?filter=latest&per_page=100").get("jobs", [])
            for j in jobs:
                if j.get("status") == "queued" and LABEL in (j.get("labels") or []):
                    out.append(j["id"])
    return out


def guest(name, script, **kw):
    # Runs through the Tart guest agent, not ssh, so no login is involved.
    return subprocess.run(["tart", "exec", "-i", name, "/bin/sh", "-c", script], **kw)


def delete_vm(name):
    run(["tart", "stop", name, "--timeout", "30"])
    r = run(["tart", "delete", name])
    log(f"{name}: deleted" if r.returncode == 0 else f"{name}: delete failed: {r.stderr.strip()[:200]}")


def remove_runner(repo, runner_name):
    try:
        for rn in gh_json(f"repos/{repo}/actions/runners?per_page=100").get("runners", []):
            if rn["name"] == runner_name:
                gh_json(f"repos/{repo}/actions/runners/{rn['id']}", method="DELETE")
    except Exception as e:  # best effort; JIT runners also expire on their own
        log(f"{runner_name}: runner cleanup: {e}")


def serve(repo, job_id, name):
    t0 = time.time()
    proc = None
    try:
        r = run(["tart", "clone", BASE, name])
        if r.returncode:
            raise RuntimeError(f"clone failed: {r.stderr.strip()[:200]}")
        run(["tart", "set", name, "--cpu", CPU, "--memory", MEM_MB])
        # No --dir: nothing from the host is shared into the VM.
        proc = subprocess.Popen(["tart", "run", name, "--no-graphics"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(90):
            if proc.poll() is not None:
                raise RuntimeError("VM exited during boot")
            if guest(name, "true", capture_output=True, stdin=subprocess.DEVNULL, timeout=20).returncode == 0:
                break
            time.sleep(2)
        else:
            raise RuntimeError("guest agent never came up")
        log(f"{name}: booted in {time.time()-t0:.0f}s")
        with open(RUNNER_TGZ, "rb") as f:
            r = guest(name, "rm -rf ~/runner && mkdir -p ~/runner && tar -xzf - -C ~/runner", stdin=f, capture_output=True)
        if r.returncode:
            raise RuntimeError(f"runner copy failed: {r.stderr[:200]!r}")
        jit = gh_json(f"repos/{repo}/actions/runners/generate-jitconfig", method="POST",
                      fields={"name": name, "runner_group_id": 1, "labels": ["self-hosted", "macOS", "ARM64", LABEL], "work_folder": "_work"})
        cfg = jit["encoded_jit_config"]
        del jit
        log(f"{name}: registered single-use runner for {repo} (job {job_id})")
        with lock:
            active[name]["registered"] = time.time()
        p = subprocess.Popen(["tart", "exec", "-i", name, "/bin/sh", "-c",
                              'read -r J; cd ~/runner && exec ./run.sh --jitconfig "$J"'],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, bufsize=1)
        p.stdin.write(cfg + "\n"); p.stdin.close()
        cfg = None
        got_job = threading.Event()

        def reader():
            for line in p.stdout:
                line = line.rstrip()
                if "Running job:" in line:
                    got_job.set()
                if any(k in line for k in ("Running job:", "completed with result", "Listening for Jobs")):
                    log(f"{name}: {line[-160:]}")
        threading.Thread(target=reader, daemon=True).start()
        start = time.time()
        while p.poll() is None:
            if stopping.is_set():
                p.terminate(); break
            el = time.time() - start
            if not got_job.is_set() and el > IDLE_TIMEOUT_S:
                log(f"{name}: no job after {IDLE_TIMEOUT_S}s, giving up"); p.terminate(); break
            if el > JOB_TIMEOUT_S:
                log(f"{name}: job timeout"); p.terminate(); break
            time.sleep(5)
        log(f"{name}: runner exited rc={p.returncode} after {time.time()-t0:.0f}s total")
    except Exception as e:
        log(f"{name}: failed: {e}; the job will be retried on the next poll")
        served_jobs.discard(job_id)
    finally:
        remove_runner(repo, name)
        if proc and proc.poll() is None:
            proc.terminate()
        delete_vm(name)
        with lock:
            active.pop(name, None)


def reap_orphans():
    with lock:
        mine = set(active)
    for v in tart_vms():
        if v["Name"].startswith(PREFIX) and v["Name"] not in mine:
            log(f"{v['Name']}: orphan from an earlier run, deleting")
            delete_vm(v["Name"])


def set_switch(value):
    # The workflow sends macOS jobs here only while MAC_CI_RUNNER is "tart".
    # Any other value sends them to GitHub-hosted runners.
    if os.environ.get("MAC_CI_MANAGE_SWITCH", "1") != "1":
        return
    for repo in REPOS:
        r = run(["gh", "variable", "set", "MAC_CI_RUNNER", "--repo", repo, "--body", value])
        log(f"{repo}: MAC_CI_RUNNER={value}" if r.returncode == 0 else f"{repo}: could not set MAC_CI_RUNNER: {r.stderr.strip()[:200]}")


def main():
    os.makedirs(STATE, exist_ok=True)
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    signal.signal(signal.SIGINT, lambda *_: stopping.set())
    log(f"start: repos={REPOS} label={LABEL} ci_max={CI_MAX} base={BASE.split('@')[0]}")
    reap_orphans()
    set_switch("tart")
    while not stopping.is_set():
        try:
            with open(os.path.join(STATE, "heartbeat"), "w") as f:
                f.write(str(int(time.time())))
            for repo in REPOS:
                for job_id in queued_jobs(repo):
                    if job_id in served_jobs:
                        continue
                    with lock:
                        n_ci = len(active)
                    if n_ci >= CI_MAX:
                        break
                    if running_macos_vms() >= MACOS_VM_LIMIT:
                        log("two macOS VMs already running (proof runs?), waiting"); break
                    if free_pct() < MIN_FREE_PCT:
                        log(f"disk free {free_pct():.1f}% < {MIN_FREE_PCT}%, not starting a VM"); break
                    served_jobs.add(job_id)
                    name = f"{PREFIX}{time.strftime('%Y%m%d%H%M%S')}-{job_id % 100000}"
                    with lock:
                        active[name] = {"repo": repo, "job": job_id, "started": time.time()}
                    threading.Thread(target=serve, args=(repo, job_id, name), daemon=True).start()
                    time.sleep(2)
        except Exception as e:
            log(f"poll error: {e}")
        stopping.wait(POLL_S)
    log("stopping: sending new macOS jobs back to GitHub-hosted runners, cleaning up VMs")
    set_switch("hosted")
    deadline = time.time() + 120
    while active and time.time() < deadline:
        time.sleep(2)
    reap_orphans()


if __name__ == "__main__":
    main()

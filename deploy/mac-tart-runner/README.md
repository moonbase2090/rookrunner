# macOS CI in single-use Tart VMs

Rookrunner workers run Linux and Windows jobs in containers. macOS jobs need a
macOS kernel, so this directory runs them a different way: one GitHub Actions
runner per job, inside a fresh Tart VM on a Mac, deleted when the job ends.

## How it works

`mac-tart-runner.py` runs on the Mac as a LaunchAgent. Every 30 seconds it
looks for queued jobs in the configured repositories that ask for the
`moonbase-mac-tart` label. For each job it:

1. clones a VM from the base image with `tart clone` (copy on write, so the
   base image is never changed),
2. boots it headless with no shared folders, no host Docker socket and no
   host secrets,
3. copies the Actions runner in through the Tart guest agent,
4. asks GitHub for a single-use (JIT) runner config scoped to that one
   repository and passes it to the runner over stdin, so it never appears in a
   host process list, log or file,
5. waits for the one job to finish (or 15 minutes with no job, or 3 hours in
   total), then removes the runner, stops the VM and deletes it.

VMs left behind by a crash or a failed delete are deleted on the next start
and every few minutes while it runs. Only names that match the poller's own
pattern are touched. Nothing is reused between jobs.

What the VM can and cannot reach:

- Inside the VM, the runner gets the single-use config as a command-line
  argument, so a job step could read it. It is already registered and good
  for that one job, so this exposes nothing new.
- The VM uses Tart's default shared network. It can reach the internet and
  the Mac's local network, like any machine on that network. It has no host
  folders, keys or sockets. Tart's softnet mode could narrow the network
  later.

## Sharing the Mac with other VMs

Apple allows two macOS VMs at once on one Mac. CI uses at most `MAC_CI_MAX`
of them (default 1), and it never starts a VM when two are already running.
That always leaves a slot for clean-VM proof runs. When proofs fill both
slots, CI jobs wait in the queue until one ends. The poller also refuses to
start a VM when free disk is under `MAC_CI_MIN_FREE_PCT` (default 12).

## Workflow side and fallback

A workflow opts in per job:

```yaml
runs-on: ${{ matrix.os == 'macos-latest' && vars.MAC_CI_RUNNER == 'tart' && (github.event_name != 'pull_request' || github.event.pull_request.head.repo.full_name == github.repository) && fromJSON('["self-hosted","moonbase-mac-tart"]') || matrix.os }}
```

The job name stays the same, so status checks keep their names. Pull
requests from forks use GitHub-hosted runners. The workflow guard is not
what keeps them off the Mac, because a fork's pull request runs the fork's own
workflow file. The poller adds a check a fork cannot edit: it ignores every run
whose head repository is not the repository it serves, so such a run does not
make it start a VM and does not make it move a hosted job to the Mac. This
limits what the poller starts. A started runner still takes any queued job
with its label, so the job-started hook described under "Fork pull requests"
below is what refuses a fork's job on the VM itself.

The poller sets the repository variable `MAC_CI_RUNNER` to `tart` when it
starts and to `hosted` when it stops cleanly, so new runs go back to
GitHub-hosted Macs while it is down. A job that was already queued for the Mac
keeps waiting for it; re-run it after the poller is back, or after changing
the variable. If the Mac goes offline without a clean stop, set the variable
to `hosted` by hand: `gh variable set MAC_CI_RUNNER --repo OWNER/REPO --body hosted`.

## Fallback to GitHub-hosted runners

The workflow's routing job sends a new macOS job to the Mac only while
`MAC_CI_RUNNER` is `tart` and `MAC_CI_HEARTBEAT` was written in the last 6
minutes. The poller writes the heartbeat every 2 minutes. If the Mac is off,
asleep, logged out, or the poller is not running, the heartbeat goes stale and
new jobs use GitHub-hosted macOS.

The Mac is preferred. A job that has waited 5 minutes for a GitHub-hosted
macOS runner moves to the Mac, even while the Mac is running another VM: it
queues behind that VM and the VM limit still applies. The poller does this only
when the repository's `MAC_CI_RUNNER` is `tart`, the heartbeat is fresh, and no
job in the run is in progress. It cancels and re-runs the whole run so the
routing job picks the Mac. Each job is moved once. The poller serves every
repository in `MAC_CI_REPOS`, and the order of that list is the order in which
repositories get the next free VM.

A busy-to-hosted fallback exists but is off. Set `MAC_CI_BUSY_FALLBACK=1` to
enable it; it sends a job to GitHub-hosted after 10 minutes of waiting when the
Mac cannot start a VM for it.

A job already queued for the Mac when the Mac goes away stays queued. A
scheduled workflow in the repository re-runs such a job after 20 minutes if
the heartbeat is stale, and the re-run goes to GitHub-hosted.

## Fork pull requests

Every VM gets `job-started-hook.sh` and starts its runner with
`ACTIONS_RUNNER_HOOK_JOB_STARTED` pointing at it. The runner calls it before
the first step of a job. For a pull request event it reads the event file the
runner wrote and fails the job unless the head repository is the repository
being served; a missing event file or a deleted head repository also fails.
Other events (push, schedule, manual run) are not affected. A runner takes any
queued job with its label, so this is what keeps a fork's job from running on
the Mac when it is assigned to a VM that was started for another job. The hook
file must sit next to `mac-tart-runner.py`; a poller without it starts no VM.
Keep outside pull requests blocked at repository level as well.

## Superseded pull request runs

A runner takes whatever queued job GitHub offers it, so a run for an older
commit of a pull request would use a VM even though nobody needs its result.
Each poll the poller reads the head commit of the pull request behind every
run that still has a job queued for the Mac, and cancels the run when the head
has moved on (the head is read again before anything is cancelled; a pull
request that is closed or cannot be read is left alone). Runs that are not
pull requests are never cancelled.

## Install

```sh
mkdir -p /path/to/mac-ci/cache
cp mac-tart-runner.py job-started-hook.sh /path/to/mac-ci/
# download actions-runner-osx-arm64-<version>.tar.gz from the actions/runner releases into cache/
cp com.moonbase2090.mac-ci.plist.example ~/Library/LaunchAgents/com.moonbase2090.mac-ci.plist
# edit the paths, then:
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.moonbase2090.mac-ci.plist
```

It needs `tart`, `gh` signed in with admin rights on the target repositories
(to mint JIT runners and set the variable), and a non-vanilla Cirrus Labs
macOS image, which includes the Tart guest agent. Logs go to
`~/Library/Logs/moonbase-mac-ci.log`. To stop it:
`launchctl bootout gui/$(id -u)/com.moonbase2090.mac-ci`.

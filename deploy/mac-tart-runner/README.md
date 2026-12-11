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
requests from forks always use GitHub-hosted runners.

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

When the Mac is up but busy, a job can wait behind the one CI VM. If a job has
waited 10 minutes and the Mac cannot start a VM for it, the poller checks that
no job in its run is in progress and that it can set `MAC_CI_RUNNER` to
`hosted`. Otherwise it leaves the run alone. It cancels and re-runs the whole
run so the routing job can select the hosted runner; the poller sets `tart`
again once that routing job has finished.

The busy fallback handles one repository; with several in `MAC_CI_REPOS`,
the hold on `hosted` is shared between them.

A job already queued for the Mac when the Mac goes away stays queued. A
scheduled workflow in the repository re-runs such a job after 20 minutes if
the heartbeat is stale, and the re-run goes to GitHub-hosted.

## Install

```sh
mkdir -p /path/to/mac-ci/cache
cp mac-tart-runner.py /path/to/mac-ci/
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

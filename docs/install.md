# Install

The release workflow publishes a wheel, a source distribution, and one immutable
engine bundle for the tagged commit. A bundle is named
`rookrunner-engine-<version>-<full-commit>.tar.gz`. Its manifest records the
commit, package version, source archive digest, state format, protocol versions,
planner capability version, and declared workflow features.

## Developer machine

Install the wheel into a new virtual environment. The wheel depends on PyYAML
6.0.3 and does not vendor it.

```sh
uv venv
uv pip install ./execution_core-0.1.30-py3-none-any.whl
python -m execution_core --help
```

Do not set `PYTHONPATH`. The checkout procedure in the README remains the way
to work on this tree.

## Worker host

Build the bundle from a clean tagged commit. The repository release workflow
does this as part of the signed-tag release:

```sh
uv sync --locked
.venv/bin/python scripts/engine-release.py build --output-dir dist
```

Copy the bundle and `scripts/engine-release.py` to the host. Install it into a
commit-addressed directory, then atomically select it through the `engine`
symlink. The host's `/usr/bin/python3` needs PyYAML 6.0.3 for the installer
verification and worker runtime.

```sh
/usr/bin/python3 -m pip install 'pyyaml==6.0.3'
/usr/bin/python3 engine-release.py install rookrunner-engine-<version>-<commit>.tar.gz \
  --root /var/lib/rookrunner
/usr/bin/python3 engine-release.py activate <commit> --root /var/lib/rookrunner
systemctl restart rookrunner-worker.service
```

`install` verifies the source archive digest and installed source tree before it
creates `/var/lib/rookrunner/releases/<commit>`. The release directory is
read-only. Reinstalling identical bytes is idempotent; a different artifact for
the same commit is refused. `activate` refuses to replace a real directory, so
an existing mutable `/var/lib/rookrunner/engine` must be migrated once while
the worker is stopped:

```sh
systemctl stop rookrunner-worker.service
mkdir -p /var/lib/rookrunner/releases
mv /var/lib/rookrunner/engine /var/lib/rookrunner/releases/legacy
ln -s releases/legacy /var/lib/rookrunner/engine
```

The legacy tree is preserved. Activating a release only replaces the symlink;
it does not edit the selected release or remove previous versions. To roll
back, activate the previous full commit and restart the worker. The worker
verifies a packaged manifest before opening state and refuses startup if the
manifest or installed source does not match. An unpackaged development
checkout has no manifest and remains usable.

## Scratch space on a worker host

On the current worker hosts `/tmp` is a `tmpfs` with a fixed size and a fixed
inode count, shared by the engine, every running job and anyone logged in. When
it runs out, job setup fails with the generic setup error, whoever filled it.
Do not run proof builds, test runs or checkouts that need scratch space in it.

Use a directory on the host's disk instead, one per run, and remove it when the
run ends:

```sh
mkdir -p "$HOME/scratch"
run=$(mktemp -d "$HOME/scratch/proof-XXXXXX")
TMPDIR=$run CARGO_TARGET_DIR=$run/target cargo test   # or any command
rm -rf "$run"
```

`TMPDIR` covers `mktemp`, Python's `tempfile` and most build tools. A tool that
takes its own cache or output path, such as a compiler target directory or a
test runner's base directory, needs that path set to the same run directory.
The engine's own temporary files stay where they are. Check with
`df /tmp` and `df -i /tmp` before and after a large run.

## Roll out to a cohort

Keep a credential-free JSON fleet inventory on the operator machine. The
default canary adapter uses the local poller and credential file, and reaches
the selected worker over SSH. `--state` is the operator-local poll state; the
remote worker state comes from the canary unit's inventory entry.

```sh
.venv/bin/python scripts/engine-release.py rollout dist/rookrunner-engine-<version>-<commit>.tar.gz \
  --inventory fleet.json \
  --cohort stable \
  --canary-unit worker-a \
  --repo owner/repository \
  --workflow .github/workflows/check.yml \
  --job check \
  --clone /path/to/operator-local/clone \
  --state /path/to/operator-local/poll-state \
  --credential-file /path/to/operator-local/status-token
```

The command installs the bundle on every unit in the selected cohort without
activating it. It activates and restarts the canary first. The local poller
adapter submits one real workflow, waits for `succeeded` with exit code zero,
posts the final success status (which verifies the worker's snapshot digest),
then requires a clean poll with no repeated status. Only then does it activate
and restart the remaining units. A custom `--gate-command` may replace the
adapter; it must write one JSON evidence object with the same verified fields.
If the gate fails, rollout stops before activating other units. Previous
release directories remain installed for operator rollback.

To inspect fleet versions, add a `repository` value (`owner/name`) to each
unit in the credential-free inventory and run:

```sh
.venv/bin/python scripts/engine-release.py inspect --inventory fleet.json --format table
```

The default JSON output includes the running version, latest release, release
kind, release-count lag, and status for each repository. The newest stable
release is preferred; if a repository only publishes prereleases, the newest
published prerelease is labeled `latest published`. A unit more than one
release behind is marked `warning`. Release history comes from the public
GitHub Releases API; unavailable history is shown as `unknown`. The command
exits nonzero for warnings or unknown release status.

The worker service remains bound to its configured repository and state
directory. Keep the state directory at mode `0700`; the worker socket is mode
`0600`. A host copy of the worker unit must set `NoNewPrivileges=yes`. The
repository unit sets that directive. A copy that omits it is reported by
systemd as `NoNewPrivileges=no` and must be set to `yes`.

Add `--network bridge` to the host copy's `ExecStart` when jobs need egress.
Cargo and pip need it. The repository unit omits the flag, so jobs have no
egress until the host adds it. Do not copy a private key into a release tree or
mount the Docker socket unless the operator explicitly starts the worker with
`--docker-socket`.

## Let an App change workflow files

A pull request that changes a workflow file is refused unless the author is
allowed by `--allow-pr-workflow`. To let one GitHub App open such pull
requests, add its bot account's numeric user id to the poll command:

```sh
python -m execution_core --state <worker-state> poll ... \
  --workflow-app-author-id <author-app-bot-id> \
  --workflow-app-reviewer-id <reviewers-app-bot-id>
```

Find an id with `gh api users/<app-slug>%5Bbot%5D --jq .id`. On a worker
with none of `--network bridge`, `--docker-socket`, `--secrets`, `--app-key`,
`--oidc-issuer`, `--passwordless-sudo`, and `--job-privileges`, the pull
request runs. On any other worker it runs only after the reviewers App
approves the exact head SHA. The worker must be on an engine whose
`worker.describe` reports `privileges`; an older engine counts as privileged.
Neither id is stored, and omitting the author id leaves the rule off.

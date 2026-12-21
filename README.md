# Rookrunner

A local tool, worker agent, and execution protocol for software builds and tests.

**Status:** What this tree implements is the
[implementation status](docs/implementation-status.md). That page is checked
against the code. This file does not restate it. Install steps are in
[Install](docs/install.md). The downloadable preview is planned in
[the release plan](docs/planning/m4-release.md).

**Accepted direction:** Rookrunner will own its workflow execution engine and
incrementally match GitHub Actions behavior. The earlier act backend selection
is superseded. See the [engine decision](docs/decisions/0003-owned-execution-engine.md)
and [compatibility plan](docs/design/execution-engine.md).

Developers and coding agents will submit jobs, follow output, and retrieve results through the same execution service.
The first release targets one local worker. Later designs can extend execution to private machines and managed capacity.

## Start here

- [Implementation status](docs/implementation-status.md): commands and features in this tree, checked against the code.
- [Product requirements](docs/prd.md): users, scope, acceptance criteria, and open decisions.
- [Technical design](docs/design/architecture.md): components, execution boundaries, and recovery.
- [Execution protocol draft](docs/design/protocol.md): client and worker contract.
- [Build milestones](docs/roadmap.md): implementation order and completion evidence.
- [Install](docs/install.md): the 0.1.32 wheel and the host layout.
- [Epics and stories](docs/planning/project-plan.md): Waypoint work breakdown, owners, and acceptance criteria.
- [Review policy](REVIEW_POLICY.md): leaf vs trunk, proof, review and merge rules.

## Schedule

A poll of the default-branch tip runs a workflow that lists `on.schedule`. Each entry is `{cron: "..."}` with five POSIX fields, evaluated in UTC. When both the day-of-month and the day-of-week are restricted, the minute matches if either field matches. `7` and `SUN` are Sunday. An unusable cron is rejected. A `timezone` key, and any key other than `cron`, is rejected. Evaluation stays in UTC.

The first time a workflow is seen, the poll records the latest due minute and does not run it. A later poll runs at most the newest minute that is due, including one catch-up after downtime. That minute is not run again after a restart. The due minute and the tip SHA are stored before submit, so a lost reply retries that SHA after the default branch moves. The run checks out that stored SHA. `github.event_name` is `schedule` and `github.event.schedule` is the cron text. File-backed secrets follow the same rule as a push to the default branch. The check context is `rookrunner/<workflow file>/<job>/schedule`.

A due minute runs on the first poll at or after that minute. The engine does not choose the interval. The owner poll is every 5 minutes, so a shorter cron still runs at most once per poll.

## Placement

Run one poller per repository. Repeat `--place` to give its ordered list of
workers. An optional `jobs` list restricts a place to those job IDs, as given
to `--job WORKFLOW JOB_ID`. For example, a poll configured with a `build` job
can include this fragment, replacing the alias, state path, and image digest:

```sh
--place '{"name":"first","ssh":"<ssh-alias>","state":"/path/state","cap":1,"image":"sha256:<digest>","jobs":["build"]}'
```

A place without `jobs` leaves job selection unrestricted. An unlisted job goes to the
next eligible place, waits for eligible capacity, or reports `no_host`.
Capacity-waiting jobs use the same filter when a place becomes free.
The list must be non-empty, contain unique strings, and name only configured
job IDs; invalid values fail startup with `INVALID_PARAMS`. The filter matches
job IDs across workflows, not rendered job names or workflow paths.
Existing recorded claims keep their place. See the
[placement contract](docs/design/development-contract.md) for recovery behavior
when a changed list excludes a recorded claim.

`worker --cap 2` allows two accepted runs to execute at once. The default is
one. Each run has its own captured source, attempt workspace, temporary and
home directories, and container lease. Concurrency groups still serialize
runs in the same group, and cancelling one run targets only its lease.

The worker execution cap and a poll place's admission cap are separate.
The place cap counts queued plus running runs; increasing it alone adds queue
room. To execute two runs simultaneously on that place, start its worker with
`--cap 2` and give the place an admission cap of at least two. Preparation and
state updates remain serialized; container execution overlaps.

Workers sharing a Docker daemon also share its CPU budget. A workflow reserves
2 CPUs for its job container and 1 for each service that can run alongside it.
A closure runs its jobs in sequence, so the reservation uses the largest
service set in that closure. A service uses no additional worker execution
slot. Development fixtures do not reserve Docker CPUs.

The default budget is the daemon's CPU count. To use fewer CPUs, set the
Docker daemon label `rookrunner.cpu-budget=4` (for example, in the
`labels` array of `daemon.json`). Every worker targeting that daemon reads
the same limit. Jobs that fit wait in the queue until capacity is free.
A job too large to fit even on an idle daemon fails before launch.

To replace a one-job-per-repository limit on a four-CPU daemon, drain and
upgrade all its workers, then set each worker and poll place cap to at least
two. One repository can then use both job slots while its peers are idle.
Drain the workers before changing the daemon budget or switching engines.

The named Docker volumes `rookrunner-cpu-slot-*` are reservation records.
Preserve them during Docker maintenance. After an interruption, restart the
worker with its original state and Docker daemon. The worker releases capacity
after it confirms job, service, and network cleanup. If cleanup fails, fix
the Docker error and restart that worker to reconcile its reservation.

## Package caches

A worker keeps a package download cache under its state directory, so it is
per host and per repository. It is on by default; `worker --no-package-cache`
turns it off. Trusted jobs share cargo's registry, git checkouts and package
cache lock files (under the image's `CARGO_HOME`), the pip, uv, npm, pnpm and
yarn caches, the Go module cache, and install directories for `cargo install`,
`pipx` and `uv tool`, which are on `PATH` from the first step. The package
managers find them through default variables a workflow can replace in its own
`env`. `node_modules/` and the Go build cache are not cached, and neither is
`target/`; compiler output has its own cache below. apt is not cached.

The worker decides from the stored event, not from the job: a push to the
default branch uses one cache, and other branches and same-repository pull
requests use another. A fork, an untrusted override, a different repository or
any other event gets no cache and writes nothing to one. So does a run on a ref the operator lists for file-backed secrets, and any run when the worker cannot verify its repository: the name comes from `--github-repository` or the clone's `origin` remote, and the event must carry the repository id (and, for a push, the default branch). A schedule or dispatch event gets a cache only when it carries that id. The cache remembers the repository id it was filled for and empties itself when a different repository uses the state directory. Every step walks the cache tree through directory descriptors opened without following links, so a link planted in it is unlinked, never followed. Each cache is also
kept per runner image. It counts toward the disk budget, is emptied while idle
once it passes `--package-cache-max-bytes` (default 6 GiB), is removed after
`--package-cache-max-age-days` (default 14) without use, and is freed before a
run is refused for storage.

### Compiler cache

When the worker has an `sccache` binary, a trusted job also gets a compiler
output cache: a directory of its package cache unit, so it follows every rule
above (namespace, runner image, repository binding, size limit, age limit,
the disk budget and freeing before a storage refusal). A fork, an untrusted
override or any run with no package cache gets none and writes none. The
binary is read-only in the job and comes from `worker --compiler-cache-binary`
or the worker's `PATH`; without one the jobs run as before.

`sccache` supports one server per directory and every job runs its own, so a
job never uses the unit's directory itself. It gets a private directory of
independent copies of the unit's entries, so nothing it does to them, even to a
file's mode, reaches the unit, which is never mounted. When the job ends by itself (it
succeeded or failed; a cancelled or timed-out job adds nothing), the entries it
added are copied into the unit and the unit's directory is trimmed to 3 GiB,
oldest first. Jobs at once therefore never share a writable directory.

The job gets `RUSTC_WRAPPER`, `CARGO_INCREMENTAL=0`, `SCCACHE_DIR` and
`SCCACHE_CACHE_SIZE` as defaults a workflow can replace, in the shell and in
step conditions alike. A workflow that sets its own `RUSTC_WRAPPER` (or
`CARGO_BUILD_RUSTC_WRAPPER`) or asks for incremental compilation
(`CARGO_INCREMENTAL` or `CARGO_BUILD_INCREMENTAL` other than 0, a
`CARGO_PROFILE_*_INCREMENTAL` of `true` or `1`, or `incremental` in
`RUSTFLAGS`) keeps its own settings and gets none of the four. The wrapper uses
`/bin/bash` (preserving hyphenated `CARGO_BIN_EXE_*` environment variables that
`dash` strips; the job image must provide `/bin/bash`) and runs the compiler
directly when `sccache` cannot start in the image, so the cache never fails a
build. `worker --no-compiler-cache` turns it off. It is on by default.

## Stuck submissions

A poll submission stays active until a final commit status is recorded.
A permanent capability refusal, or a tested-commit mismatch discovered while
reporting, moves the submission to `blocked` after its first occurrence. The
blocked record keeps a stable fingerprint, first and last observation times,
count, engine identity, and unblock condition. A capability block is tried
again after the engine identity changes. A commit-identity block waits for an
operator retry or abandonment. Rate limits remain retryable and do not create
a permanent block.
A setup failure's final status is `error`. The next poll posts it, and
a neutral check posts that `error` status as well. `submissions list`
prints the submissions that still have no final status. `--all` includes
the rest. `--poll-state` selects the directory that holds `poll.json`
and defaults to `--state`. `--dry-run` reads and does not post, submit,
or write `poll.json`.

`submissions capacity` reports capacity waits persisted for one repository.
It reads poll state without contacting a worker. Pass
`--alert-after-seconds N` to report `clear` or `breached` and exit with 0 or
1. Invalid or missing state reports `unknown` and exits 2. Without a
threshold, `alert` is `not_configured` and the command exits 0. An external
scheduled monitor can invoke the command and deliver notifications.

```bash
python3 -m execution_core --state "$STATE" submissions list --dry-run
python3 -m execution_core --state "$STATE" submissions inspect KEY --dry-run
python3 -m execution_core --state "$STATE" submissions repair KEY --dry-run
python3 -m execution_core --state "$STATE" submissions abandon KEY --dry-run
python3 -m execution_core --state "$STATE" submissions retry KEY --clone "$CLONE" --dry-run
python3 -m execution_core --state "$STATE" submissions capacity --alert-after-seconds 900
python3 -m execution_core --state "$STATE" submissions migrate --dry-run --batch-size 100
python3 -m execution_core --state "$STATE" poll inspect KEY --dry-run
python3 -m execution_core --state "$STATE" poll repair KEY --dry-run
python3 -m execution_core --state "$STATE" poll abandon KEY --reason "operator decision" --dry-run
python3 -m execution_core --state "$STATE" poll retry KEY --clone "$CLONE" --dry-run
```

The `poll` recovery forms are aliases for the corresponding `submissions`
operations. `poll abandon` requires a reason and stores it in the durable
tombstone. `repair` posts the missing final status. For a setup failure that is
still reported as needing another try, that status is `error`. `abandon`
posts `error` and does not post `success`. `retry` submits one successor
of a failed or cancelled push or pull request. The successor key is
stable, and repeating the command does not create another run. The
successor is snapshotted from the worker's repository checkout. A live retry
requires `--clone`, checks that it is the worker repository, and restores the
tested commit before submission. Retry refuses a submission assigned to a
named placement rather than redirecting it to the local worker. A live
`repair` or `abandon` also needs `--repository owner/name` and
`--credential-file`.

`submissions migrate` previews or applies one bounded batch of legacy reporting
references. The first poll also runs this migration automatically. Missing
terminal evidence gets a durable disposition and tombstone; active or
unavailable runs remain intact. See [reporting and retention](docs/design/reporting-retention.md)
for the migration contract and operator cleanup procedure.

## Project boundaries

This is an independent repository under Moonbase2090. `execution-platform` is a temporary directory name.
Rookrunner is the working title. The final public name, CLI name, package identifier, and domain remain undecided. The project license is the MIT License, in [LICENSE](LICENSE). The distribution name is `execution-core`.

Local Actions is a reference implementation outside this repository. No source or configuration has been imported from it.
Implementation choices in these documents are proposals unless explicitly marked as accepted.

The intended distribution is open source under that license.

## Untrusted code

A poll refuses untrusted code. A fork, a head repository other than the owner
repository, or a commit whose author or committer cannot write to the
repository produces a warning that names the reason. No run is created.
A missing or unrecognized author association is refused. A same-repository
pull request with another listed association, such as `CONTRIBUTOR` for an
organization member the App cannot see or `NONE` for an App, goes on to the
commit check. A commit authored by a GitHub App passes that check only when
GitHub committed and signed it as `web-flow`. The commits checked
are a pushed tip and every commit on a pull request. Writing means the `write`
or `admin` permission GitHub reports for that login on the repository. A
commit without a GitHub account is refused, and so is a permission GitHub does
not return. Without `--app-key` the poll sends no credential, so GitHub
returns no permission and the commit is refused. The committer `web-flow`
passes only when GitHub verified the commit's signature, and that commit's
author is still checked. A pull request with more commits than GitHub lists
(250) is refused. `--allow-untrusted` with that commit's SHA is the only
override. The flag is not stored and it is not the default. The run record
stores the override and the reason. See
[the roadmap](docs/roadmap.md#planned-paused).

A pull request that changes a workflow file is also refused. No run is
created unless `--allow-pr-workflow` names that pull request's author
association. `OWNER`, `MEMBER`, and `COLLABORATOR` are the accepted
names. A missing association does not match. The flag is not stored
and it is not the default. A diff that cannot be read is refused the
same way. The fetched merge commit is checked out only when its
first parent is the listed base and its second parent is the listed
head.

A workflow-file change by one GitHub App can run without naming an
association. Give the poll `--workflow-app-author-id` with the App bot
account's numeric user id, and `--workflow-app-reviewer-id` with the
reviewers App bot's numeric user id. Ids are compared as numbers. A login,
including one that copies an App's name, grants nothing. Only a
same-repository pull request whose author is a bot with the author id
qualifies. A fork, another App and a person stay refused. The commit
identity checks still apply to every commit. On a worker that reports no
privileges in `worker.describe` (no `--network bridge`, `--docker-socket`,
`--secrets`, `--app-key`, `--oidc-issuer`, `--passwordless-sudo`, or
`--job-privileges`) the pull request runs. On any other worker it runs only
when the reviewers App has an approving review of exactly the current head
SHA. A later request for changes at that head, a dismissed review, a comment,
a review of another head, and a review by the author App all do not count.
The poll asks again on every pass, so the pass after the approval runs the
pull request. A worker that does not report its privileges, a worker that
cannot be asked, and a placed poll count as privileged. The refusal status
says it is waiting for the approval. `--allow-untrusted` and
`--allow-pr-workflow-sha` still override one exact head. The ids are poll
flags and are not stored.

Every engine call uses the Docker context named `default` unless
`worker --docker-context` or `ROOKRUNNER_DOCKER_CONTEXT` names one.
An inherited `DOCKER_CONTEXT` or `DOCKER_HOST` does not select the
engine. The scheduler thread uses that same context.

A bash or sh `run` script quotes each `${{ }}` value. An unquoted
value is single-quoted. A value already inside double quotes is
escaped. A value already inside single quotes escapes `'`. Another
shell, or a context the script cannot prove, is refused. An expression
in `eval` or in a shell `-c` command is refused.
A brace group or an `if`, `while`, or `for` body does not hide it.
A backslash in that command name does not hide it either.
A backslash before a newline is not part of that name.
`$'eval'`, `$"eval"`, and a command substitution used as the command
name are refused when that command contains an expression.
An unquoted `*`, `?`, or `[` in that command name is refused the same
way. The `[` command stays accepted. An unquoted `{` in that command
name is refused the same way. `builtin eval` is refused the same way.

## Try the development contract

Requires Linux and Python 3.11+ (validated on Python 3.14.6). Synthetic
fixtures do not need Docker. Starting the program requires PyYAML 6.0.3,
because importing the worker imports the planner. From this checkout:

```bash
export PYTHONPATH="$PWD/src"
python3 -m execution_core --state "$PWD/.execution-state" worker --repository "$PWD"
```

`worker.describe` and the status page report storage pressure before the
disk budget refuses a submission. `storage-plan --dry-run` lists finished
folders a prune would remove and the bytes those folders hold. It does not
delete them.

Job containers use Docker network `none` by default. `worker --network bridge`
opts in to egress. Service containers start only with that opt-in.
GitHub-hosted runners have public internet access by default
(https://docs.github.com/en/actions/concepts/runners/private-networking).
The Docker socket
stays unmounted unless you add `--docker-socket`. That flag gives the job
the host Docker service, which container-dependent tests need. The job
keeps the caller user. When the socket is mounted, a private Docker
volume is mounted into the job at that volume's mountpoint, and
`TMPDIR`, `TEMP`, and `TMP` default to it. A workflow env value can
replace those three. The volume is removed with the job container. The
host `/tmp` is not mounted. The image must already contain the Docker
client. Combining `--docker-socket` with `--app-key` or `--secrets`
refuses at startup unless `--runner-image` is set and a startup probe
shows the configured key directory is not a usable directory in that image. A worker
that starts with `--docker-socket` warns that the exposure includes
`~/.config/rookrunner/keys/` and
`~/.config/rookrunner/files/`.

`--oidc-issuer URL` turns on job identity tokens. It is off by default
and needs `--github-repository`, `--network bridge`, and keys under
`oidc/` in the key directory (`rookrunner oidc publish` writes the
files the issuer host serves). A job that grants `id-token: write` on a
trusted run receives `ACTIONS_ID_TOKEN_REQUEST_URL` and
`ACTIONS_ID_TOKEN_REQUEST_TOKEN`, so `aws-actions/configure-aws-credentials`
and `azure/login` can request a five-minute token. Forks never receive
one. Same-repository pull requests receive one only with
`--oidc-pull-request`. See `docs/design/oidc-identity-tokens.md`.
GitHub requires that service to be installed and running on a self-hosted runner
(https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/monitor-and-troubleshoot#troubleshooting-containers-in-self-hosted-runners).

In another terminal, from the same checkout:

```bash
export PYTHONPATH="$PWD/src"
python3 -m execution_core --state "$PWD/.execution-state" describe
python3 -m execution_core --state "$PWD/.execution-state" diagnose --since 24h
python3 -m execution_core --state "$PWD/.execution-state" submit --backend development --key example-1 --delay-ms 500
python3 -m execution_core --state "$PWD/.execution-state" list
python3 -m execution_core --state "$PWD/.execution-state" get RUN_ID
python3 -m execution_core --state "$PWD/.execution-state" logs RUN_ID --limit 1024
python3 -m execution_core --state "$PWD/.execution-state" cancel RUN_ID
python3 -m execution_core --state "$PWD/.execution-state" submit \
  --key example-workflow --workflow .github/workflows/test.yml --job-id build \
  --event '{}' --image rust@sha256:<64 lowercase hex digits>
python3 -m execution_core --state "$PWD/.execution-state" follow RUN_ID
```

Replace `RUN_ID` with the submission's `result.run_id`. Reuse a submission key to
retry; use a new key for a new run. Commands return JSON. A version 1 submit
needs `--workflow`, `--job-id`, and `--event`. `--image` is optional when the worker was started with `--runner-image`. `--event-name` is
optional. When it is set, that name is part of the submission, and a retry
with a different name conflicts. `--backend development`
may be included on that command and is not sent. `follow` prints one JSON
envelope per state change and per nonempty log page, and exits zero only when
the run is `succeeded` with exit code 0. `get` and `logs` stay one-shot.
Successful submission only means acceptance. `diagnose --since` reads the
state directory and prints one JSON object. `--since` is a duration
(`30s`, `5m`, `2h`, `7d`, `1w`) or an aware ISO-8601 timestamp. The object
lists runs accepted in that window and the journal of runs that were
skipped or not admitted, with the reason. The worker and the poll write
that journal as the decision happens. Token-shaped and secret-shaped text
is replaced with `***`. The object is at most 256 KiB. Stop the worker
with Ctrl-C.
State remains on disk for restart. It contains synthetic fixture input and output;
do not place credentials in fixtures or commit state directories.

Worker socket requests wait up to 30 seconds by default. Set
`ROOKRUNNER_WORKER_TIMEOUT` to a number of seconds greater than 0 and no more
than 600 to change that limit. An invalid value uses the 30-second default.
This controls how long a client waits for a worker response; it does not change
run outcomes or the success rule.

Install the pinned development-only tools and run contract/integration checks
(requires `uv`; the worker itself still has no third-party runtime dependencies):

```bash
uv sync --locked --group dev
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
.venv/bin/ruff check src tests
.venv/bin/ruff format --check src tests
```

`tests/test_run.py` needs a local Docker daemon. It builds a disposable image
and passes that image id. It does not select a project default image.

M2 now provides preparatory source capture (requires Git):

```bash
PYTHONPATH=src python3 -m execution_core --state "$PWD/.execution-state" snapshot \
  --repository /absolute/path/to/repository --workflow .github/workflows/test.yml
```

Use `--include relative/path` for each required untracked file. This creates a
snapshot, not a run. See the [capture rules and limitations](docs/design/source-capture.md).

See the [development contract](docs/design/development-contract.md),
[implementation choice](docs/decisions/0001-executable-foundation.md),
[M1 completion evidence](docs/validation/m1-completion.md), and
[machine-readable schemas](schemas/v0/README.md).
What the tree implements now is the
[implementation status](docs/implementation-status.md).
Development dependency provenance is [recorded here](docs/development-dependencies.md).

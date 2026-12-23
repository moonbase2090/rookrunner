# Implemented development contract

Status: implemented M1 contract, protocol version 0. The broader
[workflow protocol draft](protocol.md) remains proposed. Machine-readable
[schemas and examples](../../schemas/v0/README.md) define the supported subset.

## Transport

One request and response per Unix socket connection. Both are UTF-8 JSON objects
terminated by a newline. JSON-RPC `jsonrpc` is `"2.0"`; an integer or string `id`
is required: strings are 1–128 Unicode characters; numeric IDs are integers in
[-9007199254740991, 9007199254740991]. Integral numbers such as `1.0` are accepted;
booleans are not numbers. Methods are 1–128 characters. All textual input must
be valid UTF-8, including after JSON escape decoding.
Notifications and batches are unsupported and receive invalid-request
errors. Extra envelope and method parameter fields are rejected. Connections have
a one-second worker I/O timeout; clients use five seconds. Protocol requests are
served serially, independently of the execution scheduler.

Duplicate keys, non-finite numbers, invalid UTF-8 JSON, and more than 64 nested
containers receive `PARSE_ERROR`. Invalid envelopes receive `INVALID_REQUEST`
with a null response ID. Once the envelope is accepted, errors echo its ID.
Missing/extra/wrongly typed parameters produce `INVALID_PARAMS`. Wire framing
is checked before parsing; missing newline and oversized frames produce
`INVALID_REQUEST`. Idle/incomplete clients can time out and disconnect without
a response. Every request requires a new connection.

The state directory must be user-owned mode 0700 and cannot itself be a symlink.
The socket is mode 0600. A second worker using the same state directory fails
before modifying its socket. One canonical repository path is persisted per
state directory; another repository cannot reuse it. Distinct state directories
are independent workers; this prototype does not provide a machine-wide
repository lock. The repository must exist but need not yet be a Git checkout.

`worker --cap N` sets the maximum number of accepted runs executing at once.
It must be a positive integer and defaults to one. Fixed execution slots claim
queued work under the worker lock, including the concurrency-group check and
the durable `running` transition. Each run retains its own attempt directory,
captured input, container lease, home, temporary files, and staged actions.
Preparation and shared storage updates are serialized with admission; the lock
is released before container execution. Cancelling one run leaves its peers
running. Shutdown joins every slot before closing the database. A failed slot
stops new queue claims and makes the worker not ready while inspection remains
available.

This execution limit is separate from a poll place's `cap`, which bounds queued
plus running admissions. A place admission cap of two and worker execution cap
of one still means one running run and one queued run.

A worker also keeps a package download cache in `package-cache/` under its state
directory, in a directory per trust namespace and per runner image digest. The
worker picks the namespace from the stored event and the operator's override:
a push, schedule or dispatch on the default branch is `default-branch`; any
other push to a branch, and a pull request whose head and base repository ids
equal the event repository's id, is `branches`; everything else, a fork, an
untrusted override, another repository, a tag, an unknown event, a ref the operator lists for file-backed secrets, or an event that lacks the repository id (or, for a push, the default branch), has no cache. A worker without a verified repository name (`--github-repository`, else the clone's `origin` remote) uses no cache at all. The cache records the repository id in `package-cache/repository` and removes every cache when another id uses the state directory, unless a cache is in use, which refuses the run's cache instead. Preparing, measuring, pruning and removing a cache all start at the state directory and descend through descriptors opened without following links; a link found in the tree is unlinked or refused and its target is never touched. A schedule or workflow-dispatch event whose stored event lacks the repository id has no cache.
The job never chooses. One `/github/cache` mount holds the pip, uv, npm, pnpm,
yarn and Go module caches and the install directories; cargo's registry, git
checkouts and the two lock files that cargo takes before it touches the registry
are mounted under the image's `CARGO_HOME` when the image sets one, so concurrent
jobs serialize on cargo's own lock. The mounted directories are mode 0700 and
owned by the worker user. Default variables point each package manager at its
directory and a workflow's `env` replaces them. The copy modes `UV_LINK_MODE`
and the pnpm import method keep a job from changing cache bytes through a
hardlink. The state total includes the cache. An idle cache over the byte limit
is emptied before use, an idle cache unused for the maximum age is removed, and
before a run is refused for storage the least recently used idle cache is
removed. A cache in use is never removed. apt is not cached because its
directories are written by root.

The same unit holds a compiler output cache when the worker has an `sccache`
binary (`worker --compiler-cache-binary`, else the worker's `PATH`; none means
no compiler cache and no error). The unit's published copy, `compiler/sccache`, sits beside `shared` and is never
mounted. `sccache` supports one server per directory, so each job gets a
private directory `jobs/TOKEN` of independent copies of the unit's entries (a
copy-on-write clone where the file system has one, a byte copy otherwise), bind
mounted at `/github/cache/sccache` over the shared mount. When the job's
status is succeeded or failed, and the budget watch did not stop it, the new
plain files are copied into `compiler/sccache` under a temporary name and linked
into place where no entry of that name exists (entries are named by content
hash), read-only, links and special files are
ignored and never followed, and the directory is trimmed to 3 GiB, oldest
first, under a per-unit lock; the private directory is removed either way, and
leftovers of a killed worker are removed when a unit has no users. The namespace, image, repository
binding, size and age limits, disk budget and freeing before a storage refusal
are the package cache's, and a run with no package cache has none. The binary
and a small wrapper script are bind-mounted read-only under `/opt/rookrunner`.
The defaults `RUSTC_WRAPPER`, `CARGO_INCREMENTAL=0`, `SCCACHE_DIR` and
`SCCACHE_CACHE_SIZE` are soft and come from one filter for the shell and for
step-condition `env`: a workflow that sets `RUSTC_WRAPPER` or
`CARGO_BUILD_RUSTC_WRAPPER` in any env layer, or asks for incremental compilation
(`CARGO_INCREMENTAL` or `CARGO_BUILD_INCREMENTAL` other than 0, a
`CARGO_PROFILE_*_INCREMENTAL` of `true` or `1`, `incremental` in `RUSTFLAGS` or
`CARGO_ENCODED_RUSTFLAGS`), keeps its settings and receives none of the four.
The wrapper runs the compiler itself when `sccache` does not start in the image.

If the merge ref is still not the expected one after those re-reads and its
second parent is the head and its first parent is an ancestor of the listed
base, GitHub built it on an older base and has not rebuilt it. The refusal that
follows the existing three-pass rule then says `merge ref is behind the base;
merge the base into the branch`, and merging the base into the branch makes
GitHub build a new merge ref. Any other mismatch keeps the text `fetched merge
commit does not match the listed head`.

A claim is written before a job is submitted and gets its run id in the same
pass. A claim without one is left over from a pass that stopped or a worker that
never answered. The poller stamps it with `claimed_at` the first time it sees it
without a run id. Once it is ten minutes old (`CLAIM_STALE_SECONDS`), the next
pass removes it, logs a `claim_released` line with the submission key, host and
age, and the submit that follows places the job again, possibly on another
place. Nothing was posted for a claim without a run id, so nothing is posted for
its release. A submit under the same key returns the run if the worker created
it. A claim that is blocked, waiting for capacity, or already has a run id is
never released.

When a status post is refused because the snapshot's base commit is not the
tested commit, the entry is blocked as before. Each pass then picks at most one
such entry (unless an operator asked for a retry) and retries it through the
`--retry-failed` path: the tested commit is checked out again, the successor key
comes from `retry_submission_key`, the trust gates and placement apply as for any
submission, and the successor records `retry_attempt`. When the successor is
submitted the old entry is retired as superseded. When the commit is no longer a
current pull request head or branch tip the poller posts an error status
`superseded: a newer commit is being tested` on it and abandons the entry. When
no place has room the entry stays blocked and is tried again next pass. An
original submission is retried at most three times, then stays blocked. Success
is never posted for a run that was not captured at the commit it reports on.
Every decision writes an `auto_retry` line to stderr.

Poll state does not keep what GitHub no longer lists. A pass that reads the
whole open pull request list removes `pulls` entries for numbers not in it. A
pass that reads the whole branch list removes `tips` entries under
`refs/heads/` that are not in it. A pass that gets the unchanged-list answer, or
stops before the list is complete, removes nothing. Completed-run records for
the commits those entries named are then dropped by the size prune. The state
file is limited to 1 MiB, and a pass over the limit fails with `STATE_INVALID`
before it submits anything. Each prune writes a `state_pruned` line with its
counts to stderr.

A pull request can move while a poll pass runs: main advances, or the pull
request is updated. When the fetched merge ref is not the listed base and head
(or the head and the base branch's current tip), the poller reads the pull
request again, at most three times in that pass, waiting one, two and four
seconds. If the base or head changed, it skips the pull request for the pass
without counting a mismatch or posting a status, and the next pass lists it
again and checks it from scratch at the new SHAs. If the merge ref became the
expected one, the pass uses it. If nothing changed, the mismatch counts toward
the existing three-pass refusal. Each re-read writes a `trust_recheck` line to
stderr with both sets of SHAs and the merge parents. No result from the old SHAs
is carried to the new ones, and no refusal for authorship, a workflow change or a
fork is skipped.

The engine gives each job container two CPUs and each service one. To size a
host, add two CPUs per active job and one per simultaneously active service,
including jobs from other workers. Services share the job's execution slot.
Docker enforces the individual container quotas. Independent workers do not
currently reserve from a shared CPU pool.

Job steps default `CARGO_BUILD_JOBS`, `NUM_JOBS`, and `RAYON_NUM_THREADS` to the
job CPU count and `MAKEFLAGS` to `-j` followed by that count. Workflow, job,
prior `GITHUB_ENV`, and step values override each default in order. The
`env` expression context uses the same values. Cargo gives `CARGO_BUILD_JOBS` precedence
over `build.jobs` in the repository's `.cargo/config.toml`. To choose another
count, set `CARGO_BUILD_JOBS` in the workflow or pass `--jobs` to Cargo. Other
tools can also use their own command-line flags or jobservers.

## Operations

| Method | Required parameters | Optional parameters |
| --- | --- | --- |
| `worker.describe` | none | none |
| `run.submit` | `version: 0`, `submission_key`, `backend: "development"`, `fixture` | none |
| `run.get` | `run_id` | none |
| `run.list` | none | `cursor`, `limit`, `state` |
| `run.logs` | `run_id` | `cursor`, `limit` |
| `run.artifacts` | `run_id` | `cursor`, `limit` |
| `artifact.read` | `artifact_id` | `offset`, `limit` |
| `run.cancel` | `version: 0`, `run_id` | none |
| `run.status` | `run_id`, `tested_commit`, `status_sha`, `context` | `record` |
| `status.view` | none | none |
| `poll.record` | `completed_at`, `repository` | none |

`status.view` returns the worker, the poll stamp, the newest 20
runs, the queue, and the active groups. It creates no run.
Recent and queued rows include a positive integer `run_number` from the
worker database insertion sequence. It stays with the run across state
changes. Numbers span repositories on one worker and can have gaps.
Older workers may omit the field. Use `run_id` for API requests.
`poll.record` writes `poll_completed_at` and `poll_repository`.
The poll command calls it after posts and before the final state
save, once for the single caller and once per place whose origin
was accepted. The `status-page` command binds 127.0.0.1 port 8765
and calls `status.view` for `GET /` and `HEAD /`. It does not call
another method.

The worker writes `worker-health.json` in the state directory from a
thread that does not take the request guard. It rewrites that file
about every 5 seconds while the process is up, and `status.view`
rewrites it before returning. `close` records `worker_unavailable`
with reason `stopped`. The `health` command prints the observation
of that file and does not need the socket. A missing file is
`worker_unavailable` with reason `absent` and a null `last_seen`.
An `available` record older than 15 seconds is `worker_unavailable`
with reason `heartbeat_stale` and the stored `last_seen`. That age
does not prove a partitioned worker stopped a job. A later
`available` record clears `worker_unavailable`. `status.view`
includes this object as `health`. The status page keeps Worker as
`up`, `busy`, or `down` and adds Health, Last seen, and Reason.
On `down` it reads the file. On `busy` with no file it prints
Health `not shown`. The `worker.health` method sketched for the CI
dashboard is not added.

`run.artifacts` on a development fixture returns `CAPABILITY_UNSUPPORTED`.
On a workflow run it returns a page of artifact entries and `next_cursor`.
An entry has `id`, workspace-relative `path`, `size`, and SHA-256 `digest`.
A workflow run that wrote no files returns an empty list, not a capability
error. `artifact.read` returns base64 bytes, `next_offset`, and
`end_of_stream`. A path that leaves the attempt workspace is rejected.
`run.status` decides whether one commit status may be posted. It refuses,
with no recorded post, unless the run is a workflow run, the snapshot is
clean, `included` is empty, and `base_commit` equals `tested_commit`. The
credential is not a parameter. `record` stores the state that was posted.
The same terminal state for that run, context, and status SHA is `skip`.
Unknown methods return `METHOD_NOT_FOUND`. On version 0, workflow, command,
secret, and source selection parameters are unsupported and rejected.

Version 1 `run.submit` is separate. It requires `workflow`, `job_id`, and
`event`. `image`, when present, is a digest pin. When it is omitted, the
worker uses `--runner-image` only if every selected job is literal
`runs-on: ubuntu-latest`. Without that flag, the omission is rejected and
no run is stored. It captures and plans one sequential `run` job,
then stores a queued run. When `event_name` is `push`, `pull_request`, `schedule`, or
`workflow_dispatch`, `on` is checked before that run is stored.
Optional parameters for that check are `activity_type`,
`changed_files`, `commit_count`, and `diff_unavailable`. A workflow
that does not match returns `{"triggered": false}`, creates no run,
and does not consume the submission key. `schedule` matches a listed
cron. `workflow_dispatch` matches when it is listed as a string, a
list member, null, or an empty mapping. `inputs` and any other key
under it are rejected. The `dispatch` command submits that one
workflow on the clone's default-branch tip and exits. It does not
listen. Any other event name is not evaluated. Without `event_name`,
`on` is not evaluated. The caller supplies the
changed-file list. A push with `commit_count` above 1,000, or
`diff_unavailable`, skips path filters. Only the first 3,000 changed
files count. Branch, tag, and activity-type filters still apply. A tag push skips the path filters. `tags` and `tags-ignore` under `pull_request` are ignored. NS-42's `poll` command supplies this check for one owner repository and then exits. NS-43 recorded those statuses ([validation](../validation/owner-ci-rookrunner.md)). NS-44 evaluates expressions in `run`, `env`, `with`, and step and job `name`, including mixed text. NS-45 evaluates `concurrency` and `cancel-in-progress` on this one worker. With `queue: max`, at most 100 runs can be pending in a group. NS-46 names selected workspace files in the artifact manifest and records one local CodeQL SARIF file ([upload artifact](upload-artifact.md)). The capability version stays 12. P4 accepts `actions/checkout@v` plus digits as an owned checkout and copies ancestor history when that plan sets `fetch-depth` to the YAML integer `0` ([checkout tag](checkout-tag.md)). Omitting `fetch-depth` keeps one parentless synthesized commit and still excludes the original commit. `.github/workflows/check.yml` is unchanged. P6 runs the operator-built image when `worker --runner-image` is set and `image` is omitted and every selected job is literal `runs-on: ubuntu-latest` ([runner image](runner-image.md)). An explicit `image` still wins. Any other image stays a caller pin. `run_job` still requires a digest and still does not select a default. P5 posts one check run through the Rookrunner GitHub App when `--app-key` is set, then posts the commit status with that installation token. Omitting `--app-key` keeps the NS-40 token file. The plan schema is unchanged. P7 designs secrets, `GITHUB_TOKEN`, and `write` permissions for owner-repository push and pull-request runs on this one local worker ([secrets](secrets.md)). p7-mask changes the job mask. p7-trust-gate compares a pull request's head and base repository ids, records a null head repository as a fork, and copies the repository id, the default branch, and the actor login into the stored event. The allowlist match is a pure function of that event. p7-socket-lock adds the worker secret flags and refuses --docker-socket combined with --app-key or --secrets unless the key-directory probe exits 0. p7-secret-env reads a file secret into a step env or with expression that is exactly secrets.NAME when --secrets is set and the allowlist matches, and passes those secret registrations into reusable-workflow call outputs. p7-secret-run is implemented. p7-job-token is implemented. MB2090 accepted the amended answers on 2026-10-05. The rest of the provisional list is not numbered yet. The stored image digest keeps the `sha256:` prefix.
The worker records an attempt and executes that plan. Success is `succeeded`
with exit code 0. A nonzero step is `failed` with that exit code. A setup
failure is `failed`, with a null exit code and a structured error. Closing
the client does not stop the container. The job container is attached to
Docker network `none` unless the worker was started with `--network bridge`.
`none` gives the job no outbound access. `bridge` opts in to the public
internet, and service containers start only with that opt-in. GitHub-hosted
runners have public internet access by default
(https://docs.github.com/en/actions/concepts/runners/private-networking).
Other network names are rejected. The Docker socket stays unmounted unless the worker is started
with `--docker-socket`. That flag bind-mounts the engine socket this worker
already uses into the job at `/var/run/docker.sock`. The job keeps the
caller uid. It is added to the socket's group and to group 0, because the
mounted socket is often mode `0660` and some engines present it as owned
by root. The job image must already contain the Docker client. Rookrunner
does not install one into a caller image. `worker --runner-image` selects the operator image, which includes the client, when `image` is omitted and every selected job is literal `runs-on: ubuntu-latest`. GitHub requires Docker to be
installed and the service running for container-dependent work on a
self-hosted runner
(https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/monitor-and-troubleshoot#troubleshooting-containers-in-self-hosted-runners).
A missing socket fails setup and creates no container. Host credential
directories are not mounted. The container is not privileged. When the
socket is mounted, a private Docker volume is mounted into the job at
that volume's mountpoint. `TMPDIR`, `TEMP`, and `TMP` default to it,
and a later env layer can replace them. The volume is removed with the
job container. A bind of the host's `/tmp` is not used. On that shared
folder, chmod of a Unix socket fails and Git does not see a repository
it just created. The host `/tmp` is not mounted. A service container
does not receive the volume. This is not a
private-network, nested-daemon, or egress-policy implementation. A job may
declare service containers. Each image must be digest-pinned. GitHub allows
a tag. The runner creates a user-defined bridge network for that job and
the service label is the hostname. The service container does not receive
the engine socket, including when the job was started with
`--docker-socket`. `credentials`, `volumes`, `options`, and `ports` create
no run. `worker --network none` does not start service containers. Cancel
and restart remove them and the network. A job may
declare `strategy` with `fail-fast`, `max-parallel`, and a literal `matrix`.
Include and exclude are expanded at plan time. `fail-fast` defaults to true.
Combinations of that job run one at a time in the same container and
workspace. `max-parallel` does not start more containers. GitHub publishes
no numeric ceiling for `max-parallel`. A matrix that would generate more
than 256 jobs creates no run
(https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax).
An unknown `strategy` key creates no run. A matrix expression is not
evaluated. A job may call a local reusable workflow with `uses` of
`./.github/workflows/<file>.yml` or the same `$/` path. Inputs are
`boolean`, `number`, or `string`. Secrets are not passed, including
`secrets: inherit`. A call chain longer than ten workflows creates no run
(https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows#nesting-reusable-workflows).
More than 50 unique called workflows creates no run
(https://docs.github.com/en/actions/reference/workflows-and-actions/reusing-workflow-configurations#limitations-of-reusable-workflows).
Exactly ten levels and exactly 50 unique workflows are accepted. Remote
reusable workflows are still rejected. Unsupported workflow
fields and invalid YAML create no run. A workflow file larger than 500 KB
creates no run; that rejection is a capability error. The job time bound is
`timeout-minutes`, default 360 minutes, and a value above 5 days is a
capability error. GitHub-hosted job execution time is 6 hours. Self-hosted
job execution time is 5 days. A step `timeout-minutes` is optional, has no
default, and cannot exceed 360 minutes
(https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax).
The worker enforces those bounds. A job timeout stops the owned container and
records `cancelled` with a null exit code, a null error, and
`cancel_requested` false. A step timeout stops the container, skips later
steps, and records `failed` with a null exit code and error kind
`STEP_FAILED`. A run that finishes inside the timeout is unchanged. The stop
uses the cancellation grace of SIGINT, 7500 ms, SIGTERM, then 2500 ms
(https://docs.github.com/en/actions/reference/workflow-cancellation-reference).
Caller `run.cancel` on a queued workflow records `cancelled` and does not
start a container. On a running workflow it stops the owned container with
that same grace. The container's main process is a shell that exits on
SIGINT or SIGTERM, so the grace returns as soon as the container stops.
`sleep` keeps the container alive as a child of that shell. The run is
recorded `cancelled` with `cancel_requested` true only
after the container and its service containers are gone. If one is still
present, the run is `lost`, with `cancel_requested` true, error kind
`WORKER_INTERRUPTED`, and cleanup `unresolved`. A new workflow submission
then returns `WORKER_NOT_READY` and a queued workflow job is not started.
Development fixtures still run. This cleanup block does not itself change
`worker.describe` readiness. That block is in memory and ends when this process stops.
Restart removes a container recorded for the attempt, service containers
labeled for it, and their network, or records the attempt `lost` with
cleanup `unresolved` and `cancel_requested` false. The same submission key
returns that run. It is not launched again. A queued workflow can start. A
new attempt that would reuse the unresolved container name or attempt
workspace is refused. The container name is not stored on the run record.
A job matrix is expanded at plan time. GitHub's matrix limit is 256 jobs
per workflow run. Those limits are documented at
https://docs.github.com/en/actions/reference/limits.
`run.logs` pages the executed steps' stdout and stderr with the same 1–65536
byte pages as development fixtures. `end_of_stream` is true only after the
run is terminal and those bytes are consumed. A finished workflow attempt
publishes the regular files it wrote under its workspace. Unchanged snapshot
files are omitted. Symlinks are not followed. `run.artifacts` pages that
manifest with the existing list page of 100. `artifact.read` pages bytes with
the existing 65536-byte log page. GitHub's artifact storage quota depends on
the plan and the limits page states no per-file or per-job count
(https://docs.github.com/en/actions/reference/limits). The manifest rows stay in the run database. When the run is terminal and
container cleanup is confirmed, the attempt directory is removed. A later
`artifact.read` reports that the bytes are not available. This is not an
upload-artifact zip. NS-46 names selected files in that manifest,
including files that match the snapshot, and still does not zip.
Step `if`, job `if`, and job outputs are evaluated with the documented
operators, types, and functions used by this subset
(https://docs.github.com/en/actions/reference/workflows-and-actions/expressions).
Contexts follow the availability table
(https://docs.github.com/en/actions/reference/workflows-and-actions/contexts).
An unavailable context is an error. A missing property of an available
context is an empty string. Workflow `env`, job `env`, step `env`,
`run`, the calling step's `with`, and step and job `name` are
evaluated, including mixed text. A composite `run` is evaluated.
Workflow `name` stays literal. Service `env` stays literal. An action
output `value` is evaluated only when it is one whole expression.
A concurrency group on a workflow or job is stored and evaluated when
the run is accepted. `secrets` is not available there. `queue: max`
with a true `cancel-in-progress` is rejected. On this one worker,
`queue: single` replaces another queued run in that group,
`cancel-in-progress` also cancels the running run, and `queue: max`
keeps at most 100 pending runs.
Job outputs have no special functions in that table, so status functions and
`hashFiles` are not accepted there. `hashFiles` is not implemented. The
selected job runs after the jobs it needs, one at a time, in one
caller-pinned container and one attempt workspace. An output expression that
names `secrets` is not copied. GitHub skips an output whose value contains a
registered secret; this subset has no secret store, so it withholds the
`secrets` context instead of scanning values. Job outputs use the documented
1 MB per job and 50 MB per workflow run, measured here as 1024-based
UTF-16-LE bytes
(https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax).
The syntax page says 1 MB and 50 MB and does not define MB. `case` matches
the expression reference and does not evaluate an unused branch. A property
name may contain `-`. `env.MY-VAR` is that property. The operators table
does not list subtraction, and `-` is not subtraction here.
`GITHUB_ENV`, `GITHUB_OUTPUT`, and `GITHUB_PATH` apply to later steps in the
same job
(https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-commands).
The writing step does not see its own env or PATH update. `GITHUB_*` and
`RUNNER_*` are ignored, and `GITHUB_ENV` cannot set `NODE_OPTIONS`
(https://docs.github.com/en/actions/reference/workflows-and-actions/variables).
`set-env` and `add-path` are not applied. `add-mask` masks later logs in
that job, including each whitespace-separated word, the base64, JSON, and
percent-encoded forms, and the `ghp_`, `gho_`, `ghu_`, `ghs_`, `ghr_`, and
`github_pat_` token prefixes. A partial line is held until the next read.
The commands page says a masked value cannot be set as an output, and its
example writes the value to `GITHUB_OUTPUT` and reads it back. This subset
follows the example: the step output is kept and the log is masked. A job
output that contains an injected secret or a token prefix is omitted, and
the omission is recorded without the value. An `add-mask` value in a job
output is stored as masked text. A later job does not inherit the mask. Workflow `run` and YAML `env` text are
evaluated, including mixed text. A local composite action reads inputs from `with` and the `inputs`
context. Composite actions do not receive `INPUT_*`. `github.action_path`
and `GITHUB_ACTION_PATH` are set only for steps inside that action. A
remote `node24` action with `main` receives `INPUT_*`. Its `GITHUB_OUTPUT`,
env, and PATH files apply to later steps. `GITHUB_STATE` is stored for
that action and is not exported to other steps. The action's `post`
receives those values as `STATE_<name>` and the same inputs. An omitted
`post-if` is `always()`. A failed post fails the job and does not replace
an earlier main-step failure. A caller cancel or a job deadline does not
run `post`. `GITHUB_STEP_SUMMARY` is kept as step evidence and is not
rendered. `github.action_path` is not set for that process. This is not
a GitHub-equivalence claim.
Version 0 fixtures are unchanged.

`worker.describe` advertises the supported methods, capabilities, worker identity,
repository, version, readiness, and limits. `worker --node24 DIR` adds `node24`
to that result, with the directory's content digest and mount `/opt/node24`.
Without the flag the property is absent. A workflow run that uses the mount
records the same digest and the Node 24 version printed in the job container.
A scheduler failure makes `ready=false`
with a `readiness_error`; new submissions then return `WORKER_NOT_READY`.
Existing idempotent submissions can still retrieve their original record.
Inspect records and restart to reconcile interrupted attempts before submitting
new work. When `--runner-image` is configured, startup and each
`worker.describe` also inspect that pin in the worker's Docker context without
pulling. A missing image, unavailable Docker engine/client, unresolved pin, or
inspection timeout makes `ready=false` with a `readiness_error`. Each inspection
is bounded to 2 seconds. A later describe can report ready after the image or
engine recovers, provided the scheduler is healthy. Without `--runner-image`,
readiness does not probe Docker. This check does not execute a job or prove that
a workflow will succeed; submission and run results retain their existing rules.

The fixture object permits only:

- `exit_code`: integer 0–255, default 0.
- `delay_ms`: integer 0–5000, default 0.
- `output`: UTF-8 text, maximum 65536 encoded bytes, default
  `"development fixture completed\n"`.

The worker waits the requested duration, then records the output and exit code.
It never executes fixture text. Logs become available upon completion. Empty
output during queued/running states is not end-of-stream. Synthetic execution has
no artifacts, images, workflows, or source files. Its snapshot ID/digest is SHA-256
of the stored normalized backend/fixture JSON (sorted keys, compact separators,
ASCII-escaped strings); input kind is `development_fixture`.

Example request:

```json
{"jsonrpc":"2.0","id":1,"method":"run.submit","params":{"version":0,"submission_key":"example-1","backend":"development","fixture":{"delay_ms":100,"exit_code":0,"output":"hello\n"}}}
```

This invalid fixture cannot create work:

```json
{"jsonrpc":"2.0","id":2,"method":"run.submit","params":{"version":0,"submission_key":"invalid-1","backend":"development","fixture":{"command":"make test"}}}
```

## Persistence, pagination, and limits

Submission keys are 1–128 characters and scoped to the state directory's stable
worker ID. Omitted fixture defaults normalize to explicit defaults. Same key and
normalized input return the existing run; changed parameters produce
`IDEMPOTENCY_CONFLICT`. Run records, inputs, logs, and keys are retained;
there is no key expiry in this prototype. When a run is terminal and container
cleanup is confirmed, its attempt directory is removed. An unresolved cleanup
keeps that directory. Finished snapshot folders older than 90 days, or beyond
the newest 100, are removed. New submissions stop when the configured disk
budget would still be exceeded after the oldest finished folders are removed.
That refusal does not delete runs, keys, or an in-flight attempt.
The retry window is therefore the entire lifetime of the retained worker state,
including across restarts. No tombstone expiry is needed because no run or key
can be pruned through the API. Deleting the state directory outside the service
discards its identity and history; it is not a supported retry/retention operation.
Workflow artifact manifest rows stay in the run database. The attempt directory
does not. Event payloads are still unsupported. Development fixtures
publish no artifacts. The captured fixture and logs are SQLite values committed
atomically with acceptance/completion, not references to mutable checkout files.

The request limit is 1 MiB including its newline. Queue capacity is 100 queued
runs, excluding the single active run. Log pages are 1–65536 bytes, default 65536;
list pages are 1–100 records, default 20. Log bytes are base64 encoded and cursors
are opaque, scoped to a run. List cursors are scoped to the worker and state
filter. Lists use insertion order; they are live views, not consistent snapshots
across changing state filters. A null list cursor means no further entries at
the time of the query. Log pages always return a next cursor; finality is indicated
by `end_of_stream`, after all output has been read and the run is terminal.
Run identifiers accepted as lookup parameters are nonempty UTF-8 strings of at
most 128 characters; generated IDs are UUIDs. Cursors are nonempty UTF-8 strings
of at most 1024 characters. Malformed, wrong-query, or out-of-range cursor content
produces `CURSOR_EXPIRED`; decoded offsets are bounded to signed 64-bit range.
`run.list` accepts a null state filter as no filter. Runs with unknown IDs produce
`RUN_NOT_FOUND`; unknown state filters and page sizes outside their bounds produce
`INVALID_PARAMS`. Successful responses fit within the same 1 MiB client frame cap.

Cancellation is serialized with completion. First terminal state wins. Active
development fixtures can be cancelled immediately because they own no external
resources. The scheduler may finish its bounded wait before starting another
fixture. Restart marks formerly active runs `lost` with a null exit code and
`WORKER_INTERRUPTED`; it does not retry them. Queued work remains eligible.

## Errors and CLI status

Errors have numeric `code`, readable `message`, and `data.kind`/`data.retryable`.
The current worker never automatically recommends retries (`retryable: false`).

| Numeric code | Kinds |
| --- | --- |
| -32700 | `PARSE_ERROR` |
| -32600 | `INVALID_REQUEST` |
| -32601 | `METHOD_NOT_FOUND` |
| -32602 | `INVALID_PARAMS` |
| -32603 | `INTERNAL_ERROR` |
| -32000 | `VERSION_UNSUPPORTED`, `CAPABILITY_UNSUPPORTED`, `QUEUE_FULL`, `RUN_NOT_FOUND`, `CURSOR_EXPIRED`, `IDEMPOTENCY_CONFLICT`, `WORKER_NOT_READY`, `STORAGE_FULL`, `SOURCE_UNSTABLE`, `ACTION_UNAVAILABLE` |

Startup root mismatch fails before serving requests. SQLite full errors on protocol
operations produce `STORAGE_FULL`; failed acceptance is rolled back without
consuming the submission key. Other database errors produce sanitized
`INTERNAL_ERROR` replies. If the scheduler cannot persist a transition, it stops
and reports not-ready; restart reconciles any active attempt as lost. A
killed worker's owned container is removed on restart or left unresolved.
A configured disk budget covers the state directory, including snapshots,
fetched action trees, and
attempt workspaces. The default is GitHub Actions cache storage, 10 GB per
repository on every plan in the storage table
(https://docs.github.com/en/actions/reference/limits), stored as
`10 * 1024 * 1024 * 1024` bytes. GitHub documents 10 GB and does not define
the byte multiple; this repository uses 1024, matching its 500 KB
workflow-file limit. GitHub may evict cache entries past a repository cache
limit. This budget does not delete run records or an attempt whose container
cleanup is still unresolved. Before it refuses a submission, it removes
attempt directories for terminal runs whose cleanup is confirmed, then
finished snapshot folders past 90 days or the newest 100, oldest first while
the budget still would not fit.
A submission that still would exceed it returns
`STORAGE_FULL`, creates no run, and does not consume the submission key. The
same key still returns a run that was already accepted. The snapshot captured
for a refused workflow submission is removed because it is not yet evidence
of a run. Active runs and their snapshots are not deleted. SQLite full errors
still roll back acceptance the same way. Runs and keys stay until the state
directory is removed. The budget is worker
configuration and is not a `worker.describe` limit. Charged bytes count
each inode once. `worker.describe` includes `privileges`, a list naming each of `network`,
`docker_socket`, `secrets`, `app_key`, `oidc`, `passwordless_sudo`, and
`job_privileges` that the worker gives a job. An empty list is a sandbox. It
also includes `storage`: `budget_bytes`,
`used_bytes`, `low_watermark_bytes` (60 percent), `high_watermark_bytes`
(80 percent), and `pressure` of `ok`, `low`, `high`, or `full`. Only
`full` means another byte would not fit. `status.view` copies that object
onto `worker`. `storage-plan` prints the same fields plus `dry_run`,
`freed_bytes`, `used_after_bytes`, and the finished folders a prune would
remove, each with `kind`, `id`, `bytes`, and `reason` (`age`, `count`, or
`pressure`). The command reads the state database and does not delete
directories. GitHub Free artifact
storage, 500 MB, is an account artifact quota and is not this budget.

CLI results are JSON-RPC envelopes. Exit zero means the requested protocol
operation succeeded, including fetching a failed or active run. **A successful
execution requires `result.state == "succeeded"` and `result.exit_code == 0`, for
the expected `result.input.digest`.** Queued acceptance is not execution success.
Protocol errors exit 1 and print JSON to stdout; local transport/startup errors
exit 1 and print JSON to stderr.

`submit` sends version 0 when workflow flags are omitted. That command
requires `--backend development` and `--key`. Omitted `--exit-code`,
`--delay-ms`, and `--output` use the fixture defaults above.

`submit` sends version 1 when `--workflow`, `--job-id`, and `--event` are
present. `--event` is one JSON value. `--image` is optional. When it is
present it is the caller's digest pin and is not rewritten by the CLI.
`--backend development`
may be present on that command and is not sent; version 1 has no backend
field. The source is the repository the worker was started with. Fixture
options cannot be combined with a workflow submit. A partial set of those
flags exits 2 before a request is sent.

`follow RUN_ID` polls `run.get` and pages `run.logs` until the run is
terminal and `end_of_stream` is true. It prints one canonical JSON-RPC
envelope for each state change and each nonempty log page. The pause between
polls is client pacing, not a protocol or Actions limit. Exit zero means the
run is `succeeded` with exit code 0. Any other terminal state exits 1 after
those envelopes. A protocol error exits 1. `get` and `logs` stay one-shot:
they still exit zero when the protocol call succeeds, including when the run
failed.

`poll --ssh-host HOST --remote-state DIR` sends the same worker methods through
`ssh -o BatchMode=yes`. The remote command is `python3 -m execution_core
--state DIR call`, and that command talks only to the Unix socket in `DIR`.
No listen port is opened. The Mac poll state stays `--state`. Omitting both
ssh flags keeps the local socket. Setting only one of them refuses the pass.
`call` reads one JSON-RPC request from stdin and prints one reply.
When `--ssh-host` is set, the worker repository `origin` must name the
polled owner/name. Before `run.submit`, that host is written into
`poll.json` and the worker repository becomes a clean detached checkout
of the tested SHA. Objects are sent from the Mac clone through
`ssh -o BatchMode=yes`. The host does not fetch from GitHub. A submission
key already recorded for a host stays on that host, including when the
run is lost.

`poll --place` repeats in order. Each value is a JSON object with
`name`, `state`, `cap`, and `image`, and optional `ssh` and `jobs` keys. The name is
what `poll.json` records as the host. A place without `ssh` uses the
local socket in `state`. A place with `ssh` uses the same BatchMode
client as `--ssh-host`. If present, `jobs` is a non-empty list of unique
strings, each naming a configured `--job WORKFLOW JOB_ID` job ID. Invalid
values fail startup with `INVALID_PARAMS`. A place without `jobs` accepts
any job ID. The filter matches IDs across workflows, not rendered job names.
For example, after replacing the placeholders:

```sh
--place '{"name":"first","ssh":"<ssh-alias>","state":"/path/state","cap":1,"image":"sha256:<digest>","jobs":["build"]}'
```

A new job goes to the first place that allows its job ID, whose image
matches, whose worker is ready, whose origin names the polled
repository, and whose queued plus running runs are under `cap`. Availability,
image, and repository mismatches are named in the poll summary. A job with no
eligible ready place is left unrecorded. A job whose eligible ready places are
all at `cap` is
recorded on the poll backlog with `waiting.since` and
`waiting.reason` `capacity`. The pass summary lists that backlog in
`waiting` and does not repeat a `no_host` skip for it. The oldest
waiting job is submitted when an eligible place has room. Capacity pressure is
computed only from places that allow the job. A key already recorded
for a place stays on that place. If a changed allow-list excludes a recorded
claim with an unconfirmed submission, the claim is held with `no_host` rather
than submitted there or redirected to another worker. Existing runs can still
be followed and reported on their recorded place. `--place` is not combined
with `--ssh-host` or `--remote-state`. Omitting `--place` keeps the single-worker
path above. The operator schedules one poller per repository.

The poll state keeps active submissions until terminal reporting completes.
After reporting a `succeeded`, `failed`, or `cancelled` run, or after the worker
confirms that report was already recorded, the poll removes the submission and
retains its key in the `completed` mapping. That key prevents resubmission when
the same event is rediscovered, including placement on a different worker. Older state files without `completed` start with no
completed keys. A versioned migration visits at most 100 legacy references per
pass, records its cursor, and resumes after interruption. Terminal reporting
waits until the migration has visited the reference. New references carry the
current reporting version.
Queued and running submissions, unreachable placements, and terminal posts that
fail or hit a rate limit remain active for retry. Lost runs retain their original
host assignment for reconciliation, even after their error status is recorded.

A `succeeded`, `failed`, or `cancelled` run with an unreadable snapshot cannot
produce a verified final status. The poll reports `snapshot_unreadable` once
and retires the submission after the worker durably records a missing-evidence
disposition. That disposition releases retention protection without claiming a
GitHub status was posted. Lost runs remain tracked even with an unreadable
snapshot. With a commit-status credential it first posts an `error` status; a failed post
keeps the submission for retry. With App reporting it posts no check or status
for that unreadable snapshot. Retirement records no success and does not remove
the worker's run history. The bounded legacy migration records a tombstone
without posting to GitHub. Its dry-run and operational cleanup procedure are
in [reporting and retention](reporting-retention.md). Completed keys are retained
without expiry. Push and
pull-request entries keep only the run id, event, status SHA, host when present, and retry base when present.
Explicit retries consult this metadata and verify the worker run again; normal
poll passes do not query retired runs. Older key-only lists are read as completed
keys without retry metadata.

`diagnose --since` is a local read of the state directory. It is not a
worker method, and the capability version stays 12. `--since` is a
duration (`30s`, `5m`, `2h`, `7d`, `1w`) or an aware ISO-8601 timestamp.
The command prints one JSON object. `runs.accepted` counts stored runs
whose `accepted_at` is at or after that instant. `skips` lists journal
lines from `skip-journal.jsonl` in that same window. A line is
`not_admitted` when the worker refuses a submission before a run is
stored, and `skipped` when a workflow event does not match `on` or the
poll does not start a run. `reason` is a short code and `detail` says
why. The journal is written on every such decision. The file stays at
most 1 MiB; older lines are dropped. A symlink is refused. The printed
object is at most 256 KiB. When the matching lines do not fit, the newest
lines that fit are kept, `truncated` is true, and `omitted_reasons`
counts the rest. Token prefixes, bearer tokens, private-key blocks, and
`token` or `secret` assignments are replaced with `***` in the journal
and again in the object. A local poll and its worker share the state
directory. An ssh worker records admission on the remote state directory;
the poll records its own skips in the local state directory.

Durable format migrations, external backend supervision, and release
compatibility guarantees remain later milestones. The v0 schemas and
checks establish the M1 development contract, not compatibility with workflows.

## Explicit retry of a failed poll submission

`poll --retry-failed KEY` requests one successor to a failed push or
pull-request submission recorded in that poll state. Obtain `KEY` from the
failed worker run's `submission_key`. Keep the same poll state and repository.
The command still performs a normal poll pass. The requested source must be a
current push tip or open pull request at the same tested commit and configured
workflow/job. Otherwise `skipped` includes `retry_not_submitted` and no retry is
created. Historical commits and schedule submissions are not supported by this
flag.

Only `failed` is eligible. `succeeded`, queued, running, lost, and cancelled
runs are refused. The worker holding the failed run must be reachable to verify
its state. Current commit permissions, fork checks, workflow-edit authorization,
and merge-parent checks run again. Repeat any explicit trust/workflow override
needed for this pass; an earlier override is not inherited.

The successor uses a deterministic new submission key derived from the failed
key. The old worker run remains intact. Once reporting completes, the poll keeps
its compact retry metadata in `completed` rather than active `submissions`.
The new poll entry stores `retry_of` and `retry_base`. Repeating the same flag resumes that one successor,
including after a lost submit reply, and never creates another run because the
successor subsequently failed or succeeded. To retry a failed successor, name
that successor's key explicitly.

The retry captures the same source commit with a freshly evaluated event.
A push retry treats changed paths as unavailable so an empty diff against the
already-polled tip does not silently drop the requested job. Current event and
workflow filters still apply. This is not a replay of retained event input or a
browser rerun operation. Success still requires terminal `succeeded` and
`exit_code=0` for the identified input snapshot.

## Final status for a poll submission

Every reportable poll run reaches a final commit status. Missing evidence
receives the durable disposition described above. A setup failure
posts `error`. The poll pass posts that status and retires the
submission. A neutral check uses conclusion `neutral` and still posts
commit status `error`. Once `error` is recorded, `run.status` returns
`skip`. When a successor for that submission key is already recorded,
the pass posts nothing for the original and retires it as superseded.

`submissions list` prints active submissions that have no recorded
final commit status. `--all` includes the others. `submissions inspect
KEY` prints one submission, active or completed. `submissions repair
KEY` posts the missing final status, including `error` when the worker
still returns `retry` for a setup failure, then retires the submission.
It posts `success` only when that is the worker's final state. It does
not post when a successor owns the context. `submissions abandon KEY`
posts `error`, never `success`, and retires the submission with
`abandoned` set. A queued or running run is cancelled first; a run that
is still active after cancel is left in place and nothing is posted.
`submissions retry KEY` submits one successor of a failed push or
pull-request run under the same derived key as `poll --retry-failed`.
Repeating it returns that successor and does not create another run. A live
retry requires `--clone`; the command refuses before checkout unless that path
is the repository returned by `worker.describe`. A submission with a recorded
placement is not redirected to the local worker; this recovery command refuses
it explicitly.

Each command accepts `--dry-run`. A dry run does not post, submit, or
write `poll.json`. `--poll-state` selects the directory that holds
`poll.json` and defaults to `--state`. A live `repair` or `abandon`
reads `--credential-file` only when it posts.

## Capacity wait report

`submissions capacity` reads one poll state's `poll.json` and reports its
persisted capacity waits for the bound repository. Each row includes the
stable submission key, enqueue time, age, event, ref, workflow, and job ID.
The summary includes the repository, observation time, queue depth, and oldest
wait age. The command does not contact a worker or write poll state.

`--alert-after-seconds N` marks the alert `breached` when the oldest wait's
whole-second age is greater than or equal to `N`; otherwise it reports `clear`.
`N` must be positive. Without a threshold, the alert is `not_configured`.
`clear` and `not_configured` exit 0, and `breached` exits 1. Invalid state
or a nonpositive integer threshold exits 2 with alert `unknown`. A
non-integer threshold is rejected by the CLI with exit 2. A future enqueue
time is invalid state.

An external scheduled monitor can run the report and deliver notifications.
The report describes persisted poll state at its read time. It does not
establish poller liveness, current worker availability, resource slot use, or
fairness across repositories. `--poll-state` selects a separate poll-state
directory when it differs from `--state`.

# Changelog

The format is Keep a Changelog. Versions follow semantic versioning.
The current package version is 0.1.32. A published release section
names the wheel and tarball hashes once those files are published.
This file does not reconstruct earlier milestones.

## [Unreleased]

## [0.1.32] - 2026-12-16

- The example launch agent for the Mac CI poller writes its log paths relative
  to the home directory, so the source distribution passes the release text
  check.

- The package version is 0.1.32. A wheel and a source tarball can be built
  from this tree. This change does not create a tag.

## [0.1.31] - 2026-12-16

- An idle worker no longer scans every stored run on each poll for queued runs.
  The worker adds an index on the run state when it opens its database, and an
  idle slot doubles its wait between empty polls from 20 ms up to 1 s. A new
  submission wakes idle slots at once, so pickup stays fast.
- The Mac CI poller logs every job that was queued for the Mac and left the queue
  without a runner taking it (for example a cancelled run), with its run,
  attempt and times, so an unexplained cancel can be traced.
- The Mac CI poller cancels a pull request run that still waits for the Mac when
  the pull request has a newer commit, so superseded runs no longer take a
  slot. Runs that are not pull requests, and pull requests that cannot be
  read, are left alone.
- Every Mac CI VM runs a job-started hook that fails a pull request job before
  its first step when the head repository is not the repository being served
  (a fork, or a deleted fork). The hook file is installed next to the poller.
- The Mac CI poller ignores runs whose head repository is not the repository
  it serves when it decides whether to start a VM or move a hosted job, even if
  the pull request edits the workflow file.
- The Mac CI poller serves several repositories, in the order of
  `MAC_CI_REPOS`. A macOS job that has waited 5 minutes for a GitHub-hosted
  runner is moved to the Mac, even while the Mac is busy, and queues behind
  the running VM. The busy-to-hosted fallback is off unless
  `MAC_CI_BUSY_FALLBACK=1`; GitHub-hosted is used when the Mac is offline.
- A worker can keep a copy of each finished run off the host, in an
  S3-compatible bucket: the run record, its masked output, and the worker's
  journal lines for the run's time window. `run.get`, `run.logs` and the
  new `dashboard --run RUN_ID` answer from the copy when the state directory
  no longer holds the run, for example after a host rebuild. Set it with
  `--log-archive-endpoint`, `--log-archive-bucket` and
  `--log-archive-credentials`, plus an optional separate read credential.
  A failed upload never changes the run; it is retried and shown under
  `log_archive` in `worker.describe`. Retention is the bucket's lifecycle
  rule. Without these flags nothing leaves the host and `worker.describe`
  reports the archive as unconfigured. See `docs/design/log-archive.md`.
- `deploy/mac-tart-runner` runs macOS CI jobs on a Mac, one job per fresh
  Tart VM that is deleted when the job ends. It uses single-use runners scoped
  to one repository, keeps a VM slot free for other work, and sends jobs back
  to GitHub-hosted runners while it is stopped. A busy fallback leaves a run
  with an active job alone, requires the hosted switch to succeed, and re-runs
  the whole run so its routing job can select GitHub-hosted.
- A completed poll record now carries a sequence number and the ref it ran for.
  When the poll state is too big and is trimmed to what a later pass can still
  need, it also keeps the newest three records of each context and ref, so a
  retry still finds its base after the branch moved on. If those records alone
  do not fit, the oldest of them go first, so a save always fits or fails as
  before. Records from before the numbers have none and are trimmed as before.
- Regression tests cover a stored plan whose upload step holds a `retention-days`
  of 0, 91 or an empty value, `compression-level`, or another unknown input:
  the executor does not accept it. The owned-upload design now says an omitted
  `retention-days` is accepted, while an explicit zero or an expression that
  resolves to an empty string fails the 1 to 90 requirement.
- A job waiting for capacity is dropped when nothing needs it to run: its pull
  request is no longer in the complete open list, its branch is no longer in
  the complete branch list, or, for a pull request, a newer waiting job for the
  same context and ref tests another head. Waiting pushes of one branch all
  stay: each commit wants its own result. Each drop is a skip with the reason
  `waiting_pull_closed`, `waiting_branch_deleted` or `waiting_superseded`.
  Nothing was placed or posted for a waiting job, so nothing is left behind.
  Runs already queued on a worker are not touched.
- The poll state file shrinks in two steps when a save would pass its size
  limit. After dropping the completed record of a commit nothing names, it
  keeps only the records of commits a later pass can still need: the head, base
  and merge commit of an open pull request, the tip of the default branch, and
  any commit of a submission that is not retired. A stale branch tip, a trust
  status or a refusal no longer keeps a record alive, which was most of a busy
  repository's file. A state that fits is written whole, and one that still
  cannot fit fails before writing, as before.
- A pull request's poll record now keeps the action (`opened` or `synchronize`)
  its first submission sent. When a claim that never got a run id is released
  as stale, the pull request is walked again with the same action for the same
  merge commit; a push since then is a `synchronize`. Before, the release
  dropped the record, so the new event said `opened` where the run the worker
  already held said `synchronize`. The submit failed with IDEMPOTENCY_CONFLICT
  and aborted every poll pass until the state was edited. A release also drops
  the saved list ETags so the next pass walks the pull request even when GitHub
  answers 304. If the worker still holds the run under the other action (state
  written before the action was kept), the submit is retried once with that one.
- `scripts/check-tmp-space.py` fails (exit 1) when the file system holding a
  worker host's `/tmp` is at or above a limit of space or inodes (80 percent by
  default) and lists the largest top-level entries. `deploy/` has example
  service and timer units that run it every five minutes, so a nearly full
  `/tmp` shows as a failed unit before job setup starts failing. It only reads.
- When a workflow attempt fails setup with the generic text `workflow attempt
  could not be prepared`, the worker now writes a `workflow setup failed:` line
  to stderr with the exception type and, for an OS error, its errno, reason and
  path. The run record keeps the same public text. Before, an operator had to
  guess which call failed.
- A call to a remote worker host that fails while a job is being placed no
  longer ends the poll pass. The host is skipped for the rest of the pass and
  the other jobs go on. A failed checkout never reached the worker, so the
  claim is released: a job that waited goes back to its wait, a new one is
  placed by the next pass. A failed submit may still have created the run, so
  the job becomes a capacity wait pinned to that host; the next pass submits
  the same key there and gets that run back, and never sends it to another
  worker. Before, one reset ssh call aborted the pass and left a claim with no
  run id until the stale-claim release.
- A push or pull request event that the workflow's `on` does not match is now
  dropped by the poller before it is placed or queued, with a `not_triggered`
  journal row, as the worker would have answered after placement. Before, such
  a job, for instance a push to a branch when the workflow lists only main,
  waited behind real jobs for capacity and cost a checkout on a remote host.
  A workflow the poller cannot read still goes to the worker.
- A worker with an `sccache` binary gives trusted jobs a compiler output cache.
  It is a directory of the package cache unit, so it has the same trust
  namespaces, runner image key, repository binding, size and age limits, disk
  budget accounting and freeing before a storage refusal; a fork, an untrusted
  override or a run with no package cache gets none. The binary comes from
  `worker --compiler-cache-binary` or the worker's `PATH`, is mounted read-only
  with a small wrapper, and jobs run as before when there is none. `sccache`
  supports one server per directory, so each job gets a private directory of
  independent copies of the unit's entries; when the job succeeds or fails, the entries
  it added are copied into the unit, which is trimmed to 3 GiB, oldest first.
  A cancelled or timed-out job adds nothing. `RUSTC_WRAPPER`,
  `CARGO_INCREMENTAL=0`, `SCCACHE_DIR` and `SCCACHE_CACHE_SIZE` are defaults a
  workflow can replace, in the shell and in step conditions alike; a workflow
  that sets its own `RUSTC_WRAPPER` or `CARGO_BUILD_RUSTC_WRAPPER`, or asks for
  incremental compilation, gets none of them. The wrapper runs the compiler
  directly when `sccache` cannot start in the image. `worker
  --no-compiler-cache` turns it off. The default `--package-cache-max-bytes`
  is 6 GiB (was 4 GiB), to leave room for compiler output.
- A claim released for never getting a run (a worker call that failed after a
  job left the capacity queue) now also makes its pull request or branch tip
  look new, so the next pass places the missing job. Before, a head already
  marked seen kept the job missing and no check was ever reported for it.
- Workers on the same Docker daemon now admit workflow runs against a shared
  CPU budget. Each job reserves two CPUs plus one for each concurrent service.
  Other repositories can use idle capacity up to their worker and placement
  caps. The Docker daemon label `rookrunner.cpu-budget` can lower the limit.

- The package version is 0.1.31. A wheel and a source tarball can be built
  from this tree. This change does not create a tag.

## [0.1.30] - 2026-11-29

- The poll state file shrinks when it reaches its size limit, not after every
  prune: forgetting closed pull requests and deleted branches frees what the
  completed map keeps for them, and that map is trimmed the next time a save
  would pass the limit. A pull request that one pass's list leaves out because a
  page shifted is forgotten and read as new on the next pass; its completed
  records normally keep it from running a second time (the completed map is
  trimmed when a save would pass the size limit, which can drop the record of a
  commit no listed pull request or branch still names).
- Each poll pass that reads the complete list of open pull requests forgets
  the pull requests that are no longer open, and each pass that reads the
  complete branch list forgets the tips of branches that are no longer listed
  (refs under `refs/heads/` only). Before, the state kept one entry for every
  pull request and branch it ever saw, which kept their commits alive in the
  completed map until `poll.json` reached its 1 MiB limit and every pass failed
  with `STATE_INVALID`. A pass that did not read a list (the unchanged-list
  answer) prunes nothing. Each prune logs a `state_pruned` line with the
  counts on stderr.

- The package version is 0.1.30. A wheel and a source tarball can be built
  from this tree. This change does not create a tag.

## [0.1.29] - 2026-11-28

- The automatic retry of a base-commit refusal decides whether a commit is
  still current from the pull requests and branches the pass just listed, not
  from the heads and tips kept in state. A pull request that has closed, or a
  branch that was deleted or moved, now ends in the superseded error status
  instead of staying deferred. When the pass did not list them, the entry stays
  deferred.

- The package version is 0.1.29. A wheel and a source tarball can be built
  from this tree. This change does not create a tag.

## [0.1.28] - 2026-11-27

- A poll submission blocked because the run's snapshot was not captured at the
  tested commit (`base_commit does not equal the tested commit`) is now retried
  by the poller itself, on by default: one entry per pass, at the commit the
  entry tested, through the same one-key retry as `--retry-failed`, with the
  current trust gates, and at most three times for one original submission
  (`retry_attempt`). The old entry is retired as superseded when the successor
  is submitted. If the commit is no longer a current pull request head or
  branch tip, the old entry's status becomes an error with the text
  `superseded: a newer commit is being tested`, never success, and the entry is
  abandoned. After the third attempt the entry stays blocked for an operator.
  Each decision logs an `auto_retry` line on stderr with the tested commit and
  the status commit.
- A merge ref that GitHub built on an older base than the listed one (the head
  merged onto an ancestor of the base) and that stays that way through the
  recheck and three passes is refused with `merge ref is behind the base; merge
  the base into the branch` instead of the generic mismatch text. Any other
  mismatch keeps its message. A merge ref that catches up during the recheck
  passes in the same pass.
- A poll claim that still has no run id ten minutes after the poller first saw
  it is released and placed again by the next submit, with nothing posted to
  GitHub for it. The poller stamps a claim with `claimed_at` the first time it
  sees it without a run id. A release is logged on stderr as a `claim_released`
  line, recorded in the pass's skipped list and in the diagnostic journal with
  the submission key, the host and the claim's age. If the worker did create
  the run, the submit that follows uses the same key and gets that run back.
- A worker keeps a package download cache per repository and host, on by
  default (`worker --no-package-cache` turns it off). Jobs share cargo's
  registry, git checkouts and package cache lock files, the pip, uv, npm, pnpm
  and yarn caches, the Go module cache, and install directories for tools that
  `cargo install`, `pipx` and `uv tool` put on `PATH`. Build output such as
  `target/`, `node_modules/` and the Go build cache stays in the job. The worker
  chooses the cache from the stored event: pushes to the default branch have one,
  other branches and same-repository pull requests another, and a fork, an
  untrusted override or any other event has none. Each is also kept per runner
  image. The cache counts toward the disk budget, is emptied when it passes
  `--package-cache-max-bytes` (default 4 GiB) while idle, is removed after
  `--package-cache-max-age-days` (default 14) without use, and is freed before a
  run is refused for storage. apt is not cached. A ref the operator lists for
  file-backed secrets, an event without the repository id or default branch, and
  a worker whose repository cannot be verified from `--github-repository` or the
  clone's `origin` remote get no cache. The cache is bound to the repository id
  it was filled for and is emptied for another, a schedule or dispatch event
  without that id gets none, and every step on the cache tree descends through
  descriptors opened without following links.
- Owned artifact uploads now run with `retention-days` from 1 to 90. The
  worker keeps artifacts with the local run. Submission reports the field
  for unsupported upload inputs and invalid literal values.

- The package version is 0.1.28. A wheel and a source tarball can be built
  from this tree. This change does not create a tag.

## [0.1.27] - 2026-11-27

- When the merge ref of a pull request does not match the base and head the
  list gave, the poller now reads the pull request again, up to three times in
  the same pass with a growing wait, before the mismatch counts. A pull request
  whose head or base moved meanwhile is skipped for that pass without a refusal
  and is checked from scratch at the new SHAs on the next pass, with nothing
  reused from the old ones. A merge ref that settles during the wait is used at
  once. A mismatch that persists still counts toward the three-pass refusal.
  Each re-read logs a `trust_recheck` line on stderr that names the listed and
  the current base and head and the merge ref's parents. The trust gate is not
  loosened: authorship, workflow-change and fork refusals are decided on the
  new SHAs exactly as before.
- Job steps default `CARGO_BUILD_JOBS`, `NUM_JOBS`, and `RAYON_NUM_THREADS`
  to the job container's CPU quota and `MAKEFLAGS` to `-j2`. Workflow-defined
  values take precedence. Cargo uses `CARGO_BUILD_JOBS` ahead of `build.jobs`
  in `.cargo/config.toml`. Set the variable in the workflow or pass `--jobs N`
  to Cargo to select another count.
- Each service container now has a one-CPU quota, down from two. Database
  services and other CPU-intensive services may take longer under load.

- The package version is 0.1.27. A wheel and a source tarball can be built
  from this tree. This change does not create a tag.

## [0.1.26] - 2026-11-25

- `worker --cap N` executes up to N accepted runs at once, with separate attempt
  workspaces and container leases. The default is one. Concurrency groups,
  cancellation, storage accounting, and shutdown apply across all execution
  slots. A poll place's `cap` remains its queued-plus-running admission limit.

- The package version is 0.1.26. A wheel and a source tarball can be built
  from this tree. This change does not create a tag.

## [0.1.25] - 2026-11-22

- A `--place` object can include a `jobs` allow-list of configured job IDs.
  New jobs and capacity-waiting jobs skip places that exclude them. Omitting
  the list retains existing placement behavior. Empty, duplicate, non-string,
  or unknown job entries are rejected at startup.
- A stale pull request merge ref (`refs/pull/N/merge`) right after a push is now
  treated as retryable instead of immediately posting a terminal `rookrunner/trust`
  error. While the merge ref settles, the poll skips the pull request without
  posting a trust status and refetches the pull list on the next pass; it posts
  `rookrunner/trust` as `error` and records a refusal only when the mismatch
  persists across three consecutive passes on the same head. A new push resets
  the count, closing the pull request drops it, and a matching merge ref still
  clears any earlier mismatch error.
- An action path is passed as a path, and a path segment that starts with a dash is refused.
- A live submission retry requires the dedicated clone and refuses to clean a
  different worker repository. Submissions assigned to a named placement are
  refused instead of retried on the local worker. Submission inspection marks
  only the tested-commit mismatch as a stuck `STATUS_REFUSED` result.

- The package version is 0.1.25. A wheel and a source tarball can be built
  from this tree. This change does not create a tag.

## [0.1.24] - 2026-11-22

- Poll submissions now carry explicit durable lifecycle states. A capability
  refusal blocks after its first occurrence until the worker engine identity
  changes. A tested-commit mismatch blocks after its first reporting attempt
  until an operator retries or abandons it. Block records retain the error
  fingerprint, first and last observation, count, engine identity, and unblock
  condition; rate limits keep their existing retry behavior.
- `poll inspect`, `poll repair`, `poll retry`, and `poll abandon KEY --reason`
  expose recovery through the poll command. Abandon reasons are retained in
  atomically written tombstones, and retired keys are not rediscovered.
- A commit trust lookup now asks GitHub for one file record instead of the full
  patch-bearing file list. Large commits no longer exceed the poller's 1 MiB
  response limit, and author, committer, and signature checks still use the
  commit metadata.
- A poll state saved before the branch and pull request lists were read page by page is
  now upgraded correctly. Its stored page-one validator carries no record of whether the
  list spanned pages, and GitHub answers that validator with 304 while page one is
  unchanged, so a change on a later page stayed hidden. A list whose validator has no
  paging record is now read in full once, and the record is saved.
- `submissions retry` now checks out the retried submission's tested commit on
  the worker clone before calling `run.submit`. Before, retrying against a
  shared clone left on another commit caused the worker to snapshot the wrong
  HEAD and later refuse status reporting as `base_commit does not equal the
  tested commit`.
- The worker now rejects a `push` or `pull_request` `run.submit` at admission
  with `SOURCE_UNSTABLE` when the repository HEAD does not match the submitted
  `event.after` commit, instead of publishing a mismatched snapshot and queuing
  an unreportable run.
- `submissions list` and `submissions inspect` now report a `STATUS_REFUSED`
  submission as stuck instead of failing, and `submissions abandon` can post
  `error` and retire an already-mismatched run.
- The package version is 0.1.24. A wheel and a source tarball can be built
  from this tree. This change does not create a tag.

## [0.1.23] - 2026-11-20

- When a branch or pull request list reaches the 20-page bound, the poll leaves
  that list unapplied and keeps its previous cache. It no longer submits items
  from the truncated prefix or advances their recorded tips.
- One branch whose workflow file the planner rejects no longer stops the whole poll pass.
  The planner reads every job in a file, so a rejection that names any job, or YAML it
  cannot parse, means the configured job cannot run at that commit. That job is now
  skipped with `workflow_invalid`, as a rejection naming the configured job already was,
  and the pass goes on to the other branches and pull requests. Any other error still
  stops the pass.
- The poll now reads every page of the branch and pull request lists. It asked for one
  page of 100, so once a repository had more than 100 branches the ones sorting after
  the first 100 names, `main` among them, were never polled and got no push runs. A
  list that spans pages is read in full on every pass, because a page's validator does
  not change when a later page does; a list that fits on one page is still read with its
  stored validator. Nothing from a list is applied unless every page was read.
- A poll pass can no longer write a state file that the next pass cannot read. The state
  is read back up to 1 MiB, but it was saved with no size check, so a busy repository's
  record of completed jobs could pass the limit and make every later pass fail with
  `poll state could not be read`. Before a save would go over the limit, the engine now
  drops the completed record of any commit that no open pull request, tip, submission,
  refusal or status still names. If the state still does not fit, the save fails with a
  clear error and leaves the last readable file in place.
- The disk measurement no longer fails when a file or directory is deleted while the
  state tree is being walked. A job container removing its temporary files in an attempt
  workspace could make the walk raise, and the worker then reported `worker storage is
  full` for a disk that was nearly empty. An entry that vanished is not charged. An
  unreadable entry and a missing root still fail the measurement. The worker also now
  writes the `storage refused:` line when the measurement fails or the budget is spent
  while a job runs, as it already did at admission.
- A pull request from one configured GitHub App can change a workflow file. Poll flags
  `--workflow-app-author-id` and `--workflow-app-reviewer-id` name the two App bot
  accounts by numeric id. On a worker whose `worker.describe` reports no `privileges`
  the pull request runs. On a privileged worker, or one that does not say, it runs only
  after an approving review of the exact head from the reviewers App, and the pass after
  that review runs it. Forks, other Apps, people and every commit identity check are
  unchanged. `worker.describe` now lists `privileges`.
- A poll pass no longer stops when one branch cannot be fetched or has moved since it
  was listed. The pass skips that branch, records `branch_fetch_failed` or
  `branch_tip_moved` in its skip list and diagnostic journal, keeps the branch list
  unapplied so the next pass retries it, and goes on with the other branches and pull
  requests. Before, the pass failed with `fetched branch tip does not match the listed
  SHA`, which also hid a failed fetch.
- The worker now writes one line to its error output whenever it refuses work for
  storage: the reason, the incoming bytes, the bytes in use and the budget, plus the
  error number and path when the state could not be measured. The refusal reply to
  the caller is unchanged.
  A full or closed error stream cannot replace that reply: the line is best effort.

- The package version is 0.1.23. A wheel and a source tarball can be
  built from this tree. This change does not create a tag.

## [0.1.22] - 2026-11-13

- `submissions retry` of a pull request run keeps the activity type of the original
  event. Before, the worker refused the retry with `activity_type is required
  for pull_request`.

- The package version is 0.1.22. A wheel and a source tarball can be
  built from this tree. This change does not create a tag.

## [0.1.21] - 2026-11-12

- `submissions migrate` previews or applies one bounded, resumable batch of
  legacy snapshot reporting state. A terminal run whose snapshot is gone gets a
  durable disposition and a poll tombstone, and active or still-reportable runs
  are kept. An error status is posted before the evidence is disposed of, so a
  failed post stays retryable. The first poll also runs the migration.
- The package version is 0.1.21. A wheel and a source tarball can be
  built from this tree. This change does not create a tag.

## [0.1.20] - 2026-11-11

- `submissions capacity` reports the capacity waits persisted in poll state for
  one repository: stable keys, queue depth, the oldest wait age and each wait.
  It reads poll state and does not contact a worker. With
  `--alert-after-seconds N` it reports `clear` or `breached` and exits 0 or 1;
  invalid or missing state reports `unknown` and exits 2.
- Engine releases are an immutable bundle that is published with each release.
  A worker refuses to start on a state format it does not know. Read-only fleet
  inspection reports each unit's engine, and a cohort rollout activates the
  remaining units only after the canary unit passes its gate.
- `submissions retry` also accepts a cancelled run, not only a failed one.
  Before, a retry that was cancelled could not be retried again.
- The package version is 0.1.20. A wheel and a source tarball can be
  built from this tree. This change does not create a tag.

## [0.1.19] - 2026-11-11

- A job that waited for capacity is checked out again before it is submitted
  when the worker uses the poll clone. Before, a later pass could leave the
  clone on another commit, so the worker snapshotted the wrong commit and
  its final status was refused as `base_commit does not equal the tested
  commit`.
- The package version is 0.1.19. A wheel and a source tarball can be
  built from this tree. This change does not create a tag.

## [0.1.18] - 2026-11-10

- A pull request head that already ran also clears a merge-mismatch error
  left on it by an earlier pass. Before, only a pass that fetched the
  merge again cleared it.
- A merge-commit mismatch error on `rookrunner/trust` now turns into a
  success once a later pass finds the merge ref matching the same head.
  Before, the error stayed and the pull request stayed red.
- The package version is 0.1.18. A wheel and a source tarball can be
  built from this tree. This change does not create a tag.

## [0.1.17] - 2026-11-10

- `diagnose --since` prints one JSON object for a state directory. The
  window is a duration or an aware timestamp. The object counts runs
  accepted in that window and lists why later runs were skipped or not
  admitted. Those decisions are written to `skip-journal.jsonl` as they
  happen. Token-shaped and secret-shaped text is replaced with `***`.
  The object is at most 256 KiB, and the journal file is at most 1 MiB.
- Worker storage counts each inode once. A second hard link no longer makes a mostly empty budget look full.
- `worker.describe` and `status.view` report the disk budget, charged bytes, 60% and 80% watermarks, and pressure (`ok`, `low`, `high`, or `full`).
- `storage-plan --dry-run` lists finished folders a prune would remove and the bytes those folders hold. The command does not delete them.
- A poll submission reaches a final commit status. A setup failure posts
  `error`, including when its check conclusion is `neutral`, and a later
  decision is `skip` once that `error` is recorded. A successor for the
  same submission is retired without another post.
- `submissions list` shows poll submissions that have no final commit
  status. `inspect`, `abandon`, `retry`, and `repair` act on one
  submission. Each command accepts `--dry-run`. `repair` posts the
  missing final status, including `error` after a setup failure.
  `abandon` posts `error` and does not post `success`.
- `check` compares one selected job with the capability floor of the
  deployed engine. `--engine-version` names that engine. Omitting it
  uses the version `worker.describe` reports. `--repository` is the
  directory of local reusable workflows and local actions. Omitting it
  checks one file. A missing capability
  names the capability and the minimum engine version. Submission
  refuses that plan before it stores a run. `workflow.job` requires
  0.1.0, `step.continue-on-error` requires 0.1.6,
  `permissions.id-token-write` requires 0.1.8, and
  `upload.retention-days` requires 0.1.16.
- The worker writes `worker-health.json` about every five seconds.
  A missing, stopped, or stale file is reported as `worker_unavailable`
  with reason `absent`, `stopped`, or `heartbeat_stale`. Records older
  than 15 seconds are stale. The file is replaced by rename, so a reader
  never sees a partial record.
- Jobs that wait for capacity stay on a backlog and run oldest first
  when a place has room. A later pass does not log another skip for
  them.
- The package version is 0.1.17. A wheel and a source tarball can be
  built from this tree. This change does not create a tag.

## [0.1.16] - 2026-11-02

- A repeated poll submission that returns an earlier storage-full setup
  refusal is retried once with a distinct, stable submission key.
- `actions/upload-artifact` accepts `retention-days` as an integer from
  1 to 90. The value is validated and recorded, but the worker does not
  enforce it as an artifact expiration policy.
- Resource-scheduling decision proposals and a private managed-capacity
  cost and design study are added. They do not select or implement a
  scheduler or a managed service.
- An experimental GitHub runner registration and webhook-intake module is
  included. It is disabled unless `ROOKRUNNER_EXPERIMENTAL_GITHUB_RUNNERS=1`
  is set. It has no CLI command or HTTP listener, and does not execute jobs.
- CI checks documentation for links to unpublished packages and dead
  external links.
- The package version is 0.1.16. A wheel and a source tarball can be
  built from this tree. This change does not create a tag.

## [0.1.15] - 2026-10-28

- Pending commit statuses can be recovered from the worker's stored request.
  The poller posts only a terminal worker state that matches the recorded
  reconciliation candidate.
- Completed poll submissions are pruned after reporting finishes while their
  keys remain available for idempotency and explicit retries.
- Remote worker calls use the configured worker timeout plus a ten-second
  startup margin.
- Idempotency conflict errors identify differing request fields without
  exposing their values.
- A workflow-file change can be allowed for one poll only at the exact
  owner-approved pull-request head SHA.
- A runnable, read-only local web dashboard option and shared synthetic
  comparison fixture are available alongside the terminal dashboard.
- The package version is 0.1.15. A wheel and a source tarball can be
  built from this tree. This change does not create a tag.

## [0.1.14] - 2026-10-27

- A poll pass records an error for one run and carries on with the
  other runs, instead of stopping at the first bad run.
- Final commit-status posts are retried with backoff (1, 2, and 4
  seconds). Rate limits are not retried.
- A new `reconcile` subcommand finds final runs whose status may still
  show pending, skips any context GitHub already shows as final, and
  re-posts the recorded result. The newest run for each context and
  commit decides whether a run is final.
- The package version is 0.1.14. A wheel and a source tarball can be
  built from this tree. This change does not create a tag.

## [0.1.13] - 2026-10-27

- In App-key mode, a refused pull request's trust status and a
  sign-off status carry their reason as the status description. The
  App-key commit status carries its refusal reason as the description,
  so a failure such as the workflow-edit gate says why it refused. Run
  statuses and the CLI poster are unchanged.
- The package version is 0.1.13. A wheel and a source tarball can be
  built from this tree. This change does not create a tag.

## [0.1.12] - 2026-10-26

- Refused pull request runs post their refusal status before a worker
  is selected, so a refusal no longer depends on worker availability.
- Worker readiness reports an unavailable runner image as not ready
  instead of ready.
- The worker socket timeout is configurable instead of a fixed value.
- Check records written before a run's progress are accepted, so a
  run that finishes quickly still reports its check.
- Poll state tracks disk usage incrementally rather than walking the
  whole state directory on every submit and prune.
- Failed poll submissions retry with a distinct idempotent key, so a
  retry does not collide with the original submission.
- Setup failures map to neutral checks instead of failing the check
  run as a CI failure.
- A merge refused because the base branch moved posts an error
  status, and a merge is built on the moved base.
- Writers may change workflows under the PR workflow flag.
- A configured job that the workflow at a commit does not define is
  skipped instead of failing the run.
- The terminal dashboard keeps raw rows aligned, and stored run logs
  display as terminal data: carriage returns and control bytes no
  longer drive the terminal.
- Design and investigation documents for managed runners, scheduling,
  shared caches, capacity, and the CI dashboard are added. They
  describe proposals, not shipped behavior.
- The package version is 0.1.12. A wheel and a source tarball can be
  built from this tree. This change does not create a tag.

## [0.1.11] - 2026-10-19

- The worker enforces the per-job disk budget during the run, not
  just at admission. A submission that would exceed the budget is
  refused, and a running job that breaches the budget is stopped.
  The breach is latched on the lease for the run, and the budget
  watch runs past startup until the container is confirmed stopped.
- A per-job OIDC token mint fails closed when its audit record
  cannot be written: no token is issued unless the mint is recorded
  in `oidc-audit.jsonl`. Each mint and each refusal stays one line
  in that file, without the token.
- Secret and token eligibility comes only from the authenticated
  actor, never the commit author. A pull request run withholds actor
  eligibility, so a fork, an override run, and a run the secret
  allowlist does not match receive no secret and no token.
- Passwordless sudo still drops every capability. It then keeps
  `SETUID`, `SETGID`, `AUDIT_WRITE`, `CHOWN`, `DAC_OVERRIDE`, and
  `FOWNER`. `DAC_READ_SEARCH` is no longer kept; the apt, unlink,
  and workspace flows from 0.1.7 still work. A job without that
  opt-in still sets no-new-privileges and adds no capabilities.
- A low-severity hardening batch is included: state files are
  owner-only, an empty or missing run database fails closed instead
  of resetting, an unreachable engine is reported as not-ready, a
  full disk during capture reports storage exhaustion, deeply nested
  input is refused with a structured error naming the limit, the
  status page answers under a bounded budget, and the worker service
  file bounds its start loop with delayed restarts.
- The package version is 0.1.11. A wheel and a source tarball can be
  built from this tree. This change does not create a tag.

## [0.1.10] - 2026-10-19

- The `seccomp-personality.json` profile shipped for
  `worker --job-privileges` is regenerated from the current
  Docker default profile. The prior profile had no `clone3`
  entry, so a job container on a `--job-privileges` worker could
  fail during container setup on current Linux Docker, where
  `clone3` needs an ENOSYS fallback when `CAP_SYS_ADMIN` is
  absent. The regenerated profile allows `clone3` with
  `CAP_SYS_ADMIN` and returns ENOSYS (38) without it, and adds
  no `pivot_root` allowance. `worker --job-privileges` is off
  by default. The `personality` allowance stays restricted to
  the values `setarch` needs: 0, 262144, and 0xffffffff, with
  no unconditional entry. The capability version stays 12.
- The package version is 0.1.10. A wheel and a source tarball can be
  built from this tree. This change does not create a tag.

## [0.1.9] - 2026-10-19

- `worker --job-privileges` is off by default. A job container on a
  worker started with it keeps `--cap-drop ALL` and adds only
  `CAP_SYS_CHROOT`, plus a seccomp profile that allows
  `personality` on top of the Docker default profile. That
  allowance is restricted to the values `setarch` needs: 0,
  262144, and 0xffffffff. The profile ships as
  `seccomp-personality.json`. It is derived from the Docker
  default profile. Without the flag, the job container
  arguments are unchanged. The flag composes with
  `--passwordless-sudo`. A step running as the job user gets the
  `personality` allowance directly. `chroot` takes effect for
  steps running as root, for example under
  `--passwordless-sudo`. That serves a chroot smoke step and a
  bench step that runs Callgrind under `setarch`. The capability
  version stays 12.
- The package version is 0.1.9. A wheel and a source tarball can be
  built from this tree. This change does not create a tag.

## [0.1.8] - 2026-10-19

- A pre-commit hook rejects an unformatted staged Python file under
  `src/` or `tests/`. It checks the staged blob, not the working
  tree. `scripts/install-hooks.sh` points a clone at the hook. CI
  still runs `ruff format --check`.
- A design for OIDC identity tokens records Rookrunner as an OIDC
  issuer. A job can trade a short-lived signed token for a cloud
  credential without a long-lived cloud secret. Every cloud trust
  policy names the new issuer.
- Signing keys are RSA files of at least 2048 bits under `oidc/` in
  the key directory. Each file is named by its RFC 7638 thumbprint,
  and `oidc/active` names the key that signs. Every key is
  published, and only the active key signs. `oidc publish` writes
  `.well-known/openid-configuration` and `.well-known/jwks.json`
  with only the public key members. It refuses a non-https issuer,
  an issuer with a query, a fragment, user info, or a trailing
  slash, and an output directory inside the key directory.
- Token claims hold the issuer, the audience, the subject, the
  repository, the ref, the commit, the run, and the workflow. The
  subject is `repo:<owner>/<repo>:ref:<ref>`, or
  `repo:<owner>/<repo>:pull_request` for a same-repository pull
  request. A token lives for five minutes. The mint decision
  refuses a fork, an override run, and a run the secret allowlist
  does not match. A same-repository pull request also needs the
  pull-request opt-in.
- A per-job token endpoint runs only when the worker is started
  with `worker --oidc-issuer`. That flag is off by default. A job
  must grant `id-token: write`, and the run must be trusted. A job
  that passes gets `ACTIONS_ID_TOKEN_REQUEST_URL` and
  `ACTIONS_ID_TOKEN_REQUEST_TOKEN` in every step. A job that does
  not pass runs without them, and the refusal is audited. A passing
  job on the `none` network fails before its first step and names
  `--network bridge`. Each mint and each refusal is one line in
  `oidc-audit.jsonl`, without the token. The capability version
  stays 12.
- The package version is 0.1.8. A wheel and a source tarball can be
  built from this tree. This change does not create a tag.

## [0.1.7] - 2026-10-18

- Passwordless sudo still drops every capability. It then keeps
  `SETUID`, `SETGID`, `AUDIT_WRITE`, `CHOWN`, `DAC_OVERRIDE`,
  `DAC_READ_SEARCH`, and `FOWNER`. Root in that job can chown and
  chmod the apt partial directories, unlink a file in a mode-0700
  directory owned by another user, and stat a mode-0700 workspace
  owned by the job user. A job without that opt-in still sets
  no-new-privileges and adds no capabilities.
- The package version is 0.1.7. A wheel and a source tarball can be
  built from this tree. This change does not create a tag.

## [0.1.6] - 2026-10-17

- A step `continue-on-error` may be true, false, or an expression that
  evaluates to a boolean. When the step fails and the value is true,
  the outcome is failure, the conclusion is success, and the job
  continues. A later step sees `success()` as true. False, or an
  omitted key, still fails the job. A non-boolean is rejected. Job
  `continue-on-error` and a composite step's `continue-on-error` stay
  unsupported. The capability version stays 12.
- A poll can record the pending status it already posted when the run
  has since finished. That record is not a terminal state. A later pass
  still posts the finished state. A terminal state that does not match
  the run is still refused.
- The package version is 0.1.6. A wheel and a source tarball can be
  built from this tree. This change does not create a tag.

## [0.1.5] - 2026-10-17

- A same-repository pull request with a listed association goes on
  to the per-commit write check instead of being refused for the
  association alone. A fork, a missing association, and an
  unrecognized association are still refused.
- A commit authored by a GitHub App passes the author check only
  when GitHub reports the type as Bot and GitHub committed and
  signed it as web-flow.
- `--allow-pr-workflow` still accepts only OWNER, MEMBER, and
  COLLABORATOR.
- The package version is 0.1.5. A wheel and a source tarball can be
  built from this tree. This change does not create a tag.

## [0.1.4] - 2026-10-14

- A poll pass keeps going when an older claimed run has no readable
  snapshot. That run is skipped and its submission stays. Later runs
  still post. Any other status refusal stops the pass.
- The source distribution omits `tests` and `scripts`. The published
  package keeps the same private-key header check without a header
  line in `checks.py`.
- The App private key directory is configurable. `--key-dir` overrides
  `ROOKRUNNER_KEY_DIR`. The default is `$XDG_CONFIG_HOME/rookrunner/keys`,
  or `~/.config/rookrunner/keys` when that variable is unset. The
  directory stays mode 0700 and `private-key.pem` stays mode 0600.
  Migration: set `ROOKRUNNER_KEY_DIR` or move keys. The file store is
  `~/.config/rookrunner/files/<owner>/<repo>/`, or the same path under
  `$XDG_CONFIG_HOME`.
- Release text is checked before publish. The check rejects private
  infrastructure, hostnames, personal paths, and internal tooling in
  the changelog, the release notes, the docs, the title, the tag
  message, and the built artifacts. Example domains are allowed, as
  is a noreply address at github.com.
- The worker unit keeps the state directory and the clone writable
  and mounts the rest of the filesystem read-only. It drops
  capabilities and limits address families to Unix sockets and IP.
- Job and service containers are created with a memory limit of 4g,
  no swap beyond that limit, a process limit of 1024, and a CPU limit
  of 2.
- The project license is the MIT License.
- `SECURITY.md` states the private reporting path, the socket and state
  modes, and that local mode is not a sandbox for a hostile repository.
- The README records M3 as implemented, the license, the PyYAML 6.0.3
  startup requirement, and the untrusted-code refusal.
- The package version is 0.1.4. A wheel and a source tarball can be
  built from this tree. This change does not create a tag.

## [0.1.3] - 2026-10-11

- A host copy of the worker unit must set `NoNewPrivileges=yes`.
  The repository unit sets that directive. A copy that omits it
  is reported by systemd as `NoNewPrivileges=no` and must be set
  to `yes`. This note does not edit a running unit.
- A host that upgrades onto a tree where the job network defaults
  to `none` adds `--network bridge` on that host's unit when jobs
  need egress. Cargo and pip need it. The repository unit omits
  the flag.
- Job containers use Docker network `none` by default.
  `worker --network bridge` opts in to egress. Service containers start
  only with that opt-in.
- Every engine call uses the Docker context named `default` unless
  `worker --docker-context` or `ROOKRUNNER_DOCKER_CONTEXT` names one.
  An inherited `DOCKER_CONTEXT` or `DOCKER_HOST` does not select the
  engine. The scheduler thread uses that same context.
- A bash or sh `run` script quotes each `${{ }}` value. An unquoted
  value is single-quoted. A value already inside double quotes is
  escaped. A value already inside single quotes escapes `'`. Another
  shell, or a context the script cannot prove, is refused. An
  expression in `eval` or in a shell `-c` command is refused.
  A brace group or an `if`, `while`, or `for` body does not hide it.
  A backslash in that command name does not hide it either.
  A backslash before a newline is not part of that name.
  `$'eval'`, `$"eval"`, and a command substitution used as the
  command name are refused when that command contains an expression.
  An unquoted `*`, `?`, or `[` in that command name is refused the
  same way. The `[` command stays accepted. An unquoted `{` in that
  command name is refused the same way. `builtin eval` is refused the
  same way.
- A missing or unrecognized pull request author association is
  refused. A pushed tip commit, and every commit on a pull request,
  needs an author and a committer with `write` or `admin` permission
  on the repository, as GitHub reports it. A commit without a GitHub
  account, or one whose permission GitHub does not return, is refused.
  Without `--app-key` that request has no credential and the commit is
  refused. The `web-flow` committer passes only when GitHub verified
  the signature. `--allow-untrusted` still runs one named SHA.
- A pull request that changes a workflow file is refused. The pass
  reads the diff from the base to the head and does not run
  `refs/pull/<number>/merge` for that pull request unless
  `--allow-pr-workflow` names the author association (`OWNER`,
  `MEMBER`, or `COLLABORATOR`). A missing association does not match.
  A diff that cannot be read is refused the same way. The fetched
  merge commit is checked out only when its first parent is the
  listed base and its second parent is the listed head. The flag is
  not stored.
- A job container is created with `--security-opt no-new-privileges`
  and `--cap-drop ALL`. A service container keeps the engine's default
  capability set, including `CAP_CHOWN`, and sets no-new-privileges.
  It does not receive `--cap-drop` or `--cap-add`. The account-setup
  container stays root so it can write passwd. Passwordless sudo is
  off unless the worker is started with `--passwordless-sudo`. That
  flag writes a sudoers file, omits no-new-privileges, keeps only
  `SETUID`, `SETGID`, and `AUDIT_WRITE`, and warns that the job can
  become root. With `--docker-socket` that is control of the host
  engine. By default a step cannot gain privileges through sudo.
- The package version is 0.1.3. A wheel and a source tarball can be
  built from this tree. They are not published. This change does
  not create a tag.

## [0.1.1] - 2026-10-10

- The release workflow fetches the annotated tag before `git verify-tag`.
  Checkout had replaced the tag ref with the commit.
- The package version is 0.1.1. A wheel and a source tarball can be
  built from this tree. They are not published.

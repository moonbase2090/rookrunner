# SPDX-License-Identifier: MIT

"""One poll pass for one configured repository.

The operating system's scheduler starts this command. The pass lists
branch heads and open pull requests, fetches into the dedicated clone,
submits each new SHA, and posts commit statuses. It then exits. It is
not a resident service, a listener, or a runner registration.

List requests are conditional. On the credential-file path they send
no credential, and that file is read only when a status is posted.
With ``--app-key``, the key is read once to mint an installation
token for the GETs in the pass, and again when a post is about to be
sent. That list token is scoped to the repository, carries the
permissions the installation currently grants, and is revoked when
the pass ends. It is not written to state.
A response whose rate-limit header reports nothing remaining is
not applied, and the pass makes no further HTTP request. The next pass
starts from the last saved checkpoint.

Local rules, not GitHub-equivalence claims:

- The first observation of a branch uses forty ``0`` characters as
  ``before`` and reports the diff unavailable.
- A later push diffs the stored tip against the new tip.
- A pull request's activity is ``opened`` the first time it is seen
  and ``synchronize`` when its head or merge SHA changes.
- A missing ``refs/pull/<number>/merge`` is recorded and runs nothing.
- Each skip is appended to ``skip-journal.jsonl`` in this state directory.
- A selected workflow that is not a tracked file in the tested commit
  is recorded as skipped and the pass continues. The tip is still
  stored. A workflow that is not a regular file, and any other capture
  failure, stops the pass.
- A fork, a head repository other than the owner repository, or
  untrusted code is refused with a warning that names the reason. It
  is not silently skipped. ``--allow-untrusted SHA`` runs that one
  pull-request head or push tip and the run records the override. The
  flag is not stored and it is not the default. The head and base
  repository ids match only when both are integers and equal. A null
  head repository is a fork. The full name is not the comparison.
- A pull request's author association must be OWNER, MEMBER, or
  COLLABORATOR. A missing association, and one GitHub does not list,
  is refused.
- A pushed tip commit, and every commit on a pull request, needs an
  author and a committer with write or admin permission on the
  repository, as ``/collaborators/{login}/permission`` reports it. A
  commit identity without a GitHub account is refused. So is a
  permission request that GitHub answers with 401, 403, or 404.
  Without ``--app-key`` that request carries no credential and GitHub
  answers 401. The committer ``web-flow`` passes only when GitHub
  verified the commit signature, and the author is still checked.
  GitHub's commit list for a pull request must name exactly the
  commits the head has and the base does not reach in the clone. It
  lists at most 250 commits, and a longer pull request is refused.
- A pull request that changes a workflow file is refused with a
  warning that names the path. A workflow file is a configured job
  path, or a file directly in ``.github/workflows/`` whose name ends
  in ``.yml`` or ``.yaml``. A nested path does not count. The diff is
  the pull base against the head. When that diff cannot be read, the
  pull request is refused. The fetched merge commit is checked out
  only when its first parent is the listed base and its second parent
  is the listed head. Any other commit is left unchecked and creates
  no run. ``--allow-pr-workflow ASSOCIATION`` runs
  that pull request when the author association is the named
  ``OWNER``, ``MEMBER``, or ``COLLABORATOR``. With the flag, any other
  listed association on a same-repository pull request runs when
  ``/collaborators/{login}/permission`` reports the author as write,
  maintain, or admin, since GitHub reports owners and members to an
  app as ``CONTRIBUTOR``. A fork and a missing association never match.
  A refusal from that lookup is not stored, so each pass asks again.
  The flag is not stored and it is not the default.
- A refused same-repository pull request gets a ``rookrunner/trust``
  failure status on the head SHA with the reason, once per head and
  reason. When a later pass lets that head run, the status turns to
  success. A fork posts nothing. A merge-commit mismatch is retryable:
  it holds the pull request list and posts no status while the merge ref
  settles, and posts an error status only if the mismatch persists for
  three consecutive passes on the same head.
- A repository with ``.github/CODEOWNERS`` at the pull base or head
  gets a ``rookrunner/signoff`` status on the head SHA. Patterns are
  the union of the two blobs. A protected path without
  ``mb2090-signoff`` is a failure. No CODEOWNERS blob is skipped and
  recorded. The pass does not apply the label and does not run
  ``signoff.yml``.
- A terminal run whose snapshot is not readable posts an ``error``
  status with the reason as its description, in token mode. The
  submission stays, and a later pass tries that run again. The pass
  still posts every later run. App-key mode keeps the skip. Any other
  status refusal stops the pass.
- After posts and before the final state save, the pass calls
  ``poll.record`` on the single caller and on each place whose origin
  was accepted. ``PollError`` and ``OSError`` from that call are a
  ``poll_stamp`` skip. Checkpoints do not call it. A pass that raises
  before that call leaves the previous stamp.
- The submission key is ``poll-`` plus the SHA-256 of the repository,
  event, tested SHA, workflow, and job. A schedule run also hashes the
  due minute and the cron. Leaving that part off keeps the key the same.
- A schedule is read from workflow files on the default-branch tip.
  The first time a workflow is seen, the latest due minute is stored
  and nothing is submitted. A later pass submits at most that newest
  due minute. The minute and the tip SHA are stored before submit.
  A lost reply retries that SHA, including after the branch moves.
  The cursor is stored after the submit. The check context ends in
  ``/schedule``.
- ``dispatch`` is a separate command. This pass does not submit
  ``workflow_dispatch`` and it does not listen for that event.
- An ssh host checks the worker repository ``origin`` owner/name. The
  host is written into ``poll.json`` before submit, and the tested SHA
  is checked out there from this clone. A key recorded for another host
  is left where it is.
- ``--place`` selects a worker in the given order. The place image
  matches ``--image`` when that flag is set, and the worker runner image
  when ``--image`` is omitted. A place that is not ready, full,
  unreachable, or a different repository is named in the summary. A job
  with no ready place is left unrecorded. A job that has a ready place
  but no free cap is recorded as waiting for capacity, with the time it
  started waiting and the reason ``capacity``. The summary lists that
  backlog in ``waiting``. Later passes do not add another ``no_host``
  skip for it. When a place has room, the oldest waiting job is
  submitted first. A recorded place stays, including when its run is lost.
- A queued run is cancelled 24 hours after acceptance and reported as
  ``error``. An older SHA is not cancelled because a newer push arrived.
- This pass lists branches and open pull requests. It does not list tags.

https://docs.github.com/en/actions/reference/limits
https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api
https://docs.github.com/en/rest/commits/statuses
"""

import contextlib
import fcntl
import hashlib
import importlib.util
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, UTC

from .checks import post_check_flow, post_commit_status
from .diagnose import DiagnoseError, append_skip, record_skip
from .reconcile import post_with_retry
from .cron import cron_matches, parse_cron, schedule_decision
from .plan import PlanError, workflow_job_ids, workflow_on
from .poll_migration import VERSION as REPORTING_VERSION
from .poll_migration import migrate_reporting, reporting_ready
from .protocol import MAX_LIST_PAGE, Fault, canonical, is_integer, strict_json
from .status import (
    StatusError,
    github_state,
    header_remaining,
    post_status,
    read_credential,
    status_url,
)
from .trigger import (
    COMMIT_PATH_LIMIT,
    MAX_CHANGED_FILES,
    schedule_expressions,
    submission_triggered,
)

# Self-hosted job queue time.
# https://docs.github.com/en/actions/reference/limits
QUEUE_LIMIT = timedelta(hours=24)
# A claim is written just before a job is submitted and gets its run id in the
# same pass. One that still has none after this long belongs to a pass that
# died, so it is released and placed again. GitHub itself waits about a minute
# to assign a runner, so ten minutes leaves room for a slow submit.
CLAIM_STALE_SECONDS = 600
_PULL_REF = re.compile(r"refs/pull/([0-9]+)/merge")
# One response page. GitHub's maximum page size is 100.
# https://docs.github.com/en/rest/using-the-rest-api/using-pagination-in-the-rest-api
PAGE_SIZE = 100
_MAX_LIST_PAGES = 20
# Local bounds. They are not GitHub limits.
_GET_TIMEOUT_SECONDS = 10
_GIT_TIMEOUT_SECONDS = 30
_MAX_BODY = 1024 * 1024
_MERGE_MISMATCH_LIMIT = 3
# A merge ref that does not match the listed base and head may only mean the pull
# request moved while the pass ran. Re-read it this many times in the same pass,
# waiting this long, then twice that, and so on, before the mismatch counts.
_MERGE_RECHECK_LIMIT = 3
_BASE_COMMIT_REFUSAL = "base_commit does not equal the tested commit"
# A run whose snapshot was not captured at the tested commit cannot report for
# it. The poller retries it itself, one entry per pass and this many times for
# one original submission, and then leaves it blocked for an operator.
AUTO_RETRY_LIMIT = 3
SUPERSEDED_TEXT = "superseded: a newer commit is being tested"
_MERGE_MISMATCH_MESSAGE = "fetched merge commit does not match the listed head"
# GitHub builds ``refs/pull/N/merge`` when a pull request changes and does not
# always rebuild it when the base branch moves. A merge of the listed head onto
# an older base is stale, not wrong, and merging the base into the branch makes
# GitHub build a new one.
_MERGE_BEHIND_MESSAGE = "merge ref is behind the base; merge the base into the branch"
_RECHECK_DELAY_SECONDS = 1.0
_ZERO = "0" * 40
_WORKFLOW_ABSENT = "workflow must be tracked or explicitly included"
# The worker's plan error when the workflow at that commit has no such job.
_JOB_ABSENT = "no selected job"
_YAML_REJECTED = "workflow YAML is not accepted"
_SNAPSHOT_UNREADABLE = "snapshot is not readable"
_SIGNOFF_CONTEXT = "rookrunner/signoff"
_TRUST_CONTEXT = "rookrunner/trust"
_GATE = None
_SHA = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")
_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,99})")
_REPOSITORY = re.compile(rf"{_NAME.pattern}/{_NAME.pattern}")
_SSH_HOST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}(?:@[A-Za-z0-9][A-Za-z0-9._-]{0,63})?$")
_IMAGE_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


class PollError(Exception):
    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind


def is_capacity_wait(entry):
    """Return whether an entry is an unplaced capacity wait."""

    waiting = entry.get("waiting") if isinstance(entry, dict) else None
    return (
        isinstance(waiting, dict)
        and waiting.get("reason") == "capacity"
        and "run_id" not in entry
        and "host" not in entry
    )


class _Budget:
    def __init__(self):
        self.stopped = False

    def observe(self, remaining):
        if remaining == 0:
            self.stopped = True


def queue_expired(accepted_at, clock):
    """Return whether a queued run has waited 24 hours since acceptance."""

    if not isinstance(accepted_at, str):
        return False
    try:
        accepted = datetime.fromisoformat(accepted_at)
    except ValueError:
        return False
    if accepted.tzinfo is None:
        return False
    return clock - accepted >= QUEUE_LIMIT


_STORAGE_SETUP_REFUSAL = "worker storage is full"


def retry_submission_key(key):
    """The key of the one retry of a submission. It matches the explicit retry key."""

    return "poll-" + hashlib.sha256(("retry\0" + key).encode()).hexdigest()


def has_successor(state, entry):
    """Return whether a derived retry of ``entry`` is already recorded.

    The successor owns the status context. Posting again for the original
    would replace that result.
    """

    if not isinstance(state, dict) or not isinstance(entry, dict):
        return False
    key = entry.get("key")
    if not isinstance(key, str):
        return False
    successor = retry_submission_key(key)
    for other in state.get("submissions") or []:
        if not isinstance(other, dict) or other is entry:
            continue
        if other.get("key") == successor or other.get("retry_of") == key:
            return True
    completed = state.get("completed") or {}
    if isinstance(completed, list):
        return successor in completed
    if not isinstance(completed, dict):
        return False
    if successor in completed:
        return True
    return any(
        isinstance(meta, dict) and meta.get("retry_of") == key for meta in completed.values()
    )


def resubmit_after_setup_refusal(caller, params, submitted):
    """Retry once when a same-key reply is a storage-full setup refusal.

    The worker returns the earlier failed record for a repeated key, so that
    record is not a new run. A storage refusal is retry-class: once the worker
    has room, a run under a derived key is the correct outcome. The retry is
    submitted once and its reply is returned without a second retry.
    """

    key = params["submission_key"]
    error = submitted.get("error") if isinstance(submitted, dict) else None
    if (
        submitted.get("state") != "failed"
        or not isinstance(error, dict)
        or error.get("kind") != "SETUP_FAILED"
        or _STORAGE_SETUP_REFUSAL not in str(error.get("message", ""))
    ):
        return submitted
    retry = retry_submission_key(key)
    return caller("run.submit", {**params, "submission_key": retry})


def submit_run(caller, params):
    """Submit a run; when the worker holds this key under the other pull action, use that.

    A pull request event says ``opened`` or ``synchronize``. A claim whose run
    id was lost is placed again under the same key, and the worker refuses the
    submit when the event differs. The state that kept the first action may be
    missing (written before it was kept), so the only difference left is the
    action: try the other one once, and keep it in ``params`` for what follows.
    """

    try:
        return caller("run.submit", params)
    except PollError as exc:
        event = params.get("event")
        other = {"opened": "synchronize", "synchronize": "opened"}.get(
            event.get("action") if isinstance(event, dict) else None
        )
        if (
            exc.kind != "IDEMPOTENCY_CONFLICT"
            or not str(exc).endswith("differing fields: event")
            or params.get("event_name") != "pull_request"
            or other is None
        ):
            raise
        flipped = {**params, "event": {**event, "action": other}}
        if "activity_type" in params:
            flipped["activity_type"] = other
        result = caller("run.submit", flipped)
        params.update(flipped)
        return result


def _pull_activity(seen, merge=None):
    """The activity a pull request's event carries.

    ``opened`` the first time the pull request is seen, ``synchronize`` when a
    saved record exists. A record trimmed to its action (a released claim)
    keeps what the first submission sent for the merge commit it was released
    for, so a re-place sends the same event. Any other merge commit is a push
    to a pull request already seen: ``synchronize``.
    """

    if not isinstance(seen, dict):
        return "opened"
    if "head" not in seen and seen.get("released") == merge and seen.get("action") == "opened":
        return "opened"
    return "synchronize"


def submission_key(repository, event, sha, workflow, job, tick=None):
    """Key built from the repository, event, tested SHA, workflow, and job.

    ``tick`` is appended only when the caller passes one. A schedule run
    passes the due minute and the cron. Push and pull-request keys omit it,
    and those keys stay the same as before.
    """

    parts = (repository, event, sha, workflow, job)
    if tick is not None:
        parts = (*parts, tick)
    material = "\0".join(parts).encode()
    return "poll-" + hashlib.sha256(material).hexdigest()


def _job_context(workflow, job_id, suffix):
    return f"rookrunner/{Path(workflow).name}/{job_id}{suffix}"


def _schedule_cursor(value):
    """Return a UTC minute from stored poll state, or None when it is absent."""

    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment


def _integer_id(value):
    """Return a JSON integer, or None. A bool is not an id."""

    if not is_integer(value):
        return None
    return int(value)


def _login(value):
    """Return a non-empty login string, or None."""

    if not isinstance(value, dict):
        return None
    login = value.get("login")
    if not isinstance(login, str) or login == "":
        return None
    return login


def _ascii_fold(value):
    """Fold A-Z to a-z. Other characters, including non-ASCII letters, stay."""

    return "".join(
        chr(ord(character) + 32) if "A" <= character <= "Z" else character for character in value
    )


def _same_repository(head, base):
    """Return whether the head and base repository ids are equal integers.

    A missing head repository, including a null ``head.repo``, is not
    the same repository. The full name is not compared.
    """

    head_repo = head.get("repo") if isinstance(head, dict) else None
    base_repo = base.get("repo") if isinstance(base, dict) else None
    if not isinstance(head_repo, dict) or not isinstance(base_repo, dict):
        return False
    head_id = _integer_id(head_repo.get("id"))
    base_id = _integer_id(base_repo.get("id"))
    if head_id is None or base_id is None:
        return False
    return head_id == base_id


_COLLABORATOR_ASSOCIATIONS = frozenset({"COLLABORATOR", "MEMBER", "OWNER"})
# Every author association GitHub lists. Another string is not recognized.
# https://docs.github.com/en/graphql/reference/enums#commentauthorassociation
_KNOWN_ASSOCIATIONS = _COLLABORATOR_ASSOCIATIONS | frozenset(
    {"CONTRIBUTOR", "FIRST_TIMER", "FIRST_TIME_CONTRIBUTOR", "MANNEQUIN", "NONE"}
)
# Repository permissions that can push. read, triage, and none cannot.
# https://docs.github.com/en/rest/collaborators/collaborators#get-repository-permissions-for-a-user
_WRITE_PERMISSIONS = frozenset({"admin", "write"})
_PERMISSION_REFUSED = frozenset({401, 403, 404})
# GitHub commits a pull-request merge or a web edit as this account and
# signs it with its own key.
_WEB_FLOW_LOGIN = "web-flow"
_WEB_FLOW_ID = 19864447
# GitHub lists at most 250 commits for one pull request.
# https://docs.github.com/en/rest/pulls/pulls#list-commits-on-a-pull-request
_PULL_COMMIT_LIMIT = 250
_STOPPED = object()


def _engine_identity(description):
    """Return the durable identity used to decide whether a capability block changed."""

    if not isinstance(description, dict):
        return {"version": None}
    release = description.get("engine_release")
    if isinstance(release, dict) and release:
        return {key: release[key] for key in sorted(release) if release[key] is not None}
    version = description.get("version")
    return {"version": version if isinstance(version, str) else None}


def _error_fingerprint(kind, message):
    body = f"{kind}\0{message}".encode("utf-8", errors="replace")
    return "sha256:" + hashlib.sha256(body).hexdigest()


def _association(value):
    """Return a non-empty association string, or None."""

    if not isinstance(value, str) or value == "":
        return None
    return value


def _absent_reason(exc, job_id):
    """Return the skip reason when a configured job cannot run at this commit.

    A workflow file that is not tracked is ``workflow_absent``. A workflow
    whose jobs do not include the configured job, as on a branch that
    predates that job, is ``job_absent``. A workflow the planner rejects is
    ``workflow_invalid``: the planner reads every job in the file, so a
    rejection that names any job as ``jobs.<id>.`` or ``jobs.<id>:``, or
    YAML it cannot parse, means this file cannot run the configured job
    either. Each skips that one job, and the pass continues, so one bad
    branch does not stop the others. Any other error is None and still
    stops the pass.
    """

    if exc.kind != "INVALID_PARAMS":
        return None
    text = str(exc)
    if text == _WORKFLOW_ABSENT:
        return "workflow_absent"
    if text == _JOB_ABSENT:
        return "job_absent"
    if text == _YAML_REJECTED or re.match(r"jobs\.[^.:\s]+[.:]", text):
        return "workflow_invalid"
    return None


def untrusted_reason(head, base, author_association):
    """Return why this pull request is untrusted, or None when it may run.

    The repository comparison is ``_same_repository``. When that is false
    and both ids are integers, the head repository is not the owner
    repository. Any other mismatch is a fork. A missing association and
    one GitHub does not list are reasons. OWNER, MEMBER, and COLLABORATOR
    are collaborators.

    A same-repository pull request with any other listed association is
    not refused here. GitHub reports an owner or member as CONTRIBUTOR
    when the app cannot read organization membership, and an app author
    as NONE. The head branch is in this repository, and every commit on
    it still goes through ``_commit_reason``.
    """

    if (head is not None or base is not None) and not _same_repository(head, base):
        head_repo = head.get("repo") if isinstance(head, dict) else None
        base_repo = base.get("repo") if isinstance(base, dict) else None
        head_id = _integer_id(head_repo.get("id")) if isinstance(head_repo, dict) else None
        base_id = _integer_id(base_repo.get("id")) if isinstance(base_repo, dict) else None
        if head_id is not None and base_id is not None and head_id != base_id:
            return "head repository is not the owner repository"
        return "pull request is from a fork"
    association = _association(author_association)
    if association is None:
        return "author association is missing"
    if association not in _KNOWN_ASSOCIATIONS:
        return "author association is not recognized"
    if association not in _COLLABORATOR_ASSOCIATIONS and not _same_repository(head, base):
        return "author is not a repository collaborator"
    return None


def _app_user(user):
    """Return whether GitHub reports this account as a GitHub App bot.

    Only GitHub's ``type`` field is read. A login that merely ends in
    ``[bot]`` or ``-bot`` is not an app.
    """

    return isinstance(user, dict) and _login(user) is not None and user.get("type") == "Bot"


def _github_committed(user, commit):
    """Return whether GitHub itself committed and signed this commit.

    The committer must be the ``web-flow`` account by login and id, and
    GitHub must report the signature as verified.
    """

    if _login(user) != _WEB_FLOW_LOGIN or _integer_id(user.get("id")) != _WEB_FLOW_ID:
        return False
    detail = commit.get("commit") if isinstance(commit, dict) else None
    verification = detail.get("verification") if isinstance(detail, dict) else None
    return isinstance(verification, dict) and verification.get("verified") is True


def _allow_untrusted(values):
    """Return the SHA set for one invocation. It is not read from state."""

    if values is None:
        values = ()
    if not isinstance(values, list | tuple):
        raise PollError("INVALID_PARAMS", "allow-untrusted must be a list of commit SHAs")
    allowed = []
    for item in values:
        if not isinstance(item, str) or _SHA.fullmatch(item) is None:
            raise PollError("INVALID_PARAMS", "allow-untrusted must be a commit SHA")
        allowed.append(item)
    return frozenset(allowed)


_PR_WORKFLOW_ASSOCIATIONS = frozenset({"COLLABORATOR", "MEMBER", "OWNER"})
# Repository permissions that let an author with another association change
# a workflow file under --allow-pr-workflow. GitHub reports maintain as write
# in the legacy permission field; both are accepted.
_PR_WORKFLOW_PERMISSIONS = frozenset({"admin", "maintain", "write"})
_WORKFLOW_DIR = ".github/workflows/"
_REVIEW_PAGES = 100
_APP_REVIEW_WAITING = {
    "waiting": "waiting for exact-head approval by the reviewers App",
    "changes": "the reviewers App requested changes at this head",
    "unconfigured": "no reviewers App is configured",
    "unreadable": "the pull request has more reviews than can be read",
}
_WORKFLOW_PATH_LIMIT = 5


def _allow_pr_workflow_sha(values):
    """Return the exact head SHAs that may change a workflow file for one invocation.

    The set is not read from state, and it never matches another head.
    """

    if values is None:
        values = ()
    if not isinstance(values, list | tuple):
        raise PollError("INVALID_PARAMS", "allow-pr-workflow-sha must be a list of commit SHAs")
    allowed = []
    for item in values:
        if not isinstance(item, str) or _SHA.fullmatch(item) is None:
            raise PollError("INVALID_PARAMS", "allow-pr-workflow-sha must be a commit SHA")
        allowed.append(item)
    return frozenset(allowed)


def _allow_pr_workflow(values):
    """Return the association set for one invocation. It is not read from state."""

    if values is None:
        values = ()
    if not isinstance(values, list | tuple):
        raise PollError("INVALID_PARAMS", "allow-pr-workflow association is not accepted")
    allowed = []
    for item in values:
        if item not in _PR_WORKFLOW_ASSOCIATIONS:
            raise PollError("INVALID_PARAMS", "allow-pr-workflow association is not accepted")
        allowed.append(item)
    return frozenset(allowed)


def _app_id(value, name):
    """Return a positive integer GitHub account id, or None when unset."""

    if value is None:
        return None
    if not is_integer(value) or int(value) < 1:
        raise PollError("INVALID_PARAMS", f"{name} must be a positive integer")
    return int(value)


def _bot_with_id(user, account_id):
    """Return whether this user is a GitHub App bot with exactly this numeric id.

    The login is never read, so a user who copies an App's name does not match.
    """

    return (
        account_id is not None
        and isinstance(user, dict)
        and user.get("type") == "Bot"
        and _integer_id(user.get("id")) == account_id
    )


def _workflow_definition(path, configured):
    """A configured job path, or a workflow file directly in the workflows directory."""

    if path in configured:
        return True
    if not path.startswith(_WORKFLOW_DIR):
        return False
    name = path[len(_WORKFLOW_DIR) :]
    if "/" in name or name == "":
        return False
    return name.endswith((".yml", ".yaml"))


def _changed_names(clone, before, after):
    """Return changed paths with both sides of a rename, or None."""

    files = _git(
        clone,
        "diff",
        "--name-only",
        "--no-renames",
        "--diff-filter=ACDMRTUXB",
        before,
        after,
        check=False,
    )
    if files.returncode != 0:
        return None
    text = _stdout(files)
    names = [] if text == "" else text.split("\n")
    if names and names[-1] == "":
        names.pop()
    if len(names) > MAX_CHANGED_FILES:
        return None
    return names


def _show_paths(paths):
    shown = ", ".join(paths[:_WORKFLOW_PATH_LIMIT])
    if len(paths) > _WORKFLOW_PATH_LIMIT:
        shown += ", ..."
    return shown


def _workflow_message(kind, paths, association):
    if association is None and kind == "unavailable":
        return "pull request workflow diff is not available"
    if association is None:
        return f"pull request changes a workflow file: {_show_paths(paths)}"
    if kind == "unavailable":
        return (
            f"pull request workflow change allowed for {association}: "
            "workflow diff is not available"
        )
    return f"pull request workflow change allowed for {association}: {_show_paths(paths)}"


def _event_repository(configured, body):
    """Copy the configured full name plus id and default branch from the body."""

    copied = {"full_name": configured}
    if not isinstance(body, dict):
        return copied
    ident = _integer_id(body.get("id"))
    if ident is not None:
        copied["id"] = ident
    branch = body.get("default_branch")
    if isinstance(branch, str) and branch != "":
        copied["default_branch"] = branch
    return copied


def _event_repo(repo):
    """Copy the integer id and, when present, the full name."""

    copied = {"id": _integer_id(repo.get("id"))}
    name = repo.get("full_name")
    if isinstance(name, str) and name != "":
        copied["full_name"] = name
    return copied


def _stored_login(event, event_name):
    """Return the authenticated actor login for eligibility, or None.

    No polled event carries one. A push carries none, and a pull
    request carries none: ``pull_request.user.login`` is the request
    author, but the poller cannot see which account opened the request
    or pushed its latest update — first observation of a pre-existing
    request is indistinguishable from a genuine opened event — so
    eligibility and claims fail closed instead of using the author as
    a stand-in.
    """

    if not isinstance(event, dict):
        return None
    return None


def _default_branch_run(event, event_name):
    """Return whether this push, schedule, or workflow_dispatch is on the default branch."""

    if event_name not in ("push", "schedule", "workflow_dispatch") or not isinstance(event, dict):
        return False
    ref = event.get("ref")
    repository = event.get("repository")
    if not isinstance(ref, str) or not isinstance(repository, dict):
        return False
    branch = repository.get("default_branch")
    if not isinstance(branch, str) or branch == "":
        return False
    return ref == "refs/heads/" + branch


def allowlist_matches(event, refs, pushers, event_name):
    """Return whether this stored event may receive file-backed secrets.

    ``refs`` and ``pushers`` are the operator lists. With both empty, the
    only matches are a push, a schedule, or a workflow_dispatch event
    whose ``ref`` is ``refs/heads/`` plus ``repository.default_branch``.
    A listed ref matches that ``ref`` exactly. A listed login matches
    the actor login with ASCII case folding. That default-branch push,
    schedule, or workflow_dispatch stays a match when a list is
    non-empty. No polled event carries an actor login: neither a push
    nor a pull request (opened or synchronize) yields one, because the
    poller cannot verify which account triggered the run. A missing
    login does not match a pusher entry, so pusher entries only constrain
    events that carry a verified actor. An event that lacks these fields
    does not match the default rule. This does not read a secret.
    """

    if _default_branch_run(event, event_name):
        return True
    ref = event.get("ref") if isinstance(event, dict) else None
    if (
        isinstance(ref, str)
        and isinstance(refs, list | tuple)
        and any(item == ref for item in refs)
    ):
        return True
    login = _stored_login(event, event_name)
    if login is None or not isinstance(pushers, list | tuple):
        return False
    folded = _ascii_fold(login)
    return any(
        isinstance(item, str) and item != "" and _ascii_fold(item) == folded for item in pushers
    )


def _repository_name(value):
    if not isinstance(value, str) or _REPOSITORY.fullmatch(value) is None:
        raise PollError("INVALID_PARAMS", "repository must be owner/name")
    return value


def _sha(value):
    if not isinstance(value, str) or _SHA.fullmatch(value) is None:
        raise PollError("API_REJECTED", "GitHub response did not include a commit SHA")
    return value


def _ref_name(clone, kind, name):
    if not isinstance(name, str) or name == "" or name.startswith("/") or ".." in name.split("/"):
        raise PollError("API_REJECTED", "GitHub response did not include a ref name")
    ref = f"refs/{kind}/{name}"
    result = _git(clone, "check-ref-format", ref, check=False)
    if result.returncode != 0:
        raise PollError("API_REJECTED", "GitHub response did not include a ref name")
    return ref


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise PollError("API_REJECTED", f"GitHub request failed with HTTP {code}")


def _remaining_stop(code, headers):
    if code == 429:
        return True
    if code != 403:
        return False
    return header_remaining(headers) == 0


def _get_json(api_base, path, etag, token=None, refused=frozenset()):
    """GET one list. 304 returns a null body.

    ``token`` is the installation token for an ``--app-key`` pass.
    The credential-file path passes none. A status in ``refused`` returns
    a null body and that status as ``refused`` instead of raising. A
    rate-limit stop is checked first.
    """

    # status_url validates the origin. The SHA is discarded with the path.
    origin = status_url(api_base, "owner/name", "ab" * 20).rsplit("/repos/", 1)[0]
    url = origin + path
    request = urllib.request.Request(url, method="GET")
    request.add_header("Accept", "application/vnd.github+json")
    request.add_header("User-Agent", "rookrunner")
    request.add_header("X-GitHub-Api-Version", "2022-11-28")
    if token is not None:
        if not isinstance(token, str) or token == "" or any(char.isspace() for char in token):
            raise PollError("INVALID_PARAMS", "list token is not usable")
        request.add_header("Authorization", "Bearer " + token)
    if etag:
        request.add_header("If-None-Match", etag)
    opener = urllib.request.build_opener(_RefuseRedirect)
    try:
        with opener.open(request, timeout=_GET_TIMEOUT_SECONDS) as response:
            code = response.status
            headers = response.headers
            body = response.read(_MAX_BODY + 1)
    except PollError:
        raise
    except urllib.error.HTTPError as error:
        code = error.code
        headers = error.headers
        with contextlib.suppress(OSError):
            error.read(256)
        if code == 304:
            return {
                "modified": False,
                "body": None,
                "etag": etag,
                "remaining": header_remaining(headers),
            }
        if _remaining_stop(code, headers):
            return {
                "modified": False,
                "body": None,
                "etag": None,
                "remaining": 0,
                "exhausted": True,
            }
        if code in refused:
            return {
                "modified": False,
                "body": None,
                "etag": None,
                "remaining": header_remaining(headers),
                "refused": code,
            }
        raise PollError("API_REJECTED", f"GitHub request failed with HTTP {code}") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise PollError("API_REJECTED", "GitHub request failed") from None
    if code == 304:
        return {
            "modified": False,
            "body": None,
            "etag": etag,
            "remaining": header_remaining(headers),
        }
    if code != 200:
        raise PollError("API_REJECTED", f"GitHub request failed with HTTP {code}")
    if len(body) > _MAX_BODY:
        raise PollError("API_REJECTED", "GitHub list response is too large")
    try:
        parsed = strict_json(body)
    except (ValueError, UnicodeError, RecursionError):
        raise PollError("API_REJECTED", "GitHub list response is not JSON") from None
    return {
        "modified": True,
        "body": parsed,
        "etag": headers.get("ETag"),
        "remaining": header_remaining(headers),
    }


def _git(clone, *args, check=True, input_bytes=None):
    try:
        result = subprocess.run(
            ["git", "-C", str(clone), *args],
            input=input_bytes,
            capture_output=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except (OSError, subprocess.TimeoutExpired):
        raise PollError("GIT_FAILED", "git command failed") from None
    if check and result.returncode != 0:
        raise PollError("GIT_FAILED", "git command failed")
    return result


def _stdout(result):
    try:
        return result.stdout.decode("utf-8")
    except UnicodeError:
        raise PollError("GIT_FAILED", "git command failed") from None


def _checkout(clone, sha):
    _git(clone, "checkout", "--detach", "--force", "--quiet", sha)
    _git(clone, "clean", "-fd", "--quiet")
    head = _stdout(_git(clone, "rev-parse", "HEAD")).strip()
    if head != sha or _git(clone, "status", "--porcelain").stdout != b"":
        raise PollError("GIT_FAILED", "dedicated clone is not a clean checkout of the fetched SHA")


def _accept_ssh_host(host):
    if not isinstance(host, str) or _SSH_HOST.fullmatch(host) is None:
        raise PollError("INVALID_PARAMS", "ssh host is not accepted")
    return host


def _accept_remote_path(path):
    if (
        not isinstance(path, str)
        or path == ""
        or path.startswith("-")
        or any(character in path for character in "\0\r\n")
    ):
        raise PollError("CLONE_MISMATCH", "worker repository is not accepted")
    return path


def _origin_repository(url):
    if not isinstance(url, str):
        raise PollError("CLONE_MISMATCH", "worker repository must be the polled repository")
    text = url.strip()
    if text.endswith(".git"):
        text = text[:-4]
    if text.startswith("git@") and ":" in text.split("/", 1)[0]:
        text = text.split(":", 1)[1]
    elif "://" in text:
        text = urllib.parse.urlsplit(text).path
    else:
        raise PollError("CLONE_MISMATCH", "worker repository must be the polled repository")
    text = text.strip("/")
    if _REPOSITORY.fullmatch(text) is None:
        raise PollError("CLONE_MISMATCH", "worker repository must be the polled repository")
    return text


def _ssh_run(host, args, input_bytes=None):
    command = ["ssh", "-o", "BatchMode=yes", host, "--", *args]
    try:
        completed = subprocess.run(
            command,
            input=input_bytes,
            capture_output=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise PollError("GIT_FAILED", "git command failed") from None
    if completed.returncode != 0:
        raise PollError("GIT_FAILED", "git command failed")
    return completed.stdout


def _ssh_text(host, args):
    try:
        return _ssh_run(host, args).decode("utf-8")
    except UnicodeError:
        raise PollError("GIT_FAILED", "git command failed") from None


def _fetch_sha(clone, ref):
    result = _git(clone, "fetch", "--quiet", "origin", ref, check=False)
    if result.returncode != 0:
        return None
    sha = _stdout(_git(clone, "rev-parse", "FETCH_HEAD")).strip()
    if _SHA.fullmatch(sha) is None:
        raise PollError("GIT_FAILED", "git fetch did not resolve a commit")
    return sha


def _rev_list(clone, base, head):
    """Return the commits ``head`` has that ``base`` does not reach, or None."""

    if _SHA.fullmatch(base or "") is None or _SHA.fullmatch(head or "") is None:
        return None
    listed = _git(clone, "rev-list", f"{base}..{head}", check=False)
    if listed.returncode != 0:
        return None
    shas = [line for line in _stdout(listed).split("\n") if line != ""]
    if any(_SHA.fullmatch(sha) is None for sha in shas):
        return None
    return shas


def _merge_parents(clone, sha):
    """Return the two parents of one merge commit, or None."""

    listed = _git(clone, "rev-parse", f"{sha}^1", f"{sha}^2", check=False)
    if listed.returncode != 0:
        return None
    text = _stdout(listed)
    parents = [] if text == "" else text.split("\n")
    if parents and parents[-1] == "":
        parents.pop()
    if len(parents) != 2 or any(_SHA.fullmatch(parent) is None for parent in parents):
        return None
    return parents[0], parents[1]


def _moved_base_merge(clone, parents, head_sha, base_ref):
    """Return whether a merge is the head merged onto the base branch's current tip.

    GitHub rebuilds the merge ref when the base branch moves, so its first
    parent is the new tip while the listed base is still the old one. The
    second parent must be the head, and the first must be the tip fetched
    now. Any other merge is not accepted.
    """

    if parents is None or base_ref is None or parents[1] != head_sha:
        return False
    current = _fetch_sha(clone, f"refs/heads/{base_ref}")
    return current is not None and parents[0] == current


def _merge_behind_base(clone, parents, base_sha, head_sha):
    """Return whether a merge is the listed head on a base older than the listed one."""

    if parents is None or parents[1] != head_sha or parents[0] == base_sha:
        return False
    result = _git(clone, "merge-base", "--is-ancestor", parents[0], base_sha, check=False)
    return result.returncode == 0


def _digest(value):
    if isinstance(value, str) and _IMAGE_DIGEST.fullmatch(value):
        return value
    if isinstance(value, str) and "@sha256:" in value:
        digest = "sha256:" + value.rsplit("sha256:", 1)[1]
        if _IMAGE_DIGEST.fullmatch(digest):
            return digest
    return None


def _place_state_accepted(path):
    return (
        isinstance(path, str)
        and path != ""
        and not path.startswith("-")
        and not any(character in path for character in "\0\r\n")
    )


def accept_place(place, *, job_ids=None):
    """Return one place. ``caller`` talks to that worker and is not invoked here."""

    if not isinstance(place, dict):
        raise PollError("INVALID_PARAMS", "place is not accepted")
    internal = {"skip", "reachable", "connected", "remote_repository", "active"}
    public = {key: value for key, value in place.items() if key not in internal}
    allowed = {"name", "ssh", "state", "cap", "image", "caller", "jobs"}
    required = {"name", "state", "cap", "image", "caller"}
    if not required <= set(public) or set(public) - allowed:
        raise PollError("INVALID_PARAMS", "place is not accepted")
    name = public["name"]
    ssh = public.get("ssh")
    if not isinstance(name, str) or _SSH_HOST.fullmatch(name) is None:
        raise PollError("INVALID_PARAMS", "place is not accepted")
    if ssh is not None and (not isinstance(ssh, str) or _SSH_HOST.fullmatch(ssh) is None):
        raise PollError("INVALID_PARAMS", "place is not accepted")
    if not _place_state_accepted(public["state"]):
        raise PollError("INVALID_PARAMS", "place is not accepted")
    cap = public["cap"]
    if type(cap) is not int or not 1 <= cap <= MAX_LIST_PAGE:
        raise PollError("INVALID_PARAMS", "place is not accepted")
    if not isinstance(public["image"], str) or _IMAGE_DIGEST.fullmatch(public["image"]) is None:
        raise PollError("INVALID_PARAMS", "place is not accepted")
    if not callable(public["caller"]):
        raise PollError("INVALID_PARAMS", "place is not accepted")
    if "jobs" in public:
        jobs = public["jobs"]
        if (
            not isinstance(jobs, list)
            or not jobs
            or not all(isinstance(job, str) and job for job in jobs)
            or len(set(jobs)) != len(jobs)
        ):
            raise PollError(
                "INVALID_PARAMS", "place jobs must be a non-empty list of unique strings"
            )
        if job_ids is not None and not set(jobs) <= job_ids:
            raise PollError("INVALID_PARAMS", "place jobs must match configured --job ids")
    accepted = {
        "name": name,
        "ssh": ssh,
        "state": public["state"],
        "cap": cap,
        "image": public["image"],
        "caller": public["caller"],
        "skip": None,
        "reachable": False,
        "connected": False,
        "remote_repository": None,
        "active": 0,
    }
    if "jobs" in public:
        accepted["jobs"] = list(jobs)
    return accepted


def accept_places(places, *, job_ids=None):
    """Return the placement order. An empty list or a repeated name is refused."""

    if not isinstance(places, list) or not places:
        raise PollError("INVALID_PARAMS", "place is not accepted")
    accepted = []
    seen = set()
    for place in places:
        item = accept_place(place, job_ids=job_ids)
        if item["name"] in seen:
            raise PollError("INVALID_PARAMS", "place is not accepted")
        seen.add(item["name"])
        accepted.append(item)
    return accepted


def _place_allows_job(place, job_id):
    return "jobs" not in place or job_id in place["jobs"]


def _diff(clone, before, after):
    """Return changed paths and commit count, or None when the diff is unavailable."""

    files = _git(
        clone,
        "diff",
        "--name-only",
        "--diff-filter=ACDMRTUXB",
        before,
        after,
        check=False,
    )
    count = _git(clone, "rev-list", "--count", f"{before}..{after}", check=False)
    if files.returncode != 0 or count.returncode != 0:
        return None
    try:
        commits = int(_stdout(count).strip())
    except ValueError:
        return None
    text = _stdout(files)
    names = [] if text == "" else text.split("\n")
    if names and names[-1] == "":
        names.pop()
    if len(names) > MAX_CHANGED_FILES:
        return None
    return names, commits


def _signoff_gate():
    """Load the repository sign-off script. It does not import this package."""

    global _GATE
    if _GATE is not None:
        return _GATE
    path = Path(__file__).resolve().parents[2] / ".github" / "signoff.py"
    spec = importlib.util.spec_from_file_location("_rookrunner_signoff_gate", path)
    if spec is None or spec.loader is None:
        raise PollError("INVALID_PARAMS", "sign-off gate could not be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _GATE = module
    return module


def _codeowners_blob(clone, sha):
    """Return the CODEOWNERS text, or None when that commit has no such file."""

    result = _git(clone, "show", f"{sha}:.github/CODEOWNERS", check=False)
    if result.returncode == 0:
        try:
            return result.stdout.decode("utf-8")
        except UnicodeError:
            raise PollError("GIT_FAILED", "git command failed") from None
    err = result.stderr.decode("utf-8", "replace")
    if "does not exist" in err or "exists on disk, but not" in err:
        return None
    raise PollError("GIT_FAILED", "git command failed")


def _signoff_paths(clone, base, head):
    """Return both sides of a rename. Too many paths is a git failure."""

    result = _git(
        clone,
        "diff",
        "--name-status",
        "--find-renames",
        base,
        head,
        check=False,
    )
    if result.returncode != 0:
        raise PollError("GIT_FAILED", "git command failed")
    paths = []
    for line in _stdout(result).splitlines():
        parts = line.split("\t")
        for path in parts[1:]:
            if path != "" and path not in paths:
                paths.append(path)
    if len(paths) > MAX_CHANGED_FILES:
        raise PollError("GIT_FAILED", "git command failed")
    return paths


def _signoff_labels(item):
    """Label names from the pulls list. A missing field is unlabeled."""

    if "labels" not in item:
        return []
    labels = item.get("labels")
    if not isinstance(labels, list):
        raise PollError("API_REJECTED", "GitHub pull request list is not usable")
    names = []
    for label in labels:
        if not isinstance(label, dict):
            continue
        name = label.get("name")
        if isinstance(name, str):
            names.append(name)
    return names


class Pass:
    def __init__(
        self,
        *,
        repository,
        clone,
        jobs,
        image,
        credential_file,
        api_base,
        state,
        caller,
        clock,
        app_key=None,
        list_token=None,
        ssh_host=None,
        places=None,
        allow_untrusted=(),
        allow_pr_workflow=(),
        allow_pr_workflow_sha=(),
        workflow_app_author_id=None,
        workflow_app_reviewer_id=None,
        key_dir=None,
        retry_failed=None,
    ):
        self.repository = _repository_name(repository)
        self.clone = Path(clone)
        self.jobs = list(jobs)
        self.image = image
        self.credential_file = credential_file
        self.app_key = app_key
        self.key_dir = key_dir
        self.list_token = list_token
        self.api_base = api_base
        self.state_dir = Path(state)
        self.caller = caller
        self.clock = clock
        self.ssh_host = ssh_host
        self.unplaced = False
        self.places = places
        self.retry_failed = retry_failed
        self.retry_entry = None
        self.retry_key = None
        self.retry_applied = False
        self.auto_retry = None
        # Heads of the pull requests that were open when this pass listed them,
        # or None when this pass did not list them.
        self.open_pull_heads = None
        self.listed_tips = None
        self.allow_untrusted = _allow_untrusted(allow_untrusted)
        self.allow_pr_workflow = _allow_pr_workflow(allow_pr_workflow)
        self.allow_pr_workflow_sha = _allow_pr_workflow_sha(allow_pr_workflow_sha)
        self.workflow_app_author_id = _app_id(workflow_app_author_id, "workflow-app-author-id")
        self.workflow_app_reviewer_id = _app_id(
            workflow_app_reviewer_id, "workflow-app-reviewer-id"
        )
        self._privileged = None
        self.hold_branches = False
        self.hold_pulls = False
        self.remote_repository = None
        self.engine = None
        self.budget = _Budget()
        self.sleep = time.sleep
        self.state = None
        self.lock_fd = None
        self.repository_body = None
        # Login to repository permission for this pass. None is unreadable.
        self.permissions = {}
        self.signoff_seen = False
        self.signoff_present = False
        self.result = {
            "blocked": [],
            "stopped": False,
            "submitted": [],
            "statuses": [],
            "skipped": [],
            "waiting": [],
            "warnings": [],
        }

    def run(self):
        if not self.jobs:
            raise PollError("INVALID_PARAMS", "poll requires at least one workflow job")
        if self.app_key and self.credential_file:
            raise PollError("INVALID_PARAMS", "one post accepts one credential")
        if not self.app_key and not self.credential_file:
            raise PollError("INVALID_PARAMS", "one post needs one credential")
        if self.places is not None:
            self.places = accept_places(self.places, job_ids={job for _workflow, job in self.jobs})
            if self.ssh_host is not None:
                raise PollError("INVALID_PARAMS", "place and ssh host are set separately")
        elif self.ssh_host is not None:
            _accept_ssh_host(self.ssh_host)
        self._lock()
        try:
            if self.places is None:
                described = self.caller("worker.describe", {})
                self.engine = _engine_identity(described)
                if self.ssh_host is None:
                    if Path(described["repository"]).resolve() != self.clone.resolve():
                        raise PollError(
                            "CLONE_MISMATCH", "dedicated clone must be the worker repository"
                        )
                else:
                    remote = _accept_remote_path(described.get("repository"))
                    origin = _ssh_text(
                        self.ssh_host, ["git", "-C", remote, "remote", "get-url", "origin"]
                    )
                    if _origin_repository(origin) != self.repository:
                        raise PollError(
                            "CLONE_MISMATCH", "worker repository must be the polled repository"
                        )
                    self.remote_repository = remote
            else:
                self._probe_places()
            self.state = _load_state(self.state_dir / "poll.json", self.repository)
            if _normalize_submission_states(self.state):
                _save_state(self.state_dir / "poll.json", self.state)
            completed = self.state.get("completed", {})
            if isinstance(completed, list):
                completed = {key: {} for key in completed}
            self.completed = self.state["completed"] = completed
            self._release_stale_claims()
            if self.places is not None:
                self._note_unknown_hosts()
                self._connect_claimed()
            migration = migrate_reporting(
                self.state, caller_for=self._reporting_caller, save=self._checkpoint
            )
            self.result["migration"] = migration
            for item in migration["items"]:
                if item["disposition"] == "tombstoned":
                    self._skip({"reason": "snapshot_unreadable", "run_id": item["run_id"]})
            if self.places is None:
                self._expire_queued()
            else:
                self._expire_placed()
                if not self._admit_capacity():
                    self._start_retry()
                    self.result["stopped"] = self.budget.stopped
                    self._record_polls()
                    _save_state(self.state_dir / "poll.json", self.state)
                    return self.result
            self._start_retry()
            self._branches()
            self._pulls()
            self._schedules()
            if self.places is None:
                self._post_terminal()
            else:
                self._post_placed()
            self.result["stopped"] = self.budget.stopped
            self._finish_auto_retry()
            if self.retry_entry is not None and not self.retry_applied:
                self._skip({"reason": "retry_not_submitted", "key": self.retry_failed})
            self._record_polls()
            _save_state(self.state_dir / "poll.json", self.state)
            return self.result
        finally:
            self._unlock()

    def _prepare_retry(self):
        if self.retry_failed is None:
            return
        if (
            not isinstance(self.retry_failed, str)
            or re.fullmatch(r"poll-[0-9a-f]{64}", self.retry_failed) is None
        ):
            raise PollError("INVALID_PARAMS", "retry key must be a poll submission key")
        entry = next(
            (row for row in self.state["submissions"] if row.get("key") == self.retry_failed), None
        )
        retired = False
        if entry is None and self.completed.get(self.retry_failed):
            entry = {"key": self.retry_failed, **self.completed[self.retry_failed]}
            retired = True
        if (
            entry is None
            or "run_id" not in entry
            or entry.get("event") not in {"push", "pull_request"}
        ):
            raise PollError("INVALID_PARAMS", "retry requires a recorded push or pull-request run")
        if self.places is not None:
            place = self._place_for(entry.get("host"))
            if retired and place is not None and not place["connected"]:
                self._classify(place, force_connect=True)
            if self._placed_caller(entry) is None:
                raise PollError("WORKER_ERROR", "retry worker is unavailable")
        elif not self._claims_this_host(entry):
            raise PollError("INVALID_PARAMS", "retry key belongs to another worker")
        record = self.caller("run.get", {"run_id": entry["run_id"]})
        refused = self._blocked_on_base_mismatch(entry)
        if record.get("state") != "failed" and not refused:
            raise PollError("INVALID_PARAMS", "only a failed run can be retried")
        self.retry_entry = entry
        self.retry_key = "poll-" + hashlib.sha256(("retry\0" + entry["key"]).encode()).hexdigest()
        if not retired and not refused:
            self._post_record(entry)

    @staticmethod
    def _blocked_on_base_mismatch(entry):
        blocked = entry.get("blocked") if isinstance(entry, dict) else None
        return (
            isinstance(blocked, dict)
            and entry.get("state") == "blocked"
            and blocked.get("kind") == "STATUS_REFUSED"
            and blocked.get("message") == _BASE_COMMIT_REFUSAL
            and blocked.get("unblock") == "retry_or_abandon"
        )

    def _select_auto_retry(self):
        """Pick one entry blocked on the base-commit refusal to retry in this pass."""

        if self.retry_failed is not None:
            return
        for entry in self.state["submissions"]:
            if (
                not self._blocked_on_base_mismatch(entry)
                or "run_id" not in entry
                or entry.get("event") not in {"push", "pull_request"}
            ):
                continue
            attempt = entry.get("retry_attempt", 0)
            if type(attempt) is not int or attempt >= AUTO_RETRY_LIMIT:
                self._log_auto_retry("limit", entry, attempt)
                continue
            if self.places is None and not self._claims_this_host(entry):
                continue
            self.retry_failed = entry["key"]
            self.auto_retry = entry
            self._log_auto_retry("retry", entry, attempt + 1)
            return

    def _start_retry(self):
        """Prepare an operator's retry, or pick an automatic one when none was asked for."""

        self._select_auto_retry()
        automatic = self.auto_retry
        try:
            self._prepare_retry()
        except PollError as exc:
            if automatic is None:
                raise
            self._log_auto_retry(
                "unavailable", automatic, automatic.get("retry_attempt", 0) + 1, exc
            )
            self.retry_failed = None
            self.retry_entry = None
            self.retry_key = None
            self.auto_retry = None

    def _log_auto_retry(self, outcome, entry, attempt, error=None):
        """Name the commits of one automatic retry decision on stderr."""

        row = {
            "outcome": outcome,
            "key": entry.get("key"),
            "event": entry.get("event"),
            "tested_commit": entry.get("tested_commit"),
            "status_sha": entry.get("status_sha"),
            "attempt": attempt,
            "limit": AUTO_RETRY_LIMIT,
        }
        if error is not None:
            row["error"] = str(error)[:200]
        print(  # noqa: T201  automatic retry record on stderr
            canonical({"auto_retry": row}), file=sys.stderr, flush=True
        )

    def _finish_auto_retry(self):
        """Close the automatic retry of this pass: retire its old entry, or retire it as superseded."""

        entry = self.auto_retry
        if entry is None or self.budget.stopped:
            return
        attempt = entry.get("retry_attempt", 0) + 1
        if self.retry_applied:
            entry["superseded"] = True
            self._retire_submission(entry)
            self._log_auto_retry("submitted", entry, attempt)
            return
        if self._still_current(entry):
            # No place had room, or the trust gate held the commit back: it stays blocked.
            self._log_auto_retry("deferred", entry, attempt)
            return
        posted = False
        try:
            posted, _check = self._post_context(
                entry["context"],
                entry["run_id"],
                entry["status_sha"],
                "error",
                SUPERSEDED_TEXT,
                None,
            )
        except (StatusError, PollError, OSError, ValueError) as exc:
            self._log_auto_retry("superseded_status_failed", entry, attempt, exc)
        if not posted:
            return
        entry["superseded"] = True
        entry["abandoned"] = True
        self._retire_submission(entry)
        self._log_auto_retry("superseded", entry, attempt)

    def _still_current(self, entry):
        """Return whether the entry's commit is still a current pull request head or branch tip.

        A pull request or branch counts only when this pass listed it. State
        keeps the heads of pull requests that have since closed and the tips
        of branches that were deleted, so it is not evidence of a current
        commit. When the pass did not list open pull requests the answer is
        unknown, and the entry stays deferred rather than being retired.
        """

        sha = entry.get("status_sha")
        if entry.get("event") == "pull_request":
            return self.open_pull_heads is None or sha in self.open_pull_heads
        if self.listed_tips is not None:
            return sha in self.listed_tips
        tips = self.state.get("tips")
        return isinstance(tips, dict) and sha in tips.values()

    def _reporting_caller(self, entry):
        if self.places is None:
            return self.caller if self._claims_this_host(entry) else None
        place = self._place_for(entry.get("host"))
        return place["caller"] if place is not None and place.get("reachable") else None

    def _retry_matches(self, event, sha):
        return (
            self.retry_entry is not None
            and self.retry_entry["event"] == event
            and self.retry_entry["status_sha"] == sha
        )

    def _submission_key(self, base):
        entry = self.retry_entry
        if entry is None or base != entry.get("retry_base", entry["key"]):
            return base
        self.retry_applied = True
        return self.retry_key

    def _retry_metadata(self, key):
        entry = self.retry_entry
        if entry is None or key != self.retry_key:
            return {}
        attempt = entry.get("retry_attempt", 0)
        return {
            "retry_of": entry["key"],
            "retry_base": entry.get("retry_base", entry["key"]),
            "retry_attempt": (attempt if type(attempt) is int else 0) + 1,
        }

    def _lock(self):
        path = self.state_dir / "poll.lock"
        if path.is_symlink():
            raise PollError("STATE_INVALID", "poll lock must not be a symlink")
        try:
            self.lock_fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise PollError("POLL_BUSY", "another poll pass holds this state directory") from None
        except OSError:
            raise PollError("STATE_INVALID", "poll state could not be locked") from None

    def _unlock(self):
        if self.lock_fd is None:
            return
        os.close(self.lock_fd)
        self.lock_fd = None

    def _probe_places(self):
        for place in self.places:
            self._classify(place, force_connect=False)

    def _connect_claimed(self):
        claimed = {
            entry.get("host")
            for entry in self.state["submissions"]
            if isinstance(entry.get("host"), str)
        }
        for place in self.places:
            if place["name"] in claimed and not place["connected"]:
                self._classify(place, force_connect=True)

    def _classify(self, place, *, force_connect):
        if place["connected"]:
            return
        if not force_connect and self.image is not None and _digest(self.image) != place["image"]:
            self._mark(place, "image")
            return
        place["connected"] = True
        try:
            described = place["caller"]("worker.describe", {})
            if not isinstance(described, dict):
                raise PollError("WORKER_ERROR", "worker describe was not an object")
        except (PollError, OSError):
            # A down socket is a skipped host. It must not fail the pass.
            self._mark(place, "unreachable")
            return
        place["reachable"] = True
        place["engine"] = _engine_identity(described)
        mismatched = (
            described.get("runner_image") != place["image"]
            if self.image is None
            else _digest(self.image) != place["image"]
        )
        if mismatched:
            self._mark(place, "image")
        elif described.get("ready") is not True:
            self._mark(place, "not_ready")
        self._remember_repository(place, described.get("repository"))
        if place["skip"] is not None:
            return
        try:
            place["active"] = self._count_active(place)
        except (PollError, OSError):
            place["reachable"] = False
            self._mark(place, "unreachable")
            return
        if place["active"] >= place["cap"]:
            self._mark(place, "host_full")

    def _remember_repository(self, place, raw):
        try:
            remote = _accept_remote_path(raw)
            if place["ssh"] is not None:
                origin = _ssh_text(
                    place["ssh"], ["git", "-C", remote, "remote", "get-url", "origin"]
                )
            else:
                origin = _stdout(_git(remote, "remote", "get-url", "origin"))
            if _origin_repository(origin) != self.repository:
                raise PollError("CLONE_MISMATCH", "worker repository must be the polled repository")
        except PollError:
            if place["skip"] is None:
                self._mark(place, "repository")
            return
        place["remote_repository"] = remote

    def _count_active(self, place):
        total = 0
        for state in ("queued", "running"):
            listed = place["caller"]("run.list", {"state": state, "limit": place["cap"]})
            runs = listed.get("runs") if isinstance(listed, dict) else None
            if not isinstance(runs, list):
                raise PollError("WORKER_ERROR", "worker run list was not a page")
            total += len(runs)
        return total

    def _skip(self, row):
        """Record one skip in the pass summary and in the diagnostic journal."""

        self.result["skipped"].append(row)
        clock = self.clock
        aware = (
            isinstance(clock, datetime)
            and clock.tzinfo is not None
            and clock.utcoffset() is not None
        )
        at = clock.isoformat() if aware else datetime.now(UTC).isoformat()
        with contextlib.suppress(OSError, DiagnoseError):
            append_skip(self.state_dir, record_skip(at, row))

    def _mark(self, place, reason):
        if place["skip"] is None or reason == "unreachable":
            place["skip"] = reason
        row = {"reason": reason, "host": place["name"]}
        if row not in self.result["skipped"]:
            self._skip(row)

    def _note_unknown_hosts(self):
        names = {place["name"] for place in self.places}
        seen = []
        for entry in self.state["submissions"]:
            if is_capacity_wait(entry):
                continue
            host = entry.get("host")
            if host in names or host in seen:
                continue
            seen.append(host)
            self._skip({"reason": "host_unknown", "host": host})

    def _choose_place(self, job_id):
        for place in self.places:
            if not _place_allows_job(place, job_id):
                continue
            if place["skip"] == "host_full":
                self._mark(place, "host_full")
                continue
            if place["skip"] is not None or not place["reachable"]:
                continue
            if place["active"] >= place["cap"]:
                self._mark(place, "host_full")
                continue
            return place
        return None

    def _place_for(self, name):
        for place in self.places:
            if place["name"] == name:
                return place
        return None

    def _bind(self, place):
        self.caller = place["caller"]
        self.ssh_host = place["ssh"]
        self.remote_repository = place.get("remote_repository")

    def _place_checkout(self, sha):
        if self.ssh_host is not None:
            self._remote_checkout(sha)
            return
        remote = self.remote_repository
        if remote is None or _SHA.fullmatch(sha) is None:
            raise PollError("GIT_FAILED", "git command failed")
        try:
            same = Path(remote).resolve() == self.clone.resolve()
        except OSError:
            same = False
        if same:
            # A job that waited for capacity runs after later passes moved this
            # clone. The worker snapshots its HEAD, so put the tested commit back.
            _checkout(self.clone, sha)
            return
        pack = _git(
            self.clone,
            "pack-objects",
            "--revs",
            "--stdout",
            input_bytes=(sha + "\n").encode(),
        ).stdout
        _git(remote, "unpack-objects", "-q", input_bytes=pack)
        _checkout(remote, sha)

    def _expire_placed(self):
        for entry in self.state["submissions"]:
            if entry.get("state") == "blocked":
                continue
            if not reporting_ready(self.state, entry):
                continue
            if self._placed_caller(entry) is None or "run_id" not in entry:
                continue
            record = self.caller("run.get", {"run_id": entry["run_id"]})
            if record["state"] == "queued" and queue_expired(record.get("accepted_at"), self.clock):
                self.caller("run.cancel", {"version": 0, "run_id": entry["run_id"]})

    def _post_placed(self):
        for entry in list(self.state["submissions"]):
            if self.budget.stopped:
                return
            if entry.get("state") == "blocked":
                continue
            if not reporting_ready(self.state, entry):
                continue
            if self._placed_caller(entry) is None or "run_id" not in entry:
                continue
            self._post_record_guarded(entry)

    def _placed_caller(self, entry):
        place = self._place_for(entry.get("host"))
        if place is None or not place.get("reachable"):
            return None
        self._bind(place)
        return place

    def _checkpoint(self):
        _save_state(self.state_dir / "poll.json", self.state)

    def _entry_engine(self, entry):
        place = self._place_for(entry.get("host")) if self.places is not None else None
        return place.get("engine") if place is not None else self.engine

    def _blocked_for_engine(self, entry, engine):
        """Keep a permanent refusal dormant until its declared condition changes."""

        if entry.get("state") != "blocked":
            return False
        blocked = entry.get("blocked")
        if not isinstance(blocked, dict):
            return True
        if blocked.get("unblock") == "engine_changed" and blocked.get("engine") != engine:
            entry["state"] = "claimed"
            # Submission may raise before its normal checkpoint, so persist the
            # unblock transition here instead of restoring the stale block next pass.
            self._checkpoint()
            return False
        return True

    def _block(self, entry, error, *, engine, unblock):
        """Persist one permanent refusal and its stable incident identity."""

        observed = self.clock.isoformat()
        fingerprint = _error_fingerprint(error.kind, str(error))
        previous = entry.get("blocked") if isinstance(entry.get("blocked"), dict) else {}
        same = previous.get("fingerprint") == fingerprint
        entry["state"] = "blocked"
        entry["blocked"] = {
            "fingerprint": fingerprint,
            "first_seen": previous.get("first_seen", observed) if same else observed,
            "last_seen": observed,
            "count": previous.get("count", 0) + 1 if same else 1,
            "kind": error.kind,
            "message": str(error)[:512],
            "engine": engine,
            "unblock": unblock,
        }
        if entry["key"] not in self.result["blocked"]:
            self.result["blocked"].append(entry["key"])
        self._checkpoint()

    def _record_polls(self):
        """Stamp each worker reached in this pass. A refusal does not stop the save."""

        completed_at = self.clock.isoformat()
        if self.places is None:
            self._record_poll(self.caller, completed_at, None)
            return
        for place in self.places:
            if place.get("remote_repository") is None:
                continue
            self._record_poll(place["caller"], completed_at, place["name"])

    def _record_poll(self, caller, completed_at, host):
        try:
            caller(
                "poll.record",
                {"completed_at": completed_at, "repository": self.repository},
            )
        except (PollError, OSError):
            row = {"reason": "poll_stamp"}
            if host is not None:
                row["host"] = host
            self._skip(row)

    def _object(self, path):
        """GET one JSON object. No credential is sent.

        A response whose rate-limit header reports nothing remaining is
        not applied. The caller retries that event on the next pass.
        """

        if self.budget.stopped:
            return None
        got = _get_json(self.api_base, path, None, self.list_token)
        self.budget.observe(got["remaining"])
        if got.get("exhausted") or self.budget.stopped:
            self.budget.stopped = True
            return None
        if not isinstance(got["body"], dict):
            raise PollError("API_REJECTED", "GitHub response is not an object")
        return got["body"]

    def _repository_body(self):
        if self.repository_body is not None:
            return self.repository_body
        body = self._object(f"/repos/{self.repository}")
        if body is None:
            return None
        self.repository_body = body
        branch = body.get("default_branch")
        if isinstance(branch, str) and branch != "":
            self.state["default_branch"] = branch
        return body

    def _commit_body(self, sha):
        quoted = urllib.parse.quote(sha, safe="")
        return self._object(f"/repos/{self.repository}/commits/{quoted}?per_page=1")

    def _array(self, path):
        """GET one JSON list, or None when the rate-limit budget stopped the pass."""

        if self.budget.stopped:
            return None
        got = _get_json(self.api_base, path, None, self.list_token)
        self.budget.observe(got["remaining"])
        if got.get("exhausted") or self.budget.stopped:
            self.budget.stopped = True
            return None
        if not isinstance(got["body"], list):
            raise PollError("API_REJECTED", "GitHub response is not a list")
        return got["body"]

    def _permission(self, login):
        """Return the repository permission GitHub reports for one login.

        None means GitHub answered 401, 403, or 404, or sent no
        permission. A pass without ``--app-key`` sends no credential, and
        GitHub answers 401. ``_STOPPED`` means the rate-limit budget
        stopped the pass. One pass asks once per login.
        """

        if login in self.permissions:
            return self.permissions[login]
        if self.budget.stopped:
            return _STOPPED
        quoted = urllib.parse.quote(login, safe="")
        got = _get_json(
            self.api_base,
            f"/repos/{self.repository}/collaborators/{quoted}/permission",
            None,
            self.list_token,
            refused=_PERMISSION_REFUSED,
        )
        self.budget.observe(got["remaining"])
        if got.get("exhausted") or self.budget.stopped:
            self.budget.stopped = True
            return _STOPPED
        body = got["body"]
        permission = body.get("permission") if isinstance(body, dict) else None
        if not isinstance(permission, str) or permission == "":
            permission = None
        self.permissions[login] = permission
        return permission

    def _identity_reason(self, role, user, commit):
        """Return why one commit author or committer is untrusted.

        None means that identity passes. ``_STOPPED`` means the pass stopped.
        """

        login = _login(user)
        if login is None:
            return f"commit {role} is not a GitHub user"
        if role == "committer" and _github_committed(user, commit):
            return None
        # GitHub answers no collaborator permission for an app. Its commit
        # passes only when GitHub committed and signed it, as it does for
        # an app's squash merge or contents API write.
        if (
            role == "author"
            and _app_user(user)
            and isinstance(commit, dict)
            and _github_committed(commit.get("committer"), commit)
        ):
            return None
        permission = self._permission(login)
        if permission is _STOPPED:
            return _STOPPED
        if permission is None:
            return f"commit {role} permission is not readable"
        if permission not in _WRITE_PERMISSIONS:
            return f"commit {role} cannot write to the repository"
        return None

    def _commit_reason(self, commit):
        """Return why one commit is untrusted, None, or ``_STOPPED``.

        The author and the committer each need write or admin permission
        on this repository. A committer that ``_github_committed`` accepts
        is GitHub, and its author is still checked.
        """

        reasons = []
        for role in ("author", "committer"):
            reason = self._identity_reason(role, commit.get(role), commit)
            if reason is _STOPPED:
                return _STOPPED
            if reason is not None:
                reasons.append(reason)
        return "; ".join(reasons) if reasons else None

    def _pull_commits_reason(self, number, base_sha, head_sha):
        """Return why a pull request's commits are untrusted, None, or ``_STOPPED``.

        GitHub's commit list must name exactly the commits that ``head``
        has and ``base`` does not reach in the clone, so a commit the list
        leaves out is not skipped. Every one of them goes through
        ``_commit_reason``. GitHub lists at most 250 commits, and a longer
        pull request is refused.
        """

        expected = _rev_list(self.clone, base_sha, head_sha)
        if expected is None:
            return "pull request commits are not readable"
        if len(expected) > _PULL_COMMIT_LIMIT:
            return "pull request has more commits than GitHub lists"
        listed = self._pull_commit_list(number)
        if listed is None:
            return _STOPPED
        by_sha = {}
        for item in listed:
            if not isinstance(item, dict):
                raise PollError("API_REJECTED", "GitHub pull request commits are not usable")
            by_sha.setdefault(_sha(item.get("sha")), item)
        if len(by_sha) != len(listed) or set(by_sha) != set(expected):
            return "pull request commits do not match the listed head"
        reasons = []
        for sha in expected:
            reason = self._commit_reason(by_sha[sha])
            if reason is _STOPPED:
                return _STOPPED
            if reason is not None and reason not in reasons:
                reasons.append(reason)
        return "; ".join(reasons) if reasons else None

    def _pull_commit_list(self, number):
        """Return GitHub's commit list for one pull request, or None when the pass stopped."""

        listed = []
        page = 1
        while True:
            body = self._array(
                f"/repos/{self.repository}/pulls/{number}/commits?per_page=100&page={page}"
            )
            if body is None:
                return None
            listed.extend(body)
            if len(body) < 100 or len(listed) >= _PULL_COMMIT_LIMIT:
                return listed
            page += 1

    def _pull_commits_gate(self, number, base_sha, head_sha, override):
        """Return ``(verdict, override)`` for every commit on a pull request.

        The verdict is ``"trusted"``, ``"allowed"``, ``"refused"``, or
        ``"stop"``. A refusal is recorded here. When ``--allow-untrusted``
        names the head, the verdict is ``"allowed"`` and the override gains
        the commit reason.
        """

        reason = self._pull_commits_reason(number, base_sha, head_sha)
        if reason is _STOPPED:
            return "stop", override
        if reason is None:
            return "trusted", override
        if head_sha not in self.allow_untrusted:
            self._record_untrusted(number, head_sha, reason)
            return "refused", override
        self.result["warnings"].append(self._warning(number, head_sha, reason, True))
        return "allowed", reason if override is None else f"{override}; {reason}"

    def _fetch_pull_merge(self, number, base_sha, head_sha, base_ref):
        """Fetch a pull request's merge commit, or record why it is not used.

        The merge is used when its parents are the listed base and head, or
        the head and the base branch's current tip after the base moved.
        """

        merge = _fetch_sha(self.clone, f"refs/pull/{number}/merge")
        if merge is None:
            self._record_absent(number, head_sha)
            return None
        parents = _merge_parents(self.clone, merge)
        if parents == (base_sha, head_sha) or _moved_base_merge(
            self.clone, parents, head_sha, base_ref
        ):
            self._clear_merge_mismatch(number, head_sha)
            return merge
        # The listed base and head can be out of date: main moved, or the pull
        # request was updated, between the list and this fetch. Read the pull
        # request again, from scratch, a bounded number of times.
        for attempt in range(1, _MERGE_RECHECK_LIMIT + 1):
            time.sleep(_RECHECK_DELAY_SECONDS * (2 ** (attempt - 1)))
            fresh = self._reread_pull(number)
            if fresh is None:
                break
            fresh_base, fresh_head, _fresh_ref = fresh
            moved = fresh_head != head_sha or fresh_base != base_sha
            self._log_recheck(
                number, attempt, base_sha, head_sha, fresh_base, fresh_head, parents, moved
            )
            if moved:
                # Nothing from the listed SHAs is reused. The next pass lists
                # the pull request again and checks it at the new base and head.
                self._skip({"reason": "pull_request_moved", "number": number})
                self.hold_pulls = True
                return None
            merge = _fetch_sha(self.clone, f"refs/pull/{number}/merge")
            if merge is None:
                break
            parents = _merge_parents(self.clone, merge)
            if parents == (base_sha, head_sha) or _moved_base_merge(
                self.clone, parents, head_sha, base_ref
            ):
                self._clear_merge_mismatch(number, head_sha)
                return merge
        self._record_merge_mismatch(
            number, head_sha, behind=_merge_behind_base(self.clone, parents, base_sha, head_sha)
        )
        return None

    def _reread_pull(self, number):
        """Return the pull request's current ``(base, head, base ref)``, or None."""

        try:
            listed = _get_json(
                self.api_base,
                f"/repos/{self.repository}/pulls/{number}",
                None,
                self.list_token,
            )
        except PollError:
            return None
        self.budget.observe(listed["remaining"])
        body = listed.get("body")
        if not isinstance(body, dict):
            return None
        base = body.get("base")
        head = body.get("head")
        base_sha = base.get("sha") if isinstance(base, dict) else None
        head_sha = head.get("sha") if isinstance(head, dict) else None
        if _SHA.fullmatch(base_sha or "") is None or _SHA.fullmatch(head_sha or "") is None:
            return None
        return base_sha, head_sha, base.get("ref") if isinstance(base.get("ref"), str) else None

    def _log_recheck(
        self, number, attempt, base_sha, head_sha, fresh_base, fresh_head, parents, moved
    ):
        """Name both sets of SHAs on stderr, so a moved pull request can be followed."""

        print(  # noqa: T201  recheck record on stderr
            canonical(
                {
                    "trust_recheck": {
                        "number": number,
                        "attempt": attempt,
                        "limit": _MERGE_RECHECK_LIMIT,
                        "listed": {"base": base_sha, "head": head_sha},
                        "current": {"base": fresh_base, "head": fresh_head},
                        "merge_parents": list(parents) if parents else None,
                        "outcome": "moved" if moved else "unchanged",
                    }
                }
            ),
            file=sys.stderr,
            flush=True,
        )

    def _seen_pull(self, number, base_sha, head_sha, item, override, seen):
        """Post signoff for a pull request whose head and base already ran.

        The stored entry holds that head's commit verdict. Only ``trusted``
        skips the gate. An entry from poll state written before the gate,
        or from a run that ``--allow-untrusted`` let through, goes through
        the gate again, and a refusal posts no signoff.

        A stored entry also means this head's merge was accepted, so a
        merge-mismatch error left on the head from an earlier pass is cleared.
        """

        if seen.get("commits") == "trusted":
            self._clear_merge_mismatch(number, head_sha)
        else:
            base = item.get("base")
            base_ref = base.get("ref") if isinstance(base, dict) else None
            if self._fetch_pull_merge(number, base_sha, head_sha, base_ref) is None:
                return True
            verdict, _override = self._pull_commits_gate(number, base_sha, head_sha, override)
            if verdict == "stop":
                return False
            if verdict == "refused":
                return True
            seen["commits"] = verdict
            self._checkpoint()
        return self._signoff(number, head_sha, base_sha, item)

    def _list(self, kind, path, conditional=True):
        """Return (body, etag) when a new list should be applied.

        A 304 keeps the stored validator. A list whose rate-limit header
        reports nothing remaining is left unapplied so the next pass
        requests it again.
        """

        if self.budget.stopped:
            return None
        listed = _get_json(
            self.api_base,
            path,
            None
            if self.retry_entry is not None or not conditional
            else self.state["etags"].get(kind),
            self.list_token,
        )
        self.budget.observe(listed["remaining"])
        if listed.get("exhausted") or (listed["modified"] and self.budget.stopped):
            self.budget.stopped = True
            return None
        if not listed["modified"]:
            return None
        if not isinstance(listed["body"], list):
            raise PollError("API_REJECTED", "GitHub list response is not a list")
        return listed["body"], listed["etag"]

    def _list_pages(self, kind, path):
        """Return (items, etag, paged) for every page of a list, or None.

        GitHub returns at most PAGE_SIZE items a page, and an ETag only
        describes its own page. Page one is requested with the stored
        validator only while the whole list fitted on it, because a change
        on a later page does not change the first page's validator. A list
        that spans pages, or whose validator predates the flag, is read in
        full. Nothing is applied unless every page was read.
        """

        # A validator saved before the flag existed says nothing about later
        # pages, so only a flag recorded as False lets page one be conditional.
        # A retryable merge mismatch also reads the pull list unconditionally
        # so an unchanged ETag cannot hide a newly updated merge ref.
        single_page = self.state["etags"].get(kind + "_paged") is False
        conditional = single_page and not (kind == "pulls" and self._has_retryable_merge_mismatch())
        first = self._list(kind, f"{path}&page=1", conditional=conditional)
        if first is None:
            return None
        items, etag = first
        page = 1
        while len(items) == page * PAGE_SIZE:
            if page == _MAX_LIST_PAGES:
                self._skip({"reason": "list_truncated", "list": kind})
                return None
            page += 1
            more = self._list(kind, f"{path}&page={page}", conditional=False)
            if more is None:
                return None
            items = items + more[0]
        return items, etag, page > 1

    def _branches(self):
        listed = self._list_pages(
            "branches", f"/repos/{self.repository}/branches?per_page={PAGE_SIZE}"
        )
        if listed is None:
            return
        body, etag, paged = listed
        listed_refs = set()
        for item in body:
            if not isinstance(item, dict):
                raise PollError("API_REJECTED", "GitHub branch list is not usable")
            name = item.get("name")
            commit = item.get("commit")
            sha = _sha(commit.get("sha") if isinstance(commit, dict) else None)
            ref = _ref_name(self.clone, "heads", name)
            if not self._push(ref, sha):
                return
            listed_refs.add(ref)
        self._prune_deleted_tips(listed_refs)
        self.listed_tips = {
            item["commit"]["sha"]
            for item in body
            if isinstance(item.get("commit"), dict) and isinstance(item["commit"].get("sha"), str)
        }
        if self.hold_branches:
            return
        self.state["etags"]["branches"] = etag
        self.state["etags"]["branches_paged"] = paged
        self._checkpoint()

    def _pulls(self):
        listed = self._list_pages(
            "pulls", f"/repos/{self.repository}/pulls?state=open&per_page={PAGE_SIZE}"
        )
        if listed is None:
            return
        body, etag, paged = listed
        open_numbers = set()
        for item in body:
            if not isinstance(item, dict):
                raise PollError("API_REJECTED", "GitHub pull request list is not usable")
            if not self._pull(item):
                return
            open_numbers.add(str(item["number"]))
        self._prune_closed_pulls(open_numbers)
        self.open_pull_heads = {
            item["head"]["sha"]
            for item in body
            if isinstance(item.get("head"), dict) and isinstance(item["head"].get("sha"), str)
        }
        self._prune_merge_mismatches(open_numbers)
        if self.signoff_seen and not self.signoff_present:
            self._skip({"reason": "signoff_absent"})
        if self.hold_pulls:
            return
        self.state["etags"]["pulls"] = etag
        self.state["etags"]["pulls_paged"] = paged
        self._checkpoint()

    def _schedules(self):
        """Submit at most one due minute per workflow on the default-branch tip.

        The workflow bytes are read from that tip. The clone is detached
        there only when a run is submitted, so a pull-request checkout
        earlier in this pass is not the tree the scheduled run captures.
        The due minute and that tip SHA are stored before submit. Recovery
        uses that stored row, including when the listed tip has since
        moved, and only then considers a later minute. The cursor is
        stored after the submit returns. A pass with no stored branch tip
        does not request the repository object.
        """

        if self.budget.stopped:
            return
        tips = self.state.get("tips")
        if not isinstance(tips, dict) or not tips:
            return
        branch = self.state.get("default_branch")
        repo = self.repository_body
        if not isinstance(branch, str) or branch == "":
            repo = self._repository_body()
            if repo is None:
                return
            branch = repo.get("default_branch")
        if not isinstance(branch, str) or branch == "":
            return
        ref = "refs/heads/" + branch
        tip = tips.get(ref)
        if not isinstance(tip, str):
            return
        seen = []
        for workflow, _job_id in self.jobs:
            if workflow not in seen:
                seen.append(workflow)
        for workflow in seen:
            if self.budget.stopped:
                return
            pending = self._pending_schedule(workflow)
            if pending is not None and not self._resume_schedule(workflow, pending, repo):
                return
            if not self._schedule_workflow(workflow, ref, tip, repo):
                return

    def _pending_schedule(self, workflow):
        pending = self.state.get("schedule_pending")
        if not isinstance(pending, dict) or workflow not in pending:
            return None
        row = pending[workflow]
        crons = row.get("crons") if isinstance(row, dict) else None
        if (
            not isinstance(row, dict)
            or _schedule_cursor(row.get("tick")) is None
            or _SHA.fullmatch(row.get("sha") or "") is None
            or not isinstance(row.get("ref"), str)
            or row.get("ref") == ""
            or not isinstance(crons, list)
            or not crons
            or not all(isinstance(item, str) and item != "" for item in crons)
        ):
            raise PollError("STATE_INVALID", "poll state could not be read")
        return row

    def _resume_schedule(self, workflow, pending, repo):
        """Submit the tick stored before the lost reply, on its original SHA."""

        if repo is None:
            repo = self._repository_body()
            if repo is None:
                return False
        if not self._submit_schedule(
            workflow,
            pending["ref"],
            pending["sha"],
            repo,
            pending["crons"],
            pending["tick"],
        ):
            return False
        self._store_schedule(workflow, _schedule_cursor(pending["tick"]))
        self._clear_pending(workflow)
        return True

    def _schedule_workflow(self, workflow, ref, tip, repo):
        blob = self._workflow_bytes(workflow, tip)
        if blob is None:
            return True
        try:
            on = workflow_on(blob)
        except PlanError as exc:
            raise PollError("INVALID_PARAMS", str(exc)) from exc
        try:
            expressions = schedule_expressions(on)
        except Fault as exc:
            raise PollError(exc.kind, str(exc)) from exc
        if not expressions:
            return True
        schedules = self.state.get("schedules")
        stored = schedules.get(workflow) if isinstance(schedules, dict) else None
        previous = _schedule_cursor(stored)
        fire_at, cursor = schedule_decision(expressions, previous, self.clock)
        if fire_at is None:
            self._store_schedule(workflow, cursor)
            return True
        if repo is None:
            repo = self._repository_body()
            if repo is None:
                return False
        matching = [text for text in expressions if cron_matches(parse_cron(text), fire_at)]
        if not matching:
            self._store_schedule(workflow, cursor)
            return True
        tick = fire_at.isoformat()
        self._store_pending(
            workflow, {"tick": tick, "sha": tip, "ref": ref, "crons": list(matching)}
        )
        if not self._submit_schedule(workflow, ref, tip, repo, matching, tick):
            return False
        self._store_schedule(workflow, cursor)
        self._clear_pending(workflow)
        return True

    def _submit_schedule(self, workflow, ref, sha, repo, crons, tick):
        """Submit one stored minute. The SHA is the one recorded for that minute."""

        _checkout(self.clone, sha)
        for cron_text in crons:
            event = {
                "ref": ref,
                "repository": _event_repository(self.repository, repo),
                "schedule": cron_text,
            }
            if not self._submit_jobs(
                "schedule",
                ref,
                sha,
                sha,
                event,
                None,
                None,
                True,
                only=workflow,
                tick=tick + "\0" + cron_text,
                context_suffix="/schedule",
            ):
                return False
        return True

    def _store_pending(self, workflow, row):
        pending = self.state.get("schedule_pending")
        if not isinstance(pending, dict):
            pending = {}
            self.state["schedule_pending"] = pending
        if pending.get(workflow) == row:
            return
        pending[workflow] = row
        self._checkpoint()

    def _clear_pending(self, workflow):
        pending = self.state.get("schedule_pending")
        if not isinstance(pending, dict) or workflow not in pending:
            return
        del pending[workflow]
        self._checkpoint()

    def _workflow_bytes(self, workflow, tip):
        return _workflow_at(self.clone, workflow, tip)

    def _store_schedule(self, workflow, cursor):
        if cursor is None:
            return
        text = cursor.isoformat()
        schedules = self.state.get("schedules")
        if not isinstance(schedules, dict):
            schedules = {}
            self.state["schedules"] = schedules
        if schedules.get(workflow) == text:
            return
        schedules[workflow] = text
        self._checkpoint()

    def _push(self, ref, sha):
        previous = self.state["tips"].get(ref)
        if previous == sha and not self._retry_matches("push", sha):
            return True
        fetched = _fetch_sha(self.clone, ref)
        if fetched != sha:
            # One branch that cannot be fetched, or moved since it was listed,
            # must not stop the pass for every other branch and pull request.
            # Keep its tip unsaved and the branch list unapplied so a later
            # pass retries it.
            reason = "branch_fetch_failed" if fetched is None else "branch_tip_moved"
            self._skip({"reason": reason, "ref": ref, "sha": sha})
            self.hold_branches = True
            return True
        _checkout(self.clone, sha)
        repo = self._repository_body()
        if repo is None:
            return False
        commit = self._commit_body(sha)
        if commit is None:
            return False
        before = _ZERO if previous is None else previous
        changed = None if previous is None else _diff(self.clone, previous, sha)
        event = {
            "ref": ref,
            "before": before,
            "after": sha,
            "repository": _event_repository(self.repository, repo),
        }
        login = _login(commit.get("author"))
        if login is not None:
            event["commits"] = [{"author": {"login": login}}]
        reason = self._commit_reason(commit)
        if reason is _STOPPED:
            return False
        if reason is not None and sha not in self.allow_untrusted:
            self._record_push_refusal(ref, sha, reason)
            return True
        if reason is not None:
            self.result["warnings"].append(self._warning(None, sha, reason, True))
        if not self._submit_jobs(
            "push",
            ref,
            sha,
            sha,
            event,
            None,
            changed,
            previous is None or self._retry_matches("push", sha),
            override=reason,
        ):
            return False
        if self.unplaced:
            # Keep the tip unsaved and the branch list unapplied so a later pass retries.
            self.hold_branches = True
            return True
        self.state["tips"][ref] = sha
        self._checkpoint()
        return True

    def _pull(self, item):
        number = item.get("number")
        if type(number) is not int or number < 1:
            raise PollError("API_REJECTED", "GitHub pull request list is not usable")
        head = item.get("head")
        base = item.get("base")
        if not isinstance(head, dict) or not isinstance(base, dict):
            raise PollError("API_REJECTED", "GitHub pull request list is not usable")
        head_sha = _sha(head.get("sha"))
        base_sha = _sha(base.get("sha"))
        head_ref = head.get("ref")
        base_ref = base.get("ref")
        if (
            not isinstance(head_ref, str)
            or not isinstance(base_ref, str)
            or head_ref == ""
            or base_ref == ""
        ):
            raise PollError("API_REJECTED", "GitHub pull request list is not usable")
        head_repo = head.get("repo")
        reason = untrusted_reason(head, base, item.get("author_association"))
        override = None
        if reason is not None and head_sha not in self.allow_untrusted:
            full_name = head_repo.get("full_name") if isinstance(head_repo, dict) else None
            if not isinstance(full_name, str):
                full_name = None
            if _same_repository(head, base):
                self._record_untrusted(number, head_sha, reason)
            else:
                self._record_fork(number, head_sha, full_name, reason)
            return True
        if reason is not None:
            self.result["warnings"].append(self._warning(number, head_sha, reason, True))
            override = reason
        seen = self.state["pulls"].get(str(number))
        if (
            isinstance(seen, dict)
            and seen.get("head") == head_sha
            and seen.get("base") == base_sha
            and not self._retry_matches("pull_request", head_sha)
        ):
            return self._seen_pull(number, base_sha, head_sha, item, override, seen)
        ref = f"refs/pull/{number}/merge"
        merge = self._fetch_pull_merge(number, base_sha, head_sha, base_ref)
        if merge is None:
            return True
        verdict, override = self._pull_commits_gate(number, base_sha, head_sha, override)
        if verdict == "stop":
            return False
        if verdict == "refused":
            return True
        changed = _diff(self.clone, base_sha, head_sha)
        accepted, workflow_override = self._accept_pr_workflow(
            number, head_sha, item, base_sha, changed
        )
        if accepted is None:
            return False
        if not accepted:
            return True
        if workflow_override is not None:
            override = workflow_override if override is None else f"{override}; {workflow_override}"
        _checkout(self.clone, merge)
        repo = self._repository_body()
        if repo is None:
            return False
        activity = _pull_activity(seen, merge)
        pull_request = {
            "head": {
                "sha": head_sha,
                "ref": head_ref,
                "repo": _event_repo(head_repo),
            },
            "base": {
                "sha": base_sha,
                "ref": base_ref,
                "repo": _event_repo(base.get("repo")),
            },
        }
        login = _login(item.get("user"))
        if login is not None:
            pull_request["user"] = {"login": login}
        event = {
            "ref": ref,
            "before": base_sha,
            "after": merge,
            "repository": _event_repository(self.repository, repo),
            "number": number,
            "action": activity,
            "pull_request": pull_request,
        }
        submitted = self._submit_jobs(
            "pull_request",
            ref,
            merge,
            head_sha,
            event,
            activity,
            changed,
            False,
            override=override,
        )
        if self.unplaced:
            self.hold_pulls = True
        if submitted and not self.unplaced:
            self.state["pulls"][str(number)] = {
                "head": head_sha,
                "base": base_sha,
                "merge": merge,
                "commits": verdict,
                "action": activity,
            }
            self._checkpoint()
        if not self._signoff(number, head_sha, base_sha, item):
            return False
        return submitted

    def _signoff(self, number, head_sha, base_sha, item):
        """Post rookrunner/signoff from the two CODEOWNERS blobs and the label."""

        if self.budget.stopped:
            return False
        names = _signoff_labels(item)
        head_text = _codeowners_blob(self.clone, head_sha)
        base_text = _codeowners_blob(self.clone, base_sha)
        self.signoff_seen = True
        if head_text is None and base_text is None:
            return True
        self.signoff_present = True
        gate = _signoff_gate()
        labeled = gate.LABEL in names
        patterns = []
        if head_text is not None:
            patterns.extend(gate.parse_patterns(head_text))
        if base_text is not None:
            patterns.extend(gate.parse_patterns(base_text))
        changed = _signoff_paths(self.clone, base_sha, head_sha)
        code, hits = gate.decision(changed, patterns, names)
        state = "failure" if code == 1 else "success"
        if code == 1:
            summary = "protected path changed without the sign-off label"
        elif hits:
            summary = "sign-off label present"
        else:
            summary = "no protected path changed"
        key = str(number)
        signoffs = self.state.get("signoffs")
        stored = signoffs.get(key) if isinstance(signoffs, dict) else None
        if (
            isinstance(stored, dict)
            and stored.get("head") == head_sha
            and stored.get("base") == base_sha
            and stored.get("labeled") == labeled
            and stored.get("state") == state
        ):
            return True
        posted, check_id = self._post_signoff(number, head_sha, state, summary, stored)
        if not posted:
            return False
        record = {"head": head_sha, "base": base_sha, "labeled": labeled, "state": state}
        if check_id is not None:
            record["check_run_id"] = check_id
        if not isinstance(self.state.get("signoffs"), dict):
            self.state["signoffs"] = {}
        self.state["signoffs"][key] = record
        self._checkpoint()
        self.result["statuses"].append(
            {
                "context": _SIGNOFF_CONTEXT,
                "state": state,
                "action": "posted",
                "sha": head_sha,
            }
        )
        return True

    def _post_signoff(self, number, sha, state, summary, stored):
        """Post the sign-off status. There is no worker run to record.

        Token mode posts no description, as before.
        """

        if self.budget.stopped:
            return False, None
        return self._post_context(
            _SIGNOFF_CONTEXT,
            f"signoff-{number}",
            sha,
            state,
            summary,
            stored,
            describe=bool(self.app_key),
        )

    def _warning(self, number, sha, reason, allowed):
        verb = "allowed by override" if allowed else "refused"
        entry = {
            "sha": sha,
            "reason": reason,
            "action": "allowed" if allowed else "refused",
            "message": f"untrusted code {verb}: {reason}",
        }
        if number is not None:
            entry["number"] = number
        return entry

    def _record_fork(self, number, head_sha, full_name, reason):
        row = {"number": number, "head_sha": head_sha, "repository": full_name}
        if row not in self.state["forks"]:
            self.state["forks"].append(row)
            self._skip({"reason": "fork", "number": number})
            self.result["warnings"].append(self._warning(number, head_sha, reason, False))
            self._checkpoint()
        self.hold_pulls = True

    def _record_untrusted(self, number, head_sha, reason):
        row = {"number": number, "head_sha": head_sha, "reason": reason}
        rows = self.state.setdefault("refusals", [])
        if row not in rows:
            rows.append(row)
            self._skip({"reason": "untrusted", "number": number})
            self.result["warnings"].append(self._warning(number, head_sha, reason, False))
            self._checkpoint()
        self._post_refusal_status(number, head_sha, f"untrusted code: {reason}")
        self.hold_pulls = True

    def _accept_pr_workflow(self, number, head_sha, item, base_sha, changed):
        """Refuse a pull request whose diff changes a workflow file.

        Return ``(accepted, override)``, or ``(None, None)`` when the
        rate-limit budget stopped the pass. An allowed author records a
        warning, and its runs record the override, so an identity token is
        never minted for them.

        With ``--allow-pr-workflow``, a named association is allowed. Any
        other association on a same-repository pull request is allowed
        when GitHub reports the author's repository permission as write,
        maintain, or admin. GitHub reports owners and members to an app as
        CONTRIBUTOR when it cannot read organization membership. A fork, a
        missing association, and an unlisted one are never allowed this way. A refusal from that permission lookup is
        not stored, so a later pass asks again.
        """

        kind, paths = self._pr_workflow_change(base_sha, head_sha, changed)
        if kind is None:
            self._clear_refusal_status(number, head_sha)
            return True, None
        if kind == "changed" and head_sha in self.allow_pr_workflow_sha:
            # An owner named this exact head. No association is widened, and a
            # new push moves the head, so the override does not carry over.
            message = f"pull request workflow change allowed by owner for this head SHA: {_show_paths(paths)}"
            self.result["warnings"].append(
                {
                    "number": number,
                    "sha": head_sha,
                    "action": "allowed",
                    "reason": "workflow_changed",
                    "message": message,
                }
            )
            self._clear_refusal_status(number, head_sha)
            return True, "pull request workflow change allowed by owner for this head SHA"
        if kind == "changed" and self._is_workflow_app_pull(item):
            return self._accept_app_workflow(number, head_sha, paths)
        association = _association(item.get("author_association"))
        allowed_by = association if association in self.allow_pr_workflow else None
        permission_checked = False
        denial = None
        if (
            allowed_by is None
            and self.allow_pr_workflow
            and association in _KNOWN_ASSOCIATIONS
            and _same_repository(item.get("head"), item.get("base"))
        ):
            login = _login(item.get("user"))
            if login is None:
                denial = "author is not a GitHub user"
            else:
                permission = self._permission(login)
                if permission is _STOPPED:
                    return None, None
                permission_checked = True
                if permission in _PR_WORKFLOW_PERMISSIONS:
                    allowed_by = f"{permission} permission"
                elif permission is None:
                    denial = "author permission is not readable"
                else:
                    denial = "author cannot write to the repository"
        reason = "workflow_changed" if kind == "changed" else "workflow_diff_unavailable"
        message = _workflow_message(kind, paths, allowed_by)
        if allowed_by is None and denial is not None:
            message = f"{message}; {denial}"
        entry = {
            "number": number,
            "sha": head_sha,
            "action": "allowed" if allowed_by is not None else "refused",
            "reason": reason,
            "message": message,
        }
        if allowed_by is not None:
            self.result["warnings"].append(entry)
            self._clear_refusal_status(number, head_sha)
            return True, f"pull request workflow change allowed for {allowed_by}"
        self._record_workflow_refusal(number, head_sha, reason, entry, store=not permission_checked)
        return False, None

    def _is_workflow_app_pull(self, item):
        """Return whether the configured App opened this same-repository pull request."""

        return _bot_with_id(item.get("user"), self.workflow_app_author_id) and _same_repository(
            item.get("head"), item.get("base")
        )

    def _worker_privileged(self):
        """Return whether a job on this worker may hold more than a sandbox.

        A worker that does not say, a reply that is not a list, a place
        setup, and a reply that fails all count as privileged.
        """

        if self._privileged is None:
            self._privileged = True
            if self.places is None:
                try:
                    described = self.caller("worker.describe", {})
                except (PollError, OSError):
                    described = None
                held = described.get("privileges") if isinstance(described, dict) else None
                self._privileged = not (isinstance(held, list) and held == [])
        return self._privileged

    def _accept_app_workflow(self, number, head_sha, paths):
        """Decide a workflow change by the configured App. Same return as ``_accept_pr_workflow``.

        A sandboxed worker runs it. A privileged one waits for an approving
        review of this exact head by the reviewers App. The refusal is
        asked again each pass, so the pass after the approval runs it.
        """

        shown = _show_paths(paths)
        if not self._worker_privileged():
            reason = (
                "pull request workflow change allowed for the configured App on a sandboxed worker"
            )
            approved = True
            message = f"{reason}: {shown}"
        else:
            verdict = self._reviewers_verdict(number, head_sha)
            if verdict is _STOPPED:
                return None, None
            approved = verdict == "approved"
            reason = "pull request workflow change allowed after the reviewers App approved this head SHA"
            message = f"{reason}: {shown}"
            if not approved:
                message = (
                    f"pull request changes a workflow file: {shown}; privileged worker, "
                    + _APP_REVIEW_WAITING[verdict]
                )
        entry = {
            "number": number,
            "sha": head_sha,
            "action": "allowed" if approved else "refused",
            "reason": "workflow_changed",
            "message": message,
        }
        if approved:
            self.result["warnings"].append(entry)
            self._clear_refusal_status(number, head_sha)
            return True, reason
        self._record_workflow_refusal(number, head_sha, "workflow_changed", entry)
        return False, None

    def _reviewers_verdict(self, number, head_sha):
        """Return ``approved``, ``changes``, ``waiting``, ``unconfigured``, ``unreadable``, or ``_STOPPED``.

        Only a review by the reviewers App, matched by numeric id, counts.
        It must name this exact head SHA and come from another account than
        the author. Comment and dismissed reviews are ignored. Of the rest,
        the latest one decides.
        """

        if self.workflow_app_reviewer_id is None:
            return "unconfigured"
        decision = None
        page = 1
        while True:
            body = self._array(
                f"/repos/{self.repository}/pulls/{number}/reviews?per_page=100&page={page}"
            )
            if body is None:
                return _STOPPED
            for review in body:
                if not isinstance(review, dict):
                    raise PollError("API_REJECTED", "GitHub pull request reviews are not usable")
                user = review.get("user")
                if (
                    _bot_with_id(user, self.workflow_app_reviewer_id)
                    and _integer_id(user.get("id")) != self.workflow_app_author_id
                    and review.get("commit_id") == head_sha
                    and review.get("state") in ("APPROVED", "CHANGES_REQUESTED")
                ):
                    decision = review["state"]
            if len(body) < 100:
                break
            if page >= _REVIEW_PAGES:
                # A later review could still ask for changes. Do not guess.
                return "unreadable"
            page += 1
        if decision == "APPROVED":
            return "approved"
        if decision == "CHANGES_REQUESTED":
            return "changes"
        return "waiting"

    def _pr_workflow_change(self, base_sha, head_sha, changed):
        if changed is None:
            return "unavailable", ()
        names = _changed_names(self.clone, base_sha, head_sha)
        if names is None:
            return "unavailable", ()
        configured = tuple(workflow for workflow, _job_id in self.jobs)
        paths = tuple(sorted({name for name in names if _workflow_definition(name, configured)}))
        if not paths:
            return None, ()
        return "changed", paths

    def _has_retryable_merge_mismatch(self):
        mismatches = self.state.get("merge_mismatches")
        if not isinstance(mismatches, dict):
            return False
        for row in mismatches.values():
            if (
                isinstance(row, dict)
                and is_integer(row.get("count"))
                and 0 < int(row["count"]) < _MERGE_MISMATCH_LIMIT
            ):
                return True
        return False

    def _prune_closed_pulls(self, open_numbers):
        """Forget pull requests that this pass's complete open list no longer has.

        State keeps one entry per pull request it ever saw. Without this the
        entries pile up, keep every commit they name alive in the completed
        map, and the state file reaches its size limit.
        """

        pulls = self.state.get("pulls")
        if not isinstance(pulls, dict):
            return
        stale = [key for key in pulls if key not in open_numbers]
        for key in stale:
            del pulls[key]
        self._note_pruned("pulls", len(stale))
        self._drop_unneeded_waits(open_numbers=open_numbers)

    def _prune_deleted_tips(self, listed_refs):
        """Forget branch tips for branches that this pass's complete branch list no longer has."""

        tips = self.state.get("tips")
        if not isinstance(tips, dict):
            return
        stale = [ref for ref in tips if ref.startswith("refs/heads/") and ref not in listed_refs]
        for ref in stale:
            del tips[ref]
        self._note_pruned("tips", len(stale))
        self._drop_unneeded_waits(listed_refs=listed_refs)

    def _drop_unneeded_waits(self, open_numbers=None, listed_refs=None):
        """Drop jobs waiting for capacity that nothing needs to run any more.

        Nothing was placed or posted for a waiting job, so dropping it leaves
        no run and no status behind. It is dropped when its pull request is
        not in this pass's complete open list, when its branch is not in the
        complete branch list, or, for a pull request, when a newer waiting job for
        the same context and ref tests another head. Each drop is a skip with
        its reason.
        """

        newest = {}
        for entry in self.state.get("submissions") or []:
            if is_capacity_wait(entry):
                group = (entry.get("context"), entry["waiting"].get("ref"))
                since = entry["waiting"].get("since")
                since = since if isinstance(since, str) else ""
                if group not in newest or since > newest[group][0]:
                    newest[group] = (since, entry.get("tested_commit"))
        dropped = []
        for entry in list(self.state.get("submissions") or []):
            if not is_capacity_wait(entry):
                continue
            ref = entry["waiting"].get("ref")
            reason = None
            number = _PULL_REF.fullmatch(ref) if isinstance(ref, str) else None
            if number is not None and open_numbers is not None and number[1] not in open_numbers:
                reason = "waiting_pull_closed"
            elif (
                isinstance(ref, str)
                and number is None
                and ref.startswith("refs/heads/")
                and listed_refs is not None
                and ref not in listed_refs
            ):
                reason = "waiting_branch_deleted"
            elif number is not None:
                # Only a pull request head is superseded by a newer one. Each
                # pushed commit of a branch still wants its own result.
                _since, tested = newest[(entry.get("context"), ref)]
                if tested != entry.get("tested_commit"):
                    reason = "waiting_superseded"
            if reason is None:
                continue
            dropped.append(entry)
            self._skip(
                {
                    "reason": reason,
                    "event": entry.get("event"),
                    "ref": ref,
                    "context": entry.get("context"),
                    "key": entry.get("key"),
                }
            )
        if dropped:
            self.state["submissions"] = [
                item for item in self.state["submissions"] if not any(item is d for d in dropped)
            ]
            self._checkpoint()

    def _note_pruned(self, kind, count):
        if count == 0:
            return
        self._checkpoint()
        print(  # noqa: T201  pruned state counts on stderr
            canonical({"state_pruned": {kind: count}}), file=sys.stderr, flush=True
        )

    def _prune_merge_mismatches(self, open_numbers):
        mismatches = self.state.get("merge_mismatches")
        if not isinstance(mismatches, dict):
            return
        stale = [key for key in mismatches if key not in open_numbers]
        if not stale:
            return
        for key in stale:
            del mismatches[key]
        self._checkpoint()

    def _record_merge_mismatch(self, number, head_sha, behind=False):
        """Hold a pull request whose merge ref does not match the listed base and head.

        A stale merge ref right after a push is retryable: hold the pull request
        list and post no trust status while it settles. Only a mismatch that
        persists across ``_MERGE_MISMATCH_LIMIT`` passes on the same head becomes
        a refusal with a visible error status.
        """

        key = str(number)
        row = {"number": number, "head_sha": head_sha, "reason": "merge_commit_mismatch"}
        rows = self.state.setdefault("workflow_refusals", [])
        mismatches = self.state.get("merge_mismatches")
        if not isinstance(mismatches, dict):
            mismatches = {}
            self.state["merge_mismatches"] = mismatches
        stored = mismatches.get(key)
        if (
            isinstance(stored, dict)
            and stored.get("head") == head_sha
            and is_integer(stored.get("count"))
            and int(stored["count"]) > 0
        ):
            previous = int(stored["count"])
        elif row in rows:
            previous = _MERGE_MISMATCH_LIMIT
        else:
            previous = 0
        count = min(previous + 1, _MERGE_MISMATCH_LIMIT)
        if not (
            isinstance(stored, dict)
            and stored.get("head") == head_sha
            and stored.get("count") == count
        ):
            mismatches[key] = {"head": head_sha, "count": count}
            self._checkpoint()
        if count < _MERGE_MISMATCH_LIMIT:
            self._skip({"reason": "merge_commit_mismatch", "number": number})
            self.hold_pulls = True
            return
        entry = {
            "number": number,
            "sha": head_sha,
            "action": "refused",
            "reason": "merge_commit_mismatch",
            "message": _MERGE_BEHIND_MESSAGE if behind else _MERGE_MISMATCH_MESSAGE,
        }
        if row not in rows:
            rows.append(row)
            self._skip({"reason": "merge_commit_mismatch", "number": number})
            self.result["warnings"].append(entry)
            self._checkpoint()
        self._post_trust(number, head_sha, "error", "refused: " + entry["message"])
        self.hold_pulls = True

    def _record_workflow_refusal(self, number, head_sha, reason, entry, store=True):
        """Record one workflow refusal and post it as a failed trust status.

        ``store`` false leaves the refusal out of poll state, so every
        pass warns again and asks for the author's permission again.
        """

        row = {"number": number, "head_sha": head_sha, "reason": reason}
        rows = self.state.setdefault("workflow_refusals", [])
        if not store or row not in rows:
            if store:
                rows.append(row)
            self._skip({"reason": reason, "number": number})
            self.result["warnings"].append(entry)
            self._checkpoint()
        self._post_refusal_status(number, head_sha, entry["message"])
        self.hold_pulls = True

    def _post_refusal_status(self, number, head_sha, message):
        """Post ``rookrunner/trust`` as a failure that says why no run started.

        One post per pull request head and message. A rate-limited post is
        not recorded, so a later pass posts it again.
        """

        self._post_trust(number, head_sha, "failure", f"refused: {message}")

    def _clear_refusal_status(self, number, head_sha):
        """Turn an earlier refusal on this head into a success."""

        stored = self.state.get("trust_statuses")
        record = stored.get(str(number)) if isinstance(stored, dict) else None
        if not isinstance(record, dict) or record.get("head") != head_sha:
            return
        if record.get("state") not in ("failure", "error"):
            return
        self._post_trust(number, head_sha, "success", "allowed to run")

    def _clear_merge_mismatch(self, number, head_sha):
        """Forget a merge-commit mismatch once the merge ref matches this head.

        Only the mismatch's own error status turns into a success. A refusal
        that stands for another reason stays as it was.
        """

        changed = False
        key = str(number)
        mismatches = self.state.get("merge_mismatches")
        if isinstance(mismatches, dict) and key in mismatches:
            del mismatches[key]
            changed = True
        row = {"number": number, "head_sha": head_sha, "reason": "merge_commit_mismatch"}
        rows = self.state.get("workflow_refusals")
        if isinstance(rows, list) and row in rows:
            rows.remove(row)
            changed = True
        if changed:
            self._checkpoint()
        stored = self.state.get("trust_statuses")
        record = stored.get(key) if isinstance(stored, dict) else None
        if isinstance(record, dict) and record.get("state") == "error":
            self._clear_refusal_status(number, head_sha)

    def _post_trust(self, number, head_sha, state, description):
        key = str(number)
        stored = self.state.get("trust_statuses")
        record = stored.get(key) if isinstance(stored, dict) else None
        if (
            isinstance(record, dict)
            and record.get("head") == head_sha
            and record.get("state") == state
            and record.get("description") == description
        ):
            return
        if self.budget.stopped:
            return
        posted, check_id = self._post_context(
            _TRUST_CONTEXT, f"trust-{number}", head_sha, state, description, record
        )
        if not posted:
            return
        saved = {"head": head_sha, "state": state, "description": description}
        if check_id is not None:
            saved["check_run_id"] = check_id
        if not isinstance(self.state.get("trust_statuses"), dict):
            self.state["trust_statuses"] = {}
        self.state["trust_statuses"][key] = saved
        self._checkpoint()
        self.result["statuses"].append(
            {"context": _TRUST_CONTEXT, "state": state, "action": "posted", "sha": head_sha}
        )

    def _post_context(self, context, run_id, sha, state, description, stored, describe=True):
        """Post one status that has no worker run. Return ``(posted, check_id)``."""

        if self.places is not None:
            root = str(self.clone)
        else:
            described = self.caller("worker.describe", {})
            root = self._credential_repository(described)
        if self.app_key:
            check_run_id = None
            if isinstance(stored, dict) and is_integer(stored.get("check_run_id")):
                check_run_id = int(stored["check_run_id"])
            try:
                posted = post_check_flow(
                    api_base=self.api_base,
                    repository=self.repository,
                    sha=sha,
                    context=context,
                    run_id=run_id,
                    check_status="completed",
                    check_conclusion="success" if state == "success" else "failure",
                    check_summary_text=description,
                    check_run_id=check_run_id,
                    status_state=state,
                    post_status_request=True,
                    app_key=self.app_key,
                    state_dir=self.state_dir,
                    repository_root=root,
                    clock=self.clock,
                    key_dir=self.key_dir,
                    status_description=description if describe else None,
                )
            except StatusError as error:
                if error.kind == "RATE_LIMITED" and error.retryable:
                    self.budget.stopped = True
                    return False, None
                raise
            if posted.error is not None:
                if posted.error.kind == "RATE_LIMITED" and posted.error.retryable:
                    self.budget.stopped = True
                    return False, None
                raise posted.error
            if posted.status_posted:
                self.budget.observe(posted.status_remaining)
            return True, posted.check_id
        try:
            token = read_credential(self.credential_file, self.state_dir, root)
            try:
                remaining = post_status(
                    self.api_base,
                    self.repository,
                    sha,
                    state,
                    context,
                    token,
                    description=description if describe else None,
                )
            finally:
                token = None
        except StatusError as error:
            if error.kind == "RATE_LIMITED" and error.retryable:
                self.budget.stopped = True
                return False, None
            raise
        self.budget.observe(remaining)
        return True, None

    def _record_push_refusal(self, ref, sha, reason):
        row = {"ref": ref, "sha": sha, "reason": reason}
        rows = self.state.setdefault("refusals", [])
        if row not in rows:
            rows.append(row)
            self._skip({"reason": "untrusted", "ref": ref, "sha": sha})
            self.result["warnings"].append(self._warning(None, sha, reason, False))
            self._checkpoint()
        self.hold_branches = True

    def _record_absent(self, number, head_sha):
        row = {"number": number, "head_sha": head_sha}
        if row not in self.state["merge_absent"]:
            self.state["merge_absent"].append(row)
            self._skip({"reason": "merge_ref_absent", "number": number})
            self._checkpoint()

    def _submit_jobs(
        self,
        event_name,
        ref,
        tested,
        status_sha,
        event,
        activity,
        changed,
        first,
        only=None,
        tick=None,
        context_suffix="",
        override=None,
    ):
        """Submit each configured job. Return false when a pending post did not finish."""

        self.unplaced = False
        if self.places is not None:
            return self._submit_placed(
                event_name,
                ref,
                tested,
                status_sha,
                event,
                activity,
                changed,
                first,
                only,
                tick,
                context_suffix,
                override,
            )
        jobs = self.jobs if only is None else [item for item in self.jobs if item[0] == only]
        for workflow, job_id in jobs:
            key = self._submission_key(
                submission_key(self.repository, event_name, tested, workflow, job_id, tick)
            )
            if key in self.completed:
                continue
            context = _job_context(workflow, job_id, context_suffix)
            existing = next(
                (item for item in self.state["submissions"] if item.get("key") == key), None
            )
            if existing is not None and not self._claims_this_host(existing):
                continue
            if existing is not None and self._blocked_for_engine(existing, self.engine):
                continue
            if existing is not None and "run_id" in existing:
                if not existing["pending"]:
                    if not self._post_pending(existing):
                        return False
                    existing["pending"] = True
                    existing["state"] = "reporting"
                    self._checkpoint()
                    self.result["submitted"].append(
                        {"event": event_name, "ref": ref, "run_id": existing["run_id"]}
                    )
                continue
            params = {
                "version": 1,
                "submission_key": key,
                "workflow": workflow,
                "job_id": job_id,
                "event": event,
                "event_name": event_name,
            }
            if self.image is not None:
                params["image"] = self.image
            if activity is not None:
                params["activity_type"] = activity
            if first or changed is None:
                params["diff_unavailable"] = True
            else:
                files, commits = changed
                params["changed_files"] = files
                if event_name == "push":
                    params["commit_count"] = commits
                    if commits > COMMIT_PATH_LIMIT:
                        params.pop("changed_files", None)
            if override is not None:
                params["untrusted_override"] = True
                params["untrusted_reason"] = override
            claimed = existing
            if claimed is None and self.ssh_host is not None:
                claimed = {
                    "key": key,
                    **self._retry_metadata(key),
                    "host": self.ssh_host,
                    "event": event_name,
                    "ref": ref,
                    "tested_commit": tested,
                    "status_sha": status_sha,
                    "context": context,
                    "pending": False,
                    "state": "claimed",
                }
                claimed["reporting_version"] = REPORTING_VERSION
                self.state["submissions"].append(claimed)
                self._checkpoint()
            if self.ssh_host is not None:
                self._remote_checkout(tested)
            try:
                submitted = resubmit_after_setup_refusal(
                    self.caller, params, submit_run(self.caller, params)
                )
            except PollError as exc:
                absent = _absent_reason(exc, job_id)
                if absent is not None:
                    if claimed is not None and "run_id" not in claimed:
                        self._drop_unstarted(claimed)
                    self._skip(
                        {
                            "reason": absent,
                            "event": event_name,
                            "ref": ref,
                            "workflow": workflow,
                            "job_id": job_id,
                        }
                    )
                    continue
                if exc.kind == "CAPABILITY_UNSUPPORTED":
                    if claimed is None:
                        claimed = {
                            "key": key,
                            **self._retry_metadata(key),
                            "event": event_name,
                            "ref": ref,
                            "tested_commit": tested,
                            "status_sha": status_sha,
                            "context": context,
                            "pending": False,
                            "state": "claimed",
                            "reporting_version": REPORTING_VERSION,
                        }
                        self.state["submissions"].append(claimed)
                    self._block(
                        claimed,
                        exc,
                        engine=self.engine,
                        unblock="engine_changed",
                    )
                    self._skip({"reason": "blocked", "key": key, "kind": exc.kind})
                    continue
                raise
            if submitted.get("triggered") is False and "run_id" not in submitted:
                if claimed is not None and "run_id" not in claimed:
                    self._drop_unstarted(claimed)
                self.result["submitted"].append(
                    {"event": event_name, "ref": ref, "triggered": False}
                )
                continue
            if claimed is None:
                claimed = {
                    "key": key,
                    **self._retry_metadata(key),
                    "run_id": submitted["run_id"],
                    "event": event_name,
                    "ref": ref,
                    "tested_commit": tested,
                    "status_sha": status_sha,
                    "context": context,
                    "pending": False,
                    "state": "submitted",
                }
                claimed["reporting_version"] = REPORTING_VERSION
                self.state["submissions"].append(claimed)
            else:
                claimed["run_id"] = submitted["run_id"]
                claimed["state"] = "submitted"
            entry = claimed
            self._checkpoint()
            if not self._post_pending(entry):
                return False
            entry["pending"] = True
            entry["state"] = "reporting"
            self._checkpoint()
            self.result["submitted"].append(
                {"event": event_name, "ref": ref, "run_id": submitted["run_id"]}
            )
        return not self.budget.stopped

    def _capacity_pressure(self, job_id):
        """True when every usable place for this job is full and at least one exists."""

        if not self.places:
            return False
        saw_full = False
        for place in self.places:
            if not _place_allows_job(place, job_id):
                continue
            if place.get("skip") == "host_full":
                saw_full = True
                continue
            if (
                place.get("skip") is None
                and place.get("reachable")
                and place.get("active", 0) < place.get("cap", 0)
            ):
                return False
        return saw_full

    def _waiting_row(self, entry):
        waiting = entry.get("waiting") if isinstance(entry.get("waiting"), dict) else {}
        request = waiting.get("request") if isinstance(waiting.get("request"), dict) else {}
        return {
            "reason": "capacity",
            "since": waiting.get("since"),
            "event": entry.get("event"),
            "ref": waiting.get("ref"),
            "workflow": request.get("workflow"),
            "job_id": request.get("job_id"),
        }

    def _show_waiting(self, entry):
        row = self._waiting_row(entry)
        if row not in self.result["waiting"]:
            self.result["waiting"].append(row)

    def _placed_params(
        self, key, event_name, workflow, job_id, event, activity, changed, first, override
    ):
        params = {
            "version": 1,
            "submission_key": key,
            "workflow": workflow,
            "job_id": job_id,
            "event": event,
            "event_name": event_name,
        }
        if self.image is not None:
            params["image"] = self.image
        if activity is not None:
            params["activity_type"] = activity
        if first or changed is None:
            params["diff_unavailable"] = True
        else:
            files, commits = changed
            params["changed_files"] = files
            if event_name == "push":
                params["commit_count"] = commits
                if commits > COMMIT_PATH_LIMIT:
                    params.pop("changed_files", None)
        if override is not None:
            params["untrusted_override"] = True
            params["untrusted_reason"] = override
        return params

    def _remember_capacity(
        self,
        key,
        event_name,
        ref,
        tested,
        status_sha,
        context,
        workflow,
        job_id,
        event,
        activity,
        changed,
        first,
        override,
    ):
        claimed = {
            "key": key,
            **self._retry_metadata(key),
            "event": event_name,
            "tested_commit": tested,
            "status_sha": status_sha,
            "context": context,
            "pending": False,
            "state": "discovered",
            "waiting": {
                "since": self.clock.isoformat(),
                "reason": "capacity",
                "ref": ref,
                "request": self._placed_params(
                    key, event_name, workflow, job_id, event, activity, changed, first, override
                ),
            },
        }
        claimed["reporting_version"] = REPORTING_VERSION
        self.state["submissions"].append(claimed)
        self._checkpoint()
        self._show_waiting(claimed)

    def _finish_placed(self, claimed, place, params, event_name, ref, job_id, waiting=None):
        """Submit one claimed job. False means the pending post did not finish.

        A call to a remote host that fails does not end the pass: the host is
        skipped for the rest of the pass. A checkout that failed never reached
        the worker, so the claim is released, back to its capacity wait
        (``waiting``) or, for a new job, to a later pass. A submit that failed
        may still have created the run, so the claim stays on that host: a
        later pass submits the same key there and gets that run back.
        """

        if not _place_allows_job(place, job_id):
            self.unplaced = True
            self._skip(
                {
                    "reason": "no_host",
                    "event": event_name,
                    "ref": ref,
                    "workflow": params.get("workflow"),
                    "job_id": job_id,
                }
            )
            return True
        self._bind(place)
        try:
            self._place_checkout(claimed["tested_commit"])
        except PollError:
            if place.get("ssh") is None:
                raise
            return self._host_failed(claimed, place, waiting, ref, params, release=True)
        try:
            submitted = resubmit_after_setup_refusal(
                self.caller, params, submit_run(self.caller, params)
            )
        except PollError as exc:
            absent = _absent_reason(exc, job_id)
            if absent is not None:
                if "run_id" not in claimed:
                    self._drop_unstarted(claimed)
                self._skip(
                    {
                        "reason": absent,
                        "event": event_name,
                        "ref": ref,
                        "workflow": params.get("workflow"),
                        "job_id": job_id,
                    }
                )
                return True
            if exc.kind == "CAPABILITY_UNSUPPORTED":
                self._block(
                    claimed,
                    exc,
                    engine=place.get("engine"),
                    unblock="engine_changed",
                )
                self._skip({"reason": "blocked", "key": claimed["key"], "kind": exc.kind})
                return True
            if exc.kind == "WORKER_ERROR" and place.get("ssh") is not None:
                return self._host_failed(claimed, place, waiting, ref, params, release=False)
            raise
        if submitted.get("triggered") is False and "run_id" not in submitted:
            if "run_id" not in claimed:
                self._drop_unstarted(claimed)
            self.result["submitted"].append(
                {"event": event_name, "ref": ref, "triggered": False, "host": place["name"]}
            )
            return True
        claimed["run_id"] = submitted["run_id"]
        claimed["state"] = "submitted"
        place["active"] += 1
        if place["active"] >= place["cap"]:
            place["skip"] = "host_full"
        self._checkpoint()
        if not self._post_pending(claimed):
            return False
        claimed["pending"] = True
        claimed["state"] = "reporting"
        self._checkpoint()
        self.result["submitted"].append(
            {
                "event": event_name,
                "ref": ref,
                "run_id": submitted["run_id"],
                "host": place["name"],
            }
        )
        return True

    def _host_failed(self, claimed, place, waiting, ref, params, release):
        """Skip a remote host for the rest of the pass and settle this job's claim.

        A released claim goes back to its capacity wait, or to a later pass for a
        new job. A kept claim becomes a capacity wait pinned to this host, so the
        same key is submitted there and never to another worker.
        """

        place["reachable"] = False
        self._mark(place, "unreachable")
        if "run_id" in claimed:
            return True
        if release:
            if waiting is not None:
                claimed.pop("host", None)
                claimed["state"] = "discovered"
                claimed["waiting"] = waiting
            else:
                self.state["submissions"] = [
                    item for item in self.state["submissions"] if item is not claimed
                ]
                self.unplaced = True
        else:
            kept = (
                dict(waiting)
                if waiting is not None
                else {
                    "since": self.clock.isoformat(),
                    "reason": "capacity",
                    "ref": ref,
                    "request": params,
                }
            )
            kept["pin"] = place["name"]
            claimed.pop("host", None)
            claimed["state"] = "discovered"
            claimed["waiting"] = kept
        self._checkpoint()
        return True

    def _pinned_place(self, name, job_id):
        """The place a pinned wait must use, or None while it cannot take the job."""

        place = self._place_for(name)
        if (
            place is None
            or not _place_allows_job(place, job_id)
            or place["skip"] not in (None, "host_full")
            or not place["reachable"]
        ):
            return None
        # A full host is fine: the same key returns the run it may already hold.
        return place

    def _admit_capacity(self):
        """Submit waiting jobs, oldest first, while a place has room."""

        ranked = []
        for index, entry in enumerate(self.state.get("submissions") or []):
            if not is_capacity_wait(entry):
                continue
            since = entry["waiting"].get("since")
            ranked.append((since if isinstance(since, str) else "", index, entry))
        ranked.sort()
        for _since, _index, entry in ranked:
            waiting = entry.get("waiting") or {}
            request = waiting.get("request")
            ref = waiting.get("ref")
            if not isinstance(request, dict) or not isinstance(ref, str):
                self._show_waiting(entry)
                continue
            params = dict(request)
            job_id = params.get("job_id")
            pin = waiting.get("pin")
            place = (
                self._pinned_place(pin, job_id)
                if isinstance(pin, str)
                else self._choose_place(job_id)
            )
            if place is None:
                self._show_waiting(entry)
                continue
            event_name = entry.get("event")
            kept = entry.pop("waiting", None)
            entry["host"] = place["name"]
            entry["state"] = "claimed"
            self._checkpoint()
            if not self._finish_placed(entry, place, params, event_name, ref, job_id, waiting=kept):
                return False
        return True

    def _submit_placed(
        self,
        event_name,
        ref,
        tested,
        status_sha,
        event,
        activity,
        changed,
        first,
        only=None,
        tick=None,
        context_suffix="",
        override=None,
    ):
        """Place each new job. A recorded place is submitted again on that place."""

        jobs = self.jobs if only is None else [item for item in self.jobs if item[0] == only]
        for workflow, job_id in jobs:
            key = self._submission_key(
                submission_key(self.repository, event_name, tested, workflow, job_id, tick)
            )
            if key in self.completed:
                continue
            context = _job_context(workflow, job_id, context_suffix)
            existing = next(
                (item for item in self.state["submissions"] if item.get("key") == key), None
            )
            if existing is not None and is_capacity_wait(existing):
                self._show_waiting(existing)
                continue
            if existing is not None:
                place = self._place_for(existing.get("host"))
                if place is None or not place.get("reachable"):
                    if "run_id" not in existing:
                        self.unplaced = True
                    continue
                if self._blocked_for_engine(existing, place.get("engine")):
                    continue
                if "run_id" in existing:
                    self._bind(place)
                    if not existing["pending"]:
                        if not self._post_pending(existing):
                            return False
                        existing["pending"] = True
                        existing["state"] = "reporting"
                        self._checkpoint()
                        self.result["submitted"].append(
                            {
                                "event": event_name,
                                "ref": ref,
                                "run_id": existing["run_id"],
                                "host": place["name"],
                            }
                        )
                    continue
                if place.get("skip") not in (None, "host_full"):
                    self.unplaced = True
                    continue
                claimed = existing
            else:
                if self._never_triggered(
                    key, event_name, workflow, job_id, event, activity, changed, first, tested
                ):
                    self._skip(
                        {
                            "reason": "not_triggered",
                            "event": event_name,
                            "ref": ref,
                            "workflow": workflow,
                            "job_id": job_id,
                            "key": key,
                        }
                    )
                    self.result["submitted"].append(
                        {"event": event_name, "ref": ref, "triggered": False}
                    )
                    continue
                place = self._choose_place(job_id)
                if place is None:
                    if self._capacity_pressure(job_id):
                        self._remember_capacity(
                            key,
                            event_name,
                            ref,
                            tested,
                            status_sha,
                            context,
                            workflow,
                            job_id,
                            event,
                            activity,
                            changed,
                            first,
                            override,
                        )
                        continue
                    self.unplaced = True
                    self._skip(
                        {
                            "reason": "no_host",
                            "event": event_name,
                            "ref": ref,
                            "workflow": workflow,
                            "job_id": job_id,
                        }
                    )
                    continue
                claimed = {
                    "key": key,
                    **self._retry_metadata(key),
                    "host": place["name"],
                    "event": event_name,
                    "ref": ref,
                    "tested_commit": tested,
                    "status_sha": status_sha,
                    "context": context,
                    "pending": False,
                    "state": "claimed",
                }
                claimed["reporting_version"] = REPORTING_VERSION
                self.state["submissions"].append(claimed)
                self._checkpoint()
            params = self._placed_params(
                key, event_name, workflow, job_id, event, activity, changed, first, override
            )
            if not self._finish_placed(claimed, place, params, event_name, ref, job_id):
                return False
        return not self.budget.stopped

    def _never_triggered(
        self, key, event_name, workflow, job_id, event, activity, changed, first, tested
    ):
        """True when the workflow's ``on`` does not match this event.

        The worker answers the same question after a job is placed and
        returns ``triggered: false`` without running anything. Asking here
        first keeps such a job out of the capacity queue and off the shared
        clone: a push to a branch the workflow does not list would otherwise
        wait behind real jobs and cost a checkout on a remote host each. Any
        doubt (no workflow blob, an unreadable workflow, a rejected ``on``)
        returns False and leaves the decision to the worker.
        """

        if event_name not in ("push", "pull_request"):
            return False
        try:
            blob = _workflow_at(self.clone, workflow, tested)
            if blob is None:
                return False
            params = self._placed_params(
                key, event_name, workflow, job_id, event, activity, changed, first, None
            )
            return not submission_triggered(
                workflow_on(blob),
                event_name,
                params["event"],
                params.get("activity_type"),
                params.get("changed_files", []),
                params.get("commit_count"),
                params.get("diff_unavailable", False),
            )
        except (PollError, PlanError, Fault, OSError, ValueError):
            return False

    def _claims_this_host(self, entry):
        return entry.get("host") == self.ssh_host

    def _release_stale_claims(self):
        """Release claims that never got a run id, so the next submit places them again.

        A claim has no run id until ``run.submit`` answers, which is the same
        pass that wrote it. A claim found here with none is left over from a
        pass that stopped or from a worker that never answered. The first pass
        that sees one stamps it; a later pass releases it once it is older than
        ``CLAIM_STALE_SECONDS``. Nothing was posted for it yet, so nothing is
        posted now. If the worker did create the run, the submit that follows
        uses the same key and gets that run back.
        """

        clock = self.clock
        if not isinstance(clock, datetime) or clock.tzinfo is None:
            clock = datetime.now(UTC)
        changed = False
        for entry in list(self.state["submissions"]):
            if (
                entry.get("state") != "claimed"
                or "run_id" in entry
                or entry.get("waiting") is not None
            ):
                continue
            stamped = entry.get("claimed_at")
            try:
                since = datetime.fromisoformat(stamped) if isinstance(stamped, str) else None
            except ValueError:
                since = None
            if since is None or since.tzinfo is None:
                entry["claimed_at"] = clock.isoformat()
                changed = True
                continue
            age = (clock - since).total_seconds()
            if age < CLAIM_STALE_SECONDS:
                continue
            self.state["submissions"] = [
                item for item in self.state["submissions"] if item is not entry
            ]
            self._forget_seen(entry.get("tested_commit"))
            # The lists answer 304 while nothing on GitHub changed, which would
            # skip the walk that places the job again.
            etags = self.state.get("etags")
            if isinstance(etags, dict):
                etags.pop("pulls", None)
                etags.pop("branches", None)
            changed = True
            row = {
                "reason": "claim_released",
                "key": entry.get("key"),
                "host": entry.get("host") if isinstance(entry.get("host"), str) else None,
                "event": entry.get("event"),
                "context": entry.get("context"),
                "age_seconds": int(age),
            }
            self._skip({name: value for name, value in row.items() if value is not None})
            print(  # noqa: T201  released claim on stderr
                canonical({"claim_released": row}), file=sys.stderr, flush=True
            )
        if changed:
            self._checkpoint()

    def _forget_seen(self, tested):
        """Forget the pull request or branch tip that ran ``tested``.

        A job that waited for capacity loses its waiting record when it is
        claimed. A claim released without a run leaves nothing to submit, and
        a pull request or tip already marked seen is not looked at again, so
        the job would never run. Forgetting the mark makes the next pass walk
        that commit again: keys that have a submission or a result are
        skipped, and the missing job is placed.
        """

        if not isinstance(tested, str):
            return
        pulls = self.state.get("pulls")
        if isinstance(pulls, dict):
            for number in [
                key
                for key, seen in pulls.items()
                if isinstance(seen, dict) and seen.get("merge") == tested
            ]:
                # Keep the action the first submission used. The worker may hold
                # a run under the same key, and a different action in the event
                # makes the submit a conflict that aborts the pass.
                pulls[number] = {
                    "action": pulls[number].get("action", "synchronize"),
                    "released": tested,
                }
        tips = self.state.get("tips")
        if isinstance(tips, dict):
            for ref in [ref for ref, sha in tips.items() if sha == tested]:
                del tips[ref]

    def _drop_unstarted(self, entry):
        self.state["submissions"] = [
            item for item in self.state["submissions"] if item is not entry
        ]
        self._checkpoint()

    def _remote_checkout(self, sha):
        if self.remote_repository is None or _SHA.fullmatch(sha) is None:
            raise PollError("GIT_FAILED", "git command failed")
        pack = _git(
            self.clone,
            "pack-objects",
            "--revs",
            "--stdout",
            input_bytes=(sha + "\n").encode(),
        ).stdout
        remote = self.remote_repository
        host = self.ssh_host
        _ssh_run(host, ["git", "-C", remote, "unpack-objects", "-q"], input_bytes=pack)
        _ssh_run(host, ["git", "-C", remote, "checkout", "--detach", "--force", "--quiet", sha])
        _ssh_run(host, ["git", "-C", remote, "clean", "-fd", "--quiet"])
        head = _ssh_text(host, ["git", "-C", remote, "rev-parse", "HEAD"]).strip()
        porcelain = _ssh_run(host, ["git", "-C", remote, "status", "--porcelain"])
        if head != sha or porcelain != b"":
            raise PollError(
                "GIT_FAILED", "dedicated clone is not a clean checkout of the fetched SHA"
            )

    def _expire_queued(self):
        for entry in self.state["submissions"]:
            if entry.get("state") == "blocked":
                continue
            if not reporting_ready(self.state, entry):
                continue
            if not self._claims_this_host(entry) or "run_id" not in entry:
                continue
            record = self.caller("run.get", {"run_id": entry["run_id"]})
            if record["state"] == "queued" and queue_expired(record.get("accepted_at"), self.clock):
                self.caller("run.cancel", {"version": 0, "run_id": entry["run_id"]})

    def _post_terminal(self):
        for entry in list(self.state["submissions"]):
            if self.budget.stopped:
                return
            if entry.get("state") == "blocked":
                continue
            if not reporting_ready(self.state, entry):
                continue
            if not self._claims_this_host(entry) or "run_id" not in entry:
                continue
            self._post_record_guarded(entry)

    def _post_record_guarded(self, entry):
        """Post one run; a failure is logged with its run id and the pass goes on."""

        try:
            if self._post_record(entry):
                self._retire_submission(entry)
                if entry.get("reporting_disposition") == "snapshot_unreadable":
                    self._skip({"reason": "snapshot_unreadable", "run_id": entry["run_id"]})
        except (PollError, StatusError, OSError, ValueError) as exc:
            kind = getattr(exc, "kind", None) or (
                "CLIENT_ERROR" if isinstance(exc, OSError | ValueError) else "WORKER_ERROR"
            )
            if kind == "STATUS_REFUSED" and str(exc) == _BASE_COMMIT_REFUSAL:
                self._block(
                    entry,
                    exc,
                    engine=self.engine if self.places is None else self._entry_engine(entry),
                    unblock="retry_or_abandon",
                )
            failure = {"run_id": entry["run_id"], "kind": kind, "message": str(exc)}
            self.result.setdefault("errors", []).append(failure)
            print(canonical({"run_error": failure}), file=sys.stderr)  # noqa: T201  run id on stderr

    def _retire_submission(self, entry):
        key = entry["key"]
        retry_fields = (
            "run_id",
            "event",
            "status_sha",
            "host",
            "retry_base",
            "retry_attempt",
            "context",
            "ref",
            "tested_commit",
            "superseded",
            "abandoned",
            "reporting_disposition",
            "reporting_version",
            "blocked",
        )
        retired = (
            {field: entry[field] for field in retry_fields if field in entry}
            if entry.get("event") in {"push", "pull_request"} or entry.get("reporting_disposition")
            else {}
        )
        retired["state"] = "abandoned" if entry.get("abandoned") is True else "retired"
        retired["seq"] = _next_sequence(self.completed)
        self.completed[key] = retired
        self.state["submissions"] = [
            item for item in self.state["submissions"] if item is not entry
        ]
        self._checkpoint()

    def _post_record(self, entry):
        """Return whether terminal reporting allows retiring this submission."""

        record = self.caller("run.get", {"run_id": entry["run_id"]})
        # Lost execution still belongs to its original host for reconciliation.
        can_retire = record["state"] in {"succeeded", "failed", "cancelled"}
        mapped = github_state(record["state"], record["exit_code"])
        if mapped == "pending":
            return False
        params = {
            "run_id": entry["run_id"],
            "tested_commit": entry["tested_commit"],
            "status_sha": entry["status_sha"],
            "context": entry["context"],
        }
        if self.app_key:
            params["checks"] = True
        # A removed snapshot cannot produce a verified terminal post. Report
        # it once and retire its key so retention does not cause endless retries.
        try:
            decision = self.caller("run.status", params)
        except PollError as exc:
            if exc.kind == "STATUS_REFUSED" and str(exc) == _SNAPSHOT_UNREADABLE:
                if not can_retire:
                    return False
                if not self.app_key:
                    if not self._post(
                        entry, "error", description=_SNAPSHOT_UNREADABLE, record=False
                    ):
                        return False
                    self.result["statuses"].append(
                        {"run_id": entry["run_id"], "state": "error", "action": "posted"}
                    )
                disposed = self.caller(
                    "run.status", {**self._status_params(entry), "dispose": "snapshot_unreadable"}
                )
                if disposed != {"action": "disposed", "state": "error"}:
                    raise PollError(
                        "WORKER_ERROR", "worker did not record reporting disposal"
                    ) from None
                entry["reporting_disposition"] = "snapshot_unreadable"
                entry["reporting_version"] = REPORTING_VERSION
                return can_retire
            raise
        if decision["action"] == "disposed":
            entry["reporting_disposition"] = "snapshot_unreadable"
            entry["reporting_version"] = REPORTING_VERSION
            return can_retire
        if decision["action"] == "skip":
            self.result["statuses"].append(
                {"run_id": entry["run_id"], "state": decision["state"], "action": "skip"}
            )
            return can_retire
        # A later successor owns this context. Retire the original without
        # posting so its error cannot replace that result.
        setup_final = decision["action"] == "retry" or (
            decision.get("check_conclusion") == "neutral" and decision.get("state") == "error"
        )
        if setup_final and has_successor(self.state, entry):
            entry["superseded"] = True
            self.result["statuses"].append(
                {
                    "run_id": entry["run_id"],
                    "state": decision.get("state"),
                    "action": "superseded",
                }
            )
            return can_retire
        if decision["action"] == "retry":
            if decision.get("state") != "error":
                raise PollError("WORKER_ERROR", "setup failure did not map to error")
            if post_with_retry(lambda: self._post(entry, "error"), sleep=self.sleep):
                self.result["statuses"].append(
                    {"run_id": entry["run_id"], "state": "error", "action": "posted"}
                )
                return can_retire
            return False
        if decision["action"] != "post":
            raise PollError("WORKER_ERROR", "worker status decision was not post, skip, or retry")
        if post_with_retry(
            lambda: self._post(entry, decision["state"], decision if self.app_key else None),
            sleep=self.sleep,
        ):
            self.result["statuses"].append(
                {"run_id": entry["run_id"], "state": decision["state"], "action": "posted"}
            )
            return can_retire
        return False

    def _status_params(self, entry):
        return {
            "run_id": entry["run_id"],
            "tested_commit": entry["tested_commit"],
            "status_sha": entry["status_sha"],
            "context": entry["context"],
        }

    def _post_pending(self, entry):
        if not self.app_key:
            return self._post(entry, "pending")
        decision = self.caller("run.status", {**self._status_params(entry), "checks": True})
        if decision["action"] in {"skip", "disposed"}:
            return True
        if decision["action"] != "post":
            raise PollError("WORKER_ERROR", "worker status decision was not post or skip")
        return self._post(entry, decision["state"], decision)

    def _post(self, entry, state, decision=None, description=None, record=True):
        if self.budget.stopped:
            return False
        if self.app_key:
            return self._post_app(entry, state, decision)
        described = self.caller("worker.describe", {})
        try:
            token = read_credential(
                self.credential_file, self.state_dir, self._credential_repository(described)
            )
            try:
                remaining = post_status(
                    self.api_base,
                    self.repository,
                    entry["status_sha"],
                    state,
                    entry["context"],
                    token,
                    description,
                )
            finally:
                token = None
        except StatusError as error:
            if error.kind == "RATE_LIMITED" and error.retryable:
                self.budget.stopped = True
                return False
            raise
        if record:
            # Missing evidence uses its separate reporting disposition instead
            # of recording a status post that the worker cannot verify.
            self.caller(
                "run.status",
                {
                    "run_id": entry["run_id"],
                    "tested_commit": entry["tested_commit"],
                    "status_sha": entry["status_sha"],
                    "context": entry["context"],
                    "record": state,
                },
            )
        self.budget.observe(remaining)
        return True

    def _post_app(self, entry, state, decision):
        if not isinstance(decision, dict):
            raise PollError("WORKER_ERROR", "worker status decision was not post or skip")
        described = self.caller("worker.describe", {})
        try:
            posted = post_check_flow(
                api_base=self.api_base,
                repository=self.repository,
                sha=entry["status_sha"],
                context=entry["context"],
                run_id=entry["run_id"],
                check_status=decision["check_status"],
                check_conclusion=decision.get("check_conclusion"),
                check_summary_text=decision["check_summary"],
                check_text=decision.get("check_text"),
                check_run_id=decision.get("check_run_id"),
                status_state=state,
                post_status_request=post_commit_status(decision),
                app_key=self.app_key,
                state_dir=self.state_dir,
                repository_root=self._credential_repository(described),
                key_dir=self.key_dir,
            )
        except StatusError as error:
            if error.kind == "RATE_LIMITED" and error.retryable:
                self.budget.stopped = True
                return False
            raise
        self._record_app(entry, state, decision, posted)
        if (
            posted.error is not None
            and posted.error.kind == "RATE_LIMITED"
            and posted.error.retryable
        ):
            self.budget.stopped = True
            return False
        if posted.error is not None:
            raise posted.error
        if posted.status_posted:
            self.budget.observe(posted.status_remaining)
        return True

    def _credential_repository(self, described):
        if self.ssh_host is not None:
            return str(self.clone)
        return described["repository"]

    def _record_app(self, entry, state, decision, posted):
        if posted.check_id is None and not posted.status_posted:
            return
        params = self._status_params(entry)
        if posted.status_posted:
            params["record"] = state
        if posted.check_id is not None:
            params["check_run_id"] = posted.check_id
            params["check_status"] = decision["check_status"]
            if decision.get("check_conclusion") is not None:
                params["check_conclusion"] = decision["check_conclusion"]
        self.caller("run.status", params)


def _empty_state(repository):
    return {
        "version": 1,
        "repository": repository,
        "etags": {},
        "tips": {},
        "pulls": {},
        "submissions": [],
        "completed": {},
        "forks": [],
        "merge_absent": [],
    }


def _normalize_submission_states(state):
    """Add explicit lifecycle states to pre-state-machine poll files."""

    changed = False
    submissions = state.get("submissions")
    if isinstance(submissions, list):
        for entry in submissions:
            if not isinstance(entry, dict) or isinstance(entry.get("state"), str):
                continue
            if isinstance(entry.get("blocked"), dict):
                entry["state"] = "blocked"
            elif is_capacity_wait(entry):
                entry["state"] = "discovered"
            elif "run_id" not in entry:
                entry["state"] = "claimed"
            elif entry.get("pending") is True:
                entry["state"] = "reporting"
            else:
                entry["state"] = "submitted"
            changed = True
    completed = state.get("completed")
    if isinstance(completed, dict):
        for meta in completed.values():
            if not isinstance(meta, dict) or isinstance(meta.get("state"), str):
                continue
            meta["state"] = "abandoned" if meta.get("abandoned") is True else "retired"
            changed = True
    return changed


def _load_state(path, repository):
    if not path.exists():
        return _empty_state(repository)
    if path.is_symlink():
        raise PollError("STATE_INVALID", "poll state must not be a symlink")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        raise PollError("STATE_INVALID", "poll state could not be read") from None
    try:
        blob = os.read(fd, _MAX_BODY + 1)
    finally:
        os.close(fd)
    if len(blob) > _MAX_BODY:
        raise PollError("STATE_INVALID", "poll state could not be read")
    try:
        parsed = strict_json(blob)
    except (ValueError, UnicodeError, RecursionError):
        raise PollError("STATE_INVALID", "poll state could not be read") from None
    if not isinstance(parsed, dict) or parsed.get("version") != 1:
        raise PollError("STATE_INVALID", "poll state could not be read")
    if parsed.get("repository") != repository:
        raise PollError("STATE_INVALID", "poll state is bound to another repository")
    return parsed


_COMMIT = re.compile(r"[0-9a-f]{40}")


COMPLETED_TAIL = 3


def _next_sequence(completed):
    """The number that orders a record retired now after every record kept."""

    return 1 + max(
        (
            meta["seq"]
            for meta in completed.values()
            if isinstance(meta, dict) and type(meta.get("seq")) is int
        ),
        default=0,
    )


def _newest_records(completed):
    """Keys of the newest ``COMPLETED_TAIL`` records per context and ref.

    A record from before records were numbered has no ``seq`` and has no place
    in the tail. One without a ref (a retired run whose claim did not note it)
    is grouped by its context alone.
    """

    groups = {}
    for key, meta in completed.items():
        if isinstance(meta, dict) and type(meta.get("seq")) is int:
            groups.setdefault((meta.get("context"), meta.get("ref")), []).append((meta["seq"], key))
    return {
        key for rows in groups.values() for _, key in sorted(rows, reverse=True)[:COMPLETED_TAIL]
    }


def _anchored_commits(payload):
    """Commits whose completed record a later pass can still need.

    A pull request head and merge commit are looked at again on every pass and
    a failed job there can be retried. So is the tip of the default branch, and
    so is any commit of a submission that is not retired yet. A commit that only
    a branch tip, a trust status or a refusal still names is not looked at
    again: the pass that saw it is done and its tip is saved as seen.
    """

    anchored = set()
    pulls = payload.get("pulls")
    if isinstance(pulls, dict):
        for seen in pulls.values():
            if isinstance(seen, dict):
                for name in ("head", "base", "merge"):
                    anchored.update(_COMMIT.findall(str(seen.get(name))))
    tips = payload.get("tips")
    branch = payload.get("default_branch")
    if isinstance(tips, dict) and isinstance(branch, str):
        anchored.update(_COMMIT.findall(str(tips.get("refs/heads/" + branch))))
    submissions = payload.get("submissions")
    if isinstance(submissions, list):
        anchored.update(_COMMIT.findall(canonical(submissions)))
    return anchored


def _fit_state(payload):
    """Encode the state so that _load_state can read it back.

    The state is only read back up to _MAX_BODY bytes. A state written over
    that size fails every later pass, so shrink it first, in two steps and only
    as far as needed. First drop the completed record of a commit that nothing
    in the state names. If that is not enough, keep only the completed records
    of commits a later pass can still need (see ``_anchored_commits``) and the
    newest few records of each context and ref (see ``_newest_records``); branch
    tips and statuses naming a commit no longer keep its record, which is most
    of a busy repository's file. If that is not enough, raise before writing
    so the last readable state stays in place.
    """

    blob = (canonical(payload) + "\n").encode()
    if len(blob) <= _MAX_BODY:
        return blob
    completed = payload.get("completed")
    if isinstance(completed, dict):
        live = set()
        for name, value in payload.items():
            if name != "completed":
                live.update(_COMMIT.findall(canonical(value)))
        tail = _newest_records(completed)
        _drop_completed(completed, live, tail)
        blob = (canonical(payload) + "\n").encode()
        if len(blob) > _MAX_BODY:
            _drop_completed(completed, _anchored_commits(payload), tail)
            blob = (canonical(payload) + "\n").encode()
        if len(blob) > _MAX_BODY:
            # The tail has no bound of its own: every distinct context and ref
            # keeps a few. Give up the oldest of those until the state fits.
            blob = _drop_oldest_tail(payload, tail, _anchored_commits(payload))
    if len(blob) > _MAX_BODY:
        raise PollError("STATE_INVALID", "poll state is over the size limit")
    return blob


def _drop_oldest_tail(payload, tail, anchored):
    """Drop tail records, oldest first, until the state fits; return its encoding.

    A record whose commit is anchored stays. What is left over the limit when
    no tail record can go is the caller's error to raise.
    """

    completed = payload["completed"]
    blob = (canonical(payload) + "\n").encode()
    order = sorted(
        (completed[key]["seq"], key)
        for key in tail
        if key in completed
        and completed[key].get("status_sha") not in anchored
        and completed[key].get("tested_commit") not in anchored
    )
    while len(blob) > _MAX_BODY and order:
        excess = len(blob) - _MAX_BODY
        freed = 0
        while order and freed < excess:
            _seq, key = order.pop(0)
            freed += len(canonical({key: completed.pop(key)})) + 1
        blob = (canonical(payload) + "\n").encode()
    return blob


def _drop_completed(completed, keep, tail=frozenset()):
    """Drop, in place, the completed records whose commits are not in ``keep``.

    A key in ``tail`` stays whatever its commit. In place because the running
    pass holds this same dict.
    """

    for key in [
        key
        for key, meta in completed.items()
        if key not in tail
        and (
            not isinstance(meta, dict)
            or (meta.get("status_sha") not in keep and meta.get("tested_commit") not in keep)
        )
    ]:
        del completed[key]


def _save_state(path, payload):
    if path.is_symlink():
        raise PollError("STATE_INVALID", "poll state must not be a symlink")
    temporary = path.with_name(".poll.json.preparing")
    if temporary.is_symlink():
        raise PollError("STATE_INVALID", "poll state must not be a symlink")
    blob = _fit_state(payload)
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    except OSError:
        raise PollError("STATE_INVALID", "poll state could not be written") from None
    try:
        os.write(fd, blob)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def poll_once(
    *,
    repository,
    clone,
    jobs,
    image,
    credential_file,
    api_base,
    state,
    caller,
    clock=None,
    app_key=None,
    list_token=None,
    ssh_host=None,
    places=None,
    allow_untrusted=(),
    allow_pr_workflow=(),
    allow_pr_workflow_sha=(),
    workflow_app_author_id=None,
    workflow_app_reviewer_id=None,
    key_dir=None,
    retry_failed=None,
):
    """Run one pass and return its summary. The caller talks to the worker."""

    if clock is None:
        clock = datetime.now(UTC)
    return Pass(
        repository=repository,
        clone=clone,
        jobs=jobs,
        image=image,
        credential_file=credential_file,
        api_base=api_base,
        state=state,
        caller=caller,
        clock=clock,
        app_key=app_key,
        list_token=list_token,
        ssh_host=ssh_host,
        places=places,
        allow_untrusted=allow_untrusted,
        allow_pr_workflow=allow_pr_workflow,
        allow_pr_workflow_sha=allow_pr_workflow_sha,
        workflow_app_author_id=workflow_app_author_id,
        workflow_app_reviewer_id=workflow_app_reviewer_id,
        key_dir=key_dir,
        retry_failed=retry_failed,
    ).run()


def _workflow_path(workflow):
    if (
        not isinstance(workflow, str)
        or workflow == ""
        or workflow.startswith(("/", "-"))
        or ".." in Path(workflow).parts
    ):
        raise PollError("INVALID_PARAMS", "workflow path is not accepted")


def _workflow_at(clone, workflow, tip):
    if not isinstance(tip, str) or _SHA.fullmatch(tip) is None:
        raise PollError("GIT_FAILED", "git command failed")
    _workflow_path(workflow)
    result = _git(clone, "show", f"{tip}:{workflow}", check=False)
    if result.returncode != 0:
        return None
    return result.stdout


def _origin_head(clone):
    """Return the branch name and tip SHA of ``origin/HEAD``. Does not fetch."""

    shown = _git(clone, "rev-parse", "--abbrev-ref", "origin/HEAD", check=False)
    if shown.returncode != 0:
        raise PollError("GIT_FAILED", "git command failed")
    text = _stdout(shown).strip()
    prefix = "origin/"
    if not text.startswith(prefix):
        raise PollError("GIT_FAILED", "git command failed")
    name = text[len(prefix) :]
    if name == "" or _git(clone, "check-ref-format", "--branch", name, check=False).returncode != 0:
        raise PollError("GIT_FAILED", "git command failed")
    parsed = _git(clone, "rev-parse", "--verify", "--end-of-options", "origin/HEAD", check=False)
    if parsed.returncode != 0:
        raise PollError("GIT_FAILED", "git command failed")
    sha = _stdout(parsed).strip()
    if _SHA.fullmatch(sha) is None:
        raise PollError("GIT_FAILED", "git command failed")
    return name, sha


def dispatch_once(*, repository, clone, workflow, caller, image=None):
    """Submit one workflow on the default-branch tip and return.

    This is one command. It does not fetch, does not listen, and does
    not read poll state. The tip is the clone's ``origin/HEAD``. A
    workflow that does not list ``workflow_dispatch`` checks nothing
    out and submits nothing.
    """

    repository = _repository_name(repository)
    clone = Path(clone)
    _workflow_path(workflow)
    described = caller("worker.describe", {})
    repository_path = described.get("repository") if isinstance(described, dict) else None
    if not isinstance(repository_path, str) or Path(repository_path).resolve() != clone.resolve():
        raise PollError("CLONE_MISMATCH", "dedicated clone must be the worker repository")
    name, sha = _origin_head(clone)
    ref = "refs/heads/" + name
    blob = _workflow_at(clone, workflow, sha)
    if blob is None:
        raise PollError("INVALID_PARAMS", "workflow is not on the default-branch tip")
    try:
        on = workflow_on(blob)
    except PlanError as exc:
        raise PollError("INVALID_PARAMS", str(exc)) from exc
    try:
        matched = submission_triggered(
            on,
            "workflow_dispatch",
            {"ref": ref},
            None,
            [],
            None,
            True,
        )
    except Fault as exc:
        raise PollError(exc.kind, str(exc)) from exc
    if not matched:
        return {"triggered": False, "ref": ref, "sha": sha}
    try:
        job_ids = workflow_job_ids(blob)
    except PlanError as exc:
        raise PollError("INVALID_PARAMS", str(exc)) from exc
    _checkout(clone, sha)
    event = {
        "ref": ref,
        "repository": {"full_name": repository, "default_branch": name},
    }
    submitted = []
    for job_id in job_ids:
        params = {
            "version": 1,
            "submission_key": submission_key(
                repository, "workflow_dispatch", sha, workflow, job_id
            ),
            "workflow": workflow,
            "job_id": job_id,
            "event": event,
            "event_name": "workflow_dispatch",
            "diff_unavailable": True,
        }
        if image is not None:
            params["image"] = image
        result = caller("run.submit", params)
        if isinstance(result, dict) and "run_id" in result:
            submitted.append({"job_id": job_id, "run_id": result["run_id"]})
            continue
        if isinstance(result, dict) and result.get("triggered") is False:
            submitted.append({"job_id": job_id, "triggered": False})
            continue
        raise PollError("WORKER_ERROR", "worker refused the request")
    return {"triggered": True, "ref": ref, "sha": sha, "submitted": submitted}

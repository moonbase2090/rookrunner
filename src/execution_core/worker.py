# SPDX-License-Identifier: MIT

"""Single-user Unix worker.

Version 0 submits a synthetic development fixture. It never launches commands
or reads a workflow. Version 1 stages the repository, plans one selected job, copies ancestor
history when that plan has fetch-depth 0, publishes and verifies the
snapshot, and commits a queued run. The scheduler
then materializes an attempt, records it, and runs that plan in one
caller-pinned container. `worker --cap N` allows N runs to execute at once,
with one private attempt workspace and container lease per run. The default is one. Preparation and
state transitions share the worker lock; container execution does not hold it.
That container uses Docker network `none` unless
this worker was started with network `bridge`. It mounts the Docker engine
socket only when this worker was started with the docker socket flag. The
job then keeps the caller uid and is added to the groups that can open
that socket. `worker --node24 DIR` mounts that directory read-only at
`/opt/node24`. It is not added to `PATH`. The worker does not download Node.
`worker --runner-image DIGEST` is the image for a submit or poll that
omits `image` when every selected job has `runs-on: ubuntu-latest`.
The worker does not pull, build, or publish it. An explicit `image`
still wins. `worker --passwordless-sudo` is off by default. It writes
passwordless sudo for the caller on that image and warns that the job
can become root in its container.
`worker --job-privileges` is off by default. It adds only
`CAP_SYS_CHROOT` and a `personality` seccomp allowance restricted to
arg0 values 0, 262144, and 0xffffffff for job containers. It does not
add other capabilities.
`worker --secrets` takes no path and requires `--github-repository`.
`worker --app-key` accepts only the Rookrunner App key path. The worker
opens that file only when a job mints a Contents-read token.
`--secret-ref` and `--secret-pusher` may be repeated.
`--docker-socket` combined with `--app-key` or `--secrets` refuses
unless `--runner-image` is set and the key-directory probe exits 0.
A worker that starts with `--docker-socket` warns that the exposure
includes the key directory and the secret root. When `--secrets` is
set and the allowlist matches, a step `env` or `with` expression that
is exactly `secrets.NAME` receives that file's value on that step.
An exact `secrets.NAME` in `run` is rewritten to `${RR_SECRET_NAME}`
for bash and sh. When `--app-key` is set, the resolved permissions
allow Contents read, and a step needs a token, the worker mints one
installation token for that job. The mint names the repository and
Contents read. The token is revoked when the job ends. The record
stores the attempt, not the token. `permissions: {}` mints nothing.
A remote `node24` main is copied into the attempt and mounted read-write
at `/actions`. The content store is not mounted. `post` runs after that
job's main steps when the main ran. `pre` stays rejected.
A concurrency group is enforced on this one worker when the run is
accepted. `queue: single` replaces another queued run in that group.
`cancel-in-progress` also cancels the running run. `queue: max` keeps
at most 100 pending runs in the group. Those running ids are recorded
only after the action-store commit returns. Cancelling a running workflow
stops that container
before the run is recorded cancelled. If the container is still present, the
run is lost and a new workflow attempt is refused until this process stops.
Restart records the container beside the attempt, removes only that
container, and does not launch the interrupted attempt again. A submission
that would exceed the configured disk budget is refused. A refused
submission, and a workflow event that does not match ``on``, are appended
to ``skip-journal.jsonl``. Active runs and
their evidence stay. A finished workflow attempt publishes a manifest of
the regular files it wrote under its workspace. Selected upload files are
named there, including unchanged files. A missing selected file fails a
job that would otherwise succeed. Development fixtures do not.
"""

import base64
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import select
import shutil
import signal
import socket
import sqlite3
import stat
import sys
import tempfile
import threading
import uuid
from datetime import datetime, UTC
from time import monotonic, time as wall_clock

from . import __version__
from .actions import (
    DEFAULT_ACTION_REMOTE,
    ActionStorageFull,
    ActionStore,
    ActionUnavailable,
    stage_node24_actions,
)
from .artifacts import ArtifactError, file_identity, named_manifest, read_bytes
from .upload import load_uploads
from .log_archive import ArchiveError, LogArchive, archivable_run_id, journal_window
from .attempt import AttemptError, materialize_attempt
from . import cpu_budget, test_policy
from .concurrency import MAX_PENDING, decide, eligible_runs, group_keys, resolve_groups
from .diagnose import DiagnoseError, append_skip
from .events import EventBus, summary_progress
from .disk import (
    DEFAULT_DISK_BUDGET,
    FINISHED_RUN_FOLDER_COUNT,
    FINISHED_RUN_FOLDER_SECONDS,
    StateUsage,
    storage_report,
    usage,
)
from .expr import ExprError
from .health import HEARTBEAT_NAME, HEARTBEAT_SECONDS, observe, write_heartbeat
from .node24 import MOUNT as _NODE24_MOUNT
from .node24 import inspect_node24
from .capabilities import assess
from .plan import (
    PlanError,
    plan_needs_history,
    plan_snapshot,
    remote_action_records,
    snapshot_workflow_bytes,
    workflow_on,
)
from .trigger import (
    MAX_CHANGED_FILES,
    MAX_PATH_LENGTH,
    submission_triggered,
)
from .run import (
    CONTAINER_NAME,
    DEFAULT_NETWORK,
    ContainerLease,
    RunError,
    owned_container_present,
    release_owned_container,
    run_job,
    runner_image_readiness,
)
from .release_manifest import PROTOCOL_VERSIONS, STATE_FORMAT_VERSION, installed_manifest
from .state_format import check_existing_state_format, ensure_state_format
from .protocol import (
    MAX_CURSOR,
    MAX_JSON_DEPTH,
    MAX_LIST_PAGE,
    MAX_LOG_PAGE,
    MAX_MESSAGE,
    MAX_OFFSET,
    MAX_QUEUE,
    METHODS,
    TERMINAL,
    Fault,
    canonical,
    error_response,
    fields,
    integer,
    invalid,
    is_integer,
    strict_json,
    utf8_string,
    valid_id,
)
from .snapshot import CaptureError, SourceCapture
from .checks import MAX_CHECK_TEXT_BYTES, check_mapping, check_summary
from .job_token import JobTokenConfig, public_token_revocation
from .oidc_endpoint import OidcRun, OidcSettings
from .oidc_keys import OidcError, load_key_set
from .compiler_cache import CACHE_BYTES as COMPILER_CACHE_BYTES
from .compiler_cache import locate as locate_compiler_cache
from .package_cache import (
    PackageCache,
    image_key,
    namespace_for,
    repository_from_clone,
    repository_id,
)
from .secrets import SecretAccess
from .socket_lock import (
    accept_socket_flags,
    host_control_warning,
    pin_docker_context,
    resolve_docker_context,
)
from .status import (
    DEFAULT_API_BASE,
    MAX_CONTEXT_LENGTH,
    TERMINAL_STATUS,
    github_state,
    is_setup_failure,
)
from .verify import VerifyError, verify_snapshot

_STORAGE_FULL = "worker storage is full; free space before retrying"
# The budget watch polls at the same interval as the cancellation poll in run.py.
_BUDGET_POLL_SECONDS = 0.2
_ATTEMPT_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_STATUS_SHA = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")
_IMAGE_ID = re.compile(r"^sha256:[0-9a-f]{64}$")
_IMAGE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*(?::[A-Za-z0-9._-]+)?@sha256:[0-9a-f]{64}$")
_STEP_TEXT = 65536
_QUEUED_ROWS = (
    "SELECT record FROM runs WHERE json_extract(record, '$.state')='queued' ORDER BY sequence"
)
# While this process holds an unresolved container, leave queued workflow jobs
# queued. Development fixtures own no container and can still run. Restart
# keeps a separate retained set and blocks only reuse of those identities.
_QUEUED_FIXTURE_ROWS = (
    "SELECT record FROM runs "
    "WHERE json_extract(record, '$.state')='queued' "
    "AND json_extract(record, '$.input.kind')='development_fixture' "
    "ORDER BY sequence"
)
# An idle slot polls for queued runs. Each empty poll doubles the wait from
# _IDLE_WAIT_MIN up to _IDLE_WAIT_MAX. A picked run or a new submission resets it.
_IDLE_WAIT_MIN = 0.02
_IDLE_WAIT_MAX = 1.0
_CONCURRENCY_NOTE = (
    "Concurrency is enforced on this one worker. A group name is case "
    "insensitive. queue max keeps at most 100 pending runs in that group."
)


def now():
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _finished_stamp(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        return None
    return stamp


_VIEW_SHA = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")
_GROUP_LIMIT = 1024


def _owner_name(value):
    from .poll import _REPOSITORY

    return isinstance(value, str) and _REPOSITORY.fullmatch(value) is not None


def _relative_name(value):
    if not isinstance(value, str) or not value or "\0" in value:
        return False
    path = PurePosixPath(value)
    return not (path.is_absolute() or any(part in ("", ".", "..") for part in value.split("/")))


def _visible_group(value):
    if not isinstance(value, str) or len(value) > _GROUP_LIMIT or "\n" in value or "\0" in value:
        return False
    return _relative_name(value)


def _duration(record, clock):
    """Return the view duration and whole seconds for one stored record."""

    started = record.get("started_at") if isinstance(record, dict) else None
    finished = record.get("finished_at") if isinstance(record, dict) else None
    if started is None:
        return "unstarted", None
    start = _finished_stamp(started)
    if finished is None:
        if start is None:
            return "none", None
        span = (clock - start).total_seconds()
        if span < 0:
            return "none", None
        return "running", int(span)
    end = _finished_stamp(finished)
    if start is None or end is None:
        return "none", None
    span = (end - start).total_seconds()
    if span < 0:
        return "none", None
    return "finished", int(span)


def _distinct_sha(values):
    found = []
    for value in values:
        if isinstance(value, str) and value not in found:
            found.append(value)
    if len(found) == 1 and _VIEW_SHA.fullmatch(found[0]):
        return found[0]
    return None


def _subject(event_name, event, check_shas, status_shas):
    if event_name == "pull_request" and isinstance(event, dict):
        number = event.get("number")
        if type(number) is int and number >= 1:
            return {"kind": "pull_request", "number": number}
    if event_name != "pull_request" and isinstance(event, dict):
        after = event.get("after")
        if isinstance(after, str) and _VIEW_SHA.fullmatch(after):
            return {"kind": "commit", "sha": after}
    for values in (check_shas, status_shas):
        sha = _distinct_sha(values)
        if sha is not None:
            return {"kind": "commit", "sha": sha}
    return {"kind": "none"}


def _check_url(repository, rows):
    if not _owner_name(repository) or len(rows) != 1:
        return None
    _sha, identifier = rows[0]
    if type(identifier) is not int or not 1 <= identifier <= MAX_OFFSET:
        return None
    return f"https://github.com/{repository}/runs/{identifier}"


def _request_event(request):
    if not isinstance(request, dict):
        return None, None
    event_name = request.get("event_name")
    event = request.get("event")
    return (
        event_name if isinstance(event_name, str) else None,
        event if isinstance(event, dict) else None,
    )


def _event_repository(event):
    if not isinstance(event, dict):
        return None
    repository = event.get("repository")
    if not isinstance(repository, dict):
        return None
    name = repository.get("full_name")
    if _owner_name(name):
        return name
    return None


def _workflow_fields(record):
    raw = record.get("input") if isinstance(record, dict) else None
    if not isinstance(raw, dict) or raw.get("kind") != "workflow_job":
        return None, None
    workflow = raw.get("workflow")
    job_id = raw.get("job_id")
    return (
        workflow if _relative_name(workflow) else None,
        job_id if _relative_name(job_id) else None,
    )


def _queue_groups(record):
    items = record.get("concurrency") if isinstance(record, dict) else None
    if not isinstance(items, list):
        return []
    names = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("group"), str):
            continue
        group = item["group"]
        names.append(group if _visible_group(group) else "not shown")
    return names


def _group_rows(records):
    """Return display rows and the ungrouped count for queued and running runs."""

    buckets = {}
    order = []
    ungrouped = 0
    for record, state in records:
        items = record.get("concurrency") if isinstance(record, dict) else None
        if not isinstance(items, list) or not items:
            ungrouped += 1
            continue
        seen = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            group = item.get("group")
            queue = item.get("queue")
            cancel = item.get("cancel_in_progress")
            if (
                not isinstance(group, str)
                or queue not in {"single", "max"}
                or type(cancel) is not bool
            ):
                continue
            if _visible_group(group):
                ident = ("shown", group.casefold(), queue, cancel)
            else:
                ident = ("hidden", queue, cancel)
            if ident in seen:
                continue
            seen.add(ident)
            if ident not in buckets:
                order.append(ident)
                buckets[ident] = {
                    "names": [],
                    "queue": queue,
                    "cancel_in_progress": cancel,
                    "queued": 0,
                    "running": 0,
                }
            bucket = buckets[ident]
            if ident[0] == "shown" and group not in bucket["names"]:
                bucket["names"].append(group)
            bucket[state] += 1
    rows = []
    for ident in order:
        bucket = buckets[ident]
        hidden = ident[0] == "hidden"
        rows.append(
            {
                "key": "not shown" if hidden else ident[1],
                "names": ["not shown"] if hidden or not bucket["names"] else bucket["names"],
                "queue": bucket["queue"],
                "cancel_in_progress": bucket["cancel_in_progress"],
                "queued": bucket["queued"],
                "running": bucket["running"],
                "pending_limit": MAX_PENDING if bucket["queue"] == "max" else None,
            }
        )
    return rows, ungrouped


# Off-host run copies: an idle uploader looks again every minute; a failed
# upload retries after 30 s, doubling to at most an hour.
ARCHIVE_IDLE_SECONDS = 60
ARCHIVE_RETRY_SECONDS = 30
ARCHIVE_RETRY_MAX_SECONDS = 3600


def cursor(kind, identity, offset):
    return base64.urlsafe_b64encode(canonical([kind, identity, offset]).encode()).decode()


def offset_from(value, kind, identity):
    if not utf8_string(value, 1, MAX_CURSOR):
        invalid("cursor must be a nonempty UTF-8 string of at most 1024 characters")
    try:
        decoded = strict_json(base64.b64decode(value, altchars=b"-_", validate=True))
        if (
            not isinstance(decoded, list)
            or len(decoded) != 3
            or decoded[:2] != [kind, identity]
            or type(decoded[2]) is not int
            or not 0 <= decoded[2] <= MAX_OFFSET
        ):
            raise ValueError()
        return decoded[2]
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise Fault("CURSOR_EXPIRED", "invalid cursor or cursor belongs to another query") from None


class _Abandoned(Exception):
    pass


def conflicts_with_unresolved(unresolved, attempt_id=None, container_name=None):
    """Return whether this process refuses a new workflow attempt.

    Any recorded unresolved attempt blocks a new workflow attempt. The same
    attempt id or container name is also a conflict. The map is in memory and
    is not reloaded after restart.
    """

    if attempt_id is not None and attempt_id in unresolved:
        return True
    if container_name is not None and container_name in unresolved.values():
        return True
    return bool(unresolved)


def reuses_unresolved_identity(owners, attempt_id=None, container_name=None):
    """Return whether this attempt would reuse an unresolved container or workspace.

    A different attempt id and container name is not a conflict. An empty map
    is not a conflict.
    """

    if not owners:
        return False
    if attempt_id is not None and attempt_id in owners:
        return True
    return container_name is not None and container_name in owners.values()


def _error_text(exc):
    if isinstance(exc, OSError):
        return "workflow attempt could not be prepared"
    text = "".join(ch for ch in " ".join(str(exc).split()) if not 0xD800 <= ord(ch) <= 0xDFFF)
    return text[:512] or "workflow attempt could not be prepared"


def _note_setup_failure(exc):
    """Say on stderr what really failed when the run only gets a generic setup error.

    The run record keeps the public text. The operator log names the exception
    type and, for an OS error, its errno, reason and path.
    """

    detail = type(exc).__name__
    if isinstance(exc, OSError):
        detail += f" errno={exc.errno} reason={exc.strerror} path={exc.filename}"
    # The line is only a diagnostic. A sink that is full or closed must not
    # change the failure the run records.
    with contextlib.suppress(OSError, ValueError):
        print(f"workflow setup failed: {detail}", file=sys.stderr, flush=True)  # noqa: T201


class _BudgetWatch:
    """Stop a running workflow attempt when the state exceeds its disk budget.

    The watch polls `usage(state)` while `run_job` executes. On a breach it
    latches a budget hold on the lease — so no container can be created or
    started afterwards — and stops the owned container so the running step
    ends. It records the breach so the worker fails the run instead of
    publishing its outcome. The watch exits only on the terminal lease
    state (closed) or join: container presence is never an exit signal,
    because pre-begin and creating phases legitimately have no container
    yet. An unreadable entry fails closed. The poll only measures: unlike
    `_over_budget` it never reclaims or prunes.
    """

    def __init__(self, worker, owner):
        self._worker = worker
        self._owner = owner
        self._done = threading.Event()
        self.exceeded = False
        self._thread = threading.Thread(
            target=self._poll, name="rookrunner-budget-watch", daemon=True
        )

    def start(self):
        self._thread.start()
        return self

    def join(self):
        self._done.set()
        self._thread.join()

    def _poll(self):
        while not self._done.wait(_BUDGET_POLL_SECONDS):
            if not self.exceeded and self._worker._runtime_over_budget():
                self.exceeded = True
                if self._owner is not None:
                    with contextlib.suppress(OSError):
                        self._owner.note_budget_breach()
            if self.exceeded:
                # Enforcement ends only on the terminal lease state.
                # Container presence is never an exit signal: pre-begin
                # and creating phases legitimately have no container yet,
                # and a failed stop must not end enforcement either.
                if self._owner is None:
                    return
                with contextlib.suppress(OSError):
                    phase, _name, docker, _cancel = self._owner.snapshot()
                    if phase == "closed":
                        return
                    if docker is not None:
                        self._owner.stop()


def _public_steps(steps):
    stored = []
    for step in steps:
        item = {
            "index": step["index"],
            "id": step.get("id"),
            "name": step.get("name"),
            "status": step["status"],
            "exit_code": step["exit_code"],
            "stdout": step.get("stdout") or "",
            "stderr": step.get("stderr") or "",
            "error": step.get("error"),
        }
        job_id = step.get("job_id")
        if isinstance(job_id, str) and job_id:
            item["job_id"] = job_id
        for key in ("id", "name"):
            if item[key] == "":
                item[key] = None
        for key in ("stdout", "stderr"):
            if len(item[key]) > _STEP_TEXT:
                item[key] = item[key][:_STEP_TEXT]
        if isinstance(item["error"], str):
            text = "".join(ch for ch in item["error"] if not 0xD800 <= ord(ch) <= 0xDFFF)[:512]
            item["error"] = text or None
        elif item["error"] is not None:
            item["error"] = None
        stored.append(item)
    return stored


def _workflow_log(steps):
    """UTF-8 bytes of each executed step's stdout, then its stderr.

    `run.logs` pages this blob with the existing protocol page size. The
    captured output is not cut to a separate log-size cap.
    """

    chunks = []
    for step in steps:
        for key in ("stdout", "stderr"):
            text = step.get(key) or ""
            if isinstance(text, str) and text:
                chunks.append(text.encode("utf-8"))
    return b"".join(chunks)


def _step_failure_message(outcome, image_ok):
    if not image_ok:
        return "image digest does not match the accepted pin"
    for step in outcome["steps"]:
        if step.get("status") == "failed" and step.get("error"):
            label = step.get("name") or step.get("id") or f"step {step.get('index')}"
            return f"{label}: {step['error']}"
    return "step failed without an exit code"


class Worker:
    def __init__(
        self,
        repository,
        state,
        disk_budget=None,
        *,
        cap=1,
        network=DEFAULT_NETWORK,
        docker_socket=False,
        passwordless_sudo=False,
        job_privileges=False,
        action_remote=None,
        node24=None,
        runner_image=None,
        secrets=False,
        github_repository=None,
        app_key=None,
        secret_refs=None,
        secret_pushers=None,
        api_base=None,
        key_dir=None,
        oidc_issuer=None,
        oidc_pull_request=False,
        finished_folder_count=None,
        package_cache=True,
        package_cache_max_age=None,
        package_cache_max_bytes=None,
        compiler_cache=True,
        compiler_cache_binary=None,
        log_archive=None,
    ):
        if type(cap) is not int or cap < 1:
            raise ValueError("worker cap must be a positive integer")
        self.cap = cap
        if network not in {"bridge", "none"}:
            raise ValueError("container network must be bridge or none")
        if type(docker_socket) is not bool:
            raise ValueError("docker socket must be a boolean")
        if type(passwordless_sudo) is not bool:
            raise ValueError("passwordless sudo must be a boolean")
        if type(job_privileges) is not bool:
            raise ValueError("job privileges must be a boolean")
        if action_remote is None:
            action_remote = DEFAULT_ACTION_REMOTE
        if action_remote != DEFAULT_ACTION_REMOTE:
            remote_root = Path(action_remote)
            if not remote_root.is_absolute() or not remote_root.is_dir():
                raise ValueError(
                    "action remote must be https://github.com or an absolute directory"
                )
            action_remote = str(remote_root)
        self.network = network
        self.docker_socket = docker_socket
        self.passwordless_sudo = passwordless_sudo
        self.job_privileges = job_privileges
        self.passwordless_sudo_warning = (
            passwordless_sudo_warning(docker_socket) if passwordless_sudo else None
        )
        self.node24 = None if node24 is None else inspect_node24(node24)
        self.runner_image = _accept_runner_image(runner_image)
        self.runner_image_digest = (
            None
            if self.runner_image is None
            else "sha256:" + self.runner_image.rsplit("sha256:", 1)[1]
        )
        flags = accept_socket_flags(
            docker_socket=docker_socket,
            secrets=secrets,
            github_repository=github_repository,
            app_key=app_key,
            secret_refs=secret_refs,
            secret_pushers=secret_pushers,
            runner_image=self.runner_image,
            key_dir=key_dir,
            oidc=oidc_issuer is not None,
        )
        self.secrets = flags.secrets
        self.github_repository = flags.github_repository
        self.app_key = flags.app_key
        self.key_dir = key_dir
        self.api_base = DEFAULT_API_BASE if api_base is None else api_base
        self.secret_refs = flags.secret_refs
        self.secret_pushers = flags.secret_pushers
        self.host_control_warning = host_control_warning(key_dir) if docker_socket else None
        self.action_remote = action_remote
        self._action_store = None
        if disk_budget is None:
            disk_budget = DEFAULT_DISK_BUDGET
        # bool is an int subclass. A flag is not a byte count.
        if type(disk_budget) is not int or disk_budget < 0:
            raise ValueError("disk budget must be a non-negative integer")
        self.disk_budget = disk_budget
        if finished_folder_count is None:
            finished_folder_count = FINISHED_RUN_FOLDER_COUNT
        if type(finished_folder_count) is not int or finished_folder_count < 1:
            raise ValueError("finished folder count must be a positive integer")
        self.finished_folder_count = finished_folder_count
        self.repository = str(Path(repository).resolve(strict=True))
        if not Path(self.repository).is_dir():
            raise ValueError("repository must be a directory")
        self.state = Path(state).absolute()
        if type(package_cache) is not bool:
            raise ValueError("package cache must be a boolean")
        cache_limits = {}
        if package_cache_max_age is not None:
            cache_limits["max_age_seconds"] = package_cache_max_age
        if package_cache_max_bytes is not None:
            cache_limits["max_bytes"] = package_cache_max_bytes
        self.package_cache = PackageCache(self.state, **cache_limits) if package_cache else None
        if type(compiler_cache) is not bool:
            raise ValueError("compiler cache must be a boolean")
        # The compiler cache is a directory of the package cache unit, so a
        # worker without the package cache has none. Without a usable sccache
        # the jobs simply run without one.
        self.compiler_cache = (
            locate_compiler_cache(self.state, compiler_cache_binary)
            if package_cache and compiler_cache
            else None
        )
        self.cache_repository = (
            None
            if not package_cache
            else self.github_repository or repository_from_clone(self.repository)
        )
        self.oidc = _oidc_settings(
            oidc_issuer,
            oidc_pull_request,
            repository=self.github_repository,
            state_dir=self.state,
            refs=self.secret_refs,
            pushers=self.secret_pushers,
            key_dir=key_dir,
        )
        self.stop = threading.Event()
        self.guard = threading.RLock()
        self.db = None
        self.lock = None
        self.server = None
        self.scheduler = None
        self.heartbeat = None
        self.beating = False
        self.execution_error = None
        self.runner_image_error = None
        self.live = {}
        self.cpu_poll_after = 0.0
        self.unresolved = {}
        self.retained = {}
        self._pending_concurrency_cancels = []
        # Off-host copies of finished runs. None keeps today's behavior: nothing leaves the host.
        self.archive = None if log_archive is None else LogArchive(log_archive)
        self.archive_wake = threading.Event()
        self.queue_changed = threading.Condition()
        self.queue_generation = 0
        self.archive_thread = None
        self.archive_last_error = None
        self.events = EventBus()
        self._subscriber_lock = threading.Lock()
        self._subscriber_threads = set()
        self.socket_path = self.state / "worker.sock"
        self.state_usage = None
        self.engine_manifest = None

    def _refuse_reset_history(self):
        """Fail closed when the run database cannot hold prior history.

        An empty file, a symlink, or a non-regular file is not an empty
        history. A state directory with other entries but no database is a
        lost history, not a first start: refuse instead of resetting it.
        """

        db = self.state / "runs.sqlite3"
        try:
            info = os.lstat(db)
        except FileNotFoundError:
            info = None
        if info is not None:
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("run database is not a regular file; refusing to reset history")
            if info.st_size == 0:
                raise ValueError("run database is empty; refusing to reset history")
            return
        others = [name for name in os.listdir(self.state) if name != "worker.lock"]
        if others:
            raise ValueError(
                "run database is missing with prior worker state; refusing to reset history"
            )

    def _create_private_db(self):
        """Create the run database owner-only before SQLite opens it.

        SQLite creates the file 0644 under umask 022; pre-creating it 0600
        keeps the history owner-only from the first byte.
        """

        fd = os.open(self.state / "runs.sqlite3", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)

    def _tighten_db_modes(self):
        """Keep SQLite files owner-only: the database plus WAL sidecars.

        SQLite derives sidecar modes from the umask rather than from the
        database mode, so tighten each file SQLite may have created.
        """

        for name in (
            "runs.sqlite3",
            "runs.sqlite3-wal",
            "runs.sqlite3-shm",
            "runs.sqlite3-journal",
        ):
            try:
                if stat.S_ISREG(os.lstat(self.state / name).st_mode):
                    os.chmod(self.state / name, 0o600)
            except FileNotFoundError:
                continue

    def start(self):
        # Verify a packaged engine before it can touch worker state. Checkouts
        # have no manifest and remain usable for development.
        self.engine_manifest = installed_manifest()
        # Never change permissions on a pre-existing shared or foreign directory.
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.state.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700
        ):
            raise ValueError("state directory must be owned by you with mode 0700, not a symlink")
        self.lock = os.open(
            self.state / "worker.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
        )
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._refuse_reset_history()
            self._create_private_db()
            self.db = sqlite3.connect(self.state / "runs.sqlite3", check_same_thread=False)
            self.db.row_factory = sqlite3.Row
            check_existing_state_format(self.db)
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS runs (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT NOT NULL UNIQUE,
                    submission_key TEXT NOT NULL UNIQUE,
                    request TEXT NOT NULL,
                    record TEXT NOT NULL,
                    log BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cpu_claims (
                    run_id TEXT PRIMARY KEY, cpus INTEGER NOT NULL, engine TEXT
                );
                CREATE TABLE IF NOT EXISTS artifacts (
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    path TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    digest TEXT NOT NULL,
                    name TEXT,
                    UNIQUE(run_id, path)
                );
                CREATE TABLE IF NOT EXISTS status_posts (
                    run_id TEXT NOT NULL,
                    context TEXT NOT NULL,
                    sha TEXT NOT NULL,
                    state TEXT NOT NULL,
                    PRIMARY KEY (run_id, context, sha, state)
                );
                CREATE TABLE IF NOT EXISTS check_posts (
                    run_id TEXT NOT NULL,
                    context TEXT NOT NULL,
                    sha TEXT NOT NULL,
                    check_run_id INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    conclusion TEXT,
                    PRIMARY KEY (run_id, context, sha)
                );
                CREATE TABLE IF NOT EXISTS reporting_dispositions (
                    run_id TEXT NOT NULL,
                    context TEXT NOT NULL,
                    sha TEXT NOT NULL,
                    tested_commit TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    PRIMARY KEY (run_id, context, sha)
                );
                CREATE TABLE IF NOT EXISTS log_archive (
                    run_id TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    generation INTEGER NOT NULL DEFAULT 0,
                    next_at REAL NOT NULL DEFAULT 0,
                    error TEXT
                );
            """)
            # The queued and running lookups filter on the state inside the record.
            # Without this index each lookup scans every stored run.
            self.db.execute(
                "CREATE INDEX IF NOT EXISTS runs_state_sequence "
                "ON runs(json_extract(record, '$.state'), sequence)"
            )
            columns = {row[1] for row in self.db.execute("PRAGMA table_info(artifacts)")}
            if "name" not in columns:
                self.db.execute("ALTER TABLE artifacts ADD COLUMN name TEXT")
            with self.db:
                ensure_state_format(self.db)
                root = self.db.execute(
                    "SELECT value FROM metadata WHERE key='repository'"
                ).fetchone()
                if root and root[0] != self.repository:
                    raise ValueError(
                        "ROOT_MISMATCH: state directory is bound to another repository"
                    )
                self.db.execute(
                    "INSERT OR IGNORE INTO metadata VALUES ('repository', ?)", (self.repository,)
                )
                self.db.execute(
                    "INSERT OR IGNORE INTO metadata VALUES ('worker_id', ?)", (str(uuid.uuid4()),)
                )
            self._tighten_db_modes()
            self.worker_id = self.db.execute(
                "SELECT value FROM metadata WHERE key='worker_id'"
            ).fetchone()[0]
            self.state_usage = StateUsage(self.state)
            self.state_usage.remember_entries(
                [
                    self.state / name
                    for name in (
                        "runs.sqlite3",
                        "runs.sqlite3-wal",
                        "runs.sqlite3-shm",
                        "runs.sqlite3-journal",
                        HEARTBEAT_NAME,
                        Path("actions") / "pins.json",
                        "skip-journal.jsonl",
                        "skip-journal.lock",
                    )
                ]
            )
            pending_cpu = self.db.execute(
                "SELECT run_id, engine FROM cpu_claims WHERE engine IS NOT NULL"
            ).fetchall()
            if pending_cpu:
                engine, _ = cpu_budget.host_budget()
                if any(row["engine"] != engine for row in pending_cpu):
                    raise ValueError("restore the original Docker engine to reconcile CPU claims")
            self._reconcile_interrupted()
            for row in pending_cpu:
                record = self.get(row["run_id"])
                attempt = record.get("attempt_id")
                if attempt not in self.retained:
                    self._release_cpu_claim(record)
            with self.db:
                self.db.execute(
                    "DELETE FROM cpu_claims WHERE engine IS NULL AND run_id IN "
                    "(SELECT id FROM runs WHERE json_extract(record, '$.state') != 'queued')"
                )
            self.runner_image_error = runner_image_readiness(self.runner_image)
            if os.path.lexists(self.socket_path):
                if not stat.S_ISSOCK(self.socket_path.lstat().st_mode):
                    raise ValueError("refusing to replace a non-socket worker.sock")
                self.state_usage.remove(self.socket_path)
                self.socket_path.unlink()
                self.state_usage.sync_parent_directories(self.socket_path)
            self._sync_state_files()
            self._prune_finished_run_folders(0)
            self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.server.bind(str(self.socket_path))
            self.owns_socket = True
            self.state_usage.add(self.socket_path)
            os.chmod(self.socket_path, 0o600)
            self.server.listen(16)
            self.server.settimeout(0.2)
            self.scheduler = threading.Thread(target=self.schedule, daemon=True)
            self.scheduler.start()
            self._beat_health(True)
            self.beating = True
            thread = threading.Thread(
                target=self._heartbeat_loop, name="worker-health", daemon=True
            )
            thread.start()
            self.heartbeat = thread
            if self.archive is not None:
                self.archive_thread = threading.Thread(
                    target=self._archive_loop, name="worker-log-archive", daemon=True
                )
                self.archive_thread.start()
        except BaseException:
            self.close()
            raise

    def close(self):
        self.stop.set()
        self.events.close_all("WORKER_STOPPING")
        with self.queue_changed:
            self.queue_changed.notify_all()
        self.archive_wake.set()
        with self._subscriber_lock:
            subscriber_threads = list(self._subscriber_threads)
        for thread in subscriber_threads:
            thread.join(timeout=2)
        if self.archive_thread is not None:
            self.archive_thread.join()
            self.archive_thread = None
        if self.heartbeat is not None:
            self.heartbeat.join()
            self.heartbeat = None
        if self.beating:
            self._beat_health(False)
            self.beating = False
        if self.scheduler:
            self.scheduler.join()
            self.scheduler = None
        if self.server:
            self.server.close()
            self.server = None
        if getattr(self, "owns_socket", False):
            self.state_usage.remove(self.socket_path)
            self.socket_path.unlink(missing_ok=True)
            self.state_usage.sync_parent_directories(self.socket_path)
            self.owns_socket = False
        if self.db:
            self.db.close()
            self.db = None
        if self.lock is not None:
            os.close(self.lock)
            self.lock = None

    def _archive_loop(self):
        """Upload owed run copies. A failed upload waits and retries; the run is untouched."""

        while not self.stop.is_set():
            self.archive_wake.wait(ARCHIVE_IDLE_SECONDS)
            self.archive_wake.clear()
            while not self.stop.is_set() and self._archive_next():
                pass

    def _archive_next(self):
        """Upload one owed copy. Returns False when none is due."""

        with self.guard:
            row = self.db.execute(
                "SELECT run_id, attempts, generation FROM log_archive "
                "WHERE state='pending' AND next_at<=? "
                "ORDER BY next_at, run_id LIMIT 1",
                (wall_clock(),),
            ).fetchone()
            if row is None:
                return False
            run_id, attempts, generation = row
            try:
                record = self.get(run_id)
            except Fault:
                self.db.execute("DELETE FROM log_archive WHERE run_id=?", (run_id,))
                self.db.commit()
                return True
            output = bytes(
                self.db.execute("SELECT log FROM runs WHERE id=?", (run_id,)).fetchone()[0] or b""
            )
        worker_log, note = journal_window(
            os.getpid(),
            record.get("started_at") or record.get("created_at"),
            record.get("finished_at"),
        )
        error = None
        try:
            self.archive.store_run(record, output, worker_log, note)
        except ArchiveError as exc:
            error = str(exc)[:512]
        with self.guard, self.db:
            current = self.db.execute(
                "SELECT generation FROM log_archive WHERE run_id=? AND state='pending'", (run_id,)
            ).fetchone()
            if current is None or current[0] != generation:
                # The run was saved again meanwhile: its copy is owed afresh.
                return True
            if error is None:
                self.db.execute(
                    "UPDATE log_archive SET state='archived', error=NULL WHERE run_id=?", (run_id,)
                )
            else:
                delay = min(ARCHIVE_RETRY_MAX_SECONDS, ARCHIVE_RETRY_SECONDS * 2**attempts)
                self.db.execute(
                    "UPDATE log_archive SET attempts=?, next_at=?, error=? WHERE run_id=?",
                    (attempts + 1, wall_clock() + delay, error, run_id),
                )
        self.archive_last_error = error
        return error is None

    def _archive_report(self):
        if self.archive is None:
            return {"state": "unconfigured"}
        with self.guard:
            counts = dict(
                self.db.execute("SELECT state, count(*) FROM log_archive GROUP BY state").fetchall()
            )
            failing = self.db.execute(
                "SELECT count(*) FROM log_archive WHERE state='pending' AND attempts>0"
            ).fetchone()[0]
        return {
            "state": "configured",
            **self.archive.config.public(),
            "pending": counts.get("pending", 0),
            "archived": counts.get("archived", 0),
            "retrying": failing,
            "last_error": self.archive_last_error,
        }

    def _archived(self, run_id, fault):
        """The archived manifest for a run this state does not hold, or the original fault."""

        if self.archive is None or not archivable_run_id(run_id):
            raise fault
        try:
            manifest = self.archive.manifest(run_id)
        except ArchiveError as exc:
            raise Fault(
                "RUN_NOT_FOUND",
                f"run does not exist here; the log archive could not be read: {exc}",
            ) from None
        if manifest is None:
            raise fault
        return manifest

    def _heartbeat_loop(self):
        while not self.stop.wait(HEARTBEAT_SECONDS):
            self._beat_health(True)

    def _beat_health(self, alive):
        try:
            write_heartbeat(self.state, alive=alive)
        except OSError:
            return
        usage = self.state_usage
        if usage is not None:
            usage.sync_files((self.state / HEARTBEAT_NAME,))

    def _health_view(self):
        if not self.stop.is_set():
            self._beat_health(True)
        return observe(self.state)

    def _records(self):
        return [json.loads(row[0]) for row in self.db.execute("SELECT record FROM runs").fetchall()]

    def _reconcile_interrupted(self):
        """Mark interrupted attempts lost before accepting work that could overlap them.

        A development fixture has no container. A workflow attempt records its
        container name beside the attempt, not on the run. Restart removes only
        that container. The public record stays free of the name and of host paths.
        """

        with self.db:
            running = [record for record in self._records() if record["state"] == "running"]
        updates = []
        for record in running:
            unresolved, name = self._release_running(record)
            updates.append((record, unresolved, name))
        with self.db:
            for record, unresolved, name in updates:
                self._store_restart_lost(record, unresolved)
                if unresolved:
                    identity = record.get("attempt_id") or record["run_id"]
                    self.retained[identity] = name
        self._load_retained()

    def _release_running(self, record):
        kind = (record.get("input") or {}).get("kind")
        if kind != "workflow_job":
            return False, None
        status, name = self._ownership_status(record.get("attempt_id"))
        if status == "absent":
            return False, None
        if status != "name":
            return True, None
        try:
            gone = release_owned_container(name)
        except Exception:
            gone = False
        if gone:
            self._delete_ownership(record.get("attempt_id"))
            return False, None
        return True, name

    def _store_restart_lost(self, record, unresolved):
        self._publish_artifacts(record)
        record.update(
            state="lost",
            finished_at=now(),
            cancel_requested=False,
            error={
                "kind": "WORKER_INTERRUPTED",
                "message": (
                    "owned container cleanup was not confirmed"
                    if unresolved
                    else "worker stopped during execution"
                ),
            },
            cleanup="unresolved" if unresolved else "confirmed_no_external_resources",
        )
        self.save(record)
        if not unresolved:
            self._release_finished_attempt(record)

    def _load_retained(self):
        with self.db:
            rows = self._records()
        for record in rows:
            if record.get("state") != "lost" or record.get("cleanup") != "unresolved":
                continue
            attempt_id = record.get("attempt_id")
            if not attempt_id or attempt_id in self.retained:
                continue
            status, name = self._ownership_status(attempt_id)
            claim = self.db.execute(
                "SELECT 1 FROM cpu_claims WHERE run_id=? AND engine IS NOT NULL",
                (record["run_id"],),
            ).fetchone()
            if status == "name" and claim:
                if not release_owned_container(name):
                    self.retained[attempt_id] = name
                    continue
                self._delete_ownership(attempt_id)
                with self.db:
                    record["cleanup"] = "confirmed_no_external_resources"
                    self.save(record)
                    self._release_finished_attempt(record)
            elif status == "name" and owned_container_present(name):
                self.retained[attempt_id] = name
            elif status == "invalid":
                self.retained[attempt_id] = None
            elif status == "name":
                self._delete_ownership(attempt_id)

    def _ownership_directory(self):
        directory = self.state / "ownership"
        if not os.path.lexists(directory):
            return "absent", None
        if directory.is_symlink() or not directory.is_dir():
            return "invalid", None
        return "ok", directory

    def _ownership_status(self, attempt_id):
        if not _ATTEMPT_ID.fullmatch(attempt_id or ""):
            return "absent", None
        state, directory = self._ownership_directory()
        if state != "ok":
            return state, None
        path = directory / attempt_id
        if not os.path.lexists(path):
            return "absent", None
        try:
            info = path.lstat()
        except OSError:
            return "invalid", None
        if not stat.S_ISREG(info.st_mode) or info.st_size > 64:
            return "invalid", None
        try:
            text = path.read_text(encoding="ascii")
        except (OSError, UnicodeError):
            return "invalid", None
        name = text.strip()
        if not CONTAINER_NAME.fullmatch(name):
            return "invalid", None
        return "name", name

    def _write_ownership(self, attempt_id, name):
        if not _ATTEMPT_ID.fullmatch(attempt_id or "") or not CONTAINER_NAME.fullmatch(name):
            raise OSError("attempt identity is not accepted")
        state, directory = self._ownership_directory()
        if state == "invalid":
            raise OSError("attempt identity is not accepted")
        if state == "absent":
            directory = self.state / "ownership"
            directory.mkdir(mode=0o700, exist_ok=True)
        if directory.is_symlink() or not directory.is_dir():
            raise OSError("attempt identity is not accepted")
        os.chmod(directory, 0o700)
        target = directory / attempt_id
        if os.path.lexists(target) and target.is_symlink():
            raise OSError("attempt identity is not accepted")
        fd, temporary = tempfile.mkstemp(prefix=".", dir=directory)
        try:
            os.write(fd, name.encode("ascii") + b"\n")
            os.fchmod(fd, 0o600)
            os.fsync(fd)
        except Exception:
            os.close(fd)
            os.unlink(temporary)
            raise
        os.close(fd)
        try:
            os.replace(temporary, target)
        except Exception:
            os.unlink(temporary)
            raise
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        os.chmod(target, 0o600)

    def _delete_ownership(self, attempt_id):
        state, directory = self._ownership_directory()
        if state != "ok" or not _ATTEMPT_ID.fullmatch(attempt_id or ""):
            return
        path = directory / attempt_id
        if path.is_symlink() or not path.is_file():
            return
        try:
            path.unlink()
        except OSError:
            return

    def _blocked_attempt(self, attempt_id, container_name=None):
        return reuses_unresolved_identity(
            self.retained, attempt_id, container_name
        ) or reuses_unresolved_identity(self.unresolved, attempt_id, container_name)

    def _blocked_container_names(self):
        names = []
        for owners in (self.retained, self.unresolved):
            for value in owners.values():
                if isinstance(value, str) and CONTAINER_NAME.fullmatch(value):
                    names.append(value)
        return frozenset(names)

    def _refuse_reused_attempt(self, record):
        with self.guard, self.db:
            current = self.get(record["run_id"])
            if current["state"] in TERMINAL:
                self.live.pop(current["run_id"], None)
                return current
            current.update(
                state="lost",
                cancel_requested=False,
                exit_code=None,
                finished_at=now(),
                error={
                    "kind": "WORKER_INTERRUPTED",
                    "message": "an unresolved attempt still owns this container or workspace",
                },
                cleanup="unresolved",
            )
            self.save(current)
            self.live.pop(current["run_id"], None)
            identity = current.get("attempt_id") or current["run_id"]
            if identity not in self.retained:
                self.retained[identity] = self.unresolved.get(identity)
            self._emit_run_finished(current)
            return current

    def save(self, record):
        if record.get("state") == "cancelled":
            self.db.execute(
                "DELETE FROM cpu_claims WHERE run_id=? AND engine IS NULL", (record["run_id"],)
            )
        self.db.execute(
            "UPDATE runs SET record=? WHERE id=?", (canonical(record), record["run_id"])
        )
        if self.archive is not None and record.get("state") in TERMINAL:
            # Queued in the same transaction as the terminal record, so a crash
            # cannot finish a run without its copy being owed. A later save
            # (cleanup confirmed after a lost run) uploads the copy again.
            self.db.execute(
                "INSERT INTO log_archive (run_id, state, next_at) VALUES (?, 'pending', 0) "
                "ON CONFLICT(run_id) DO UPDATE SET state='pending', attempts=0, next_at=0, "
                "generation=generation+1",
                (record["run_id"],),
            )
            self.archive_wake.set()

    def get(self, run_id):
        if not utf8_string(run_id, 1, 128):
            invalid("run_id must be a nonempty UTF-8 string of at most 128 characters")
        row = self.db.execute("SELECT record, request FROM runs WHERE id=?", (run_id,)).fetchone()
        if not row:
            raise Fault("RUN_NOT_FOUND", "run does not exist")
        record = json.loads(row[0])
        if record["input"].get("kind") == "workflow_job":
            try:
                request = json.loads(row[1])
            except (TypeError, ValueError):
                request = {}
            event = request.get("event") if isinstance(request, dict) else None
            submitted_commit = event.get("after") if isinstance(event, dict) else None
            if isinstance(submitted_commit, str) and _STATUS_SHA.fullmatch(submitted_commit):
                record["input"]["tested_commit"] = submitted_commit
        return record

    def schedule(self):
        slots = []
        try:
            for index in range(self.cap):
                slot = threading.Thread(
                    target=self._execute_slot, name=f"worker-slot-{index + 1}", daemon=True
                )
                slot.start()
                slots.append(slot)
        except Exception:
            self._scheduler_failed()
        finally:
            for slot in slots:
                slot.join()

    def _execute_slot(self):
        try:
            self.execute_queue()
        except Exception:
            self._scheduler_failed()

    def _scheduler_failed(self):
        # Keep inspection available, but stop every slot from claiming more work.
        with self.guard:
            self.execution_error = "scheduler stopped; restart worker to reconcile runs"

    def execute_queue(self):
        idle_wait = _IDLE_WAIT_MIN
        while not self.stop.is_set():
            lease = None
            picked = None
            with self.queue_changed:
                generation = self.queue_generation
            with self.guard:
                if self.execution_error is not None:
                    return
                picked = self._select_queued(conflicts_with_unresolved(self.unresolved))
                if picked:
                    record, request = picked
                    kind = record["input"]["kind"]
                    if kind in {"development_fixture", "workflow_job"}:
                        attempt_id = str(uuid.uuid4())
                        while self._blocked_attempt(attempt_id):
                            attempt_id = str(uuid.uuid4())
                        record.update(state="running", started_at=now(), attempt_id=attempt_id)
                        if kind == "workflow_job":
                            lease = ContainerLease()
                            lease.blocked_names = self._blocked_container_names()
                            lease.reserve = (
                                lambda name, attempt_id=attempt_id: self._write_ownership(
                                    attempt_id, name
                                )
                            )
                            lease.unreserve = lambda attempt_id=attempt_id: self._delete_ownership(
                                attempt_id
                            )
                            self.live[record["run_id"]] = lease
                        with self.db:
                            self.save(record)
                        self._emit_run_started(record, request)
                    else:
                        self._fail_unclaimed(record)
                        picked = None
            if not picked:
                if self._wait_for_queue(idle_wait, generation):
                    idle_wait = _IDLE_WAIT_MIN
                else:
                    idle_wait = min(idle_wait * 2, _IDLE_WAIT_MAX)
                continue
            idle_wait = _IDLE_WAIT_MIN
            if kind == "development_fixture":
                self._finish_fixture(record, request)
            else:
                self._execute_workflow(record, request, lease)

    def _wake_queue(self):
        """Wake idle slots so a new submission is picked up without the idle wait."""

        with self.queue_changed:
            self.queue_generation += 1
            self.queue_changed.notify_all()

    def _wait_for_queue(self, timeout, generation):
        """Wait up to timeout seconds. Return True when a submission arrived meanwhile."""

        with self.queue_changed:
            if self.queue_generation == generation and not self.stop.is_set():
                self.queue_changed.wait(timeout)
            return self.queue_generation != generation

    def _apply_concurrency(self, record):
        """Cancel queued peers in this transaction. Return running ids to stop."""

        peers = [
            json.loads(row[0])
            for row in self.db.execute(
                "SELECT record FROM runs WHERE json_extract(record, '$.state') IN ('queued', 'running')"
            )
        ]
        cancel_ids, reject = decide(peers, record)
        if reject:
            record.update(
                state="cancelled",
                cancel_requested=True,
                finished_at=now(),
                cleanup="confirmed_no_external_resources",
            )
            self.save(record)
            return []
        running_ids = []
        for peer in peers:
            if peer.get("run_id") not in cancel_ids:
                continue
            if peer.get("state") == "queued":
                self._mark_queued_cancelled(peer["run_id"])
            elif peer.get("state") == "running":
                running_ids.append(peer["run_id"])
        return running_ids

    def _mark_queued_cancelled(self, run_id):
        current = self.get(run_id)
        if current["state"] != "queued":
            return
        current.update(
            state="cancelled",
            cancel_requested=True,
            finished_at=now(),
            exit_code=None,
            error=None,
            cleanup="confirmed_no_external_resources",
        )
        self.save(current)
        self._release_finished_attempt(current)
        self._emit_run_finished(current)

    def _select_queued(self, fixture_only):
        """Return the next queued run that is not waiting on its own group."""

        if self.cpu_poll_after > monotonic():
            fixture_only = True
        sql = _QUEUED_FIXTURE_ROWS if fixture_only else _QUEUED_ROWS
        queued = self.db.execute(sql).fetchall()
        if not queued:
            return None
        running = [
            json.loads(row[0])
            for row in self.db.execute(
                "SELECT record FROM runs WHERE json_extract(record, '$.state')='running'"
            )
        ]
        host = None
        for record in eligible_runs((json.loads(row[0]) for row in queued), running):
            if record["input"]["kind"] != "workflow_job":
                break
            try:
                if host is None:
                    host = (*cpu_budget.host_budget(), cpu_budget.occupied_slots())
                if self._claim_cpus(record, *host):
                    break
            except (cpu_budget.BudgetError, PlanError, VerifyError, OSError) as exc:
                self._fail_unclaimed(record, _error_text(exc))
                self._release_cpu_claim(record)
                return None
        else:
            if host:
                # Other processes release capacity independently of this worker.
                self.cpu_poll_after = monotonic() + 1
            return None
        request = self.db.execute(
            "SELECT request FROM runs WHERE id=?", (record["run_id"],)
        ).fetchone()
        return record, json.loads(request[0])

    def _claim_cpus(self, record, engine, capacity, occupied):
        run_id = record["run_id"]
        row = self.db.execute(
            "SELECT cpus, engine FROM cpu_claims WHERE run_id=?", (run_id,)
        ).fetchone()
        if row is None:
            # Queued submissions accepted before CPU accounting lack a stored cost.
            pinned = record["input"]
            snapshot = self.state / "snapshots" / pinned["snapshot_id"]
            verify_snapshot(snapshot, pinned["digest"])
            store = self.action_store()
            with store.guard:
                planned = plan_snapshot(snapshot, pinned["job_id"], action_store=store)
            if planned["digest"] != pinned["plan_digest"]:
                raise cpu_budget.BudgetError("queued plan changed before CPU admission")
            cost = cpu_budget.job_cpus(planned["plan"]["jobs"])
            with self.db:
                self.db.execute("INSERT INTO cpu_claims(run_id, cpus) VALUES (?,?)", (run_id, cost))
        else:
            cost = row["cpus"]
            if row["engine"] is not None and row["engine"] != engine:
                raise cpu_budget.BudgetError("Docker engine changed during CPU admission")
        if cost > capacity:
            raise cpu_budget.BudgetError(
                f"job needs {cost} CPUs but the Docker host budget is {capacity}"
            )
        if len(occupied) + cost > capacity:
            return False
        # Persist intent before the first daemon write. Restart can recover even
        # a partial allocation made before the queued-to-running transaction.
        with self.db:
            self.db.execute("UPDATE cpu_claims SET engine=? WHERE run_id=?", (engine, run_id))
        if cpu_budget.reserve_cpus(run_id, cost, capacity, occupied):
            return True
        with self.db:
            self.db.execute("UPDATE cpu_claims SET engine=NULL WHERE run_id=?", (run_id,))
        return False

    def _release_cpu_claim(self, record):
        run_id = record["run_id"]
        row = self.db.execute("SELECT engine FROM cpu_claims WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            return
        if row["engine"] is not None:
            engine, _ = cpu_budget.host_budget()
            if engine != row["engine"]:
                raise cpu_budget.BudgetError("Docker engine changed before CPU release")
            cpu_budget.release_cpus(run_id)
        with self.db:
            self.db.execute("DELETE FROM cpu_claims WHERE run_id=?", (run_id,))
        self.cpu_poll_after = 0

    def _finish_fixture(self, record, request):
        interrupted = self.stop.wait(request["fixture"]["delay_ms"] / 1000)
        with self.guard, self.db:
            record = self.get(record["run_id"])
            if record["state"] in TERMINAL:
                return
            if interrupted:
                record.update(
                    state="lost",
                    error={
                        "kind": "WORKER_INTERRUPTED",
                        "message": "worker stopped during execution",
                    },
                )
            else:
                code = request["fixture"]["exit_code"]
                record.update(state="succeeded" if code == 0 else "failed", exit_code=code)
                self.db.execute(
                    "UPDATE runs SET log=? WHERE id=?",
                    (request["fixture"]["output"].encode(), record["run_id"]),
                )
            record.update(finished_at=now(), cleanup="confirmed_no_external_resources")
            self.save(record)
            self._release_finished_attempt(record)
            self._emit_run_finished(record, request)

    def _fail_unclaimed(self, record, message="queued run is not executable"):
        record.update(
            state="failed",
            exit_code=None,
            started_at=now(),
            finished_at=now(),
            attempt_id=str(uuid.uuid4()),
            error={"kind": "SETUP_FAILED", "message": message[:512]},
            cleanup="confirmed_no_external_resources",
        )
        with self.db:
            self.save(record)
        self._release_finished_attempt(record)
        self._emit_run_finished(record)

    def _execute_workflow(self, record, request, lease):
        attempt_root = Path(self.state) / "attempts" / record["attempt_id"]
        try:
            if self._blocked_attempt(record.get("attempt_id")):
                self._refuse_reused_attempt(record)
                return
            try:
                outcome = self._run_accepted(record, request, lease)
            except _Abandoned:
                self._remove_workspace(attempt_root)
                return
            except Exception as exc:
                name = lease.snapshot()[1]
                if name and owned_container_present(name):
                    self._commit_lost(record, name)
                    return
                message = (
                    _error_text(exc)
                    if isinstance(
                        exc,
                        RunError
                        | AttemptError
                        | VerifyError
                        | PlanError
                        | OSError
                        | UnicodeError
                        | ValueError,
                    )
                    else "workflow attempt could not be prepared"
                )
                _note_setup_failure(exc)
                self._finish_setup_failure(record["run_id"], message)
                return
            self._finish_workflow(record["run_id"], outcome)
        finally:
            with self.guard:
                current = self.get(record["run_id"])
                if current["state"] in TERMINAL:
                    self.live.pop(record["run_id"], None)
                    if current["cleanup"] == "confirmed_no_external_resources":
                        self._release_cpu_claim(current)

    def job_token_config(self):
        """Return mint settings when --app-key is set. This does not open the key."""

        if not isinstance(self.app_key, str) or self.app_key == "":
            return None
        return JobTokenConfig(
            self.app_key,
            self.api_base,
            state_dir=self.state,
            repository_root=self.repository,
            github_repository=self.github_repository,
            key_dir=self.key_dir,
        )

    def _run_accepted(self, record, request, owner=None):
        # Preparation shares the admission budget and action store. Check and
        # materialize under one guard, then release it before container execution.
        with self.guard:
            pinned = record["input"]
            event = request["event"]
            event_digest = hashlib.sha256(canonical(event).encode("ascii")).hexdigest()
            if event_digest != pinned["event_digest"]:
                raise RunError("SETUP_FAILED", "event digest does not match the accepted event")
            image = pinned["image_reference"]
            if not isinstance(image, str) or not (
                _IMAGE_ID.fullmatch(image) or _IMAGE_REF.fullmatch(image)
            ):
                raise RunError("SETUP_FAILED", "image is not pinned by digest")
            if "sha256:" + image.rsplit("sha256:", 1)[1] != pinned["image_digest"]:
                raise RunError("SETUP_FAILED", "image digest does not match the accepted pin")
            snapshot = Path(self.state) / "snapshots" / pinned["snapshot_id"]
            manifest = verify_snapshot(snapshot, pinned["digest"])
            if (
                manifest.get("workflow") != pinned["workflow"]
                or manifest.get("workflow_digest") != pinned["workflow_digest"]
            ):
                raise RunError(
                    "SETUP_FAILED", "snapshot workflow does not match the accepted digest"
                )
            store = self.action_store()
            with store.guard:
                planned = plan_snapshot(snapshot, pinned["job_id"], action_store=store)
            if planned["digest"] != pinned["plan_digest"]:
                raise RunError("SETUP_FAILED", "planned digest does not match the accepted plan")
            if self._abandoned(record["run_id"]):
                raise _Abandoned()
            attempts = Path(self.state) / "attempts"
            if attempts.is_symlink():
                raise RunError("SETUP_FAILED", "attempt directory is not accepted")
            attempts.mkdir(mode=0o700, exist_ok=True)
            os.chmod(attempts, 0o700)
            try:
                reserve = usage(snapshot)
            except OSError as exc:
                self._note_refusal("snapshot could not be measured", 0, exc)
                raise RunError("SETUP_FAILED", _STORAGE_FULL) from exc
            # The snapshot is already in the state total. Reserve another copy
            # for the attempt workspace. Do not delete the snapshot or other evidence.
            if self._over_budget(reserve):
                raise RunError("SETUP_FAILED", _STORAGE_FULL)
            attempt_root = attempts / record["attempt_id"]
            workspace = attempt_root / "workspace"
            try:
                attempt_root.mkdir(mode=0o700)
            except FileExistsError as exc:
                raise RunError("SETUP_FAILED", "attempt directory is not accepted") from exc
            try:
                os.chmod(attempt_root, 0o700)
                self.state_usage.add(attempt_root)
                materialize_attempt(snapshot, pinned["digest"], workspace)
                self.state_usage.sync_path(attempt_root)
            except Exception:
                self._remove_workspace(attempt_root)
                raise
            if self._abandoned(record["run_id"]):
                raise _Abandoned()
            try:
                actions_root = stage_node24_actions(
                    planned["plan"],
                    store,
                    attempt_root / "actions",
                    self._over_budget,
                )
            except ActionStorageFull as exc:
                raise RunError("SETUP_FAILED", _STORAGE_FULL) from exc
            except ActionUnavailable as exc:
                message = (
                    "action directory changed"
                    if str(exc) == "action directory changed"
                    else "action repository could not be fetched"
                )
                raise RunError("SETUP_FAILED", message) from exc
            if actions_root is not None:
                self.state_usage.sync_path(attempt_root)
            event_name = request.get("event_name") if isinstance(request, dict) else None
        # The admission checks above only bound the attempt before it starts.
        # The watch stops the owned container when the state grows past the
        # budget mid-run. The final check closes the race where the last
        # bytes land after the last poll.
        cache_mount = self._acquire_package_cache(event, event_name, record, pinned["image_digest"])
        compiler_dir = self._begin_compiler_job(cache_mount)
        merge_compiler = False
        watch = _BudgetWatch(self, owner).start()
        run_id = record["run_id"]
        repository = _event_repository(event)

        def _on_run_event(event_type, data):
            if event_type == "log.line":
                self.events.emit_log_line(
                    run_id=run_id,
                    repository=repository,
                    job_id=data.get("job_id"),
                    step_index=data.get("step_index"),
                    step_name=data.get("step_name"),
                    stream=data.get("stream", "stdout"),
                    line=data.get("line", ""),
                )
            else:
                self.events.publish(
                    event_type,
                    run_id=run_id,
                    repository=repository,
                    data=data,
                )

        try:
            outcome = run_job(
                snapshot,
                pinned["digest"],
                workspace,
                planned["plan"],
                image,
                event,
                owner=owner,
                network=self.network,
                docker_socket=self.docker_socket,
                passwordless_sudo=self.passwordless_sudo,
                job_privileges=self.job_privileges,
                event_name=event_name,
                node24=(
                    None if self.node24 is None else (self.node24["root"], self.node24["digest"])
                ),
                actions=actions_root,
                runner_image=self.runner_image_digest,
                secrets=(
                    None
                    if not self.secrets
                    else SecretAccess(
                        self.github_repository,
                        self.secret_refs,
                        self.secret_pushers,
                    )
                ),
                job_token=self.job_token_config(),
                oidc=(
                    None
                    if self.oidc is None
                    else OidcRun(
                        self.oidc,
                        run_id=record["run_id"],
                        attempt=1,
                        untrusted_override=record.get("untrusted_override") is True,
                    )
                ),
                package_cache=cache_mount,
                compiler_cache=None if compiler_dir is None else self.compiler_cache,
                compiler_dir=compiler_dir,
                on_event=_on_run_event,
            )
            # Entries from a run that was cancelled or timed out may be half
            # written, so only a run that ended by itself adds to the unit.
            merge_compiler = outcome.get("status") in ("succeeded", "failed") and not watch.exceeded
        finally:
            watch.join()
            self._finish_compiler_job(cache_mount, compiler_dir, merge_compiler)
            if cache_mount is not None:
                self.package_cache.release(cache_mount)
                with contextlib.suppress(OSError):
                    self.state_usage.sync_path(self.package_cache.root)
        if watch.exceeded or self._runtime_over_budget():
            raise RunError("SETUP_FAILED", _STORAGE_FULL)
        return outcome

    def _abandoned(self, run_id):
        with self.guard:
            return self.get(run_id)["state"] in TERMINAL

    def _caller_cancel_pending(self, run_id):
        lease = self.live.get(run_id)
        return lease is not None and lease.cancelled()

    def _finish_setup_failure(self, run_id, message):
        while True:
            with self.guard, self.db:
                current = self.get(run_id)
                if current["state"] in TERMINAL:
                    return
                if not self._caller_cancel_pending(run_id):
                    self._publish_artifacts(current)
                    current.update(
                        state="failed",
                        exit_code=None,
                        finished_at=now(),
                        error={"kind": "SETUP_FAILED", "message": message[:512]},
                        cleanup="confirmed_no_external_resources",
                    )
                    self.save(current)
                    self._delete_ownership(current.get("attempt_id"))
                    self._release_finished_attempt(current)
                    self._emit_run_finished(current)
                    return
            # The cancel commit takes the lock after the stop. Wait without
            # holding it so that commit can land before another job starts.
            if self.stop.wait(0.01):
                return

    def _finish_workflow(self, run_id, outcome):
        while True:
            with self.guard, self.db:
                current = self.get(run_id)
                if current["state"] in TERMINAL:
                    return
                if not self._caller_cancel_pending(run_id):
                    self._save_workflow_outcome(run_id, current, outcome)
                    return
            if self.stop.wait(0.01):
                return

    def _save_workflow_outcome(self, run_id, current, outcome):
        missing = self._publish_artifacts(current, outcome.get("uploads"))
        steps = _public_steps(outcome["steps"])
        exit_code = outcome["exit_code"]
        image_ok = outcome["image_digest"] == current["input"]["image_digest"]
        if outcome["status"] == "cancelled" and image_ok:
            current.update(
                state="cancelled",
                exit_code=None,
                error=None,
                cancel_requested=False,
                steps=steps,
            )
        elif missing and outcome["status"] == "succeeded" and exit_code == 0 and image_ok:
            current.update(
                state="failed",
                exit_code=None,
                error={
                    "kind": "STEP_FAILED",
                    "message": f"selected artifact file is missing: {missing[0]}"[:512],
                },
                steps=steps,
            )
        elif outcome["status"] == "succeeded" and exit_code == 0 and image_ok:
            current.update(state="succeeded", exit_code=0, error=None, steps=steps)
        elif type(exit_code) is int and 1 <= exit_code <= 255 and image_ok:
            current.update(state="failed", exit_code=exit_code, error=None, steps=steps)
        else:
            current.update(
                state="failed",
                exit_code=None,
                error={
                    "kind": "SETUP_FAILED" if not image_ok else "STEP_FAILED",
                    "message": _step_failure_message(outcome, image_ok)[:512],
                },
                steps=steps,
            )
        if "node24" in outcome:
            current["node24"] = outcome["node24"]
        stored_revocations = public_token_revocation(outcome.get("token_revocation"))
        if stored_revocations:
            current["token_revocation"] = stored_revocations
        current.update(finished_at=now(), cleanup="confirmed_no_external_resources")
        self.db.execute(
            "UPDATE runs SET log=? WHERE id=?",
            (_workflow_log(outcome["steps"]), run_id),
        )
        self.save(current)
        self._delete_ownership(current.get("attempt_id"))
        self._release_finished_attempt(current)
        self._emit_run_finished(current)

    def _release_finished_attempt(self, record):
        """Remove a finished attempt directory. The run record stays.

        An unresolved container cleanup keeps its directory. Snapshots stay.
        """

        if record.get("state") not in TERMINAL:
            return
        if record.get("cleanup") != "confirmed_no_external_resources":
            return
        attempt_id = record.get("attempt_id")
        if not _ATTEMPT_ID.fullmatch(attempt_id or ""):
            return
        self._remove_workspace(Path(self.state) / "attempts" / attempt_id)

    def _reclaim_terminal_attempts(self):
        """Drop finished attempt directories so a later submission can fit."""

        with self.db:
            rows = self.db.execute("SELECT record FROM runs").fetchall()
        for (raw,) in rows:
            record = json.loads(raw)
            self._release_finished_attempt(record)

    def _folder_protected(self, record):
        if record.get("state") not in {"succeeded", "failed", "cancelled"}:
            return True
        if record.get("cleanup") != "confirmed_no_external_resources":
            return True
        # A workflow run's snapshot is read again when its terminal status is
        # posted. Keep it until a final post or missing-evidence disposition.
        if (record.get("input") or {}).get("kind") == "workflow_job":
            return not self._reporting_finished(record["run_id"])
        return False

    def _reporting_finished(self, run_id):
        states = sorted(TERMINAL_STATUS)
        marks = ", ".join("?" for _ in states)
        row = self.db.execute(
            f"SELECT 1 FROM status_posts WHERE run_id=? AND state IN ({marks}) LIMIT 1",
            (run_id, *states),
        ).fetchone()
        return (
            row is not None
            or self.db.execute(
                "SELECT 1 FROM reporting_dispositions WHERE run_id=? LIMIT 1", (run_id,)
            ).fetchone()
            is not None
        )

    def _folder_names(self, records):
        snapshots = set()
        attempts = set()
        for record in records:
            snapshot_id = (record.get("input") or {}).get("snapshot_id")
            if isinstance(snapshot_id, str) and _ATTEMPT_ID.fullmatch(snapshot_id):
                snapshots.add(snapshot_id)
            attempt_id = record.get("attempt_id")
            if isinstance(attempt_id, str) and _ATTEMPT_ID.fullmatch(attempt_id):
                attempts.add(attempt_id)
        return snapshots, attempts

    def _delete_finished_folders(self, records, drop_ids):
        kept = [record for record in records if record.get("run_id") not in drop_ids]
        dropped = [record for record in records if record.get("run_id") in drop_ids]
        keep_snapshots, keep_attempts = self._folder_names(kept)
        drop_snapshots, drop_attempts = self._folder_names(dropped)
        for name in drop_snapshots - keep_snapshots:
            self._drop_snapshot(name)
        for name in drop_attempts - keep_attempts:
            self._remove_workspace(Path(self.state) / "attempts" / name)

    def _prune_finished_run_folders(self, incoming):
        """Remove finished run folders. In-flight runs and their folders stay.

        A finished folder is past retention at 90 days or beyond the newest
        100. When the disk budget still would not fit `incoming`, the oldest
        remaining finished folders go first. Run records and keys stay.
        """

        records = self._records()
        eligible = []
        for record in records:
            stamp = _finished_stamp(record.get("finished_at"))
            if self._folder_protected(record) or stamp is None:
                continue
            eligible.append((stamp, record))
        eligible.sort(key=lambda item: item[0])
        current = datetime.now(UTC)
        newest = {record["run_id"] for _stamp, record in eligible[-self.finished_folder_count :]}
        drop_ids = set()
        keep = []
        for stamp, record in eligible:
            age = (current - stamp).total_seconds()
            expired = age >= FINISHED_RUN_FOLDER_SECONDS or record["run_id"] not in newest
            if expired:
                drop_ids.add(record["run_id"])
            else:
                keep.append(record)
        self._delete_finished_folders(records, drop_ids)
        used = self.state_usage.total
        for record in keep:
            if used + incoming <= self.disk_budget:
                return
            drop_ids.add(record["run_id"])
            self._delete_finished_folders(records, drop_ids)
            used = self.state_usage.total

    def _remove_workspace(self, workspace):
        attempts = Path(self.state) / "attempts"
        try:
            if workspace.is_symlink() or workspace.parent != attempts or not workspace.is_dir():
                return
            self.state_usage.remove(workspace)
            shutil.rmtree(workspace)
            self.state_usage.sync_parent_directories(workspace)
        except OSError:
            self.state_usage.sync_path(workspace)
            return

    def _cancel_running_workflow(self, record):
        """Stop the owned container, then commit cancelled only if it is gone.

        The worker lock covers the commit, not the stop. The commit reads the
        record again under that lock and leaves a terminal state that has
        already been committed. A finish that arrives after caller cancel is
        marked does not replace the still-running record. Waiting for the
        container name uses the existing 60 second docker create timeout,
        not a new limit. The stop uses the grace in `_stop_container`.
        The run thread closes the lease after service containers and the
        owned network are gone. Waiting for that close reuses the 60 second
        docker create timeout. It is not a new limit.
        """

        with self.guard:
            current = self.get(record["run_id"])
            if current["state"] in TERMINAL:
                return current
            lease = self.live.get(current["run_id"])
            if lease is None:
                return self._commit_lost(current, None)
            phase, _name, _docker = lease.request_cancel()
            if phase == "idle":
                return self._commit_cancelled(current)
        if phase == "creating":
            lease.wait_until_published(60)
        return self._stop_and_commit(current, lease)

    def _stop_and_commit(self, record, lease):
        if not lease.removed():
            lease.stop()
        if lease.snapshot()[0] != "closed":
            lease.wait_closed(60)
        if not lease.removed():
            lease.stop()
        if lease.removed():
            return self._commit_cancelled(record)
        _phase, name, _docker, _cancel = lease.snapshot()
        return self._commit_lost(record, name)

    def _commit_cancelled(self, record):
        with self.guard, self.db:
            current = self.get(record["run_id"])
            if current["state"] in TERMINAL:
                self.live.pop(current["run_id"], None)
                return current
            self._publish_artifacts(current)
            current.update(
                state="cancelled",
                cancel_requested=True,
                exit_code=None,
                error=None,
                finished_at=now(),
                cleanup="confirmed_no_external_resources",
            )
            self.save(current)
            self.live.pop(current["run_id"], None)
            self._delete_ownership(current.get("attempt_id"))
            self._release_finished_attempt(current)
            self._emit_run_finished(current)
            return current

    def _commit_lost(self, record, container_name):
        with self.guard, self.db:
            current = self.get(record["run_id"])
            if current["state"] in TERMINAL:
                self.live.pop(current["run_id"], None)
                return current
            self._publish_artifacts(current)
            current.update(
                state="lost",
                cancel_requested=True,
                exit_code=None,
                finished_at=now(),
                error={
                    "kind": "WORKER_INTERRUPTED",
                    "message": "owned container cleanup was not confirmed",
                },
                cleanup="unresolved",
            )
            self.save(current)
            self.live.pop(current["run_id"], None)
            self.unresolved[current.get("attempt_id") or current["run_id"]] = container_name
            self._emit_run_finished(current)
            return current

    def submit_workflow(self, p):
        fields(
            p,
            ("version", "submission_key", "workflow", "job_id", "event"),
            (
                "image",
                "event_name",
                "activity_type",
                "changed_files",
                "commit_count",
                "diff_unavailable",
                "untrusted_override",
                "untrusted_reason",
            ),
        )
        key = p["submission_key"]
        if not utf8_string(key, 1, 128):
            invalid("submission_key must be a UTF-8 string of 1 to 128 characters")
        if not utf8_string(p["workflow"], 1, 1024) or not utf8_string(p["job_id"], 1, 128):
            invalid("workflow and job_id must be UTF-8 strings within their limits")
        if "event_name" in p and (
            not utf8_string(p["event_name"], 1, 128)
            or "\0" in p["event_name"]
            or "\n" in p["event_name"]
            or "\r" in p["event_name"]
        ):
            invalid("event_name must be a UTF-8 string of 1 to 128 characters")
        if "activity_type" in p and (
            not utf8_string(p["activity_type"], 1, 128)
            or "\0" in p["activity_type"]
            or "\n" in p["activity_type"]
            or "\r" in p["activity_type"]
        ):
            invalid("activity_type must be a UTF-8 string of 1 to 128 characters")
        if "changed_files" in p:
            files = p["changed_files"]
            if not isinstance(files, list) or len(files) > MAX_CHANGED_FILES:
                invalid("changed_files must be a list of at most 10000 paths")
            for path in files:
                if (
                    not utf8_string(path, 1, MAX_PATH_LENGTH)
                    or "\0" in path
                    or "\n" in path
                    or "\r" in path
                    or path.startswith("/")
                ):
                    invalid("changed_files entries must be relative paths")
        if "commit_count" in p:
            integer(p["commit_count"], 0, 1_000_000_000, "commit_count")
        if "diff_unavailable" in p and type(p["diff_unavailable"]) is not bool:
            invalid("diff_unavailable must be a boolean")
        if "untrusted_override" in p or "untrusted_reason" in p:
            if p.get("untrusted_override") is not True:
                invalid("untrusted_override must be true")
            reason = p.get("untrusted_reason")
            if (
                not isinstance(reason, str)
                or not utf8_string(reason, 1, 256)
                or any(character in reason for character in "\0\r\n")
            ):
                invalid("untrusted_reason must name why the run was overridden")
        if "image" in p:
            if not isinstance(p["image"], str) or not (
                _IMAGE_ID.fullmatch(p["image"]) or _IMAGE_REF.fullmatch(p["image"])
            ):
                invalid("image is not pinned by digest")
        elif self.runner_image is None:
            invalid("image is not pinned by digest")
        try:
            event_text = canonical(p["event"])
        except (TypeError, ValueError, UnicodeError):
            invalid("event input is not accepted")
        submitted = {
            "version": 1,
            "workflow": p["workflow"],
            "job_id": p["job_id"],
            "event": p["event"],
        }
        if "image" in p:
            submitted["image"] = p["image"]
        if "event_name" in p:
            submitted["event_name"] = p["event_name"]
        normalized = canonical(submitted)
        existing = self.db.execute(
            "SELECT request, record FROM runs WHERE submission_key=?", (key,)
        ).fetchone()
        if existing:
            if existing[0] != normalized:
                raise Fault("IDEMPOTENCY_CONFLICT", _conflict_message(existing[0], normalized))
            return json.loads(existing[1])
        if self.stop.is_set() or self.execution_error is not None:
            raise Fault(
                "WORKER_NOT_READY",
                "worker cannot accept new execution; inspect worker.describe",
            )
        # This process refuses every new workflow attempt while its unresolved
        # map is non-empty. The same key still returns its original run above.
        # Development fixtures do not use this gate. Restart does not keep
        # this map. It blocks only an
        # attempt that would reuse a retained container name or workspace.
        if conflicts_with_unresolved(self.unresolved):
            raise Fault(
                "WORKER_NOT_READY",
                "an unresolved owned container blocks a new attempt",
            )
        expected_commit = (
            p["event"]["after"]
            if p.get("event_name") in ("push", "pull_request")
            and isinstance(p["event"], dict)
            and isinstance(p["event"].get("after"), str)
            and _STATUS_SHA.fullmatch(p["event"]["after"])
            else None
        )
        try:
            capture = SourceCapture(self.repository, self.state)
            with capture.prepare(p["workflow"]) as prepared:
                if expected_commit is not None and prepared.base != expected_commit:
                    raise Fault(
                        "SOURCE_UNSTABLE",
                        "repository HEAD does not match the submitted commit",
                    )
                try:
                    if p.get("event_name") in (
                        "push",
                        "pull_request",
                        "schedule",
                        "workflow_dispatch",
                    ) and not self._event_triggered(p, prepared.path):
                        return {"triggered": False}
                except Fault:
                    raise
                queued = self.db.execute(
                    "SELECT count(*) FROM runs WHERE json_extract(record, '$.state')='queued'"
                ).fetchone()[0]
                if queued >= MAX_QUEUE:
                    raise Fault("QUEUE_FULL", "queued run limit reached")
                store = self.action_store()
                with store.guard:
                    return self._plan_and_accept(p, key, normalized, event_text, prepared, store)
        except CaptureError as exc:
            self._capture_fault(exc)

    def _event_triggered(self, p, snapshot):
        try:
            on = workflow_on(snapshot_workflow_bytes(snapshot))
        except PlanError as exc:
            raise self._plan_fault(exc) from exc
        except (OSError, UnicodeError, ValueError):
            raise Fault("INVALID_PARAMS", "workflow snapshot could not be planned") from None
        return submission_triggered(
            on,
            p["event_name"],
            p["event"],
            p.get("activity_type"),
            p.get("changed_files", []),
            p.get("commit_count"),
            p.get("diff_unavailable", False),
        )

    def _plan_and_accept(self, p, key, normalized, event_text, prepared, store):
        """Plan once, copy history before publish, then accept that plan."""

        try:
            store.begin()
        except OSError as exc:
            raise Fault("INVALID_PARAMS", "workflow snapshot could not be planned") from exc
        try:
            try:
                planned = plan_snapshot(prepared.path, p["job_id"], action_store=store)
            except PlanError as exc:
                raise self._plan_fault(exc) from exc
            except (OSError, UnicodeError, ValueError) as exc:
                raise Fault("INVALID_PARAMS", "workflow snapshot could not be planned") from exc
            if plan_needs_history(planned["plan"]):
                try:
                    prepared.add_history()
                except CaptureError as exc:
                    self._capture_fault(exc)
            captured = prepared.publish()
            snapshot = Path(self.state) / "snapshots" / captured["snapshot_id"]
            self.state_usage.add(snapshot)
            return self._accept_planned(
                p, key, normalized, event_text, snapshot, captured, store, planned
            )
        finally:
            if store.is_open:
                store.rollback()

    def _accept_planned(
        self, p, key, normalized, event_text, snapshot, captured, store, planned=None
    ):
        if planned is None:
            try:
                store.begin()
            except OSError as exc:
                self._drop_snapshot(captured["snapshot_id"])
                raise Fault("INVALID_PARAMS", "workflow snapshot could not be planned") from exc
        try:
            try:
                manifest = verify_snapshot(snapshot, captured["digest"])
                if planned is None:
                    planned = plan_snapshot(snapshot, p["job_id"], action_store=store)
            except VerifyError as exc:
                raise Fault("INTERNAL_ERROR", "captured snapshot failed verification") from exc
            except PlanError as exc:
                raise self._plan_fault(exc) from exc
            except (OSError, UnicodeError, ValueError) as exc:
                raise Fault("INVALID_PARAMS", "workflow snapshot could not be planned") from exc
            # This process is the engine that would run the job. Refuse a
            # plan it is too old to accept before the run is stored.
            floor = assess(planned["plan"], __version__)
            if not floor["ok"]:
                raise Fault("CAPABILITY_UNSUPPORTED", floor["message"][:512])
            if "image" in p:
                image = p["image"]
            else:
                _require_ubuntu_latest(planned["plan"])
                image = self.runner_image
            image_digest = "sha256:" + image.rsplit("sha256:", 1)[1]
            record = {
                "run_id": str(uuid.uuid4()),
                "worker_id": self.worker_id,
                "submission_key": key,
                "state": "queued",
                "exit_code": None,
                "input": {
                    "kind": "workflow_job",
                    "digest": captured["digest"],
                    "snapshot_id": captured["snapshot_id"],
                    **(
                        {"tested_commit": p["event"]["after"]}
                        if isinstance(p["event"], dict)
                        and isinstance(p["event"].get("after"), str)
                        and _STATUS_SHA.fullmatch(p["event"]["after"])
                        else {}
                    ),
                    "workflow": manifest["workflow"],
                    "workflow_digest": captured["workflow_digest"],
                    "plan_digest": planned["digest"],
                    "job_id": p["job_id"],
                    "event_digest": hashlib.sha256(event_text.encode("ascii")).hexdigest(),
                    "image_digest": image_digest,
                    "image_reference": image,
                },
                "backend": {"name": "workflow", "version": __version__},
                "compatibility_notes": [
                    "The selected closure runs one job at a time in one caller-pinned container. Matrix combinations and reusable workflows share that container and run one at a time.",
                    "Step if, job needs, job outputs, environment files, local composites, job matrices, and reusable workflows are evaluated. Secrets are not passed. A node24 main and post run. pre, node20, and Docker are unclaimed. Services do not receive the engine socket.",
                    "A remote action pinned by a 40-character commit SHA is fetched with Git and no credential. Composite run steps execute. A node24 main and its post run from a copy in the attempt. pre, node20, and Docker stay rejected.",
                ],
                "accepted_at": now(),
                "started_at": None,
                "finished_at": None,
                "attempt_id": None,
                "cancel_requested": False,
                "error": None,
                "cleanup": "not_started",
            }
            if p.get("untrusted_override") is True:
                record["untrusted_override"] = True
                record["untrusted_reason"] = p["untrusted_reason"]
            rule = test_policy.select(
                _event_repository(p["event"]),
                record["input"],
                planned["plan"],
                datetime.now(UTC).date(),
            )
            if rule:
                record["test_policy"] = rule
            actions = remote_action_records(planned["plan"])
            if actions:
                record["input"]["actions"] = actions
            try:
                groups = resolve_groups(
                    planned["plan"], p["event"], p.get("event_name"), p["workflow"]
                )
            except ExprError as exc:
                raise Fault("INVALID_PARAMS", str(exc)[:512]) from exc
            if groups:
                record["concurrency"] = groups
                record["compatibility_notes"] = [
                    *record["compatibility_notes"],
                    _CONCURRENCY_NOTE,
                ]
            try:
                reserve = usage(snapshot)
            except OSError:
                raise Fault("STORAGE_FULL", _STORAGE_FULL) from None
            # usage(state) already includes this snapshot and any action
            # stored for it. Reserve the same snapshot size again for the
            # later attempt workspace, plus the queued row.
            reserve += len(normalized.encode()) + len(canonical(record).encode())
            if self._over_budget(reserve):
                raise Fault("STORAGE_FULL", _STORAGE_FULL)
            running_ids = []
            try:
                with self.db:
                    self.db.execute(
                        "INSERT INTO runs(id, submission_key, request, record, log) VALUES (?, ?, ?, ?, ?)",
                        (record["run_id"], key, normalized, canonical(record), b""),
                    )
                    self.db.execute(
                        "INSERT INTO cpu_claims(run_id, cpus) VALUES (?,?)",
                        (record["run_id"], cpu_budget.job_cpus(planned["plan"]["jobs"])),
                    )
                    if groups:
                        running_ids = self._apply_concurrency(record)
            except sqlite3.IntegrityError:
                existing = self.db.execute(
                    "SELECT request, record FROM runs WHERE submission_key=?", (key,)
                ).fetchone()
                if existing and existing[0] == normalized:
                    return json.loads(existing[1])
                raise Fault(
                    "IDEMPOTENCY_CONFLICT",
                    _conflict_message(existing[0] if existing else None, normalized),
                ) from None
            self._sync_state_files()
            store.commit()
            self._pending_concurrency_cancels.extend(running_ids)
            self._wake_queue()
            return record
        finally:
            if store.is_open:
                self._drop_snapshot(captured["snapshot_id"])
                store.rollback()

    @staticmethod
    def _capture_fault(exc):
        message = str(exc)[:512]
        if exc.kind == "CAPABILITY_UNSUPPORTED":
            raise Fault("CAPABILITY_UNSUPPORTED", message) from exc
        if exc.kind == "SOURCE_UNSTABLE":
            raise Fault("SOURCE_UNSTABLE", message) from exc
        if exc.kind == "STORAGE_FULL":
            raise Fault("STORAGE_FULL", _STORAGE_FULL) from exc
        raise Fault("INVALID_PARAMS", message) from exc

    def action_store(self):
        if self._action_store is None:
            self._action_store = ActionStore(
                self.state,
                self.action_remote,
                lambda: self.disk_budget,
                usage_tracker=self.state_usage,
            )
        return self._action_store

    @staticmethod
    def _plan_fault(exc):
        if exc.kind == "CAPABILITY_UNSUPPORTED":
            return Fault("CAPABILITY_UNSUPPORTED", str(exc)[:512])
        if exc.kind == "ACTION_UNAVAILABLE":
            return Fault("ACTION_UNAVAILABLE", str(exc)[:512])
        if exc.kind == "STORAGE_FULL":
            return Fault("STORAGE_FULL", _STORAGE_FULL)
        return Fault("INVALID_PARAMS", str(exc)[:512])

    def _over_budget(self, incoming):
        """Return whether `incoming` still exceeds the budget after cleanup.

        Confirmed terminal attempt directories are removed only when the
        submission would not fit. Age and count retention run either way.
        """

        try:
            self._sync_state_files()
        except OSError as exc:
            self._note_refusal("state files could not be read", incoming, exc)
            return True
        self._prune_package_cache()
        if self._usage_fits(incoming):
            self._prune_finished_run_folders(0)
            return False
        # The running total can charge an inode twice after a refresh sees
        # staging bytes that a later add measures again. Re-measure before
        # deleting finished folders or refusing the attempt.
        try:
            self.state_usage.refresh()
        except OSError as exc:
            self._note_refusal("state could not be measured", incoming, exc)
            return True
        if self._usage_fits(incoming):
            self._prune_finished_run_folders(0)
            return False
        self._reclaim_terminal_attempts()
        self._prune_finished_run_folders(incoming)
        self._reclaim_package_cache(incoming)
        refused = not self._usage_fits(incoming)
        if refused:
            self._note_refusal("state would exceed the budget", incoming)
        return refused

    def _acquire_package_cache(self, event, event_name, record, image_digest):
        """Return the cache this run may use, or None.

        The stored event, the operator's override and the pinned image decide,
        never the job. A cache that cannot be prepared costs the run nothing
        but the cache.
        """

        if self.package_cache is None:
            return None
        namespace = namespace_for(
            event,
            event_name,
            self.cache_repository,
            record.get("untrusted_override") is True,
            self.secret_refs or (),
        )
        image = image_key(image_digest)
        if namespace is None or image is None:
            return None
        try:
            return self.package_cache.acquire(namespace, image, repository_id(event))
        except OSError:
            return None

    def _begin_compiler_job(self, mount):
        """Return the job's private compiler cache directory, or None for no compiler cache."""

        if mount is None or self.compiler_cache is None:
            return None
        try:
            return self.package_cache.begin_compiler_job(mount)
        except OSError:
            return None

    def _finish_compiler_job(self, mount, job_dir, merge):
        if job_dir is None:
            return
        with contextlib.suppress(OSError):
            self.package_cache.finish_compiler_job(mount, job_dir, merge, COMPILER_CACHE_BYTES)

    def _prune_package_cache(self):
        """Remove package cache namespaces nobody used for the maximum age."""

        if self.package_cache is None:
            return
        if self.package_cache.prune():
            self.state_usage.refresh()

    def _reclaim_package_cache(self, incoming):
        """Free the least recently used idle package cache while the state does not fit."""

        if self.package_cache is None:
            return
        while not self._usage_fits(incoming):
            path = self.package_cache.reclaim()
            if path is None:
                return
            try:
                self.state_usage.refresh()
            except OSError:
                return

    def _note_refusal(self, reason, incoming, exc=None):
        """Say on stderr why a storage refusal happened.

        The refusal reply is the same text whether the budget is really
        spent or the state could not be measured, so the operator log
        carries the difference: the sizes, and the errno and path of a
        measuring error.
        """

        detail = ""
        if exc is not None:
            detail = f" errno={exc.errno} path={exc.filename}"
        # The line is only a diagnostic. A sink that is full or closed must
        # not replace the refusal the caller is about to receive.
        with contextlib.suppress(OSError, ValueError):
            print(  # noqa: T201  storage refusal reason on stderr
                f"storage refused: {reason}; incoming={incoming}"
                f" used={self.state_usage.total} budget={self.disk_budget}{detail}",
                file=sys.stderr,
                flush=True,
            )

    def _usage_fits(self, incoming):
        return self.state_usage.total + incoming <= self.disk_budget

    def _storage_report(self):
        return storage_report(self.state_usage.total, self.disk_budget)

    def _runtime_over_budget(self):
        """Return whether the state already exceeds the disk budget.

        Unlike `_over_budget`, this only measures: the budget watch calls it
        while a job runs, so it never reclaims or prunes. An unreadable
        entry fails closed.
        """

        try:
            used = self.state_usage.refresh()
        except OSError as exc:
            self._note_refusal("state could not be measured while a job ran", 0, exc)
            return True
        if used > self.disk_budget:
            self._note_refusal("state exceeds the budget while a job ran", 0)
            return True
        return False

    def _sync_state_files(self):
        self.state_usage.sync_files(
            self.state / name
            for name in (
                "runs.sqlite3",
                "runs.sqlite3-wal",
                "runs.sqlite3-shm",
                "runs.sqlite3-journal",
            )
        )

    def _publish_artifacts(self, record, selections=None):
        """Record files this attempt wrote. A confirmed terminal run then removes the directory.

        `selections` None reads `uploads.json` beside the workspace. A missing
        or unusable file means no names. Paths that are no longer regular
        files are returned and are not inserted.
        """

        if (record.get("input") or {}).get("kind") != "workflow_job":
            return []
        attempt_id = record.get("attempt_id")
        if not attempt_id or not _ATTEMPT_ID.fullmatch(attempt_id):
            return []
        if self.db.execute(
            "SELECT 1 FROM artifacts WHERE run_id=? LIMIT 1", (record["run_id"],)
        ).fetchone():
            return []
        workspace = self.state / "attempts" / attempt_id / "workspace"
        snapshot_id = record["input"].get("snapshot_id")
        if not isinstance(snapshot_id, str) or not _ATTEMPT_ID.fullmatch(snapshot_id):
            return []
        snapshot = self.state / "snapshots" / snapshot_id
        if selections is None:
            selections = load_uploads(workspace.parent / "uploads.json")
        try:
            if (
                workspace.is_symlink()
                or not workspace.is_dir()
                or snapshot.is_symlink()
                or not snapshot.is_dir()
            ):
                return []
            entries, missing = named_manifest(workspace, snapshot, selections)
        except OSError:
            return []
        for entry in entries:
            self.db.execute(
                "INSERT INTO artifacts(id, run_id, path, size, digest, name) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    str(uuid.uuid4()),
                    record["run_id"],
                    entry["path"],
                    entry["size"],
                    entry["digest"],
                    entry.get("name"),
                ),
            )
        return missing

    def _drop_snapshot(self, snapshot_id):
        target = Path(self.state) / "snapshots" / snapshot_id
        if target.is_symlink() or not target.is_dir():
            return
        self.state_usage.remove(target)
        shutil.rmtree(target)
        self.state_usage.sync_parent_directories(target)

    def _journal_fault(self, params, fault):
        if fault.kind not in {
            "QUEUE_FULL",
            "STORAGE_FULL",
            "WORKER_NOT_READY",
            "CAPABILITY_UNSUPPORTED",
            "SOURCE_UNSTABLE",
            "ACTION_UNAVAILABLE",
            "INVALID_PARAMS",
        }:
            return
        self._journal_skip("not_admitted", fault.kind, str(fault), params)

    def _journal_not_triggered(self, params):
        self._journal_skip(
            "skipped",
            "not_triggered",
            "workflow on did not match this event",
            params,
        )

    def _journal_skip(self, outcome, reason, detail, params):
        record = {"at": now(), "outcome": outcome, "reason": reason, "detail": detail}
        if isinstance(params, dict):
            for source, dest in (
                ("submission_key", "submission_key"),
                ("workflow", "workflow"),
                ("job_id", "job_id"),
                ("event_name", "event"),
            ):
                value = params.get(source)
                if isinstance(value, str):
                    record[dest] = value
        with contextlib.suppress(OSError, DiagnoseError):
            append_skip(self.state, record)
            usage = getattr(self, "state_usage", None)
            if usage is not None:
                usage.sync_files(
                    (self.state / "skip-journal.jsonl", self.state / "skip-journal.lock")
                )

    def _submit_dispatch(self, p):
        if isinstance(p, dict) and is_integer(p.get("version")) and int(p["version"]) == 1:
            return self.submit_workflow(p)
        fields(p, ("version", "submission_key", "backend", "fixture"))
        self.version(p)
        if p["backend"] != "development":
            raise Fault(
                "CAPABILITY_UNSUPPORTED", "only explicit development fixtures are supported"
            )
        key = p["submission_key"]
        if not utf8_string(key, 1, 128):
            invalid("submission_key must be a UTF-8 string of 1 to 128 characters")
        fixture = p["fixture"]
        fields(fixture, (), ("exit_code", "delay_ms", "output"))
        fixture = {
            "exit_code": integer(fixture.get("exit_code", 0), 0, 255, "exit_code"),
            "delay_ms": integer(fixture.get("delay_ms", 0), 0, 5000, "delay_ms"),
            "output": fixture.get("output", "development fixture completed\n"),
        }
        if (
            not utf8_string(fixture["output"], 0, MAX_LOG_PAGE)
            or len(fixture["output"].encode()) > MAX_LOG_PAGE
        ):
            invalid("output must be UTF-8 text of at most 65536 bytes")
        normalized = canonical({"backend": "development", "fixture": fixture})
        existing = self.db.execute(
            "SELECT request, record FROM runs WHERE submission_key=?", (key,)
        ).fetchone()
        if existing:
            if existing[0] != normalized:
                raise Fault("IDEMPOTENCY_CONFLICT", _conflict_message(existing[0], normalized))
            return json.loads(existing[1])
        if self.stop.is_set() or self.execution_error is not None:
            raise Fault(
                "WORKER_NOT_READY",
                "worker cannot accept new execution; inspect worker.describe",
            )
        queued = self.db.execute(
            "SELECT count(*) FROM runs WHERE json_extract(record, '$.state')='queued'"
        ).fetchone()[0]
        if queued >= MAX_QUEUE:
            raise Fault("QUEUE_FULL", "queued run limit reached")
        digest = hashlib.sha256(normalized.encode()).hexdigest()
        record = {
            "run_id": str(uuid.uuid4()),
            "worker_id": self.worker_id,
            "submission_key": key,
            "state": "queued",
            "exit_code": None,
            "input": {"kind": "development_fixture", "digest": digest, "snapshot_id": digest},
            "backend": {"name": "development", "version": __version__},
            "compatibility_notes": [
                "Synthetic fixture only; no repository source or workflow execution."
            ],
            "accepted_at": now(),
            "started_at": None,
            "finished_at": None,
            "attempt_id": None,
            "cancel_requested": False,
            "error": None,
            "cleanup": "not_started",
        }
        incoming = (
            len(normalized.encode())
            + len(canonical(record).encode())
            + len(fixture["output"].encode())
        )
        if self._over_budget(incoming):
            raise Fault("STORAGE_FULL", _STORAGE_FULL)
        with self.db:
            self.db.execute(
                "INSERT INTO runs(id, submission_key, request, record, log) VALUES (?, ?, ?, ?, ?)",
                (record["run_id"], key, normalized, canonical(record), b""),
            )
        self._sync_state_files()
        self._wake_queue()
        return record

    def privileges(self):
        """Name each privilege this worker gives a job. An empty list is a sandbox.

        A pull-request trust decision reads this through ``worker.describe``.
        """

        held = []
        if self.network != "none":
            held.append("network")
        if self.docker_socket:
            held.append("docker_socket")
        if self.secrets:
            held.append("secrets")
        if self.app_key is not None:
            held.append("app_key")
        if self.oidc is not None:
            held.append("oidc")
        if self.passwordless_sudo:
            held.append("passwordless_sudo")
        if self.job_privileges:
            held.append("job_privileges")
        return held

    def _archived_logs(self, p, manifest):
        run_id = manifest["record"]["run_id"]
        limit = integer(p.get("limit", MAX_LOG_PAGE), 1, MAX_LOG_PAGE, "limit")
        offset = offset_from(p["cursor"], "logs", run_id) if "cursor" in p else 0
        size = manifest["output_bytes"]
        if offset > size:
            raise Fault("CURSOR_EXPIRED", "cursor exceeds available output")
        data = b""
        if offset < size:
            end = min(size, offset + limit) - 1
            try:
                data = self.archive.get(self.archive.key(run_id, "output.log"), offset, end) or b""
            except ArchiveError as exc:
                raise Fault("RUN_NOT_FOUND", f"archived output could not be read: {exc}") from None
            data = data[: end - offset + 1]
        return {
            "data_base64": base64.b64encode(data).decode(),
            "next_cursor": cursor("logs", run_id, offset + len(data)),
            "end_of_stream": offset + len(data) == size,
        }

    def dispatch(self, method, p):
        if method == "worker.describe":
            fields(p)
            self.runner_image_error = runner_image_readiness(self.runner_image)
            readiness_error = self.execution_error or self.runner_image_error
            described = {
                "protocol_versions": list(PROTOCOL_VERSIONS),
                "worker_id": self.worker_id,
                "repository": self.repository,
                "version": __version__,
                "engine_release": self.engine_manifest,
                "state_format_version": STATE_FORMAT_VERSION,
                "ready": not self.stop.is_set() and readiness_error is None,
                "readiness_error": readiness_error,
                "methods": METHODS,
                "capabilities": [
                    "development.fixture",
                    "run.cancel",
                    "run.logs",
                    "workflow.job",
                ],
                "limits": {
                    "message_bytes": MAX_MESSAGE,
                    "log_page_bytes": MAX_LOG_PAGE,
                    "queued_runs": MAX_QUEUE,
                    "list_page": MAX_LIST_PAGE,
                    "cursor_characters": MAX_CURSOR,
                    "request_id_characters": 128,
                    "fixture_output_bytes": MAX_LOG_PAGE,
                    "fixture_delay_ms": 5000,
                    "submission_key_characters": 128,
                    "json_depth": MAX_JSON_DEPTH,
                },
                "retention": "runs and submission keys retained indefinitely; terminal attempt directories removed",
                "storage": self._storage_report(),
                "log_archive": self._archive_report(),
                "privileges": self.privileges(),
            }
            if self.node24 is not None:
                described["node24"] = {
                    "digest": self.node24["digest"],
                    "mount": _NODE24_MOUNT,
                }
            if self.runner_image_digest is not None:
                described["runner_image"] = self.runner_image_digest
            return described
        if method == "run.submit":
            try:
                result = self._submit_dispatch(p)
            except Fault as fault:
                self._journal_fault(p, fault)
                raise
            if (
                isinstance(result, dict)
                and result.get("triggered") is False
                and "run_id" not in result
            ):
                self._journal_not_triggered(p)
            return result
        if method == "run.get":
            fields(p, ("run_id",))
            try:
                return self.get(p["run_id"])
            except Fault as fault:
                if fault.kind != "RUN_NOT_FOUND":
                    raise
                return self._archived(p["run_id"], fault)["record"]
        if method == "run.cancel":
            fields(p, ("version", "run_id"))
            self.version(p)
            with self.guard:
                record = self.get(p["run_id"])
                if record["state"] in TERMINAL:
                    return record
                if record["state"] == "queued" or record["input"]["kind"] != "workflow_job":
                    return self._commit_cancelled(record)
            return self._cancel_running_workflow(record)
        if method == "run.list":
            fields(p, (), ("cursor", "limit", "state"))
            limit = integer(p.get("limit", 20), 1, MAX_LIST_PAGE, "limit")
            state_filter = p.get("state")
            if state_filter is not None and (
                not isinstance(state_filter, str)
                or state_filter not in TERMINAL | {"queued", "running"}
            ):
                invalid("unknown state filter")
            identity = [self.worker_id, state_filter]
            offset = offset_from(p["cursor"], "runs", identity) if "cursor" in p else 0
            rows = self.db.execute(
                "SELECT sequence, record FROM runs WHERE sequence>? AND (? IS NULL OR json_extract(record, '$.state')=?) ORDER BY sequence LIMIT ?",
                (offset, state_filter, state_filter, limit + 1),
            ).fetchall()
            return {
                "runs": [json.loads(r[1]) for r in rows[:limit]],
                "next_cursor": cursor("runs", identity, rows[limit - 1][0])
                if len(rows) > limit
                else None,
            }
        if method == "run.logs":
            fields(p, ("run_id",), ("cursor", "limit"))
            try:
                record = self.get(p["run_id"])
            except Fault as fault:
                if fault.kind != "RUN_NOT_FOUND":
                    raise
                return self._archived_logs(p, self._archived(p["run_id"], fault))
            limit = integer(p.get("limit", MAX_LOG_PAGE), 1, MAX_LOG_PAGE, "limit")
            offset = offset_from(p["cursor"], "logs", record["run_id"]) if "cursor" in p else 0
            size = self.db.execute(
                "SELECT length(log) FROM runs WHERE id=?", (record["run_id"],)
            ).fetchone()[0]
            if offset > size:
                raise Fault("CURSOR_EXPIRED", "cursor exceeds available output")
            data = (
                self.db.execute(
                    "SELECT substr(log, ?, ?) FROM runs WHERE id=?",
                    (offset + 1, limit, record["run_id"]),
                ).fetchone()[0]
                or b""
            )
            return {
                "data_base64": base64.b64encode(data).decode(),
                "next_cursor": cursor("logs", record["run_id"], offset + len(data)),
                "end_of_stream": record["state"] in TERMINAL and offset + len(data) == size,
            }
        if method == "run.artifacts":
            fields(p, ("run_id",), ("cursor", "limit"))
            record = self.get(p["run_id"])
            if record["input"]["kind"] != "workflow_job":
                raise Fault(
                    "CAPABILITY_UNSUPPORTED", "development fixtures do not publish artifacts"
                )
            limit = integer(p.get("limit", MAX_LIST_PAGE), 1, MAX_LIST_PAGE, "limit")
            offset = offset_from(p["cursor"], "artifacts", record["run_id"]) if "cursor" in p else 0
            total = self.db.execute(
                "SELECT count(*) FROM artifacts WHERE run_id=?", (record["run_id"],)
            ).fetchone()[0]
            if offset > total:
                raise Fault("CURSOR_EXPIRED", "cursor exceeds available artifacts")
            rows = self.db.execute(
                "SELECT id, path, size, digest, name FROM artifacts WHERE run_id=? ORDER BY path LIMIT ? OFFSET ?",
                (record["run_id"], limit + 1, offset),
            ).fetchall()
            page = rows[:limit]
            artifacts = []
            for row in page:
                item = {"id": row[0], "path": row[1], "size": row[2], "digest": row[3]}
                if row[4] is not None:
                    item["name"] = row[4]
                artifacts.append(item)
            return {
                "artifacts": artifacts,
                "next_cursor": cursor("artifacts", record["run_id"], offset + len(page))
                if len(rows) > limit
                else None,
            }
        if method == "artifact.read":
            fields(p, ("artifact_id",), ("offset", "limit"))
            artifact_id = p["artifact_id"]
            if not _ATTEMPT_ID.fullmatch(artifact_id or ""):
                invalid("artifact_id must be a UUID")
            row = self.db.execute(
                "SELECT run_id, path, size, digest FROM artifacts WHERE id=?",
                (artifact_id,),
            ).fetchone()
            if not row:
                invalid("artifact does not exist")
            offset = integer(p.get("offset", 0), 0, MAX_OFFSET, "offset")
            limit = integer(p.get("limit", MAX_LOG_PAGE), 1, MAX_LOG_PAGE, "limit")
            record = self.get(row[0])
            if record["input"]["kind"] != "workflow_job" or not record.get("attempt_id"):
                raise Fault(
                    "CAPABILITY_UNSUPPORTED", "development fixtures do not publish artifacts"
                )
            workspace = self.state / "attempts" / record["attempt_id"] / "workspace"
            try:
                size, digest = file_identity(workspace, row[1])
                if size != row[2] or digest != row[3]:
                    raise ArtifactError()
                if offset > size:
                    invalid("offset exceeds artifact size")
                data, next_offset, end = read_bytes(workspace, row[1], offset, limit)
            except ArtifactError:
                raise Fault("INTERNAL_ERROR", "artifact bytes are not available") from None
            return {
                "data_base64": base64.b64encode(data).decode(),
                "next_offset": next_offset,
                "end_of_stream": end,
            }
        if method == "run.status":
            return self.report_status(p)
        if method == "status.view":
            fields(p)
            return self.status_view()
        if method == "poll.record":
            return self.record_poll(p)
        if method == "run.progress":
            return self.run_progress(p)
        if method == "events.subscribe":
            after_seq, run_id, repository, include_logs = self._parse_subscribe_params(p)
            subscriber, snapshot = self.events.subscribe(
                after_seq=after_seq,
                run_id=run_id,
                repository=repository,
                include_logs=include_logs,
            )
            self.events.unsubscribe(subscriber)
            return snapshot
        raise Fault("METHOD_NOT_FOUND", "unknown method")

    def _run_repository(self, run_id, request=None):
        if request is None and self.db is not None:
            row = self.db.execute("SELECT request FROM runs WHERE id=?", (run_id,)).fetchone()
            if row is not None:
                request = self._stored_object(row[0])
        if isinstance(request, dict):
            _event_name, event = _request_event(request)
            return _event_repository(event)
        return None

    def _emit_run_started(self, record, request=None):
        workflow, job_id = _workflow_fields(record)
        self.events.publish(
            "run.started",
            run_id=record["run_id"],
            repository=self._run_repository(record["run_id"], request),
            data={
                "workflow": workflow,
                "job_id": job_id,
                "started_at": record.get("started_at"),
                "kind": (record.get("input") or {}).get("kind"),
            },
        )

    def _emit_run_finished(self, record, request=None):
        self.events.publish(
            "run.finished",
            run_id=record["run_id"],
            repository=self._run_repository(record["run_id"], request),
            data={
                "state": record.get("state"),
                "exit_code": record.get("exit_code"),
                "finished_at": record.get("finished_at"),
                "error": record.get("error"),
            },
        )

    def _parse_subscribe_params(self, p):
        fields(p, (), ("after_seq", "run_id", "repository", "include_logs"))
        after_seq = (
            integer(p["after_seq"], 0, MAX_OFFSET, "after_seq") if "after_seq" in p else None
        )
        run_id = p.get("run_id")
        if run_id is not None and (
            not isinstance(run_id, str) or not _ATTEMPT_ID.fullmatch(run_id)
        ):
            invalid("run_id must be a UUID")
        repository = p.get("repository")
        if repository is not None and not _owner_name(repository):
            invalid("repository is not owner/name")
        include_logs = p.get("include_logs", False)
        if type(include_logs) is not bool:
            invalid("include_logs must be a boolean")
        return after_seq, run_id, repository, include_logs

    def run_progress(self, p):
        fields(p, ("run_id",))
        try:
            record = self.get(p["run_id"])
            request = None
            row = self.db.execute(
                "SELECT request FROM runs WHERE id=?", (record["run_id"],)
            ).fetchone()
            if row is not None:
                request = self._stored_object(row[0])
        except Fault as fault:
            if fault.kind != "RUN_NOT_FOUND":
                raise
            archived = self._archived(p["run_id"], fault)
            record = archived["record"]
            request = archived.get("request")
        live = self.events.progress(record["run_id"])
        if live is not None:
            if record.get("state") in TERMINAL and live["state"] not in TERMINAL:
                live["state"] = record["state"]
                live["finished_at"] = record.get("finished_at")
            return live
        workflow, job_id = _workflow_fields(record)
        repository = self._run_repository(record["run_id"], request)
        stored_steps = record.get("steps")
        steps = []
        if isinstance(stored_steps, list):
            for step in stored_steps:
                if not isinstance(step, dict):
                    continue
                steps.append(
                    {
                        "index": step.get("index", len(steps)),
                        "id": step.get("id"),
                        "name": step.get("name"),
                        "job_id": step.get("job_id") or job_id,
                        "status": step.get("status", "skipped"),
                        "exit_code": step.get("exit_code")
                        if type(step.get("exit_code")) is int
                        else None,
                        "started_at": None,
                        "finished_at": None,
                    }
                )
        return {
            "run_id": record["run_id"],
            "repository": repository,
            "workflow": workflow,
            "job_id": job_id,
            "state": record["state"],
            "started_at": record.get("started_at"),
            "finished_at": record.get("finished_at"),
            "step_index": steps[-1]["index"] if steps else None,
            "step_count": len(steps) if steps else None,
            "current_step": None,
            "current_test": None,
            "tests": {"passed": 0, "failed": 0, "skipped": 0},
            "steps": steps,
        }

    def _metadata(self, key):
        row = self.db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        if row is None or not isinstance(row[0], str):
            return None
        return row[0]

    def _stored_object(self, text):
        try:
            value = json.loads(text)
        except (ValueError, UnicodeError):
            return None
        return value if isinstance(value, dict) else None

    def _view_posts(self, run_ids):
        checks = {}
        statuses = {}
        if not run_ids:
            return checks, statuses
        marks = ",".join("?" for _ in run_ids)
        for row in self.db.execute(
            f"SELECT run_id, sha, check_run_id FROM check_posts WHERE run_id IN ({marks})",
            tuple(run_ids),
        ):
            checks.setdefault(row["run_id"], []).append((row["sha"], row["check_run_id"]))
        for row in self.db.execute(
            f"SELECT run_id, sha FROM status_posts WHERE run_id IN ({marks})",
            tuple(run_ids),
        ):
            statuses.setdefault(row["run_id"], []).append(row["sha"])
        return checks, statuses

    def _view_run(self, record, request, checks, statuses, clock):
        event_name, event = _request_event(request)
        repository = _event_repository(event)
        workflow, job_id = _workflow_fields(record)
        duration, seconds = _duration(record, clock)
        state = record.get("state")
        exit_code = record.get("exit_code")
        row = {
            "run_id": record["run_id"],
            "run_number": record["run_number"],
            "repository": repository,
            "subject": _subject(
                event_name,
                event,
                [sha for sha, _identifier in checks],
                statuses,
            ),
            "workflow": workflow,
            "job_id": job_id,
            "state": state if isinstance(state, str) and state != "" else "unknown",
            "exit_code": exit_code if type(exit_code) is int else None,
            "duration": duration,
            "duration_seconds": seconds,
            "check_url": _check_url(repository, checks),
        }
        if state == "running":
            live = summary_progress(self.events.progress(record["run_id"]))
            if live is not None:
                row["progress"] = live
        return row

    def status_view(self):
        """Return the read-only worker, poll, run, queue, and group view."""

        described = self.dispatch("worker.describe", {})
        image = described.get("runner_image")
        error = described.get("readiness_error")
        clock = datetime.now(UTC)
        recent_rows = self.db.execute(
            "SELECT sequence, request, record FROM runs ORDER BY sequence DESC LIMIT 20"
        ).fetchall()
        queued_rows = self.db.execute(
            "SELECT sequence, request, record FROM runs "
            "WHERE json_extract(record, '$.state')='queued' ORDER BY sequence ASC LIMIT ?",
            (MAX_QUEUE,),
        ).fetchall()
        active_rows = self.db.execute(
            "SELECT record FROM runs "
            "WHERE json_extract(record, '$.state') IN ('queued', 'running') ORDER BY sequence"
        ).fetchall()
        recent = []
        for row in recent_rows:
            record = self._stored_object(row["record"])
            request = self._stored_object(row["request"])
            if record is None or "run_id" not in record:
                continue
            record["run_number"] = row["sequence"]
            recent.append((record, {} if request is None else request))
        queued = []
        for row in queued_rows:
            record = self._stored_object(row["record"])
            request = self._stored_object(row["request"])
            if record is None or "run_id" not in record:
                continue
            record["run_number"] = row["sequence"]
            queued.append((record, {} if request is None else request))
        ids = []
        for record, _request in recent + queued:
            if record["run_id"] not in ids:
                ids.append(record["run_id"])
        check_rows, status_rows = self._view_posts(ids)
        runs = [
            self._view_run(
                record,
                request,
                check_rows.get(record["run_id"], []),
                status_rows.get(record["run_id"], []),
                clock,
            )
            for record, request in recent
        ]
        test_policy.annotate(runs, recent, clock.date())
        running_keys = set()
        active = []
        for row in active_rows:
            record = self._stored_object(row["record"])
            if record is None:
                continue
            state = record.get("state")
            if state == "running":
                running_keys |= group_keys(record)
            if state in {"queued", "running"}:
                active.append((record, state))
        queue = []
        for record, request in queued:
            event_name, event = _request_event(request)
            workflow, job_id = _workflow_fields(record)
            checks = check_rows.get(record["run_id"], [])
            queue.append(
                {
                    "run_id": record["run_id"],
                    "run_number": record["run_number"],
                    "repository": _event_repository(event),
                    "subject": _subject(
                        event_name,
                        event,
                        [sha for sha, _identifier in checks],
                        status_rows.get(record["run_id"], []),
                    ),
                    "workflow": workflow,
                    "job_id": job_id,
                    "waiting": bool(group_keys(record) & running_keys),
                    "groups": _queue_groups(record),
                }
            )
        groups, ungrouped = _group_rows(active)
        storage = described.get("storage")
        return {
            "worker": {
                "version": described.get("version")
                if isinstance(described.get("version"), str)
                else None,
                "ready": described.get("ready") is True,
                "readiness_error": error if isinstance(error, str) else None,
                "runner_image": image if isinstance(image, str) else None,
                "storage": storage if isinstance(storage, dict) else self._storage_report(),
            },
            "poll": {
                "completed_at": self._metadata("poll_completed_at"),
                "repository": self._metadata("poll_repository"),
            },
            "runs": runs,
            "queue": queue,
            "groups": groups,
            "ungrouped": ungrouped,
            "health": self._health_view(),
        }

    def record_poll(self, p):
        """Store one finished-pass stamp. A rejected call leaves the previous stamp."""

        fields(p, ("completed_at", "repository"))
        completed = p["completed_at"]
        repository = p["repository"]
        if (
            not isinstance(completed, str)
            or not 1 <= len(completed) <= 64
            or "\n" in completed
            or "\0" in completed
        ):
            invalid("completed_at is not an aware timestamp")
        try:
            stamp = datetime.fromisoformat(completed)
        except ValueError:
            invalid("completed_at is not an aware timestamp")
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            invalid("completed_at is not an aware timestamp")
        if not _owner_name(repository):
            invalid("repository is not owner/name")
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO metadata(key, value) VALUES ('poll_completed_at', ?)",
                (completed,),
            )
            self.db.execute(
                "INSERT OR REPLACE INTO metadata(key, value) VALUES ('poll_repository', ?)",
                (repository,),
            )
        return {}

    def report_status(self, p):
        """Decide or record one commit status. The credential is not a parameter.

        Optional check fields record the check-run id and the mapped status
        and conclusion. They are not plan fields. `checks` asks for that
        mapping on a decision. A repeated terminal conclusion is a skip.
        """

        fields(
            p,
            ("run_id", "tested_commit", "status_sha", "context"),
            ("record", "checks", "check_run_id", "check_status", "check_conclusion", "dispose"),
        )
        tested = p["tested_commit"]
        status_sha = p["status_sha"]
        context = p["context"]
        if not isinstance(tested, str) or not _STATUS_SHA.fullmatch(tested):
            invalid("tested_commit must be 40 or 64 lowercase hex characters")
        if not isinstance(status_sha, str) or not _STATUS_SHA.fullmatch(status_sha):
            invalid("status_sha must be 40 or 64 lowercase hex characters")
        if not utf8_string(context, 1, MAX_CONTEXT_LENGTH) or any(
            character in context for character in "\0\r\n"
        ):
            invalid("context must be one line of at most 1024 characters")
        if "checks" in p and p["checks"] is not True:
            invalid("checks is not accepted")
        recording_check = "check_run_id" in p or "check_status" in p or "check_conclusion" in p
        if p.get("checks") and ("record" in p or recording_check):
            invalid("missing or unknown parameters")
        if recording_check and ("check_run_id" not in p or "check_status" not in p):
            invalid("missing or unknown parameters")
        if "check_conclusion" in p and "check_run_id" not in p:
            invalid("missing or unknown parameters")
        record = self.get(p["run_id"])
        if record["input"].get("kind") != "workflow_job":
            raise Fault("STATUS_REFUSED", "run is not a workflow run")
        if "dispose" in p:
            if p["dispose"] != "snapshot_unreadable" or any(
                field in p
                for field in (
                    "record",
                    "checks",
                    "check_run_id",
                    "check_status",
                    "check_conclusion",
                )
            ):
                invalid("disposal cannot be combined with a status post")
            return self._dispose_reporting(record, tested, status_sha, context)
        disposed = self.db.execute(
            "SELECT tested_commit FROM reporting_dispositions WHERE run_id=? AND context=? AND sha=?",
            (record["run_id"], context, status_sha),
        ).fetchone()
        if disposed is not None:
            if disposed[0] != tested:
                raise Fault("STATUS_REFUSED", "reporting disposition names another tested commit")
            if "record" in p or recording_check:
                raise Fault("STATUS_REFUSED", "reporting is already disposed")
            return {"action": "disposed", "state": "error"}
        try:
            manifest = self._status_manifest(record)
        except Fault as error:
            # A final post can outlive its snapshot after retention. A lost
            # poll checkpoint must only acknowledge that exact stored post.
            final = github_state(record["state"], record["exit_code"], record.get("error"))
            if (
                error.kind == "STATUS_REFUSED"
                and str(error) == "snapshot is not readable"
                and "record" not in p
                and not recording_check
                and record["input"].get("tested_commit") == tested
                and final in TERMINAL_STATUS
                and self._status_recorded(record["run_id"], context, status_sha, final)
            ):
                return {"action": "skip", "state": final}
            raise
        if manifest["dirty"] is not False:
            raise Fault("STATUS_REFUSED", "snapshot is dirty")
        included = manifest["included"]
        if not isinstance(included, list) or included:
            raise Fault("STATUS_REFUSED", "snapshot includes files")
        if manifest["base_commit"] != tested:
            raise Fault("STATUS_REFUSED", "base_commit does not equal the tested commit")
        error = record.get("error")
        state = github_state(record["state"], record["exit_code"], error)
        check_status, check_conclusion = check_mapping(record["state"], record["exit_code"], error)
        policy = test_policy.effective(record, datetime.now(UTC).date())
        if (
            policy in test_policy.OPTIONAL
            and record["input"].get("workflow") == test_policy.WORKFLOW
            and context
            in {
                f"rookrunner/observations.yml/{record['input']['job_id']}{suffix}"
                for suffix in ("", "/schedule")
            }
        ):
            if test_policy.assertion_failure(record):
                check_conclusion = "neutral"
        else:
            policy = "required"
        posted = p.get("record")
        if posted is None and not recording_check:
            if p.get("checks"):
                return self._check_decision(
                    record,
                    context,
                    status_sha,
                    state,
                    check_status,
                    check_conclusion,
                    error,
                    policy,
                )
            if state in TERMINAL_STATUS and self._status_recorded(
                record["run_id"], context, status_sha, state
            ):
                return {"action": "skip", "state": state}
            # A setup failure has no workflow result. ``retry`` means the
            # final ``error`` status is not recorded yet. Once it is, the
            # check above returns ``skip`` and the poll can retire the run.
            if is_setup_failure(error):
                return {"action": "retry", "state": state}
            return {"action": "post", "state": state}
        # A poll can post pending, then the run finishes before the record
        # call. Store that pending post. A terminal state is stored only
        # when it is the run's current state.
        pending_moved_on = posted == "pending" and state in TERMINAL_STATUS
        if posted is not None and (
            posted not in {"pending", "success", "failure", "error"}
            or (posted != state and not pending_moved_on)
        ):
            invalid("recorded state does not match the run")
        if recording_check:
            self._accept_check_record(p, check_status, check_conclusion)
        with self.db:
            if recording_check:
                self.db.execute(
                    """
                    INSERT INTO check_posts(
                        run_id, context, sha, check_run_id, status, conclusion
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(run_id, context, sha) DO UPDATE SET
                        check_run_id=excluded.check_run_id,
                        status=excluded.status,
                        conclusion=excluded.conclusion
                    """,
                    (
                        record["run_id"],
                        context,
                        status_sha,
                        int(p["check_run_id"]),
                        p["check_status"],
                        p.get("check_conclusion"),
                    ),
                )
            if posted is not None:
                self.db.execute(
                    "INSERT OR IGNORE INTO status_posts(run_id, context, sha, state) "
                    "VALUES (?, ?, ?, ?)",
                    (record["run_id"], context, status_sha, posted),
                )
        return {"action": "recorded", "state": state}

    def _dispose_reporting(self, record, tested, status_sha, context):
        if record["state"] not in {"succeeded", "failed", "cancelled"}:
            raise Fault("STATUS_REFUSED", "run is not safely terminal")
        if record["input"].get("tested_commit") != tested:
            raise Fault("STATUS_REFUSED", "submitted commit does not equal the tested commit")
        final = github_state(record["state"], record["exit_code"], record.get("error"))
        if self._status_recorded(record["run_id"], context, status_sha, final):
            raise Fault("STATUS_REFUSED", "final status is already recorded")
        existing = self.db.execute(
            "SELECT tested_commit FROM reporting_dispositions WHERE run_id=? AND context=? AND sha=?",
            (record["run_id"], context, status_sha),
        ).fetchone()
        if existing is not None:
            if existing[0] != tested:
                raise Fault("STATUS_REFUSED", "reporting disposition names another tested commit")
            return {"action": "disposed", "state": "error"}
        try:
            self._status_manifest(record)
        except Fault as error:
            if error.kind != "STATUS_REFUSED" or str(error) != "snapshot is not readable":
                raise
        else:
            raise Fault("STATUS_REFUSED", "snapshot is still readable")
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO reporting_dispositions VALUES (?, ?, ?, ?, ?)",
                (record["run_id"], context, status_sha, tested, "snapshot_unreadable"),
            )
        return {"action": "disposed", "state": "error"}

    def _accept_check_record(self, p, check_status, check_conclusion):
        identifier = integer(p["check_run_id"], 1, 2**63 - 1, "check_run_id")
        p["check_run_id"] = identifier
        if p["check_status"] not in {"queued", "in_progress", "completed"}:
            invalid("recorded check does not match the run")
        # Check and commit-status posts can succeed independently. Preserve an
        # earlier check even if the run advanced while GitHub was responding.
        stale_pending_check = "check_conclusion" not in p and (
            (p["check_status"] == "queued" and check_status in {"in_progress", "completed"})
            or (p["check_status"] == "in_progress" and check_status == "completed")
        )
        if p["check_status"] != check_status and not stale_pending_check:
            invalid("recorded check does not match the run")
        recorded_conclusion = p.get("check_conclusion", None)
        if check_conclusion is None:
            if "check_conclusion" in p:
                invalid("recorded check does not match the run")
        elif recorded_conclusion != check_conclusion and not stale_pending_check:
            invalid("recorded check does not match the run")
        if recorded_conclusion is not None and recorded_conclusion not in {
            "success",
            "failure",
            "cancelled",
            "neutral",
        }:
            invalid("recorded check does not match the run")

    def _check_decision(
        self, record, context, status_sha, state, check_status, check_conclusion, error, policy
    ):
        row = self.db.execute(
            "SELECT check_run_id, conclusion FROM check_posts WHERE run_id=? AND context=? AND sha=?",
            (record["run_id"], context, status_sha),
        ).fetchone()
        if (
            check_conclusion in {"success", "failure", "cancelled", "neutral"}
            and row is not None
            and row["conclusion"] == check_conclusion
        ):
            return {"action": "skip", "state": state}
        result = {
            "action": "post",
            "state": state,
            "check_status": check_status,
            "check_summary": check_summary(record["state"], record["exit_code"], error),
        }
        if policy != "required":
            result["check_summary"] = f"{policy}: {result['check_summary']}"[:256]
            # Never leave a pending commit status behind a neutral check.
            if state == "pending":
                result["check_only"] = True
        if check_conclusion == "failure" or (check_conclusion == "neutral" and state == "failure"):
            log_row = self.db.execute(
                "SELECT substr(log, ?) FROM runs WHERE id=?",
                (-MAX_CHECK_TEXT_BYTES, record["run_id"]),
            ).fetchone()
            if log_row is not None and log_row[0]:
                check_text = bytes(log_row[0]).decode("utf-8", "ignore")
                if check_text:
                    result["check_text"] = check_text
        if check_conclusion is not None:
            result["check_conclusion"] = check_conclusion
        if row is not None:
            result["check_run_id"] = row["check_run_id"]
        if state in TERMINAL_STATUS and self._status_recorded(
            record["run_id"], context, status_sha, state
        ):
            result["status_recorded"] = True
        return result

    def _status_manifest(self, record):
        snapshot_id = record["input"].get("snapshot_id")
        digest = record["input"].get("digest")
        if not isinstance(snapshot_id, str) or not _ATTEMPT_ID.fullmatch(snapshot_id):
            raise Fault("STATUS_REFUSED", "snapshot is not readable")
        snapshot = self.state / "snapshots" / snapshot_id
        try:
            if snapshot.is_symlink() or not snapshot.is_dir():
                raise Fault("STATUS_REFUSED", "snapshot is not readable")
            return verify_snapshot(snapshot, digest)
        except (VerifyError, OSError, UnicodeError, ValueError):
            raise Fault("STATUS_REFUSED", "snapshot is not readable") from None

    def _status_recorded(self, run_id, context, sha, state):
        row = self.db.execute(
            "SELECT 1 FROM status_posts WHERE run_id=? AND context=? AND sha=? AND state=?",
            (run_id, context, sha, state),
        ).fetchone()
        return row is not None

    @staticmethod
    def version(p):
        if not is_integer(p["version"]) or p["version"] != 0:
            raise Fault("VERSION_UNSUPPORTED", "only protocol version 0 is supported")

    def response(self, raw):
        reply, _subscriber = self._handle_request(raw, stream=False)
        return reply

    def _handle_request(self, raw, *, stream=False):
        request_id = None
        try:
            try:
                request = strict_json(raw)
            except (ValueError, UnicodeError, RecursionError):
                raise Fault(
                    "PARSE_ERROR", "invalid UTF-8 JSON, duplicate keys, or excessive nesting"
                ) from None
            if (
                not isinstance(request, dict)
                or request.get("jsonrpc") != "2.0"
                or not utf8_string(request.get("method"), 1, 128)
                or "id" not in request
                or not valid_id(request["id"])
                or set(request) - {"jsonrpc", "id", "method", "params"}
            ):
                raise Fault(
                    "INVALID_REQUEST", "expected bounded JSON-RPC request with string or integer id"
                )
            request_id = request["id"]
            method = request["method"]
            params = request.get("params", {})
            if method == "events.subscribe" and stream:
                with self.guard:
                    after_seq, run_id, repository, include_logs = self._parse_subscribe_params(
                        params
                    )
                    subscriber, snapshot = self.events.subscribe(
                        after_seq=after_seq,
                        run_id=run_id,
                        repository=repository,
                        include_logs=include_logs,
                    )
                return {"jsonrpc": "2.0", "id": request_id, "result": snapshot}, subscriber
            # run.cancel stops a container outside this lock. Its commit takes
            # the lock again and keeps a terminal result that landed mid-stop.
            if method == "run.cancel":
                result = self.dispatch(method, params)
            elif method == "run.submit":
                with self.guard:
                    result = self.dispatch(method, params)
                    pending = list(self._pending_concurrency_cancels)
                    self._pending_concurrency_cancels = []
                for run_id in pending:
                    self._cancel_running_workflow({"run_id": run_id})
            else:
                with self.guard:
                    result = self.dispatch(method, params)
            return {"jsonrpc": "2.0", "id": request_id, "result": result}, None
        except Fault as error:
            return error_response(request_id, error), None
        except sqlite3.Error as error:
            if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
                return (
                    error_response(
                        request_id,
                        Fault("STORAGE_FULL", _STORAGE_FULL),
                    ),
                    None,
                )
            return (
                error_response(
                    request_id, Fault("INTERNAL_ERROR", "worker storage operation failed")
                ),
                None,
            )
        except Exception:
            # Never include database paths, query text, or submitted contents in errors.
            return (
                error_response(
                    request_id, Fault("INTERNAL_ERROR", "worker could not process request")
                ),
                None,
            )

    def _start_subscriber_stream(self, client, initial_reply, subscriber):
        def _run():
            try:
                client.settimeout(2.0)
                client.sendall((canonical(initial_reply) + "\n").encode())
                while True:
                    kind, payload = subscriber.pop(timeout=0.5)
                    if kind == "timeout":
                        if self.stop.is_set():
                            break
                        readable, _, _ = select.select([client], [], [], 0)
                        if readable:
                            try:
                                peek = client.recv(1, socket.MSG_PEEK)
                            except OSError:
                                break
                            if peek == b"":
                                break
                        continue
                    if kind == "event":
                        note = {
                            "jsonrpc": "2.0",
                            "method": "events.update",
                            "params": payload,
                        }
                        client.sendall((canonical(note) + "\n").encode())
                        continue
                    if kind == "closed":
                        note = {
                            "jsonrpc": "2.0",
                            "method": "events.closed",
                            "params": {"reason": payload, "seq": self.events.seq},
                        }
                        with contextlib.suppress(OSError):
                            client.sendall((canonical(note) + "\n").encode())
                        break
            except (OSError, ValueError):
                pass
            finally:
                self.events.unsubscribe(subscriber)
                with contextlib.suppress(OSError):
                    client.close()
                with self._subscriber_lock:
                    self._subscriber_threads.discard(threading.current_thread())

        thread = threading.Thread(
            target=_run, name=f"worker-events-{subscriber.sub_id}", daemon=True
        )
        with self._subscriber_lock:
            self._subscriber_threads.add(thread)
        thread.start()

    def serve(self):
        self.start()
        try:
            while not self.stop.is_set():
                try:
                    client, _ = self.server.accept()
                except TimeoutError:
                    continue
                except OSError:
                    if self.stop.is_set():
                        break
                    raise
                handed_off = False
                try:
                    client.settimeout(1)
                    with client.makefile("rb") as stream:
                        raw = stream.readline(MAX_MESSAGE + 1)
                    if len(raw) > MAX_MESSAGE or not raw.endswith(b"\n"):
                        reply = error_response(
                            None,
                            Fault(
                                "INVALID_REQUEST",
                                "expected newline-delimited request within 1 MiB",
                            ),
                        )
                        subscriber = None
                    else:
                        reply, subscriber = self._handle_request(raw, stream=True)
                    if subscriber is not None:
                        self._start_subscriber_stream(client, reply, subscriber)
                        handed_off = True
                    else:
                        client.sendall((canonical(reply) + "\n").encode())
                except (OSError, ValueError):
                    # A lost reply does not roll back an accepted submission.
                    pass
                finally:
                    if not handed_off:
                        with contextlib.suppress(OSError):
                            client.close()
        finally:
            self.close()


def passwordless_sudo_warning(docker_socket):
    """Warn that an opted-in job can become root in its container."""

    if type(docker_socket) is not bool:
        raise ValueError("docker socket must be a boolean")
    text = "passwordless sudo lets a job become root inside its container"
    if docker_socket:
        text += "; with --docker-socket that is control of the host engine"
    return text


def _oidc_settings(issuer, pull_requests, *, repository, state_dir, refs, pushers, key_dir):
    """Load the OIDC keys once at start. A missing or weak active key refuses start."""

    if type(pull_requests) is not bool:
        raise ValueError("worker --oidc-pull-request takes no value")
    if issuer is None:
        if pull_requests:
            raise ValueError("worker --oidc-pull-request requires --oidc-issuer")
        return None
    try:
        return OidcSettings(
            issuer,
            load_key_set(key_dir),
            repository=repository,
            state_dir=state_dir,
            refs=refs,
            pushers=pushers,
            pull_requests=pull_requests,
        )
    except OidcError as exc:
        raise ValueError(f"worker --oidc-issuer: {exc}") from None


def _plan_protected(record, posted):
    if record.get("state") not in {"succeeded", "failed", "cancelled"}:
        return True
    if record.get("cleanup") != "confirmed_no_external_resources":
        return True
    if (record.get("input") or {}).get("kind") == "workflow_job":
        return record.get("run_id") not in posted
    return False


def _plan_names(records):
    snapshots = set()
    attempts = set()
    for record in records:
        snapshot_id = (record.get("input") or {}).get("snapshot_id")
        if isinstance(snapshot_id, str) and _ATTEMPT_ID.fullmatch(snapshot_id):
            snapshots.add(snapshot_id)
        attempt_id = record.get("attempt_id")
        if isinstance(attempt_id, str) and _ATTEMPT_ID.fullmatch(attempt_id):
            attempts.add(attempt_id)
    return snapshots, attempts


def _measure_folder(root, kind, name):
    path = Path(root) / ("snapshots" if kind == "snapshot" else "attempts") / name
    try:
        if path.is_symlink() or not path.is_dir():
            return 0
        return usage(path)
    except OSError:
        return 0


def _reason_for_name(dropped, reasons, kind, name):
    rank = {"age": 0, "count": 1, "pressure": 2}
    found = "pressure"
    best = 3
    for record in dropped:
        if kind == "snapshot":
            matches = (record.get("input") or {}).get("snapshot_id") == name
        else:
            matches = record.get("attempt_id") == name
        if not matches:
            continue
        reason = reasons.get(record.get("run_id"), "pressure")
        score = rank.get(reason, 2)
        if score < best:
            best = score
            found = reason
    return found


def _plan_folders(root, records, drop_ids, reasons):
    kept = [record for record in records if record.get("run_id") not in drop_ids]
    dropped = [record for record in records if record.get("run_id") in drop_ids]
    keep_snapshots, keep_attempts = _plan_names(kept)
    drop_snapshots, drop_attempts = _plan_names(dropped)
    folders = []
    for name in sorted(drop_snapshots - keep_snapshots):
        folders.append(
            {
                "kind": "snapshot",
                "id": name,
                "bytes": _measure_folder(root, "snapshot", name),
                "reason": _reason_for_name(dropped, reasons, "snapshot", name),
            }
        )
    for name in sorted(drop_attempts - keep_attempts):
        folders.append(
            {
                "kind": "attempt",
                "id": name,
                "bytes": _measure_folder(root, "attempt", name),
                "reason": _reason_for_name(dropped, reasons, "attempt", name),
            }
        )
    return [item for item in folders if item["bytes"] > 0]


def storage_plan(state, disk_budget=None, finished_folder_count=None):
    """Return the bytes a prune would free. The state directory is not changed."""

    if disk_budget is None:
        disk_budget = DEFAULT_DISK_BUDGET
    if type(disk_budget) is not int or disk_budget < 0:
        raise ValueError("disk budget must be a non-negative integer")
    if finished_folder_count is None:
        finished_folder_count = FINISHED_RUN_FOLDER_COUNT
    if type(finished_folder_count) is not int or finished_folder_count < 1:
        raise ValueError("finished folder count must be a positive integer")
    root = Path(state)
    database = root / "runs.sqlite3"
    try:
        if (
            root.is_symlink()
            or not root.is_dir()
            or database.is_symlink()
            or not database.is_file()
        ):
            raise ValueError("worker storage could not be read")
        db = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)
    except (OSError, sqlite3.Error) as exc:
        raise ValueError("worker storage could not be read") from exc
    try:
        db.execute("PRAGMA query_only=ON")
        try:
            rows = db.execute("SELECT record FROM runs").fetchall()
        except sqlite3.Error as exc:
            raise ValueError("worker storage could not be read") from exc
        records = []
        for (raw,) in rows:
            try:
                record = json.loads(raw)
            except (ValueError, UnicodeError):
                continue
            if isinstance(record, dict) and isinstance(record.get("run_id"), str):
                records.append(record)
        posted = set()
        try:
            posted.update(
                run_id
                for (run_id,) in db.execute(
                    "SELECT run_id FROM status_posts WHERE state IN ('success', 'failure', 'error')"
                )
            )
        except sqlite3.Error:
            posted = set()
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reporting_dispositions'"
        ).fetchone():
            posted.update(row[0] for row in db.execute("SELECT run_id FROM reporting_dispositions"))
    finally:
        db.close()
    try:
        used = usage(root)
    except OSError as exc:
        raise ValueError("worker storage could not be read") from exc
    current = datetime.now(UTC)
    eligible = []
    for record in records:
        if _plan_protected(record, posted):
            continue
        stamp = _finished_stamp(record.get("finished_at"))
        if stamp is None:
            continue
        eligible.append((stamp, record))
    eligible.sort(key=lambda item: item[0])
    newest = {record["run_id"] for _stamp, record in eligible[-finished_folder_count:]}
    reasons = {}
    retention_ids = set()
    keep = []
    for stamp, record in eligible:
        age = (current - stamp).total_seconds()
        if age >= FINISHED_RUN_FOLDER_SECONDS:
            reasons[record["run_id"]] = "age"
            retention_ids.add(record["run_id"])
        elif record["run_id"] not in newest:
            reasons[record["run_id"]] = "count"
            retention_ids.add(record["run_id"])
        else:
            keep.append(record)
    drop_ids = set(retention_ids)
    freed = sum(item["bytes"] for item in _plan_folders(root, records, drop_ids, reasons))
    for record in keep:
        if used - freed <= disk_budget:
            break
        trial = drop_ids | {record["run_id"]}
        reasons[record["run_id"]] = "pressure"
        trial_folders = _plan_folders(root, records, trial, reasons)
        trial_freed = sum(item["bytes"] for item in trial_folders)
        # Keep the candidate even when its folder is still shared. A later
        # candidate can be the last reference, and that is when bytes move.
        drop_ids = trial
        freed = trial_freed
    folders = _plan_folders(root, records, drop_ids, reasons)
    freed = sum(item["bytes"] for item in folders)
    report = storage_report(used, disk_budget)
    report["dry_run"] = True
    report["freed_bytes"] = freed
    report["used_after_bytes"] = max(0, used - freed)
    report["folders"] = folders
    return report


def _accept_runner_image(value):
    if value is None:
        return None
    if not isinstance(value, str) or not (
        _IMAGE_ID.fullmatch(value) or _IMAGE_REF.fullmatch(value)
    ):
        raise ValueError("runner image is not pinned by digest")
    return value


def _require_ubuntu_latest(plan):
    """Reject an omitted image unless every selected job is ubuntu-latest."""

    def walk(jobs):
        if not isinstance(jobs, list) or not jobs:
            raise Fault("CAPABILITY_UNSUPPORTED", "runs-on is not ubuntu-latest")
        for job in jobs:
            if not isinstance(job, dict):
                raise Fault("CAPABILITY_UNSUPPORTED", "runs-on is not ubuntu-latest")
            call = job.get("call")
            if isinstance(call, dict):
                walk(call.get("jobs"))
                continue
            if job.get("runs_on") != "ubuntu-latest":
                raise Fault("CAPABILITY_UNSUPPORTED", "runs-on is not ubuntu-latest")

    if not isinstance(plan, dict):
        raise Fault("CAPABILITY_UNSUPPORTED", "runs-on is not ubuntu-latest")
    walk(plan.get("jobs"))


def serve(
    repository,
    state,
    disk_budget=None,
    network=DEFAULT_NETWORK,
    docker_socket=False,
    node24=None,
    runner_image=None,
    *,
    cap=1,
    passwordless_sudo=False,
    job_privileges=False,
    secrets=False,
    github_repository=None,
    app_key=None,
    secret_refs=None,
    secret_pushers=None,
    api_base=None,
    key_dir=None,
    docker_context=None,
    oidc_issuer=None,
    oidc_pull_request=False,
    finished_folder_count=None,
    package_cache=True,
    package_cache_max_age=None,
    package_cache_max_bytes=None,
    compiler_cache=True,
    compiler_cache_binary=None,
    log_archive=None,
):
    pin_docker_context(resolve_docker_context(docker_context))
    worker = Worker(
        repository,
        state,
        disk_budget,
        cap=cap,
        network=network,
        docker_socket=docker_socket,
        passwordless_sudo=passwordless_sudo,
        job_privileges=job_privileges,
        node24=node24,
        runner_image=runner_image,
        secrets=secrets,
        github_repository=github_repository,
        app_key=app_key,
        secret_refs=secret_refs,
        secret_pushers=secret_pushers,
        api_base=api_base,
        key_dir=key_dir,
        oidc_issuer=oidc_issuer,
        oidc_pull_request=oidc_pull_request,
        finished_folder_count=finished_folder_count,
        package_cache=package_cache,
        package_cache_max_age=package_cache_max_age,
        package_cache_max_bytes=package_cache_max_bytes,
        compiler_cache=compiler_cache,
        compiler_cache_binary=compiler_cache_binary,
        log_archive=log_archive,
    )
    if worker.host_control_warning:
        print(  # noqa: T201  host-control warning on stderr
            worker.host_control_warning,
            file=sys.stderr,
            flush=True,
        )
    if worker.passwordless_sudo_warning:
        print(  # noqa: T201  passwordless-sudo warning on stderr
            worker.passwordless_sudo_warning,
            file=sys.stderr,
            flush=True,
        )
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: worker.stop.set())
    worker.serve()


def _conflict_message(stored, normalized):
    """Return the top-level request field names that differ, never their values."""

    try:
        old = json.loads(stored)
        new = json.loads(normalized)
    except (TypeError, ValueError):
        return "submission key already identifies different inputs; differing fields: unreadable stored request"
    if not isinstance(old, dict) or not isinstance(new, dict):
        return "submission key already identifies different inputs; differing fields: request"
    names = sorted(key for key in set(old) | set(new) if old.get(key) != new.get(key))
    return "submission key already identifies different inputs; differing fields: " + (
        ", ".join(names) or "none"
    )

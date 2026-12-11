# SPDX-License-Identifier: MIT

import argparse
from datetime import UTC, datetime
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import sys
import time

from .capabilities import check_workflow, engine_version_from_describe, require_engine_version
from .checks import mint_list_token, post_check_flow, post_commit_status, revoke_installation_token
from .oidc_keys import OidcError, load_key_set, publish
from .plan import PlanError
from .poll import PollError, accept_place, dispatch_once, poll_once
from .protocol import MAX_MESSAGE, TERMINAL, canonical, strict_json
from .status import DEFAULT_API_BASE, StatusError, post_status, read_credential
from .worker import serve, storage_plan
from .snapshot import CaptureError, SourceCapture

# Pause while a followed run is still open. This is client pacing, not an Actions limit.
POLL_SECONDS = 0.2
# The remote client uses the worker socket bound. The ssh process also needs
# time to connect and start the remote interpreter, so the subprocess bound is
# the worker bound plus this margin.
_SSH_OVERHEAD_SECONDS = 10
_SSH_HOST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}(?:@[A-Za-z0-9][A-Za-z0-9._-]{0,63})?$")
DEFAULT_WORKER_TIMEOUT = 30.0
MAX_WORKER_TIMEOUT = 600.0


def _parse_worker_reply(raw):
    if len(raw) > MAX_MESSAGE or not raw.endswith(b"\n"):
        raise ValueError("invalid or oversized worker response")
    try:
        reply = strict_json(raw)
    except RecursionError:
        raise ValueError("worker response exceeds JSON nesting limit") from None
    if (
        not isinstance(reply, dict)
        or reply.get("jsonrpc") != "2.0"
        or type(reply.get("id")) is not int
        or reply["id"] != 1
        or set(reply) not in ({"jsonrpc", "id", "result"}, {"jsonrpc", "id", "error"})
        or not isinstance(reply.get("result", reply.get("error")), dict)
    ):
        raise ValueError("invalid worker response envelope")
    return reply


def worker_timeout(environ=None):
    """Return the worker socket timeout, using the default for invalid values."""

    raw = (os.environ if environ is None else environ).get("ROOKRUNNER_WORKER_TIMEOUT")
    if raw is None:
        return DEFAULT_WORKER_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_WORKER_TIMEOUT
    if not 0 < value <= MAX_WORKER_TIMEOUT:
        return DEFAULT_WORKER_TIMEOUT
    return value


def call(state, method, params, timeout=None):
    request = (
        canonical({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}) + "\n"
    ).encode()
    if len(request) > MAX_MESSAGE:
        raise ValueError("request exceeds 1 MiB")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(worker_timeout() if timeout is None else timeout)
        client.connect(str(Path(state).absolute() / "worker.sock"))
        client.sendall(request)
        with client.makefile("rb") as stream:
            raw = stream.readline(MAX_MESSAGE + 1)
        return _parse_worker_reply(raw)


def _trigger_flags(args):
    return (
        args.activity_type is not None
        or args.changed_file
        or args.commit_count is not None
        or args.diff_unavailable
    )


def submit_params(parser, args):
    workflow = (args.workflow, args.job_id, args.event)
    if any(value is not None for value in (*workflow, args.image)):
        if any(value is None for value in workflow):
            parser.error("workflow submit requires --workflow, --job-id, and --event")
        if args.exit_code is not None or args.delay_ms is not None or args.output is not None:
            parser.error("fixture options cannot be combined with a workflow submit")
        try:
            event = strict_json(args.event)
        except (ValueError, RecursionError, UnicodeError):
            parser.error("--event must be one JSON value")
        event_name = args.event_name
        if event_name is not None and (
            event_name == ""
            or len(event_name) > 128
            or "\0" in event_name
            or "\n" in event_name
            or "\r" in event_name
        ):
            parser.error("--event-name must be 1 to 128 characters without a newline")
        # Version 1 has no backend field. --backend is accepted so the
        # fixture-shaped command can add the workflow flags.
        params = {
            "version": 1,
            "submission_key": args.key,
            "workflow": args.workflow,
            "job_id": args.job_id,
            "event": event,
        }
        if args.image is not None:
            params["image"] = args.image
        if event_name is not None:
            params["event_name"] = event_name
        if args.activity_type is not None:
            if (
                args.activity_type == ""
                or len(args.activity_type) > 128
                or "\0" in args.activity_type
                or "\n" in args.activity_type
                or "\r" in args.activity_type
            ):
                parser.error("--activity-type must be 1 to 128 characters without a newline")
            params["activity_type"] = args.activity_type
        if args.changed_file:
            params["changed_files"] = args.changed_file
        if args.commit_count is not None:
            if args.commit_count < 0:
                parser.error("--commit-count must be an integer from 0")
            params["commit_count"] = args.commit_count
        if args.diff_unavailable:
            params["diff_unavailable"] = True
        return params
    if args.event_name is not None:
        parser.error("--event-name is only accepted with a workflow submit")
    if _trigger_flags(args):
        parser.error("trigger options are only accepted with a workflow submit")
    if args.backend is None:
        parser.error("fixture submit requires --backend development")
    return {
        "version": 0,
        "submission_key": args.key,
        "backend": args.backend,
        "fixture": {
            "exit_code": 0 if args.exit_code is None else args.exit_code,
            "delay_ms": 0 if args.delay_ms is None else args.delay_ms,
            "output": "development fixture completed\n" if args.output is None else args.output,
        },
    }


def follow_run(state, run_id):
    """Print status and log pages until the run is terminal and its log is consumed."""

    seen = None
    cursor = None
    while True:
        reply = call(state, "run.get", {"run_id": run_id})
        if "error" in reply:
            return reply
        state_name = reply["result"]["state"]
        if state_name != seen:
            print(canonical(reply), flush=True)
            seen = state_name
        params = {"run_id": run_id}
        if cursor is not None:
            params["cursor"] = cursor
        while True:
            page = call(state, "run.logs", params)
            if "error" in page:
                return page
            result = page["result"]
            if result.get("data_base64"):
                print(canonical(page), flush=True)
            cursor = result["next_cursor"]
            params["cursor"] = cursor
            if result["end_of_stream"]:
                if seen not in TERMINAL:
                    reply = call(state, "run.get", {"run_id": run_id})
                    if "error" in reply:
                        return reply
                    if reply["result"]["state"] != seen:
                        print(canonical(reply), flush=True)
                return reply
            if not result.get("data_base64"):
                break
        time.sleep(POLL_SECONDS)


def _one_credential(app_key, credential_file):
    if app_key and credential_file:
        raise StatusError("INVALID_PARAMS", "one post accepts one credential")
    if not app_key and not credential_file:
        raise StatusError("INVALID_PARAMS", "one post needs one credential")


def _status_params(args, record=None):
    params = {
        "run_id": args.run_id,
        "tested_commit": args.tested_commit,
        "status_sha": args.status_sha,
        "context": args.context,
    }
    if record is not None:
        params["record"] = record
    elif args.app_key:
        params["checks"] = True
    return params


def _record_check(args, decision, posted):
    if posted.check_id is None and not posted.status_posted:
        return None
    params = {
        "run_id": args.run_id,
        "tested_commit": args.tested_commit,
        "status_sha": args.status_sha,
        "context": args.context,
    }
    if posted.status_posted:
        params["record"] = decision["state"]
    if posted.check_id is not None:
        params["check_run_id"] = posted.check_id
        params["check_status"] = decision["check_status"]
        if decision.get("check_conclusion") is not None:
            params["check_conclusion"] = decision["check_conclusion"]
    return call(args.state, "run.status", params)


def _print_status_error(error):
    print(
        canonical(
            {
                "error": {
                    "kind": error.kind,
                    "message": str(error),
                    "retryable": error.retryable,
                }
            }
        ),
        file=sys.stderr,
    )
    sys.exit(1)


def _worker_error(reply):
    data = reply["error"].get("data") or {}
    message = reply["error"].get("message") or "worker refused the poll request"
    raise PollError(data.get("kind") or "WORKER_ERROR", message)


def _worker_caller(state):
    def caller(method, params):
        reply = call(state, method, params)
        if "error" in reply:
            _worker_error(reply)
        return reply["result"]

    return caller


def _ssh_target(host, remote_state):
    if not isinstance(host, str) or not _SSH_HOST.fullmatch(host):
        raise PollError("INVALID_PARAMS", "ssh host is not accepted")
    if (
        not isinstance(remote_state, str)
        or remote_state == ""
        or remote_state.startswith("-")
        or any(character in remote_state for character in "\0\r\n")
    ):
        raise PollError("INVALID_PARAMS", "remote state is not accepted")
    return host, remote_state


def ssh_caller(host, remote_state):
    """Send worker methods through ssh. The remote command is the local client.

    No listen port is opened. The command is `ssh -o BatchMode=yes` and the
    remote argv is `python3 -m execution_core --state <dir> call`.
    """

    host, remote_state = _ssh_target(host, remote_state)

    def caller(method, params):
        request = (
            canonical({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}) + "\n"
        ).encode()
        if len(request) > MAX_MESSAGE:
            raise PollError("INVALID_PARAMS", "request exceeds 1 MiB")
        command = [
            "ssh",
            "-o",
            "BatchMode=yes",
            host,
            "--",
            "python3",
            "-m",
            "execution_core",
            "--state",
            remote_state,
            "call",
        ]
        try:
            completed = subprocess.run(
                command,
                input=request,
                capture_output=True,
                timeout=worker_timeout() + _SSH_OVERHEAD_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise PollError("WORKER_ERROR", "worker ssh call timed out") from None
        except OSError:
            raise PollError("WORKER_ERROR", "worker ssh call failed") from None
        stdout = completed.stdout
        if stdout.count(b"\n") != 1 or not stdout.endswith(b"\n"):
            raise PollError("WORKER_ERROR", "worker ssh call failed")
        try:
            reply = _parse_worker_reply(stdout)
        except (ValueError, RecursionError, UnicodeError):
            raise PollError("WORKER_ERROR", "worker ssh call failed") from None
        if "error" in reply:
            _worker_error(reply)
        if completed.returncode != 0:
            raise PollError("WORKER_ERROR", "worker ssh call failed")
        return reply["result"]

    return caller


def _poll_caller(args):
    host = args.ssh_host
    remote = args.remote_state
    if host is None and remote is None:
        return _worker_caller(args.state)
    if host is None or remote is None:
        raise PollError("INVALID_PARAMS", "ssh host and remote state are set together")
    return ssh_caller(host, remote)


def _place_caller_unused(_method, _params):
    raise PollError("WORKER_ERROR", "worker ssh call failed")


def _place_from_json(text, *, job_ids=None):
    if (
        not isinstance(text, str)
        or text == ""
        or text.startswith("-")
        or any(character in text for character in "\0\r\n")
    ):
        raise PollError("INVALID_PARAMS", "place is not accepted")
    try:
        parsed = strict_json(text)
    except (ValueError, UnicodeError, RecursionError):
        raise PollError("INVALID_PARAMS", "place is not accepted") from None
    if not isinstance(parsed, dict):
        raise PollError("INVALID_PARAMS", "place is not accepted")
    allowed = {"name", "state", "cap", "image", "ssh", "jobs"}
    if not {"name", "state", "cap", "image"} <= set(parsed) or set(parsed) - allowed:
        raise PollError("INVALID_PARAMS", "place is not accepted")
    checked = accept_place({**parsed, "caller": _place_caller_unused}, job_ids=job_ids)
    if checked["ssh"] is None:
        checked["caller"] = _worker_caller(checked["state"])
    else:
        checked["caller"] = ssh_caller(checked["ssh"], checked["state"])
    return checked


def _places_from_args(args):
    raw = getattr(args, "place", None)
    if not raw:
        return None
    if (
        getattr(args, "ssh_host", None) is not None
        or getattr(args, "remote_state", None) is not None
    ):
        raise PollError("INVALID_PARAMS", "place and ssh host are set separately")
    places = []
    seen = set()
    job_ids = {job for _workflow, job in getattr(args, "job", None) or ()}
    for item in raw:
        place = _place_from_json(item, job_ids=job_ids)
        if place["name"] in seen:
            raise PollError("INVALID_PARAMS", "place is not accepted")
        seen.add(place["name"])
        places.append(place)
    return places


def _call_stdio(state):
    raw = sys.stdin.buffer.readline(MAX_MESSAGE + 1)
    if len(raw) > MAX_MESSAGE or not raw.endswith(b"\n") or sys.stdin.buffer.read(1):
        raise ValueError("invalid or oversized worker request")
    try:
        request = strict_json(raw)
    except RecursionError:
        raise ValueError("worker request exceeds JSON nesting limit") from None
    if (
        not isinstance(request, dict)
        or request.get("jsonrpc") != "2.0"
        or type(request.get("id")) is not int
        or not isinstance(request.get("method"), str)
        or not isinstance(request.get("params", {}), dict)
    ):
        raise ValueError("invalid worker request envelope")
    reply = call(state, request["method"], request.get("params") or {})
    print(canonical(reply))
    sys.exit(1 if "error" in reply else 0)


def _run_poll(args, caller, mint, revoke, places=None):
    """Mint a list token when ``--app-key`` is set, run one pass, then revoke."""

    if places is not None and (
        getattr(args, "ssh_host", None) is not None
        or getattr(args, "remote_state", None) is not None
    ):
        raise PollError("INVALID_PARAMS", "place and ssh host are set separately")
    token = None
    try:
        if args.app_key and not args.credential_file:
            token = mint(
                args.app_key,
                args.state,
                args.clone,
                args.repository,
                args.api_base,
                key_dir=getattr(args, "key_dir", None),
            )
        return poll_once(
            repository=args.repository,
            clone=args.clone,
            jobs=args.job,
            image=args.image,
            credential_file=args.credential_file,
            app_key=args.app_key,
            api_base=args.api_base,
            state=args.state,
            caller=caller,
            list_token=token,
            ssh_host=getattr(args, "ssh_host", None),
            places=places,
            allow_untrusted=getattr(args, "allow_untrusted", ()) or (),
            allow_pr_workflow=getattr(args, "allow_pr_workflow", ()) or (),
            allow_pr_workflow_sha=getattr(args, "allow_pr_workflow_sha", ()) or (),
            workflow_app_author_id=getattr(args, "workflow_app_author_id", None),
            workflow_app_reviewer_id=getattr(args, "workflow_app_reviewer_id", None),
            key_dir=getattr(args, "key_dir", None),
            retry_failed=getattr(args, "retry_failed", None),
        )
    finally:
        if isinstance(token, str):
            revoke(args.api_base, token)
        token = None


def _check_failure(kind, message, field=None):
    body = {"kind": kind, "message": message}
    if field is not None:
        body["field"] = field
    print(canonical({"error": body}), file=sys.stderr)
    sys.exit(1)


def report_check(args):
    """Plan one job and compare it with a deployed engine version.

    ``--engine-version`` names that engine. Omitting it reads ``version``
    from ``worker.describe``, which is the engine listening on ``--state``.
    A missing capability is printed and the process exits 1. No run is stored.
    """

    if args.engine_version is None:
        reply = call(args.state, "worker.describe", {})
        if "error" in reply:
            print(canonical(reply))
            sys.exit(1)
        try:
            version = engine_version_from_describe(reply.get("result"))
        except ValueError as error:
            _check_failure("INVALID_PARAMS", str(error))
        source = "worker"
    else:
        try:
            version = require_engine_version(args.engine_version)
        except ValueError as error:
            _check_failure("INVALID_PARAMS", str(error))
        source = "flag"
    try:
        workflow = Path(args.workflow).read_bytes()
    except OSError:
        _check_failure("INVALID_PARAMS", "workflow file could not be read")
    try:
        result = check_workflow(workflow, args.job_id, version, action_root=args.repository)
    except PlanError as error:
        _check_failure(error.kind, str(error), error.field)
    except ValueError as error:
        _check_failure("INVALID_PARAMS", str(error))
    result["engine_version_from"] = source
    print(canonical(result))
    sys.exit(0 if result["ok"] else 1)


def report_dispatch(args):
    """Submit one workflow on the default-branch tip and exit."""

    try:
        result = dispatch_once(
            repository=args.repository,
            clone=args.clone,
            workflow=args.workflow,
            caller=_worker_caller(args.state),
            image=args.image,
        )
    except PollError as error:
        print(
            canonical({"error": {"kind": error.kind, "message": str(error)}}),
            file=sys.stderr,
        )
        sys.exit(1)
    print(canonical(result))


def report_reconcile(args):
    """Print one JSON line per candidate. ``--dry-run`` reads only."""

    from .reconcile import github_statuses, pending_final, reconcile

    candidates = pending_final(Path(args.state) / "runs.sqlite3", tuple(args.sha))
    token = None
    try:
        token = _reconcile_token(args)
        post = None if args.dry_run else _reconcile_poster(args)
        actions = reconcile(
            candidates,
            lambda sha: github_statuses(args.api_base, args.repository, sha, token),
            post,
            dry_run=args.dry_run,
        )
    finally:
        _release_reconcile_token(args, token)
    sys.exit(_print_reconcile_actions(actions))


def _reconcile_token(args):
    """Return the token for GitHub reads: a credential file, a minted app token, or None."""

    if args.credential_file:
        return read_credential(args.credential_file, args.state, args.clone or args.state)
    if args.app_key:
        return mint_list_token(
            args.app_key,
            args.state,
            args.clone,
            args.repository,
            args.api_base,
            key_dir=args.key_dir,
        )
    return None


def _release_reconcile_token(args, token):
    """Revoke the token when an app key was given."""

    if args.app_key and isinstance(token, str):
        revoke_installation_token(args.api_base, token)


def _print_reconcile_actions(actions):
    """Print each action and return the exit status: 1 when any post failed."""

    for action in actions:
        print(canonical(action))
    return 1 if any(action["action"] == "failed" for action in actions) else 0


def _reconcile_poster(args):
    """Post through the worker so the post is recorded the same way a pass records it."""

    caller = _worker_caller(args.state)
    import json as _json

    tested = {}
    if args.poll_state:
        poll_state = _json.loads((Path(args.poll_state) / "poll.json").read_text())
        tested = {
            entry["run_id"]: entry["tested_commit"]
            for entry in poll_state.get("submissions", [])
            if "run_id" in entry and "tested_commit" in entry
        }

    def tested_commit(run_id):
        if run_id in tested:
            return tested[run_id]
        record = caller("run.get", {"run_id": run_id})
        pinned = record.get("input", {}) if isinstance(record, dict) else {}
        submitted_commit = pinned.get("tested_commit")
        if not isinstance(submitted_commit, str):
            raise StatusError("STATUS_REFUSED", "run has no submitted tested commit")
        return submitted_commit

    def post(candidate):
        params = {
            "run_id": candidate["run_id"],
            "context": candidate["context"],
            "status_sha": candidate["sha"],
            "tested_commit": tested_commit(candidate["run_id"]),
        }
        decision = caller("run.status", params)
        if decision.get("action") == "retry":
            raise StatusError(
                "STATUS_REFUSED", "worker requires a fresh run before posting a final status"
            )
        if decision.get("action") not in {"post", "skip"}:
            raise StatusError("WORKER_ERROR", "worker status decision was not post or skip")
        state = decision.get("state")
        if (
            not isinstance(state, str)
            or state not in {"success", "failure", "error"}
            or state != candidate["final"]
        ):
            raise StatusError("STATUS_REFUSED", "worker final state does not match the candidate")
        token = read_credential(args.credential_file, args.state, args.clone or args.state)
        try:
            post_status(
                args.api_base,
                args.repository,
                candidate["sha"],
                state,
                candidate["context"],
                token,
            )
        finally:
            token = None
        caller("run.status", {**params, "record": state})

    if not args.credential_file:
        raise StatusError("INVALID_PARAMS", "a live reconcile posts with --credential-file")
    return post


def report_submissions(args):
    """List, inspect, abandon, retry, or repair one poll state's submissions."""

    from .submissions import (
        abandon_submission,
        bound_repository,
        capacity_report,
        inspect_submission,
        list_submissions,
        load_poll_state,
        migrate_submissions,
        recorded_status_states,
        repair_submission,
        retry_submission,
        stored_request,
    )

    directory = args.poll_state or args.state
    command = args.submissions_command
    if command == "migrate":
        try:
            result = migrate_submissions(
                directory,
                caller=_poll_caller(args),
                host=args.host if args.host is not None else args.ssh_host,
                batch_size=args.batch_size,
                dry_run=args.dry_run,
                restart=args.restart,
            )
        except PollError as error:
            print(
                canonical({"error": {"kind": error.kind, "message": str(error)}}), file=sys.stderr
            )
            sys.exit(1)
        print(canonical(result))
        return
    if command == "capacity":
        try:
            result = capacity_report(
                directory,
                alert_after_seconds=args.alert_after_seconds,
                now=datetime.now(UTC),
            )
        except PollError as error:
            print(
                canonical(
                    {"alert": "unknown", "error": {"kind": error.kind, "message": str(error)}}
                ),
                file=sys.stderr,
            )
            sys.exit(2)
        print(canonical(result))
        sys.exit(1 if result["alert"] == "breached" else 0)

    db_path = Path(args.state) / "runs.sqlite3"
    caller = _worker_caller(args.state)

    def recorded(run_id, context, sha):
        return recorded_status_states(db_path, run_id, context, sha)

    def request_for(run_id):
        return stored_request(db_path, run_id)

    def post(sha, state, context):
        if not args.credential_file:
            raise StatusError(
                "INVALID_PARAMS", "a live submission command posts with --credential-file"
            )
        bound = load_poll_state(directory).get("repository")
        repository = bound_repository(bound, args.repository)
        described = caller("worker.describe", {})
        token = read_credential(args.credential_file, args.state, described["repository"])
        try:
            post_status(args.api_base, repository, sha, state, context, token)
        finally:
            token = None

    try:
        if command == "list":
            result = list_submissions(
                directory,
                caller=caller,
                recorded_states=recorded,
                stuck_only=not args.all,
                dry_run=args.dry_run,
            )
        elif command == "inspect":
            result = inspect_submission(
                directory,
                args.key,
                caller=caller,
                recorded_states=recorded,
                dry_run=args.dry_run,
            )
        elif command == "repair":
            result = repair_submission(
                directory,
                args.key,
                caller=caller,
                recorded_states=recorded,
                post=None if args.dry_run else post,
                dry_run=args.dry_run,
            )
        elif command == "abandon":
            result = abandon_submission(
                directory,
                args.key,
                caller=caller,
                post=None if args.dry_run else post,
                reason=args.reason,
                dry_run=args.dry_run,
            )
        elif command == "retry":
            result = retry_submission(
                directory,
                args.key,
                caller=caller,
                request_for=request_for,
                clone=getattr(args, "clone", None),
                dry_run=args.dry_run,
            )
        else:
            raise PollError("INVALID_PARAMS", "submission command is not accepted")
    except StatusError as error:
        _print_status_error(error)
    except PollError as error:
        print(
            canonical({"error": {"kind": error.kind, "message": str(error)}}),
            file=sys.stderr,
        )
        sys.exit(1)
    print(canonical(result))


def report_poll(args):
    """Run one pass and exit. A rate-limit stop is a finished pass."""

    try:
        places = _places_from_args(args)
        caller = None if places is not None else _poll_caller(args)
        result = _run_poll(
            args,
            caller,
            mint_list_token,
            revoke_installation_token,
            places,
        )
    except PollError as error:
        print(
            canonical({"error": {"kind": error.kind, "message": str(error)}}),
            file=sys.stderr,
        )
        sys.exit(1)
    except StatusError as error:
        _print_status_error(error)
    else:
        for warning in result.get("warnings") or []:
            message = warning.get("message") if isinstance(warning, dict) else None
            if isinstance(message, str) and message != "":
                print(message, file=sys.stderr)
        print(canonical(result))


def report_status(args):
    """Post one status after the worker accepts the run. Skip a repeated terminal state."""

    try:
        _one_credential(args.app_key, args.credential_file)
    except StatusError as error:
        _print_status_error(error)
    reply = call(args.state, "run.status", _status_params(args))
    if "error" in reply:
        print(canonical(reply))
        sys.exit(1)
    decision = reply["result"]
    if decision["action"] in {"skip", "disposed"}:
        print(canonical(reply))
        return
    if decision["action"] == "retry":
        print(canonical(reply))
        return
    if decision["action"] != "post":
        raise ValueError("worker status decision was not post, skip, or retry")
    described = call(args.state, "worker.describe", {})
    if "error" in described:
        print(canonical(described))
        sys.exit(1)
    if args.app_key:
        _report_app_status(args, decision, described["result"]["repository"])
        return
    try:
        token = read_credential(args.credential_file, args.state, described["result"]["repository"])
        try:
            post_status(
                args.api_base,
                args.repository,
                args.status_sha,
                decision["state"],
                args.context,
                token,
            )
        finally:
            token = None
    except StatusError as error:
        _print_status_error(error)
    recorded = call(args.state, "run.status", _status_params(args, decision["state"]))
    print(canonical(recorded))
    sys.exit(1 if "error" in recorded else 0)


def _report_app_status(args, decision, repository_root):
    try:
        posted = post_check_flow(
            api_base=args.api_base,
            repository=args.repository,
            sha=args.status_sha,
            context=args.context,
            run_id=args.run_id,
            check_status=decision["check_status"],
            check_conclusion=decision.get("check_conclusion"),
            check_summary_text=decision["check_summary"],
            check_text=decision.get("check_text"),
            check_run_id=decision.get("check_run_id"),
            status_state=decision["state"],
            post_status_request=post_commit_status(decision),
            app_key=args.app_key,
            state_dir=args.state,
            repository_root=repository_root,
            key_dir=getattr(args, "key_dir", None),
        )
    except StatusError as error:
        _print_status_error(error)
    recorded = _record_check(args, decision, posted)
    if posted.error is not None:
        if recorded is not None:
            print(canonical(recorded))
        _print_status_error(posted.error)
    print(canonical(recorded))
    sys.exit(1 if recorded is None or "error" in recorded else 0)


def report_diagnose(args):
    from .diagnose import DiagnoseError, bundle

    try:
        result = bundle(args.state, args.since)
    except DiagnoseError as error:
        print(
            canonical({"error": {"kind": error.kind, "message": str(error)}}),
            file=sys.stderr,
        )
        sys.exit(1)
    print(canonical(result))


def report_oidc_publish(args):
    try:
        key_set = load_key_set(args.key_dir)
        result = publish(key_set, args.issuer, args.out, args.key_dir)
    except OidcError as error:
        print(canonical({"error": {"kind": error.kind, "message": str(error)}}), file=sys.stderr)
        sys.exit(1)
    print(canonical({"oidc": result}))


def _add_key_dir(parser):
    parser.add_argument(
        "--key-dir",
        help=(
            "directory that holds private-key.pem. "
            "Overrides ROOKRUNNER_KEY_DIR. "
            "The default is $XDG_CONFIG_HOME/rookrunner/keys, "
            "or ~/.config/rookrunner/keys when that variable is unset. "
            "The directory is mode 0700 and the file is mode 0600."
        ),
    )


def _add_log_archive_arguments(parser):
    group = parser.add_argument_group(
        "log archive",
        "Copy each finished run's record, masked output and the worker's journal lines for "
        "the run to an S3-compatible bucket, so run.get and run.logs still answer after this "
        "state directory is lost. Off unless endpoint, bucket and credentials are all given. "
        "Retention is the bucket's lifecycle rule.",
    )
    group.add_argument(
        "--log-archive-endpoint", help="https URL of the S3-compatible service, no path"
    )
    group.add_argument("--log-archive-bucket", help="bucket name")
    group.add_argument("--log-archive-region", default="auto", help="signing region (default auto)")
    group.add_argument(
        "--log-archive-prefix", default="", help="key prefix ending in /, default none"
    )
    group.add_argument(
        "--log-archive-credentials",
        help=(
            "private JSON file with access_key_id and secret_access_key; "
            "a write-only token is enough for uploads"
        ),
    )
    group.add_argument(
        "--log-archive-read-credentials",
        help="private JSON file with a token that can read the bucket, for run.get and "
        "run.logs of archived runs (default: the upload credentials)",
    )


def _log_archive_config(args):
    from .log_archive import make_config

    return make_config(
        args.log_archive_endpoint,
        args.log_archive_bucket,
        args.log_archive_credentials,
        region=args.log_archive_region,
        prefix=args.log_archive_prefix,
        read_credentials=args.log_archive_read_credentials,
    )


def main():
    parser = argparse.ArgumentParser(description="Rookrunner development execution contract")
    parser.add_argument(
        "--state",
        required=True,
        help="private state directory; used as poll state for submissions capacity",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    worker = commands.add_parser("worker")
    worker.add_argument("--repository", required=True)
    worker.add_argument(
        "--cap",
        type=int,
        default=1,
        help="maximum jobs executing at once, with separate attempt workspaces (default 1)",
    )
    worker.add_argument(
        "--disk-budget-bytes",
        type=int,
        default=None,
        help=(
            "bytes allowed under the state directory "
            "(default 10*1024**3, GitHub's default 10 GB cache storage per repository; "
            "https://docs.github.com/en/actions/reference/limits)"
        ),
    )
    worker.add_argument(
        "--finished-folder-count",
        type=int,
        default=None,
        help="newest finished run folders kept while younger than 90 days (default 100)",
    )
    worker.add_argument(
        "--network",
        choices=["bridge", "none"],
        default="none",
        help=(
            "Docker network for job containers (default none). "
            "none leaves the job with no egress. "
            "bridge opts in to the public internet and starts service containers. "
            "GitHub-hosted runners have public internet access by default "
            "(https://docs.github.com/en/actions/concepts/runners/private-networking)."
        ),
    )
    worker.add_argument(
        "--docker-context",
        help=(
            "Docker context for every engine call. "
            "The default is the context named default. "
            "ROOKRUNNER_DOCKER_CONTEXT names one when this flag is omitted. "
            "An inherited DOCKER_CONTEXT or DOCKER_HOST does not select the engine."
        ),
    )
    worker.add_argument(
        "--docker-socket",
        action="store_true",
        help=(
            "bind-mount the host Docker engine socket into the job container. "
            "The job keeps its user and is added to the groups that can open "
            "that socket. GitHub requires an active Docker service for "
            "container-dependent work on a self-hosted runner "
            "(https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/monitor-and-troubleshoot#troubleshooting-containers-in-self-hosted-runners). "
            "Off by default. When set, a private Docker volume is mounted at "
            "that volume's mountpoint and TMPDIR, TEMP, and TMP default to "
            "it. Host credential directories stay unmounted. "
            "Startup warns that the exposure includes "
            "~/.config/rookrunner/keys/ and "
            "~/.config/rookrunner/files/. Combined with --app-key or "
            "--secrets, startup refuses unless --runner-image is set and "
            "the key-directory probe exits 0."
        ),
    )
    worker.add_argument(
        "--secrets",
        action="store_true",
        help=(
            "Takes no path. Requires --github-repository owner/name. "
            "When the allowlist matches, a step env or with expression "
            "that is exactly secrets.NAME receives that file's value. "
            "Does not mint a token and does not rewrite run. "
            "Combined with --docker-socket, startup refuses unless "
            "--runner-image is set and the key-directory probe exits 0."
        ),
    )
    worker.add_argument(
        "--github-repository",
        help=(
            "GitHub repository as owner/name. Required with --secrets. "
            "Not a filesystem path. The file store is "
            "~/.config/rookrunner/files/<owner>/<repo>/."
        ),
    )
    worker.add_argument(
        "--app-key",
        help=(
            "private key path for the Rookrunner GitHub App. "
            "The file must be ~/.config/rookrunner/keys/private-key.pem "
            "unless --key-dir or ROOKRUNNER_KEY_DIR sets the directory. "
            "--key-dir wins. The directory is mode 0700 and the file is mode 0600. "
            "worker --app-key opens that file only when a job mints a Contents-read token. "
            "Combined with --docker-socket, startup refuses unless "
            "--runner-image is set and the key-directory probe exits 0."
        ),
    )
    _add_key_dir(worker)
    worker.add_argument(
        "--oidc-issuer",
        help=(
            "issuer URL for job identity tokens. Off by default. "
            "Requires --github-repository and keys in the oidc/ subdirectory of the "
            "key directory; startup refuses when the active key is missing, unreadable, "
            "or below 2048 bits. A job that grants id-token: write on a trusted run "
            "receives ACTIONS_ID_TOKEN_REQUEST_URL and ACTIONS_ID_TOKEN_REQUEST_TOKEN. "
            "The run is trusted when --secret-ref, --secret-pusher, or the default "
            "branch rule matches. Needs --network bridge. Combined with --docker-socket, "
            "startup refuses unless --runner-image is set and the key-directory probe exits 0."
        ),
    )
    worker.add_argument(
        "--oidc-pull-request",
        action="store_true",
        help=(
            "also mint for same-repository pull requests, with sub "
            "repo:OWNER/REPO:pull_request. Forks never receive a token. Requires --oidc-issuer."
        ),
    )
    worker.add_argument(
        "--api-base",
        default=DEFAULT_API_BASE,
        help=f"GitHub API origin (default {DEFAULT_API_BASE})",
    )
    worker.add_argument(
        "--secret-ref",
        action="append",
        default=[],
        help=(
            "one full ref, such as refs/heads/main. Repeat for each ref. "
            "Stored for the allowlist. No secret is read."
        ),
    )
    worker.add_argument(
        "--secret-pusher",
        action="append",
        default=[],
        help=(
            "one GitHub login. Repeat for each login. "
            "Stored for the allowlist and compared with ASCII case folding. "
            "No secret is read."
        ),
    )
    worker.add_argument(
        "--node24",
        help=(
            "unpacked Node.js 24 Linux distribution for the image architecture. "
            "Mounted read-only at /opt/node24 and not added to PATH. "
            "The worker does not download Node."
        ),
    )
    worker.add_argument(
        "--runner-image",
        help=(
            "digest-pinned image used when a submit or poll omits --image "
            "and every selected job has runs-on ubuntu-latest. "
            "The worker does not pull, build, or publish it."
        ),
    )
    worker.add_argument(
        "--passwordless-sudo",
        action="store_true",
        help=(
            "write passwordless sudo for the caller uid on the runner image. "
            "Off by default. The job can become root in its container. "
            "With --docker-socket that is control of the host engine."
        ),
    )
    worker.add_argument(
        "--job-privileges",
        action="store_true",
        help=(
            "add CAP_SYS_CHROOT and a personality seccomp allowance "
            "restricted to values 0, 262144, and 0xffffffff "
            "for job containers. Off by default. "
            "It does not add other capabilities."
        ),
    )
    worker.add_argument(
        "--no-package-cache",
        action="store_true",
        help=(
            "turn the shared cargo package cache off. On by default: trusted jobs of "
            "this repository share a registry, git checkouts, cargo's lock files and "
            "an install root kept under the state directory. Forks, untrusted "
            "overrides and other repositories never use it."
        ),
    )
    worker.add_argument(
        "--package-cache-max-age-days",
        type=int,
        default=None,
        help="remove a package cache namespace nobody used for this many days (default 14)",
    )
    worker.add_argument(
        "--package-cache-max-bytes",
        type=int,
        default=None,
        help="empty a package cache namespace larger than this before a job uses it "
        "(default 6*1024**3)",
    )
    worker.add_argument(
        "--no-compiler-cache",
        action="store_true",
        help=(
            "turn the compiler output cache off. On by default when sccache is "
            "available: it is a directory of the package cache, so it follows the "
            "same trust rules (forks, untrusted overrides and other repositories "
            "get none), size limit and age limit."
        ),
    )
    worker.add_argument(
        "--compiler-cache-binary",
        default=None,
        help=(
            "path to the sccache binary jobs use, mounted read-only. Default: the "
            "sccache found on the worker's PATH. Without a usable binary, jobs run "
            "without a compiler cache."
        ),
    )
    _add_log_archive_arguments(worker)
    plan = commands.add_parser(
        "storage-plan",
        help="report bytes a finished-folder prune would free; nothing is deleted",
    )
    plan.add_argument(
        "--dry-run",
        action="store_true",
        help="required spelling for the read-only plan; the command never deletes",
    )
    plan.add_argument(
        "--disk-budget-bytes",
        type=int,
        default=None,
        help="bytes allowed under the state directory (default 10*1024**3)",
    )
    plan.add_argument(
        "--finished-folder-count",
        type=int,
        default=None,
        help="newest finished run folders kept while younger than 90 days (default 100)",
    )
    commands.add_parser("describe")
    diagnose = commands.add_parser(
        "diagnose",
        help="print a bounded bundle of skipped and not-admitted runs",
    )
    diagnose.add_argument(
        "--since",
        required=True,
        help=(
            "include decisions at or after this time. "
            "A duration is 30s, 5m, 2h, 7d, or 1w. "
            "A timestamp is aware ISO-8601."
        ),
    )
    commands.add_parser("mcp", help="stdio MCP adapter for describe, get, list, and logs")
    dashboard = commands.add_parser(
        "dashboard",
        help="terminal view of runs, logs, artifacts, and cancel",
    )
    dashboard.add_argument(
        "--run",
        metavar="RUN_ID",
        help="open this run first, also an archived run the worker's state no longer holds",
    )
    commands.add_parser(
        "status-page",
        help="read-only page on 127.0.0.1:8765",
    )
    commands.add_parser(
        "health",
        help="print worker health from the state directory",
    )
    snapshot = commands.add_parser(
        "snapshot", help="capture Git inputs locally; does not submit a run"
    )
    snapshot.add_argument("--repository", required=True)
    snapshot.add_argument("--workflow", required=True)
    snapshot.add_argument("--include", action="append", default=[])
    submit = commands.add_parser("submit", help="submit a development fixture or a workflow job")
    submit.add_argument(
        "--backend",
        choices=["development"],
        help="required for a development fixture; accepted and not sent for a workflow job",
    )
    submit.add_argument("--key", required=True, help="persistent submission key; reuse to retry")
    submit.add_argument("--exit-code", type=int)
    submit.add_argument("--delay-ms", type=int)
    submit.add_argument("--output")
    submit.add_argument("--workflow", help="workflow path inside the worker's repository")
    submit.add_argument("--job-id", help="job to run from that workflow")
    submit.add_argument("--event", help="one JSON value stored as the version 1 event input")
    submit.add_argument(
        "--event-name",
        help=(
            "optional event name for a version 1 workflow submit. "
            "It is part of the submission. Omit it to leave github.event_name unset. "
            "push, pull_request, schedule, and workflow_dispatch check on before a run is stored"
        ),
    )
    submit.add_argument(
        "--activity-type",
        help="pull_request activity type. Required when that event is listed in on",
    )
    submit.add_argument(
        "--changed-file",
        action="append",
        help="one path from the caller-supplied diff. Repeat for each file. The first 3000 count",
    )
    submit.add_argument(
        "--commit-count",
        type=int,
        help="commits in a push. More than 1000 skips path filters",
    )
    submit.add_argument(
        "--diff-unavailable",
        action="store_true",
        help="the diff is unavailable, so path filters are skipped",
    )
    submit.add_argument("--image", help="digest-pinned image id or name@sha256 pin")
    follow = commands.add_parser(
        "follow", help="poll status and log pages until the run is terminal"
    )
    follow.add_argument("run_id")
    for name in ("get", "cancel", "logs", "artifacts"):
        command = commands.add_parser(name)
        command.add_argument("run_id")
        if name in {"logs", "artifacts"}:
            command.add_argument("--cursor")
            command.add_argument("--limit", type=int)
    artifact_read = commands.add_parser("artifact-read")
    artifact_read.add_argument("artifact_id")
    artifact_read.add_argument("--offset", type=int)
    artifact_read.add_argument("--limit", type=int)
    listing = commands.add_parser("list")
    listing.add_argument("--cursor")
    listing.add_argument("--limit", type=int)
    listing.add_argument("--filter-state", dest="state_filter")
    status = commands.add_parser("status", help="post one commit status for one workflow run")
    status.add_argument("run_id")
    status.add_argument("--repository", required=True, help="GitHub repository as owner/name")
    status.add_argument("--status-sha", required=True, help="commit that receives the status")
    status.add_argument(
        "--tested-commit",
        required=True,
        help="commit the snapshot base must equal; the pull-request merge commit",
    )
    status.add_argument("--context", required=True)
    status.add_argument(
        "--credential-file",
        help="operator token file read only when a status is posted",
    )
    status.add_argument(
        "--app-key",
        help=(
            "private key path for the Rookrunner GitHub App. "
            "The file must be ~/.config/rookrunner/keys/private-key.pem "
            "unless --key-dir or ROOKRUNNER_KEY_DIR sets the directory. "
            "--key-dir wins. The directory is mode 0700 and the file is mode 0600. "
            "Omit this flag to post a commit status from --credential-file. "
            "Passing both refuses before any HTTP request."
        ),
    )
    _add_key_dir(status)
    status.add_argument(
        "--api-base",
        default=DEFAULT_API_BASE,
        help=f"GitHub API origin (default {DEFAULT_API_BASE})",
    )
    dispatch = commands.add_parser(
        "dispatch",
        help="submit one workflow on the default-branch tip and exit",
    )
    dispatch.add_argument("--repository", required=True, help="GitHub repository as owner/name")
    dispatch.add_argument("--clone", required=True, help="dedicated clone; the worker repository")
    dispatch.add_argument("--workflow", required=True, help="workflow path inside the clone")
    dispatch.add_argument(
        "--image",
        help=(
            "digest-pinned image id or name@sha256 pin. "
            "Omit it to use the worker --runner-image digest"
        ),
    )
    rec = commands.add_parser(
        "reconcile", help="re-post the final status for runs whose last post is pending"
    )
    rec.add_argument("--repository", required=True, help="GitHub repository as owner/name")
    rec.add_argument("--sha", action="append", default=[], help="limit to these commit SHAs")
    rec.add_argument("--dry-run", action="store_true", help="read only; post nothing")
    rec.add_argument("--poll-state", help="poller state directory holding poll.json (to post)")
    rec.add_argument("--app-key", help="GitHub App private key for the read token")
    rec.add_argument("--key-dir", help="directory holding the GitHub App id files")
    rec.add_argument("--clone", help="worker clone; needed to mint an app token")
    rec.add_argument("--credential-file", help="token file for the GitHub reads and posts")
    rec.add_argument("--api-base", default=DEFAULT_API_BASE)
    submissions = commands.add_parser(
        "submissions",
        help="inspect poll submissions and report capacity waits",
    )
    submission_commands = submissions.add_subparsers(dest="submissions_command", required=True)

    def _submission_parser(name, help_text, *, key):
        parser = submission_commands.add_parser(name, help=help_text)
        parser.add_argument(
            "--poll-state",
            help="directory holding poll.json; default is --state",
        )
        if name != "capacity":
            parser.add_argument(
                "--dry-run",
                action="store_true",
                help="read and decide; post nothing, submit nothing, and write nothing",
            )
            parser.add_argument("--repository", help="GitHub repository as owner/name")
            parser.add_argument(
                "--credential-file",
                help="operator token file read only when a status is posted",
            )
            parser.add_argument("--api-base", default=DEFAULT_API_BASE)
        if name == "list":
            parser.add_argument(
                "--all",
                action="store_true",
                help="include submissions that already have a final commit status",
            )
        if key:
            parser.add_argument("key", help="poll submission key or run id")
        return parser

    _submission_parser("list", "list poll submissions that have no final commit status", key=False)
    _submission_parser("inspect", "show one poll submission and its worker status", key=True)
    migration = submission_commands.add_parser(
        "migrate", help="migrate one bounded batch of legacy reporting references; no GitHub posts"
    )
    migration.add_argument("--poll-state", help="directory holding poll.json; default is --state")
    migration.add_argument("--dry-run", action="store_true", help="report only; write nothing")
    migration.add_argument("--batch-size", type=int, default=100)
    migration.add_argument("--ssh-host", help="worker SSH destination")
    migration.add_argument("--remote-state", help="worker state directory on the SSH host")
    migration.add_argument(
        "--host", help="persisted placement name; default is the SSH destination"
    )
    migration.add_argument(
        "--restart", action="store_true", help="rescan after a worker becomes reachable"
    )
    capacity = _submission_parser(
        "capacity", "report persisted capacity waits for one repository", key=False
    )
    capacity.add_argument(
        "--alert-after-seconds",
        type=int,
        help="mark the alert breached when the oldest wait reaches this positive age",
    )
    abandon = _submission_parser(
        "abandon",
        "post error for one submission and retire it; never post success",
        key=True,
    )
    abandon.add_argument("--reason", help="operator reason stored in the audited tombstone")
    retry = _submission_parser(
        "retry",
        "submit one successor of a failed push or pull-request submission",
        key=True,
    )
    retry.add_argument("--clone", help="dedicated clone; must be the worker repository")
    _submission_parser(
        "repair",
        "post the missing final commit status, including error after a setup failure",
        key=True,
    )
    poll = commands.add_parser("poll", help="run one poll pass for one owner repository")
    poll.add_argument("--repository", help="GitHub repository as owner/name")
    poll.add_argument("--clone", help="dedicated clone; the worker repository")
    poll.add_argument(
        "--job",
        action="append",
        nargs=2,
        metavar=("WORKFLOW", "JOB_ID"),
        help="workflow path inside the clone and the job to run; repeat for each job",
    )
    poll.add_argument(
        "--image",
        help=(
            "digest-pinned image id or name@sha256 pin. "
            "Omit it to use the worker --runner-image digest"
        ),
    )
    poll.add_argument(
        "--credential-file",
        help="operator token file read only when a status is posted",
    )
    poll.add_argument(
        "--app-key",
        help=(
            "private key path for the Rookrunner GitHub App. "
            "The file must be ~/.config/rookrunner/keys/private-key.pem "
            "unless --key-dir or ROOKRUNNER_KEY_DIR sets the directory. "
            "--key-dir wins. The directory is mode 0700 and the file is mode 0600. "
            "Omit this flag to post a commit status from --credential-file. "
            "Passing both refuses before any HTTP request."
        ),
    )
    _add_key_dir(poll)
    poll.add_argument(
        "--api-base",
        default=DEFAULT_API_BASE,
        help=f"GitHub API origin (default {DEFAULT_API_BASE})",
    )
    poll.add_argument(
        "--place",
        action="append",
        help=(
            "one worker in placement order, as a JSON object with name, state, "
            "cap, and image, and optional ssh and jobs keys. jobs is a list of "
            "configured --job ids allowed there. Repeat for each worker. "
            "Omit it to keep one local socket or one --ssh-host."
        ),
    )
    poll.add_argument(
        "--retry-failed",
        metavar="KEY",
        help="retry one failed poll submission at the current push/PR commit; current trust gates apply",
    )
    poll.add_argument(
        "--allow-pr-workflow-sha",
        action="append",
        default=[],
        help=(
            "exact head SHA of one pull request whose workflow-file change may run, "
            "for one invocation. Repeat for each SHA. A new push does not match."
        ),
    )
    poll.add_argument(
        "--allow-untrusted",
        action="append",
        default=[],
        help=(
            "SHA of one untrusted pull-request head or push tip that may run. "
            "Repeat for each run. Omit it to refuse untrusted code."
        ),
    )
    poll.add_argument(
        "--allow-pr-workflow",
        action="append",
        default=[],
        help=(
            "author association that may run a pull request which changes a "
            "workflow file. OWNER, MEMBER, or COLLABORATOR. Repeat for each "
            "association. With it, an author with another association runs "
            "when the repository reports write, maintain, or admin permission. "
            "Omit it to refuse those pull requests."
        ),
    )
    poll.add_argument(
        "--workflow-app-author-id",
        type=int,
        help=(
            "numeric GitHub account id of the App bot whose same-repository pull "
            "requests may change a workflow file. On a worker with no network, "
            "docker socket, secrets, app key, oidc, sudo, or job privileges the "
            "change runs. On any other worker it runs only after an approving "
            "review of the exact head by --workflow-app-reviewer-id."
        ),
    )
    poll.add_argument(
        "--workflow-app-reviewer-id",
        type=int,
        help=(
            "numeric GitHub account id of the reviewers App bot whose approval "
            "of the exact head lets a privileged worker run the author App's "
            "workflow change. It must differ from --workflow-app-author-id."
        ),
    )
    poll.add_argument(
        "--ssh-host",
        help=(
            "reach the worker with ssh -o BatchMode=yes. "
            "The remote command is the local client. No listen port is opened."
        ),
    )
    poll.add_argument(
        "--remote-state",
        help="worker state directory on the ssh host. Set only with --ssh-host.",
    )
    poll.add_argument(
        "poll_operation",
        nargs="?",
        choices=("inspect", "abandon", "retry", "repair"),
        help="inspect or recover one durable poll submission instead of running a pass",
    )
    poll.add_argument("key", nargs="?", help="poll submission key or run id")
    poll.add_argument("--poll-state", help="directory holding poll.json; default is --state")
    poll.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "for a recovery operation, read and decide; "
            "post nothing, submit nothing, and write nothing"
        ),
    )
    poll.add_argument("--reason", help="operator reason required by poll abandon")
    commands.add_parser(
        "call",
        help="send one JSON-RPC request from stdin to the local worker socket",
    )
    oidc = commands.add_parser("oidc", help="job identity token keys")
    oidc_commands = oidc.add_subparsers(dest="oidc_command", required=True)
    oidc_publish = oidc_commands.add_parser(
        "publish",
        help=(
            "write .well-known/openid-configuration and .well-known/jwks.json "
            "from the keys in the oidc/ subdirectory of the key directory. "
            "Only public key members are written."
        ),
    )
    oidc_publish.add_argument(
        "--issuer",
        required=True,
        help="issuer URL: https, no query, no fragment, no trailing slash",
    )
    oidc_publish.add_argument("--out", required=True, help="directory to upload to the issuer host")
    _add_key_dir(oidc_publish)
    check = commands.add_parser(
        "check",
        help="compare one workflow job with the capability floor of a deployed engine",
    )
    check.add_argument("--workflow", required=True, help="path of the workflow file to read")
    check.add_argument("--job-id", required=True, help="job to check, including the jobs it needs")
    check.add_argument(
        "--repository",
        help=(
            "directory of local reusable workflows and local actions. "
            "Omit it to check one file that does not call them."
        ),
    )
    check.add_argument(
        "--engine-version",
        help=(
            "deployed engine version, such as 0.1.16. "
            "Omit it to use the version worker.describe reports for --state."
        ),
    )
    args = parser.parse_args()
    if args.command == "poll" and args.poll_operation is not None:
        if args.key is None:
            parser.error(f"poll {args.poll_operation} requires KEY")
        if args.poll_operation == "abandon" and not args.reason:
            parser.error("poll abandon requires --reason")
        args.submissions_command = args.poll_operation
    elif args.command == "poll":
        recovery_flags = (
            ("--dry-run", args.dry_run),
            ("--poll-state", args.poll_state is not None),
            ("--reason", args.reason is not None),
        )
        for flag, present in recovery_flags:
            if present:
                parser.error(f"{flag} requires a poll recovery operation")
        if args.repository is None or args.clone is None:
            parser.error("a poll pass requires --repository and --clone")
        if not args.job:
            parser.error("poll requires at least one --job WORKFLOW JOB_ID")
    try:
        if args.command == "mcp":
            from .mcp import serve_stdio

            serve_stdio(args.state)
            return
        if args.command == "dashboard":
            from .dashboard import serve_terminal

            serve_terminal(args.state, args.run)
            return
        if args.command == "status-page":
            from .status_page import serve as serve_page

            serve_page(args.state)
            return
        if args.command == "health":
            from .health import observe

            print(canonical(observe(args.state)), flush=True)
            return
        if args.command == "snapshot":
            result = SourceCapture(args.repository, args.state).capture(args.workflow, args.include)
            print(canonical({"snapshot": result}))
            return
        if args.command == "check":
            report_check(args)
            return
        if args.command == "status":
            report_status(args)
            return
        if args.command == "dispatch":
            report_dispatch(args)
            return
        if args.command == "poll":
            if args.poll_operation is None:
                report_poll(args)
            else:
                report_submissions(args)
            return
        if args.command == "reconcile":
            report_reconcile(args)
            return
        if args.command == "submissions":
            report_submissions(args)
            return
        if args.command == "call":
            _call_stdio(args.state)
            return
        if args.command == "oidc":
            report_oidc_publish(args)
            return
        if args.command == "diagnose":
            report_diagnose(args)
            return
        if args.command == "storage-plan":
            report = storage_plan(
                args.state,
                args.disk_budget_bytes,
                args.finished_folder_count,
            )
            print(canonical(report))
            return
        if args.command == "worker":
            serve(
                args.repository,
                args.state,
                args.disk_budget_bytes,
                args.network,
                args.docker_socket,
                cap=args.cap,
                node24=args.node24,
                runner_image=args.runner_image,
                passwordless_sudo=args.passwordless_sudo,
                job_privileges=args.job_privileges,
                secrets=args.secrets,
                github_repository=args.github_repository,
                app_key=args.app_key,
                secret_refs=args.secret_ref,
                secret_pushers=args.secret_pusher,
                api_base=args.api_base,
                key_dir=args.key_dir,
                docker_context=args.docker_context,
                oidc_issuer=args.oidc_issuer,
                oidc_pull_request=args.oidc_pull_request,
                finished_folder_count=args.finished_folder_count,
                package_cache=not args.no_package_cache,
                package_cache_max_age=(
                    None
                    if args.package_cache_max_age_days is None
                    else args.package_cache_max_age_days * 24 * 60 * 60
                ),
                package_cache_max_bytes=args.package_cache_max_bytes,
                compiler_cache=not args.no_compiler_cache,
                compiler_cache_binary=args.compiler_cache_binary,
                log_archive=_log_archive_config(args),
            )
            return
        if args.command == "describe":
            method, params = "worker.describe", {}
        elif args.command == "artifact-read":
            method = "artifact.read"
            params = {"artifact_id": args.artifact_id}
            for name in ("offset", "limit"):
                if getattr(args, name, None) is not None:
                    params[name] = getattr(args, name)
        elif args.command == "submit":
            method, params = "run.submit", submit_params(parser, args)
        elif args.command == "follow":
            reply = follow_run(args.state, args.run_id)
            if "error" in reply:
                print(canonical(reply))
                sys.exit(1)
            record = reply["result"]
            succeeded = record["state"] == "succeeded" and record["exit_code"] == 0
            sys.exit(0 if succeeded else 1)
        else:
            method = "run." + args.command
            params = {"run_id": args.run_id} if hasattr(args, "run_id") else {}
            for name in ("cursor", "limit"):
                if getattr(args, name, None) is not None:
                    params[name] = getattr(args, name)
            if args.command == "cancel":
                params["version"] = 0
            if args.command == "list" and args.state_filter is not None:
                params["state"] = args.state_filter
        reply = call(args.state, method, params)
        print(canonical(reply))
        # Exit zero means this protocol operation succeeded, not that a run succeeded.
        sys.exit(1 if "error" in reply else 0)
    except CaptureError as error:
        print(canonical({"error": {"kind": error.kind, "message": str(error)}}), file=sys.stderr)
        sys.exit(1)
    except sqlite3.Error:
        print(
            canonical(
                {
                    "error": {
                        "kind": "CLIENT_ERROR",
                        "message": "worker storage could not be opened or initialized",
                    }
                }
            ),
            file=sys.stderr,
        )
        sys.exit(1)
    except (OSError, ValueError) as error:
        print(
            canonical({"error": {"kind": "CLIENT_ERROR", "message": str(error)}}), file=sys.stderr
        )
        sys.exit(1)

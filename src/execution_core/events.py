# SPDX-License-Identifier: MIT

"""Bounded in-memory event bus, live run progress, and incremental test parser.

All data entering the event bus is expected to be already masked by the caller
(for example via `commands.LogStream`). No disk I/O or blocking socket writes
happen while holding the bus lock.
"""

from collections import deque
from datetime import UTC, datetime
import re
import threading

from .protocol import TERMINAL, Fault

MAX_EVENT_RING = 2000
MAX_SUBSCRIBER_QUEUE = 512
MAX_SUBSCRIBERS = 16
MAX_COMPLETED_PROGRESS = 100
MAX_LOG_LINE_BYTES = 4096
MAX_TEST_NAME_CHARS = 512
MAX_STEP_NAME_CHARS = 256

_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_CARGO_SUITE = re.compile(r"^\s*Running\s+(?:unittests\s+|tests/)?(.+?)(?:\s+\([^)]+\))?\s*$")
_CARGO_TEST = re.compile(r"^test\s+(?!result:)(.+?)\s+\.\.\.\s+(ok|FAILED|ignored)(?:\s+.*)?$")
_NEXTEST_LINE = re.compile(r"^\s*(PASS|FAIL|SKIP|LEAK)\s+\[\s*([0-9.]+)s\]\s+(\S+)\s+(.+?)\s*$")
_PYTEST_LINE = re.compile(
    r"^([^\s]+::[^\s]+)\s+(PASSED|FAILED|SKIPPED|XFAIL|XPASS|ERROR)(?:\s+\[.*\])?\s*$"
)
_GO_RUN = re.compile(r"^=== RUN\s+(\S+)\s*$")
_GO_RESULT = re.compile(r"^\s*--- (PASS|FAIL|SKIP):\s+(\S+)\s+\(([0-9.]+)s\)\s*$")
_TAP_OK = re.compile(r"^ok(?:\s+\d+)?(?:\s+-\s+|\s+)(.+?)\s*$")
_TAP_NOT_OK = re.compile(r"^not ok(?:\s+\d+)?(?:\s+-\s+|\s+)(.+?)\s*$")
_SHELL_RESULT = re.compile(r"^(ok|FAIL|SKIP)\s{2,}(.+?)\s*$")
_UNITTEST_LINE = re.compile(
    r"^(\S+\s+\([^)]+\))\s+\.\.\.\s+(ok|FAIL|ERROR|skipped(?:\s+.*)?|expected failure|unexpected success)\s*$"
)


def _utc_now():
    return datetime.now(UTC).isoformat()


def _clean_text(text, max_chars):
    if not isinstance(text, str):
        return ""
    cleaned = text.replace("\0", "").replace("\r", "").replace("\n", " ").strip()
    if len(cleaned) > max_chars:
        return cleaned[:max_chars]
    return cleaned


def _truncate_utf8(text, max_bytes):
    if not isinstance(text, str):
        return ""
    text = text.replace("\0", "")
    encoded = text.encode("utf-8", "replace")
    if len(encoded) <= max_bytes:
        return encoded.decode("utf-8", "replace")
    return encoded[:max_bytes].decode("utf-8", "ignore")


class TestProgressParser:
    """Stateful incremental parser for common CI test runner output lines."""

    def __init__(self):
        self.suite = None

    def feed_line(self, line):
        """Parse one masked output line and return a list of `(event_type, data)`."""

        if not isinstance(line, str) or not line:
            return []
        plain = _ANSI_ESCAPE.sub("", line).rstrip("\r\n")
        if not plain or plain.isspace():
            return []

        suite_match = _CARGO_SUITE.match(plain)
        if suite_match:
            candidate = _clean_text(suite_match.group(1), MAX_STEP_NAME_CHARS)
            if candidate:
                self.suite = candidate
            return []

        cargo_match = _CARGO_TEST.match(plain)
        if cargo_match:
            name = _clean_text(cargo_match.group(1), MAX_TEST_NAME_CHARS)
            outcome = cargo_match.group(2)
            if not name:
                return []
            event_type = {
                "ok": "test.passed",
                "FAILED": "test.failed",
                "ignored": "test.skipped",
            }[outcome]
            payload = {"name": name}
            if self.suite:
                payload["suite"] = self.suite
            return [(event_type, payload)]

        nextest_match = _NEXTEST_LINE.match(plain)
        if nextest_match:
            outcome, seconds, suite, name = nextest_match.groups()
            clean_name = _clean_text(name, MAX_TEST_NAME_CHARS)
            if not clean_name:
                return []
            event_type = {
                "PASS": "test.passed",
                "LEAK": "test.passed",
                "FAIL": "test.failed",
                "SKIP": "test.skipped",
            }[outcome]
            payload = {
                "name": clean_name,
                "suite": _clean_text(suite, MAX_STEP_NAME_CHARS),
                "duration_ms": int(float(seconds) * 1000),
            }
            return [(event_type, payload)]

        pytest_match = _PYTEST_LINE.match(plain)
        if pytest_match:
            name, outcome = pytest_match.groups()
            clean_name = _clean_text(name, MAX_TEST_NAME_CHARS)
            if not clean_name:
                return []
            if outcome in {"PASSED", "XPASS"}:
                event_type = "test.passed"
            elif outcome in {"FAILED", "ERROR"}:
                event_type = "test.failed"
            else:
                event_type = "test.skipped"
            return [(event_type, {"name": clean_name})]

        go_run = _GO_RUN.match(plain)
        if go_run:
            clean_name = _clean_text(go_run.group(1), MAX_TEST_NAME_CHARS)
            return [("test.started", {"name": clean_name})] if clean_name else []

        go_result = _GO_RESULT.match(plain)
        if go_result:
            outcome, name, seconds = go_result.groups()
            clean_name = _clean_text(name, MAX_TEST_NAME_CHARS)
            if not clean_name:
                return []
            event_type = {
                "PASS": "test.passed",
                "FAIL": "test.failed",
                "SKIP": "test.skipped",
            }[outcome]
            return [(event_type, {"name": clean_name, "duration_ms": int(float(seconds) * 1000)})]

        unittest_match = _UNITTEST_LINE.match(plain)
        if unittest_match:
            name, outcome = unittest_match.groups()
            clean_name = _clean_text(name, MAX_TEST_NAME_CHARS)
            if not clean_name:
                return []
            if outcome == "ok":
                event_type = "test.passed"
            elif outcome in {"FAIL", "ERROR", "unexpected success"}:
                event_type = "test.failed"
            else:
                event_type = "test.skipped"
            return [(event_type, {"name": clean_name})]

        shell_match = _SHELL_RESULT.match(plain)
        if shell_match:
            outcome, name = shell_match.groups()
            clean_name = _clean_text(name, MAX_TEST_NAME_CHARS)
            if not clean_name:
                return []
            event_type = {
                "ok": "test.passed",
                "FAIL": "test.failed",
                "SKIP": "test.skipped",
            }[outcome]
            return [(event_type, {"name": clean_name})]

        tap_not_ok = _TAP_NOT_OK.match(plain)
        if tap_not_ok:
            raw_name = tap_not_ok.group(1)
            event_type = "test.skipped" if "# TODO" in raw_name.upper() else "test.failed"
            clean_name = _clean_text(raw_name, MAX_TEST_NAME_CHARS)
            return [(event_type, {"name": clean_name})] if clean_name else []

        tap_ok = _TAP_OK.match(plain)
        if tap_ok:
            raw_name = tap_ok.group(1)
            upper = raw_name.upper()
            event_type = (
                "test.skipped" if ("# SKIP" in upper or "# TODO" in upper) else "test.passed"
            )
            clean_name = _clean_text(raw_name, MAX_TEST_NAME_CHARS)
            return [(event_type, {"name": clean_name})] if clean_name else []

        return []


class Subscriber:
    """Bounded per-connection queue. Slow readers overflow instead of stalling writers."""

    def __init__(self, sub_id, *, run_id=None, repository=None, include_logs=False, maxlen=None):
        self.sub_id = sub_id
        self.run_id = run_id
        self.repository = repository
        self.include_logs = include_logs
        self._maxlen = MAX_SUBSCRIBER_QUEUE if maxlen is None else maxlen
        self._queue = deque()
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._overflowed = False
        self._closed = False
        self._close_reason = None

    def matches(self, event):
        if self.run_id is not None and event.get("run_id") != self.run_id:
            return False
        if self.repository is not None and event.get("repository") != self.repository:
            return False
        return self.include_logs or event.get("type") != "log.line"

    def push(self, event):
        """Enqueue one event without blocking. Returns False if overflowed or closed."""

        with self._lock:
            if self._closed or self._overflowed:
                return False
            if len(self._queue) >= self._maxlen:
                self._overflowed = True
                self._close_reason = "CURSOR_EXPIRED"
                self._queue.clear()
                self._cond.notify_all()
                return False
            self._queue.append(event)
            self._cond.notify_all()
            return True

    def close(self, reason="WORKER_STOPPING"):
        with self._lock:
            self._closed = True
            if self._close_reason is None:
                self._close_reason = reason
            self._cond.notify_all()

    def pop(self, timeout=1.0):
        """Return `(kind, payload)` where kind is 'event', 'closed', or 'timeout'."""

        with self._lock:
            if not self._queue and not self._overflowed and not self._closed:
                self._cond.wait(timeout)
            if self._overflowed:
                return ("closed", self._close_reason or "CURSOR_EXPIRED")
            if self._queue:
                return ("event", self._queue.popleft())
            if self._closed:
                return ("closed", self._close_reason or "WORKER_STOPPING")
            return ("timeout", None)


def _copy_progress(entry):
    return {
        "run_id": entry["run_id"],
        "repository": entry["repository"],
        "workflow": entry["workflow"],
        "job_id": entry["job_id"],
        "state": entry["state"],
        "started_at": entry["started_at"],
        "finished_at": entry["finished_at"],
        "step_index": entry["step_index"],
        "step_count": entry["step_count"],
        "current_step": entry["current_step"],
        "current_test": entry["current_test"],
        "tests": dict(entry["tests"]),
        "steps": [dict(step) for step in entry["steps"]],
    }


def summary_progress(progress):
    """Compact progress block embedded in `status.view` for active/tracked runs."""

    if progress is None:
        return None
    return {
        "step_index": progress["step_index"],
        "step_count": progress["step_count"],
        "current_step": progress["current_step"],
        "current_test": progress["current_test"],
        "tests": dict(progress["tests"]),
    }


class EventBus:
    """Thread-safe monotonic event ring, live progress tracker, and fan-out bus."""

    def __init__(
        self,
        *,
        ring_size=MAX_EVENT_RING,
        max_subscribers=MAX_SUBSCRIBERS,
        subscriber_queue=MAX_SUBSCRIBER_QUEUE,
    ):
        self._lock = threading.Lock()
        self._seq = 0
        self._ring = deque(maxlen=ring_size)
        self._max_subscribers = max_subscribers
        self._subscriber_queue = subscriber_queue
        self._subscribers = {}
        self._next_sub_id = 1
        self._active_runs = {}
        self._completed_runs = {}
        self._completed_order = deque()
        self._parsers = {}

    @property
    def seq(self):
        with self._lock:
            return self._seq

    def subscriber_count(self):
        with self._lock:
            return len(self._subscribers)

    def subscribe(self, *, after_seq=None, run_id=None, repository=None, include_logs=False):
        """Atomically validate cursor, snapshot state + missed events, and register subscriber."""

        with self._lock:
            if len(self._subscribers) >= self._max_subscribers:
                raise Fault("QUEUE_FULL", "maximum concurrent event subscribers reached")
            replayed = []
            if after_seq is not None:
                if after_seq > self._seq:
                    raise Fault("CURSOR_EXPIRED", "requested sequence is ahead of worker sequence")
                if after_seq < self._seq:
                    if not self._ring:
                        raise Fault(
                            "CURSOR_EXPIRED", "requested sequence is older than retained events"
                        )
                    oldest = self._ring[0]["seq"]
                    if after_seq < oldest - 1:
                        raise Fault(
                            "CURSOR_EXPIRED", "requested sequence is older than retained events"
                        )
                    for event in self._ring:
                        if event["seq"] <= after_seq:
                            continue
                        if run_id is not None and event.get("run_id") != run_id:
                            continue
                        if repository is not None and event.get("repository") != repository:
                            continue
                        if not include_logs and event.get("type") == "log.line":
                            continue
                        replayed.append(event)
            sub_id = self._next_sub_id
            self._next_sub_id += 1
            subscriber = Subscriber(
                sub_id,
                run_id=run_id,
                repository=repository,
                include_logs=include_logs,
                maxlen=self._subscriber_queue,
            )
            self._subscribers[sub_id] = subscriber
            active = []
            for entry in self._active_runs.values():
                if run_id is not None and entry["run_id"] != run_id:
                    continue
                if repository is not None and entry["repository"] != repository:
                    continue
                active.append(_copy_progress(entry))
            snapshot = {
                "seq": self._seq,
                "active_runs": active,
                "events": replayed,
            }
            return subscriber, snapshot

    def unsubscribe(self, subscriber):
        with self._lock:
            self._subscribers.pop(subscriber.sub_id, None)
        subscriber.close("UNSUBSCRIBED")

    def close_all(self, reason="WORKER_STOPPING"):
        with self._lock:
            subs = list(self._subscribers.values())
            self._subscribers.clear()
        for subscriber in subs:
            subscriber.close(reason)

    def progress(self, run_id):
        """Return live or recently completed progress for `run_id`, or None."""

        with self._lock:
            entry = self._active_runs.get(run_id)
            if entry is not None:
                return _copy_progress(entry)
            completed = self._completed_runs.get(run_id)
            if completed is not None:
                return _copy_progress(completed)
            return None

    def publish(self, event_type, *, run_id, repository=None, data=None):
        """Publish one event, updating live state and fanning out to matching subscribers."""

        payload = {} if data is None else dict(data)
        with self._lock:
            ts = _utc_now()
            event = self._emit_locked(event_type, run_id, repository, payload, ts)
            self._apply_state_locked(event_type, run_id, repository, payload, ts)
            return event

    def emit_log_line(
        self,
        *,
        run_id,
        repository=None,
        job_id=None,
        step_index=None,
        step_name=None,
        stream="stdout",
        line="",
    ):
        """Publish a masked log line and any test progress events parsed from it."""

        bounded = _truncate_utf8(line, MAX_LOG_LINE_BYTES)
        log_data = {
            "stream": stream if stream in {"stdout", "stderr"} else "stdout",
            "line": bounded,
        }
        if job_id is not None:
            log_data["job_id"] = job_id
        if step_index is not None:
            log_data["step_index"] = step_index
        if step_name is not None:
            log_data["step_name"] = _clean_text(step_name, MAX_STEP_NAME_CHARS)

        with self._lock:
            ts = _utc_now()
            log_event = self._emit_locked("log.line", run_id, repository, log_data, ts)
            parser_key = (run_id, step_index)
            parser = self._parsers.get(parser_key)
            if parser is None:
                parser = TestProgressParser()
                self._parsers[parser_key] = parser
            parsed = parser.feed_line(bounded)
            for test_type, test_data in parsed:
                event_payload = dict(test_data)
                if job_id is not None:
                    event_payload["job_id"] = job_id
                if step_index is not None:
                    event_payload["step_index"] = step_index
                self._emit_locked(test_type, run_id, repository, event_payload, ts)
                self._apply_state_locked(test_type, run_id, repository, event_payload, ts)
            return log_event

    def _emit_locked(self, event_type, run_id, repository, data, ts):
        self._seq += 1
        event = {
            "seq": self._seq,
            "ts": ts,
            "type": event_type,
            "run_id": run_id,
            "repository": repository,
            "data": data,
        }
        self._ring.append(event)
        for subscriber in list(self._subscribers.values()):
            if subscriber.matches(event):
                subscriber.push(event)
        return event

    def _ensure_active_locked(self, run_id, repository, ts):
        entry = self._active_runs.get(run_id)
        if entry is None:
            entry = {
                "run_id": run_id,
                "repository": repository,
                "workflow": None,
                "job_id": None,
                "state": "running",
                "started_at": ts,
                "finished_at": None,
                "step_index": None,
                "step_count": None,
                "current_step": None,
                "current_test": None,
                "tests": {"passed": 0, "failed": 0, "skipped": 0},
                "steps": [],
            }
            self._active_runs[run_id] = entry
        elif repository is not None and entry["repository"] is None:
            entry["repository"] = repository
        return entry

    def _find_or_add_step_locked(self, entry, index, step_id, name, job_id):
        for item in entry["steps"]:
            if item["index"] == index and item.get("job_id") == job_id:
                return item
        item = {
            "index": index,
            "id": step_id,
            "name": _clean_text(name, MAX_STEP_NAME_CHARS) if isinstance(name, str) else None,
            "job_id": job_id,
            "status": "pending",
            "exit_code": None,
            "started_at": None,
            "finished_at": None,
        }
        entry["steps"].append(item)
        return item

    def _apply_state_locked(self, event_type, run_id, repository, data, ts):
        if event_type == "run.started":
            entry = self._ensure_active_locked(run_id, repository, ts)
            entry["state"] = "running"
            if data.get("workflow") is not None:
                entry["workflow"] = data["workflow"]
            if data.get("job_id") is not None:
                entry["job_id"] = data["job_id"]
            if data.get("started_at") is not None:
                entry["started_at"] = data["started_at"]
            return

        if event_type == "job.started":
            entry = self._ensure_active_locked(run_id, repository, ts)
            job_id = data.get("job_id")
            if job_id is not None:
                entry["job_id"] = job_id
            step_count = data.get("step_count")
            if isinstance(step_count, int) and step_count >= 0:
                entry["step_count"] = step_count
            for step in data.get("steps") or ():
                if isinstance(step, dict) and isinstance(step.get("index"), int):
                    self._find_or_add_step_locked(
                        entry,
                        step["index"],
                        step.get("id"),
                        step.get("name"),
                        job_id,
                    )
            return

        if event_type == "step.started":
            entry = self._ensure_active_locked(run_id, repository, ts)
            index = data.get("index")
            job_id = data.get("job_id") or entry["job_id"]
            name = data.get("name") or data.get("id")
            step_count = data.get("step_count")
            if isinstance(step_count, int) and step_count >= 0:
                entry["step_count"] = step_count
            if isinstance(index, int):
                entry["step_index"] = index
                step_entry = self._find_or_add_step_locked(
                    entry, index, data.get("id"), name, job_id
                )
                step_entry["status"] = "running"
                step_entry["started_at"] = ts
                self._parsers[(run_id, index)] = TestProgressParser()
            entry["current_step"] = (
                _clean_text(name, MAX_STEP_NAME_CHARS) if isinstance(name, str) and name else None
            )
            entry["current_test"] = None
            return

        if event_type == "step.finished":
            entry = self._active_runs.get(run_id)
            if entry is None:
                return
            index = data.get("index")
            job_id = data.get("job_id") or entry["job_id"]
            name = data.get("name") or data.get("id")
            if isinstance(index, int):
                step_entry = self._find_or_add_step_locked(
                    entry, index, data.get("id"), name, job_id
                )
                status = data.get("status")
                if status in {"succeeded", "failed", "skipped"}:
                    step_entry["status"] = status
                exit_code = data.get("exit_code")
                step_entry["exit_code"] = exit_code if type(exit_code) is int else None
                step_entry["finished_at"] = ts
                self._parsers.pop((run_id, index), None)
            entry["current_test"] = None
            return

        if event_type == "test.started":
            entry = self._active_runs.get(run_id)
            if entry is not None:
                name = data.get("name")
                if isinstance(name, str) and name:
                    entry["current_test"] = _clean_text(name, MAX_TEST_NAME_CHARS)
            return

        if event_type in {"test.passed", "test.failed", "test.skipped"}:
            entry = self._active_runs.get(run_id)
            if entry is not None:
                name = data.get("name")
                if isinstance(name, str) and name:
                    entry["current_test"] = _clean_text(name, MAX_TEST_NAME_CHARS)
                bucket = event_type.split(".", 1)[1]
                entry["tests"][bucket] += 1
            return

        if event_type == "run.finished":
            entry = self._active_runs.pop(run_id, None)
            for key in [k for k in self._parsers if k[0] == run_id]:
                self._parsers.pop(key, None)
            if entry is None:
                return
            state = data.get("state")
            if state in TERMINAL:
                entry["state"] = state
            entry["finished_at"] = data.get("finished_at") or ts
            entry["current_test"] = None
            if run_id not in self._completed_runs:
                self._completed_order.append(run_id)
            self._completed_runs[run_id] = entry
            while len(self._completed_order) > MAX_COMPLETED_PROGRESS:
                evicted = self._completed_order.popleft()
                self._completed_runs.pop(evicted, None)

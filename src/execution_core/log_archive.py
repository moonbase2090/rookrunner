# SPDX-License-Identifier: MIT

"""Copies of finished runs in an S3-compatible bucket, off the worker host.

A worker configured with an archive uploads each finished run's record, its
masked job output and the worker's own journal lines from the run's time
window. A worker whose state directory was lost can still answer `run.get`
and `run.logs` for that run from the bucket.

The bucket, its retention rule and its credentials are the deployment's. This
module creates none of them and holds no default endpoint. Requests use path
style addressing (`<endpoint>/<bucket>/<key>`) and AWS Signature Version 4,
which S3 and S3-compatible stores accept. Only the standard library is used.
"""

from dataclasses import dataclass
from datetime import datetime, UTC
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import urllib.error
import urllib.parse
import urllib.request

FORMAT = 1
TIMEOUT_SECONDS = 30
MAX_MANIFEST_BYTES = 1 << 20
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
_UNRESERVED = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.~")
_BUCKET = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
_REGION = re.compile(r"^[a-z0-9-]{1,32}$")
_PREFIX = re.compile(r"^(?:[A-Za-z0-9._-]+/)*$")
_RUN_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def archivable_run_id(run_id):
    """Whether a run id can name archive objects without escaping."""
    return isinstance(run_id, str) and _RUN_ID.fullmatch(run_id) is not None


class ArchiveError(Exception):
    """An archive request failed. The message never carries a credential."""


@dataclass(frozen=True)
class Credentials:
    access_key_id: str
    secret_access_key: str

    def __repr__(self):
        return f"Credentials(access_key_id={self.access_key_id!r}, secret_access_key=<redacted>)"


@dataclass(frozen=True)
class ArchiveConfig:
    endpoint: str
    bucket: str
    region: str
    prefix: str
    write: Credentials
    read: Credentials | None = None

    def public(self):
        """What `worker.describe` may show: no credential, no key id."""
        return {
            "endpoint": self.endpoint,
            "bucket": self.bucket,
            "region": self.region,
            "prefix": self.prefix,
            "read_credentials": "separate" if self.read is not None else "same_as_write",
        }


def load_credentials(path):
    """Read `{"access_key_id": ..., "secret_access_key": ...}` from a private file.

    The file must be a regular file that group and others cannot read or write.
    """

    path = Path(path)
    try:
        info = path.lstat()
    except OSError as exc:
        raise ValueError(f"log archive credentials file is not readable: {path}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"log archive credentials file must be a regular file: {path}")
    if info.st_mode & 0o077:
        raise ValueError(
            f"log archive credentials file must not be group or world accessible: {path}"
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"log archive credentials file is not JSON: {path}") from exc
    if not isinstance(data, dict) or set(data) != {"access_key_id", "secret_access_key"}:
        raise ValueError(
            "log archive credentials file must hold exactly access_key_id and secret_access_key"
        )
    key_id, secret = data["access_key_id"], data["secret_access_key"]
    for value in (key_id, secret):
        if not isinstance(value, str) or not value or not value.isprintable() or len(value) > 256:
            raise ValueError("log archive credentials must be nonempty printable strings")
    return Credentials(key_id, secret)


def _loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def make_config(endpoint, bucket, credentials, *, region="auto", prefix="", read_credentials=None):
    """Validate archive settings. All of endpoint, bucket and credentials, or none."""

    given = [endpoint is not None, bucket is not None, credentials is not None]
    if not any(given) and read_credentials is None:
        return None
    if not all(given):
        raise ValueError(
            "log archive needs --log-archive-endpoint, --log-archive-bucket and "
            "--log-archive-credentials together"
        )
    parts = urllib.parse.urlsplit(endpoint)
    if parts.scheme not in {"https", "http"} or not parts.hostname:
        raise ValueError("log archive endpoint must be an http(s) URL")
    if parts.scheme == "http" and not _loopback(parts.hostname):
        raise ValueError("log archive endpoint must be https unless it is on loopback")
    if parts.path not in {"", "/"} or parts.query or parts.fragment or parts.username:
        raise ValueError("log archive endpoint must be scheme, host and port only")
    if not _BUCKET.fullmatch(bucket):
        raise ValueError("log archive bucket must be a valid bucket name")
    if not _REGION.fullmatch(region):
        raise ValueError("log archive region must be lowercase letters, digits and dashes")
    if not _PREFIX.fullmatch(prefix):
        raise ValueError("log archive prefix must be empty or path segments ending in /")
    return ArchiveConfig(
        endpoint=f"{parts.scheme}://{parts.netloc}",
        bucket=bucket,
        region=region,
        prefix=prefix,
        write=load_credentials(credentials),
        read=None if read_credentials is None else load_credentials(read_credentials),
    )


def uri_encode(value, keep_slash):
    out = []
    for byte in value.encode("utf-8"):
        if byte in _UNRESERVED or (keep_slash and byte == 0x2F):
            out.append(chr(byte))
        else:
            out.append(f"%{byte:02X}")
    return "".join(out)


def sign(method, host, path, query, headers, payload_hash, credentials, region, amz_date):
    """Return the Authorization header for one request (AWS Signature Version 4, service s3).

    `headers` are lowercase names mapped to values; every one of them is signed.
    `path` is the unencoded object path. `amz_date` is YYYYMMDDTHHMMSSZ.
    """

    date = amz_date[:8]
    names = sorted(headers)
    canonical_headers = "".join(
        f"{name}:{' '.join(str(headers[name]).split())}\n" for name in names
    )
    signed = ";".join(names)
    canonical_query = "&".join(
        f"{uri_encode(k, False)}={uri_encode(v, False)}" for k, v in sorted(query.items())
    )
    canonical = "\n".join(
        (method, uri_encode(path, True), canonical_query, canonical_headers, signed, payload_hash)
    )
    scope = f"{date}/{region}/s3/aws4_request"
    to_sign = "\n".join(
        ("AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest())
    )
    key = ("AWS4" + credentials.secret_access_key).encode()
    for part in (date, region, "s3", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    return (
        f"AWS4-HMAC-SHA256 Credential={credentials.access_key_id}/{scope}, "
        f"SignedHeaders={signed}, Signature={signature}"
    )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class LogArchive:
    """Reads and writes one deployment's archive objects."""

    def __init__(self, config, opener=None, clock=None):
        self.config = config
        self._opener = opener or _OPENER
        self._clock = clock or (lambda: datetime.now(UTC))

    def key(self, run_id, name):
        if not archivable_run_id(run_id):
            raise ArchiveError("run id cannot name an archive object")
        return f"{self.config.prefix}runs/{run_id}/{name}"

    def _request(self, method, key, body=b"", headers=None, credentials=None):
        config = self.config
        host = urllib.parse.urlsplit(config.endpoint).netloc
        path = f"/{config.bucket}/{key}"
        payload_hash = hashlib.sha256(body).hexdigest()
        amz_date = self._clock().strftime("%Y%m%dT%H%M%SZ")
        signed = {
            "host": host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
            **{k.lower(): v for k, v in (headers or {}).items()},
        }
        auth = sign(
            method, host, path, {}, signed, payload_hash, credentials, config.region, amz_date
        )
        request = urllib.request.Request(
            config.endpoint + uri_encode(path, True),
            data=body if method == "PUT" else None,
            method=method,
            headers={**{k: v for k, v in signed.items() if k != "host"}, "Authorization": auth},
        )
        try:
            with self._opener.open(request, timeout=TIMEOUT_SECONDS) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, b""
        except (OSError, ValueError) as exc:
            raise ArchiveError(f"{method} {key}: {type(exc).__name__}") from None

    def put(self, key, body, content_type):
        status, _ = self._request(
            "PUT", key, body, {"content-type": content_type}, self.config.write
        )
        if status not in (200, 201, 204):
            raise ArchiveError(f"PUT {key}: HTTP {status}")

    def get(self, key, start=None, end=None):
        """Return the object's bytes (or the inclusive range), or None if it does not exist."""

        headers = {} if start is None else {"range": f"bytes={start}-{end}"}
        status, body = self._request(
            "GET", key, headers=headers, credentials=self.config.read or self.config.write
        )
        if status == 404:
            return None
        if status == 416:
            return b""
        if status not in (200, 206):
            raise ArchiveError(f"GET {key}: HTTP {status}")
        if start is not None and status == 200:
            body = body[start : end + 1]
        return body

    def store_run(self, record, output, worker_log, worker_log_note):
        """Upload one finished run. The manifest goes last, so it marks a complete copy."""

        run_id = record["run_id"]
        self.put(self.key(run_id, "output.log"), output, "text/plain; charset=utf-8")
        self.put(self.key(run_id, "worker.log"), worker_log, "text/plain; charset=utf-8")
        manifest = {
            "format": FORMAT,
            "record": record,
            "output_bytes": len(output),
            "worker_log_bytes": len(worker_log),
            "worker_log_note": worker_log_note,
            "archived_at": self._clock().strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        body = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
        self.put(self.key(run_id, "manifest.json"), body, "application/json")

    def manifest(self, run_id):
        """The run's manifest, or None if no complete copy exists."""

        body = self.get(self.key(run_id, "manifest.json"))
        if body is None:
            return None
        if len(body) > MAX_MANIFEST_BYTES:
            raise ArchiveError("archived manifest is too large")
        try:
            manifest = json.loads(body)
        except ValueError:
            raise ArchiveError("archived manifest is not JSON") from None
        if (
            not isinstance(manifest, dict)
            or manifest.get("format") != FORMAT
            or not isinstance(manifest.get("record"), dict)
            or manifest["record"].get("run_id") != run_id
            or type(manifest.get("output_bytes")) is not int
            or manifest["output_bytes"] < 0
        ):
            raise ArchiveError("archived manifest is not a run copy")
        return manifest


def journal_window(pid, started, finished, run=None, max_bytes=1 << 20):
    """The worker process's journal lines between two ISO times, and a note.

    Returns (bytes, note). The note says why lines are missing, or is None.
    `run` is subprocess.run, passed in by tests that need a different binary.
    """

    import subprocess

    run = run or subprocess.run

    def epoch(value):
        try:
            return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
        except (AttributeError, ValueError):
            return None

    since, until = epoch(started), epoch(finished)
    if since is None or until is None:
        return b"", "run has no start or finish time"
    command = [
        "journalctl",
        f"_PID={int(pid)}",
        f"--since=@{since}",
        f"--until=@{until + 1}",
        "--output=short-iso",
        "--no-pager",
        "--quiet",
    ]
    try:
        done = run(
            command,
            capture_output=True,
            timeout=10,
            check=False,
            env={**os.environ, "SYSTEMD_COLORS": "0"},
        )
    except FileNotFoundError:
        return b"", "journalctl is not installed"
    except (OSError, subprocess.TimeoutExpired) as exc:
        return b"", f"journalctl did not finish: {type(exc).__name__}"
    if done.returncode != 0:
        return b"", f"journalctl exited {done.returncode}"
    out = done.stdout
    if len(out) > max_bytes:
        return out[-max_bytes:], f"kept the last {max_bytes} bytes"
    return out, None

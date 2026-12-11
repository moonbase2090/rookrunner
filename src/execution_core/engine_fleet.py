# SPDX-License-Identifier: MIT

"""Read-only inspection of workers in an operator-supplied SSH inventory."""

import json
from pathlib import Path, PurePosixPath
import re
import shlex
import subprocess
import urllib.error
import urllib.request

_COHORT_FIELDS = {
    "source_commit",
    "package_version",
    "source_archive_sha256",
    "source_tree_sha256",
    "state_format_version",
    "protocol_versions",
    "planner_capability_version",
    "supported_workflow_features",
}
_UNIT_FIELDS = {"name", "host", "python", "engine_root", "state_dir", "cohort"}
_REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_VERSION = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
_COMMIT = re.compile(r"^[0-9a-f]{40,64}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SSH_DESTINATION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@:\[\]-]*$")


def _clean_text(value, *, name, max_length=256):
    if (
        not isinstance(value, str)
        or not value
        or len(value) > max_length
        or any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)
    ):
        raise ValueError(f"fleet inventory {name} is invalid")
    return value


def _absolute_path(value, *, name):
    path = _clean_text(value, name=name, max_length=4096)
    parsed = PurePosixPath(path)
    if not parsed.is_absolute() or ".." in parsed.parts:
        raise ValueError(f"fleet inventory {name} must be an absolute path without '..'")
    return path


def _load_inventory(path):
    try:
        inventory = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise ValueError("fleet inventory is not readable JSON") from None
    if not isinstance(inventory, dict) or set(inventory) != {"cohorts", "units"}:
        raise ValueError("fleet inventory fields are invalid")
    cohorts = inventory["cohorts"]
    units = inventory["units"]
    if not isinstance(cohorts, dict) or not cohorts or not isinstance(units, list) or not units:
        raise ValueError("fleet inventory needs cohorts and units")
    for name, expected in cohorts.items():
        _clean_text(name, name="cohort name")
        if not isinstance(expected, dict) or set(expected) != _COHORT_FIELDS:
            raise ValueError(f"fleet cohort {name} fields are invalid")
        if not isinstance(expected["source_commit"], str) or not _COMMIT.fullmatch(
            expected["source_commit"]
        ):
            raise ValueError(f"fleet cohort {name} commit is invalid")
        _clean_text(expected["package_version"], name="package version")
        for key in ("source_archive_sha256", "source_tree_sha256"):
            if not isinstance(expected[key], str) or not _SHA256.fullmatch(expected[key]):
                raise ValueError(f"fleet cohort {name} {key} is invalid")
        if (
            type(expected["state_format_version"]) is not int
            or expected["state_format_version"] < 1
        ):
            raise ValueError(f"fleet cohort {name} state format is invalid")
        if (
            type(expected["planner_capability_version"]) is not int
            or expected["planner_capability_version"] < 1
        ):
            raise ValueError(f"fleet cohort {name} capability version is invalid")
        for key in ("protocol_versions", "supported_workflow_features"):
            values = expected[key]
            if not isinstance(values, list) or any(
                not isinstance(value, str | int) for value in values
            ):
                raise ValueError(f"fleet cohort {name} {key} is invalid")
    names = set()
    for unit in units:
        if (
            not isinstance(unit, dict)
            or set(unit) - (_UNIT_FIELDS | {"repository"})
            or not set(unit) >= _UNIT_FIELDS
        ):
            raise ValueError("fleet unit fields are invalid")
        name = _clean_text(unit["name"], name="unit name")
        if name in names:
            raise ValueError("fleet unit names must be unique")
        names.add(name)
        host = _clean_text(unit["host"], name="SSH destination")
        if not _SSH_DESTINATION.fullmatch(host):
            raise ValueError("fleet SSH destination contains unsupported characters")
        python = _clean_text(unit["python"], name="Python executable")
        if not python.startswith("/"):
            raise ValueError("fleet Python executable must be an absolute path")
        unit["engine_root"] = _absolute_path(unit["engine_root"], name="engine root")
        unit["state_dir"] = _absolute_path(unit["state_dir"], name="state directory")
        if unit["cohort"] not in cohorts:
            raise ValueError(f"fleet unit {name} names an unknown cohort")
        if "repository" in unit and (
            not isinstance(unit["repository"], str) or not _REPOSITORY.fullmatch(unit["repository"])
        ):
            raise ValueError(f"fleet unit {name} repository is invalid")
    return cohorts, units


def _engine_identity(description):
    manifest = description.get("engine_release")
    if not isinstance(manifest, dict):
        return None
    return {key: manifest.get(key) for key in sorted(_COHORT_FIELDS)}


def _inspect_unit(unit, expected, ssh=subprocess.run):
    command = [
        "env",
        f"PYTHONPATH={unit['engine_root']}/engine/src",
        unit["python"],
        "-m",
        "execution_core",
        "--state",
        unit["state_dir"],
        "describe",
    ]
    remote = shlex.join(command)
    try:
        result = ssh(
            ["ssh", "-T", "-o", "BatchMode=yes", unit["host"], remote],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode:
            raise ValueError("remote describe failed")
        if len(result.stdout) > 64 * 1024:
            raise ValueError("remote describe response is too large")
        envelope = json.loads(result.stdout)
        description = envelope.get("result")
        if not isinstance(description, dict) or "error" in envelope:
            raise ValueError("remote describe returned an invalid result")
    except (OSError, subprocess.SubprocessError, ValueError, json.JSONDecodeError):
        return {
            "unit": unit["name"],
            "cohort": unit["cohort"],
            "state_dir": unit["state_dir"],
            "status": "unavailable",
            "engine": None,
            "capabilities": [],
            "drift": ["unavailable"],
        }
    identity = _engine_identity(description)
    drift = []
    if identity is None:
        drift.append("engine_release")
    else:
        drift.extend(key for key, value in expected.items() if identity.get(key) != value)
    capabilities = description.get("capabilities", [])
    if not isinstance(capabilities, list) or any(
        not isinstance(value, str) for value in capabilities
    ):
        capabilities = []
        drift.append("capabilities")
    features = None if identity is None else identity["supported_workflow_features"]
    if (
        features != expected["supported_workflow_features"]
        and "supported_workflow_features" not in drift
    ):
        drift.append("supported_workflow_features")
    return {
        "unit": unit["name"],
        "cohort": unit["cohort"],
        "state_dir": unit["state_dir"],
        "status": "ok" if not drift else "drift",
        "engine": identity,
        "capabilities": sorted(capabilities),
        "drift": sorted(set(drift)),
    }


def stable_releases(repository, *, opener=urllib.request.urlopen):
    """Read published stable semver releases from the repository's public GitHub API."""
    if not isinstance(repository, str) or not _REPOSITORY.fullmatch(repository):
        raise ValueError("repository must be owner/name")
    stable = []
    published = []
    for page in range(1, 11):
        url = f"https://api.github.com/repos/{repository}/releases?per_page=100&page={page}"
        request = urllib.request.Request(
            url,
            headers={"Accept": "application/vnd.github+json", "User-Agent": "Rookrunner"},
        )
        try:
            with opener(request, timeout=10) as response:
                payload = json.loads(response.read(2 * 1024 * 1024 + 1))
        except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError):
            return None
        if not isinstance(payload, list) or len(payload) > 100:
            return None
        for release in payload:
            if not isinstance(release, dict) or release.get("draft") is True:
                continue
            match = _VERSION.fullmatch(release.get("tag_name", ""))
            if match:
                version = ".".join(match.groups())
                entry = (tuple(map(int, match.groups())), version)
                published.append(entry)
                if release.get("prerelease") is not True:
                    stable.append(entry)
        if len(payload) < 100:
            break
    selected = stable or published
    kind = "stable" if stable else "latest published" if published else None
    return {
        "versions": [version for _key, version in sorted(set(selected), reverse=True)],
        "kind": kind,
    }


def _release_drift(version, release_info):
    if (
        not isinstance(version, str)
        or not _VERSION.fullmatch(version)
        or not isinstance(release_info, dict)
        or not release_info.get("versions")
    ):
        return None, None, "unknown"
    current = version.removeprefix("v")
    versions = release_info["versions"]
    latest = versions[0]
    current_match = _VERSION.fullmatch(current)
    current_tuple = tuple(map(int, current_match.groups()))
    lag = sum(
        1
        for released in versions
        if tuple(map(int, _VERSION.fullmatch(released).groups())) > current_tuple
    )
    return latest, lag, "warning" if lag > 1 else "current"


def inspect_fleet(inventory_path, *, ssh=subprocess.run, releases_by_repository=None):
    """Return a credential-free status report without changing any unit."""

    cohorts, units = _load_inventory(inventory_path)
    releases_by_repository = releases_by_repository or {}
    report = []
    for unit in sorted(units, key=lambda item: item["name"]):
        item = _inspect_unit(unit, cohorts[unit["cohort"]], ssh=ssh)
        repo = unit.get("repository")
        version = item["engine"].get("package_version") if item["engine"] else None
        releases = releases_by_repository.get(repo) if repo else None
        if repo:
            latest, lag, release_status = _release_drift(version, releases)
        else:
            latest, lag, release_status = None, None, "not_tracked"
        item.update(
            repository=repo,
            running_version=version,
            latest_release_version=latest,
            latest_release_kind=(releases or {}).get("kind"),
            release_lag=lag,
            release_status=release_status,
        )
        report.append(item)
    return report


def format_inspection_table(report):
    """Render the stable human-readable summary used by the inspect command."""
    lines = ["REPOSITORY                 RUNNING  LATEST RELEASE  LAG  STATUS"]
    for unit in report:
        repo = unit["repository"] or unit["unit"]
        lag = "?" if unit["release_lag"] is None else str(unit["release_lag"])
        state = unit["release_status"]
        latest_label = unit["latest_release_kind"] or (
            "n/a" if state == "not_tracked" else "unknown"
        )
        lines.append(
            f"{repo:<27} {unit['running_version'] or '?':<8} "
            f"{unit['latest_release_version'] or '?':<14} {lag:<4} "
            f"{state} ({latest_label})"
        )
    return "\n".join(lines)


def inspection_exit_code(report):
    """Return nonzero for unhealthy units or unresolved tracked release status."""
    return int(
        any(
            unit["status"] != "ok" or unit["release_status"] in {"warning", "unknown"}
            for unit in report
        )
    )

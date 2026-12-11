# SPDX-License-Identifier: MIT

import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace

from execution_core.engine_fleet import (
    _release_drift,
    format_inspection_table,
    inspect_fleet,
    inspection_exit_code,
    stable_releases,
)


class EngineFleetTests(unittest.TestCase):
    def setUp(self):
        self.expected = {
            "source_commit": "a" * 40,
            "package_version": "0.1.19",
            "source_archive_sha256": "b" * 64,
            "source_tree_sha256": "c" * 64,
            "state_format_version": 1,
            "protocol_versions": [0, 1],
            "planner_capability_version": 12,
            "supported_workflow_features": ["workflow.job"],
        }
        self.inventory = {
            "cohorts": {"stable": self.expected},
            "units": [
                {
                    "name": "worker-a",
                    "host": "host.example",
                    "python": "/usr/bin/python3",
                    "engine_root": "/srv/rookrunner",
                    "state_dir": "/var/lib/rookrunner/state",
                    "cohort": "stable",
                }
            ],
        }
        self.temporary = tempfile.TemporaryDirectory()
        self.inventory_path = Path(self.temporary.name) / "fleet.json"
        self.inventory_path.write_text(json.dumps(self.inventory), encoding="utf-8")

    def tearDown(self):
        self.temporary.cleanup()

    def test_inspect_reports_actual_identity_and_strips_unapproved_fields(self):
        description = {
            "engine_release": self.expected,
            "capabilities": ["workflow.job", "run.cancel"],
            "key_path": "/private/credential/path",
        }

        def ssh(*args, **kwargs):
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"result": description}),
            )

        report = inspect_fleet(self.inventory_path, ssh=ssh)
        self.assertEqual("ok", report[0]["status"])
        self.assertEqual("/var/lib/rookrunner/state", report[0]["state_dir"])
        self.assertEqual(["run.cancel", "workflow.job"], report[0]["capabilities"])
        self.assertNotIn("host", report[0])
        self.assertNotIn("key_path", json.dumps(report))

    def test_inspect_marks_cohort_identity_drift(self):
        actual = dict(self.expected, source_commit="c" * 40)

        def ssh(*args, **kwargs):
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"result": {"engine_release": actual, "capabilities": []}}),
            )

        report = inspect_fleet(self.inventory_path, ssh=ssh)
        self.assertEqual("drift", report[0]["status"])
        self.assertEqual(["source_commit"], report[0]["drift"])

    def test_inventory_rejects_credential_fields(self):
        self.inventory["units"][0]["token"] = "must-not-be-accepted"
        self.inventory_path.write_text(json.dumps(self.inventory), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unit fields"):
            inspect_fleet(self.inventory_path)

    def test_inventory_rejects_ssh_option_injection(self):
        self.inventory["units"][0]["host"] = "-oProxyCommand=unsafe"
        self.inventory_path.write_text(json.dumps(self.inventory), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "SSH destination"):
            inspect_fleet(self.inventory_path)

    def test_inventory_rejects_invalid_repository(self):
        self.inventory["units"][0]["repository"] = "owner/name/extra"
        self.inventory_path.write_text(json.dumps(self.inventory), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "repository is invalid"):
            inspect_fleet(self.inventory_path)

    def test_unit_without_repository_is_healthy_and_not_release_tracked(self):
        def ssh(*args, **kwargs):
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {"result": {"engine_release": self.expected, "capabilities": []}}
                ),
            )

        report = inspect_fleet(self.inventory_path, ssh=ssh)
        self.assertEqual("ok", report[0]["status"])
        self.assertEqual("not_tracked", report[0]["release_status"])
        self.assertIsNone(report[0]["release_lag"])
        self.assertEqual(0, inspection_exit_code(report))

    def test_repository_with_unavailable_release_data_is_unknown_and_fails(self):
        self.inventory["units"][0]["repository"] = "owner/repo"
        self.inventory_path.write_text(json.dumps(self.inventory), encoding="utf-8")

        def ssh(*args, **kwargs):
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {"result": {"engine_release": self.expected, "capabilities": []}}
                ),
            )

        report = inspect_fleet(
            self.inventory_path,
            ssh=ssh,
            releases_by_repository={"owner/repo": None},
        )
        self.assertEqual("unknown", report[0]["release_status"])
        self.assertEqual(1, inspection_exit_code(report))

    def test_stable_release_network_failure_returns_unknown(self):
        self.inventory["units"][0]["repository"] = "owner/repo"
        self.inventory_path.write_text(json.dumps(self.inventory), encoding="utf-8")

        def fail(*args, **kwargs):
            raise urllib.error.URLError("offline")

        releases = stable_releases("owner/repo", opener=fail)
        self.assertIsNone(releases)
        report = inspect_fleet(
            self.inventory_path,
            ssh=lambda *args, **kwargs: SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {"result": {"engine_release": self.expected, "capabilities": []}}
                ),
            ),
            releases_by_repository={"owner/repo": releases},
        )
        self.assertEqual("unknown", report[0]["release_status"])

    def test_inspect_uses_repository_release_data_and_renders_table(self):
        self.inventory["units"][0]["repository"] = "owner/repo"
        self.inventory_path.write_text(json.dumps(self.inventory), encoding="utf-8")

        report = inspect_fleet(
            self.inventory_path,
            ssh=lambda *args, **kwargs: SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {"result": {"engine_release": self.expected, "capabilities": []}}
                ),
            ),
            releases_by_repository={
                "owner/repo": {"versions": ["0.1.21", "0.1.20"], "kind": "stable"}
            },
        )
        self.assertEqual("0.1.21", report[0]["latest_release_version"])
        self.assertEqual(2, report[0]["release_lag"])
        self.assertEqual("warning", report[0]["release_status"])
        self.assertEqual(
            "REPOSITORY                 RUNNING  LATEST RELEASE  LAG  STATUS\n"
            "owner/repo                  0.1.19   0.1.21         2    warning (stable)",
            format_inspection_table(report),
        )
        self.assertEqual(1, inspection_exit_code(report))

    def test_prereleases_are_used_when_no_stable_release_exists(self):
        payload = [
            {"tag_name": "v0.1.24", "draft": False, "prerelease": True},
            {"tag_name": "v0.1.23", "draft": False, "prerelease": True},
            {"tag_name": "v0.1.30", "draft": True, "prerelease": False},
        ]
        releases = stable_releases(
            "owner/repo",
            opener=lambda *_args, **_kwargs: io.BytesIO(json.dumps(payload).encode()),
        )
        self.assertEqual(
            releases,
            {"versions": ["0.1.24", "0.1.23"], "kind": "latest published"},
        )
        self.assertEqual(_release_drift("0.1.22", releases), ("0.1.24", 2, "warning"))

    def test_stable_releases_take_precedence_over_newer_prereleases(self):
        payload = [
            {"tag_name": "v0.2.0", "draft": False, "prerelease": True},
            {"tag_name": "v0.1.9", "draft": False, "prerelease": False},
        ]
        releases = stable_releases(
            "owner/repo",
            opener=lambda *_args, **_kwargs: io.BytesIO(json.dumps(payload).encode()),
        )
        self.assertEqual(releases, {"versions": ["0.1.9"], "kind": "stable"})


if __name__ == "__main__":
    unittest.main()

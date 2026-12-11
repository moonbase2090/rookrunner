# SPDX-License-Identifier: MIT

from pathlib import Path
import runpy
import unittest

ROOT = Path(__file__).resolve().parents[1]
M = runpy.run_path(str(ROOT / "deploy/mac-tart-runner/mac-tart-runner.py"))
plan = M["plan_launches"]
count_macos = M["count_macos"]
is_ci_vm = M["is_ci_vm"]


class PlanTests(unittest.TestCase):
    def test_starts_one_vm_for_a_queued_job(self):
        self.assertEqual(plan([1], 0, 1, 0, 50.0, 12), (1, ""))

    def test_nothing_queued_starts_nothing(self):
        self.assertEqual(plan([], 0, 1, 0, 50.0, 12), (0, ""))

    def test_ci_cap_holds(self):
        self.assertEqual(plan([1, 2, 3], 1, 1, 1, 50.0, 12), (0, "CI slots full"))
        self.assertEqual(plan([1, 2, 3], 0, 2, 0, 50.0, 12)[0], 2)

    def test_two_macos_vms_block_ci(self):
        n, why = plan([1], 0, 1, 2, 50.0, 12)
        self.assertEqual(n, 0)
        self.assertIn("two macOS VMs", why)

    def test_one_proof_vm_leaves_one_slot(self):
        self.assertEqual(plan([1, 2], 0, 2, 1, 50.0, 12)[0], 1)

    def test_unknown_vm_count_fails_closed(self):
        self.assertEqual(plan([1], 0, 1, None, 50.0, 12)[0], 0)

    def test_low_disk_blocks(self):
        n, why = plan([1], 0, 1, 0, 11.9, 12)
        self.assertEqual(n, 0)
        self.assertIn("disk", why)


class CountTests(unittest.TestCase):
    def test_linux_guests_do_not_count(self):
        vms = [
            {"Name": "a", "State": "running"},
            {"Name": "b", "State": "running"},
            {"Name": "c", "State": "stopped"},
        ]
        kinds = {"a": "linux", "b": "darwin", "c": "darwin"}
        self.assertEqual(count_macos(vms, kinds.get), 1)

    def test_unknown_os_counts(self):
        vms = [{"Name": "a", "State": "running"}]
        self.assertEqual(count_macos(vms, lambda _n: "darwin"), 1)


class NameTests(unittest.TestCase):
    def test_only_exact_ci_names_are_reaped(self):
        self.assertTrue(is_ci_vm("ci-mac-20261211120223-32416"))
        self.assertFalse(is_ci_vm("ci-mac-proof"))
        self.assertFalse(is_ci_vm("macos-tahoe-base"))
        self.assertFalse(is_ci_vm("ci-mac-2026121112022-1"))


if __name__ == "__main__":
    unittest.main()

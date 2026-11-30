# SPDX-License-Identifier: MIT

import unittest
import uuid
from unittest.mock import patch

from execution_core import cpu_budget


class HostCpuBudgetTests(unittest.TestCase):
    def test_daemon_labels_can_lower_the_hardware_limit(self):
        replies = (
            (b"engine 8 null", 8),
            (b'engine 8 ["unrelated=value","rookrunner.cpu-budget=4"]', 4),
            (b'engine 2 ["rookrunner.cpu-budget=4"]', 2),
        )
        for reply, expected in replies:
            with (
                self.subTest(reply=reply),
                patch.object(cpu_budget, "docker_invoke", return_value=(0, reply, b"")),
            ):
                self.assertEqual(cpu_budget.host_budget(), ("engine", expected))

    def test_invalid_daemon_limit_cannot_admit_work(self):
        with (
            patch.object(
                cpu_budget,
                "docker_invoke",
                return_value=(0, b'engine 4 ["rookrunner.cpu-budget=0"]', b""),
            ),
            self.assertRaisesRegex(cpu_budget.BudgetError, "positive integer"),
        ):
            cpu_budget.host_budget()

    def test_a_competing_daemon_claim_rolls_back_only_the_partial_owner(self):
        prefix = f"rookrunner-test-{uuid.uuid4().hex}-"
        with patch.object(cpu_budget, "_PREFIX", prefix):
            first, second = "earlier-run", "competing-run"
            try:
                info = cpu_budget.occupied_slots()
                self.assertTrue(cpu_budget.reserve_cpus(first, 1, 3, info))
                # The peer read an empty pool before the first grant. Its
                # two-volume attempt now gets only its second requested name.
                self.assertFalse(cpu_budget.reserve_cpus(second, 2, 3, {}))
                self.assertEqual(cpu_budget.occupied_slots(), {prefix + "0": first})
                self.assertTrue(cpu_budget.reserve_cpus(second, 2, 3, cpu_budget.occupied_slots()))
                self.assertEqual(
                    cpu_budget.occupied_slots(),
                    {
                        prefix + "0": first,
                        prefix + "1": second,
                        prefix + "2": second,
                    },
                )
            finally:
                cpu_budget.release_cpus(first)
                cpu_budget.release_cpus(second)

    def test_sequential_and_reusable_jobs_reserve_the_peak_service_set(self):
        self.assertEqual(cpu_budget.job_cpus([{"services": []}]), 2)
        self.assertEqual(
            cpu_budget.job_cpus(
                [
                    {"services": ["db"]},
                    {"call": {"jobs": [{"services": ["cache", "db"]}]}},
                ]
            ),
            4,
        )

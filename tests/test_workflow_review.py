# SPDX-License-Identifier: MIT

import unittest

from execution_core.workflow_review import head_verdict


class HeadVerdictTests(unittest.TestCase):
    def test_only_an_explicit_first_line_for_the_complete_head_is_a_verdict(self):
        head = "0123456789abcdef0123456789abcdef01234567"
        cases = [
            ("SHIP at 0123456789abcdef0123456789abcdef01234567", "SHIP"),
            ("CHANGES at 0123456789abcdef0123456789abcdef01234567", "CHANGES"),
            (
                "SHIP at 0123456789abcdef0123456789abcdef01234567. Checked the diff.\n\nEvidence.",
                "SHIP",
            ),
            ("SHIP at 1123456789abcdef0123456789abcdef01234567", None),
            ("SHIP at 0123456", None),
            ("SHIP at 0123456789abcdef0123456789abcdef012345670", None),
            ("SHIP at 0123456789ABCDEF0123456789ABCDEF01234567", None),
            (
                "SHIP at 0123456789abcdef0123456789abcdef01234567\n"
                "CHANGES at 0123456789abcdef0123456789abcdef01234567",
                None,
            ),
            ("SHIP", None),
            ("Looks good", None),
            ("Example:\nSHIP at 0123456789abcdef0123456789abcdef01234567", None),
            ("> SHIP at 0123456789abcdef0123456789abcdef01234567", None),
            ("```\nSHIP at 0123456789abcdef0123456789abcdef01234567\n```", None),
            ("NOT SHIP at 0123456789abcdef0123456789abcdef01234567", None),
            ("SHIP at 0123456789abcdef0123456789abcdef01234567extra", None),
            ("", None),
            (None, None),
        ]
        for body, expected in cases:
            with self.subTest(body=body):
                self.assertEqual(head_verdict(body, head), expected)

    def test_sha256_heads_require_the_full_matching_identity(self):
        head = "abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789"
        self.assertEqual(
            head_verdict(
                "SHIP at abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789", head
            ),
            "SHIP",
        )
        self.assertIsNone(head_verdict("SHIP at abcdef0123456789abcdef0123456789abcdef0123", head))
        self.assertIsNone(
            head_verdict(
                "SHIP at abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456780", head
            )
        )

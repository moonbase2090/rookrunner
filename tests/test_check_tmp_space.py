# SPDX-License-Identifier: MIT

import contextlib
import io
from pathlib import Path
import runpy
import tempfile
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = runpy.run_path(str(ROOT / "scripts/check-tmp-space.py"))


def stat(blocks, free_blocks, avail, files, free_files):
    return types.SimpleNamespace(
        f_blocks=blocks, f_bfree=free_blocks, f_bavail=avail, f_files=files, f_ffree=free_files
    )


def run(args, fake):
    err = io.StringIO()
    with tempfile.TemporaryDirectory() as empty, contextlib.redirect_stderr(err):
        code = SCRIPT["main"](["--path", empty, *args], statvfs=lambda _path: fake)
    return code, err.getvalue()


class TmpSpaceTests(unittest.TestCase):
    def test_below_both_limits_passes_quietly(self):
        # 79 of 100 blocks and 79 of 100 inodes used.
        code, out = run([], stat(100, 21, 21, 100, 21))
        self.assertEqual((code, out), (0, ""))

    def test_space_at_the_limit_fails_and_names_space_only(self):
        # 80 of 100 blocks used, inodes 10 percent.
        code, out = run([], stat(100, 20, 20, 1000, 900))
        self.assertEqual(code, 1)
        self.assertIn("space 80.0% used (limit 80%)", out)
        self.assertNotIn("inodes", out)

    def test_inodes_at_the_limit_fail_even_when_space_is_free(self):
        code, out = run([], stat(100, 90, 90, 1000, 200))
        self.assertEqual(code, 1)
        self.assertIn("inodes 80.0% used (limit 80%)", out)
        self.assertNotIn("space", out)

    def test_limits_come_from_the_arguments(self):
        fake = stat(100, 50, 50, 1000, 500)
        self.assertEqual(run([], fake)[0], 0)
        self.assertEqual(run(["--blocks-percent", "50"], fake)[0], 1)
        self.assertEqual(run(["--inodes-percent", "50"], fake)[0], 1)

    def test_space_uses_what_an_ordinary_user_can_still_get(self):
        # 100 blocks, 30 free but only 10 available to a user (reserved 20):
        # used 70, so 70 / (70 + 10) = 87.5 percent.
        code, out = run([], stat(100, 30, 10, 1000, 900))
        self.assertEqual(code, 1)
        self.assertIn("space 87.5% used", out)

    def test_a_file_system_with_no_inode_limit_counts_as_zero(self):
        self.assertEqual(run([], stat(100, 90, 90, 0, 0))[0], 0)

    def test_unreadable_path_is_exit_2(self):
        def broken(_path):
            raise FileNotFoundError(2, "No such file or directory")

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = SCRIPT["main"](["--path", "/nope"], statvfs=broken)
        self.assertEqual(code, 2)
        self.assertIn("cannot read /nope", err.getvalue())

    def test_alarm_lists_the_largest_entries_biggest_first(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "big").mkdir()
            (root / "big" / "a").write_bytes(b"x" * 3000)
            (root / "small").write_bytes(b"x" * 10)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = SCRIPT["main"](
                    ["--path", str(root)], statvfs=lambda _p: stat(100, 10, 10, 1000, 900)
                )
            out = err.getvalue()
            self.assertEqual(code, 1)
            self.assertLess(out.index("big"), out.index("small"))
            self.assertIn("3000", out)


if __name__ == "__main__":
    unittest.main()

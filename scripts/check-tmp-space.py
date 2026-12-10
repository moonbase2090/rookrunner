#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Fail when a worker host's temporary directory is nearly full.

A worker host's /tmp is a size-limited tmpfs with a limited inode count. When
either runs out, job setup fails with a generic error. This check reads the
file system holding PATH (default /tmp) and exits 1 when blocks or inodes in
use reach the limit, so a timer unit that runs it shows as failed before jobs
do. It reads only; it deletes nothing.

    check-tmp-space.py [--path /tmp] [--blocks-percent 80] [--inodes-percent 80]

Exit 0: both below their limits. Exit 1: at or above a limit; the output names
which and lists the largest top-level entries. Exit 2: the path cannot be read.
"""

import argparse
import contextlib
import os
import sys


def usage(stat):
    """Return (blocks used percent, inodes used percent) from a statvfs result.

    Blocks use the space available to an ordinary user, as ``df`` does.
    A file system that reports no inode limit counts as 0 percent.
    """

    used = stat.f_blocks - stat.f_bfree
    blocks = 100.0 * used / (used + stat.f_bavail) if used + stat.f_bavail else 0.0
    inodes = 100.0 * (stat.f_files - stat.f_ffree) / stat.f_files if stat.f_files else 0.0
    return blocks, inodes


def problems(stat, blocks_limit, inodes_limit):
    blocks, inodes = usage(stat)
    found = []
    if blocks >= blocks_limit:
        found.append(f"space {blocks:.1f}% used (limit {blocks_limit:g}%)")
    if inodes >= inodes_limit:
        found.append(f"inodes {inodes:.1f}% used (limit {inodes_limit:g}%)")
    return found


def largest(path, count=5):
    """Return the largest top-level entries by file size, biggest first."""

    sizes = []
    with os.scandir(path) as entries:
        for entry in entries:
            total = 0
            try:
                if entry.is_dir(follow_symlinks=False):
                    for root, _dirs, files in os.walk(entry.path):
                        for name in files:
                            with contextlib.suppress(OSError):
                                total += os.lstat(os.path.join(root, name)).st_size
                else:
                    total = entry.stat(follow_symlinks=False).st_size
            except OSError:
                continue
            sizes.append((total, entry.name))
    return sorted(sizes, reverse=True)[:count]


def main(argv=None, statvfs=os.statvfs):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--path", default="/tmp")
    parser.add_argument("--blocks-percent", type=float, default=80)
    parser.add_argument("--inodes-percent", type=float, default=80)
    args = parser.parse_args(argv)
    try:
        stat = statvfs(args.path)
    except OSError as exc:
        print(f"cannot read {args.path}: {exc.strerror}", file=sys.stderr)  # noqa: T201
        return 2
    found = problems(stat, args.blocks_percent, args.inodes_percent)
    if not found:
        return 0
    print(f"{args.path} is nearly full: " + "; ".join(found), file=sys.stderr)  # noqa: T201
    try:
        for size, name in largest(args.path):
            print(f"  {size:>14}  {name}", file=sys.stderr)  # noqa: T201
    except OSError:
        pass
    return 1


if __name__ == "__main__":
    sys.exit(main())

# SPDX-License-Identifier: MIT

"""A compiler-output cache that rides on the package cache.

The package cache keeps downloads. Compiling is the other large cost of a Rust
job, so a trusted job also gets an `sccache` directory inside the same cache
unit and cargo's `RUSTC_WRAPPER` points at it. Nothing about trust is decided
here: the unit belongs to one repository, one runner image and one namespace
(`package_cache.namespace_for`), so a fork, an untrusted override or an event
that gets no package cache gets no compiler cache either, and the two
namespaces never read each other's compiled output. Size, age pruning and
freeing before a storage refusal are the package cache's, because the compiler
cache is a directory of its unit.

`sccache` supports one server per directory, and every job runs its own, so
a job never uses the unit's directory itself. The worker gives each job a
private directory made of hard links to the unit's entries, mounts that, and
after the job links the entries the job added back into the unit (and trims
the unit's directory to its size). Two jobs at once therefore never share a
writable directory, and a job that is killed or cancelled adds nothing.

The engine does not ship `sccache`. The operator names one binary, or the
worker finds one on its `PATH`. The job sees it read-only. A worker without a
usable binary runs jobs with no compiler cache and no error.

Cargo runs `RUSTC_WRAPPER` as `wrapper rustc args`. The wrapper the engine
mounts runs `sccache` when it starts in the job's image and runs the compiler
directly when it does not (a binary for another architecture, a missing
library), so a cache problem can never fail a build.

Everything the engine sets is a default a workflow may replace. A workflow
that sets its own `RUSTC_WRAPPER` (or cargo's `CARGO_BUILD_RUSTC_WRAPPER`)
keeps it, and then none of the compiler-cache defaults apply to that job.
Incremental compilation is off by default, because `sccache` cannot cache an
incremental crate. A workflow that asks for it (`CARGO_INCREMENTAL` or
`CARGO_BUILD_INCREMENTAL` other than 0, a `CARGO_PROFILE_*_INCREMENTAL` of
`true` or `1`, or `incremental` in `RUSTFLAGS`) gets none of the defaults, as if
it had set its own wrapper.
"""

import contextlib
import os
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

from .package_cache import CACHE_ROOT

TOOL_ROOT = "/opt/rookrunner"
TOOL_PATH = f"{TOOL_ROOT}/sccache"
WRAPPER_PATH = f"{TOOL_ROOT}/rustc-wrapper"
CACHE_PATH = f"{CACHE_ROOT}/sccache"
DIRECTORY = "compiler-cache"
WRAPPER_NAME = "rustc-wrapper"
CACHE_BYTES = 3 * 1024 * 1024 * 1024
DEFAULT_CACHE_SIZE = f"{CACHE_BYTES // 1024**3}G"
# A workflow that sets any of these chose its own wrapper.
WORKFLOW_WRAPPER_KEYS = ("RUSTC_WRAPPER", "CARGO_BUILD_RUSTC_WRAPPER")
# Defaults the engine sets for a job that has the compiler cache.
DEFAULT_KEYS = (
    "RUSTC_WRAPPER",
    "CARGO_INCREMENTAL",
    "SCCACHE_DIR",
    "SCCACHE_CACHE_SIZE",
)
_VERSION = re.compile(rb"sccache \d+\.\d+")
_WRAPPER = (
    "#!/usr/bin/env python3\n"
    "# Run by cargo as: rustc-wrapper rustc ARGS. Use sccache when it starts here,\n"
    "# the compiler itself when it does not. Python preserves non-POSIX env names\n"
    "# (such as Cargo's hyphenated CARGO_BIN_EXE_<bin>) that /bin/sh (dash) strips.\n"
    "import os\n"
    "import subprocess\n"
    "import sys\n"
    "\n"
    "if len(sys.argv) < 2:\n"
    "    raise SystemExit(1)\n"
    "try:\n"
    "    ok = (\n"
    "        subprocess.run(\n"
    f"            [{TOOL_PATH!r}, '--version'],\n"
    "            stdin=subprocess.DEVNULL,\n"
    "            stdout=subprocess.DEVNULL,\n"
    "            stderr=subprocess.DEVNULL,\n"
    "            check=False,\n"
    "        ).returncode\n"
    "        == 0\n"
    "    )\n"
    "except OSError:\n"
    "    ok = False\n"
    "if ok:\n"
    f"    os.execv({TOOL_PATH!r}, [{TOOL_PATH!r}, *sys.argv[1:]])\n"
    "os.execvp(sys.argv[1], sys.argv[1:])\n"
)


class CompilerCache:
    """The host files of one usable `sccache` and how a job gets them."""

    def __init__(self, binary, wrapper):
        self.binary = binary
        self.wrapper = wrapper

    def host_paths(self):
        return (self.binary, self.wrapper)

    def mount_args(self, job_dir):
        """Mount options for the tool, the wrapper and the job's private directory."""

        args = []
        for source, destination, mode in (
            (self.binary, TOOL_PATH, ",readonly"),
            (self.wrapper, WRAPPER_PATH, ",readonly"),
            (job_dir, CACHE_PATH, ""),
        ):
            args.extend(["--mount", f"type=bind,source={source},destination={destination}{mode}"])
        return args

    @staticmethod
    def env_defaults():
        return {
            "RUSTC_WRAPPER": WRAPPER_PATH,
            "CARGO_INCREMENTAL": "0",
            "SCCACHE_DIR": CACHE_PATH,
            "SCCACHE_CACHE_SIZE": DEFAULT_CACHE_SIZE,
        }


_PROFILE_INCREMENTAL = re.compile(r"CARGO_PROFILE_[A-Z0-9_]+_INCREMENTAL\Z")


def _requests_incremental(layer):
    for key in ("CARGO_INCREMENTAL", "CARGO_BUILD_INCREMENTAL"):
        if layer.get(key, "0") not in ("0", ""):
            return True
    for key, value in layer.items():
        if _PROFILE_INCREMENTAL.fullmatch(key) and value in ("true", "1"):
            return True
    return any(
        "incremental" in layer.get(key, "") for key in ("RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS")
    )


def drop_for_workflow(defaults, layers):
    """Return `defaults` without the compiler-cache keys when a layer opts out.

    A layer opts out by setting its own wrapper or by asking for incremental
    compilation. The shell environment and the `env` an expression sees come
    from the same call, so they never differ.
    """

    chosen = any(key in layer for layer in layers for key in WORKFLOW_WRAPPER_KEYS) or any(
        _requests_incremental(layer) for layer in layers
    )
    if not chosen:
        return defaults
    return {key: value for key, value in defaults.items() if key not in DEFAULT_KEYS}


def _usable_binary(path):
    try:
        resolved = Path(os.path.realpath(path))
        info = resolved.stat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or not os.access(resolved, os.X_OK):
        return None
    # A file anyone else can change is a file a job could be handed instead.
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH) or info.st_uid not in (0, os.getuid()):
        return None
    if any(character in os.fspath(resolved) for character in ",\n\r\0"):
        return None
    try:
        done = subprocess.run(
            [os.fspath(resolved), "--version"],
            capture_output=True,
            timeout=15,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0 or not _VERSION.match(done.stdout):
        return None
    return resolved


def _write_wrapper(state):
    folder = Path(state) / DIRECTORY
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.is_symlink() or not folder.is_dir():
        return None
    target = folder / WRAPPER_NAME
    descriptor, name = tempfile.mkstemp(dir=folder, prefix=".wrapper-")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(_WRAPPER)
        os.chmod(name, 0o555)
        os.replace(name, target)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(name)
        return None
    if any(character in os.fspath(target) for character in ",\n\r\0"):
        return None
    return target


def locate(state, binary=None, find=None):
    """Return a `CompilerCache` for the worker, or None when there is no usable `sccache`.

    `binary` is the operator's choice. Without one the worker looks for
    `sccache` on its `PATH` through `find`.
    """

    if binary is None:
        binary = (find or shutil.which)("sccache")
    if binary is None:
        return None
    resolved = _usable_binary(binary)
    if resolved is None:
        return None
    try:
        wrapper = _write_wrapper(state)
    except OSError:
        return None
    if wrapper is None:
        return None
    return CompilerCache(resolved, wrapper)

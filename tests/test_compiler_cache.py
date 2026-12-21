# SPDX-License-Identifier: MIT

"""The compiler output cache: who gets it, what a job sees, and how it is shared."""

import ast
import os
import re
import shutil
import stat
import time
import subprocess
import tempfile
import threading
import unittest
import uuid
from pathlib import Path

from execution_core.compiler_cache import (
    CACHE_PATH,
    TOOL_PATH,
    WRAPPER_PATH,
    CompilerCache,
    drop_for_workflow,
    locate,
)
from execution_core.package_cache import (
    BRANCH_NAMESPACE,
    DEFAULT_BRANCH_NAMESPACE,
    PackageCache,
)
from execution_core.run import run_job
from execution_core.worker import Worker

from test_package_cache import IMAGE_A, _clone
from test_run import EVENT, _capture, _plan

_FAKE = """\
#!/bin/sh
if [ "$1" = "--version" ]; then
    {version}
fi
dir="${{SCCACHE_DIR:-/nowhere}}"
name="$dir/entry-$$-$(date +%s%N)"
printf '%s\\n' "$*" > "$name.tmp" && mv "$name.tmp" "$name"
exec "$@"
"""
_VERSION_OK = 'echo "sccache 0.8.2"; exit 0'
# Starts on the host and fails in a job container, where /github exists.
_VERSION_BROKEN_IN_JOB = '[ -d /github ] && exit 1; echo "sccache 0.8.2"; exit 0'


def _tool(directory, version=_VERSION_OK, mode=0o755):
    path = Path(directory) / "sccache"
    path.write_text(_FAKE.format(version=version))
    path.chmod(mode)
    return path


class LocateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="compiler-cache-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "state"

    def test_a_usable_binary_gets_a_read_only_wrapper_that_falls_back_to_the_compiler(self):
        found = locate(self.state, _tool(self.root))
        self.assertIsInstance(found, CompilerCache)
        mode = stat.S_IMODE(found.wrapper.stat().st_mode)
        self.assertEqual(mode, 0o555)
        text = found.wrapper.read_text()
        self.assertTrue(text.startswith("#!/bin/bash\n"))
        self.assertIn(f'exec "{TOOL_PATH}" "$@"', text)
        self.assertTrue(text.rstrip().endswith('exec "$@"'))
        self.assertEqual(found.binary, Path(os.path.realpath(self.root / "sccache")))

    def test_wrapper_preserves_hyphenated_cargo_bin_exe_env_vars(self):
        found = locate(self.state, _tool(self.root))
        self.assertIsNotNone(found)
        env = {**os.environ, "CARGO_BIN_EXE_example-tool": "/tmp/example-tool"}
        done = subprocess.run(
            [
                str(found.wrapper),
                "python3",
                "-c",
                "import os; print(os.environ.get('CARGO_BIN_EXE_example-tool', ''))",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(done.stdout.strip(), "/tmp/example-tool")

    def test_the_binary_is_found_on_the_path_when_the_operator_names_none(self):
        tool = _tool(self.root)
        self.assertIsNotNone(locate(self.state, None, find=lambda name: str(tool)))
        self.assertIsNone(locate(self.state, None, find=lambda name: None))

    def test_a_binary_that_cannot_be_trusted_or_does_not_run_gives_no_cache(self):
        self.assertIsNone(locate(self.state, self.root / "missing"))
        self.assertIsNone(locate(self.state, _tool(self.root, mode=0o644)))
        self.assertIsNone(locate(self.state, _tool(self.root, mode=0o775)))
        self.assertIsNone(locate(self.state, _tool(self.root, mode=0o757)))
        self.assertIsNone(locate(self.state, _tool(self.root, version='echo "other 1.0"; exit 0')))
        self.assertIsNone(
            locate(self.state, _tool(self.root, version='echo "sccache 0.8"; exit 3'))
        )
        self.assertIsNone(locate(self.state, self.root))

    def test_a_path_a_mount_option_cannot_carry_gives_no_cache(self):
        folder = self.root / "a,b"
        folder.mkdir()
        self.assertIsNone(locate(self.state, _tool(folder)))

    def test_the_tool_mounts_are_read_only_the_directory_is_not_and_the_defaults_name_them(self):
        found = locate(self.state, _tool(self.root))
        job_dir = self.root / "private"
        args = found.mount_args(job_dir)
        self.assertEqual(args[0::2], ["--mount"] * 3)
        self.assertEqual(
            args[1::2],
            [
                f"type=bind,source={found.binary},destination={TOOL_PATH},readonly",
                f"type=bind,source={found.wrapper},destination={WRAPPER_PATH},readonly",
                f"type=bind,source={job_dir},destination={CACHE_PATH}",
            ],
        )
        defaults = found.env_defaults()
        self.assertEqual(defaults["RUSTC_WRAPPER"], WRAPPER_PATH)
        self.assertEqual(defaults["CARGO_INCREMENTAL"], "0")
        self.assertEqual(defaults["SCCACHE_DIR"], CACHE_PATH)
        self.assertRegex(defaults["SCCACHE_CACHE_SIZE"], r"^\d+G$")

    def test_a_layer_that_sets_a_wrapper_or_asks_for_incremental_removes_every_default(self):
        defaults = {**CompilerCache.env_defaults(), "CI": "true"}
        for layers in (
            [{}, {"CARGO_INCREMENTAL": "0"}],
            [{"CARGO_PROFILE_DEV_INCREMENTAL": "false"}],
            [{"RUSTFLAGS": "-C opt-level=3"}],
            [{"CARGO_INCREMENTAL": ""}],
        ):
            self.assertEqual(drop_for_workflow(defaults, layers), defaults, layers)
        for layer in (
            {"RUSTC_WRAPPER": "/bin/other"},
            {"CARGO_BUILD_RUSTC_WRAPPER": "/bin/other"},
            {"CARGO_INCREMENTAL": "1"},
            {"CARGO_BUILD_INCREMENTAL": "true"},
            {"CARGO_PROFILE_DEV_INCREMENTAL": "true"},
            {"CARGO_PROFILE_RELEASE_INCREMENTAL": "1"},
            {"RUSTFLAGS": "-C incremental=/tmp/x"},
            {"CARGO_ENCODED_RUSTFLAGS": "-Cincremental=/tmp/x"},
        ):
            self.assertEqual(drop_for_workflow(defaults, [{}, layer, {}]), {"CI": "true"}, layer)


class WorkerTests(unittest.TestCase):
    def test_the_worker_finds_the_binary_and_a_worker_without_the_package_cache_has_none(self):
        with tempfile.TemporaryDirectory() as directory:
            tool = _tool(directory)
            state = Path(directory) / "state"
            clone = _clone(directory)
            worker = Worker(clone, state, compiler_cache_binary=str(tool))
            self.assertEqual(worker.compiler_cache.binary, Path(os.path.realpath(tool)))
            for options in ({"compiler_cache": False}, {"package_cache": False}):
                self.assertIsNone(
                    Worker(clone, state, compiler_cache_binary=str(tool), **options).compiler_cache
                )
            self.assertIsNone(
                Worker(
                    clone, state, compiler_cache_binary=str(Path(directory) / "none")
                ).compiler_cache
            )
            with self.assertRaises(ValueError):
                Worker(clone, state, compiler_cache="yes")

    def test_no_private_directory_without_a_package_cache_or_a_tool(self):
        with tempfile.TemporaryDirectory() as directory:
            clone = _clone(directory)
            tool = str(_tool(directory))
            with_tool = Worker(clone, Path(directory) / "s1", compiler_cache_binary=tool)
            mount = with_tool.package_cache.acquire(BRANCH_NAMESPACE, IMAGE_A, 77)
            self.assertIsNone(with_tool._begin_compiler_job(None))
            private = with_tool._begin_compiler_job(mount)
            self.assertTrue(private.is_dir())
            with_tool._finish_compiler_job(mount, private, False)
            self.assertFalse(private.exists())
            without = Worker(clone, Path(directory) / "s2", compiler_cache=False)
            other = without.package_cache.acquire(BRANCH_NAMESPACE, IMAGE_A, 77)
            self.assertIsNone(without._begin_compiler_job(other))

    def test_a_fork_an_override_and_a_foreign_event_get_no_cache_to_put_a_compiler_cache_in(self):
        from test_package_cache import _pull, _push

        digest = "sha256:" + IMAGE_A + "0" * 48
        with tempfile.TemporaryDirectory() as directory:
            worker = Worker(
                _clone(directory),
                Path(directory) / "state",
                compiler_cache_binary=str(_tool(directory)),
            )
            self.assertIsNotNone(worker.compiler_cache)
            main = _push("refs/heads/main")
            self.assertIsNotNone(worker._acquire_package_cache(main, "push", {}, digest))
            self.assertIsNone(
                worker._acquire_package_cache(_pull(head_id=900), "pull_request", {}, digest)
            )
            self.assertIsNone(
                worker._acquire_package_cache(main, "push", {"untrusted_override": True}, digest)
            )
            self.assertIsNone(worker._acquire_package_cache(main, "workflow_run", {}, digest))


_IMAGE = "FROM python:3.12-slim\nENV CARGO_HOME=/opt/cargo\nRUN mkdir -m 0777 /opt/cargo\n"
_COMPILE = """\
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: |
          {
            printf 'wrapper=%s\\n' "$RUSTC_WRAPPER"
            printf 'incremental=%s\\n' "$CARGO_INCREMENTAL"
            printf 'dir=%s\\n' "$SCCACHE_DIR"
            printf 'size=%s\\n' "$SCCACHE_CACHE_SIZE"
            if [ -n "$RUSTC_WRAPPER" ]; then
              printf 'out=%s\\n' "$("$RUSTC_WRAPPER" echo compiled)"
            fi
            printf 'tool=%s\\n' "$([ -e /opt/rookrunner/sccache ] && echo mounted)"
            printf 'entries=%s\\n' "$(ls "$SCCACHE_DIR" 2>/dev/null | grep -c '^entry-')"
          } > "$GITHUB_WORKSPACE/seen.txt"
"""
_OWN_WRAPPER = _COMPILE.replace("on: push\n", "on: push\nenv:\n  RUSTC_WRAPPER: /usr/bin/env\n", 1)
_OWN_INCREMENTAL = _COMPILE.replace("on: push\n", "on: push\nenv:\n  CARGO_INCREMENTAL: '1'\n", 1)
_CONDITION = """\
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: printf 'shell=%s\\n' "${SCCACHE_DIR:+default}" > "$GITHUB_WORKSPACE/seen.txt"
      - if: env.SCCACHE_DIR != ''
        run: printf 'when=default\\n' >> "$GITHUB_WORKSPACE/seen.txt"
      - if: env.SCCACHE_DIR == ''
        run: printf 'when=\\n' >> "$GITHUB_WORKSPACE/seen.txt"
"""
_CONDITION_OWN_BUILD_WRAPPER = _CONDITION.replace(
    "on: push\n", "on: push\nenv:\n  CARGO_BUILD_RUSTC_WRAPPER: /usr/bin/env\n", 1
)
_CONDITION_INCREMENTAL = _CONDITION.replace(
    "on: push\n", "on: push\nenv:\n  CARGO_INCREMENTAL: '1'\n", 1
)
_PLANT = """\
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: |
          "$RUSTC_WRAPPER" true
          mkdir -p "$SCCACHE_DIR/ab"
          ln -s "$GITHUB_WORKSPACE" "$SCCACHE_DIR/evil"
          ln -s /etc/passwd "$SCCACHE_DIR/ab/link"
          printf 'planted' > "$SCCACHE_DIR/ab/plain"
"""
_MANY = """\
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: |
          for i in $(seq 1 25); do "$RUSTC_WRAPPER" true; done
"""


class PrivateDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="compiler-private-")
        self.addCleanup(self.temp.cleanup)
        self.cache = PackageCache(Path(self.temp.name) / "state")
        self.mount = self.cache.acquire(BRANCH_NAMESPACE, IMAGE_A, 77)
        self.master = self.mount.compiler

    def _entry(self, name, data, age=0):
        path = self.master / name[:2] / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(data)
        os.utime(path, (time.time() - age, time.time() - age))
        return path

    def test_a_job_gets_independent_copies_so_changing_one_leaves_the_unit_whole(self):
        entry = self._entry("abcdef", b"object")
        entry.chmod(0o444)
        job = self.cache.begin_compiler_job(self.mount)
        seeded = job / "ab" / "abcdef"
        self.assertEqual(seeded.read_bytes(), b"object")
        self.assertNotEqual(os.stat(seeded).st_ino, entry.stat().st_ino)
        self.assertEqual(os.stat(seeded).st_nlink, 1)
        # A job running as the file's owner can change the mode and the bytes in place.
        seeded.chmod(0o644)
        with seeded.open("r+b") as handle:
            handle.write(b"OVERWRIT")
        self.assertEqual(entry.read_bytes(), b"object")
        self.assertEqual(stat.S_IMODE(entry.stat().st_mode), 0o444)
        self.assertEqual(stat.S_IMODE(job.stat().st_mode), 0o700)

    def test_the_unit_directory_is_outside_everything_a_job_mounts(self):
        mounted = [
            Path(part.split("source=")[1].split(",")[0])
            for part in self.mount.mount_args("/cargo")
            if "source=" in part
        ]
        job = self.cache.begin_compiler_job(self.mount)
        mounted.append(job)
        for source in mounted:
            self.assertNotIn(self.master, (source, *source.parents), source)
            self.assertFalse(
                self.master.is_relative_to(source) or source.is_relative_to(self.master), source
            )

    def test_an_interrupted_job_leaves_published_entries_intact(self):
        entry = self._entry("abcdef", b"object")
        other = self._entry("cdefgh", b"second")
        job = self.cache.begin_compiler_job(self.mount)
        for name, directory in (("abcdef", "ab"), ("cdefgh", "cd")):
            seeded = job / directory / name
            seeded.chmod(0o644)
            seeded.write_bytes(b"corrupted by an interrupted job")
        # Not merged, as when the job was cancelled or timed out.
        self.cache.finish_compiler_job(self.mount, job, False, 10**9)
        self.assertEqual(entry.read_bytes(), b"object")
        self.assertEqual(other.read_bytes(), b"second")
        self.assertFalse(job.exists())

    def test_a_merged_job_cannot_replace_an_entry_it_changed(self):
        entry = self._entry("abcdef", b"object")
        job = self.cache.begin_compiler_job(self.mount)
        seeded = job / "ab" / "abcdef"
        seeded.chmod(0o644)
        seeded.write_bytes(b"corrupted")
        self.cache.finish_compiler_job(self.mount, job, True, 10**9)
        self.assertEqual(entry.read_bytes(), b"object")
        self.assertEqual(
            sorted(path.name for path in self.master.rglob("*") if path.is_file()), ["abcdef"]
        )

    def test_two_jobs_get_two_directories(self):
        first = self.cache.begin_compiler_job(self.mount)
        second = self.cache.begin_compiler_job(self.mount)
        self.assertNotEqual(first, second)
        self.assertEqual(first.parent, second.parent)

    def test_a_new_entry_is_linked_in_read_only_and_an_existing_one_is_not_replaced(self):
        kept = self._entry("abcdef", b"original")
        job = self.cache.begin_compiler_job(self.mount)
        (job / "ab" / "abcdef").unlink()
        (job / "ab" / "abcdef").write_bytes(b"different bytes")
        (job / "cd").mkdir()
        (job / "cd" / "cdefgh").write_bytes(b"new")
        self.cache.finish_compiler_job(self.mount, job, True, 10**9)
        self.assertEqual(kept.read_bytes(), b"original")
        added = self.master / "cd" / "cdefgh"
        self.assertEqual(added.read_bytes(), b"new")
        self.assertEqual(stat.S_IMODE(added.stat().st_mode), 0o444)
        self.assertFalse(job.exists())

    def test_the_unit_is_trimmed_to_the_limit_oldest_entries_first(self):
        self._entry("aa0000", b"x" * 400, age=300)
        self._entry("bb0000", b"x" * 400, age=200)
        self._entry("cc0000", b"x" * 400, age=100)
        job = self.cache.begin_compiler_job(self.mount)
        (job / "dd").mkdir()
        (job / "dd" / "dd0000").write_bytes(b"x" * 400)
        self.cache.finish_compiler_job(self.mount, job, True, 900)
        left = sorted(path.name for path in self.master.rglob("*") if path.is_file())
        self.assertEqual(left, ["cc0000", "dd0000"])

    def test_directories_left_by_a_killed_worker_are_removed_before_the_next_first_user(self):
        self._entry("abcdef", b"object")
        job = self.cache.begin_compiler_job(self.mount)
        self.cache.release(self.mount)
        self.assertTrue(job.exists())
        again = self.cache.acquire(BRANCH_NAMESPACE, IMAGE_A, 77)
        self.assertFalse(job.exists())
        self.assertEqual((self.master / "ab" / "abcdef").read_bytes(), b"object")
        busy = self.cache.begin_compiler_job(again)
        self.cache.acquire(BRANCH_NAMESPACE, IMAGE_A, 77)
        self.assertTrue(busy.exists())

    def test_a_link_in_the_unit_is_refused_not_followed(self):
        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        (outside / "secret").write_text("keep")
        self.master.rmdir()
        self.master.symlink_to(outside)
        with self.assertRaises(OSError):
            self.cache.begin_compiler_job(self.mount)
        self.assertEqual(sorted(path.name for path in outside.iterdir()), ["secret"])


class JobTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if shutil.which("docker") is None:
            raise AssertionError("Docker is required")
        cls.image_root = tempfile.TemporaryDirectory(prefix="compiler-image-")
        folder = Path(cls.image_root.name)
        (folder / "Dockerfile").write_text(_IMAGE)
        cls.tag = f"rookrunner-compiler-{uuid.uuid4().hex[:12]}"
        subprocess.run(
            ["docker", "build", "--quiet", "-t", cls.tag, folder], check=True, capture_output=True
        )
        cls.image = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{.Id}}", cls.tag],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    @classmethod
    def tearDownClass(cls):
        subprocess.run(["docker", "rmi", "-f", cls.tag], capture_output=True)
        cls.image_root.cleanup()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="compiler-job-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cache = PackageCache(self.root / "cache-state")
        self.count = 0
        self.lock = threading.Lock()
        self.log = self.root / "docker-calls"
        self.docker = self.root / "docker"
        self.docker.write_text(
            "#!/usr/bin/env python3\n"
            "import subprocess, sys\n"
            f"with open({str(self.log)!r}, 'a', encoding='utf-8') as handle:\n"
            "    handle.write(repr(sys.argv[1:]) + '\\n')\n"
            f"raise SystemExit(subprocess.call([{shutil.which('docker')!r}, *sys.argv[1:]]))\n"
        )
        self.docker.chmod(0o755)
        self.addCleanup(self._remove_containers)
        self.tool = locate(self.root / "tool-state", _tool(self.root))

    def _remove_containers(self):
        if not self.log.exists():
            return
        for line in self.log.read_text().splitlines():
            call = ast.literal_eval(line)
            if call[:1] == ["create"] and "--name" in call:
                subprocess.run(
                    ["docker", "rm", "-f", call[call.index("--name") + 1]], capture_output=True
                )

    def _job(self, workflow, mount, tool="default", merge=True, keep=False):
        tool = self.tool if tool == "default" else tool
        job_dir = None
        if mount is not None and tool is not None:
            job_dir = self.cache.begin_compiler_job(mount)
        with self.lock:
            self.count += 1
            root = self.root / f"job-{self.count}"
            root.mkdir()
        _repo, snapshot, digest, workspace = _capture(root, workflow)
        try:
            result = run_job(
                snapshot,
                digest,
                workspace,
                _plan(workflow),
                self.image,
                EVENT,
                docker=str(self.docker),
                package_cache=mount,
                compiler_cache=None if job_dir is None else tool,
                compiler_dir=job_dir,
            )
        except BaseException:
            if job_dir is not None:
                self.cache.finish_compiler_job(mount, job_dir, False, 10**12)
            raise
        self.assertEqual(result["status"], "succeeded", result)
        self.job_dir = job_dir
        if job_dir is not None and not keep:
            self.cache.finish_compiler_job(mount, job_dir, merge, 10**12)
        return workspace

    def _seen(self, workspace):
        pairs = (line.partition("=") for line in (workspace / "seen.txt").read_text().splitlines())
        return {key: value for key, _sep, value in pairs}

    def _mount(self, namespace=BRANCH_NAMESPACE):
        return self.cache.acquire(namespace, IMAGE_A, 77)

    def test_a_job_compiles_through_the_wrapper_and_the_cache_lands_in_its_unit(self):
        mount = self._mount()
        seen = self._seen(self._job(_COMPILE, mount))
        self.assertEqual(seen["wrapper"], WRAPPER_PATH)
        self.assertEqual(seen["incremental"], "0")
        self.assertEqual(seen["dir"], CACHE_PATH)
        self.assertEqual(seen["out"], "compiled")
        self.assertEqual(seen["tool"], "mounted")
        self.assertEqual(seen["entries"], "1")
        entries = sorted((mount.compiler).glob("entry-*"))
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].read_text().strip(), "echo compiled")

    def test_a_later_job_sees_what_an_earlier_job_cached(self):
        mount = self._mount()
        self._job(_COMPILE, mount)
        self.assertEqual(self._seen(self._job(_COMPILE, mount))["entries"], "2")

    def test_the_two_namespaces_of_one_image_share_no_compiled_output(self):
        branch = self._mount(BRANCH_NAMESPACE)
        trunk = self._mount(DEFAULT_BRANCH_NAMESPACE)
        self.assertNotEqual(branch.shared, trunk.shared)
        self._job(_COMPILE, branch)
        self._job(_COMPILE, branch)
        self.assertEqual(self._seen(self._job(_COMPILE, trunk))["entries"], "1")
        self.assertEqual(len(list((branch.compiler).glob("entry-*"))), 2)
        self.assertEqual(len(list((trunk.compiler).glob("entry-*"))), 1)

    def test_a_job_with_no_package_cache_gets_no_compiler_cache(self):
        seen = self._seen(self._job(_COMPILE, None))
        self.assertEqual(seen["wrapper"], "")
        self.assertEqual(seen["dir"], "")
        self.assertEqual(seen["tool"], "")
        self.assertEqual(seen["entries"], "0")
        self.assertEqual(list(self.cache.root.rglob("entry-*")), [])

    def test_a_job_without_the_tool_gets_no_wrapper_and_the_package_cache_stays(self):
        mount = self._mount()
        seen = self._seen(self._job(_COMPILE, mount, tool=None))
        self.assertEqual((seen["wrapper"], seen["incremental"], seen["dir"]), ("", "", ""))
        self.assertEqual(seen["tool"], "")
        self.assertEqual(list(mount.compiler.glob("entry-*")), [])

    def test_a_workflow_that_sets_its_own_wrapper_keeps_it_and_gets_no_other_default(self):
        mount = self._mount()
        seen = self._seen(self._job(_OWN_WRAPPER, mount))
        self.assertEqual(seen["wrapper"], "/usr/bin/env")
        self.assertEqual(seen["out"], "compiled")
        self.assertEqual((seen["incremental"], seen["dir"], seen["size"]), ("", "", ""))
        self.assertEqual(list((mount.compiler).glob("entry-*")), [])

    def test_a_workflow_that_asks_for_incremental_compilation_gets_none_of_the_defaults(self):
        mount = self._mount()
        seen = self._seen(self._job(_OWN_INCREMENTAL, mount))
        self.assertEqual(seen["incremental"], "1")
        self.assertEqual((seen["wrapper"], seen["dir"], seen["size"]), ("", "", ""))
        self.assertNotIn("out", seen)
        self.assertEqual(list((mount.compiler).glob("entry-*")), [])

    def test_a_step_condition_sees_the_same_defaults_as_the_shell(self):
        mount = self._mount()
        for workflow, expected in (
            (_CONDITION, "default"),
            (_CONDITION_OWN_BUILD_WRAPPER, ""),
            (_CONDITION_INCREMENTAL, ""),
        ):
            workspace = self._job(workflow, mount)
            seen = self._seen(workspace)
            self.assertEqual((seen["shell"], seen["when"]), (expected, expected))

    def test_a_binary_that_cannot_start_in_the_image_never_fails_the_build(self):
        broken = locate(self.root / "broken-state", _tool(self.root, _VERSION_BROKEN_IN_JOB))
        self.assertIsNotNone(broken)
        mount = self._mount()
        seen = self._seen(self._job(_COMPILE, mount, tool=broken))
        self.assertEqual(seen["out"], "compiled")
        self.assertEqual(seen["entries"], "0")

    def test_wrapper_works_without_python3_on_path_and_preserves_hyphenated_env(self):
        # Use a #!/bin/bash stand-in so the container's /bin/sh (dash) does not
        # strip the hyphenated variable inside the test fake itself.
        bash_fake = self.root / "sccache-bash"
        bash_fake.write_text(
            _FAKE.format(version=_VERSION_OK).replace("#!/bin/sh", "#!/bin/bash", 1)
        )
        bash_fake.chmod(0o755)
        bash_tool = locate(self.root / "bash-tool-state", bash_fake)
        self.assertIsNotNone(bash_tool)
        workflow = (
            "on: push\n"
            "jobs:\n"
            "  build:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - run: |\n"
            "          mkdir -p /tmp/no-py\n"
            "          for b in bash sh env echo date mv; do\n"
            '            p="$(command -v "$b")" && ln -sf "$p" "/tmp/no-py/$b"\n'
            "          done\n"
            '          out="$(PATH=/tmp/no-py env CARGO_BIN_EXE_my-tool=/tmp/my-tool "$RUSTC_WRAPPER" env)"\n'
            '          printf "has_py=%s\\n" "$(PATH=/tmp/no-py command -v python3 || true)" > "$GITHUB_WORKSPACE/seen.txt"\n'
            '          printf "tool_env=%s\\n" "$(printf "%s\\n" "$out" | grep "^CARGO_BIN_EXE_my-tool=")" >> "$GITHUB_WORKSPACE/seen.txt"\n'
        )
        mount = self._mount()
        seen = self._seen(self._job(workflow, mount, tool=bash_tool))
        self.assertEqual(seen["has_py"], "")
        self.assertEqual(seen["tool_env"], "CARGO_BIN_EXE_my-tool=/tmp/my-tool")

    def test_jobs_running_at_once_each_get_their_own_directory_and_all_entries_are_merged(self):
        mount = self._mount()
        errors = []
        private = []

        def run():
            try:
                self._job(_MANY, mount, keep=True)
                private.append(self.job_dir)
            except BaseException as error:  # reported to the test thread below
                errors.append(error)

        threads = [threading.Thread(target=run) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        # No job wrote into the unit's directory or into another job's.
        self.assertEqual(len(set(private)), 3)
        self.assertEqual(list((mount.compiler).iterdir()), [])
        for job_dir in private:
            self.assertEqual(len(list(job_dir.iterdir())), 25)
        for job_dir in private:
            self.cache.finish_compiler_job(mount, job_dir, True, 10**12)
        entries = list((mount.compiler).iterdir())
        self.assertEqual(len(entries), 75)
        self.assertEqual({entry.read_text().strip() for entry in entries}, {"true"})
        self.assertEqual(list((mount.root / "jobs").iterdir()), [])
        self.assertEqual(self._seen(self._job(_COMPILE, mount))["entries"], "76")

    def test_what_a_job_adds_reaches_the_unit_only_when_it_ends_by_itself(self):
        mount = self._mount()
        workspace = self._job(_COMPILE, mount, keep=True)
        self.assertEqual(self._seen(workspace)["entries"], "1")
        self.assertEqual(list((mount.compiler).iterdir()), [])
        self.cache.finish_compiler_job(mount, self.job_dir, False, 10**12)
        self.assertEqual(list((mount.compiler).iterdir()), [])
        self.assertFalse(self.job_dir.exists())
        self._job(_COMPILE, mount, merge=True)
        self.assertEqual(len(list((mount.compiler).iterdir())), 1)

    def test_a_link_a_job_plants_in_its_directory_is_never_followed_or_merged(self):
        mount = self._mount()
        outside = self.root / "outside"
        outside.mkdir()
        workspace = self._job(_PLANT, mount)
        self.assertEqual(list(outside.iterdir()), [])
        master = mount.compiler
        names = {str(path.relative_to(master)) for path in master.rglob("*")}
        self.assertIn("ab/plain", names)
        self.assertNotIn("evil", names)
        self.assertNotIn("ab/link", names)
        self.assertTrue(workspace.exists())


_REAL = """\
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: |
          cd "$GITHUB_WORKSPACE"
          mkdir -p out
          for i in 1 2 3 4 5 6; do
            printf 'pub fn f%s_%s() -> u32 { %s }\\n' "$i" "$JOB_TAG" "$i" > "x$i.rs"
            "$RUSTC_WRAPPER" rustc --crate-type=lib --crate-name="x$i" --edition=2021 --emit=link --out-dir=out "x$i.rs"
          done
          printf 'pub fn shared() -> u32 { 7 }\\n' > shared.rs
          "$RUSTC_WRAPPER" rustc --crate-type=lib --crate-name=shared --edition=2021 --emit=link --out-dir=out shared.rs
          /opt/rookrunner/sccache --show-stats > stats.txt
"""


def _counter(text, name):
    """The number on the `name` line of an `sccache --show-stats` report, or None."""

    found = re.search(rf"^{re.escape(name)}\s+(\d+)\s*$", text, re.MULTILINE)
    return int(found.group(1)) if found else None


@unittest.skipUnless(
    os.environ.get("ROOKRUNNER_TEST_SCCACHE") and os.environ.get("ROOKRUNNER_TEST_RUST_IMAGE"),
    "set ROOKRUNNER_TEST_SCCACHE to a static sccache and ROOKRUNNER_TEST_RUST_IMAGE to a local "
    "image that has rustc, to run real servers",
)
class RealServerTests(unittest.TestCase):
    """Real `sccache` servers in real containers, which CI cannot download."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="compiler-real-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cache = PackageCache(self.root / "cache-state")
        self.tool = locate(self.root / "tool-state", os.environ["ROOKRUNNER_TEST_SCCACHE"])
        self.assertIsNotNone(self.tool)
        self.image = subprocess.run(
            [
                "docker",
                "image",
                "inspect",
                "--format",
                "{{.Id}}",
                os.environ["ROOKRUNNER_TEST_RUST_IMAGE"],
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        self.count = 0
        self.lock = threading.Lock()

    def _run(self, mount, tag):
        job_dir = self.cache.begin_compiler_job(mount)
        with self.lock:
            self.count += 1
            root = self.root / f"job-{self.count}"
            root.mkdir()
        workflow = _REAL.replace("$JOB_TAG", tag)
        with self.lock:
            _repo, snapshot, digest, workspace = _capture(root, workflow)
        try:
            result = run_job(
                snapshot,
                digest,
                workspace,
                _plan(workflow),
                self.image,
                EVENT,
                package_cache=mount,
                compiler_cache=self.tool,
                compiler_dir=job_dir,
            )
        finally:
            self.cache.finish_compiler_job(mount, job_dir, True, 3 * 1024**3)
        self.assertEqual(result["status"], "succeeded", result)
        return (workspace / "stats.txt").read_text()

    def test_overlapping_jobs_with_real_servers_all_succeed_and_a_later_job_hits_their_entries(
        self,
    ):
        mount = self.cache.acquire(BRANCH_NAMESPACE, IMAGE_A, 77)
        stats, errors = [], []

        def run(tag):
            try:
                stats.append(self._run(mount, tag))
            except BaseException as error:  # reported to the test thread below
                errors.append(error)

        threads = [threading.Thread(target=run, args=(f"j{n}",)) for n in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(stats), 4)
        for text in stats:
            # Every request was seen, and no counter that names a failure moved.
            self.assertEqual(_counter(text, "Compile requests"), 7, text)
            for name in (
                "Cache errors",
                "Cache read errors",
                "Cache write errors",
                "Cache timeouts",
                "Compilation failures",
                "Non-cacheable compilations",
            ):
                self.assertEqual(_counter(text, name), 0, f"{name}\n{text}")
        # Every contributor's own distinct output is reused, not only the first one's.
        for tag in ("j0", "j1", "j2", "j3"):
            later = self._run(mount, tag)
            self.assertEqual(_counter(later, "Cache hits"), 7, f"{tag}\n{later}")
            self.assertEqual(_counter(later, "Cache misses"), 0, f"{tag}\n{later}")

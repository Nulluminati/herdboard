import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from support.paths import ROOT

HOOK = ROOT / ".pi/provision-worktree"

# A fake uv that records what the hook passes to it.
FAKE_UV = """#!/bin/sh
printf '%s\\n' "$*" > args.txt
printf '%s\\n' "$TMPDIR" > tmpdir.txt
printf '%s\\n' "$UV_CACHE_DIR" > cache.txt
printf '%s\\n' "$UV_LINK_MODE" > link-mode.txt
mkdir -p "$UV_CACHE_DIR"
printf 'cache' > "$UV_CACHE_DIR/item"
exit "${FAKE_UV_STATUS:-0}"
"""


class PiProvisionHookTests(unittest.TestCase):
    """pi refuses an isolated worker unless the project has a setup hook."""

    def setUp(self):
        self.worktree = Path(tempfile.mkdtemp(prefix="provision-hook-"))
        self.addCleanup(shutil.rmtree, self.worktree)
        (self.worktree / ".pi").mkdir()
        shutil.copy2(HOOK, self.worktree / ".pi/provision-worktree")
        bin_dir = self.worktree / "bin"
        bin_dir.mkdir()
        uv = bin_dir / "uv"
        uv.write_text(FAKE_UV, encoding="utf-8")
        uv.chmod(0o755)
        self.env = {"PATH": f"{bin_dir}:/usr/bin:/bin"}

    def run_hook(self, **env):
        return subprocess.run(
            ["./.pi/provision-worktree"],
            cwd=self.worktree,
            env={**self.env, **env},
            capture_output=True,
            text=True,
            check=False,
        )

    def read(self, name):
        return (self.worktree / name).read_text(encoding="utf-8").strip()

    def test_is_executable(self):
        self.assertTrue(os.access(HOOK, os.X_OK))

    def test_installs_the_locked_dependencies(self):
        result = self.run_hook()
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertEqual(self.read("args.txt"), "sync --frozen")

    def test_keeps_cache_and_temporary_files_in_swept_scratch(self):
        self.run_hook()
        scratch = Path(self.read("tmpdir.txt"))
        # pi's Git exclusion and patch capture discard only this name.
        self.assertRegex(scratch.name, r"^provision-tmp-[A-Za-z0-9]{8}$")
        self.assertEqual(scratch.parent, self.worktree / ".pi")
        self.assertEqual(Path(self.read("cache.txt")), scratch / "uv-cache")
        # The environment must not link to cache files that the hook deletes.
        self.assertEqual(self.read("link-mode.txt"), "copy")
        self.assertFalse(scratch.exists())

    def test_reports_failure_and_removes_scratch(self):
        result = self.run_hook(FAKE_UV_STATUS="9")
        self.assertEqual(result.returncode, 9)
        self.assertEqual(sorted(p.name for p in (self.worktree / ".pi").iterdir()), ["provision-worktree"])

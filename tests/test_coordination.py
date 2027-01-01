from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from claude_recent_sync.cli import ClaudeLayout, SyncError, index_hashes, mirror_sessions, write_guard
from claude_recent_sync.migration_writes import apply_import
from claude_recent_sync.workflow import detailed_plan
from test_accounts import Fixture


class WriterTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.f = Fixture(Path(home.name))
        self.layout = self.f.layout
        self.previous = index_hashes(self.f.target.session_dir)

    def mirror(self, dry=False):
        return mirror_sessions(self.layout, self.f.source, self.f.target, dry_run=dry, delete=False,
                               allow_empty_source=False)

    def test_busy_lock_prevents_backup_or_write_but_not_a_preview(self):
        with write_guard(self.layout):
            self.assertTrue(self.mirror(True)["changed"])
            with self.assertRaisesRegex(SyncError, "另一个本机进程"):
                self.mirror()
            with self.assertRaisesRegex(SyncError, "另一个本机进程"):
                apply_import(layout=self.layout, source=self.f.source, target=self.f.target,
                             initial=detailed_plan(self.f.source, self.f.target), stage=self.f.home / "stage",
                             mutations=[], incoming=index_hashes(self.f.source.session_dir),
                             before=self.previous, delete=False, verify=lambda: None, copy=None)
        self.assertFalse(self.layout.backup_root.exists())
        self.assertEqual(index_hashes(self.f.target.session_dir), self.previous)
        self.assertEqual(self.mirror()["targetCountAfter"], 2)

    def test_cross_process_guard_across_deployments_and_failure_cleanup(self):
        alternate = self.layout.claude_dir.with_name("Claude-3p")
        alternate.mkdir()
        source = Path(__file__).resolve().parents[1] / "src"
        check = """from pathlib import Path
import sys
from claude_recent_sync.cli import ClaudeLayout, SyncError, write_guard
try:
    with write_guard(ClaudeLayout(Path(sys.argv[1]), Path(sys.argv[2]))):
        print('clear')
except SyncError:
    print('busy')
"""

        def guard_in_another_process():
            return subprocess.check_output(
                [sys.executable, "-B", "-c", check, alternate, self.layout.projects_dir],
                env={**os.environ, "PYTHONPATH": str(source)}, text=True, cwd=self.f.home,
            ).strip()

        with write_guard(self.layout):
            self.assertEqual(guard_in_another_process(), "busy")
            with tempfile.TemporaryDirectory() as other:
                with write_guard(ClaudeLayout(Path(other) / "Claude", Path(other) / "projects")):
                    pass
        with patch("claude_recent_sync.cli.create_backup", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                self.mirror()
        self.assertEqual(guard_in_another_process(), "clear")
        self.assertFalse(list(self.f.home.rglob("*.lock")))

    def test_coincident_directories_do_not_lock_themselves(self):
        with write_guard(ClaudeLayout(self.f.home, self.f.home / "projects")):
            pass

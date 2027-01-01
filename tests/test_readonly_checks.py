from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from claude_recent_sync.cli import SyncError
from claude_recent_sync.workflow import detailed_plan, run_sync_workflow, stale_resume_ids
from test_accounts import Fixture


class ReadOnlyCheckTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.f = Fixture(Path(temp.name))
        self.other = self.f.target.session_dir / "local_other.json"
        self.main = self.f.target.session_dir / "local_main.json"

    def sync(self, during_settle=None):
        def progress(step, _title, state, _detail):
            if step == "settle" and state == "running" and during_settle:
                during_settle()

        return run_sync_workflow(self.f.layout, self.f.source, self.f.target,
                                 progress=progress, settle_delay=0)

    def test_block_busy_branch_before_writing(self):
        original = self.other.read_bytes()
        with patch("claude_recent_sync.workflow.target_backend_processes", return_value=[{"pid": 100}]):
            with self.assertRaisesRegex(SyncError, "在运行"):
                self.sync()
        self.assertEqual(self.other.read_bytes(), original)
        self.assertFalse(self.main.exists())
        self.assertFalse(self.f.layout.backup_root.exists())

    def test_do_not_flag_a_branch_when_a_different_index_keeps_it(self):
        self.f.index(self.f.source, "renamed", "old-session", "Still here", 1)
        self.assertEqual(stale_resume_ids(detailed_plan(self.f.source, self.f.target)), set())

    def test_delayed_check_never_removes_an_unreviewed_session(self):
        def new_session():
            self.f.index(self.f.target, "other", "fresh", "New work", 2)

        with self.assertRaisesRegex(SyncError, "已保留"):
            self.sync(new_session)
        self.assertIn(b"New work", self.other.read_bytes())
        self.assertEqual(len(list(self.f.layout.backup_root.glob("*/manifest.json"))), 1)

    def test_no_op_does_not_copy_an_unreviewed_source_change(self):
        self.sync()
        original = self.main.read_bytes()

        def change_source():
            self.f.index(self.f.source, "main", "source-session", "New source", 13)

        with self.assertRaisesRegex(SyncError, "已保留"):
            self.sync(change_source)
        self.assertEqual(self.main.read_bytes(), original)
        self.assertEqual(len(list(self.f.layout.backup_root.glob("*/manifest.json"))), 1)

    def test_missing_transcript_at_final_check_prevents_success(self):
        def remove_transcript():
            (self.f.memory.parent / "source-session.jsonl").unlink()

        with self.assertRaisesRegex(SyncError, "转录缺失"):
            self.sync(remove_transcript)

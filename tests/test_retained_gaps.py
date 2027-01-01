from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from claude_recent_sync.cli import SyncError
from claude_recent_sync.restore_preview import RestorePreviews
from claude_recent_sync.transfers import AccountTransfers
from claude_recent_sync.workflow import restore_backup_workflow, run_sync_workflow
from test_accounts import Fixture, write


class RetainedGapTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.f = Fixture(Path(temp.name))
        self.state = self.f.home / "state"
        self.service = AccountTransfers(self.f.layout, self.state)
        self.old = self.f.target.session_dir / "local_other.json"
        self.new = self.f.target.session_dir / "local_main.json"
        self.missing = self.f.memory.parent / "old-session.jsonl"
        self.missing.unlink()

    def preview(self):
        return self.service.preview("Claude/account-a", "Claude/account-b", mode="merge")

    def test_keep_unrelated_orphan_and_support_restore_without_recreating_it(self):
        before = self.old.read_bytes()
        preview = self.preview()
        self.assertEqual(preview["blockers"], [])
        self.assertEqual(preview["retainedMissing"], [self.old.name])
        orphan = next(item for item in preview["plan"]["sessions"] if item["indexName"] == self.old.name)
        self.assertTrue(orphan["retainedMissing"])
        result = self.service.run(preview["planId"], settle_delay=0)
        self.assertEqual(result["status"], "warning")
        self.assertIn("未修复", result["warning"])
        self.assertTrue(self.new.is_file())
        self.assertEqual(self.old.read_bytes(), before)
        self.assertFalse(self.missing.exists())
        review = RestorePreviews(self.f.layout)
        backup = Path(result["backup"]).name
        diff = review.preview(backup)
        self.assertEqual(diff["retainedMissing"], [self.old.name])
        restored = restore_backup_workflow(self.f.layout, backup, review=review.consume(backup, diff["restorePlanId"]))
        self.assertEqual(restored["status"], "warning")
        self.assertFalse(self.new.exists())
        self.assertEqual(self.old.read_bytes(), before)
        self.assertFalse(self.missing.exists())
        # A later restore must never introduce a missing transcript entry.
        self.old.unlink()
        with self.assertRaisesRegex(SyncError, "无效"):
            review.preview(backup)

    def test_automatic_sync_does_not_accept_ignored_gaps(self):
        with self.assertRaisesRegex(SyncError, "保留"):
            run_sync_workflow(self.f.layout, self.f.source, self.f.target, automatic=True, delete=False,
                              settle_delay=0, retained_missing={self.old.name: "old-session"})
        self.assertFalse(self.new.exists())

    def test_unreviewed_or_changed_retained_content_never_passes(self):
        preview = self.preview()
        write(self.old, {"title": "changed", "cliSessionId": "old-session"})
        with self.assertRaisesRegex(SyncError, "已改变"):
            self.service.run(preview["planId"], settle_delay=0)
        self.assertFalse(self.new.exists())

    def test_new_transcript_failure_during_write_is_rolled_back(self):
        preview = self.preview()
        original = self.old.read_bytes()

        def lose_transcript(step, title, state, detail):
            if step == "validate" and state == "running":
                (self.f.memory.parent / "source-session.jsonl").unlink()

        with self.assertRaisesRegex(SyncError, "缺失"):
            self.service.run(preview["planId"], lose_transcript, settle_delay=0)
        self.assertFalse(self.new.exists())
        self.assertEqual(self.old.read_bytes(), original)

    def test_damaged_transcript_and_missing_source_still_block(self):
        write(self.missing, "broken record")
        self.assertTrue(self.preview()["blockers"])
        self.missing.unlink()
        (self.f.memory.parent / "source-session.jsonl").unlink()
        self.assertTrue(self.preview()["blockers"])

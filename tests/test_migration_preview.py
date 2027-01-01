from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_accounts import Fixture, write
from claude_recent_sync.bundles import export_bundle, open_bundle
from claude_recent_sync.cli import SyncError
from claude_recent_sync.transfers import AccountTransfers, restore_import


class MigrationPreviewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.source = Fixture(root / "old")
        self.dest = Fixture(root / "new")
        self.before = self.dest.target.session_dir / "local_other.json"
        self.transcript = self.dest.memory.parent / "source-session.jsonl"
        self.state = root / "state"
        self.package = self.state / "imports/snapshot"
        self.service = AccountTransfers(self.dest.layout, self.state)
        artifact = "source-session/tool-results/memory/log.json"
        self.attachment = self.dest.memory.parent / artifact
        self.history = self.dest.home / ".claude/file-history/source-session/snapshot@1"
        write(self.source.memory.parent / artifact, {"cwd": str(self.source.home)})
        write(self.source.home / ".claude/file-history/source-session/snapshot@1", "old data")
        write(self.history, "other data")
        password = "sample-password"
        export_bundle(self.source.layout, self.source.source, root / "moving.crsync", password)
        open_bundle(root / "moving.crsync", self.package, password)

    def preview(self, **options):
        return self.service.preview("package:snapshot", "Claude/account-b", mode="merge", **options)

    def test_all_file_groups_are_visible_and_noop_is_read_only(self):
        ignore = self.dest.memory / ".DS_Store"
        write(ignore, "Finder metadata")
        extra = self.dest.memory / "obsolete.md"
        write(extra, "will be mirrored")
        original = self.transcript.read_bytes()
        preview = self.preview()
        payload = preview["payloadPlan"]
        self.assertEqual(payload["counts"]["added"], 1)
        self.assertEqual(payload["counts"]["updated"], 2)
        self.assertEqual([row["category"] for row in payload["files"]], ["history", "transcript", "artifact"])
        self.assertFalse(any("tool-results" in row["path"] for row in preview["memoryPlan"]["files"]))
        self.assertEqual(preview["memoryPlan"]["counts"]["deleted"], 1)
        self.assertEqual(self.transcript.read_bytes(), original)
        applied = self.service.run(preview["planId"], settle_delay=0)
        self.assertTrue(ignore.exists())
        self.assertFalse(extra.exists())
        self.assertEqual(self.history.read_text(), "old data")
        self.assertEqual(json.loads(self.attachment.read_text())["cwd"], str(self.source.home))
        self.assertTrue(self.before.exists())
        repeated = self.preview()
        self.assertEqual(repeated["payloadPlan"]["changed"], 0)
        self.assertEqual(repeated["memoryPlan"]["changed"], 0)
        self.assertFalse(repeated["plan"]["changed"])
        with patch("claude_recent_sync.transfers.apply_import") as apply:
            second = self.service.run(repeated["planId"], settle_delay=0)
        apply.assert_not_called()
        self.assertIsNone(second["backup"])
        self.assertEqual(len(list(self.dest.layout.backup_root.glob("*/manifest.json"))), 1)
        restore_import(Path(applied["backup"]), self.dest.layout)
        self.assertEqual(self.transcript.read_bytes(), original)
        self.assertEqual(self.history.read_text(), "other data")
        self.assertFalse(self.attachment.exists())
        self.assertTrue(extra.exists())
        self.assertTrue(ignore.exists())

    def test_unindexed_destination_changes_require_new_preview(self):
        for path in (self.transcript, self.history, self.attachment):
            with self.subTest(suffix=path.suffix):
                preview = self.preview()
                write(path, "new work")
                with self.assertRaisesRegex(SyncError, "已改变"):
                    self.service.run(preview["planId"], settle_delay=0)
                self.assertEqual(path.read_text(), "new work")
                self.assertTrue(self.before.exists())
                self.assertFalse(self.dest.layout.backup_root.exists())
                self.assertFalse(list(self.state.glob(".apply-*")))

    def test_new_memory_arriving_after_preview_is_never_silently_removed(self):
        preview = self.preview()
        extra = self.dest.memory / "created-after-preview.md"
        write(extra, "keep me")
        with self.assertRaisesRegex(SyncError, "已改变"):
            self.service.run(preview["planId"], settle_delay=0)
        self.assertEqual(extra.read_text(), "keep me")
        self.assertFalse(self.dest.layout.backup_root.exists())

    def test_transfer_preserves_edits_arriving_during_delayed_check(self):
        preview = self.preview()
        original = self.transcript.read_bytes()

        def on_settle(step, title, state, detail):
            if step == "settle" and state == "running":
                write(self.history, "new work")
                self.dest.index(self.dest.target, "concurrent", "additional", "New work", 45)

        with self.assertRaisesRegex(SyncError, "未能安全回滚"):
            self.service.run(preview["planId"], progress=on_settle, settle_delay=0)
        self.assertEqual(self.transcript.read_bytes(), original)
        self.assertEqual(self.history.read_text(), "new work")
        self.assertTrue((self.dest.target.session_dir / "local_concurrent.json").exists())
        self.assertTrue(self.before.exists())
        self.assertFalse(self.attachment.exists())

    def test_long_destination_can_be_repaired_before_materialization(self):
        project = str(self.source.project)
        too_long = "/Users/new/" + "work/" * 56 + "project"
        with patch("claude_recent_sync.transfers.materialize_file") as stage:
            invalid = self.preview(mappings={project: too_long})
            stage.assert_not_called()
        self.assertTrue(invalid["mappingError"])
        self.assertEqual(invalid["source"]["accountKey"], "package:snapshot")
        self.assertEqual(invalid["target"]["accountKey"], "Claude/account-b")
        self.assertEqual(invalid["missingPaths"], [too_long])
        self.assertEqual(invalid["projectMappings"][0]["source"], project)
        self.assertIsNone(invalid["planId"])
        self.assertFalse(self.dest.layout.backup_root.exists())
        repaired = self.preview(mappings={project: str(self.dest.project)})
        self.assertTrue(repaired["planId"])
        self.assertEqual(repaired["blockers"], [])

    def test_no_op_verification_does_not_report_success_after_external_removal(self):
        self.service.run(self.preview()["planId"], settle_delay=0)
        second = self.preview()
        self.assertFalse(second["plan"]["changed"])
        self.assertFalse(second["payloadPlan"]["changed"])

        def on_settle(step, title, state, detail):
            if step == "settle" and state == "running":
                (self.dest.target.session_dir / "local_main.json").unlink()

        with self.assertRaisesRegex(SyncError, "未执行写入"):
            self.service.run(second["planId"], progress=on_settle, settle_delay=0)
        self.assertFalse((self.dest.target.session_dir / "local_main.json").exists())

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from claude_recent_sync.cli import SyncError
from claude_recent_sync.transfers import AccountTransfers
from test_accounts import Fixture, write


class StandaloneSelectionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.fixture = Fixture(Path(folder.name))
        self.state = self.fixture.home / "state"
        self.service = AccountTransfers(self.fixture.layout, self.state)
        self.login = self.fixture.layout.claude_dir / "cowork-enabled-cli-ops.json"
        self.login.unlink()

    def test_source_is_available_for_export_without_active_target(self):
        preview = self.service.preview("Claude/account-a")
        self.assertEqual(preview["source"]["accountKey"], "Claude/account-a")
        self.assertEqual(preview["source"]["profileId"], "team-a")
        self.assertEqual(preview["context"]["memoryFileCount"], 1)
        self.assertNotIn("projectRoots", preview["context"])
        self.assertIsNone(preview["target"])
        self.assertIsNone(preview["planId"])
        self.assertIn("目标", preview["blockers"][0])

    def test_partial_imports_do_not_break_local_selection(self):
        for name, payload in (("partial", {"format": 1}), ("bad", "{")):
            write(self.state / "imports" / name / "manifest.json", payload)
        manifest = {"format": 1, "accountId": "a", "profileId": "b",
                    "deployment": "Claude", "indexCount": 3, "createdAt": "2026-10-17"}
        path = self.state / "imports/live"
        write(path / "manifest.json", manifest)
        write(self.state / "imports/.staging/manifest.json", manifest)
        path.with_name("link").symlink_to(path)
        path.with_name("invalid").mkdir()
        (path.with_name("invalid") / "manifest.json").write_bytes(b"\xff")
        self.assertEqual(set(self.service.packages()), {"package:live"})
        preview = self.service.preview("package:live")
        self.assertIsNone(preview["planId"])
        self.assertEqual(preview["source"]["sessionCount"], 3)
        self.assertEqual(len(preview["accounts"]), 3)
        with self.assertRaisesRegex(SyncError, "工作区"):
            self.service.preview("package:live", source_profile="other")
        with self.assertRaisesRegex(SyncError, "不完整"):
            self.service.preview("package:live", "Claude/account-b")
        with self.assertRaises(SyncError):
            self.service.identity("package:gone")
        with self.assertRaises(SyncError):
            self.service.preview("Claude/deleted")

    def test_new_target_never_sets_a_source(self):
        before = self.service.preview()
        self.assertIsNone(before["source"])
        self.assertIsNone(before["target"])
        write(self.login, {"ownerAccountId": "account-a"})
        later = self.service.preview()
        self.assertIsNone(later["source"])
        self.assertEqual(later["target"]["accountKey"], "Claude/account-a")
        self.assertIsNone(later["planId"])

from __future__ import annotations

import json
import unittest
import urllib.error
from unittest.mock import patch

import test_server
from claude_recent_sync.cli import index_hashes
from test_accounts import write


class SwitchCheckTests(unittest.TestCase):
    setUp = test_server.ServerTests.setUp
    tearDown = test_server.ServerTests.tearDown
    request = test_server.ServerTests.request

    def report(self):
        return json.loads(self.request("/api/switch-check"))

    def test_read_only_with_actual_direction_and_no_personal_details(self):
        f = self.fixture
        before = [index_hashes(ref.session_dir) for ref in (f.source, f.target)]
        state = self.context.settings.store.path.read_bytes()
        report = self.report()
        self.assertFalse(report["enabled"])
        self.assertEqual(report["accountKey"], "Claude/account-b")
        self.assertEqual(report["sourceCount"], 1)
        self.assertEqual(report["memoryFiles"], 1)
        self.assertEqual(report["checkedFiles"], 2)
        self.assertTrue(report["globalGuide"])
        self.assertEqual(len(report["destinations"]), 1)
        row = report["destinations"][0]
        self.assertEqual(row["accountKey"], "Claude/account-a")
        self.assertEqual((row["covered"], row["add"], row["update"]), (1, 1, 0))
        self.assertEqual(row["status"], "ready")
        self.assertEqual([index_hashes(ref.session_dir) for ref in (f.source, f.target)], before)
        self.assertEqual(self.context.settings.store.path.read_bytes(), state)
        self.assertIsNone(self.context.jobs.latest())
        self.assertFalse(f.layout.backup_root.exists())
        encoded = json.dumps(report)
        for text in ("local_main", "old-session", "Research", "Old work", str(f.home), "MEMORY.md"):
            self.assertNotIn(text, encoded)

    def test_readiness_separates_unavailable_entries_and_keeps_advances(self):
        f = self.fixture
        f.index(f.source, "other", "old-session", "Later", 20)
        f.index(f.target, "missing", "old-missing", "Old", 2).unlink()
        f.index(f.source, "unavailable", "target-missing", "Unlinked", 1).unlink()
        self.context.settings.update({"autoSync": True})
        snapshot = self.report()
        self.assertTrue(snapshot["enabled"])
        self.assertEqual((snapshot["available"], snapshot["unlinked"], snapshot["activeMissing"]), (1, 1, 1))
        row = snapshot["destinations"][0]
        self.assertEqual(row["status"], "warning")
        self.assertEqual((row["covered"], row["keptNewer"], row["retainedMissing"]), (1, 1, 1))
        self.assertEqual(row["update"], 0)

    def test_ambiguous_destination_is_blocked_without_hiding_other_profiles(self):
        f = self.fixture
        f.index(f.layout.profile_ref("account-a", "different"), "x", "extra", "Task", 1)
        f.index(f.layout.profile_ref("another", "team"), "y", "new", "New", 2)
        rows = {row["accountKey"]: row for row in self.report()["destinations"]}
        self.assertEqual(rows["Claude/account-a"]["status"], "blocked")
        self.assertEqual(rows["Claude/another"]["status"], "ready")

    def test_third_party_and_changed_source_do_not_claim_to_be_ready(self):
        f = self.fixture
        config = f.layout.claude_dir / "claude_desktop_config.json"
        write(config, {"deploymentMode": "3p"})
        with self.assertRaises(urllib.error.HTTPError):
            self.report()
        config.unlink()
        from claude_recent_sync.continuity import choose_scope

        def edit(*args):
            scope = choose_scope(*args)
            f.index(f.target, "new", "user-change", "New", 1)
            return scope

        with patch("claude_recent_sync.continuity.choose_scope", side_effect=edit):
            with self.assertRaises(urllib.error.HTTPError):
                self.report()

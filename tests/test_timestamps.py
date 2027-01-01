from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from claude_recent_sync.cli import SyncError
from claude_recent_sync.transfers import AccountTransfers
from claude_recent_sync.workflow import detailed_plan, run_sync_workflow, timestamp_to_iso
from test_accounts import Fixture, write


class TimestampTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.f = Fixture(Path(temporary.name))
        self.f.index(self.f.target, "main", "new-branch", "Research", 12)
        self.source = self.f.source.session_dir / "local_main.json"
        self.target = self.f.target.session_dir / "local_main.json"

    @staticmethod
    def update(path, **values):
        write(path, json.loads(path.read_text()) | values)

    def plan(self):
        return detailed_plan(self.f.source, self.f.target, delete=False)

    def test_mixed_units_and_iso_preserve_a_newer_target(self):
        for left, right in [
            (1700000000000, 1760000000),
            (1700000000, 1760000000000),
            ("1700000000000", "2025-10-09T08:53:20Z"),
            ("2023-11-15T06:13:20+08:00", "1760000000"),
        ]:
            with self.subTest(source=left, target=right):
                self.update(self.source, lastActivityAt=left)
                self.update(self.target, lastActivityAt=right)
                before = self.target.read_bytes()
                self.assertEqual(self.plan()["counts"]["targetAhead"], 1)
                with self.assertRaisesRegex(SyncError, "更新"):
                    run_sync_workflow(self.f.layout, self.f.source, self.f.target, automatic=True,
                                      delete=False, settle_delay=0)
                self.assertEqual(self.target.read_bytes(), before)
                self.assertFalse(self.f.layout.backup_root.exists())
                self.update(self.source, lastActivityAt=right)
                self.update(self.target, lastActivityAt=left)
                self.assertEqual(self.plan()["counts"]["targetAhead"], 0)

    def test_identical_instants_and_numeric_turns(self):
        self.update(self.source, lastActivityAt="1700000000", completedTurns="12")
        self.update(self.target, lastActivityAt=1700000000000, completedTurns=12)
        row = next(row for row in self.plan()["sessions"] if row["indexName"] == self.source.name)
        self.assertNotIn("lastActivityAt", row["fieldChanges"])
        self.assertNotIn("completedTurns", row["fieldChanges"])
        self.assertFalse(row["targetAhead"])
        self.update(self.target, completedTurns="13")
        self.assertEqual(self.plan()["counts"]["targetAhead"], 1)

    def test_sorting_uses_the_same_units_as_the_display(self):
        self.update(self.source, lastActivityAt=1700000000000)
        self.update(self.target, lastActivityAt=1700000000000)
        self.update(self.target.with_name("local_other.json"), lastActivityAt=1760000000)
        self.assertEqual(self.plan()["sessions"][0]["indexName"], "local_other.json")
        self.assertEqual(timestamp_to_iso("2023-11-15T06:13:20+08:00"), timestamp_to_iso(1700000000))
        for invalid in (True, None, "", "bad-date", "Infinity", "NaN", object()):
            self.assertIsNone(timestamp_to_iso(invalid))

    def test_omitted_entries_still_show_conflicts_in_source_picker(self):
        self.f.index(self.f.source, "other", "source-other", "Research", 1)
        self.update(self.target, completedTurns=20)
        transfers = AccountTransfers(self.f.layout, self.f.home / "state")
        result = transfers.preview("Claude/account-a", "Claude/account-b", selected_indexes=[self.source.name], mode="merge")
        self.assertEqual(result["plan"]["counts"]["targetAhead"], 1)
        self.assertEqual(sum(row["targetAhead"] for row in result["sourceSessions"]), 2)

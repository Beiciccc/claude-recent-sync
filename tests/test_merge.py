from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from claude_recent_sync.accounts import project_key
from claude_recent_sync.bundles import export_bundle, open_bundle
from claude_recent_sync.cli import SyncError, file_sha256
from claude_recent_sync.server import AppContext
from claude_recent_sync.transfers import AccountTransfers
from claude_recent_sync.workflow import run_sync_workflow
from test_accounts import Fixture, write


class MergeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.f = Fixture(Path(temp.name) / "target")
        self.state = self.f.home / "state"
        self.service = AccountTransfers(self.f.layout, self.state)
        self.other = self.f.target.session_dir / "local_other.json"
        self.main = self.f.target.session_dir / "local_main.json"
        self.source = self.f.source.session_dir / self.main.name

    def preview(self, **kwargs):
        return self.service.preview("Claude/account-a", "Claude/account-b", **kwargs)

    def test_retained_cross_project_is_preserved_and_not_counted_as_unchanged(self):
        project = self.f.home / "other"
        self.f.project = project
        self.f.index(self.f.target, "other", "other-work", "Other", 2)
        memory = self.f.layout.projects_dir / project_key(str(project)) / "memory" / "project.md"
        write(memory, "Never overwrite this.")
        original = self.other.read_bytes()
        preview = self.preview(mode="merge")
        self.assertEqual(preview["mode"], "merge")
        counts = preview["plan"]["counts"]
        self.assertEqual((counts["retained"], counts["unchanged"], counts["deleted"]), (1, 0, 0))
        self.assertIn("retained", [row["kind"] for row in preview["plan"]["sessions"]])
        result = self.service.run(preview["planId"], settle_delay=0)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["mode"], "merge")
        self.assertEqual(result["targetCountAfter"], 2)
        self.assertEqual(result["context"]["memoryFileCount"], 2)
        self.assertEqual(self.other.read_bytes(), original)
        self.assertEqual(memory.read_text(), "Never overwrite this.")
        self.assertEqual(file_sha256(self.main), file_sha256(self.source))
        repeated = self.preview(mode="merge")
        self.assertFalse(repeated["plan"]["changed"])
        self.assertIsNone(self.service.run(repeated["planId"], settle_delay=0)["backup"])
        self.assertEqual(self.preview()["plan"]["counts"]["deleted"], 1)

    def test_auto_sync_protects_more_recent_target_work(self):
        self.f.index(self.f.target, "main", "more-recent", "Review this", 24)
        original = self.main.read_bytes()
        preview = self.preview(mode="merge")
        self.assertEqual(preview["plan"]["counts"]["targetAhead"], 1)
        self.assertEqual(preview["plan"]["counts"]["branchChanged"], 1)
        with self.assertRaisesRegex(SyncError, "手动核对"):
            run_sync_workflow(self.f.layout, self.f.source, self.f.target, automatic=True,
                              delete=False, settle_delay=0)
        self.assertEqual(self.main.read_bytes(), original)
        self.assertFalse(self.f.layout.backup_root.exists())
        self.service.run(preview["planId"], settle_delay=0)
        self.assertEqual(self.main.read_bytes(), self.source.read_bytes())

    def test_no_write_on_invalid_retained_record(self):
        self.other.write_text('{"title": "unlinked"}')
        preview = self.preview(mode="merge")
        self.assertTrue(preview["blockers"])
        with self.assertRaisesRegex(SyncError, "要保留"):
            self.service.run(preview["planId"], settle_delay=0)
        self.assertFalse(self.main.exists())
        self.assertFalse(self.f.layout.backup_root.exists())

    def test_change_while_starting_never_redirects_preview(self):
        preview = self.preview(mode="mirror")

        def progress(step, title, state, detail):
            if step == "mirror" and state == "running":
                self.f.index(self.f.target, "new", "new-work", "Someone is typing", 5)

        with self.assertRaisesRegex(SyncError, "已改变"):
            self.service.run(preview["planId"], progress=progress, settle_delay=0)
        self.assertTrue((self.f.target.session_dir / "local_new.json").exists())
        self.assertTrue(self.other.exists())
        self.assertFalse(self.main.exists())

    def test_mode_is_part_of_the_server_plan(self):
        context = AppContext(self.f.layout, port=0, state_dir=self.state)
        query = {"source": ["Claude/account-a"], "target": ["Claude/account-b"]}
        merge = context.state(query | {"mode": ["merge"]})
        mirror = context.state(query)
        self.assertEqual(mirror["mode"], "mirror")
        self.assertEqual(merge["plan"]["counts"]["retained"], 1)
        with self.assertRaises(SyncError):
            context.state(query | {"mode": ["unexpected"]})
        context.transfers.run(merge["planId"], settle_delay=0)
        self.assertTrue(self.other.exists())
        with self.assertRaises(SyncError):
            context.transfers.run(mirror["planId"], settle_delay=0)
        with self.assertRaises(SyncError):
            context.transfers.run(merge["planId"], settle_delay=0)

    def test_package_merge_keeps_indexes_and_still_mirrors_selected_memory(self):
        source = Fixture(self.f.home.parent / "source")
        output = self.state / "sample.crsync"
        password = "test-only-passphrase"
        export_bundle(source.layout, source.source, output, password)
        open_bundle(output, self.state / "imports/snapshot", password)
        extra = self.f.memory / "extra.md"
        write(extra, "Check memory changes.")
        preview = self.service.preview("package:snapshot", "Claude/account-b", mode="merge")
        self.assertEqual(preview["plan"]["counts"]["retained"], 1)
        self.assertEqual(preview["memoryPlan"]["counts"]["deleted"], 1)
        original = self.other.read_bytes()
        result = self.service.run(preview["planId"], settle_delay=0)
        self.assertEqual(result["mode"], "merge")
        self.assertEqual(result["targetCountAfter"], 2)
        self.assertEqual(original, self.other.read_bytes())
        self.assertEqual(json.loads(self.main.read_text())["cliSessionId"], "source-session")
        self.assertFalse(extra.exists())

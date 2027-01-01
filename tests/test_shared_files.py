from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from claude_recent_sync.bundles import export_bundle, open_bundle
from claude_recent_sync.cli import ClaudeLayout, SyncError, doctor_profile, file_sha256
from claude_recent_sync.migration_writes import restore_import
from claude_recent_sync.restore_preview import RestorePreviews
from claude_recent_sync.transfers import AccountTransfers
from claude_recent_sync.workflow import restore_backup_workflow
from test_accounts import Fixture, write


class SharedMigrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = Fixture(self.root / "from")
        self.f = Fixture(self.root / "to")
        self.layout = self.f.layout
        self.state = self.f.home / "state"
        self.service = AccountTransfers(self.layout, self.state)
        self.project = self.f.memory.parent
        self.first = self.f.source.session_dir / "local_main.json"
        self.second = self.f.target.session_dir / "local_main.json"
        self.transcript = self.project / "source-session.jsonl"
        self.first.unlink()
        self.transcript.unlink()
        self.attachment = self.project / "source-session/tool-results/body.txt"
        self.history = self.f.home / ".claude/file-history/source-session/sample@1"
        write(self.source.memory.parent / "source-session/tool-results/body.txt", "context")
        write(self.source.home / ".claude/file-history/source-session/sample@1", "revision")
        self.reviews = RestorePreviews(self.layout)

    def prepare(self):
        output = self.root / "source.crsync"
        password = "test-passphrase"
        export_bundle(self.source.layout, self.source.source, output, password)
        open_bundle(output, self.state / "imports/package", password)
        return self.service.preview("package:package", "Claude/account-b")

    def imported(self):
        return Path(self.service.run(self.prepare()["planId"], settle_delay=0)["backup"])

    def test_do_not_remove_an_import_after_sharing_it_with_another_account(self):
        backup = self.imported()
        share = self.service.preview("Claude/account-b", "Claude/account-a", mode="merge")
        self.service.run(share["planId"], settle_delay=0)
        for action in (lambda: self.reviews.preview(backup.name), lambda: restore_import(backup, self.layout)):
            with self.assertRaisesRegex(SyncError, "其他工作区"):
                action()
        self.assertTrue(doctor_profile(self.layout, self.f.source)["ok"])
        self.assertTrue(self.transcript.exists())
        self.assertTrue(self.attachment.exists())
        self.assertTrue(self.history.exists())

    def test_other_deployment_creating_a_reference_after_preview_prevents_restore(self):
        backup = self.imported()
        view = self.reviews.preview(backup.name)
        grant = self.reviews.consume(backup.name, view["restorePlanId"])
        other = ClaudeLayout(self.layout.claude_dir.with_name("Claude-3p"), self.layout.projects_dir)
        workspace = other.profile_ref("account-b", "team-b")
        workspace.session_dir.mkdir(parents=True)
        shutil.copy2(self.second, workspace.session_dir / "local_user.json")
        with self.assertRaisesRegex(SyncError, "已改变"):
            restore_import(backup, self.layout, review=grant)
        with self.assertRaisesRegex(SyncError, "其他工作区"):
            self.reviews.preview(backup.name)
        self.assertTrue(doctor_profile(other, workspace)["ok"])
        self.assertTrue(self.second.exists())

    def test_explicit_prior_branch_also_protects_an_imported_transcript(self):
        backup = self.imported()
        self.f.index(self.f.source, "user", "separate", "Continued", 2)
        path = self.f.source.session_dir / "local_user.json"
        write(path, json.loads(path.read_text()) | {"priorCliSessionIds": ["source-session"]})
        with self.assertRaisesRegex(SyncError, "其他工作区"):
            restore_import(backup, self.layout)

    def test_missing_transcript_for_an_old_index_blocks_restore_but_not_undo_of_a_saved_file(self):
        backup = self.imported()
        # The snapshot must not assume that unchanged, shared transcripts are still present.
        (self.project / "old-session.jsonl").unlink()
        with self.assertRaisesRegex(SyncError, "关联"):
            self.reviews.preview(backup.name)
        with self.assertRaisesRegex(SyncError, "关联"):
            restore_import(backup, self.layout)
        self.assertTrue(self.second.exists())

    def test_new_target_alias_keeps_imported_history_and_attachments_during_rollback(self):
        view = self.prepare()
        alias = self.f.target.session_dir / "local_extra.json"

        def concurrent_index(step, title, state, detail):
            if (step, state) == ("settle", "running"):
                shutil.copy2(self.second, alias)

        with self.assertRaisesRegex(SyncError, "未能安全回滚"):
            self.service.run(view["planId"], progress=concurrent_index, settle_delay=0)
        self.assertTrue(alias.exists())
        self.assertFalse(self.second.exists())
        self.assertTrue(doctor_profile(self.layout, self.f.target)["ok"])
        self.assertEqual(self.attachment.read_text(), "context")
        self.assertEqual(self.history.read_text(), "revision")

    def test_modified_imported_index_keeps_its_transcript_during_rollback(self):
        view = self.prepare()

        def concurrent_edit(step, title, state, detail):
            if (step, state) == ("settle", "running"):
                write(self.second, json.loads(self.second.read_text()) | {"title": "New local work"})

        with self.assertRaisesRegex(SyncError, "未能安全回滚"):
            self.service.run(view["planId"], progress=concurrent_edit, settle_delay=0)
        self.assertTrue(self.transcript.is_file())
        self.assertTrue(doctor_profile(self.layout, self.f.target)["ok"])
        self.assertEqual(json.loads(self.second.read_text())["title"], "New local work")

    def test_restore_uses_the_saved_conversation_when_it_replaces_a_missing_live_file(self):
        self.f.index(self.f.target, "main", "source-session", "Original", 5)
        original = file_sha256(self.transcript)
        backup = self.imported()
        self.transcript.unlink()
        review = self.reviews.preview(backup.name)
        self.assertEqual(review["contextCounts"]["added"], 1)
        result = restore_import(backup, self.layout, review=self.reviews.consume(backup.name, review["restorePlanId"]))
        self.assertTrue(result["targetHealth"]["ok"])
        self.assertEqual(file_sha256(self.transcript), original)

    def test_losing_a_previously_verified_shared_file_does_not_expand_allowed_gaps(self):
        self.f.index(self.f.source, "main", "source-session", "Main", 5)
        merged = self.service.preview("Claude/account-a", "Claude/account-b", mode="merge")
        backup = Path(self.service.run(merged["planId"], settle_delay=0)["backup"])
        view = self.reviews.preview(backup.name)
        self.assertEqual(view["retainedMissing"], [])
        (self.project / "old-session.jsonl").unlink()
        with self.assertRaisesRegex(SyncError, "已改变"):
            restore_backup_workflow(self.layout, backup.name, review=self.reviews.consume(backup.name, view["restorePlanId"]))
        self.assertTrue(self.second.exists())

    def test_shorter_transcript_replacing_another_workspace_is_identified(self):
        self.f.index(self.f.source, "main", "source-session", "More recent", 60)
        with self.transcript.open("ab") as output:
            output.write(b'{"type":"user","message":"later"}\n' * 12)
        plan = self.prepare()
        self.assertEqual(plan["payloadPlan"]["sharedUpdates"], 1)
        self.assertEqual(plan["payloadPlan"]["shorterUpdates"], 1)
        self.assertEqual(plan["payloadPlan"]["sharedWorkspaces"], [
            {"accountKey": "Claude/account-a", "profileId": "team-a"}])
        row = next(row for row in plan["payloadPlan"]["files"] if row["category"] == "transcript")
        self.assertGreater(row["currentSize"], row["size"])
        self.assertEqual(row["sharedBy"], 1)
        # No operation in another profile can silently add an unreviewed consumer.
        other = self.layout.profile_ref("other", "another")
        other.session_dir.mkdir(parents=True)
        shutil.copy2(self.first, other.session_dir / self.first.name)
        with self.assertRaisesRegex(SyncError, "已改变"):
            self.service.run(plan["planId"], settle_delay=0)
        self.assertEqual(len(self.transcript.read_text().splitlines()), 13)

    def test_duplicate_prior_branch_in_another_project_is_blocked_before_writing(self):
        index = self.source.source.session_dir / "local_main.json"
        write(index, json.loads(index.read_text()) | {"priorCliSessionIds": ["old-session"]})
        self.prepare()
        other = self.f.home / "Another project"
        other.mkdir()
        view = self.service.preview("package:package", "Claude/account-b",
                                    mappings={str(self.source.project): str(other)})
        self.assertIsNone(view["planId"])
        self.assertTrue(view["mappingError"])
        self.assertIn("其他项目", view["blockers"][0])
        self.assertTrue(doctor_profile(self.layout, self.f.target)["ok"])
        self.assertFalse(self.layout.backup_root.exists())

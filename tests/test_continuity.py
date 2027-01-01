from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from claude_recent_sync import cli
from claude_recent_sync.cli import SyncError, index_hashes
from claude_recent_sync.server import AppContext
from claude_recent_sync.workflow import restore_backup_workflow, run_sync_workflow
from test_accounts import Fixture, write


class ContinuityTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.f = Fixture(Path(folder.name))
        self.app = AppContext(self.f.layout, port=0, state_dir=self.f.home / "private")
        self.f.layout.backup_root = self.app.state_dir / "backups"
        self.src, self.dst = self.f.source, self.f.target
        self.original = self.src.session_dir / "local_main.json"
        self.landing = self.dst.session_dir / "local_main.json"
        self.other = self.dst.session_dir / "local_other.json"
        self.marker = self.f.layout.claude_dir / "cowork-enabled-cli-ops.json"
        self.project = self.f.memory.parent
        mock_processes = patch("claude_recent_sync.workflow.target_backend_processes", return_value=[])
        self.processes = mock_processes.start()
        self.addCleanup(mock_processes.stop)

    @staticmethod
    def update(path, **kwargs):
        write(path, json.loads(path.read_text()) | kwargs)

    def auto(self, **kwargs):
        return run_sync_workflow(self.f.layout, self.src, self.dst, automatic=True, delete=False,
                                 settle_delay=0, **kwargs)

    def wait(self, job_id):
        until = time.monotonic() + 8
        while time.monotonic() < until:
            status = self.app.jobs.get(job_id)
            if status["status"] not in ("running", "queued"):
                return status
            time.sleep(.01)
        self.fail("switch job did not finish")

    def start(self):
        return self.wait(self.app.jobs.start_sync(source_value="account-a", target_value="account-b",
                                                   automatic=True, settle_delay=0))

    def test_keeps_newer_entry_on_same_transcript_and_merges_unrelated_sessions(self):
        self.f.index(self.dst, "main", "source-session", "Newer activity", 20)
        self.f.index(self.src, "another", "another-branch", "Feature", 4)
        original = index_hashes(self.dst.session_dir)
        memory = (self.f.memory / "MEMORY.md").read_bytes()
        result = self.auto()
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["counts"]["added"], 1)
        self.assertEqual(result["counts"]["updated"], 0)
        self.assertEqual(result["context"]["keptNewer"], 1)
        self.assertEqual(result["context"]["sourceCovered"], 2)
        self.assertEqual(self.landing.read_bytes(), (Path(result["backup"]) / "target-before-sync/local_main.json").read_bytes())
        self.assertTrue((self.dst.session_dir / "local_another.json").exists())
        self.assertEqual((self.f.memory / "MEMORY.md").read_bytes(), memory)
        restore_backup_workflow(self.f.layout, Path(result["backup"]).name)
        self.assertEqual(original, index_hashes(self.dst.session_dir))

    def test_identical_branch_with_newer_target_only_is_a_read_only_success(self):
        self.f.index(self.dst, "main", "source-session", "Newer", 20)
        original = index_hashes(self.dst.session_dir)
        result = self.auto()
        self.assertEqual(result["status"], "success")
        self.assertTrue(result["semanticSame"])
        self.assertFalse(result["exactSame"])
        self.assertIsNone(result["backup"])
        self.assertEqual(index_hashes(self.dst.session_dir), original)

    def test_descendant_in_either_direction_is_checked_by_explicit_chain(self):
        self.f.index(self.dst, "main", "continued", "More work", 23)
        self.update(self.landing, priorCliSessionIds=["source-session"])
        result = self.auto()
        self.assertEqual(result["context"]["continuedBranches"], 1)
        self.assertEqual(result["context"]["keptNewer"], 1)
        self.assertEqual(json.loads(self.landing.read_text())["cliSessionId"], "continued")
        self.src, self.dst = self.dst, self.src
        result = self.auto()
        self.assertEqual(result["counts"]["branchChanged"], 1)
        self.assertEqual(result["context"]["priorCount"], 1)
        self.assertEqual(result["context"]["priorUnavailable"], 0)
        self.assertEqual(self.original.read_bytes(), self.landing.read_bytes())
        self.assertTrue((self.project / "source-session.jsonl").is_file())

    def test_unrelated_branches_and_cycles_never_overwrite_work(self):
        self.f.index(self.dst, "main", "fork", "Same title", 1)
        before = self.landing.read_bytes()
        self.update(self.original, forkedFromSessionId="fork")
        with self.assertRaisesRegex(SyncError, "手动核对"):
            self.auto()
        self.assertEqual(self.landing.read_bytes(), before)
        self.update(self.original, priorCliSessionIds=["fork"])
        self.update(self.landing, priorCliSessionIds=["source-session"])
        with self.assertRaisesRegex(SyncError, "手动核对"):
            self.auto()

    def test_divergent_entry_does_not_block_independent_conversation(self):
        self.f.index(self.dst, "main", "fork", "A different branch", 34)
        before = self.landing.read_bytes()
        self.f.index(self.src, "new", "unrelated", "Another", 1)
        job = self.start()
        self.assertEqual(job["status"], "warning")
        self.assertEqual(job["result"]["context"]["manualReview"], 1)
        self.assertFalse(job["result"]["semanticSame"])
        self.assertEqual(self.landing.read_bytes(), before)
        self.assertTrue((self.dst.session_dir / "local_new.json").is_file())
        row = self.app.history.list()[0]
        self.assertEqual(row["context"]["sourceCovered"], 1)
        self.assertEqual(row["context"]["manualReview"], 1)
        self.assertNotIn("Another", self.app.history.path.read_text())

    def test_unlinked_source_and_unchanged_target_gap_are_both_reported(self):
        orphan = self.f.index(self.src, "archived", "orphan", "Missing", 2)
        orphan.unlink()
        self.update(self.src.session_dir / "local_archived.json", isArchived=True)
        (self.project / "old-session.jsonl").unlink()
        before = self.other.read_bytes()
        result = self.auto()
        self.assertEqual(result["status"], "warning")
        self.assertEqual(result["context"]["sourceUnavailable"], 1)
        self.assertEqual(result["context"]["retainedMissing"], 1)
        self.assertEqual(result["context"]["sourceCovered"], 1)
        self.assertEqual(self.other.read_bytes(), before)
        self.assertTrue(self.landing.is_file())
        self.assertFalse((self.dst.session_dir / "local_archived.json").exists())
        self.assertIn("未复制", result["warning"])
        self.assertIn("原样保留", result["warning"])

    def test_no_viable_source_or_corrupt_source_never_writes(self):
        path = self.project / "source-session.jsonl"
        path.unlink()
        with self.assertRaises(SyncError):
            self.auto()
        write(path, "incomplete record")
        with self.assertRaises(SyncError):
            self.auto()
        self.assertFalse(self.landing.exists())
        self.assertFalse(self.app.layout.backup_root.exists())

    def test_missing_prior_is_not_reported_as_complete(self):
        self.update(self.original, priorCliSessionIds=["unavailable"])
        result = self.auto()
        self.assertEqual(result["status"], "warning")
        self.assertIn("旧分支", result["warning"])
        self.assertEqual(result["context"]["priorUnavailable"], 1)

    def test_new_target_gap_during_validation_rolls_back(self):
        def intervene(step, label, state, detail):
            if step == "validate" and state == "running":
                (self.project / "old-session.jsonl").unlink()

        before = index_hashes(self.dst.session_dir)
        with self.assertRaisesRegex(SyncError, "转录缺失"):
            self.auto(progress=intervene)
        self.assertEqual(index_hashes(self.dst.session_dir), before)

    def test_advance_during_delay_keeps_new_work_and_never_rewrites(self):
        def keep_working(step, label, state, detail):
            if step == "settle" and state == "running":
                self.update(self.landing, completedTurns=60)
        result = self.auto(progress=keep_working)
        self.assertEqual(result["status"], "warning")
        self.assertEqual(json.loads(self.landing.read_text())["completedTurns"], 60)
        self.assertEqual(result["context"]["sourceCovered"], 1)
        self.assertEqual(len(list(self.app.layout.backup_root.iterdir())), 1)

    def test_losing_a_descendant_link_during_settle_fails_validation(self):
        self.f.index(self.dst, "main", "later", "Later", 35)
        self.update(self.landing, priorCliSessionIds=["source-session"])

        def change(step, label, state, detail):
            if step == "settle" and state == "running":
                self.update(self.landing, priorCliSessionIds=[])
        with self.assertRaisesRegex(SyncError, "对话分支"):
            self.auto(progress=change)

    def test_switch_during_backup_cannot_write_to_the_old_target(self):
        save = cli.create_backup
        def move(*args, **kwargs):
            backup = save(*args, **kwargs)
            write(self.marker, {"ownerAccountId": "new-login"})
            return backup
        before = index_hashes(self.dst.session_dir)
        with patch.object(cli, "create_backup", side_effect=move):
            job = self.start()
        self.assertEqual(job["status"], "failed")
        self.assertIn("已变化", job["error"])
        self.assertEqual(index_hashes(self.dst.session_dir), before)

    def test_watcher_waits_for_desktop_to_create_the_first_workspace(self):
        self.app.settings.update({"autoSync": True})
        watcher = self.app.watcher
        write(self.marker, {"ownerAccountId": self.src.account_id})
        watcher._tick()
        write(self.marker, {"ownerAccountId": "fresh-account"})
        for _ in range(3):
            watcher._tick()
        self.assertIsNone(watcher.pending)
        fresh = self.app.layout.profile_ref("fresh-account", "profile")
        fresh.session_dir.mkdir(parents=True)
        watcher._tick()
        self.assertIsNotNone(watcher.pending)
        job = self.wait(watcher.pending[0])
        self.assertEqual(job["status"], "success", job.get("error"))
        self.assertEqual(index_hashes(fresh.session_dir), index_hashes(self.src.session_dir))

    def test_integrity_checks_include_memory_and_global_instructions_without_copying(self):
        primary = self.f.memory / "MEMORY.md"
        global_guide = self.f.home / ".claude/CLAUDE.md"
        original = {p: (p.stat().st_ino, p.read_bytes()) for p in (primary, global_guide)}
        job = self.start()
        self.assertEqual(job["status"], "success")
        self.assertEqual(job["result"]["context"]["verifiedMemory"], 2)
        self.assertEqual(self.app.history.list()[0]["context"]["sourceMemory"], 2)
        self.assertEqual(original, {p: (p.stat().st_ino, p.read_bytes()) for p in (primary, global_guide)})
        self.assertNotIn("MEMORY.md", self.app.history.path.read_text())

    def test_new_memory_content_survives_delay_with_a_warning(self):
        primary = self.f.memory / "MEMORY.md"

        def intervene(step, label, state, detail):
            if step == "settle" and state == "running":
                write(primary, "Updated by Claude")
        result = self.auto(progress=intervene)
        self.assertEqual(primary.read_text().strip(), "Updated by Claude")
        self.assertEqual(result["status"], "warning")
        self.assertEqual(result["context"]["verifiedMemory"], 1)
        self.assertIn("共享记忆", result["warning"])

    def test_busy_branch_is_held_while_other_entries_move(self):
        self.f.index(self.dst, "main", "running", "Busy", 4)
        self.update(self.original, priorCliSessionIds=["running"])
        self.f.index(self.src, "another", "another-id", "Unaffected", 4)
        self.processes.side_effect = lambda target, ids: [{"resumeId": "running"}] if "running" in ids else []
        result = self.auto()
        self.assertEqual(result["status"], "warning")
        self.assertEqual(result["context"]["manualReview"], 1)
        self.assertEqual(json.loads(self.landing.read_text())["cliSessionId"], "running")
        self.assertTrue((self.dst.session_dir / "local_another.json").exists())

    def test_a_new_switch_after_a_verified_write_is_reconfirmed_not_lost(self):
        watcher = self.app.watcher
        self.app.settings.update({"autoSync": True})
        third = self.app.layout.profile_ref("account-c", "team-c")
        third.session_dir.mkdir(parents=True)
        # Simulate the already verified B stage of A -> B -> C.
        job_id = self.app.jobs.start_task("sync", lambda _: {"status": "success"})
        self.wait(job_id)
        watcher.pending = (job_id, "account-b")
        watcher.auto_revision = self.app.settings.auto_revision
        watcher.settling_login = "account-c"
        write(self.marker, {"ownerAccountId": "account-c"})
        watcher._tick()
        self.assertFalse(watcher.pending)
        self.assertEqual(watcher.baseline, "account-b")
        self.assertEqual(watcher.candidate[0], "account-c")
        with patch("claude_recent_sync.server.run_sync_workflow", return_value={"status": "success"}) as merge:
            watcher._tick()
            self.wait(watcher.pending[0])
            self.assertEqual(merge.call_args.args[1].account_id, "account-b")
            self.assertEqual(merge.call_args.args[2].account_id, "account-c")

    def test_intervening_manual_action_never_chains_a_followup(self):
        watcher = self.app.watcher
        self.app.settings.update({"autoSync": True})
        job_id = self.app.jobs.start_task("sync", lambda _: {"status": "warning", "warning": "old entry"})
        self.wait(job_id)
        self.wait(self.app.jobs.start_task("restore", lambda _: {"status": "success"}))
        watcher.pending = (job_id, "account-b")
        watcher.auto_revision = self.app.settings.auto_revision
        write(self.marker, {"ownerAccountId": "account-a"})
        watcher._tick()
        watcher._tick()
        self.assertFalse(watcher.pending)
        self.assertIsNone(watcher.candidate)
        self.assertIn("后续账号", self.app.settings.get()["lastAutoError"])

    def test_late_workspace_times_out_safely(self):
        self.app.settings.update({"autoSync": True})
        watcher = self.app.watcher
        watcher._tick()
        write(self.marker, {"ownerAccountId": "not-created"})
        watcher._tick()
        watcher.candidate_since -= watcher.WORKSPACE_GRACE + 1
        watcher._tick()
        self.assertEqual(self.wait(watcher.pending[0])["status"], "failed")
        watcher._tick()
        self.assertTrue(self.app.settings.get()["lastAutoError"])
        self.assertFalse((self.app.layout.code_sessions_dir / "not-created").exists())

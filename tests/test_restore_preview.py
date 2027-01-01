from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from claude_recent_sync.cli import ClaudeLayout, SyncError, file_sha256, index_hashes, mirror_sessions
from claude_recent_sync.migration_writes import apply_import, atomic_copy
from claude_recent_sync.restore_preview import RestorePreviews
from claude_recent_sync.server import AppContext, AppHTTPServer
from claude_recent_sync.workflow import detailed_plan, restore_backup_workflow
from test_accounts import Fixture, write


class RestoreFixture(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        for isolation in (patch.dict(os.environ, HOME=str(self.home)),
                          patch("claude_recent_sync.workflow.target_backend_processes", return_value=[])):
            isolation.start()
            self.addCleanup(isolation.stop)
        self.f = Fixture(self.home)
        self.layout = self.f.layout
        self.app = AppContext(self.layout, port=0, state_dir=self.home / "state")
        self.previews = self.app.jobs.restore_previews

    def mirror(self, layout=None, target=None):
        result = mirror_sessions(layout or self.layout, self.f.source, target or self.f.target,
                                 dry_run=False, delete=True, allow_empty_source=False)
        return Path(result["backup"])

    def wait(self, job_id):
        end = time.monotonic() + 5
        while time.monotonic() < end:
            job = self.app.jobs.get(job_id)
            if job["status"] not in {"queued", "running"}:
                return job
            time.sleep(0.005)
        self.fail("Restore did not finish")

    def restore(self, preview):
        return self.wait(self.app.jobs.start_restore(backup_id=preview["backupId"],
                                                     restore_plan_id=preview["restorePlanId"]))

    def make_legacy(self, backup):
        path = backup / "manifest.json"
        data = json.loads(path.read_text())
        del data["indexHashes"], data["kind"], data["target"]["deployment"]
        write(path, data)


class IndexPreviewTests(RestoreFixture):
    def test_preview_is_read_only_and_shows_actual_current_counts(self):
        self.f.index(self.f.target, "edit", "first", "原始标题", 1)
        self.f.index(self.f.source, "edit", "second", "当前标题", 5)
        self.f.index(self.f.target, "same", "same", "No changes", 3)
        self.f.index(self.f.source, "same", "same", "No changes", 3)
        backup = self.mirror()
        self.f.index(self.f.target, "recent", "extra", "Later", 6)
        current = index_hashes(self.f.target.session_dir)
        preview = self.previews.preview(backup.name)
        self.assertEqual(preview["targetCountBefore"], 4)
        self.assertEqual(preview["targetCountAfter"], 3)
        self.assertEqual({k: v for k, v in preview["counts"].items() if v},
                         {"all": 5, "added": 1, "deleted": 2, "updated": 1, "unchanged": 1,
                          "branchChanged": 1, "targetAhead": 1})
        self.assertTrue(preview["changed"])
        self.assertEqual(preview["integrity"], "checksummed")
        self.assertEqual(len(preview["sessions"]), 4)
        edit = next(row for row in preview["sessions"] if row["kind"] == "updated")
        self.assertEqual([edit["title"], edit["currentTitle"]], ["原始标题", "当前标题"])
        self.assertTrue(edit["branchChanged"] and edit["targetAhead"])
        self.assertEqual(preview["contextFileCount"], 0)
        self.assertNotIn(str(self.home), json.dumps(preview))
        self.assertNotIn("Historical path", json.dumps(preview))
        self.assertEqual(index_hashes(self.f.target.session_dir), current)
        self.assertIsNone(self.app.jobs.latest())
        self.assertEqual(self.app.history.list(), [])
        self.assertEqual(list(self.layout.backup_root.iterdir()), [backup])

    def test_empty_backup_is_explicit_and_reversible(self):
        (self.f.target.session_dir / "local_other.json").unlink()
        backup = self.mirror()
        before = index_hashes(self.f.target.session_dir)
        review = self.previews.preview(backup.name)
        self.assertEqual(review["targetCountAfter"], 0)
        self.assertEqual(review["counts"]["deleted"], 1)
        self.assertTrue(review["restorePlanId"])
        restored = self.restore(review)
        self.assertEqual(restored["status"], "success", restored["error"])
        self.assertEqual(index_hashes(self.f.target.session_dir), {})
        identical = self.previews.preview(backup.name)
        self.assertFalse(identical["changed"])
        self.assertIsNone(identical["restorePlanId"])
        undo = self.restore(self.previews.preview(Path(restored["result"]["backup"]).name))
        self.assertEqual(undo["status"], "success")
        self.assertEqual(index_hashes(self.f.target.session_dir), before)

    def test_legacy_backup_is_bound_to_saved_3p_profile_even_after_login_change(self):
        alt = ClaudeLayout(self.layout.claude_dir.with_name("Claude-3p"), self.layout.projects_dir)
        alt.backup_root = self.layout.backup_root
        target = alt.profile_ref("account-b", "team-b")
        self.f.index(target, "third", "third-party", "Other mode", 1)
        ordinary = index_hashes(self.f.target.session_dir)
        expected = index_hashes(target.session_dir)
        backup = self.mirror(alt, target)
        self.make_legacy(backup)
        review = self.previews.preview(backup.name)
        self.assertEqual(review["target"], {"accountKey": "Claude-3p/account-b", "deployment": "Claude-3p",
                                              "profileId": "team-b", "accountId": "account-b"})
        self.assertEqual(review["integrity"], "legacy")
        write(self.layout.claude_dir / "cowork-enabled-cli-ops.json", {"ownerAccountId": "account-a"})
        self.assertEqual(self.restore(review)["status"], "success")
        self.assertEqual(index_hashes(self.f.target.session_dir), ordinary)
        self.assertEqual(index_hashes(target.session_dir), expected)

    def test_legacy_file_and_manifest_versions_are_checked_again(self):
        backup = self.mirror()
        self.make_legacy(backup)
        current = index_hashes(self.f.target.session_dir)
        for path in (backup / "target-before-sync/local_other.json", backup / "manifest.json"):
            with self.subTest(path=path.name):
                review = self.previews.preview(backup.name)
                path.write_text(path.read_text() + " ")
                failed = self.restore(review)
                self.assertEqual(failed["status"], "failed")
                self.assertIn("已改变", failed["error"])
                self.assertEqual(index_hashes(self.f.target.session_dir), current)
                self.assertEqual(list(self.layout.backup_root.iterdir()), [backup])

    def test_damaged_payload_and_missing_transcript_are_rejected_before_confirmation(self):
        backup = self.mirror()
        saved = backup / "target-before-sync/local_other.json"
        original = saved.read_bytes()
        saved.write_bytes(original + b" ")
        with self.assertRaisesRegex(SyncError, "校验"):
            self.previews.preview(backup.name)
        saved.write_bytes(original)
        (self.f.memory.parent / "old-session.jsonl").unlink()
        with self.assertRaisesRegex(SyncError, "关联"):
            self.previews.preview(backup.name)
        self.assertFalse(self.app.history.list())

    def test_manifest_retargeted_to_another_real_workspace_is_rejected(self):
        backup = self.mirror()
        preview = self.previews.preview(backup.name)
        manifest = backup / "manifest.json"
        data = json.loads(manifest.read_text())
        # Both workspaces are populated with the same bytes after a mirror.
        data["target"].update(account_id=self.f.source.account_id, profile_id=self.f.source.profile_id,
                              session_dir=str(self.f.source.session_dir))
        write(manifest, data)
        original = index_hashes(self.f.source.session_dir)
        result = self.restore(preview)
        self.assertEqual(result["status"], "failed")
        self.assertIn("已改变", result["error"])
        self.assertEqual(index_hashes(self.f.source.session_dir), original)
        self.assertEqual(index_hashes(self.f.target.session_dir), original)
        self.assertEqual(list(self.layout.backup_root.iterdir()), [backup])

    def test_a_busy_queue_rejects_the_post_without_consuming_the_plan(self):
        backup = self.mirror()
        preview = self.previews.preview(backup.name)
        finished = threading.Event()
        other = self.app.jobs.start_task("check", lambda _: {"ok": finished.wait(5)})
        try:
            with self.assertRaisesRegex(SyncError, "正在运行"):
                self.restore(preview)
        finally:
            finished.set()
            self.wait(other)
        self.assertEqual(self.restore(preview)["status"], "success")

    def test_edits_after_confirmation_cannot_be_swept_up_in_restore(self):
        backup = self.mirror()
        preview = self.previews.preview(backup.name)
        review = self.previews.consume(backup.name, preview["restorePlanId"])

        def progress(step, _label, state, _detail):
            if step == "mirror" and state == "running":
                self.f.index(self.f.target, "new", "new-session", "Concurrent", 3)

        with self.assertRaisesRegex(SyncError, "已改变"):
            restore_backup_workflow(self.layout, backup.name, review=review, progress=progress)
        self.assertEqual(set(index_hashes(self.f.target.session_dir)), {"local_new.json", "local_main.json"})

    def test_preview_limits_details_and_does_not_persist_titles(self):
        backup = self.mirror()
        for n in range(41):
            self.f.index(self.f.target, str(n), "session-" + str(n), "Demo session", 15)
        review = self.previews.preview(backup.name)
        self.assertEqual(len(review["sessions"]), 30)
        self.assertEqual(review["omittedSessions"], 13)
        self.assertEqual(review["counts"]["deleted"], 42)
        self.assertNotIn("Demo session", repr(self.previews._plans))

    def test_mismatched_expired_and_evicted_previews_never_start_jobs(self):
        backup = self.mirror()
        earlier = self.previews.preview(backup.name)
        with self.assertRaisesRegex(SyncError, "不匹配"):
            self.previews.consume("another", earlier["restorePlanId"])
        with self.assertRaises(SyncError):
            self.restore(earlier)
        with patch.object(self.previews, "LIFETIME", 0):
            expired = self.previews.preview(backup.name)
        with self.assertRaises(SyncError):
            self.restore(expired)
        with patch.object(self.previews, "MAX_PLANS", 1):
            first = self.previews.preview(backup.name)
            self.previews.preview(backup.name)
        with self.assertRaises(SyncError):
            self.restore(first)
        self.assertIsNone(self.app.jobs.latest())

    def test_a_single_token_can_be_redeemed_only_once_across_threads(self):
        backup = self.mirror()
        token = self.previews.preview(backup.name)["restorePlanId"]
        gate = threading.Barrier(12)
        accepted = []

        def redeem():
            gate.wait(timeout=5)
            try:
                accepted.append(self.previews.consume(backup.name, token))
            except SyncError:
                pass

        readers = [threading.Thread(target=redeem) for _ in range(gate.parties)]
        for thread in readers:
            thread.start()
        for thread in readers:
            thread.join(timeout=6)
        self.assertEqual(len(accepted), 1)
        with self.assertRaises(SyncError):
            RestorePreviews(self.layout).consume(backup.name, token)


class ImportPreviewTests(RestoreFixture):
    def setUp(self):
        super().setUp()
        self.memory = self.f.memory / "MEMORY.md"
        self.old = self.f.memory / "old.md"
        self.new = self.f.memory / "new.md"
        self.undo = self.f.memory / "undo.md"
        write(self.old, "removed")
        write(self.undo, "earlier")
        self.original = self.memory.read_text()
        home = self.layout.projects_dir.parent
        stage = self.home / "staging"
        mutations = []
        for target, content in ((self.memory, "new data"), (self.old, None), (self.new, "added"), (self.undo, "latest")):
            rel = target.relative_to(home).as_posix()
            if content is not None:
                write(stage / rel, content)
            mutations.append({"relative": rel, "sha256": file_sha256(stage / rel) if content else None,
                              "beforeSha256": file_sha256(target) if target.is_file() else None})
        self.backup = apply_import(layout=self.layout, source=self.f.source, target=self.f.target,
                                   initial=detailed_plan(self.f.source, self.f.target), stage=stage,
                                   mutations=mutations, incoming=index_hashes(self.f.source.session_dir),
                                   before=index_hashes(self.f.target.session_dir), delete=True,
                                   verify=lambda: None, copy=atomic_copy)
        self.undo.write_text("earlier")  # Already manually restored, should not count as a write.

    def test_preview_and_restore_match_shared_file_changes(self):
        review = self.previews.preview(self.backup.name)
        self.assertEqual(review["contextCounts"], {"added": 1, "updated": 1, "deleted": 1, "unchanged": 1})
        self.assertEqual(review["contextFileCount"], 3)
        self.assertEqual(self.memory.read_text(), "new data")
        result = self.restore(review)
        self.assertEqual(result["status"], "success", result["error"])
        self.assertEqual(self.memory.read_text(), self.original)
        self.assertEqual(self.old.read_text(), "removed")
        self.assertFalse(self.new.exists())
        self.assertEqual(self.undo.read_text(), "earlier")

    def test_changed_current_files_are_not_replaced_even_if_previously_identical(self):
        for path in (self.new, self.old, self.memory, self.undo):
            review = self.previews.preview(self.backup.name)
            write(path, "external modification")
            result = self.restore(review)
            self.assertEqual(result["status"], "failed")
            self.assertIn("已改变", result["error"])
            self.assertEqual(path.read_text(), "external modification")
            self.assertTrue((self.f.target.session_dir / "local_main.json").exists())
            self.assertEqual(list(self.layout.backup_root.iterdir()), [self.backup])

    def test_invalid_shared_payload_never_issues_a_plan(self):
        rel = self.memory.relative_to(self.layout.projects_dir.parent)
        write(self.backup / "context-before" / rel, "damaged")
        with self.assertRaisesRegex(SyncError, "校验"):
            self.previews.preview(self.backup.name)
        self.assertEqual(self.memory.read_text(), "new data")


class RestoreHttpTests(RestoreFixture):
    def setUp(self):
        super().setUp()
        self.backup = self.mirror()
        self.server = AppHTTPServer(("127.0.0.1", 0), self.app, self.home)
        self.worker = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        self.worker.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join()

    def post(self, body=None, *, preview=False, token=True, status=200):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            path = "/api/restore/preview" if preview else "/api/restore"
            headers = {"Content-Type": "application/json"}
            if token:
                headers["X-CSRF-Token"] = self.app.csrf_token
            connection.request("POST", path, body=json.dumps(body), headers=headers)
            with connection.getresponse() as response:
                payload = json.loads(response.read())
                self.assertEqual(response.status, status, payload)
                return payload
        finally:
            connection.close()

    def test_post_requires_csrf_exact_backup_and_one_shot_review(self):
        data = {"backupId": self.backup.name}
        self.post(data, preview=True, token=False, status=403)
        self.post({"backupId": "../other"}, preview=True, status=400)
        self.assertIn("刷新", self.post(data, status=400)["error"])
        self.assertIsNone(self.app.jobs.latest())
        preview = self.post(data, preview=True)
        body = data | {"restorePlanId": preview["restorePlanId"]}
        self.post(body, token=False, status=403)
        response = self.post(body, status=202)
        result = self.wait(response["jobId"])
        self.assertEqual(result["status"], "success", result["error"])
        self.post(body, status=400)
        self.assertTrue((self.f.target.session_dir / "local_other.json").exists())
        self.assertNotIn(preview["restorePlanId"], self.app.history.path.read_text())

    def test_concurrent_addition_invalidates_preview_without_any_target_write(self):
        body = {"backupId": self.backup.name}
        preview = self.post(body, preview=True)
        self.f.index(self.f.target, "recent", "recent", "Just created", 3)
        current = index_hashes(self.f.target.session_dir)
        result = self.post(body | {"restorePlanId": preview["restorePlanId"]}, status=202)
        failed = self.wait(result["jobId"])
        self.assertEqual(failed["status"], "failed")
        self.assertIn("已改变", failed["error"])
        self.assertEqual(index_hashes(self.f.target.session_dir), current)
        self.assertEqual(list(self.layout.backup_root.iterdir()), [self.backup])

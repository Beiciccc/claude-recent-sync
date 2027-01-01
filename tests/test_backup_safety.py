from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from claude_recent_sync.cli import ClaudeLayout, SyncError, index_hashes, mirror_sessions
from claude_recent_sync.workflow import list_backups, resolve_backup, restore_backup_workflow


class BackupSafetyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.layout = ClaudeLayout(self.root / "Claude", self.root / "projects")
        self.layout.backup_root = self.root / "backups"
        self.source = self.layout.profile_ref("alpha", "team")
        self.target = self.layout.profile_ref("beta", "team")
        self.session(self.source, "add", "added")
        self.session(self.source, "edit", "new")
        self.session(self.source, "keep", "same")
        self.session(self.target, "delete", "deleted")
        self.session(self.target, "edit", "old")
        self.session(self.target, "keep", "same")
        self.initial = index_hashes(self.target.session_dir)
        self.other = self.target.session_dir / "other.json"
        self.other.write_text("not a session")
        # Isolate tests from running Claude processes as well as from user data.
        processes = patch("claude_recent_sync.workflow.target_backend_processes", return_value=[])
        self.addCleanup(processes.stop)
        self.processes = processes.start()

    def session(self, ref, name, identifier):
        ref.session_dir.mkdir(exist_ok=True, parents=True)
        path = ref.session_dir / f"local_{name}.json"
        path.write_text(json.dumps({"sessionId": f"local_{name}", "cliSessionId": identifier}))
        transcript = self.layout.projects_dir / "project" / f"{identifier}.jsonl"
        transcript.parent.mkdir(exist_ok=True, parents=True)
        transcript.write_text('{"type":"user","message":{"content":"test"}}\n')
        return path

    def mirror(self, **options):
        defaults = {"dry_run": False, "delete": True, "allow_empty_source": False}
        return mirror_sessions(self.layout, self.source, self.target, **(defaults | options))

    def backup(self):
        return Path(self.mirror()["backup"])

    def assert_initial(self):
        self.assertEqual(index_hashes(self.target.session_dir), self.initial)
        self.assertEqual(self.other.read_text(), "not a session")
        self.assertFalse(list(self.target.session_dir.glob(".recent-sync-*")))

    def test_same_second_backups_are_distinct_and_undo_is_restorable(self):
        with patch("claude_recent_sync.cli.utc_stamp", return_value="20260101T000000Z"):
            backup = self.backup()
            current = index_hashes(self.target.session_dir)
            self.session(self.target, "another", "another")
            second = self.backup()
            self.assertNotEqual(backup, second)
            self.assertEqual(index_hashes(backup / "target-before-sync"), self.initial)
            self.assertEqual(backup.stat().st_mode & 0o077, 0)
            _, manifest = resolve_backup(self.layout, backup.name)
            self.assertEqual(manifest["indexHashes"], self.initial)
            self.assertEqual(manifest["target"]["deployment"], "Claude")
            self.assertEqual(list_backups(self.layout)[0]["integrity"], "checksummed")
            undo = restore_backup_workflow(self.layout, backup.name)
            self.assert_initial()
            restore_backup_workflow(self.layout, Path(undo["backup"]).name)
            self.assertEqual(index_hashes(self.target.session_dir), current)

    def test_no_delete_and_unchanged_files(self):
        path = self.target.session_dir / "local_keep.json"
        inode = path.stat().st_ino
        result = self.mirror(delete=False)
        self.assertEqual(result["targetCountAfter"], 4)
        self.assertFalse(result["overallSame"])
        self.assertEqual(index_hashes(self.target.session_dir), self.initial | index_hashes(self.source.session_dir))
        self.assertEqual(path.stat().st_ino, inode)
        self.assertEqual(self.other.read_text(), "not a session")

    def test_preview_hashes_bind_source_and_target_before_backups(self):
        for key in ("expected_source", "expected_target"):
            with self.subTest(key=key), self.assertRaisesRegex(SyncError, "已改变"):
                self.mirror(**{key: {}})
        self.assertFalse(self.layout.backup_root.exists())
        self.assert_initial()

    def test_broken_backup_copy_never_replaces_indexes_or_publishes_manifest(self):
        with patch("claude_recent_sync.cli.shutil.copy2", side_effect=lambda _, dest: dest.write_bytes(b"bad")):
            with self.assertRaisesRegex(SyncError, "校验"):
                self.mirror()
        self.assert_initial()
        self.assertEqual(list(self.layout.backup_root.iterdir()), [])

    def test_interrupted_delete_undoes_prior_add_and_replacement(self):
        replace = os.replace

        def fail_delete(src, dest):
            if src == self.target.session_dir / "local_delete.json":
                raise OSError("simulated full disk")
            return replace(src, dest)

        with patch("claude_recent_sync.cli.os.replace", side_effect=fail_delete):
            with self.assertRaisesRegex(OSError, "simulated"):
                self.mirror()
        self.assert_initial()

    def test_post_write_failure_restores_all_changes_without_removing_concurrent_addition(self):
        def fail_verification():
            self.session(self.target, "other", "created-later")
            raise SyncError("simulated final validation failure")

        with self.assertRaisesRegex(SyncError, "simulated"):
            self.mirror(verify_target=fail_verification)
        extra = self.target.session_dir / "local_other.json"
        self.assertEqual(json.loads(extra.read_text())["cliSessionId"], "created-later")
        extra.unlink()
        self.assert_initial()

    def test_rollback_never_clobbers_an_external_edit(self):
        def external_edit():
            self.session(self.target, "edit", "external")
            raise SyncError("simulated failure")

        with self.assertRaisesRegex(SyncError, "未能安全回滚"):
            self.mirror(verify_target=external_edit)
        self.assertEqual(json.loads((self.target.session_dir / "local_edit.json").read_text())["cliSessionId"], "external")
        self.assertTrue((self.target.session_dir / "local_delete.json").is_file())
        self.assertFalse((self.target.session_dir / "local_add.json").exists())
        self.assertEqual(len(list_backups(self.layout)), 1)

    def test_backup_missing_or_extra_index_fails_before_process_checks(self):
        backup = self.backup()
        current = index_hashes(self.target.session_dir)
        files = backup / "target-before-sync"
        (files / "local_delete.json").unlink()
        for extra in (False, True):
            if extra:
                (files / "local_unexpected.json").write_text((files / "local_edit.json").read_text())
            row = list_backups(self.layout)[0]
            self.assertEqual(row["integrity"], "invalid")
            self.assertTrue(row["restoreError"])
            with self.assertRaises(SyncError):
                restore_backup_workflow(self.layout, backup.name)
        self.processes.assert_not_called()
        self.assertEqual(index_hashes(self.target.session_dir), current)

    def test_valid_json_with_changed_bytes_fails_full_verification(self):
        backup = self.backup()
        current = index_hashes(self.target.session_dir)
        path = backup / "target-before-sync/local_edit.json"
        path.write_text(path.read_text() + " ")
        with self.assertRaisesRegex(SyncError, "校验"):
            restore_backup_workflow(self.layout, backup.name)
        self.processes.assert_not_called()
        self.assertEqual(index_hashes(self.target.session_dir), current)

    def test_empty_backup_can_restore_but_missing_backup_cannot_erase_sessions(self):
        self.target = self.layout.profile_ref("empty", "team")
        backup = self.backup()
        files = backup / "target-before-sync"
        files.rmdir()
        with self.assertRaises(SyncError):
            restore_backup_workflow(self.layout, backup.name)
        self.assertEqual(index_hashes(self.target.session_dir), index_hashes(self.source.session_dir))
        files.mkdir()
        restore_backup_workflow(self.layout, backup.name)
        self.assertEqual(index_hashes(self.target.session_dir), {})

    def test_legacy_backup_uses_saved_path_to_restore_only_third_party_profile(self):
        ordinary = self.layout
        alternate = ClaudeLayout(ordinary.claude_dir.with_name("Claude-3p"), ordinary.projects_dir)
        alternate.backup_root = ordinary.backup_root
        self.layout = alternate
        original = self.target
        self.target = alternate.profile_ref("beta", "team")
        self.session(self.target, "third", "third-party")
        expected = index_hashes(self.target.session_dir)
        backup = self.backup()
        path = backup / "manifest.json"
        data = json.loads(path.read_text())
        del data["indexHashes"], data["kind"], data["target"]["deployment"]
        path.write_text(json.dumps(data))
        row = list_backups(ordinary)[0]
        self.assertEqual(row["integrity"], "legacy")
        self.assertIsNone(row["restoreError"])
        self.assertEqual(row["target"]["accountKey"], "Claude-3p/beta")
        result = restore_backup_workflow(ordinary, backup.name)
        self.assertEqual(result["target"]["deployment"], "Claude-3p")
        self.assertEqual(index_hashes(self.target.session_dir), expected)
        self.assertEqual(index_hashes(original.session_dir), self.initial)

    def test_missing_hashes_in_new_format_cannot_downgrade_to_legacy(self):
        backup = self.backup()
        path = backup / "manifest.json"
        data = json.loads(path.read_text())
        del data["indexHashes"]
        path.write_text(json.dumps(data))
        with self.assertRaises(SyncError):
            restore_backup_workflow(self.layout, backup.name)
        self.processes.assert_not_called()

    def test_restore_rejects_untrusted_id_or_mismatched_target(self):
        backup = self.backup()
        current = index_hashes(self.target.session_dir)
        for backup_id in ("../backups/" + backup.name, str(backup), "", "."):
            with self.assertRaises(SyncError):
                resolve_backup(self.layout, backup_id)
        path = backup / "manifest.json"
        data = json.loads(path.read_text())
        for changes in ({"profile_id": "../other"}, {"session_dir": str(self.source.session_dir)},
                        {"deployment": "Claude-3p"}, {"account_id": "/outside"}):
            path.write_text(json.dumps(data | {"target": data["target"] | changes}))
            with self.assertRaises(SyncError):
                restore_backup_workflow(self.layout, backup.name)
        self.processes.assert_not_called()
        self.assertEqual(index_hashes(self.target.session_dir), current)

    def test_restore_rejects_symlinked_backup_directory_index_and_manifest(self):
        backup = self.backup()
        alias = self.layout.backup_root / "alias"
        alias.symlink_to(backup, target_is_directory=True)
        with self.assertRaises(SyncError):
            resolve_backup(self.layout, alias.name)
        for name in ("target-before-sync/local_edit.json", "target-before-sync", "manifest.json"):
            path = backup / name
            other = self.root / "relocated"
            path.rename(other)
            path.symlink_to(other)
            with self.assertRaises(SyncError):
                restore_backup_workflow(self.layout, backup.name)
            path.unlink()
            other.rename(path)
        self.processes.assert_not_called()

    def test_mirror_rejects_symlinked_profiles_and_dangling_indexes(self):
        alternate = self.layout.profile_ref("elsewhere", "team")
        alternate.session_dir.parent.mkdir(parents=True)
        alternate.session_dir.symlink_to(self.target.session_dir)
        with self.assertRaises(SyncError):
            mirror_sessions(self.layout, self.source, alternate, dry_run=False, delete=True, allow_empty_source=False)
        dangling = self.target.session_dir / "local_add.json"
        dangling.symlink_to(self.root / "outside")
        with self.assertRaises(SyncError):
            self.mirror()
        self.assertTrue(dangling.is_symlink())
        self.assertFalse((self.root / "outside").exists())
        dangling.unlink()
        self.assert_initial()

    def test_restore_rolls_back_if_final_transcript_validation_fails(self):
        backup = self.backup()
        current = index_hashes(self.target.session_dir)
        with patch("claude_recent_sync.workflow.doctor_profile", side_effect=[{"ok": True}, {"ok": False}]):
            with self.assertRaises(SyncError):
                restore_backup_workflow(self.layout, backup.name)
        self.assertEqual(index_hashes(self.target.session_dir), current)

    def test_missing_source_is_not_an_intentionally_empty_source(self):
        self.source = self.layout.profile_ref("absent", "org")
        with self.assertRaises(SyncError):
            self.mirror(allow_empty_source=True)
        self.assert_initial()

    def test_disappearing_empty_snapshot_cannot_erase_sessions(self):
        self.source = self.layout.profile_ref("empty", "org")
        self.source.session_dir.mkdir(parents=True)
        from claude_recent_sync.cli import create_backup

        def remove_source(*args, **kwargs):
            directory = create_backup(*args, **kwargs)
            self.source.session_dir.rmdir()
            return directory

        with patch("claude_recent_sync.cli.create_backup", side_effect=remove_source):
            with self.assertRaisesRegex(SyncError, "已改变"):
                self.mirror(allow_empty_source=True)
        self.assert_initial()

    def test_history_limit_returns_latest_backup_even_for_same_second(self):
        backup = self.backup()
        older = backup.with_name("z-last-by-name")
        backup.rename(older)
        os.utime(older, (1, 1))
        newest = self.backup()
        self.assertEqual([row["id"] for row in list_backups(self.layout, 1)], [newest.name])
        self.assertEqual(list_backups(self.layout, 0), [])

    def test_ambiguous_legacy_deployment_cannot_default_to_primary(self):
        backup = self.backup()
        path = backup / "manifest.json"
        data = json.loads(path.read_text())
        del data["indexHashes"], data["kind"], data["target"]["deployment"], data["target"]["session_dir"]
        path.write_text(json.dumps(data))
        alternate = ClaudeLayout(self.layout.claude_dir.with_name("Claude-3p"), self.layout.projects_dir)
        self.session(alternate.profile_ref("beta", "team"), "third", "third-party")
        with self.assertRaises(SyncError):
            restore_backup_workflow(self.layout, backup.name)
        self.processes.assert_not_called()

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from claude_recent_sync.cli import ClaudeLayout, SyncError, file_sha256, index_hashes
from claude_recent_sync.migration_writes import apply_import, atomic_copy, checked_destination, restore_import
from claude_recent_sync.workflow import detailed_plan, list_backups
from test_accounts import Fixture, write


def digest(path):
    return file_sha256(path) if path.is_file() else None


class MigrationWritesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.f = Fixture(self.root / "mac")
        self.layout = self.f.layout
        self.source, self.target = self.f.source, self.f.target
        self.f.index(self.target, "edit", "old-branch", "Old", 1)
        self.f.index(self.source, "edit", "new-branch", "New", 2)
        for ref in (self.target, self.source):
            self.f.index(ref, "same", "unchanged", "Same", 1)
        self.home = self.layout.projects_dir.parent
        self.stage = self.root / "stage"
        self.memory = self.f.memory / "MEMORY.md"
        self.obsolete = self.f.memory / "obsolete.md"
        self.new = self.f.memory / "added.md"
        self.transcript = self.f.memory.parent / "source-session.jsonl"
        self.main = self.target.session_dir / "local_main.json"
        self.old = self.target.session_dir / "local_other.json"
        self.sidecar = self.target.session_dir / "outside-scope.json"
        write(self.sidecar, "unrelated data")
        write(self.obsolete, "old memory")
        self.mutations = []
        for path, new in (
            (self.memory, "new memory"), (self.new, "a new note"), (self.obsolete, None),
            (self.home / "CLAUDE.md", "new global"),
            (self.home / "file-history/source-session/code@v1", "file history"),
            (self.transcript, '{"type":"user","message":"synthetic"}\n'),
        ):
            relative = path.relative_to(self.home).as_posix()
            if new is not None:
                write(self.stage / relative, new)
            self.mutations.append({"relative": relative, "beforeSha256": digest(path),
                                   "sha256": digest(self.stage / relative)})
        self.incoming = index_hashes(self.source.session_dir)
        self.before = index_hashes(self.target.session_dir)
        self.original = self.snapshot()
        processes = patch("claude_recent_sync.workflow.target_backend_processes", return_value=[])
        self.addCleanup(processes.stop)
        self.processes = processes.start()

    def snapshot(self):
        return (index_hashes(self.target.session_dir),
                {row["relative"]: digest(self.home / row["relative"]) for row in self.mutations})

    def apply(self, *, delete=True, **overrides):
        args = dict(layout=self.layout, source=self.source, target=self.target,
                    initial=detailed_plan(self.source, self.target, delete=delete),
                    stage=self.stage, mutations=self.mutations, incoming=self.incoming,
                    before=self.before, delete=delete, verify=lambda: None, copy=atomic_copy)
        return apply_import(**(args | overrides))

    def assert_original(self):
        self.assertEqual(self.snapshot(), self.original)
        self.assertEqual(index_hashes(self.source.session_dir), self.incoming)
        self.assertEqual(self.sidecar.read_text(), "unrelated data")
        self.assertFalse(list(self.root.rglob(".crsync-*")))

    def test_mirror_restore_and_redo_create_reversible_backups(self):
        unchanged = self.target.session_dir / "local_same.json"
        inode = unchanged.stat().st_ino
        verify = Mock()
        backup = self.apply(verify=verify)
        verify.assert_called_once_with()
        self.assertEqual(unchanged.stat().st_ino, inode)
        self.assertEqual(self.snapshot(), (self.incoming, {r["relative"]: r["sha256"] for r in self.mutations}))
        self.assertEqual(index_hashes(backup / "target-before-sync"), self.before)
        self.assertEqual(list_backups(self.layout)[0]["integrity"], "checksummed")
        self.assertEqual(backup.stat().st_mode & 0o077, 0)
        # A user-initiated restore captures even edits made after a successful import.
        self.memory.write_text("after import")
        self.f.index(self.target, "extra", "later", "New work", 1)
        after_import = self.snapshot()
        reverse = restore_import(backup, self.layout)
        self.assert_original()
        redo = restore_import(Path(reverse["backup"]), self.layout)
        self.assertEqual(self.snapshot(), after_import)
        self.assertEqual(redo["target"]["accountKey"], "Claude/account-b")
        self.assertEqual(len(list_backups(self.layout)), 3)

    def test_merge_leaves_unmatched_indexes_out_of_write_set(self):
        copied = Mock(wraps=atomic_copy)
        backup = self.apply(delete=False, copy=copied)
        self.assertEqual(index_hashes(self.target.session_dir), self.before | self.incoming)
        self.assertNotIn(self.old, [call.args[1] for call in copied.call_args_list])
        self.assertIn(self.main, [call.args[1] for call in copied.call_args_list])
        self.assertFalse(self.obsolete.exists())
        restore_import(backup, self.layout)
        self.assert_original()

    def test_stale_target_index_or_context_or_changed_payload_prevents_all_writes(self):
        copied = Mock(wraps=atomic_copy)
        for args in ({"before": {}}, {"incoming": {}}, {"incoming": self.before}):
            with self.subTest(args=args), self.assertRaises(SyncError):
                self.apply(copy=copied, **args)
        self.memory.write_text("newer memory")
        with self.assertRaisesRegex(SyncError, "已改变"):
            self.apply(copy=copied)
        self.assertEqual(self.memory.read_text(), "newer memory")
        self.memory.write_text(f"Project: {self.f.project}\nA useful remembered fact.\n")
        (self.stage / self.mutations[-1]["relative"]).write_text("staged file changed")
        with self.assertRaisesRegex(SyncError, "已改变"):
            self.apply(copy=copied)
        copied.assert_not_called()
        self.assertEqual(list_backups(self.layout), [])
        self.assert_original()

    def test_idle_check_includes_modified_transcript_and_never_terminates_processes(self):
        self.processes.return_value = [{"pid": 42}]
        with patch("os.kill") as kill, self.assertRaisesRegex(SyncError, "会话在运行"):
            self.apply()
        kill.assert_not_called()
        self.assertIn("source-session", self.processes.call_args.args[1])
        self.assertEqual(list_backups(self.layout), [])
        self.assert_original()

    def test_index_failure_after_publish_rolls_back_all_written_bytes(self):
        def copy_then_fail(source, target):
            atomic_copy(source, target)
            if target == self.main:
                raise OSError("simulated interruption")

        with self.assertRaisesRegex(OSError, "interruption"):
            self.apply(copy=copy_then_fail)
        self.assert_original()
        self.assertEqual(len(list_backups(self.layout)), 1)

    def test_verify_failure_after_deletes_restores_everything(self):
        def verify():
            self.assertFalse(self.obsolete.exists())
            self.assertFalse(self.old.exists())
            self.assertTrue(self.main.exists())
            raise SyncError("checks failed")

        with self.assertRaisesRegex(SyncError, "checks failed"):
            self.apply(verify=verify)
        self.assert_original()

    def test_concurrent_edits_and_unrelated_additions_survive_delayed_check(self):
        def edit():
            self.memory.write_text("another program")
            self.main.write_text("active index")
            self.f.index(self.target, "external", "external", "Another session", 1)

        with self.assertRaisesRegex(SyncError, "未能安全回滚"):
            self.apply(verify=edit)
        self.assertEqual(self.memory.read_text(), "another program")
        self.assertEqual(self.main.read_text(), "active index")
        self.assertTrue((self.target.session_dir / "local_external.json").is_file())
        self.assertEqual(file_sha256(self.old), self.before[self.old.name])
        self.assertEqual(self.obsolete.read_text(), "old memory")
        self.assertFalse(self.new.exists())

    def test_change_to_pending_file_stops_commit_without_overwriting_external_edit(self):
        def concurrent_edit(source, target):
            atomic_copy(source, target)
            if target == self.memory:
                self.obsolete.write_text("do not delete")

        with self.assertRaisesRegex(SyncError, "已改变"):
            self.apply(copy=concurrent_edit)
        self.assertEqual(self.obsolete.read_text(), "do not delete")
        self.assertEqual(file_sha256(self.memory), self.mutations[0]["beforeSha256"])
        self.assertFalse(self.new.exists())

    def test_restore_failure_rolls_back_context_and_indexes(self):
        backup = self.apply()
        current = self.snapshot()

        def failed_restore(source, target):
            if target == self.old:
                raise OSError("restore interrupted")
            atomic_copy(source, target)

        with patch("claude_recent_sync.migration_writes.atomic_copy", side_effect=failed_restore):
            with self.assertRaisesRegex(OSError, "interrupted"):
                restore_import(backup, self.layout)
        self.assertEqual(self.snapshot(), current)
        self.assertEqual(len(list_backups(self.layout)), 2)

    def test_invalid_snapshot_files_prevent_restore_and_reverse_snapshot(self):
        backup = self.apply()
        current = self.snapshot()
        for path in (backup / "context-before" / self.mutations[0]["relative"],
                     backup / "target-before-sync" / self.old.name):
            original = path.read_bytes()
            path.write_bytes(original + b" ")
            with self.assertRaisesRegex(SyncError, "校验"):
                restore_import(backup, self.layout)
            self.assertEqual(self.snapshot(), current)
            self.assertEqual(len(list_backups(self.layout)), 1)
            path.write_bytes(original)

    def test_legacy_import_backup_restores_only_its_own_deployment(self):
        ordinary_target = self.target
        ordinary = self.layout
        self.layout = ClaudeLayout(ordinary.claude_dir.with_name("Claude-3p"), ordinary.projects_dir)
        self.layout.backup_root = ordinary.backup_root
        self.target = self.layout.profile_ref("account-b", "team-b")
        self.f.index(self.target, "third", "third", "third-party", 9)
        self.before = index_hashes(self.target.session_dir)
        backup = self.apply()
        path = backup / "manifest.json"
        data = json.loads(path.read_text())
        del data["appliedIndexHashes"], data["target"]["deployment"]
        for row in data["mutations"]:
            if not row["existed"]:
                del row["beforeSha256"]
        write(path, data)
        restore = restore_import(backup, ordinary)
        self.assertEqual(restore["target"]["deployment"], "Claude-3p")
        self.assertEqual(index_hashes(self.target.session_dir), self.before)
        self.assertEqual(index_hashes(ordinary_target.session_dir), self.original[0])

    def test_scope_and_symlink_checks_apply_to_snapshots_as_well_as_incoming_data(self):
        for relative in ("../x", "/tmp/x", "rules//x", "rules/../x", "rules/./x", ".", "", "x\\bad"):
            with self.subTest(relative=relative), self.assertRaises(SyncError):
                checked_destination(self.home, relative)
        (self.home / "rules").symlink_to(self.root / "outside")
        with self.assertRaises(SyncError):
            checked_destination(self.home, "rules/a.md")
        backup = self.apply()
        current = self.snapshot()
        manifest = backup / "manifest.json"
        data = json.loads(manifest.read_text())
        for relative in ("settings.json", ".credentials.json", "rules/a.md", "backups/other/manifest.json"):
            data["mutations"][0]["relative"] = relative
            write(manifest, data)
            with self.assertRaises(SyncError):
                restore_import(backup, self.layout)
            self.assertEqual(self.snapshot(), current)

    def test_duplicate_context_paths_and_invalid_hashes_are_rejected_before_backup(self):
        item = self.mutations[0]
        alias = item["relative"].replace("MEMORY.md", "memory.md")
        for row in (item, item | {"relative": alias}, item | {"sha256": "invalid"},
                    item | {"relative": "settings.json"}):
            with self.assertRaises(SyncError):
                self.apply(mutations=self.mutations + [row])
        self.assertEqual(list_backups(self.layout), [])
        self.assert_original()

    def test_compatibility_rollback_without_persistent_safety_copy_requires_matching_bytes(self):
        backup = self.apply()
        original = self.memory.read_text()
        self.memory.write_text("new edits")
        with self.assertRaisesRegex(SyncError, "不能自动回滚"):
            restore_import(backup, self.layout, create_safety_backup=False)
        self.assertEqual(self.memory.read_text(), "new edits")
        self.memory.write_text(original)
        result = restore_import(backup, self.layout, create_safety_backup=False)
        self.assertIsNone(result["backup"])
        self.assertEqual(len(list_backups(self.layout)), 1)
        self.assert_original()

    def test_atomic_copy_preserves_a_destination_edited_while_copying(self):
        from shutil import copy2

        def concurrent_copy(source, temporary):
            copy2(source, temporary)
            self.memory.write_text("saved in another app")

        with patch("claude_recent_sync.migration_writes.shutil.copy2", side_effect=concurrent_copy):
            with self.assertRaisesRegex(SyncError, "已改变"):
                atomic_copy(self.stage / self.mutations[0]["relative"], self.memory)
        self.assertEqual(self.memory.read_text(), "saved in another app")
        self.assertFalse(list(self.root.rglob(".crsync-*")))

    def test_damaged_snapshot_copy_is_never_published(self):
        with patch("claude_recent_sync.migration_writes.shutil.copy2", side_effect=lambda _, dst: dst.write_bytes(b"bad")):
            with self.assertRaises(SyncError):
                self.apply()
        self.assert_original()
        self.assertEqual(list(self.layout.backup_root.iterdir()), [])

    def test_newly_active_branch_blocks_writes_after_slow_backup(self):
        self.processes.side_effect = [[], [{"pid": 7}]]
        with self.assertRaisesRegex(SyncError, "会话在运行"):
            self.apply()
        self.assert_original()

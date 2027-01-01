from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_accounts import Fixture, write
from claude_recent_sync import bundles
from claude_recent_sync.accounts import project_key
from claude_recent_sync.cli import SyncError, file_sha256
from claude_recent_sync.transfers import AccountTransfers, restore_import


PASSWORD = "fixture-only-passphrase"


class BundleIntegrityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.fixture = Fixture(self.root / "source")
        self.bundle = self.root / "exports/account.crsync"
        self.destination = self.root / "state/imports/snapshot"

    def export(self, **kwargs):
        return bundles.export_bundle(self.fixture.layout, self.fixture.source, self.bundle, PASSWORD, **kwargs)

    def round_trip(self, **kwargs):
        self.export(**kwargs)
        return bundles.open_bundle(self.bundle, self.destination, PASSWORD)

    def test_interrupt_during_export_does_not_publish_a_partial_file(self):
        def interrupted(archive, path, password):
            path.write_bytes(b"incomplete")
            self.assertFalse(self.bundle.exists())
            raise KeyboardInterrupt

        with patch.object(bundles, "encrypt", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
            self.export()
        self.assertEqual(list(self.bundle.parent.iterdir()), [])

    def test_import_is_invisible_until_verified_and_is_cleaned_on_interrupt(self):
        self.export()
        service = AccountTransfers(self.fixture.layout, self.root / "state")

        def interrupt(*args):
            self.assertFalse(self.destination.exists())
            self.assertEqual(service.packages(), {})
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            bundles.open_bundle(self.bundle, self.destination, PASSWORD, progress=interrupt)
        self.assertEqual(list(self.destination.parent.iterdir()), [])
        bundles.open_bundle(self.bundle, self.destination, PASSWORD)
        self.assertEqual(list(service.packages()), ["package:snapshot"])
        self.assertEqual(self.destination.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.destination / "manifest.json").stat().st_mode & 0o777, 0o600)

    def test_existing_package_and_import_are_never_replaced(self):
        self.export()
        original = self.bundle.read_bytes()
        self.destination.mkdir(parents=True)
        marker = self.destination / "keep"
        marker.write_text("existing snapshot")
        with self.assertRaises(SyncError):
            self.export()
        with self.assertRaises(SyncError):
            bundles.open_bundle(self.bundle, self.destination, PASSWORD)
        self.assertEqual(self.bundle.read_bytes(), original)
        self.assertEqual(marker.read_text(), "existing snapshot")

    def test_replaced_file_with_original_size_and_mtime_stops_export(self):
        source = self.fixture.memory / "MEMORY.md"

        def replace_after_scan(key, label, status, detail):
            if (key, status) == ("scan", "completed"):
                previous = source.stat()
                new = source.with_suffix(".tmp")
                new.write_bytes(b"x" * previous.st_size)
                os.utime(new, ns=(previous.st_atime_ns, previous.st_mtime_ns))
                new.replace(source)

        with self.assertRaisesRegex(SyncError, "打包期间改变"):
            self.export(progress=replace_after_scan)
        self.assertEqual(list(self.bundle.parent.iterdir()), [])

    def test_export_rejects_packages_exceeding_import_limits(self):
        for limit in ("MAX_MEMBERS", "MAX_MANIFEST_BYTES", "MAX_BYTES"):
            with self.subTest(limit=limit), patch.object(bundles, limit, 2), self.assertRaises(SyncError):
                self.export()
            self.assertFalse(self.bundle.exists())

    def test_new_context_files_during_packaging_invalidate_the_snapshot(self):
        f = self.fixture
        for added in (f.memory / "nested/extra.md", f.memory.parent / "source-session/results/attachment",
                      f.home / ".claude/file-history/source-session/version", f.home / ".claude/rules/new.md"):
            def append_after_scan(key, label, status, detail, path=added):
                if (key, status) == ("scan", "completed"):
                    write(path, "a new file")

            with self.subTest(file=added.name), self.assertRaisesRegex(SyncError, "打包期间改变"):
                self.export(progress=append_after_scan)
            self.assertEqual(list(self.bundle.parent.iterdir()), [])

    def test_unselected_new_files_do_not_prevent_export(self):
        def append_after_scan(key, label, status, detail):
            if (key, status) == ("scan", "completed"):
                write(self.fixture.memory / ".DS_Store", "finder")
                write(self.fixture.memory.parent / "old-session/extra.md", "another session")
                write(self.fixture.home / ".claude/rules/private.md", "not selected")

        data = self.round_trip(progress=append_after_scan, include_global=False)
        self.assertEqual(data["context"]["memoryFileCount"], 1)
        self.assertFalse(any(row["path"].endswith((".DS_Store", "extra.md", "private.md")) for row in data["files"]))

    def test_linked_project_memory_cannot_silently_become_an_empty_mirror(self):
        memory = self.fixture.memory
        link = memory / "linked.md"
        link.symlink_to(memory / "MEMORY.md")
        with self.assertRaisesRegex(SyncError, "项目记忆含有链接"):
            self.export()
        link.unlink()
        original = memory.rename(self.root / "linked-directory")
        memory.symlink_to(original, target_is_directory=True)
        with self.assertRaisesRegex(SyncError, "项目记忆含有链接"):
            self.export()
        self.assertTrue((original / "MEMORY.md").is_file())
        self.assertFalse(self.bundle.exists())

    def test_temporary_space_is_checked_before_starting_large_writes(self):
        low_space = SimpleNamespace(free=64 * 1024 ** 2)
        with patch.object(bundles.shutil, "disk_usage", return_value=low_space), patch.object(bundles, "encrypt") as run:
            with self.assertRaisesRegex(SyncError, "空间不足"):
                self.export()
            run.assert_not_called()
        self.assertEqual(list(self.bundle.parent.iterdir()), [])
        self.export()
        with patch.object(bundles.shutil, "disk_usage", return_value=low_space), patch.object(bundles, "decrypt") as run:
            with self.assertRaisesRegex(SyncError, "空间不足"):
                bundles.open_bundle(self.bundle, self.destination, PASSWORD)
            run.assert_not_called()
        self.assertEqual(list(self.destination.parent.iterdir()), [])

    def test_hardlinked_binary_artifacts_round_trip_as_independent_files(self):
        source = self.fixture.memory / "one.bin"
        contents = bytes(range(256)) * 5000
        source.write_bytes(contents)
        os.link(source, self.fixture.memory / "two.bin")
        self.export()
        bundles.open_bundle(self.bundle, self.destination, PASSWORD)
        first, second = sorted(self.destination.rglob("*.bin"))
        self.assertEqual(first.read_bytes(), contents)
        self.assertEqual(second.read_bytes(), contents)
        self.assertFalse(first.samefile(second))

    def test_titles_and_cloud_ids_do_not_pull_in_unrelated_local_sessions(self):
        index = self.fixture.source.session_dir / "local_main.json"
        write(index, dict(json.loads(index.read_text()), title="old-session", bridgeSessionIds=["old-session"]))
        data = self.round_trip()
        self.assertEqual(data["context"]["transcriptFileCount"], 1)
        self.assertFalse(list(self.destination.rglob("old-session.jsonl")))

    def test_origin_and_worktree_memory_keep_distinct_project_paths(self):
        f = self.fixture
        worktree = f.project / ".worktrees/topic"
        index = f.source.session_dir / "local_main.json"
        write(index, dict(json.loads(index.read_text()), cwd=str(worktree)))
        note = f.layout.projects_dir / project_key(str(worktree)) / "memory/note.md"
        write(note, "Separate memory")
        data = self.round_trip(include_global=False)
        self.assertEqual({row["key"]: row["cwd"] for row in data["roots"]}, {
            project_key(str(path)): str(path) for path in (f.project, worktree)})
        self.assertEqual(data["context"]["memoryFileCount"], 2)
        self.assertEqual(data["context"]["memoryBytes"], note.stat().st_size + (f.memory / "MEMORY.md").stat().st_size)
        self.assertFalse(data["context"]["globalMemoryPresent"])

    def test_cross_home_merge_and_restore_preserve_history_and_raw_message_bodies(self):
        source = self.fixture
        target = Fixture(self.root / "目标 用户")
        checkpoint = "file-history/source-session/old.md"
        attachment = "source-session/artifacts/record.json"
        body = ('{"cwd":"' + str(source.project) + '"}\r\n').encode()
        write(source.home / ".claude" / checkpoint, body.decode())
        write(source.memory.parent / attachment, body.decode())
        note = "项目 记忆.md"
        write(source.memory / note, f"项目资料 {source.project}\r\n")
        message = json.dumps({"content": "保留上下文 🧭", "cwd": str(source.project)}, ensure_ascii=False).encode()
        raw = b'\xef\xbb\xbf{"cwd":' + json.dumps(str(source.project)).encode() + b', "message":' + message + b'}\r\n'
        (source.memory.parent / "source-session.jsonl").write_bytes(raw)
        original = {path: file_sha256(path) for home in (source.home, target.home)
                    for path in home.rglob("*") if path.is_file()}

        self.round_trip()
        service = AccountTransfers(target.layout, self.root / "state")
        preview = service.preview("package:snapshot", "Claude/account-b", mode="merge")
        self.assertFalse(preview["blockers"])
        result = service.run(preview["planId"], settle_delay=0)
        received = (target.memory.parent / "source-session.jsonl").read_bytes()
        self.assertEqual(json.loads(received)["cwd"], str(target.project))
        self.assertTrue(received.endswith(b', "message":' + message + b'}\r\n'))
        self.assertEqual((target.memory / note).read_bytes(), f"项目资料 {target.project}\r\n".encode())
        self.assertEqual((target.home / ".claude" / checkpoint).read_bytes(), body)
        self.assertEqual((target.memory.parent / attachment).read_bytes(), body)

        restore_import(Path(result["backup"]), target.layout)
        for path in (target.memory / note, target.memory.parent / attachment, target.home / ".claude" / checkpoint):
            self.assertFalse(path.exists())
        self.assertEqual({path: file_sha256(path) for path in original}, original)

    def test_linked_branch_uses_its_own_project_and_cycles_terminate(self):
        f = self.fixture
        other = f.home / "Older project"
        write(f.memory.parent / "source-session.jsonl", {"parentSessionId": "prior", "cwd": str(f.project)})
        write(f.layout.projects_dir / project_key(str(other)) / "prior.jsonl",
              {"parentSessionId": "source-session", "cwd": str(other)})
        data = self.round_trip()
        self.assertEqual(data["context"]["transcriptFileCount"], 2)
        self.assertEqual({row["cwd"] for row in data["roots"]}, {str(f.project), str(other)})

    def test_unreadable_primary_conversation_is_rejected_on_export_and_import(self):
        data = self.round_trip()
        record = next(row for row in data["files"] if row["path"].endswith("source-session.jsonl"))
        for path in (self.fixture.memory.parent / "source-session.jsonl", self.destination / record["path"]):
            path.write_bytes(b'{"type":"user"}\n{"type":')
        self.bundle.unlink()
        with self.assertRaises(SyncError):
            self.export()
        # A legacy package can have a correct digest for a truncated JSONL file.
        transcript = self.destination / record["path"]
        record.update(sha256=file_sha256(transcript), size=transcript.stat().st_size)
        write(self.destination / "manifest.json", data)
        with self.assertRaisesRegex(SyncError, "转录内容无效"):
            bundles.validate_bundle(self.destination)

    def test_only_conversation_files_can_satisfy_an_index(self):
        data = self.round_trip()
        data.pop("accountEmail", None)
        data.pop("includeGlobal", None)
        record = next(row for row in data["files"] if row["path"].endswith("source-session.jsonl"))
        source = self.destination / record["path"]
        for directory in ("memory", "tool-results", "legacy"):
            with self.subTest(directory=directory):
                moved = source.parent / directory / source.name
                moved.parent.mkdir(exist_ok=True)
                source.rename(moved)
                record["path"] = moved.relative_to(self.destination).as_posix()
                write(self.destination / "manifest.json", data)
                if directory == "legacy":
                    self.assertEqual(bundles.validate_bundle(self.destination), data)
                else:
                    with self.assertRaises(SyncError):
                        bundles.validate_bundle(self.destination)
                moved.rename(source)

    def test_manifest_is_checked_without_touching_the_payload(self):
        data = self.round_trip()
        records = data["files"]
        for changes in ({"indexCount": True}, {"roots": []}, {"includeGlobal": False},
                        {"files": records + [records[0]]}, {"files": [dict(records[0], size=False)]},
                        {"files": [dict(records[0], sha256="incomplete")]},
                        {"roots": [dict(data["roots"][0], cwd="/bad/../path")]}):
            with self.subTest(field=next(iter(changes))), self.assertRaises(SyncError):
                bundles.validate_manifest(data | changes)
        data["roots"].append({"key": "-unrelated", "cwd": "/unrelated"})
        write(self.destination / "manifest.json", data)
        with self.assertRaisesRegex(SyncError, "未关联的项目"):
            bundles.validate_bundle(self.destination)

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from test_accounts import Fixture, write
from claude_recent_sync import storage
from claude_recent_sync.bundles import MAGIC, export_bundle, open_bundle
from claude_recent_sync.cli import SyncError
from claude_recent_sync.storage import package_inventory, remove_package


TOKEN = "a1" * 16
FILENAME = TOKEN + ".crsync"
EMPTY = {"items": [], "totalBytes": 0}


class StorageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "state"
        self.upload = self.state / "uploads" / FILENAME
        self.export = self.state / "exports" / FILENAME
        self.imported = self.state / "imports" / TOKEN
        self.manifest = self.imported / "manifest.json"

    def make_import(self):
        records = []
        for name, text in [
            ("indexes/local_example.json", '{"cliSessionId":"s","cwd":"/project"}'),
            ("projects/-project/s.jsonl", '{"type":"user","message":"private"}\n'),
            ("projects/-project/memory/MEMORY.md", "private notes"),
        ]:
            write(self.imported / name, text)
            payload = text.encode()
            records.append({"path": name, "sha256": hashlib.sha256(payload).hexdigest(), "size": len(payload)})
        write(self.manifest, {"format": 1, "accountId": "a", "profileId": "p", "deployment": "Claude",
                              "files": records, "indexCount": 1})

    def assert_rejected(self, kind="import"):
        self.assertEqual(package_inventory(self.state), EMPTY)
        with self.assertRaises(SyncError):
            remove_package(self.state, kind + ":" + TOKEN)

    def test_real_round_trip_is_private_and_removes_only_selected_copy(self):
        fixture = Fixture(self.root / "source")
        password = "a-synthetic-passphrase"
        export_bundle(fixture.layout, fixture.source, self.export, password, account_email="test@example.com")
        open_bundle(self.export, self.imported, password)
        write(self.upload, "invalid file from unsuccessful upload")
        external = self.root / "user-download.crsync"
        external.write_bytes(self.export.read_bytes())
        write(self.state / "backups" / TOKEN / "manifest.json", "keep this")
        write(self.state / "settings.json", {"autoSync": False})
        os.utime(self.export, (1000, 1000))
        os.utime(self.upload, (2000, 2000))
        os.utime(self.imported, (3000, 3000))

        summary = package_inventory(self.state)
        items = summary["items"]
        self.assertEqual([row["kind"] for row in items], ["import", "upload", "export"])
        self.assertEqual([datetime.fromisoformat(row["modifiedAt"]).timestamp() for row in items], [3000, 2000, 1000])
        expected = sum(p.stat().st_size for p in self.imported.rglob("*") if p.is_file())
        self.assertEqual(summary["totalBytes"], expected + self.export.stat().st_size + self.upload.stat().st_size)
        self.assertEqual(items[0]["size"], expected)
        self.assertEqual(items[0]["email"], "test@example.com")
        self.assertEqual(items[0]["sessionCount"], 1)
        self.assertEqual(items[0]["accountKey"], "package:" + TOKEN)
        for secret in (password, str(self.root), "old-cloud-bridge", "Historical path", "remembered fact"):
            self.assertNotIn(secret, json.dumps(summary))

        removed = remove_package(self.state, items[0]["id"])
        self.assertEqual(removed, {"id": "import:" + TOKEN, "kind": "import", "removed": True,
                                   "accountKey": "package:" + TOKEN, "size": expected})
        self.assertFalse(self.imported.exists())
        self.assertTrue(self.export.exists())
        self.assertTrue(self.upload.exists())
        self.assertEqual(remove_package(self.state, "upload:" + TOKEN)["kind"], "upload")
        self.assertFalse(self.upload.exists())
        self.assertEqual(self.export.read_bytes(), external.read_bytes())
        self.assertEqual(remove_package(self.state, "export:" + TOKEN)["size"], external.stat().st_size)
        self.assertFalse(self.export.exists())
        self.assertEqual(package_inventory(self.state), EMPTY)
        self.assertTrue((fixture.memory / "MEMORY.md").is_file())
        self.assertTrue((fixture.source.session_dir / "local_main.json").is_file())
        self.assertEqual((self.state / "backups" / TOKEN / "manifest.json").read_text(), "keep this")
        self.assertTrue((self.state / "settings.json").is_file())
        with self.assertRaises(SyncError):
            remove_package(self.state, "export:" + TOKEN)

    def test_never_creates_directories_or_accepts_paths(self):
        self.assert_rejected()
        self.assertFalse(self.state.exists())
        write(self.upload, "keep me")
        for item_id in (None, 12, {}, [], "", "imports:" + TOKEN, "backups:" + TOKEN, "package:" + TOKEN,
                        "upload:" + TOKEN.upper(), "upload:" + FILENAME, "upload:" + TOKEN + "\n",
                        "upload:" + TOKEN + "/..", "upload:../" + TOKEN, "upload:" + TOKEN + "\x00",
                        "upload:" + TOKEN[:-1], "export:" + TOKEN * 2, str(self.upload)):
            with self.subTest(item_id=item_id), self.assertRaises(SyncError):
                remove_package(self.state, item_id)
        self.assertEqual(self.upload.read_text(), "keep me")

    def test_other_names_extensions_temporary_files_and_foreign_exports_are_ignored(self):
        for name in (TOKEN + ".part", FILENAME + ".tmp", FILENAME + ".copy", TOKEN, "download.crsync"):
            write(self.upload.parent / name, "not managed")
        write(self.export, "a plaintext personal file")
        write(self.state / "previews" / TOKEN / "indexes/local_a.json", "not a migration package")
        self.assert_rejected("export")
        self.assertEqual(self.export.read_text(), "a plaintext personal file")
        self.assertEqual(len(list(self.upload.parent.iterdir())), 5)

    def test_literal_names_even_on_case_insensitive_volumes(self):
        for path in (self.state / "Uploads" / FILENAME, self.upload.with_name(FILENAME.upper())):
            with self.subTest(path=path):
                write(path, "personal file outside the inventory")
                self.assert_rejected("upload")
                self.assertTrue(path.is_file())
                path.unlink()
                path.parent.rmdir()

    def test_links_and_special_files_are_never_followed_or_removed(self):
        personal = self.root / "personal"
        write(personal / FILENAME, "keep this")
        self.state.symlink_to(personal, target_is_directory=True)
        self.assert_rejected("upload")
        self.state.unlink()
        self.state.mkdir()
        self.upload.parent.symlink_to(personal, target_is_directory=True)
        self.assert_rejected("upload")
        self.upload.parent.unlink()
        self.upload.parent.mkdir()
        self.upload.symlink_to(personal / FILENAME)
        self.assert_rejected("upload")
        self.assertTrue(self.upload.is_symlink())
        self.upload.unlink()
        os.link(personal / FILENAME, self.upload)
        self.assert_rejected("upload")
        self.upload.unlink()
        os.mkfifo(self.upload)
        self.assert_rejected("upload")
        self.assertTrue(self.upload.is_fifo())
        self.assertEqual((personal / FILENAME).read_text(), "keep this")

    def test_import_symlinks_and_unlisted_contents_block_the_whole_removal(self):
        self.make_import()
        self.assertEqual(len(package_inventory(self.state)["items"]), 1)
        personal = self.imported / "projects/-project/notes.md"
        write(personal, "keep me")
        self.assert_rejected()
        self.assertEqual(personal.read_text(), "keep me")
        personal.unlink()
        personal.mkdir()
        self.assert_rejected()
        personal.rmdir()
        for path in (self.imported, self.manifest, self.imported / "projects",
                     self.imported / "indexes/local_example.json"):
            with self.subTest(path=path):
                original = path.rename(self.root / "outside")
                path.symlink_to(original, target_is_directory=original.is_dir())
                self.assert_rejected()
                self.assertTrue(original.exists())
                self.assertTrue(path.is_symlink())
                path.unlink()
                original.rename(path)
        self.assertEqual(len(package_inventory(self.state)["items"]), 1)

    def test_corrupt_or_unrecognized_import_is_not_recursively_deleted(self):
        self.make_import()
        original = json.loads(self.manifest.read_bytes())
        entry = original["files"][0]
        for bad in ("invalid json", [], {}, {"format": 1}, original | {"indexCount": 99},
                    original | {"files": [entry, entry]}, original | {"files": [entry | {"path": "../secret"}]},
                    original | {"files": [None]}, original | {"files": [entry | {"size": -1}]}):
            with self.subTest(bad=bad):
                write(self.manifest, bad)
                self.assert_rejected()
                self.assertTrue(self.manifest.is_file())
                self.assertTrue((self.imported / "indexes/local_example.json").is_file())

    def test_modified_payload_prevents_partial_removal(self):
        self.make_import()
        note = self.imported / "projects/-project/memory/MEMORY.md"
        # A same-size edit is deliberately invisible to the inexpensive inventory.
        note.write_bytes(b"x" * note.stat().st_size)
        self.assertEqual(len(package_inventory(self.state)["items"]), 1)
        with self.assertRaises(SyncError):
            remove_package(self.state, "import:" + TOKEN)
        self.assertTrue((self.imported / "indexes/local_example.json").is_file())
        self.assertTrue((self.imported / "projects/-project/s.jsonl").is_file())
        self.assertTrue(note.exists())

    def test_replacing_a_checked_subdirectory_does_not_redirect_the_removal(self):
        self.make_import()
        other = self.root / "other"
        write(other / "local_example.json", "must stay")
        remove_tree = storage._remove_tree

        def replace_then_remove(folder, entries):
            path = self.imported / "indexes"
            path.rename(self.root / "moved")
            path.symlink_to(other, target_is_directory=True)
            remove_tree(folder, entries)

        with patch.object(storage, "_remove_tree", side_effect=replace_then_remove), self.assertRaises(SyncError):
            remove_package(self.state, "import:" + TOKEN)
        self.assertEqual((other / "local_example.json").read_text(), "must stay")

    def test_an_unrecognized_item_never_hides_healthy_copies(self):
        write(self.manifest, "not json")
        self.export.parent.mkdir()
        self.export.write_bytes(MAGIC + b"synthetic")
        write(self.upload, "unopened")
        self.assertCountEqual([row["kind"] for row in package_inventory(self.state)["items"]], ["upload", "export"])
        self.assertTrue(self.manifest.exists())

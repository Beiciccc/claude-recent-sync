from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from claude_recent_sync import accounts, cli
from claude_recent_sync.cli import SyncError, index_metadata
from claude_recent_sync.transfers import AccountTransfers
from test_accounts import Fixture, write


class PreviewCacheTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.f = Fixture(Path(tmp.name))
        self.path = self.f.source.session_dir / "local_main.json"
        self.service = AccountTransfers(self.f.layout, self.f.home / "state")

    def preview(self):
        return self.service.preview("Claude/account-a", "Claude/account-b", include_global=False)

    def test_reuse_is_limited_to_display_fields_and_returns_detached_data(self):
        write(self.path, json.loads(self.path.read_text()) | {
            "message": {"content": "never cache me"}, "provider": {"secret": "extra"},
            "priorCliSessionIds": ["keep-this-in-export-only"],
        })
        with patch.object(cli, "read_session_index", wraps=cli.read_session_index) as read:
            result = index_metadata(self.path)
            self.assertNotIn("message", result)
            self.assertNotIn("provider", result)
            self.assertNotIn("priorCliSessionIds", result)
            result["title"] = "wrong"
            self.assertEqual(index_metadata(self.path)["title"], "Research")
            self.assertEqual(read.call_count, 1)
            self.assertEqual(read(self.path)["priorCliSessionIds"], ["keep-this-in-export-only"])

    def test_preview_decodes_each_index_once_without_weakening_write_checks(self):
        with patch.object(cli, "read_session_index", wraps=cli.read_session_index) as read:
            first = self.preview()
            self.preview()
            self.assertEqual(read.call_count, 2)
            stamp = self.path.stat()
            data = json.loads(self.path.read_text())
            data["title"] = "Reworked"
            write(self.path, data)
            self.assertEqual(self.path.stat().st_size, stamp.st_size)
            os.utime(self.path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            with self.assertRaisesRegex(SyncError, "已改变"):
                self.service.run(first["planId"], settle_delay=0)
            self.assertEqual(index_metadata(self.path)["title"], "Reworked")
            self.assertEqual(read.call_count, 3)
            self.assertFalse(self.f.layout.backup_root.exists())

    def test_mutating_an_index_during_the_read_rejects_the_preview(self):
        read = cli.read_session_index

        def race(path):
            result = read(path)
            path.write_text('{"cliSessionId":"late-change"}')
            return result

        with patch.object(cli, "read_session_index", side_effect=race):
            with self.assertRaisesRegex(SyncError, "已改变"):
                index_metadata(self.path)
        self.assertEqual(index_metadata(self.path)["cliSessionId"], "late-change")

    def test_replacing_memory_invalidates_both_the_cache_and_review(self):
        memory = self.f.memory / "MEMORY.md"
        with patch.object(accounts, "file_sha256", wraps=accounts.file_sha256) as read:
            preview = self.preview()
            self.preview()
            self.assertEqual(read.call_count, 1)
            previous = memory.stat()
            swap = memory.with_suffix(".partial")
            swap.write_bytes(b"z" * previous.st_size)
            os.utime(swap, ns=(previous.st_atime_ns, previous.st_mtime_ns))
            swap.replace(memory)
            with self.assertRaisesRegex(SyncError, "已改变"):
                self.service.run(preview["planId"], settle_delay=0)
            self.assertEqual(read.call_count, 2)
            self.assertFalse(self.f.layout.backup_root.exists())

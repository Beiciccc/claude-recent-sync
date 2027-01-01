from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from claude_recent_sync import cli, migration_writes
from test_accounts import write


class ConcurrentFileTests(unittest.TestCase):
    def test_replacement_between_read_and_return_never_validates_the_new_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "local_other.json"
            replacement = path.with_suffix(".new")
            for module in (cli, migration_writes):
                write(path, '{"title":"old"}')
                digest = cli.file_sha256(path)

                def replace_after_read(original):
                    observed = read(original)
                    write(replacement, '{"title":"new"}')
                    replacement.replace(original)
                    return observed

                read = cli.file_sha256
                with self.subTest(module=module.__name__), patch.object(module, "file_sha256", side_effect=replace_after_read):
                    with self.assertRaisesRegex(cli.SyncError, "改变"):
                        if module is cli:
                            cli._check_index(path, digest)
                        else:
                            migration_writes._digest(path)
                self.assertEqual(path.read_text(), '{"title":"new"}')

    def test_publish_and_remove_reject_newer_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "journal.jsonl"
            source = Path(tmp) / "incoming"
            write(destination, "before")
            write(source, "import")
            _, version = migration_writes._verified_version(destination)
            write(destination, "external")
            with self.assertRaisesRegex(cli.SyncError, "改变"):
                migration_writes._publish(source, destination, cli.file_sha256(source), target_stamp=version)
            with self.assertRaisesRegex(cli.SyncError, "改变"):
                migration_writes._remove(destination, version)
            self.assertEqual(destination.read_text(), "external")

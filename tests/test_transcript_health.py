from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from claude_recent_sync import cli
from claude_recent_sync.cli import inspect_transcript


class TranscriptTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "history.jsonl"

    def test_legacy_records_unicode_blank_lines_and_no_final_newline(self):
        data = '\ufeff{"oldSchema":1}\r\n\n{"type":"user","text":"你好"}'.encode()
        self.path.write_bytes(data)
        result = inspect_transcript(self.path)
        self.assertIsNone(result.reason)
        self.assertEqual(result.sha256, hashlib.sha256(data).hexdigest())

    def test_invalid_content_reports_first_location_without_text(self):
        for data, reason, line in (
            (b"", "empty", None),
            (b" \r\n\n", "empty", None),
            (b'{"ok":1}\n\n{"private":', "invalid_json", 3),
            (b'{"private":"\xff"}\n', "invalid_json", 1),
            (b'{"private":NaN}\n', "invalid_json", 1),
            (b'{"ok":1}\n[]\n{"private":1}\n', "invalid_record", 2),
            (b"{}\n", "invalid_record", 1),
        ):
            with self.subTest(reason=reason, line=line):
                self.path.write_bytes(data)
                result = inspect_transcript(self.path)
                self.assertEqual((result.reason, result.line), (reason, line))
                self.assertNotIn("private", repr(result))
                self.assertEqual(result.sha256, hashlib.sha256(data).hexdigest())

    def test_decoder_is_bounded_by_line_not_whole_file(self):
        with patch.object(cli, "MAX_TRANSCRIPT_LINE_BYTES", 64):
            self.path.write_bytes(b'{"ok":1}\n' * 200)
            self.assertIsNone(inspect_transcript(self.path).reason)
            self.path.write_bytes(b'{"ok":1}\n' + b'{"long":"' + b'x' * 100 + b'"}\n')
            result = inspect_transcript(self.path)
            self.assertEqual((result.reason, result.line), ("record_too_large", 2))

    def test_same_size_edit_with_restored_mtime_invalidates_cache(self):
        self.path.write_bytes(b'{"a":1}\n')
        original = self.path.stat()
        with patch.object(cli, "_JSON_DECODER", wraps=cli._JSON_DECODER) as decoder:
            first = inspect_transcript(self.path)
            self.assertEqual(first, inspect_transcript(self.path))
            self.assertEqual(decoder.decode.call_count, 1)
            self.path.write_bytes(b'{"a":2}\n')
            os.utime(self.path, ns=(original.st_atime_ns, original.st_mtime_ns))
            self.assertNotEqual(first.sha256, inspect_transcript(self.path).sha256)
            self.assertEqual(decoder.decode.call_count, 2)

    def test_replaced_during_validation_is_not_accepted(self):
        self.path.write_bytes(b'{"a":1}\n')

        def replace_record(text):
            temporary = self.path.with_suffix(".tmp")
            temporary.write_bytes(b'{"a":2}\n')
            temporary.replace(self.path)
            return json.loads(text)

        with patch.object(cli._JSON_DECODER, "decode", side_effect=replace_record):
            self.assertEqual(inspect_transcript(self.path).reason, "changed")
        self.assertIsNone(inspect_transcript(self.path).reason)

    def test_missing_symlink_and_non_regular_files_are_never_read(self):
        self.assertEqual(inspect_transcript(self.path).reason, "unreadable")
        self.assertEqual(inspect_transcript(self.path.parent).reason, "unreadable")
        self.path.symlink_to(self.path.parent)
        self.assertEqual(inspect_transcript(self.path).reason, "unreadable")

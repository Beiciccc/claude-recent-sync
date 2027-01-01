from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from claude_recent_sync import bundles
from claude_recent_sync.cli import SyncError


class BundleMappingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.mapping = bundles.PathMapping("/Users/old", "/Users/new", {
            "/Users/old/Work": "/Volumes/Moved Work/",
            "/Volumes/Moved Work": "/never-again",
        })

    def mapped(self, raw, suffix=".jsonl", **options):
        source = self.root / ("source" + suffix)
        target = self.root / "target"
        source.write_bytes(raw)
        bundles.materialize_file(source, target, self.mapping, **options)
        return target.read_bytes()

    def test_record_changes_only_runtime_strings_preserving_message_bytes(self):
        # Preserve escaped paths, number spelling, UTF-8, BOM, CRLF and the missing
        # final newline. The same cwd inside the message must survive verbatim.
        message = '{"cwd":"/Users/old/Work", "content" : ["历史路径 🧭",1.2300,"\\/Users\\/old"]}'.encode()
        start = b'\xef\xbb\xbf { "message" : ' + message + b', "cwd" : '
        end = b', "toolUseResult":' + message + b" }\r\n\n"
        raw = start + b'"\\/Users\\/old\\/Work"' + end + b'{"cwd":"/Users/old","originCwd":"/Users/old/Work"}'
        expected = start + b'"/Volumes/Moved Work"' + end + b'{"cwd":"/Users/new","originCwd":"/Volumes/Moved Work"}'
        self.assertEqual(self.mapped(raw), expected)

    def test_metadata_mapping_retains_message_and_prompt_subtrees(self):
        raw = (b'{"/Users/old/A":{"path":"/Users/old/B"}, "message" : {"cwd":"/Users/old"},'
               b'"prompt":"/Users/old/Work"}\n')
        expected = raw.replace(b"/Users/old/A", b"/Users/new/A").replace(b"/Users/old/B", b"/Users/new/B")
        self.assertEqual(self.mapped(raw, metadata_only=True), expected)
        self.assertEqual(self.mapped(raw), raw)

    def test_unicode_metadata_keys_and_paths_keep_original_message_spans(self):
        self.mapping.rules["/Users/old/旧项目"] = "/Volumes/工作区"
        for escape in (False, True):
            message = {"content": "保留文字 🧭 /Users/old/旧项目"}
            data = {"message": message, "/Users/old/旧项目": "工作记录", "cwd": "/Users/old/旧项目/子目录"}
            raw = json.dumps(data, ensure_ascii=escape).encode()
            result = self.mapped(raw, metadata_only=True)
            self.assertIn(json.dumps(message, ensure_ascii=escape).encode(), result)
            self.assertEqual(json.loads(result), {"message": message, "/Volumes/工作区": "工作记录",
                                                   "cwd": "/Volumes/工作区/子目录"})

    def test_index_maps_nested_runtime_metadata_without_rewriting_user_fields(self):
        data = {"cwd": "/Users/old/Work", "originCwd": "/Users/old", "title": "/Users/old/Work",
                "firstPrompt": "/Users/old", "message": {"cwd": "/Users/old/Work"},
                "details": {"transcriptPath": "/Users/old/Work/conversation.jsonl"},
                "bridgeSessionIds": ["old"], "remoteMcpServersConfig": ["other"]}
        raw = b"\xef\xbb\xbf" + json.dumps(data).encode()
        mapped = json.loads(self.mapped(raw, ".json", index=True))
        self.assertEqual(mapped, data | {"cwd": "/Volumes/Moved Work", "originCwd": "/Users/new",
                                        "details": {"transcriptPath": "/Volumes/Moved Work/conversation.jsonl"},
                                        "bridgeSessionIds": [], "remoteMcpServersConfig": []})

    def test_complete_prefixes_and_non_cascading_overrides(self):
        path = self.mapping.path
        self.assertEqual(path("/Users/old/Work"), "/Volumes/Moved Work")
        self.assertEqual(path("/Users/old/Work Notes/a"), "/Users/new/Work Notes/a")
        self.assertEqual(path("/Users/old archive/x"), "/Users/old archive/x")
        self.assertEqual(path("/archive/Users/old/Work"), "/archive/Users/old/Work")
        self.assertEqual(path("/Users/old/Work/" + "x" * 10000), "/Volumes/Moved Work/" + "x" * 10000)
        for invalid in ({"relative": "/Users/new"}, {"/old": "//"}, {"/old": "/a/../b"}, {"/old": None}):
            with self.assertRaises(SyncError):
                bundles.PathMapping("/Users/old", "/Users/new", invalid)

    def test_markdown_links_and_late_added_project_rules(self):
        raw = b"See [notes](/Users/old/Work)\r\nfile:///Users/old/Work/file\r\n/archive/Users/old/Work"
        self.assertEqual(self.mapped(raw, ".md"), raw.replace(b"/Users/old/Work", b"/Volumes/Moved Work", 2))
        self.mapping.rules["/Users/old/.claude/projects/-old"] = "/Users/new/.claude/projects/-new"
        self.assertEqual(self.mapped(b"/Users/old/.claude/projects/-old/memory", ".md"),
                         b"/Users/new/.claude/projects/-new/memory")

    def test_binary_and_unrecognized_records_are_copied_verbatim(self):
        for raw, suffix in [(b"/Users/old/path\nbinary\x00data", ".md"), (b"/Users/old/a\xff", ".md"),
                            (b"invalid /Users/old\xff", ".json"), (b"abc\x00/Users/old", ".bin"),
                            (b'{"cwd":"/Users/old","binary":"\xff"}', ".jsonl"),
                            (b'{"cwd":"/Users/old",\n{"cwd":"/Users/old"}garbage', ".jsonl")]:
            with self.subTest(suffix=suffix):
                self.assertEqual(self.mapped(raw, suffix), raw)
        with self.assertRaises(SyncError):
            self.mapped(b"invalid index", ".json", index=True)

    def test_source_and_unrelated_destinations_survive_invalid_file_links(self):
        source = self.root / "sample.md"
        source.write_bytes(b"/Users/old/Work")
        other = self.root / "other"
        other.write_text("unchanged")
        linked = self.root / "linked"
        linked.symlink_to(other)
        for start, target in ((source, source), (source, linked), (linked, source)):
            with self.assertRaises(SyncError):
                bundles.materialize_file(start, target, self.mapping)
        self.assertEqual(source.read_bytes(), b"/Users/old/Work")
        self.assertEqual(other.read_text(), "unchanged")

    def test_oversized_auxiliary_rows_are_streamed_and_mapping_resumes(self):
        large = b'{"cwd":"/Users/old", "data":"' + b"a" * (2 * 1024 ** 2) + b'"}\n'
        with patch.object(bundles, "MAX_TRANSCRIPT_LINE_BYTES", 128):
            self.assertEqual(self.mapped(large + b'{"cwd":"/Users/old"}'), large + b'{"cwd":"/Users/new"}')
        with patch.object(bundles, "MAX_INDEX_BYTES", 128):
            self.assertEqual(self.mapped(large, ".json"), large)
            with self.assertRaises(SyncError):
                self.mapped(large, ".json", index=True)

    def test_mapping_collisions_are_reported_instead_of_losing_keys(self):
        raw = b'{"/Users/old/path":1,"/Users/new/path":2}'
        for suffix in (".json", ".jsonl"):
            with self.subTest(suffix=suffix), self.assertRaises(SyncError):
                self.mapped(raw, suffix, metadata_only=True)

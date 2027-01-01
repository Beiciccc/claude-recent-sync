from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from claude_recent_sync import cli
from claude_recent_sync.accounts import AccountCatalog, account_context, context_signature, default_selections
from claude_recent_sync.cli import SyncError, doctor_profile, inspect_transcript
from claude_recent_sync.transfers import AccountTransfers
from test_accounts import Fixture, write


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

    def test_quick_scan_reads_first_and_last_without_parsing_middle_records(self):
        data = b'{"first":1}\n' + b'{"middle":2}\n' * 100_000 + b'{"last":3}\n'
        self.path.write_bytes(data)
        with patch.object(cli, "_JSON_DECODER", wraps=cli._JSON_DECODER) as decoder:
            result = inspect_transcript(self.path, deep=False)
            self.assertTrue(result.sampled)
            self.assertIsNone(result.reason)
            self.assertIsNone(result.sha256)
            self.assertEqual(decoder.decode.call_count, 2)
            self.assertEqual(result, inspect_transcript(self.path, deep=False))
            self.assertEqual(decoder.decode.call_count, 2)

    @patch.object(cli, "QUICK_SCAN_BYTES", 8)
    def test_quick_scan_handles_multiblock_last_record_and_trailing_whitespace(self):
        for ending, reason in (
            (b'{"last":"' + b"x" * 150_000 + b'"}\r\n' + b"\n " * 70_000, None),
            (b'{"last":"' + b"x" * 150_000, "invalid_json"),
            (b'{"partial":\n' + b"\n" * 70_000, "invalid_json"),
            (b"[]", "invalid_record"),
        ):
            with self.subTest(reason=reason):
                self.path.write_bytes(b'\n{"first":1}\n{"middle":2}\n' + ending)
                result = inspect_transcript(self.path, deep=False)
                self.assertTrue(result.sampled)
                self.assertEqual(result.reason, reason)
                self.assertIsNone(result.line)

    @patch.object(cli, "QUICK_SCAN_BYTES", 8)
    def test_quick_scan_rejects_damaged_first_record(self):
        self.path.write_bytes(b'\n\n{"bad":\n{"last":2}\n')
        result = inspect_transcript(self.path, deep=False)
        self.assertEqual((result.reason, result.line), ("invalid_json", 3))


class ProfileIntegrityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.f = Fixture(Path(temp.name) / "mac")
        self.transcript = self.f.memory.parent / "source-session.jsonl"
        self.state = self.f.home / "state"

    def test_invalid_indexes_missing_and_invalid_records_are_distinct(self):
        f = self.f
        write(f.source.session_dir / "local_bad.json", {"cliSessionId": "../other"})
        write(f.source.session_dir / "local_missing.json", {"cliSessionId": "missing"})
        (f.source.session_dir / "local_malformed.json").write_bytes(b"\xff")
        self.transcript.write_bytes(b'{"private":1}\n{"secret":')
        progress = []
        health = doctor_profile(f.layout, f.source, progress=lambda *args: progress.append(args))
        self.assertEqual(progress, [(i, 4) for i in range(5)])
        self.assertFalse(health["ok"])
        self.assertEqual(health["invalidIndexes"], ["local_bad.json", "local_malformed.json"])
        self.assertEqual(health["missingTranscripts"], [{"index": "local_missing.json", "cliSessionId": "missing"}])
        self.assertEqual(health["invalidTranscripts"], [
            {"index": "local_main.json", "cliSessionId": "source-session", "reason": "invalid_json", "line": 2}
        ])
        self.assertNotIn("secret", repr(health))
        context = account_context(f.layout, f.source)
        self.assertEqual(context["invalidTranscripts"], health["invalidTranscripts"])
        self.assertEqual(context["missingTranscripts"], ["local_bad.json", "local_malformed.json", "local_missing.json"])

    def test_empty_profile_still_reports_progress(self):
        progress = []
        (self.f.source.session_dir / "local_main.json").unlink()
        health = doctor_profile(self.f.layout, self.f.source, progress=lambda *args: progress.append(args))
        self.assertTrue(health["ok"])
        self.assertEqual(progress, [(0, 0)])

    @patch.object(cli, "QUICK_SCAN_BYTES", 8)
    def test_cli_doctor_checks_middle_records_and_refreshes_quick_health(self):
        f = self.f
        self.transcript.write_bytes(b'{"first":1}\n{"private":\n{"last":2}\n')
        health = doctor_profile(f.layout, f.source)
        self.assertEqual(health["sampledTranscripts"], 1)
        self.assertTrue(health["ok"])
        args = ["doctor", f.source.account_id, "--claude-dir", str(f.layout.claude_dir),
                "--projects-dir", str(f.layout.projects_dir)]
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(args), 1)
        self.assertIn("invalid_transcripts=1", output.getvalue())
        self.assertIn("source-session:2 (invalid_json)", output.getvalue())
        self.assertNotIn("private", output.getvalue())
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(args + ["--json"]), 1)
        deep = json.loads(output.getvalue())
        self.assertEqual(deep["sampledTranscripts"], 0)
        self.assertFalse(deep["ok"])
        self.assertEqual(doctor_profile(f.layout, f.source), deep)

    def test_source_and_target_transcript_edits_require_fresh_preview(self):
        f = self.f
        service = AccountTransfers(f.layout, self.state)
        target_index = f.target.session_dir / "local_other.json"
        original = target_index.read_bytes()
        for transcript in (self.transcript, self.transcript.with_name("old-session.jsonl")):
            with self.subTest(transcript=transcript.name):
                preview = service.preview("Claude/account-a", "Claude/account-b")
                self.assertFalse(preview["blockers"])
                previous = transcript.stat()
                transcript.write_bytes(transcript.read_bytes().replace(b"user", b"test"))
                os.utime(transcript, ns=(previous.st_atime_ns, previous.st_mtime_ns))
                with self.assertRaisesRegex(SyncError, "已改变"):
                    service.run(preview["planId"], settle_delay=0)
                self.assertEqual(target_index.read_bytes(), original)
                self.assertFalse(f.layout.backup_root.exists())

    def test_empty_recording_blocks_preview_but_unrelated_change_does_not(self):
        f = self.f
        before = context_signature(f.layout, f.source)
        write(self.transcript.with_name("unrelated.jsonl"), "invalid")
        self.assertEqual(before, context_signature(f.layout, f.source))
        self.transcript.write_bytes(b"")
        preview = AccountTransfers(f.layout, self.state).preview("Claude/account-a", "Claude/account-b")
        self.assertTrue(preview["blockers"])
        self.assertEqual(preview["source"]["health"]["invalidTranscripts"][0]["reason"], "empty")

    def test_catalog_reuses_rows_but_refuses_packages_and_vanished_profiles(self):
        f = self.f
        catalog = AccountCatalog(f.layout)
        rows = catalog.accounts()
        rows.insert(0, {"key": "package:fake", "isPackage": True, "isLoggedIn": True, "deployment": "Claude"})
        with patch.object(catalog, "accounts", side_effect=AssertionError("unnecessary rescan")):
            self.assertEqual(default_selections(catalog, rows=rows), (None, "Claude/account-b"))
            self.assertEqual(catalog.resolve("Claude/account-b", rows=rows)[1], f.target)
            with self.assertRaises(SyncError):
                catalog.resolve("package:fake", rows=rows)
            f.target.session_dir.rename(f.target.session_dir.with_name("replaced"))
            with self.assertRaises(SyncError):
                catalog.resolve("Claude/account-b", rows=rows)

    def test_unsafe_or_linked_account_paths_are_not_enumerated(self):
        f = self.f
        write(f.layout.claude_dir / "cowork-enabled-cli-ops.json", {"ownerAccountId": "../../other"})
        self.assertIsNone(f.layout.active_account_id())
        for value in ("..", "../other", "/absolute", "folder\\name", "name\x00"):
            with self.assertRaises(SyncError):
                f.layout.profile_ref("account-a", value)
        (f.layout.code_sessions_dir / "fake-account").symlink_to(f.source.session_dir.parent)
        self.assertNotIn("fake-account", f.layout.account_ids())
        (f.source.session_dir / "local_link.json").symlink_to(f.source.session_dir / "missing")
        with self.assertRaises(SyncError):
            AccountCatalog(f.layout).resolve("Claude/account-a")

    def test_direct_transcripts_win_over_nested_artifacts_and_symlinks(self):
        f = self.f
        nested = self.transcript.parent / "nested" / self.transcript.name
        write(nested, "unrelated")
        self.assertEqual(f.layout.build_transcript_index()["source-session"], self.transcript)
        self.assertTrue(doctor_profile(f.layout, f.source)["ok"])
        nested.unlink()
        self.transcript.unlink()
        self.transcript.symlink_to(self.transcript.with_name("old-session.jsonl"))
        self.assertTrue(doctor_profile(f.layout, f.source)["missingTranscripts"])

    def test_memory_or_tool_jsonl_cannot_stand_in_for_a_session(self):
        f = self.f
        self.transcript.unlink()
        for folder in ("memory", "tool-results", "__pycache__"):
            write(self.transcript.parent / folder / self.transcript.name, '{"wrong":true}\n')
        self.assertTrue(doctor_profile(f.layout, f.source)["missingTranscripts"])
        old_path = self.transcript.parent / "legacy" / self.transcript.name
        write(old_path, '{"legacy":true}\n')
        self.assertTrue(doctor_profile(f.layout, f.source)["ok"])
        write(self.transcript.parent / "copy" / self.transcript.name, '{"second":true}\n')
        self.assertTrue(doctor_profile(f.layout, f.source)["missingTranscripts"])

    def test_duplicate_project_ids_are_not_resolved_by_directory_order(self):
        f = self.f
        write(f.layout.projects_dir / "another-project" / self.transcript.name, '{"other":true}\n')
        self.assertTrue(doctor_profile(f.layout, f.source)["missingTranscripts"])
        self.assertNotIn("source-session", f.layout.build_transcript_index())

    def test_deep_scan_detects_earlier_file_edited_during_progress(self):
        def change_file(done, total):
            if done == total:
                self.transcript.write_bytes(b'{"changed":true}\n')

        with self.assertRaisesRegex(SyncError, "已改变"):
            doctor_profile(self.f.layout, self.f.source, deep=True, progress=change_file)

    def test_broken_links_and_non_regular_index_files_are_invalid(self):
        directory = self.f.source.session_dir
        (directory / "local_dangling.json").symlink_to(directory / "missing")
        (directory / "local_folder.json").mkdir()
        health = doctor_profile(self.f.layout, self.f.source)
        self.assertEqual(health["invalidIndexes"], ["local_dangling.json", "local_folder.json"])

    def test_long_project_path_uses_actual_transcript_directory(self):
        index = self.f.source.session_dir / "local_main.json"
        long_path = "/nested" * 60
        write(index, {"cliSessionId": "source-session", "cwd": long_path, "originCwd": long_path,
                      "createdAt": "2026-12-31", "completedTurns": None, "model": None})
        context = account_context(self.f.layout, self.f.source)
        self.assertEqual(context["projectRoots"], [str(self.transcript.parent)])
        self.assertEqual(context["memoryFileCount"], 1)
        self.assertTrue(doctor_profile(self.f.layout, self.f.source)["ok"])
        self.assertTrue(context_signature(self.f.layout, self.f.source))

    def test_invalid_display_metadata_does_not_break_utf8_preview(self):
        service = AccountTransfers(self.f.layout, self.state)
        index = self.f.source.session_dir / "local_main.json"
        for field, value in (
            ("title", '"\\ud800"'), ("cwd", '{}'), ("model", '[]'), ("cliSessionId", '[]'),
            ("createdAt", "1e999"), ("originCwd", '"bad\\u0000path"'),
        ):
            with self.subTest(field=field):
                index.write_text('{"cliSessionId":"source-session","%s":%s}' % (field, value))
                result = service.preview("Claude/account-a", "Claude/account-b")
                self.assertEqual(result["source"]["health"]["invalidIndexes"], ["local_main.json"])
                self.assertTrue(result["blockers"])
                json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")

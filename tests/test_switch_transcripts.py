"""Offline account switches must not turn metadata or stale files into confirmed history."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_accounts import Fixture, write

from claude_recent_sync.cli import SyncError, index_hashes, inspect_transcript
from claude_recent_sync.continuity import switch_readiness
from claude_recent_sync.server import JobManager
from claude_recent_sync.switch_transcripts import WatchedTranscript
from claude_recent_sync.workflow import HistoryStore, run_sync_workflow


class SwitchTranscriptTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.f = Fixture(Path(directory.name))
        self.main = self.f.memory.parent / "source-session.jsonl"
        self.landing = self.f.target.session_dir / "local_main.json"
        self.jobs = JobManager(self.f.layout, HistoryStore(self.f.home / "history.jsonl"))
        processes = patch("claude_recent_sync.workflow.target_backend_processes", return_value=[])
        processes.start()
        self.addCleanup(processes.stop)

    def merge(self, *, step="settle", edit=None):
        def progress(name, label, state, detail):
            if edit and name == step and state == "running":
                edit()

        return run_sync_workflow(self.f.layout, self.f.source, self.f.target, automatic=True,
                                 delete=False, settle_delay=0, progress=progress)

    def preflight(self):
        write(self.f.layout.claude_dir / "cowork-enabled-cli-ops.json",
              {"ownerAccountId": self.f.source.account_id})
        return switch_readiness(self.f.layout, self.jobs, enabled=True)

    def test_metadata_and_wrong_owner_are_not_claimed_as_covering_the_session(self):
        self.f.index(self.f.source, "safe", "other", "Safe", 1)
        for entry in ({"type": "queue-operation"}, {"type": "user", "sessionId": "unrelated"}):
            with self.subTest(kind=entry["type"]):
                write(self.main, entry)
                state = self.preflight()
                self.assertEqual(state["available"], 1)
                self.assertEqual(state["activeMissing"], 1)
                self.assertEqual(state["destinations"][0]["status"], "warning")
                result = self.merge()
                self.assertEqual(result["status"], "warning")
                self.assertEqual(result["context"]["sourceUnavailable"], 1)
                self.assertFalse(self.landing.exists())
                self.assertTrue((self.f.target.session_dir / "local_safe.json").exists())

    def test_fork_with_parent_messages_and_child_metadata_is_supported(self):
        write(self.main, '{"type":"user","sessionId":"parent"}\n'
                         '{"type":"summary","sessionId":"source-session"}\n')
        self.assertEqual(self.merge()["status"], "success")

    def test_archived_request_with_only_api_errors_is_reported_without_removing_it(self):
        write(self.main, '{"type":"user"}\n{"type":"assistant","isApiErrorMessage":true}\n')
        original = self.f.source.session_dir / "local_main.json"
        write(original, json.loads(original.read_text()) | {"isArchived": True})
        state = self.preflight()
        self.assertEqual((state["activeCount"], state["onlyApiErrors"], state["available"]), (0, 1, 1))
        self.assertEqual(self.merge()["context"]["sourceCovered"], 1)
        self.assertEqual(self.landing.read_bytes(), original.read_bytes())
        with self.main.open("a") as stream:
            stream.write('{"type":"assistant"}\n')
        self.assertEqual(self.preflight()["onlyApiErrors"], 0)

    def test_growth_is_reported_and_never_rolled_back(self):
        original = self.main.read_bytes()
        more = b'{"type":"assistant","text":"new answer"}\n'

        def append():
            with self.main.open("ab") as stream:
                stream.write(more)

        result = self.merge(edit=append)
        self.assertEqual(result["status"], "warning")
        self.assertEqual(result["context"]["growingTranscripts"], 1)
        self.assertEqual(self.main.read_bytes(), original + more)
        self.assertTrue(self.landing.exists())

    def test_truncation_before_write_does_not_mutate_the_target(self):
        before = index_hashes(self.f.target.session_dir)
        with self.assertRaisesRegex(SyncError, "截短"):
            self.merge(step="mirror", edit=lambda: write(self.main, {"type": "user"}))
        self.assertEqual(index_hashes(self.f.target.session_dir), before)

    def test_same_inode_larger_but_rewritten_history_cannot_pass_as_append(self):
        replacement = b'{"type":"user","text":"' + b'x' * 2200 + b'"}\n'
        with self.assertRaisesRegex(SyncError, "转录内容"):
            self.merge(edit=lambda: self.main.write_bytes(replacement))
        self.assertEqual(self.main.read_bytes(), replacement)
        self.assertTrue(self.landing.exists())

    def test_replaced_older_branch_is_not_silently_accepted(self):
        prior = self.main.with_name("prior.jsonl")
        write(prior, {"type": "user", "text": "prior"})
        source = self.f.source.session_dir / "local_main.json"
        write(source, json.loads(source.read_text()) | {"priorCliSessionIds": ["prior"]})

        def replace():
            other = prior.with_suffix(".new")
            write(other, {"type": "user", "text": "current"})
            other.replace(prior)

        with self.assertRaisesRegex(SyncError, "替换"):
            self.merge(edit=replace)
        self.assertEqual(json.loads(prior.read_text())["text"], "current")
        self.assertTrue(self.landing.exists())

    def test_larger_sample_does_not_conclude_no_dialogue_until_full_scan(self):
        with patch("claude_recent_sync.cli.QUICK_SCAN_BYTES", 32):
            write(self.main, '{"type":"system"}\n{"type":"user"}\n{"type":"summary"}\n')
            self.assertTrue(inspect_transcript(self.main, deep=False).sampled)
            self.assertIsNone(inspect_transcript(self.main, deep=True).conversation_issue)
            write(self.main, '{"type":"system"}\n{"type":"queue-operation"}\n')
            self.assertIsNone(inspect_transcript(self.main, deep=False).conversation_issue)
            self.assertEqual(inspect_transcript(self.main, deep=True).conversation_issue, "no_dialogue")
            with self.assertRaises(SyncError):
                self.merge()

    def test_large_appends_check_original_tail_without_reading_entire_history(self):
        self.main.write_bytes(b'x' * 1_100_000)
        record = WatchedTranscript.capture(self.main)
        with self.main.open("ab") as stream:
            stream.write(b'x')
        self.assertTrue(record.check(self.main))
        with self.main.open("r+b") as stream:
            stream.seek(-2, 2)
            stream.write(b'y')
        with self.assertRaisesRegex(SyncError, "转录内容"):
            record.check(self.main)

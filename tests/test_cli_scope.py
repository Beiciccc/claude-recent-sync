from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from claude_recent_sync.cli import index_hashes, main
from test_accounts import Fixture, write


class CommandScopeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.f = Fixture(Path(temp.name))
        self.f.index(self.f.source, "other", "replacement", "Calendar", 30)
        self.f.index(self.f.source, "third", "new-entry", "设计稿 · 首页", 3)
        self.target = self.f.target.session_dir
        self.before = index_hashes(self.target)
        self.backups = self.f.home / "isolated-backups"

    def call(self, cmd, *args, status=0):
        out, err = io.StringIO(), io.StringIO()
        options = [cmd, "--claude-dir", str(self.f.layout.claude_dir), "--projects-dir",
                   str(self.f.layout.projects_dir), *args]
        if cmd == "mirror":
            options.extend(["--backup-root", str(self.backups)])
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(main(options), status, err.getvalue())
        return err.getvalue() if status else out.getvalue()

    def test_query_and_issue_filter_never_print_messages(self):
        result = self.call("sessions", "account-a", "--search", "Ｒｅｓｅａｒｃｈ 首页", "--json")
        self.assertNotIn("Historical path", result)
        self.assertEqual(json.loads(result)["sessions"][0]["indexName"], "local_third.json")
        self.assertIn("设计稿", self.call("sessions", "account-a", "--search", "third"))
        (self.f.memory.parent / "source-session.jsonl").unlink()
        result = json.loads(self.call("sessions", "account-a", "--issues", "--json"))
        self.assertEqual([item["issue"] for item in result["sessions"]], ["missing_transcript"])

    def test_selected_mirror_is_always_a_merge(self):
        selection = ["--from", "account-a", "--to", "account-b", "--session", "local_main.json",
                     "--session", "local_third.json", "--json"]
        preview = json.loads(self.call("diff", *selection))
        self.assertEqual(preview["deleted"], [])
        self.assertEqual(preview["expectedTargetCount"], 3)
        self.assertEqual(json.loads(self.call("mirror", *selection, "--dry-run"))["expectedTargetCount"], 3)
        self.assertFalse(self.backups.exists())
        result = json.loads(self.call("mirror", *selection))
        self.assertEqual(result["targetCountAfter"], 3)
        self.assertEqual(index_hashes(self.target)["local_other.json"], self.before["local_other.json"])
        self.assertTrue(Path(result["backup"]).is_relative_to(self.backups))

    def test_unknown_empty_and_corrupted_selections_never_fall_back_to_all(self):
        for name in ("", "../local_main.json", "missing", "local_*"):
            self.call("mirror", "--session", name, status=1)
        write(self.f.memory.parent / "source-session.jsonl", "invalid")
        self.call("mirror", "--session", "local_main.json", status=1)
        self.assertEqual(index_hashes(self.target), self.before)
        self.assertFalse(self.backups.exists())
        checked = json.loads(self.call("doctor", "account-a", "--session", "local_third.json", "--quick", "--json"))
        self.assertTrue(checked["ok"])
        self.assertEqual(checked["indexCount"], 1)

    def test_watch_rejects_bad_intervals_before_any_write(self):
        for interval in ("0", "-1", "nan", "inf"):
            self.assertIn("interval", self.call("watch", "--interval", interval, status=1))
        self.assertEqual(index_hashes(self.target), self.before)

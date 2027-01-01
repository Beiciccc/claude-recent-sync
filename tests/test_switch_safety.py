"""Regression cases for shared Code history during a round trip between accounts."""

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_accounts import Fixture, write

from claude_recent_sync import cli
from claude_recent_sync.accounts import account_context, project_key
from claude_recent_sync.server import JobManager
from claude_recent_sync.workflow import HistoryStore, run_sync_workflow


def update(path, **fields):
    write(path, json.loads(path.read_text()) | fields)


class SwitchSafetyTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.f = Fixture(Path(folder.name))
        self.a, self.b = self.f.source, self.f.target
        self.original = self.a.session_dir / "local_main.json"
        self.landing = self.b.session_dir / "local_main.json"
        processes = patch("claude_recent_sync.workflow.target_backend_processes", return_value=[])
        processes.start()
        self.addCleanup(processes.stop)

    def merge(self, source, target, progress=None):
        return run_sync_workflow(self.f.layout, source, target, automatic=True, delete=False,
                                 settle_delay=0, progress=progress)

    def test_same_transcript_does_not_retarget_another_project(self):
        self.f.index(self.a, "safe", "independent", "Independent", 1)
        self.f.index(self.b, "main", "source-session", "Older", 2)
        project = self.f.home / "other-project"
        project.mkdir()
        root = self.f.layout.projects_dir / project_key(str(project))
        write(root / "memory/MEMORY.md", "Other project notes")
        update(self.landing, cwd=str(project), originCwd=str(project))
        before = self.landing.read_bytes()

        result = self.merge(self.a, self.b)
        self.assertEqual(self.landing.read_bytes(), before)
        self.assertIn(str(root), account_context(self.f.layout, self.b)["projectRoots"])
        self.assertEqual(result["context"]["manualReview"], 1)
        self.assertTrue((self.b.session_dir / "local_safe.json").is_file())

    def check_prior_round_trip(self, newer_id):
        # A references P. B knows the main session but has no link back to P.
        write(self.f.memory.parent / "prior.jsonl", {"type": "user", "message": "Prior context"})
        update(self.original, priorCliSessionIds=["prior"])
        self.f.index(self.a, "safe", "independent", "Independent", 1)
        self.f.index(self.b, "main", newer_id, "Newer", 24)
        if newer_id != "source-session":
            update(self.landing, priorCliSessionIds=["source-session"])
        before = (self.original.read_bytes(), self.landing.read_bytes())

        for source, target, independent in ((self.a, self.b, "local_safe.json"), (self.b, self.a, "local_other.json")):
            with self.subTest(source=source.account_id):
                result = self.merge(source, target)
                self.assertEqual((self.original.read_bytes(), self.landing.read_bytes()), before)
                self.assertEqual(result["status"], "warning")
                self.assertEqual(result["context"]["manualReview"], 1)
                self.assertTrue((target.session_dir / independent).is_file())

    def test_same_id_with_incomplete_prior_list_in_both_directions(self):
        self.check_prior_round_trip("source-session")

    def test_descendant_with_incomplete_prior_list_in_both_directions(self):
        self.check_prior_round_trip("continued")

    def check_settle_rejection(self, **fields):
        def refresh(step, label, state, detail):
            if step == "settle" and state == "running":
                update(self.landing, **fields)

        with self.assertRaises(cli.SyncError):
            self.merge(self.a, self.b, progress=refresh)
        after = json.loads(self.landing.read_text())
        for key, value in fields.items():
            self.assertEqual(after[key], value)  # The delayed check must not rewrite newer files.

    def test_settle_cannot_lose_a_protected_descendant_even_at_the_same_turn_count(self):
        self.f.index(self.b, "main", "continued", "Newer", 35)
        update(self.landing, priorCliSessionIds=["source-session"])
        self.check_settle_rejection(cliSessionId="source-session", priorCliSessionIds=[])

    def test_settle_cannot_regress_a_protected_session_still_ahead_of_source(self):
        self.f.index(self.b, "main", "source-session", "Newer", 35)
        self.check_settle_rejection(completedTurns=20)  # Source has 12 turns.

    def test_creation_of_optional_agent_directory_keeps_the_same_workspace(self):
        jobs = JobManager(self.f.layout, HistoryStore(self.f.home / "history.jsonl"))
        create = cli.create_backup

        def initialize_agent(*args, **kwargs):
            backup = create(*args, **kwargs)
            (self.f.layout.local_agent_dir / self.b.account_id / self.b.profile_id).mkdir(parents=True)
            return backup

        with patch.object(cli, "create_backup", side_effect=initialize_agent):
            job_id = jobs.start_sync(source_value=self.a.account_id, target_value=self.b.account_id,
                                     automatic=True, settle_delay=0)
            deadline = time.monotonic() + 5
            while (job := jobs.get(job_id))["status"] in ("queued", "running") and time.monotonic() < deadline:
                time.sleep(.01)
        self.assertEqual(job["status"], "success", job.get("error"))
        self.assertEqual(self.landing.read_bytes(), self.original.read_bytes())

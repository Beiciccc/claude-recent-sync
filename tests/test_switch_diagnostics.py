from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_accounts import Fixture, write

from claude_recent_sync.continuity import switch_readiness
from claude_recent_sync.server import JobManager
from claude_recent_sync.workflow import HistoryStore


class SwitchDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = patch.dict(os.environ, HOME=temp.name)
        home.start()
        self.addCleanup(home.stop)
        processes = patch("claude_recent_sync.workflow.target_backend_processes", return_value=[])
        self.processes = processes.start()
        self.addCleanup(processes.stop)
        self.f = Fixture(Path(temp.name))
        self.jobs = JobManager(self.f.layout, HistoryStore(self.f.home / "history.jsonl"))
        self.landing = self.f.target.session_dir / "local_main.json"

    def switch(self):
        job_id = self.jobs.start_sync(source_value=self.f.source.account_id, target_value=self.f.target.account_id,
                                      automatic=True, settle_delay=0)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = self.jobs.get(job_id)
            if job["status"] not in ("queued", "running"):
                self.assertIsNone(job["error"])
                return job["result"]
            time.sleep(.01)
        self.fail("Automatic switch timed out")

    def test_missing_active_project_is_reported_without_logging_paths(self):
        self.f.project.rmdir()
        result = self.switch()
        self.assertEqual(result["status"], "warning")
        self.assertEqual(result["context"]["missingProjectDirs"], 1)
        self.assertEqual(self.jobs.history.list()[0]["context"]["missingProjectDirs"], 1)
        self.assertNotIn(self.f.project.name, self.jobs.history.path.read_text())

    def test_running_same_branch_is_held_while_other_sessions_are_merged(self):
        self.f.index(self.f.target, "main", "source-session", "Working", 8)
        self.f.index(self.f.source, "extra", "another-session", "Separate work", 1)
        before = self.landing.read_bytes()
        self.processes.side_effect = lambda target, ids: (
            [{"resumeId": "source-session"}] if "source-session" in ids else []
        )
        result = self.switch()
        self.assertEqual(result["context"]["manualReview"], 1)
        self.assertEqual(self.landing.read_bytes(), before)
        self.assertEqual((self.f.target.session_dir / "local_extra.json").read_bytes(),
                         (self.f.source.session_dir / "local_extra.json").read_bytes())

    def test_integral_float_turn_count_protects_newer_target_with_equal_time(self):
        source = json.loads((self.f.source.session_dir / "local_main.json").read_text())
        write(self.landing, source | {"completedTurns": 19.0})
        before = self.landing.read_bytes()
        result = self.switch()
        self.assertEqual(result["context"]["keptNewer"], 1)
        self.assertEqual(self.landing.read_bytes(), before)

    def test_readiness_checks_history_of_the_retained_descendant(self):
        write(self.f.layout.claude_dir / "cowork-enabled-cli-ops.json", {"ownerAccountId": self.f.source.account_id})
        self.f.index(self.f.target, "main", "continued", "Later", 20)
        write(self.landing, json.loads(self.landing.read_text()) | {
            "priorCliSessionIds": ["source-session", "missing-middle"],
        })
        destination, = switch_readiness(self.f.layout, self.jobs, enabled=True)["destinations"]
        self.assertNotEqual(destination["status"], "ready")
        self.assertEqual(destination["missingPrior"], 1)

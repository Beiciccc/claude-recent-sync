from __future__ import annotations

import json
import threading
import unittest
import urllib.error
from unittest.mock import patch

import test_server
from claude_recent_sync.cli import SyncError, file_sha256


class ManagementTests(unittest.TestCase):
    setUp = test_server.ServerTests.setUp
    tearDown = test_server.ServerTests.tearDown
    request = test_server.ServerTests.request
    post = test_server.ServerTests.post
    wait_job = test_server.ServerTests.wait_job

    def storage(self):
        return json.loads(self.request("/api/storage"))

    def test_full_check_reports_progress_and_does_not_modify_session_data(self):
        fixture = self.fixture
        before = file_sha256(fixture.source.session_dir / "local_main.json")
        job = self.post("/api/check", {"accountKey": "Claude/account-a", "profileId": "team-a"})
        done = self.wait_job(job["jobId"])
        self.assertEqual(done["operation"], "check")
        health = done["result"]["targetHealth"]
        self.assertEqual(health["sampledTranscripts"], 0)
        self.assertEqual(health["indexCount"], 1)
        self.assertEqual(health["invalidTranscripts"], [])
        self.assertEqual(done["steps"][0]["state"], "completed")
        self.assertEqual(before, file_sha256(fixture.source.session_dir / "local_main.json"))
        self.assertFalse(fixture.layout.backup_root.exists())
        self.assertNotIn("source-session", self.context.history.path.read_text())

    def test_damaged_source_is_a_warning_with_details_only_in_the_live_job(self):
        path = self.fixture.memory.parent / "source-session.jsonl"
        path.write_bytes(b'{"ok":true}\n{"private-content"')
        check = {"accountKey": "Claude/account-a", "profileId": "team-a"}
        with patch("threading.Thread.start", new=lambda thread: thread.run()):
            task_id = self.context.check_profile(check["accountKey"], check["profileId"])
        job = self.context.jobs.get(task_id)
        self.assertEqual(job["status"], "warning")
        self.assertEqual(job["result"]["targetHealth"]["invalidTranscripts"][0]["line"], 2)
        self.assertNotIn("private-content", json.dumps(job))
        self.assertNotIn("source-session", self.context.history.path.read_text())
        self.assertTrue(self.context.history.list()[0]["warning"])
        for body in ({}, check | {"profileId": "team-b"}, check | {"accountKey": "package:unknown"}):
            with self.assertRaises(urllib.error.HTTPError):
                self.post("/api/check", body)

    def test_explicit_removal_revokes_plan_label_and_download_only_for_one_copy(self):
        password = "demo-password-123"
        source = {"source": "Claude/account-a", "sourceProfile": "team-a", "password": password}
        export = self.wait_job(self.post("/api/packages/export", source)["jobId"])
        download = export["result"]["downloadUrl"]
        upload = json.loads(self.request("/api/packages/upload", self.request(download), {
            "Content-Type": "application/octet-stream", "X-CSRF-Token": self.context.csrf_token}))
        opened = self.wait_job(self.post("/api/packages/open", upload | {"password": password})["jobId"])
        key = opened["result"]["sourceAccountKey"]
        self.post("/api/accounts/email", {"accountKey": key, "email": "temporary@example.com"})
        preview = json.loads(self.request("/api/state?source=" + key + "&target=Claude/account-b"))
        local_preview = self.context.transfers.preview("Claude/account-a", "Claude/account-b")
        inventory = self.storage()
        items = {row["kind"]: row for row in inventory["items"]}
        self.assertEqual(set(items), {"export", "import"})
        self.assertGreater(inventory["totalBytes"], 0)
        self.assertGreater(inventory["availableBytes"], 0)
        response = self.post("/api/storage/remove", {"id": items["import"]["id"]})
        done = self.wait_job(response["jobId"])
        self.assertEqual(done["result"]["removedAccountKey"], key)
        self.assertFalse((self.context.state_dir / "previews").exists())
        self.assertFalse(list(self.context.state_dir.glob(".preview-*")))
        self.assertIsNone(self.context.transfers.catalog.identities.lookup(key)["email"])
        self.assertIn(local_preview["planId"], self.context.transfers.plans)
        with self.assertRaisesRegex(SyncError, "过期"):
            self.context.transfers.run(preview["planId"], settle_delay=0)
        self.assertEqual(len(self.storage()["items"]), 1)
        self.assertTrue(self.request(download))
        self.wait_job(self.post("/api/storage/remove", {"id": items["export"]["id"]})["jobId"])
        self.assertEqual(self.storage()["totalBytes"], 0)
        with self.assertRaises(urllib.error.HTTPError):
            self.request(download)
        self.assertFalse(next(row for row in self.context.history.list() if row["operation"] == "export")["downloadAvailable"])
        self.assertTrue((self.fixture.target.session_dir / "local_other.json").exists())
        self.assertNotIn(password, self.context.history.path.read_text())

    def test_running_task_blocks_removal_and_no_token_cannot_trigger_it(self):
        event = threading.Event()
        job_id = self.context.jobs.start_task("sync", lambda _: event.wait(5) and {"status": "success"})
        try:
            with self.assertRaises(urllib.error.HTTPError):
                self.post("/api/storage/remove", {"id": "upload:" + "a" * 32})
        finally:
            event.set()
        self.wait_job(job_id)
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request("/api/storage/remove", b'{}', {"Content-Type": "application/json"})
        self.assertEqual(error.exception.code, 403)

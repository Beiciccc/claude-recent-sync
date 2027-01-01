from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_http_requests
from claude_recent_sync import __version__, server
from test_accounts import Fixture, write


class ActivityTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.agent = root / "agent.plist"
        agent = patch.object(server, "launch_agent_path", return_value=self.agent)
        agent.start()
        self.addCleanup(agent.stop)
        self.fixture = Fixture(root / "home")
        self.primary = self.fixture.layout.claude_dir
        self.login = self.primary / "cowork-enabled-cli-ops.json"
        self.context = server.AppContext(self.fixture.layout, port=0, state_dir=root / "state")

    def test_poll_never_scans_accounts_or_serializes_job_results(self):
        context = self.context
        baseline = context.state({})["activity"]
        self.assertEqual(context.activity(), baseline)
        self.assertEqual(baseline["version"], __version__)
        self.assertEqual(baseline["activeAccountKey"], "Claude/account-b")
        self.assertEqual(baseline["signedInKeys"], ["Claude/account-b"])
        self.assertIsNone(baseline["latestJob"])
        self.assertNotEqual(baseline["serverId"], context.csrf_token)
        with patch.object(context, "state", side_effect=AssertionError), \
                patch.object(context.transfers, "preview", side_effect=AssertionError), \
                patch.object(context.transfers.catalog, "accounts", side_effect=AssertionError), \
                patch.object(context.history, "list", side_effect=AssertionError), \
                patch.object(context.settings, "get", side_effect=AssertionError), \
                patch.object(server, "safe_load_json", side_effect=AssertionError):
            job = context.jobs._new_job("sync", automatic=True)
            header = context.activity()
            self.assertEqual(header["latestJob"], {
                "id": job["id"], "operation": "sync", "automatic": True, "status": "queued",
            })
            context.jobs._progress(job["id"], "step", "private name", "running", "private details")
            self.assertEqual(header["latestJob"]["status"], "queued")
            self.assertEqual(context.activity()["latestJob"]["status"], "running")
            job.update(status="failed", result=object(), error="private error")
            payload = context.activity()
            self.assertEqual(payload["latestJob"]["status"], "failed")
            self.assertNotIn("private", json.dumps(payload))
            self.assertNotIn(context.csrf_token, json.dumps(payload))

    def test_identity_and_deployment_changes_including_logout(self):
        third = self.primary.with_name("Claude-3p") / self.login.name
        write(third, {"ownerAccountId": "account-b", "token": "private"})
        status = self.context.activity()
        self.assertEqual(status["signedInKeys"], ["Claude/account-b", "Claude-3p/account-b"])
        self.assertEqual(status["activeAccountKey"], "Claude/account-b")
        write(self.primary / "claude_desktop_config.json", {"deploymentMode": "3p", "secret": "private"})
        status = self.context.activity()
        self.assertEqual(status["activeAccountKey"], "Claude-3p/account-b")
        self.assertNotIn("private", json.dumps(status))
        write(third, {"ownerAccountId": "account-a"})
        self.assertEqual(self.context.activity()["activeAccountKey"], "Claude-3p/account-a")
        third.unlink()
        self.assertEqual(self.context.activity()["activeAccountKey"], "Claude/account-b")
        write(self.login, {"ownerAccountId": "../invalid"})
        self.assertIsNone(self.context.activity()["activeAccountKey"])
        self.login.unlink()
        write(self.primary / "other.json", {"ownerAccountId": "unexpected"})
        self.login.symlink_to("other.json")
        self.assertEqual(self.context.activity()["signedInKeys"], [])

    def test_revision_detects_toggles_labels_and_restart_without_exposing_values(self):
        original = self.context.activity()
        self.agent.touch()
        after_startup = self.context.activity()
        self.assertNotEqual(original["settingsRevision"], after_startup["settingsRevision"])
        self.context.settings.update({"autoSync": True, "lastAutoError": "private message"})
        after_settings = self.context.activity()
        self.assertNotEqual(after_startup["settingsRevision"], after_settings["settingsRevision"])
        self.context.transfers.bind_email("Claude/account-b", "private@example.com")
        after_email = self.context.activity()
        self.assertNotEqual(after_email["settingsRevision"], after_settings["settingsRevision"])
        self.assertNotIn("private", json.dumps(after_email))
        self.assertEqual(after_email["serverId"], original["serverId"])
        restarted = server.AppContext(self.fixture.layout, port=0, state_dir=self.context.state_dir)
        self.assertNotEqual(restarted.activity()["serverId"], original["serverId"])
        self.assertEqual(restarted.activity()["settingsRevision"], after_email["settingsRevision"])


class ActivityHttpTests(unittest.TestCase):
    setUp = test_http_requests.RequestTests.setUp
    connect = test_http_requests.RequestTests.connect
    request = test_http_requests.RequestTests.request

    def test_activity_matches_snapshot_and_respects_local_host_policy(self):
        status, headers, content = self.request("/api/activity")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertLess(len(content), 1024)
        self.assertEqual(json.loads(content), json.loads(self.request("/api/state")[2])["activity"])
        self.assertEqual(self.request("/api/activity", headers={"Host": "example.org"})[0], 403)
        self.assertNotIn(self.context.csrf_token.encode(), content)
        self.assertEqual(self.request("/api/activity", method="HEAD")[2], b"")

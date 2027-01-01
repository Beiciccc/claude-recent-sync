"""Only reviewed indexes may enter a new export."""

from __future__ import annotations

import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import test_server
from test_accounts import Fixture
from claude_recent_sync import bundles
from claude_recent_sync.cli import ClaudeLayout, SyncError
from claude_recent_sync.server import AppContext

SOURCE = "Claude/account-a"
MAIN = "local_main.json"
PASSWORD = "temporary-test-key"
SCOPE = {"source": SOURCE, "sourceProfile": "team-a", "selectedIndexes": [MAIN]}


class ExportVersionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.fixture = Fixture(root / "mac")
        self.context = AppContext(self.fixture.layout, state_dir=root / "state", port=0)

    def version(self, names=None):
        snapshot = self.context.transfers.preview(SOURCE, source_profile="team-a", mode="merge",
                                                  selected_indexes=names)
        return snapshot["source"]["exportVersion"]

    def change(self):
        self.fixture.index(self.fixture.source, "main", "different-branch", "Wrong export", 17)

    def test_version_pins_account_deployment_profile_and_selection_policy(self):
        f = self.fixture
        full, selected = self.version(), self.version([MAIN])
        self.assertNotEqual(full, selected)
        self.assertRegex(selected, r"^[0-9a-f]{64}$")
        alternate = ClaudeLayout(f.layout.claude_dir.with_name("Claude-3p"), f.layout.projects_dir)
        for layout, account, profile in (
            (f.layout, "another-account", "team-a"),
            (f.layout, "account-a", "different-team"),
            (alternate, "account-a", "team-a"),
        ):
            directory = layout.profile_ref(account, profile).session_dir
            directory.mkdir(parents=True)
            (directory / MAIN).write_bytes((f.source.session_dir / MAIN).read_bytes())
            with self.subTest(deployment=layout.claude_dir.name, account=account, profile=profile):
                with self.assertRaisesRegex(SyncError, "已改变"):
                    self.context.export_account(SCOPE | {"source": f"{layout.claude_dir.name}/{account}",
                                                         "sourceProfile": profile, "exportVersion": selected})
        with self.assertRaisesRegex(SyncError, "已改变"):
            self.context.export_account(SCOPE | {"exportVersion": full})
        self.assertIsNone(self.context.jobs.latest())

    def test_unselected_changes_and_selection_order_do_not_invalidate_scoped_review(self):
        full, selected = self.version(), self.version([MAIN])
        self.fixture.index(self.fixture.source, "other", "separate", "Other", 16)
        self.assertNotEqual(self.version(), full)
        self.assertEqual(self.version([MAIN]), selected)
        self.assertEqual(self.version([MAIN, "local_other.json"]), self.version(["local_other.json", MAIN]))
        self.assertNotEqual(self.version(["local_other.json"]), selected)

    def test_no_target_preview_rejects_index_change_during_picker_scan(self):
        (self.fixture.layout.claude_dir / "cowork-enabled-cli-ops.json").unlink()

        def mutate(*_args):
            self.change()
            return []

        with patch("claude_recent_sync.transfers.source_sessions", side_effect=mutate):
            with self.assertRaisesRegex(SyncError, "已改变"):
                self.version([MAIN])

    def test_edit_between_acceptance_and_worker_aborts_before_packing(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                body = SCOPE | {"password": PASSWORD}
                if not legacy:
                    body["exportVersion"] = self.version([MAIN])
                with patch.object(self.context.jobs, "start_task", side_effect=lambda _, run: run):
                    worker = self.context.export_account(body)
                path = self.fixture.source.session_dir / MAIN
                path.write_bytes(path.read_bytes() + b" ")
                with patch.object(bundles, "_linked_transcripts") as prepare:
                    with self.assertRaisesRegex(SyncError, "已改变"):
                        worker(lambda *_args: None)
                    prepare.assert_not_called()
                self.assertEqual(list((self.context.state_dir / "exports").iterdir()), [])

    def test_archive_digest_must_match_preview_even_if_source_changes_after_worker_check(self):
        version = self.version([MAIN])
        original = bundles.export_version

        def change_after_first_check(*args, **kwargs):
            current = original(*args, **kwargs)
            if "indexes" not in kwargs:
                self.change()
            return current

        output = self.context.state_dir / "message.crsync"
        with patch.object(bundles, "export_version", side_effect=change_after_first_check), \
                patch.object(bundles, "encrypt") as encrypt:
            with self.assertRaisesRegex(SyncError, "已改变"):
                bundles.export_bundle(self.fixture.layout, self.fixture.source, output, PASSWORD,
                                      selected_indexes=[MAIN], expected_version=version)
            encrypt.assert_not_called()
        self.assertFalse(output.exists())

    def test_edit_during_encryption_cannot_publish_staged_file(self):
        original = bundles.encrypt

        def change_after_encryption(*args):
            original(*args)
            self.change()

        output = self.context.state_dir / "changed.crsync"
        with patch.object(bundles, "encrypt", side_effect=change_after_encryption):
            with self.assertRaisesRegex(SyncError, "已改变"):
                bundles.export_bundle(self.fixture.layout, self.fixture.source, output, PASSWORD,
                                      selected_indexes=[MAIN], expected_version=self.version([MAIN]))
        self.assertFalse(output.exists())
        self.assertFalse(list(self.context.state_dir.glob(".crsync-export-*")))


class ExportVersionHttpTests(unittest.TestCase):
    setUp = test_server.ServerTests.setUp
    tearDown = test_server.ServerTests.tearDown
    request = test_server.ServerTests.request
    post = test_server.ServerTests.post
    wait_job = test_server.ServerTests.wait_job

    def test_stale_selection_or_malformed_version_never_starts_a_job(self):
        reviewed = self.post("/api/preview", SCOPE)["source"]["exportVersion"]
        self.fixture.index(self.fixture.source, "main", "different-branch", "Wrong export", 17)
        for token in (None, "", [], False, reviewed):
            with self.subTest(token=token), self.assertRaises(urllib.error.HTTPError) as error:
                self.post("/api/packages/export", SCOPE | {"password": PASSWORD, "exportVersion": token})
            self.assertEqual(error.exception.code, 400)
        self.assertIsNone(self.context.jobs.latest())
        self.assertFalse((self.context.state_dir / "exports").exists())

    def test_export_without_target_keeps_scope_and_accepts_separate_global_memory_choice(self):
        (self.fixture.layout.claude_dir / "cowork-enabled-cli-ops.json").unlink()
        state = json.loads(self.request("/api/state?source=Claude/account-a"))
        self.assertIsNone(state["target"])
        version = state["source"]["exportVersion"]
        self.assertEqual(self.post("/api/preview", {"source": SOURCE})["source"]["exportVersion"], version)
        self.fixture.index(self.fixture.source, "other", "excluded", "Unselected session", 4)
        selected = self.post("/api/preview", SCOPE)["source"]["exportVersion"]
        response = self.post("/api/packages/export", SCOPE | {
            "includeGlobal": True, "password": PASSWORD, "exportVersion": selected})
        exported = self.wait_job(response["jobId"])["result"]
        manifest = bundles.open_bundle(Path(exported["packagePath"]), self.fixture.home / "opened", PASSWORD)
        self.assertTrue(manifest["includeGlobal"])
        self.assertEqual(manifest["indexCount"], 1)
        self.assertNotIn(selected, self.context.history.path.read_text())
        self.assertNotIn(selected, json.dumps(manifest))

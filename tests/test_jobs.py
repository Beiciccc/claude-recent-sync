from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from test_accounts import Fixture, write
from claude_recent_sync.cli import SyncError
from claude_recent_sync.server import AutoSyncWatcher, JobManager, SettingsStore
from claude_recent_sync.workflow import HistoryStore, JsonStore


class IsolatedTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        for name, path in (("app_state_dir", self.home / "state"), ("launch_agent_path", self.home / "login.plist")):
            replacement = patch("claude_recent_sync.server." + name, return_value=path)
            replacement.start()
            self.addCleanup(replacement.stop)
        self.settings = SettingsStore()
        self.history = HistoryStore(self.home / "history.jsonl")


class StoreTests(IsolatedTest):
    def test_updates_merge_concurrent_fields_and_reject_truthy_strings(self):
        self.settings.store.write({"autoSync": "false", "lastAutoError": {}})
        self.assertFalse(self.settings.get()["autoSync"])
        self.assertIsNone(self.settings.get()["lastAutoError"])
        barrier = threading.Barrier(6)

        def update(i):
            barrier.wait(timeout=5)
            self.settings.update({str(i): i})

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(update, range(6)))
        data = self.settings.store.read({})
        self.assertEqual([data[str(i)] for i in range(6)], list(range(6)))

    def test_private_atomic_settings_survive_failed_save(self):
        path = self.home / "prefs" / "settings.json"
        store = JsonStore(path)
        store.write({"autoSync": True})
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(TypeError):
            store.write({"bad": object()})
        self.assertEqual(store.read({}), {"autoSync": True})
        self.assertEqual(list(path.parent.iterdir()), [path])
        path.write_bytes(b"\xff")
        self.assertEqual(store.read({}), {})

    def test_private_storage_does_not_modify_linked_files(self):
        other = self.home / "other"
        other.write_text('{"autoSync": true, "id": "other"}')
        original = other.read_bytes()
        path = self.settings.store.path
        path.parent.mkdir()
        path.symlink_to(other)
        self.assertFalse(self.settings.get()["autoSync"])
        with self.assertRaises(SyncError):
            self.settings.update({"autoSync": False})
        self.assertTrue(path.is_symlink())
        for link in (lambda: self.history.path.symlink_to(other), lambda: os.link(other, self.history.path)):
            link()
            self.assertEqual(self.history.list(), [])
            with self.assertRaises(SyncError):
                self.history.append({"id": "new"})
            self.history.path.unlink()
        self.assertEqual(other.read_bytes(), original)

    def test_history_contains_only_activity_summary(self):
        self.history.append({
            "id": "example", "status": "success", "mode": "merge", "downloadUrl": "/api/packages/" + "a" * 32 + ".crsync",
            "source": {"accountId": "source", "accountKey": "Claude/source", "email": "private@example.test"},
            "target": {"profileId": "team", "session_dir": "private-path"},
            "context": {"memoryFileCount": 2, "projectRoots": ["/private-project"]},
            "counts": {"added": 3, "retained": 4, "other": "private-id"},
            "password": "private-password", "remainingPlan": {"sessions": ["private-title" * 90000]},
            "stoppedBackends": [{"pid": "private-pid"}],
        })
        self.assertEqual(self.history.path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(b"private", self.history.path.read_bytes())
        item = self.history.list()[0]
        self.assertEqual(item["context"], {"memoryFileCount": 2})
        self.assertEqual(item["counts"], {"added": 3, "retained": 4})
        self.assertEqual(item["mode"], "merge")
        self.assertEqual(item["target"], {"profileId": "team"})
        self.assertEqual(item["downloadUrl"], "/api/packages/" + "a" * 32 + ".crsync")

    def test_history_reads_large_legacy_events_and_torn_tail(self):
        old = json.dumps({"id": "previous", "remainingPlan": ["会话" * 70000]}, ensure_ascii=False)
        path = self.history.path
        path.write_bytes(b'{"id":"old"}\n\xff\n' + old.encode() + b'\n{"id":')
        before = path.read_bytes()
        self.history.append({"id": "new"})
        self.assertTrue(path.read_bytes().startswith(before))
        self.assertEqual(self.history.list(2), [{"id": "new"}, {"id": "previous"}])
        self.assertEqual(self.history.list()[-1], {"id": "old"})
        self.assertEqual(self.history.list(0), [])

    def test_history_reads_latest_without_loading_the_whole_log(self):
        path = self.history.path
        path.write_bytes(b"x" * (1024 * 1024) + b'\n{"id":"newest"}')
        with path.open("rb") as fh, patch.object(Path, "open", return_value=fh), patch.object(
            fh, "read", wraps=fh.read
        ) as read:
            self.assertEqual(self.history.list(1), [{"id": "newest"}])
            self.assertEqual(read.call_count, 1)
            self.assertLess(read.call_args.args[0], 1024 * 1024)


class JobFixture(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.fixture = Fixture(self.home / "mac")
        self.layout = self.fixture.layout
        self.jobs = JobManager(self.layout, self.history)

    def wait(self, job_id):
        end = time.monotonic() + 5
        while time.monotonic() < end:
            job = self.jobs.get(job_id)
            if job and job["status"] in ("success", "warning", "failed"):
                return job
            time.sleep(0.005)
        self.fail("Job did not reach a terminal state")


class JobTests(JobFixture):
    @patch("claude_recent_sync.workflow.target_backend_processes", return_value=[])
    def test_automatic_job_retains_unique_target_and_pauses_on_newer_progress(self, _processes):
        target = self.fixture.target
        existing = target.session_dir / "local_other.json"
        original = existing.read_bytes()

        def merge():
            return self.wait(self.jobs.start_sync(source_value="account-a", target_value="account-b",
                                                  automatic=True, settle_delay=0))

        first = merge()
        self.assertEqual(first["status"], "success", first["error"])
        self.assertEqual(first["result"]["targetCountAfter"], 2)
        self.assertEqual(existing.read_bytes(), original)
        event = self.history.list()[0]
        self.assertEqual(event["mode"], "merge")
        self.assertEqual(event["counts"]["retained"], 1)
        self.assertEqual(event["counts"]["targetAhead"], 0)
        self.assertEqual(event["source"]["accountKey"], "Claude/account-a")
        self.fixture.index(target, "main", "newer", "New local work", 50)
        latest = target.session_dir / "local_main.json"
        previous = latest.read_bytes()
        second = merge()
        self.assertEqual(second["status"], "failed")
        self.assertIn("手动核对", second["error"])
        self.assertEqual(latest.read_bytes(), previous)

    def test_history_disk_error_does_not_mask_result_or_block_later_jobs(self):
        def fail(progress):
            progress("write", "写入", "running")
            raise SyncError("写入中止")

        with patch.object(self.history, "append", side_effect=OSError("full")):
            success = self.wait(self.jobs.start_task("sync", lambda _: {"targetCountAfter": 3}))
            failure = self.wait(self.jobs.start_task("sync", fail))
        self.assertEqual(success["status"], "success")
        self.assertEqual(success["result"]["targetCountAfter"], 3)
        self.assertIn("historyError", success)
        self.assertEqual(failure["error"], "写入中止")
        self.assertEqual(failure["steps"][0]["state"], "failed")
        self.assertEqual(self.wait(self.jobs.start_task("restore", lambda _: {}))["status"], "success")
        self.assertEqual(len(self.history.list()), 1)

    def test_no_or_invalid_result_never_leaves_a_job_running(self):
        for value in (None, {"status": "queued"}, {"status": "failed", "error": "任务失败"}):
            self.assertEqual(self.wait(self.jobs.start_task("sync", lambda _, result=value: result))["status"], "failed")
            self.assertIsNone(self.jobs.running_id)

    def test_single_job_and_recovery_after_worker_start_error(self):
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("launch failed")):
            with self.assertRaises(SyncError):
                self.jobs.start_task("sync", lambda _: {})
        self.assertIsNone(self.jobs.running_id)
        event = threading.Event()
        job_id = self.jobs.start_task("export", lambda _: {"finished": event.wait(5)})
        try:
            with self.assertRaises(SyncError):
                self.jobs.start_restore(backup_id="ignored")
            self.assertEqual(self.jobs.latest()["id"], job_id)
        finally:
            event.set()
        self.assertEqual(self.wait(job_id)["status"], "success")

    def test_bounded_cache_and_reconnect_after_restart(self):
        self.jobs.MAX_JOBS = 1
        download = "/api/packages/" + "a" * 32 + ".crsync"
        package = self.home / "exports" / Path(download).name
        write(package, "encrypted bundle placeholder")
        job_id = self.jobs.start_task("export", lambda _: {"downloadUrl": download, "remainingPlan": {"sessions": []}})
        self.assertNotIn("remainingPlan", self.wait(job_id)["result"])
        fail_id = self.jobs.start_task("import", lambda _: {"status": "failed", "error": "打开失败"})
        self.wait(fail_id)
        self.assertEqual(len(self.jobs.jobs), 1)
        self.assertEqual(self.jobs.get(job_id)["result"]["downloadUrl"], download)
        restarted = JobManager(self.layout, self.history)
        self.assertEqual(restarted.get(job_id)["status"], "success")
        self.assertTrue(restarted.get(job_id)["result"]["downloadAvailable"])
        package.unlink()
        self.assertFalse(restarted.get(job_id)["result"]["downloadAvailable"])
        self.assertNotIn("downloadUrl", restarted.get(job_id)["result"])
        self.assertEqual(restarted.get(fail_id)["error"], "打开失败")
        self.assertIsNone(restarted.get("missing"))


class WatcherTests(JobFixture):
    """Drive individual polls and a fake workflow, never a real background watcher."""

    def setUp(self):
        super().setUp()
        self.login = self.layout.claude_dir / "cowork-enabled-cli-ops.json"
        self.config = self.layout.claude_dir / "claude_desktop_config.json"
        self.settings.update({"autoSync": True, "lastActiveAccountId": "stale-account"})
        self.watcher = AutoSyncWatcher(self.layout, self.jobs, self.settings)
        self.poll = self.watcher._tick
        workflow = patch("claude_recent_sync.server.run_sync_workflow")
        self.run_sync = workflow.start()
        self.run_sync.side_effect = lambda *args, **kwargs: {"status": "success"}
        self.addCleanup(workflow.stop)

    def observe(self, account):
        write(self.login, {"ownerAccountId": account})
        self.poll()

    def test_only_a_stable_switch_while_enabled_can_start_a_merge(self):
        self.poll()
        self.poll()
        self.assertEqual(self.settings.get()["lastActiveAccountId"], "account-b")
        self.observe("account-a")
        self.observe("account-b")
        self.observe(None)
        self.observe("account-a")
        self.assertIsNone(self.jobs.latest())
        self.poll()
        job = self.wait(self.watcher.pending[0])
        self.assertEqual(job["status"], "success", job["error"])
        self.run_sync.assert_called_once()
        args, kwargs = self.run_sync.call_args
        self.assertEqual(args[1], self.fixture.target)
        self.assertEqual(args[2], self.fixture.source)
        self.assertFalse(kwargs["delete"])
        self.assertTrue(kwargs["automatic"])
        self.assertEqual(job["result"]["mode"], "merge")
        self.assertEqual(job["result"]["target"]["accountKey"], "Claude/account-a")
        self.observe(None)  # Finish bookkeeping even when logged out.
        self.assertIsNone(self.watcher.pending)
        self.assertEqual(self.settings.get()["lastAutoSyncAt"], job["completedAt"])
        self.assertIsNone(self.settings.get()["lastAutoError"])

    def test_activation_or_mode_change_does_not_replay_a_past_switch(self):
        self.poll()
        self.observe("account-a")
        self.settings.update({"autoSync": False})
        self.poll()
        self.settings.update({"autoSync": True})
        self.observe("account-b")
        self.poll()
        write(self.config, {"deploymentMode": "3p"})
        self.observe("account-a")
        self.poll()
        self.config.write_bytes(b"\xff")
        self.poll()
        write(self.config, {})
        self.poll()
        self.poll()
        self.assertIsNone(self.jobs.latest())

    def test_transient_io_error_does_not_end_polling(self):
        def stop_after_retry(*_):
            if tick.call_count == 2:
                self.watcher.stop()

        with patch.object(self.watcher, "_tick", side_effect=[OSError("busy"), None]) as tick:
            with patch.object(self.watcher.stop_event, "wait", side_effect=stop_after_retry):
                self.watcher._run()
            self.assertEqual(tick.call_count, 2)

    def test_empty_local_agent_profiles_do_not_hide_unique_code_workspace(self):
        for account in ("account-a", "account-b"):
            for profile in ("empty", "another-empty"):
                (self.layout.local_agent_dir / account / profile).mkdir(parents=True)
        self.poll()
        self.observe("account-a")
        self.poll()
        job = self.wait(self.watcher.pending[0])
        self.assertEqual(job["status"], "success", job["error"])
        self.assertEqual(self.run_sync.call_args.args[1:3], (self.fixture.target, self.fixture.source))

    def test_multiple_populated_workspaces_are_not_ranked_by_recency(self):
        other = self.layout.profile_ref("account-a", "another")
        self.fixture.index(other, "new", "new-session", "Other", 3)
        self.poll()
        self.observe("account-a")
        self.poll()
        job = self.wait(self.watcher.pending[0])
        self.assertEqual(job["status"], "failed")
        self.poll()
        self.assertIn("手动", self.settings.get()["lastAutoError"])
        self.assertEqual(self.history.list()[0]["target"]["accountId"], "account-a")
        self.assertIsNone(self.watcher.pending)
        self.run_sync.assert_not_called()

    def test_empty_target_must_have_exactly_one_workspace(self):
        first = self.layout.local_agent_dir / "empty-account" / "team"
        first.mkdir(parents=True)
        target = self.jobs._exact_profile("empty-account", None, source=False)
        self.assertEqual(target.profile_id, "team")
        with self.assertRaises(SyncError):
            self.jobs._exact_profile("empty-account", None, source=True)
        (first.parent / "other").mkdir()
        with self.assertRaises(SyncError):
            self.jobs._exact_profile("empty-account", None, source=False)

    def test_no_prefix_or_alias_fallback_and_no_linked_account(self):
        for account, profile in (("account", None), ("current", None), ("previous", None),
                                 ("account-a", "team"), ("../account-a", None)):
            with self.subTest(account=account, profile=profile), self.assertRaises(SyncError):
                self.jobs._exact_profile(account, profile, source=True)
        (self.layout.code_sessions_dir / "linked").symlink_to(self.fixture.source.session_dir.parent)
        with self.assertRaises(SyncError):
            self.jobs._exact_profile("linked", None, source=True)

    def test_pending_switch_is_not_queued_after_manual_operation(self):
        self.poll()
        self.observe("account-a")
        event = threading.Event()
        job_id = self.jobs.start_task("restore", lambda _: {"finished": event.wait(5)})
        try:
            self.poll()
        finally:
            event.set()
            self.wait(job_id)
        self.poll()
        self.poll()
        self.assertIn("另一个任务", self.settings.get()["lastAutoError"])
        self.run_sync.assert_not_called()

    def test_intervening_restore_or_quick_toggle_cancels_pending_switch(self):
        self.poll()
        self.observe("account-a")
        self.wait(self.jobs.start_task("restore", lambda _: {}))
        self.poll()
        self.assertIn("另一个任务", self.settings.get()["lastAutoError"])
        self.observe("account-b")
        self.settings.update({"autoSync": False})
        self.settings.update({"autoSync": True})
        self.poll()
        self.poll()
        self.run_sync.assert_not_called()

    def test_account_or_setting_change_during_scan_stops_before_writing(self):
        def scenario(step, action):
            def simulate_scan(*_, progress, **__):
                progress("scan", "扫描", "completed")
                action()
                progress(step, "写入前复核", "running")
                return {"status": "success"}
            return simulate_scan

        changes = (
            ("conflicts", lambda: write(self.login, {"ownerAccountId": "account-b"})),
            ("mirror", lambda: self.settings.update({"autoSync": False})),
            ("mirror", lambda: write(self.config, {"deploymentMode": "3p"})),
        )
        for step, action in changes:
            self.run_sync.side_effect = scenario(step, action)
            with self.subTest(step=step):
                self.settings.update({"autoSync": True})
                self.observe("account-b")
                self.observe("account-a")
                self.poll()
                job = self.wait(self.watcher.pending[0])
                self.assertEqual(job["status"], "failed")
                self.assertIn("自动同步", job["error"])
                self.poll()
                self.assertIsNone(self.watcher.pending)

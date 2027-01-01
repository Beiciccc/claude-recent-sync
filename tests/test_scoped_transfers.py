"""Selections limit both the reviewed write set and what leaves this Mac."""

from __future__ import annotations

import json
import tempfile
import unittest
import urllib.error
from pathlib import Path

import test_server
from claude_recent_sync.accounts import project_key
from claude_recent_sync.bundles import export_bundle, open_bundle, validate_manifest
from claude_recent_sync.cli import SyncError, index_hashes, mirror_sessions
from claude_recent_sync.transfers import AccountTransfers
from claude_recent_sync.workflow import restore_backup_workflow
from test_accounts import Fixture, write


PASSWORD = "temporary-migration-password"
SOURCE = "Claude/account-a"
TARGET = "Claude/account-b"
MAIN = "local_main.json"
OTHER = "local_other.json"


class ScopedTransferTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        f = self.f = Fixture(Path(temp.name) / "mac")
        self.transfers = AccountTransfers(f.layout, f.home / "state")
        self.source = f.source.session_dir
        self.target = f.target.session_dir
        # A source entry collides with an existing target entry, but is not selected.
        self.omitted = f.index(f.source, "other", "excluded-session", "Excluded session", 13)
        self.include = f.memory.parent / "source-session.jsonl"
        self.original = index_hashes(self.target)

    def preview(self, names=None):
        return self.transfers.preview(SOURCE, TARGET, source_profile="team-a", selected_indexes=names, mode="merge")

    def run_preview(self, preview, **kwargs):
        return self.transfers.run(preview["planId"], settle_delay=0, **kwargs)

    def test_selection_keeps_unselected_collisions_and_can_be_reset(self):
        source_before = index_hashes(self.source)
        names = [MAIN]
        preview = self.preview(names)
        self.assertEqual(preview["selectedIndexes"], names)
        self.assertEqual(preview["source"]["sessionCount"], 1)
        self.assertEqual(preview["source"]["health"]["indexCount"], 1)
        self.assertEqual(preview["context"]["transcriptCount"], 1)
        self.assertEqual(preview["plan"]["sourceCount"], 1)
        entries = {s["indexName"]: s for s in preview["plan"]["sessions"]}
        self.assertEqual(entries[MAIN]["kind"], "added")
        self.assertEqual(entries[OTHER]["kind"], "retained")
        self.assertIsNone(entries[OTHER]["source"])
        self.assertEqual(preview["plan"]["counts"]["updated"], 0)

        names.append(OTHER)
        preview["selectedIndexes"].clear()
        preview["sourceSessions"].clear()
        result = self.run_preview(preview)
        self.assertEqual(result["targetCountAfter"], 2)
        self.assertEqual(result["sourceCount"], 1)
        self.assertEqual(index_hashes(self.target), self.original | {MAIN: source_before[MAIN]})
        self.assertEqual(index_hashes(self.source), source_before)
        self.assertIsNone(self.run_preview(self.preview([MAIN]))["backup"])
        reset = self.preview()
        self.assertIsNone(reset["selectedIndexes"])
        self.assertEqual(reset["plan"]["counts"]["updated"], 1)
        restore_backup_workflow(self.f.layout, Path(result["backup"]).name)
        self.assertEqual(index_hashes(self.target), self.original)

    def test_bad_entries_remain_visible_in_picker_without_blocking_good_selections(self):
        self.omitted.write_text("not valid JSON")
        write(self.source / "local_corrupt.json", "oops")
        write(self.source / "local_missing.json", {"cliSessionId": "gone"})
        full = self.preview()
        self.assertTrue(full["blockers"])
        self.assertTrue(self.preview([OTHER])["blockers"])
        selected = self.preview([MAIN])
        self.assertEqual(selected["blockers"], [])
        self.assertEqual(selected["sourceSessions"], full["sourceSessions"])
        self.assertNotIn("Historical path", json.dumps(selected["sourceSessions"]))
        entries = {row["indexName"]: row for row in selected["sourceSessions"]}
        self.assertEqual(entries[OTHER]["issue"], "invalid_json")
        self.assertTrue(entries[OTHER]["invalid"])
        self.assertTrue(entries[OTHER]["linked"])
        self.assertEqual(entries["local_corrupt.json"]["issue"], "invalid_index")
        self.assertEqual(entries["local_missing.json"]["issue"], "missing_transcript")
        self.assertFalse(entries["local_missing.json"]["linked"])
        self.assertIsNone(entries["local_missing.json"]["transcriptBytes"])
        self.assertEqual(entries[MAIN]["transcriptBytes"], self.include.stat().st_size)
        self.assertFalse(entries[MAIN]["invalid"])
        self.assertEqual(entries[MAIN]["completedTurns"], 12)
        self.assertEqual(entries[MAIN]["cwd"], str(self.f.project))
        self.assertEqual([row["indexName"] for row in selected["sourceSessions"]][:2], [OTHER, MAIN])
        self.assertEqual(self.run_preview(selected)["status"], "success")

    def test_no_target_is_required_for_source_selection_and_export(self):
        (self.f.layout.claude_dir / "cowork-enabled-cli-ops.json").unlink()
        preview = self.transfers.preview(SOURCE, selected_indexes=[MAIN], mode="merge")
        self.assertIsNone(preview["target"])
        self.assertIsNone(preview["planId"])
        self.assertEqual(preview["selectedIndexes"], [MAIN])
        self.assertEqual(preview["source"]["sessionCount"], 1)
        self.assertEqual(len(preview["sourceSessions"]), 2)

    def test_invalid_or_ambiguous_scopes_cannot_expand_or_delete(self):
        alternate = self.f.layout.profile_ref("account-a", "team-alt")
        self.f.index(alternate, "different", "additional", "Other profile", 4)
        for names in ([], {}, [MAIN, MAIN], [False], [1], [None], [{}], ["/" + MAIN], ["../" + MAIN],
                      ["local_different.json"], ["local_MAIN.json"], [MAIN, "local_unknown.json"], MAIN):
            with self.subTest(names=names), self.assertRaises(SyncError):
                self.preview(names)
        with self.assertRaises(SyncError):
            self.transfers.preview(mode="merge", selected_indexes=[MAIN])
        with self.assertRaises(SyncError):
            self.transfers.preview(SOURCE, TARGET, mode="mirror", selected_indexes=[MAIN])
        with self.assertRaisesRegex(SyncError, "合并模式"):
            self.transfers.preview("package:snapshot", TARGET, mode="merge", selected_indexes=[MAIN])
        scoped = self.f.source.select_indexes([MAIN])
        with self.assertRaisesRegex(SyncError, "合并模式"):
            mirror_sessions(self.f.layout, scoped, self.f.target, dry_run=False, delete=True, allow_empty_source=False)
        self.assertEqual(index_hashes(self.target), self.original)
        self.assertFalse(self.f.layout.backup_root.exists())

    def test_plan_changes_are_detected_before_any_write(self):
        for path in (self.source / MAIN, self.target / OTHER, self.include, self.f.memory / "MEMORY.md"):
            with self.subTest(path=path.name):
                preview = self.preview([MAIN])
                original = path.read_bytes()
                path.write_bytes(original + b" ")
                with self.assertRaisesRegex(SyncError, "已改变"):
                    self.run_preview(preview)
                path.write_bytes(original)
                self.assertEqual(index_hashes(self.target), self.original)
        preview = self.preview([MAIN])
        (self.source / MAIN).unlink()
        with self.assertRaisesRegex(SyncError, "已改变"):
            self.run_preview(preview)
        self.assertEqual(index_hashes(self.target), self.original)
        self.assertFalse(self.f.layout.backup_root.exists())

    def test_newer_workspace_with_identical_name_cannot_redirect_selected_session(self):
        preview = self.preview([MAIN])
        alternate = self.f.layout.profile_ref("account-a", "team-new")
        self.f.index(alternate, "main", "other-workspace", "Wrong workspace", 99)
        self.run_preview(preview)
        self.assertEqual((self.target / MAIN).read_bytes(), (self.source / MAIN).read_bytes())
        self.assertNotEqual((self.target / MAIN).read_bytes(), (alternate.session_dir / MAIN).read_bytes())

    def test_source_change_after_initial_validation_aborts_without_fallback(self):
        def edit(step, label, status, detail):
            if (step, status) == ("mirror", "running"):
                self.f.index(self.f.source, "main", "different-branch", "Must not be written", 23)

        with self.assertRaisesRegex(SyncError, "已改变"):
            self.run_preview(self.preview([MAIN]), progress=edit)
        self.assertEqual(index_hashes(self.target), self.original)
        self.assertFalse(self.f.layout.backup_root.exists())

    def test_selected_export_excludes_neighbors_and_includes_memory_and_linked_data(self):
        f = self.f
        include_root = f.memory.parent
        write(include_root / "source-session/subagents/agent-z.jsonl", {"type": "user"})
        write(include_root / "excluded-session/tool-results/log.txt", "private")
        write(include_root / "excluded-session/tool-results/source-session/secret", "unrelated")
        write(f.home / ".claude/file-history/excluded-session/item", "private")
        write(f.home / ".claude/file-history/source-session/item", "linked")
        f.project = f.home / "unselected-project"
        f.index(f.source, "elsewhere", "private-session", "Other project", 1)
        write(f.layout.projects_dir / project_key(str(f.project)) / "memory/other.md", "unselected")
        # Broken unrelated data in the same project is not an export blocker.
        self.omitted.write_text("broken")
        output = f.home / "one.crsync"
        export_bundle(f.layout, f.source, output, PASSWORD, include_global=False, selected_indexes=[MAIN])
        folder = f.home / "opened"
        manifest = open_bundle(output, folder, PASSWORD)
        self.assertEqual(manifest["indexCount"], 1)
        self.assertEqual(manifest["context"]["memoryFileCount"], 1)
        self.assertEqual(manifest["context"]["projectCount"], 1)
        self.assertEqual(manifest["context"]["transcriptCount"], 1)
        self.assertEqual({row["path"] for row in manifest["files"]}, {
            "indexes/" + MAIN,
            "file-history/source-session/item",
            f"projects/{include_root.name}/source-session.jsonl",
            f"projects/{include_root.name}/source-session/subagents/agent-z.jsonl",
            f"projects/{include_root.name}/memory/MEMORY.md",
        })
        self.assertEqual(list(index_hashes(folder / "indexes")), [MAIN])

    def test_export_fails_if_selected_index_changes_midway(self):
        def change(key, label, state, detail):
            if (key, state) == ("scan", "completed"):
                self.f.index(self.f.source, "main", "new", "Modified while exporting", 25)

        output = self.f.home / "one.crsync"
        with self.assertRaises(SyncError):
            export_bundle(self.f.layout, self.f.source, output, PASSWORD, selected_indexes=[MAIN], progress=change)
        self.assertFalse(output.exists())

    def test_scope_notice_survives_reopening_without_forcing_import_mode(self):
        for name, selection in (("partial", [MAIN]), ("full", None)):
            output = self.f.home / (name + ".crsync")
            export_bundle(self.f.layout, self.f.source, output, PASSWORD, selected_indexes=selection)
            data = open_bundle(output, self.transfers.state_dir / "imports" / name, PASSWORD)
            scoped = selection is not None
            self.assertIs(data.get("partialExport", False), scoped)
            with self.assertRaises(SyncError):
                validate_manifest(data | {"partialExport": "true"})
            service = AccountTransfers(self.f.layout, self.transfers.state_dir)
            key = "package:" + name
            for mode in ("merge", "mirror"):
                preview = service.preview(key, TARGET, mode=mode)
                account = next(row for row in preview["accounts"] if row["key"] == key)
                self.assertIs(account["partialExport"], scoped)
                self.assertIs(preview["source"]["partialExport"], scoped)
                self.assertIsNone(preview["selectedIndexes"])
                self.assertEqual(preview["sourceSessions"], [])
                self.assertEqual(preview["mode"], mode)
                self.assertFalse(preview["blockers"])
            with self.assertRaises(SyncError):
                service.preview(key, TARGET, mode="merge", selected_indexes=[MAIN])


class SelectionHttpTests(unittest.TestCase):
    setUp = test_server.ServerTests.setUp
    tearDown = test_server.ServerTests.tearDown
    request = test_server.ServerTests.request
    post = test_server.ServerTests.post
    wait_job = test_server.ServerTests.wait_job

    def test_post_preview_and_export_share_scope(self):
        self.fixture.index(self.fixture.source, "other", "ignored", "Omit", 18)
        body = {"source": SOURCE, "sourceProfile": "team-a", "selectedIndexes": [MAIN], "includeGlobal": False}
        options = {"target": TARGET, "targetProfile": "team-b", "mode": "merge", "mappings": {}}
        state = self.post("/api/preview", body | options)
        self.assertEqual(state["selectedIndexes"], [MAIN])
        self.assertEqual(state["csrfToken"], self.context.csrf_token)
        self.assertEqual(len(state["sourceSessions"]), 2)
        self.assertEqual(state["plan"]["counts"]["retained"], 1)
        self.assertEqual(state["plan"]["counts"]["updated"], 0)
        reset = self.post("/api/preview", body | options | {"selectedIndexes": None})
        self.assertEqual(reset["plan"]["counts"]["updated"], 1)
        self.assertIsNone(reset["selectedIndexes"])

        before = index_hashes(self.fixture.target.session_dir)
        exported = self.wait_job(self.post("/api/packages/export", body | {"password": PASSWORD})["jobId"])
        opened = open_bundle(Path(exported["result"]["packagePath"]), self.fixture.home / "opened", PASSWORD)
        self.assertEqual(opened["indexCount"], 1)
        self.assertEqual([item["path"] for item in opened["files"] if item["path"].startswith("indexes/")],
                         ["indexes/" + MAIN])
        self.assertEqual(index_hashes(self.fixture.target.session_dir), before)
        self.assertNotIn(MAIN, self.context.history.path.read_text())

    def test_unauthenticated_or_malformed_requests_are_rejected_without_jobs(self):
        with self.assertRaises(urllib.error.HTTPError) as err:
            self.request("/api/preview", b"{}", {"Content-Type": "application/json"})
        self.assertEqual(err.exception.code, 403)
        for names in ([], "all", [MAIN, MAIN], [MAIN, "missing"]):
            for route, extra in (("/api/preview", {}), ("/api/packages/export", {"password": PASSWORD})):
                with self.subTest(route=route, names=names), self.assertRaises(urllib.error.HTTPError) as error:
                    self.post(route, {"source": SOURCE, "selectedIndexes": names} | extra)
                self.assertEqual(error.exception.code, 400)
        for body in ({"source": SOURCE, "selectedIndexes": [MAIN], "mode": "mirror"},
                     {"mode": []}, {"sourceProfile": []}, {"includeGlobal": 1}, {"mappings": []},
                     {"mappings": {"bad": []}}, {"source": SOURCE, "selectedIndex": [MAIN]}):
            with self.subTest(body=body), self.assertRaises(urllib.error.HTTPError) as error:
                self.post("/api/preview", body)
            self.assertEqual(error.exception.code, 400)
        with self.assertRaises(urllib.error.HTTPError):
            self.request("/api/state?source=Claude/account-a&selectedIndexes=local_main.json")
        with self.assertRaises(urllib.error.HTTPError):
            self.post("/api/sync", {"planId": "obsolete", "selectedIndexes": [MAIN]})
        self.assertIsNone(self.context.jobs.latest())

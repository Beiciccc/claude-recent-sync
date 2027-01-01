"""Existing Claude project memory may outlive every Desktop index."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from claude_recent_sync import project_paths
from claude_recent_sync.accounts import project_key
from claude_recent_sync.bundles import export_bundle, open_bundle
from claude_recent_sync.transfers import AccountTransfers, MappingIssue
from test_accounts import Fixture, write


class UnindexedProjectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.local = Fixture(self.root / "mac")
        self.layout = self.local.layout
        self.owner = self.local.home / "项目甲"
        self.other = self.local.home / "项目乙"
        self.owner.mkdir()
        self.other.mkdir()
        self.assertEqual(project_key(str(self.owner)), project_key(str(self.other)))
        self.project = self.layout.projects_dir / project_key(str(self.owner))
        self.transcript = self.project / "old.jsonl"
        self.note = self.project / "memory" / "retain.md"
        write(self.note, "Original note")

    def conflicts(self, target):
        return project_paths.colliding_targets(self.layout, [{"target": str(target)}])

    def test_preview_and_application_protect_a_transcript_created_after_preview(self):
        remote = Fixture(self.root / "remote")
        remote.index(remote.source, "main", "migrated", "New account", 2)
        output = self.root / "work.crsync"
        password = "temporary-test-password"
        state = self.root / "state"
        export_bundle(remote.layout, remote.source, output, password)
        open_bundle(output, state / "imports/package", password)
        service = AccountTransfers(self.layout, state)
        options = dict(source_key="package:package", target_key="Claude/account-b",
                       mappings={str(remote.project): str(self.other)}, mode="merge")
        original = service.preview(**options)
        self.assertFalse(original["blockers"])
        self.assertEqual(original["memoryPlan"]["counts"]["deleted"], 1)
        write(self.transcript, '\ufeff{"type":"header"}\r\n\n' + json.dumps({"type": "user", "cwd": str(self.owner)}))
        with self.assertRaises(MappingIssue):
            service.run(original["planId"], settle_delay=0)
        preview = service.preview(**options)
        self.assertTrue(preview["mappingError"])
        self.assertIsNone(preview["planId"])
        self.assertEqual(preview["missingPaths"], [str(self.other)])
        self.assertEqual(preview["projectMappings"][0]["source"], str(remote.project))
        self.assertEqual(self.note.read_text(), "Original note")
        self.assertFalse(self.layout.backup_root.exists())
        options["mappings"][str(remote.project)] = str(self.owner)
        self.assertFalse(service.preview(**options)["blockers"])

    def test_origin_identifies_a_worktree_and_same_directory_alias_is_safe(self):
        tree = self.owner / ".worktrees/topic"
        tree.mkdir(parents=True)
        write(self.transcript, {"cwd": str(tree), "originCwd": str(self.owner)})
        alias = self.owner.with_name("项目丙")
        alias.symlink_to(self.owner, target_is_directory=True)
        self.assertEqual(self.conflicts(self.other), [str(self.other)])
        for target in (self.owner, alias, tree):
            self.assertFalse(self.conflicts(target))

    def test_a_later_shell_directory_and_nested_user_content_do_not_identify_a_project(self):
        for rows in (
            [{"message": {"cwd": str(self.owner)}}],
            [{"cwd": str(self.other)}, {"cwd": str(self.owner)}],
            [{"cwd": str(self.local.project)}, {"cwd": str(self.owner)}],
            [{"cwd": str(self.owner), "isSidechain": True}],
            [{"cwd": "../../not-a-project"}],
            [{"cwd": 35}, {"originCwd": None}],
        ):
            with self.subTest(rows=rows):
                write(self.transcript, "\n".join(json.dumps(row) for row in rows))
                self.assertFalse(self.conflicts(self.other))

    def test_changed_header_invalidates_the_cache_even_with_same_size_and_mtime(self):
        write(self.transcript, {"cwd": str(self.other)})
        previous = self.transcript.stat()
        self.assertEqual(self.conflicts(self.other), [])
        write(self.transcript, {"cwd": str(self.owner)})
        self.assertEqual(self.transcript.stat().st_size, previous.st_size)
        os.utime(self.transcript, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        self.assertEqual(self.conflicts(self.other), [str(self.other)])

    def test_a_missing_spelling_alone_does_not_block_a_renamed_project(self):
        write(self.transcript, {"cwd": str(self.owner)})
        self.owner.rmdir()
        self.assertFalse(self.conflicts(self.other))

    def test_only_top_level_unindexed_regular_files_in_the_selected_store_are_probed(self):
        rooted = {"type": "user", "cwd": str(self.owner)}
        for path in (
            self.layout.projects_dir / "other" / "unrelated.jsonl",
            self.project / "agent-subtask.jsonl",
            self.project / ".hidden.jsonl",
            self.project / "memory/change.jsonl",
            self.project / "old/tool-results/value.jsonl",
            self.project / "old/subagents/a.jsonl",
        ):
            write(path, rooted)
        target = self.project / "other-data"
        write(target, rooted)
        (self.project / "link.jsonl").symlink_to(target)
        os.mkfifo(self.project / "pipe.jsonl")
        write(self.transcript, {"cwd": str(self.owner)})
        write(self.local.source.session_dir / "local_old.json",
              {"cliSessionId": "old", "cwd": str(self.other)})
        # The index is authoritative when the project has since moved.
        with patch.object(project_paths, "_header_projects", wraps=project_paths._header_projects) as inspect:
            self.assertFalse(self.conflicts(self.other))
            inspect.assert_not_called()
            (self.local.source.session_dir / "local_old.json").unlink()
            self.assertEqual(self.conflicts(self.other), [str(self.other)])
            self.assertEqual([call.args[0] for call in inspect.call_args_list], [self.transcript])

    def test_rows_and_bytes_are_bounded_and_an_unknown_header_does_not_assign_ownership(self):
        line = json.dumps({"cwd": str(self.owner)})
        write(self.transcript, "{}\n" * project_paths._HEADER_ROWS + line)
        self.assertFalse(self.conflicts(self.other))
        # Record at the end of a large sparse file must not trigger a deep scan.
        with self.transcript.open("wb") as stream:
            stream.seek(128 * 1024 * 1024)
            stream.write(b"\n" + line.encode())
        self.assertFalse(self.conflicts(self.other))

    def test_inaccessible_header_requests_recheck_instead_of_guessing_ownership(self):
        write(self.transcript, {"cwd": str(self.owner)})
        with patch.object(project_paths, "_header_projects", side_effect=PermissionError("synthetic")):
            with self.assertRaisesRegex(project_paths.SyncError, "检查权限"):
                self.conflicts(self.other)

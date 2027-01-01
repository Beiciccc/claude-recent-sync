from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from claude_recent_sync.accounts import project_key
from claude_recent_sync.bundles import export_bundle, open_bundle
from claude_recent_sync.cli import ClaudeLayout, SyncError
from claude_recent_sync.project_paths import colliding_targets
from claude_recent_sync.transfers import AccountTransfers, MappingIssue
from test_accounts import Fixture, write


PASSWORD = "synthetic-collision-test"


class ProjectPathTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.local = Fixture(self.root / "new")
        self.layout = self.local.layout
        self.owner = self.local.home / "Desktop" / "项目甲"
        self.mapped = self.owner.with_name("项目乙")
        self.owner.mkdir()
        self.mapped.mkdir()
        self.assertEqual(project_key(str(self.owner)), project_key(str(self.mapped)))
        self.memory = self.layout.projects_dir / project_key(str(self.owner)) / "memory" / "only-for-a.md"
        write(self.memory, "Do not remove this note.")
        self.state = self.root / "state"
        self.service = AccountTransfers(self.layout, self.state)

    def add_index(self, project, *, owner=None, third=False, origin=None):
        layout = self.layout
        if third:
            layout = ClaudeLayout(layout.claude_dir.with_name("Claude-3p"), layout.projects_dir)
        profile = owner or layout.profile_ref("account-c", "team-c")
        write(profile.session_dir / "local_other_project.json", {
            "title": "Another project", "cliSessionId": "other-project",
            "cwd": str(project), "originCwd": str(origin or project),
        })
        write(layout.projects_dir / project_key(str(project)) / "other-project.jsonl",
              {"type": "user", "cwd": str(project)})

    def package(self):
        remote = Fixture(self.root / "old")
        remote.index(remote.source, "main", "incoming", "Selected work", 9)
        self.source_project = str(remote.project)
        output = self.root / "work.crsync"
        export_bundle(remote.layout, remote.source, output, PASSWORD)
        open_bundle(output, self.state / "imports/snapshot", PASSWORD)

    def preview(self, target):
        return self.service.preview("package:snapshot", "Claude/account-b",
                                    mappings={self.source_project: str(target)}, mode="merge")

    def conflicts(self, target):
        return colliding_targets(self.layout, [{"target": str(target)}])

    def test_unrelated_workspaces_in_both_deployments_protect_existing_notes(self):
        self.package()
        self.add_index(self.owner)
        for third in (False, True):
            with self.subTest(third=third):
                if third:
                    (self.layout.profile_ref("account-c", "team-c").session_dir /
                     "local_other_project.json").unlink()
                    # The deployment appeared after the service started.
                    self.add_index(self.owner, third=True)
                with patch("claude_recent_sync.transfers.materialize_file") as stage:
                    preview = self.preview(self.mapped)
                    stage.assert_not_called()
                self.assertTrue(preview["mappingError"])
                self.assertIsNone(preview["planId"])
                self.assertIn("其他项目", preview["blockers"][0])
                self.assertEqual(preview["missingPaths"], [str(self.mapped)])
                self.assertEqual(preview["projectMappings"][0]["source"], self.source_project)
                self.assertEqual(preview["projectMappings"][0]["target"], str(self.mapped))
                self.assertFalse(self.layout.backup_root.exists())
                self.assertEqual(self.memory.read_text(), "Do not remove this note.")
        # Selecting the actual project is valid and its memory operations become visible.
        correct = self.preview(self.owner)
        self.assertFalse(correct["blockers"])
        self.assertEqual(correct["memoryPlan"]["counts"]["deleted"], 1)

    def test_changing_to_a_non_colliding_name_preserves_the_original_project(self):
        self.package()
        self.add_index(self.owner, third=True)
        self.assertTrue(self.preview(self.mapped)["mappingError"])
        destination = self.mapped.with_name("Project B 新目录")
        destination.mkdir()
        corrected = self.preview(destination)
        self.assertFalse(corrected["blockers"])
        result = self.service.run(corrected["planId"], settle_delay=0)
        self.assertEqual(result["status"], "success")
        self.assertEqual(self.memory.read_text(), "Do not remove this note.")
        imported = self.layout.projects_dir / project_key(str(destination)) / "memory" / "MEMORY.md"
        self.assertTrue(imported.is_file())

    def test_conflict_discovered_since_preview_stops_before_commit(self):
        self.package()
        preview = self.preview(self.mapped)
        self.assertFalse(preview["blockers"])
        self.add_index(self.owner, third=True)
        with self.assertRaises(MappingIssue):
            self.service.run(preview["planId"], settle_delay=0)
        self.assertFalse(self.layout.backup_root.exists())
        self.assertEqual(self.memory.read_text(), "Do not remove this note.")

    def test_old_origin_of_a_worktree_is_in_scope_but_other_projects_are_not(self):
        worktree = self.owner / ".worktrees" / "new branch"
        worktree.mkdir(parents=True)
        self.add_index(worktree, origin=self.owner)
        self.assertEqual(self.conflicts(self.mapped), [str(self.mapped)])
        self.assertEqual(self.conflicts(self.owner), [])
        self.assertEqual(self.conflicts(worktree), [])
        self.assertEqual(self.conflicts(self.local.project), [])
        self.assertEqual(self.conflicts(self.owner.with_name("Project A")), [])

    def test_equal_keys_from_spaces_and_punctuation_also_conflict(self):
        space = self.owner.with_name("My Project")
        dash = self.owner.with_name("My-Project")
        space.mkdir()
        dash.mkdir()
        self.add_index(space)
        self.assertEqual(self.conflicts(dash), [str(dash)])
        self.assertEqual(self.conflicts(space), [])

    def test_symlink_alias_to_same_directory_is_not_a_conflict(self):
        alias = self.owner.with_name("项目丙")
        alias.symlink_to(self.owner, target_is_directory=True)
        self.add_index(self.owner)
        self.assertEqual(self.conflicts(alias), [])
        self.package()
        self.assertFalse(self.preview(alias)["blockers"])

    def test_stale_indexes_still_identify_their_original_project(self):
        self.add_index(self.owner)
        self.owner.rmdir()
        (self.memory.parent.parent / "other-project.jsonl").unlink()
        self.assertEqual(self.conflicts(self.mapped), [str(self.mapped)])

    def test_export_rejects_ambiguous_ownership_even_for_a_single_selected_index(self):
        f = self.local
        f.project = self.mapped
        f.index(f.source, "main", "main-mapped", "Selected", 10)
        self.add_index(self.owner, owner=f.source)
        for selected in (None, ["local_main.json"]):
            with self.subTest(selected=selected):
                output = self.root / "ambiguous.crsync"
                with self.assertRaisesRegex(SyncError, "共用同一记忆目录"):
                    export_bundle(self.layout, f.source, output, PASSWORD, selected_indexes=selected)
                self.assertFalse(output.exists())

    def test_export_detects_new_cross_deployment_conflict_while_packing(self):
        f = self.local
        f.project = self.mapped
        f.index(f.source, "main", "main-mapped", "Selected", 10)
        output = self.root / "changed.crsync"

        def add_conflict(key, label, state, detail):
            if key == "package" and state == "running":
                self.add_index(self.owner, third=True)

        with self.assertRaisesRegex(SyncError, "共用同一记忆目录"):
            export_bundle(self.layout, f.source, output, PASSWORD, progress=add_conflict)
        self.assertFalse(output.exists())

    def test_export_keeps_resolvable_aliases_and_separate_worktree_memory(self):
        alias = self.owner.with_name("项目丙")
        alias.symlink_to(self.owner, target_is_directory=True)
        f = self.local
        f.project = self.owner
        f.index(f.source, "main", "main-owner", "Selected", 10)
        self.add_index(alias, third=True)
        worktree = self.owner / ".worktrees" / "a space"
        worktree.mkdir(parents=True)
        write(self.layout.projects_dir / project_key(str(worktree)) / "memory" / "worktree.md", "branch")
        path = f.source.session_dir / "local_main.json"
        write(path, json.loads(path.read_text()) | {"cwd": str(worktree)})
        output = self.root / "unambiguous.crsync"
        export_bundle(self.layout, f.source, output, PASSWORD)
        data = open_bundle(output, self.root / "unpacked", PASSWORD)
        self.assertEqual({row["cwd"] for row in data["roots"]}, {str(worktree), str(self.owner)})
        self.assertEqual(data["context"]["memoryFileCount"], 2)

    def test_unindexed_prior_branch_cannot_merge_a_different_project(self):
        f = self.local
        f.project = self.mapped
        transcript = f.index(f.source, "main", "new-branch", "Selected", 10)
        path = f.source.session_dir / "local_main.json"
        write(path, json.loads(path.read_text()) | {"priorCliSessionIds": ["previous-branch"]})
        write(transcript.parent / "previous-branch.jsonl",
              '{"type":"progress"}\n' + json.dumps({"type": "user", "cwd": str(self.owner)}))
        output = self.root / "bad-branch.crsync"
        with self.assertRaisesRegex(SyncError, "关联会话.*共用同一记忆目录"):
            export_bundle(self.layout, f.source, output, PASSWORD)
        self.assertFalse(output.exists())

    def test_legacy_branch_without_a_cwd_does_not_preempt_later_metadata(self):
        f = self.local
        path = f.source.session_dir / "local_main.json"
        write(path, json.loads(path.read_text()) | {"priorCliSessionIds": ["legacy", "recent"]})
        write(self.memory.parent.parent / "legacy.jsonl", {"type": "old-schema"})
        write(self.memory.parent.parent / "recent.jsonl", {"type": "user", "cwd": str(self.owner)})
        output = self.root / "legacy.crsync"
        export_bundle(self.layout, f.source, output, PASSWORD)
        data = open_bundle(output, self.root / "legacy", PASSWORD)
        self.assertEqual({row["cwd"] for row in data["roots"]}, {str(self.owner), str(f.project)})

    def test_later_shell_directory_is_not_used_as_the_transcript_project(self):
        f = self.local
        f.project = self.owner
        transcript = f.index(f.source, "main", "active", "Selected", 10)
        with transcript.open("a") as data:
            data.write(json.dumps({"cwd": str(self.mapped), "type": "progress"}) + "\n")
        output = self.root / "later-shell.crsync"
        export_bundle(self.layout, f.source, output, PASSWORD)
        data = open_bundle(output, self.root / "later-shell", PASSWORD)
        self.assertEqual([row["cwd"] for row in data["roots"]], [str(self.owner)])

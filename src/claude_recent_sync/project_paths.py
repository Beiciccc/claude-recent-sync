"""Prevent distinct projects from silently sharing a flattened Claude storage key."""

from __future__ import annotations

from pathlib import Path

from .accounts import AccountCatalog, project_key
from .cli import ClaudeLayout, SyncError, index_metadata


def _same_project(left: str, right: str) -> bool:
    if left == right:
        return True
    try:
        # Covers symlinks, case variants on default macOS volumes and paths
        # whose stored Unicode spelling differs from the file system spelling.
        return Path(left).samefile(right)
    except (OSError, ValueError):
        try:
            return Path(left).resolve() == Path(right).resolve()
        except (OSError, ValueError, RuntimeError):
            return False


def _indexed_projects(layout: ClaudeLayout):
    # Every account and both deployments use the same .claude/projects store.
    # Look only at index metadata, even for old indexes with missing transcripts.
    for deployment in AccountCatalog(layout).layouts.values():
        for account in deployment.account_ids():
            for profile in deployment.profile_ids_for_account(account):
                ref = deployment.profile_ref(account, profile)
                for path in ref.index_paths():
                    index = index_metadata(path)
                    for field in ("cwd", "originCwd"):
                        value = index.get(field)
                        if isinstance(value, str) and value.startswith("/"):
                            yield value


def _conflicts(layout: ClaudeLayout, projects: dict[str, str]) -> list[str]:
    claimed = {key.casefold(): cwd for key, cwd in projects.items()}
    conflicts = set()
    for known in set(_indexed_projects(layout)):
        requested = claimed.get(project_key(known).casefold())
        if requested and not _same_project(requested, known):
            conflicts.add(requested)
    return sorted(conflicts)


def colliding_targets(layout: ClaudeLayout, project_paths: list[dict]) -> list[str]:
    """Return mapped paths that would write to another local project's store."""
    return _conflicts(layout, {project_key(row["target"]): row["target"] for row in project_paths})


def record_transcript_project(projects: dict[str, str], key: str, cwd: str) -> None:
    """A linked branch may be the only evidence identifying its original directory."""
    existing = projects.setdefault(key, cwd)
    if not _same_project(existing, cwd):
        raise SyncError("关联会话来自不同项目，但共用同一记忆目录。请先核对来源路径。")


def check_export_projects(layout: ClaudeLayout, projects: dict[str, str]) -> None:
    """A partial export must not copy a different workspace's shared memory."""
    if _conflicts(layout, projects):
        raise SyncError("不同来源项目共用同一记忆目录，无法确定文件归属。请先核对本机项目路径。")

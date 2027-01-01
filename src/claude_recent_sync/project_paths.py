"""Prevent distinct projects from silently sharing a flattened Claude storage key."""

from __future__ import annotations

import json
import os
import stat
from functools import lru_cache
from pathlib import Path

from .accounts import AccountCatalog, project_key
from .cli import ClaudeLayout, SyncError, _open_regular, file_stamp, index_metadata

# Some Desktop projects outlive all of their local indexes. Only consult the
# start of a primary transcript in a directory this migration would touch.
_HEADER_BYTES = 256 * 1024
_HEADER_ROWS = 64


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


def _project_fields(record: dict) -> tuple[str, ...]:
    return tuple(value for value in (record.get("cwd"), record.get("originCwd"))
                 if isinstance(value, str) and value.startswith("/") and "\x00" not in value
                 and ".." not in Path(value).parts)


def _indexed_projects(layout: ClaudeLayout):
    # Every account and both deployments use the same .claude/projects store.
    for deployment in AccountCatalog(layout).layouts.values():
        for account in deployment.account_ids():
            for profile in deployment.profile_ids_for_account(account):
                ref = deployment.profile_ref(account, profile)
                for path in ref.index_paths():
                    yield index_metadata(path)


@lru_cache(maxsize=2048)
def _header_projects(path: Path, stamp: tuple[int, ...]) -> tuple[str, ...]:
    # No message body is retained. A subsequent shell command may change cwd,
    # so only the first record with project metadata can identify this store.
    remaining = _HEADER_BYTES
    result = ()
    with open(path, "rb", opener=_open_regular) as stream:
        for _ in range(_HEADER_ROWS):
            line = stream.readline(remaining + 1)
            remaining -= len(line)
            if not line or remaining < 0:
                break
            if b'"cwd"' not in line and b'"originCwd"' not in line:
                continue
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(row, dict) or row.get("isSidechain") is True:
                continue
            projects = _project_fields(row)
            if projects:
                result = tuple(cwd for cwd in projects if project_key(cwd).casefold() == path.parent.name.casefold())
                break
        if file_stamp(os.fstat(stream.fileno())) != stamp or file_stamp(path.lstat()) != stamp:
            raise SyncError("目标转录在检查时已改变，请刷新后重试。")
    return result


def _orphan_conflict(root: Path, requested: str, indexed: set[str]) -> bool:
    if root.parent.is_symlink() or root.is_symlink() or not root.is_dir():
        return False
    with os.scandir(root) as entries:
        for entry in entries:
            if (not entry.name.endswith(".jsonl") or entry.name.startswith((".", "agent-"))
                    or entry.name[:-6] in indexed):
                continue
            info = entry.stat(follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                continue
            for known in _header_projects(Path(entry.path), file_stamp(info)):
                # An old spelling alone cannot distinguish a move from a different project.
                if known != requested and Path(known).is_dir() and not _same_project(requested, known):
                    return True
    return False


def _conflicts(layout: ClaudeLayout, projects: dict[str, str], *, check_orphans=False) -> list[str]:
    claimed = {key.casefold(): cwd for key, cwd in projects.items()}
    indexed = set()
    known_paths = set()
    for index in _indexed_projects(layout):
        paths = _project_fields(index)
        known_paths.update(paths)
        if paths and isinstance(index.get("cliSessionId"), str):
            indexed.add(index["cliSessionId"])
    conflicts = set()
    for known in known_paths:
        requested = claimed.get(project_key(known).casefold())
        if requested and not _same_project(requested, known):
            conflicts.add(requested)
    if check_orphans:
        for key, requested in projects.items():
            if requested not in conflicts and _orphan_conflict(layout.projects_dir / key, requested, indexed):
                conflicts.add(requested)
    return sorted(conflicts)


def colliding_targets(layout: ClaudeLayout, project_paths: list[dict]) -> list[str]:
    """Return mapped paths that would write to another local project's store."""
    projects = {project_key(row["target"]): row["target"] for row in project_paths}
    try:
        return _conflicts(layout, projects, check_orphans=True)
    except OSError as exc:
        raise SyncError("无法检查目标项目中的已有记录，请检查权限并刷新后重试。") from exc


def record_transcript_project(projects: dict[str, str], key: str, cwd: str) -> None:
    """A linked branch may be the only evidence identifying its original directory."""
    existing = projects.setdefault(key, cwd)
    if not _same_project(existing, cwd):
        raise SyncError("关联会话来自不同项目，但共用同一记忆目录。请先核对来源路径。")


def check_export_projects(layout: ClaudeLayout, projects: dict[str, str]) -> None:
    """A partial export must not copy a different workspace's shared memory."""
    if _conflicts(layout, projects):
        raise SyncError("不同来源项目共用同一记忆目录，无法确定文件归属。请先核对本机项目路径。")

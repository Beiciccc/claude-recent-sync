"""Inspect cross-workspace references before changing shared conversation files."""

from __future__ import annotations

import dataclasses
from collections import defaultdict
from pathlib import Path

from .cli import (
    ClaudeLayout, ProfileRef, SyncError, file_sha256, file_stamp, index_files, inspect_transcript,
    profile_links, read_session_index,
)


LINK_FIELDS = {"parentSessionId", "forkedFromSessionId", "previousSessionId", "priorSessionIds", "resumeSessionId"}


def transcript_id(relative: str) -> str | None:
    path = Path(relative)
    if (len(path.parts) >= 3 and path.parts[0] == "projects" and path.suffix == ".jsonl"
            and not {"memory", "tool-results", "__pycache__"}.intersection(path.parts[2:-1])):
        return path.stem
    return None


def related_ids(relative: str) -> set[str]:
    """Group a conversation, its subagents, attachments and file history on rollback."""
    path = Path(relative)
    if path.parts[0] == "file-history":
        return {path.parts[1]}
    if path.parts[0] != "projects" or path.parts[2] == "memory":
        return set()
    ids = {path.parts[2]} if len(path.parts) > 3 else set()
    identifier = transcript_id(relative)
    if identifier:
        ids.add(identifier)
    return ids


def _index_ids(data: dict) -> set[str]:
    ids = set()

    def collect(value):
        if isinstance(value, str):
            ids.add(value)
        elif isinstance(value, list):
            for member in value:
                collect(member)
        elif isinstance(value, dict):
            for field in ("sessionId", "cliSessionId"):
                collect(value.get(field))

    for field, value in data.items():
        if (field in LINK_FIELDS or field in {"priorSessions", "parentSession", "forkedFrom"}
                or field.lower().endswith(("clisessionid", "clisessionids"))):
            collect(value)
    return ids


@dataclasses.dataclass(frozen=True)
class Reference:
    deployment: str
    account: str
    profile: str
    index: str
    digest: str

    @property
    def workspace(self):
        return self.deployment + "/" + self.account, self.profile


def references(layout: ClaudeLayout, wanted: set[str], *, exclude: ProfileRef | None = None):
    """Only on migrations, inspect actual indexes in both Desktop deployments."""
    found = defaultdict(set)
    if not wanted:
        return found
    roots = [layout.claude_dir]
    if layout.claude_dir.name in {"Claude", "Claude-3p"}:
        roots = [layout.claude_dir.with_name(name) for name in ("Claude", "Claude-3p")]
    for root in roots:
        if root.is_symlink() or not root.is_dir():
            continue
        other = ClaudeLayout(root, layout.projects_dir)
        for account in other.account_ids():
            for profile in other.profile_ids_for_account(account):
                folder = other.profile_ref(account, profile).session_dir
                if exclude and folder.resolve() == exclude.session_dir.resolve():
                    continue
                for name, path in index_files(folder).items():
                    version = file_stamp(path.lstat())
                    identifiers = _index_ids(read_session_index(path)) & wanted
                    if identifiers:
                        reference = Reference(root.name, account, profile, name, file_sha256(path))
                        for sid in identifiers:
                            found[sid].add(reference)
                    if file_stamp(path.lstat()) != version:
                        raise SyncError("检查共享记录期间，其他工作区的会话已改变。请刷新后重试。")
    return found


def protect_deletions(layout, target, rows):
    removed = {transcript_id(row["relative"]) for row in rows if row["sha256"] is None}
    removed.discard(None)
    if removed and references(layout, removed, exclude=target):
        raise SyncError("其他工作区仍在引用将移除的转录。已停止恢复，避免这些会话失去对话记录。")


def check_paths(layout, files):
    """An incoming primary or prior branch must not shadow a transcript in a different project."""
    destinations = {}
    for relative in files:
        sid = transcript_id(relative)
        if sid:
            path = layout.projects_dir.parent / relative
            if sid in destinations and destinations[sid] != path:
                raise SyncError("迁移包中同一转录对应多个项目，请核对项目路径。")
            destinations[sid] = path
    if not destinations:
        return
    live = layout.transcript_candidates(requested=set(destinations))
    for sid, destination in destinations.items():
        if any(match != destination for match in live.get(sid, ())):
            raise SyncError(f"转录 {sid} 已存在于其他项目，继续会导致会话无法定位。请核对已有项目目录和路径映射。")


def projected_health(layout, source, rows, stage):
    """Validate restored indexes using saved bytes for files that will be put back."""
    edits = {transcript_id(row["relative"]): row for row in rows if transcript_id(row["relative"])}
    check_paths(layout, (row["relative"] for row in edits.values() if row["sha256"] is not None))
    links = profile_links(layout, source)
    missing, invalid, damaged = [], [], []
    for link in links:
        sid = link.identifier
        if not sid:
            invalid.append(link.index.name)
            continue
        row = edits.get(sid)
        if row and row["sha256"] is None:
            raise SyncError("恢复后的会话仍需要将移除的转录。已停止恢复。")
        path = stage / row["relative"] if row else link.transcript
        if not path:
            missing.append({"index": link.index.name, "cliSessionId": sid})
            continue
        check = inspect_transcript(path, deep=bool(row))
        if check.reason:
            damaged.append({"index": link.index.name, "cliSessionId": sid, "reason": check.reason})
    return {"ok": not (invalid or damaged or missing), "indexCount": len(links), "invalidIndexes": invalid,
            "invalidTranscripts": damaged, "missingTranscripts": missing}

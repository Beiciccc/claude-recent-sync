from __future__ import annotations

import errno
import hashlib
from functools import lru_cache
from pathlib import Path
from typing import Any

from .cli import (
    SESSION_GLOB, ClaudeLayout, ProfileRef, SessionLink, SyncError, file_sha256, file_stamp, inspect_profile,
    local_json_files, newest_mtime, profile_links, safe_load_json,
)
from .identities import AccountIdentities


def project_key(path: str) -> str:
    import re

    return re.sub(r"[^a-zA-Z0-9]", "-", path)


class AccountCatalog:
    """Explicit identities keep ordinary and third-party accounts separate."""

    def __init__(self, layout: ClaudeLayout, identity_path: Path | None = None) -> None:
        self.primary = layout
        self.identities = AccountIdentities(layout.projects_dir.parent.parent, identity_path)
        self.layouts = {layout.claude_dir.name: layout}
        self._discover_layouts()

    def _discover_layouts(self):
        layout = self.primary
        if layout.claude_dir.name in {"Claude", "Claude-3p"}:
            for name in ("Claude", "Claude-3p"):
                path = layout.claude_dir.parent / name
                if not path.is_symlink() and path.is_dir() and name not in self.layouts:
                    other = ClaudeLayout(path, layout.projects_dir)
                    other.backup_root = layout.backup_root
                    self.layouts[name] = other

    def accounts(self) -> list[dict[str, Any]]:
        self._discover_layouts()
        self.identities.discover()
        rows = []
        for deployment, layout in self.layouts.items():
            active = layout.active_account_id()
            for account in layout.account_ids():
                profiles = []
                for profile in layout.profile_ids_for_account(account):
                    ref = layout.profile_ref(account, profile)
                    files = local_json_files(ref.session_dir)
                    profiles.append({"profileId": profile, "sessionCount": len(files),
                                     "newestSessionMtime": newest_mtime(files) or 0})
                if not profiles:
                    continue
                default = layout.default_profile_id(account, {
                    p["profileId"]: p["newestSessionMtime"] if p["sessionCount"] else None for p in profiles
                })
                key = deployment + "/" + account
                rows.append({"key": key, "accountId": account,
                             **self.identities.lookup(key),
                             "deployment": deployment,
                             "modeLabel": "第三方模式" if deployment == "Claude-3p" else "普通模式",
                             "isLoggedIn": account == active, "profiles": profiles,
                             "defaultProfileId": default,
                             "sessionCount": sum(p["sessionCount"] for p in profiles)})
        return sorted(rows, key=lambda row: (not row["isLoggedIn"], row["deployment"], row["accountId"]))

    def resolve(self, key: str, profile: str | None = None, *,
                rows: list[dict[str, Any]] | None = None) -> tuple[ClaudeLayout, ProfileRef]:
        rows = self.accounts() if rows is None else rows
        row = next((row for row in rows if not row.get("isPackage") and row["key"] == key), None)
        if row is None:
            raise SyncError("选中的账号已不存在，请刷新账号列表。")
        selected = profile or row["defaultProfileId"]
        layout = self.layouts[row["deployment"]]
        if (selected not in {p["profileId"] for p in row["profiles"]}
                or selected not in layout.profile_ids_for_account(row["accountId"])):
            raise SyncError("选中的组织目录已不存在，请重新选择。")
        ref = layout.profile_ref(row["accountId"], selected)
        if (layout.code_sessions_dir.resolve() not in ref.session_dir.resolve().parents
                or ref.session_dir.resolve().parent != (layout.code_sessions_dir / ref.account_id).resolve()
                or any(p.is_symlink() or not p.is_file() for p in ref.session_dir.glob(SESSION_GLOB))):
            raise SyncError("Invalid account directory.")
        return layout, ref


def _project_roots(layout: ClaudeLayout, links: list[SessionLink]) -> set[Path]:
    roots = set()
    project_paths = set()
    for link in links:
        if link.transcript is None:
            continue
        relative = link.transcript.relative_to(layout.projects_dir)
        if len(relative.parts) > 1:
            roots.add(layout.projects_dir / relative.parts[0])
        project_paths.update(link.project_paths)
    for cwd in project_paths:
        candidate = layout.projects_dir / project_key(cwd)
        if candidate in roots:
            continue
        try:
            if not candidate.is_symlink() and candidate.is_dir():
                roots.add(candidate)
        except OSError as exc:
            # A long cwd can exceed the component limit when flattened. The
            # actual directory found via the transcript is already in roots.
            if exc.errno != errno.ENAMETOOLONG:
                raise
    return roots


def _memory_files(roots: set[Path]) -> list[Path]:
    return sorted(p for root in roots if not (root / "memory").is_symlink()
                  for p in (root / "memory").rglob("*")
                  if not p.is_symlink() and p.is_file() and p.name != ".DS_Store" and "__pycache__" not in p.parts)


def account_context(layout: ClaudeLayout, ref: ProfileRef, *, deep: bool = False) -> dict[str, Any]:
    health, links = inspect_profile(layout, ref, deep=deep)
    roots = _project_roots(layout, links)
    memories = _memory_files(roots)
    global_file = layout.projects_dir.parent / "CLAUDE.md"
    return {
        "projectCount": len(roots),
        "transcriptCount": len({link.identifier for link in links if link.transcript}),
        "memoryFileCount": len(memories),
        "memoryBytes": sum(p.stat().st_size for p in memories),
        "globalMemoryPresent": not global_file.is_symlink() and global_file.is_file(),
        "missingTranscripts": [link.index.name for link in links if not link.transcript],
        "invalidTranscripts": health["invalidTranscripts"],
        "sampledTranscripts": health["sampledTranscripts"],
        "storage": "shared-projects",
        "projectRoots": sorted(str(p) for p in roots),
    }


@lru_cache(maxsize=4096)
def _memory_hash(path: Path, stamp: tuple[int, ...]) -> str:
    digest = file_sha256(path)
    if file_stamp(path.lstat()) != stamp:
        raise SyncError("项目记忆在比较时已改变，请刷新后重试。")
    return digest


def memory_hash(path: Path) -> str:
    # For previewing shared, read-only memory only. Migration writes and backup
    # checks always verify the on-disk bytes independently.
    return _memory_hash(path, file_stamp(path.lstat()))


def context_signature(layout: ClaudeLayout, ref: ProfileRef, *, indexes: dict[str, str] | None = None) -> str:
    """Bind the preview to local session data without re-reading multi-GB transcripts."""
    digest = hashlib.sha256()

    def add(path: Path, version: str) -> None:
        digest.update(str(path).encode("utf-8", "surrogateescape") + b"\0")
        digest.update(version.encode("ascii") + b"\0")

    try:
        links = profile_links(layout, ref)
        for link in links:
            if link.index.is_symlink() or not link.index.is_file():
                raise SyncError("会话索引必须是普通文件。")
            if indexes is not None and link.index.name not in indexes:
                raise SyncError("会话索引已改变，请刷新比较。")
            add(link.index, indexes[link.index.name] if indexes is not None else file_sha256(link.index))
        for path in sorted({link.transcript for link in links if link.transcript}):
            add(path, str(file_stamp(path.lstat())))
        for path in _memory_files(_project_roots(layout, links)):
            add(path, memory_hash(path))
    except OSError as exc:
        raise SyncError("会话或记忆文件不可用，请刷新比较后重试。") from exc
    return digest.hexdigest()


def default_selections(catalog: AccountCatalog, *,
                       rows: list[dict[str, Any]] | None = None) -> tuple[str | None, str | None]:
    rows = catalog.accounts() if rows is None else rows
    rows = [row for row in rows if not row.get("isPackage")]
    config = safe_load_json(catalog.primary.claude_dir.parent / "Claude" / "claude_desktop_config.json") or {}
    mode = "Claude-3p" if isinstance(config, dict) and config.get("deploymentMode") == "3p" else "Claude"
    target = next((r for r in rows if r["isLoggedIn"] and r["deployment"] == mode), None)
    target = target or next((r for r in rows if r["isLoggedIn"]), None)
    # The source is always chosen by the user, never inferred from another account's mtime.
    return None, target["key"] if target else None

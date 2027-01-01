from __future__ import annotations

import argparse
import dataclasses
import fcntl
import hashlib
import json
import math
import os
import shutil
import stat
import sys
import tempfile
import time
import unicodedata
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterable

from . import __version__


SESSION_GLOB = "local_*.json"
NON_ACCOUNT_DIRS = {"skills-plugin"}


@dataclasses.dataclass(frozen=True)
class ProfileRef:
    account_id: str
    profile_id: str
    session_dir: Path
    local_agent_dir: Path | None
    selected_indexes: tuple[str, ...] | None = None

    def same_code_workspace(self, other: ProfileRef) -> bool:
        # Desktop may initialize its optional agent folder after Code is ready.
        return (self.account_id, self.profile_id, self.session_dir) == (
            other.account_id, other.profile_id, other.session_dir
        )

    @property
    def label(self) -> str:
        return f"{self.account_id}/{self.profile_id}"

    def select_indexes(self, names: list[str] | None) -> ProfileRef:
        """Keep a fixed, validated source scope without copying indexes to a temporary profile."""
        if names is None:
            return self
        if (not isinstance(names, list) or not names or not all(valid_component(name) for name in names)
                or len(names) != len(set(names))):
            raise SyncError("请至少选择一个会话，且不能包含无效或重复的索引。")
        scoped = dataclasses.replace(self, selected_indexes=tuple(sorted(names)))
        scoped.index_paths()  # Reject missing files before accepting an export job.
        return scoped

    def index_paths(self) -> list[Path]:
        if self.selected_indexes is None:
            return local_json_files(self.session_dir)
        return list(index_files(self.session_dir, selected=self.selected_indexes).values())

    def index_hashes(self) -> dict[str, str]:
        return index_hashes(self.session_dir, selected=self.selected_indexes)


@dataclasses.dataclass(frozen=True)
class ProfileSummary:
    ref: ProfileRef
    session_count: int
    newest_session_mtime: float | None
    local_agent_mtime: float | None
    is_current_account: bool
    is_previous_account: bool


@dataclasses.dataclass(frozen=True)
class FileChange:
    name: str
    kind: str
    source_size: int | None = None
    target_size: int | None = None


@dataclasses.dataclass(frozen=True)
class MirrorPlan:
    source: ProfileRef
    target: ProfileRef
    added: list[FileChange]
    updated: list[FileChange]
    deleted: list[FileChange]
    source_count: int
    target_count: int

    @property
    def changed(self) -> bool:
        return bool(self.added or self.updated or self.deleted)


class SyncError(RuntimeError):
    pass


def default_claude_dir() -> Path:
    return Path.home() / "Library" / "Application Support" / "Claude"


def default_projects_dir() -> Path:
    return Path.home() / ".claude" / "projects"


def safe_load_json(path: Path) -> Any | None:
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError):
        return None


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb", opener=_open_regular) as fh:
        info = os.fstat(fh.fileno())
        version = file_stamp(info)
        if not stat.S_ISREG(info.st_mode):
            raise SyncError("校验需要普通文件。")
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
        if file_stamp(os.fstat(fh.fileno())) != version or file_stamp(path.lstat()) != version:
            raise SyncError("文件在校验期间已改变，请重新比较。")
    return h.hexdigest()


# A transcript can span gigabytes. Bound the decoder's input by record, not file.
MAX_TRANSCRIPT_LINE_BYTES = 32 * 1024 * 1024
QUICK_SCAN_BYTES = 1024 * 1024


@dataclasses.dataclass(frozen=True)
class TranscriptCheck:
    sha256: str | None
    reason: str | None = None
    line: int | None = None
    sampled: bool = False
    # Auto-merge needs evidence of a dialogue. Preserve the generic record
    # checker for migration files, including older and auxiliary JSONL formats.
    conversation_issue: str | None = None
    only_api_errors: bool = False


def file_stamp(info: os.stat_result) -> tuple[int, ...]:
    # ctime catches same-size in-place edits with restored mtime; inode catches replacements.
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _reject_constant(value: str) -> None:
    # Python's default decoder accepts NaN and Infinity, which are not JSON.
    raise ValueError("Non-finite JSON number")


_JSON_DECODER = json.JSONDecoder(parse_constant=_reject_constant)


def _decode_record(raw: bytes) -> tuple[dict | None, str | None]:
    try:
        record = _JSON_DECODER.decode(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return None, "invalid_json"
    if not isinstance(record, dict) or not record:
        return None, "invalid_record"
    return record, None


def _check_records(stream: BinaryIO, *, sample: bool, identifier: str) -> TranscriptCheck:
    digest = hashlib.sha256()
    seen_record = typed = dialogue = has_id = matches_id = False
    answer = api_error = False
    for number, raw in enumerate(iter(lambda: stream.readline(MAX_TRANSCRIPT_LINE_BYTES + 1), b""), 1):
        if not sample:
            digest.update(raw)
        if len(raw) > MAX_TRANSCRIPT_LINE_BYTES:
            reason = "record_too_large"
        else:
            if number == 1:
                raw = raw.removeprefix(b"\xef\xbb\xbf")
            if not raw or raw.isspace():
                continue
            seen_record = True
            record, reason = _decode_record(raw)
            if record and not sample:
                kind = record.get("type") or record.get("role")
                message = record.get("message")
                if isinstance(message, dict) and not kind:
                    kind = message.get("role")
                typed |= isinstance(kind, str)
                dialogue |= kind in ("user", "assistant")
                if kind == "assistant":
                    if record.get("isApiErrorMessage"):
                        api_error = True
                    else:
                        answer = True
                owner = record.get("sessionId")
                if isinstance(owner, str) and owner:
                    has_id = True
                    matches_id |= owner == identifier
                del record
        if sample:
            if reason:
                return TranscriptCheck(None, reason, number, sampled=True)
            return _check_last_record(stream)
        if reason:
            # Include the entire file in the digest even if a later record is broken.
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
            return TranscriptCheck(digest.hexdigest(), reason, number)
    # A newly forked session can have messages from its parent followed by
    # records under its own ID. Missing IDs are common in legacy files.
    issue = None
    if typed and not dialogue:
        issue = "no_dialogue"
    elif has_id and not matches_id:
        issue = "session_mismatch"
    return TranscriptCheck(None if sample else digest.hexdigest(), None if seen_record else "empty",
                           sampled=sample, conversation_issue=issue, only_api_errors=api_error and not answer)


def _check_last_record(stream: BinaryIO) -> TranscriptCheck:
    # Scan backwards in blocks, skipping trailing blank lines. Avoid counting every
    # line just to report the last record's number in a multi-gigabyte transcript.
    first_end = stream.tell()
    cursor = stream.seek(0, os.SEEK_END)
    last_content = None
    while cursor > first_end:
        start = max(first_end, cursor - 64 * 1024)
        stream.seek(start)
        block = stream.read(cursor - start)
        cursor = start
        if last_content is None:
            block = block.rstrip()
            if not block:
                continue
            last_content = start + len(block)
        newline = block.rfind(b"\n")
        if newline >= 0 or start == first_end:
            stream.seek(start + newline + 1)
            raw = stream.readline(MAX_TRANSCRIPT_LINE_BYTES + 1)
            reason = "record_too_large" if len(raw) > MAX_TRANSCRIPT_LINE_BYTES else _decode_record(raw)[1]
            return TranscriptCheck(None, reason, sampled=True)
        if last_content - start > MAX_TRANSCRIPT_LINE_BYTES:
            return TranscriptCheck(None, "record_too_large", sampled=True)
    return TranscriptCheck(None, sampled=True)


@lru_cache(maxsize=8192)
def _transcript_cache(path: Path, stamp: tuple[int, ...]) -> dict[str, TranscriptCheck]:
    # Bounded per-version cache. Store only checks, never messages or decoder errors.
    return {}


def _open_regular(name: str, flags: int) -> int:
    return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


def inspect_transcript(path: Path, *, deep: bool = True) -> TranscriptCheck:
    """Check UTF-8 JSON objects. Quick checks sample large files unless already fully checked."""
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            return TranscriptCheck(None, "unreadable")
        stamp = file_stamp(info)
        sample = not deep and info.st_size > QUICK_SCAN_BYTES
        cache = _transcript_cache(path, stamp)
        mode = "sample" if sample else "full"
        cached = cache.get("full") or cache.get(mode)
        if cached:
            return cached
        with open(path, "rb", opener=_open_regular) as stream:
            if file_stamp(os.fstat(stream.fileno())) != stamp:
                return TranscriptCheck(None, "changed")
            result = _check_records(stream, sample=sample, identifier=path.stem)
            if file_stamp(os.fstat(stream.fileno())) != stamp or file_stamp(path.lstat()) != stamp:
                return TranscriptCheck(None, "changed")
        cache[mode] = result
        return result
    except OSError:
        return TranscriptCheck(None, "unreadable")


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def newest_mtime(paths: Iterable[Path]) -> float | None:
    newest: float | None = None
    for path in paths:
        try:
            mtime = path.stat().st_mtime
        except FileNotFoundError:
            continue
        if newest is None or mtime > newest:
            newest = mtime
    return newest


def local_json_files(directory: Path) -> list[Path]:
    if not directory.exists():
        return []
    return sorted(path for path in directory.glob(SESSION_GLOB) if path.is_file())


def count_local_json(directory: Path) -> int:
    return len(local_json_files(directory))


def valid_component(value: Any) -> bool:
    """Account, profile and branch IDs must be single, visible path components."""
    return (isinstance(value, str) and value == value.strip() and bool(value) and value.isprintable()
            and not value.startswith(".") and "/" not in value and "\\" not in value)


class ClaudeLayout:
    def __init__(self, claude_dir: Path, projects_dir: Path | None = None) -> None:
        self.claude_dir = claude_dir
        self.projects_dir = projects_dir or default_projects_dir()
        self.code_sessions_dir = claude_dir / "claude-code-sessions"
        self.local_agent_dir = claude_dir / "local-agent-mode-sessions"
        self.backup_root = Path.home() / ".claude" / "backups" / "claude-recent-sync"

    def active_account_id(self) -> str | None:
        data = safe_load_json(self.claude_dir / "cowork-enabled-cli-ops.json")
        if isinstance(data, dict):
            value = data.get("ownerAccountId")
            if valid_component(value):
                return value
        return None

    def account_ids(self) -> list[str]:
        ids: set[str] = set()
        for root in (self.code_sessions_dir, self.local_agent_dir):
            if root.is_symlink() or not root.is_dir():
                continue
            for child in root.iterdir():
                if (not child.is_symlink() and child.is_dir() and valid_component(child.name)
                        and child.name not in NON_ACCOUNT_DIRS):
                    ids.add(child.name)
        active = self.active_account_id()
        if active:
            ids.add(active)
        return sorted(ids)

    def profile_ids_for_account(self, account_id: str) -> list[str]:
        ids: set[str] = set()
        if not valid_component(account_id):
            raise SyncError("Invalid account ID.")
        code_account = self.code_sessions_dir / account_id
        if self.code_sessions_dir.is_symlink() or code_account.is_symlink():
            return []
        for root in (self.code_sessions_dir, self.local_agent_dir):
            acct_dir = root / account_id
            if root.is_symlink() or acct_dir.is_symlink() or not acct_dir.is_dir():
                continue
            for child in acct_dir.iterdir():
                if not child.is_symlink() and child.is_dir() and valid_component(child.name):
                    ids.add(child.name)
        return sorted(key for key in ids if not (code_account / key).is_symlink())

    def profile_ref(self, account_id: str, profile_id: str) -> ProfileRef:
        if not valid_component(account_id) or not valid_component(profile_id):
            raise SyncError("Invalid account or profile ID.")
        session_dir = self.code_sessions_dir / account_id / profile_id
        agent_dir = self.local_agent_dir / account_id / profile_id
        if any(path.is_symlink() for path in (self.code_sessions_dir, session_dir.parent, session_dir)):
            raise SyncError("Invalid account directory.")
        if any(path.is_symlink() for path in (self.local_agent_dir, agent_dir.parent, agent_dir)):
            agent_dir = None
        return ProfileRef(
            account_id=account_id,
            profile_id=profile_id,
            session_dir=session_dir,
            local_agent_dir=agent_dir if agent_dir and agent_dir.is_dir() else None,
        )

    def summarize_profiles(self) -> list[ProfileSummary]:
        active = self.active_account_id()
        previous = self.previous_account_id()
        summaries: list[ProfileSummary] = []
        for account_id in self.account_ids():
            for profile_id in self.profile_ids_for_account(account_id):
                ref = self.profile_ref(account_id, profile_id)
                files = local_json_files(ref.session_dir)
                agent_files = list(ref.local_agent_dir.rglob("*")) if ref.local_agent_dir else []
                agent_mtime = newest_mtime(path for path in agent_files if path.is_file())
                summaries.append(
                    ProfileSummary(
                        ref=ref,
                        session_count=len(files),
                        newest_session_mtime=newest_mtime(files),
                        local_agent_mtime=agent_mtime,
                        is_current_account=account_id == active,
                        is_previous_account=account_id == previous,
                    )
                )
        return sorted(
            summaries,
            key=lambda item: (
                not item.is_current_account,
                not item.is_previous_account,
                -(item.newest_session_mtime or 0),
                item.ref.account_id,
                item.ref.profile_id,
            ),
        )

    def account_newest_session_mtime(self, account_id: str) -> float | None:
        account_dir = self.code_sessions_dir / account_id
        if not account_dir.exists():
            return None
        return newest_mtime(account_dir.glob(f"*/{SESSION_GLOB}"))

    def previous_account_id(self) -> str | None:
        active = self.active_account_id()
        candidates: list[tuple[float, str]] = []
        for account_id in self.account_ids():
            if active and account_id == active:
                continue
            mtime = self.account_newest_session_mtime(account_id)
            if mtime is not None:
                candidates.append((mtime, account_id))
        if not candidates:
            return None
        candidates.sort(reverse=True)
        return candidates[0][1]

    def resolve_account_alias(self, value: str) -> str:
        if value == "current":
            active = self.active_account_id()
            if not active:
                raise SyncError("Cannot resolve 'current': active Claude account was not found.")
            return active
        if value == "previous":
            previous = self.previous_account_id()
            if not previous:
                raise SyncError("Cannot resolve 'previous': no non-current account has session indexes.")
            return previous
        account_ids = self.account_ids()
        if value in account_ids:
            return value
        matches = [account_id for account_id in account_ids if account_id.startswith(value)]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise SyncError(f"Account prefix {value!r} is ambiguous: {', '.join(matches)}")
        if value in account_ids or looks_like_uuid(value):
            return value
        raise SyncError(f"Unknown account {value!r}. Run 'claude-recent-sync list'.")

    def resolve_profile(self, account_value: str, profile_value: str | None = None) -> ProfileRef:
        account_id = self.resolve_account_alias(account_value)
        if profile_value:
            profile_ids = self.profile_ids_for_account(account_id)
            if profile_value in profile_ids:
                return self.profile_ref(account_id, profile_value)
            matches = [profile_id for profile_id in profile_ids if profile_id.startswith(profile_value)]
            if len(matches) == 1:
                profile_id = matches[0]
            elif len(matches) > 1:
                raise SyncError(f"Profile prefix {profile_value!r} is ambiguous: {', '.join(matches)}")
            else:
                profile_id = profile_value
            return self.profile_ref(account_id, profile_id)

        times = {
            profile: newest_mtime(local_json_files(self.profile_ref(account_id, profile).session_dir))
            for profile in self.profile_ids_for_account(account_id)
        }
        return self.profile_ref(account_id, self.default_profile_id(account_id, times))

    def default_profile_id(self, account_id: str, session_times: dict[str, float | None]) -> str:
        """Prefer profiles with sessions, then use the most recent local activity."""
        if not session_times:
            raise SyncError(f"No profile directories found for account {account_id}.")
        candidates = [key for key, timestamp in session_times.items() if timestamp is not None] or list(session_times)
        if len(candidates) == 1:
            return candidates[0]

        def score(profile_id: str) -> tuple[float, str]:
            directory = self.profile_ref(account_id, profile_id).local_agent_dir
            agent_mtime = newest_mtime(p for p in directory.rglob("*") if p.is_file()) if directory else None
            return max(session_times[profile_id] or 0, agent_mtime or 0), profile_id

        return max(candidates, key=score)

    def build_transcript_index(self, *, requested: set[str] | None = None) -> dict[str, Path]:
        return {identifier: paths[0] for identifier, paths in self.transcript_candidates(requested=requested).items()
                if len(paths) == 1}

    def transcript_candidates(self, *, requested: set[str] | None = None) -> dict[str, list[Path]]:
        """Find primary sessions before nested branches, without following links.

        Previews normally find every requested ID in project roots. Only scan
        subdirectories for legacy records or when exporting all related branches.
        """
        if self.projects_dir.is_symlink() or (requested is not None and not requested):
            return {}
        try:
            with os.scandir(self.projects_dir) as entries:
                projects = [entry.path for entry in entries if entry.is_dir(follow_symlinks=False)]
        except (FileNotFoundError, NotADirectoryError):
            return {}

        candidates: dict[str, list[Path]] = {}
        primary_ids: set[str] = set()
        folders = projects
        while folders:
            children = []
            for folder in folders:
                try:
                    with os.scandir(folder) as entries:
                        for entry in entries:
                            if entry.is_dir(follow_symlinks=False):
                                if entry.name not in {"memory", "tool-results", "__pycache__"}:
                                    children.append(entry.path)
                            elif entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=False):
                                identifier = entry.name[:-6]
                                if identifier in primary_ids or (requested is not None and identifier not in requested):
                                    continue
                                # Equal-priority duplicates cannot be resolved safely by directory order.
                                candidates.setdefault(identifier, []).append(Path(entry.path))
                except (FileNotFoundError, NotADirectoryError):
                    continue
            if folders is projects:
                primary_ids = set(candidates)
                if requested is not None and requested <= primary_ids:
                    break
            folders = children
        return candidates


def looks_like_uuid(value: str) -> bool:
    return len(value) == 36 and value.count("-") == 4


def compute_plan(source: ProfileRef, target: ProfileRef, delete: bool = True) -> MirrorPlan:
    if target.selected_indexes is not None or (source.selected_indexes is not None and delete):
        raise SyncError("仅合并模式可以选择部分来源会话。")
    source_files = {path.name: path for path in source.index_paths()}
    target_files = {path.name: path for path in local_json_files(target.session_dir)}

    added: list[FileChange] = []
    updated: list[FileChange] = []
    deleted: list[FileChange] = []

    for name, source_path in sorted(source_files.items()):
        target_path = target_files.get(name)
        if target_path is None:
            added.append(FileChange(name=name, kind="added", source_size=source_path.stat().st_size))
        elif file_sha256(source_path) != file_sha256(target_path):
            updated.append(
                FileChange(
                    name=name,
                    kind="updated",
                    source_size=source_path.stat().st_size,
                    target_size=target_path.stat().st_size,
                )
            )

    if delete:
        for name, target_path in sorted(target_files.items()):
            if name not in source_files:
                deleted.append(FileChange(name=name, kind="deleted", target_size=target_path.stat().st_size))

    return MirrorPlan(
        source=source,
        target=target,
        added=added,
        updated=updated,
        deleted=deleted,
        source_count=len(source_files),
        target_count=len(target_files),
    )


def check_component(value: str) -> None:
    if not valid_component(value):
        raise SyncError("账号、组织或备份标识无效。")


def check_profile_path(layout: ClaudeLayout, ref: ProfileRef) -> None:
    """Only write to an actual profile under the selected deployment."""
    check_component(ref.account_id)
    check_component(ref.profile_id)
    root = layout.code_sessions_dir
    if (ref.account_id in NON_ACCOUNT_DIRS or ref.session_dir != root / ref.account_id / ref.profile_id
            or any(p.is_symlink() for p in (layout.claude_dir, root, root / ref.account_id, ref.session_dir))):
        raise SyncError("会话目录无效，或包含符号链接。")


def index_files(directory: Path, *, selected: tuple[str, ...] | None = None) -> dict[str, Path]:
    """A strict inventory for writes. An unreadable directory is not an empty one."""
    if directory.is_symlink():
        raise SyncError("会话目录不能是符号链接。")
    try:
        entries = sorted(directory.iterdir())
    except FileNotFoundError:
        entries = []
    files = {}
    for path in entries:
        if path.match(SESSION_GLOB):
            if path.is_symlink() or not path.is_file():
                raise SyncError("会话索引包含符号链接或非普通文件。")
            files[path.name] = path
    if selected is not None:
        # Require exact names from the directory, even on case-insensitive volumes.
        if not selected or any(name not in files for name in selected):
            raise SyncError("所选会话已改变或不属于该工作区，请重新选择。")
        return {name: files[name] for name in selected}
    return files


def index_hashes(directory: Path, *, selected: tuple[str, ...] | None = None) -> dict[str, str]:
    return {name: file_sha256(path) for name, path in index_files(directory, selected=selected).items()}


def create_backup(
    target: ProfileRef, backup_root: Path, label: str, plan: MirrorPlan, *,
    expected_hashes: dict[str, str] | None = None,
) -> Path:
    check_component(label)
    files = index_files(target.session_dir)
    hashes = expected_hashes if expected_hashes is not None else {
        name: file_sha256(path) for name, path in files.items()
    }
    if files.keys() != hashes.keys() or len(files) != plan.target_count:
        raise SyncError("目标会话已改变，请刷新后重试。")
    backup_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Two mirrors can run within a second, including a delayed retry or an undo.
    backup_dir = Path(tempfile.mkdtemp(prefix=f"{utc_stamp()}-{label}-", dir=backup_root))
    try:
        files_dir = backup_dir / "target-before-sync"
        files_dir.mkdir(mode=0o700)
        for name, path in files.items():
            shutil.copy2(path, files_dir / name)
        if index_hashes(files_dir) != hashes:
            raise SyncError("备份索引校验失败，目标可能已改变。")
        manifest = {
            "kind": "index-mirror",
            "createdAt": datetime.now(timezone.utc).isoformat(),
            "source": dataclasses.asdict(plan.source),
            "target": dataclasses.asdict(target) | {
                "deployment": target.session_dir.parents[2].name,
                "session_dir": str(target.session_dir.resolve()),
            },
            "sourceCount": plan.source_count,
            "targetCountBefore": plan.target_count,
            "indexHashes": hashes,
            "added": [dataclasses.asdict(item) for item in plan.added],
            "updated": [dataclasses.asdict(item) for item in plan.updated],
            "deleted": [dataclasses.asdict(item) for item in plan.deleted],
        }
        # Publish the manifest last. A partial snapshot must never appear restorable.
        temporary = backup_dir / ".manifest.tmp"
        with temporary.open("x", encoding="utf-8") as fh:
            json.dump(manifest, fh, default=str, indent=2, sort_keys=True)
            fh.write("\n")
        temporary.replace(backup_dir / "manifest.json")
    except BaseException:
        shutil.rmtree(backup_dir, ignore_errors=True)
        raise
    return backup_dir


def _check_index(path: Path, expected: str | None) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        if expected is None:
            return
        raise SyncError("会话索引已改变，请刷新后重试。") from None
    if (expected is None or not stat.S_ISREG(info.st_mode) or file_sha256(path) != expected
            or file_stamp(path.lstat()) != file_stamp(info)):
        raise SyncError("会话索引已改变，请刷新后重试。")


def _apply_indexes(
    source: ProfileRef, target: Path, backup: Path, incoming: dict[str, str], before: dict[str, str],
    after: dict[str, str], verify_target: Callable[[], None] | None,
    before_commit: Callable[[], None] | None = None,
) -> None:
    # Stage on the target volume so replacing one index never exposes a partial file.
    writes = [name for name, digest in incoming.items() if before.get(name) != digest]
    deletes = sorted(before.keys() - after.keys())
    with tempfile.TemporaryDirectory(prefix=".recent-sync-", dir=target) as folder:
        staged = Path(folder)
        previous = staged / "previous"
        previous.mkdir()
        for name in writes:
            shutil.copy2(source.session_dir / name, staged / name)
            _check_index(staged / name, incoming[name])
            if name in before:
                shutil.copy2(backup / "target-before-sync" / name, previous / name)
                _check_index(previous / name, before[name])

        if not source.session_dir.is_dir() or source.index_hashes() != incoming or index_hashes(target) != before:
            raise SyncError("来源或目标会话已改变，请刷新后重试。")
        if before_commit:
            before_commit()
        applied = []
        try:
            for name in writes + deletes:
                path = target / name
                _check_index(path, before.get(name))
                if name not in after:
                    os.replace(path, previous / name)
                elif name not in before:
                    # link() cannot overwrite a new session created by another process.
                    os.link(staged / name, path)
                else:
                    os.replace(staged / name, path)
                applied.append(name)
            if not source.session_dir.is_dir() or index_hashes(target) != after or source.index_hashes() != incoming:
                raise SyncError("写入后会话索引校验失败，来源或目标已改变。")
            if verify_target:
                verify_target()
        except BaseException as exc:
            # Roll back only our writes. Never sweep the directory or overwrite
            # an edit Claude made while the mirror was running.
            failed = []
            for name in reversed(applied):
                path = target / name
                try:
                    _check_index(path, after.get(name))
                    if name not in before:
                        path.unlink()
                    elif name not in after:
                        os.link(previous / name, path)
                    else:
                        os.replace(previous / name, path)
                except (OSError, SyncError):
                    failed.append(name)
            if failed:
                raise SyncError(f"有 {len(failed)} 个会话未能安全回滚，请检查备份 {backup}") from exc
            raise


@contextmanager
def write_guard(layout: ClaudeLayout):
    """Coordinate independent UI/CLI writers without leaving stale lock files.

    The Desktop store protects an index-only write, and the common project
    store serializes operations spanning both Desktop deployments. Claude
    itself does not participate, so all file version checks still apply.
    """
    with ExitStack() as locks:
        held = set()
        for directory in (layout.claude_dir, layout.projects_dir.parent):
            try:
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            except FileNotFoundError:
                continue
            locks.callback(os.close, fd)
            info = os.fstat(fd)
            key = info.st_dev, info.st_ino
            if key in held:
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise SyncError("另一个本机进程正在写入这些会话，请等待完成后刷新。") from exc
            except OSError as exc:
                raise SyncError("无法锁定会话目录，请检查磁盘和访问权限。") from exc
            held.add(key)
        if not held:
            raise SyncError("未找到可写入的 Claude 目录。")
        yield


def mirror_sessions(
    layout: ClaudeLayout,
    source: ProfileRef,
    target: ProfileRef,
    *,
    dry_run: bool,
    delete: bool,
    allow_empty_source: bool,
    backup_root: Path | None = None,
    expected_source: dict[str, str] | None = None,
    expected_target: dict[str, str] | None = None,
    verify_target: Callable[[], None] | None = None,
    before_commit: Callable[[], None] | None = None,
) -> dict[str, Any]:
    check_profile_path(layout, target)
    check_component(source.account_id)
    check_component(source.profile_id)
    if source.session_dir.parent.parent.name == "claude-code-sessions":
        check_profile_path(ClaudeLayout(source.session_dir.parents[2], layout.projects_dir), source)
    if source.session_dir.resolve() == target.session_dir.resolve():
        raise SyncError("来源和目标不能是同一个组织目录。")
    incoming = source.index_hashes()
    before = index_hashes(target.session_dir)
    if ((expected_source is not None and incoming != expected_source)
            or (expected_target is not None and before != expected_target)):
        raise SyncError("来源或目标会话已改变，请刷新后重试。")
    plan = compute_plan(source, target, delete=delete)
    if not incoming and (not allow_empty_source or not source.session_dir.is_dir()):
        raise SyncError(
            f"Refusing to mirror an empty or missing source directory: {source.session_dir}. "
            "Pass --allow-empty-source only if you intentionally want to clear the target."
        )
    result = plan_to_dict(plan) | {"dryRun": dry_run}
    if dry_run:
        return result

    with write_guard(layout):
        if source.index_hashes() != incoming or index_hashes(target.session_dir) != before:
            raise SyncError("开始备份前会话已改变，请刷新比较。")
        target.session_dir.mkdir(parents=True, exist_ok=True)
        backup_dir = create_backup(
            target, backup_root or layout.backup_root, f"{source.account_id[:8]}-to-{target.account_id[:8]}",
            plan, expected_hashes=before,
        )
        after = incoming if delete else before | incoming
        _apply_indexes(source, target.session_dir, backup_dir, incoming, before, after, verify_target, before_commit)
        result.update({"backup": str(backup_dir), "targetCountAfter": len(after), "overallSame": after == incoming})
        return result


def plan_to_dict(plan: MirrorPlan) -> dict[str, Any]:
    return {
        "source": {
            "accountId": plan.source.account_id,
            "profileId": plan.source.profile_id,
            "sessionDir": str(plan.source.session_dir),
        },
        "target": {
            "accountId": plan.target.account_id,
            "profileId": plan.target.profile_id,
            "sessionDir": str(plan.target.session_dir),
        },
        "sourceCount": plan.source_count,
        "targetCountBefore": plan.target_count,
        "expectedTargetCount": plan.target_count + len(plan.added) - len(plan.deleted),
        "selectedIndexes": list(plan.source.selected_indexes) if plan.source.selected_indexes is not None else None,
        "added": [dataclasses.asdict(item) for item in plan.added],
        "updated": [dataclasses.asdict(item) for item in plan.updated],
        "deleted": [dataclasses.asdict(item) for item in plan.deleted],
        "changed": plan.changed,
    }


def read_session_index(path: Path) -> dict[str, Any]:
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return {}
        with open(path, "r", encoding="utf-8-sig", opener=_open_regular) as stream:
            data = _JSON_DECODER.decode(stream.read())
        if not isinstance(data, dict):
            return {}
        # Optional metadata can be absent or null in older indexes. Values shown
        # in the UI must still be renderable and serializable as UTF-8 JSON.
        for key in ("sessionId", "cliSessionId", "title", "cwd", "originCwd", "model"):
            value = data.get(key)
            if value is not None:
                if not isinstance(value, str) or (key in {"cwd", "originCwd"} and "\x00" in value):
                    return {}
                value.encode("utf-8")
        for key in ("createdAt", "lastActivityAt", "lastFocusedAt", "completedTurns"):
            value = data.get(key)
            if isinstance(value, str):
                value.encode("utf-8")
            elif value is not None and (type(value) not in {int, float} or not math.isfinite(value)):
                return {}
        return data
    except (OSError, ValueError, RecursionError, OverflowError):
        return {}


_DISPLAY_FIELDS = (
    "title", "sessionId", "cliSessionId", "cwd", "originCwd", "model",
    "createdAt", "lastActivityAt", "lastFocusedAt", "completedTurns",
)


@lru_cache(maxsize=1024)
def _metadata_slot(path: Path, version: tuple[int, ...]) -> dict:
    # Cache only the small display projection, never messages, provider settings
    # or other fields in the original index. Do not cache oversized projections.
    return {}


def index_metadata(path: Path) -> dict[str, Any]:
    """Reuse one decode across account health, comparison and selection views."""
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            return {}
        version = file_stamp(info)
        slot = _metadata_slot(path, version)
        previous = slot.get("fields")
        if previous is not None:
            return previous.copy()
        data = read_session_index(path)
        if file_stamp(path.lstat()) != version:
            raise SyncError("比较期间会话索引已改变，请刷新后重试。")
    except OSError:
        return {}
    if not data:
        return {}
    fields = {key: data[key] for key in _DISPLAY_FIELDS if key in data}
    fields["isArchived"] = bool(data.get("isArchived"))
    if sum(len(value) for value in fields.values() if isinstance(value, str)) <= 4096:
        slot["fields"] = fields.copy()
    return fields


@dataclasses.dataclass
class SessionLink:
    index: Path
    identifier: str | None
    project_paths: tuple[str, ...]
    transcript: Path | None = None


def profile_links(layout: ClaudeLayout, profile: ProfileRef) -> list[SessionLink]:
    links = []
    requested = set()
    # The unrestricted doctor must also report dangling links and directories.
    paths = sorted(profile.session_dir.glob(SESSION_GLOB)) if profile.selected_indexes is None else profile.index_paths()
    for path in paths:
        data = index_metadata(path)
        identifier = data.get("cliSessionId")
        if not valid_component(identifier):
            identifier = None
        else:
            requested.add(identifier)
        project_paths = tuple(value for value in (data.get("cwd"), data.get("originCwd"))
                              if isinstance(value, str) and value)
        links.append(SessionLink(path, identifier, project_paths))
    index = layout.build_transcript_index(requested=requested)
    for link in links:
        if link.identifier:
            link.transcript = index.get(link.identifier)
    return links


def _profile_versions(links: list[SessionLink]) -> dict[Path, tuple[int, ...]]:
    try:
        return {path: file_stamp(path.lstat()) for link in links
                for path in (link.index, link.transcript) if path is not None}
    except OSError as exc:
        raise SyncError("检查期间会话文件不可用，请刷新后重试。") from exc


def inspect_profile(
    layout: ClaudeLayout, profile: ProfileRef, *, deep: bool = False,
    progress: Callable[[int, int], None] | None = None,
) -> tuple[dict[str, Any], list[SessionLink]]:
    links = profile_links(layout, profile)
    before = _profile_versions(links) if deep else None
    missing = []
    invalid = []
    damaged = []
    sampled = set()
    if progress:
        progress(0, len(links))
    for number, link in enumerate(links, 1):
        if not link.identifier:
            invalid.append(link.index.name)
        elif not link.transcript:
            missing.append({"index": link.index.name, "cliSessionId": link.identifier})
        else:
            result = inspect_transcript(link.transcript, deep=deep)
            if result.sampled:
                sampled.add(link.identifier)
            if result.reason:
                damaged.append({"index": link.index.name, "cliSessionId": link.identifier,
                                "reason": result.reason, "line": result.line})
        if progress:
            progress(number, len(links))
    # A deep run may take minutes. Re-check files validated early and detect
    # additions, removals and retargeted indexes before reporting success.
    if deep and before != _profile_versions(profile_links(layout, profile)):
        raise SyncError("完整检查期间会话数据已改变，请等待会话稳定后重试。")
    health = {
        "profile": profile.label,
        "sessionDir": str(profile.session_dir),
        "indexCount": len(links),
        "invalidIndexes": invalid,
        "missingTranscripts": missing,
        "invalidTranscripts": damaged,
        "sampledTranscripts": len(sampled),
        "ok": not invalid and not missing and not damaged,
    }
    return health, links


def doctor_profile(
    layout: ClaudeLayout, profile: ProfileRef, *, deep: bool = False,
    progress: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    health, _ = inspect_profile(layout, profile, deep=deep, progress=progress)
    return health


def format_mtime(value: float | None) -> str:
    if value is None:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(value))


def print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False))


def print_plan(result: dict[str, Any]) -> None:
    print(f"source={result['source']['accountId']}/{result['source']['profileId']}")
    print(f"target={result['target']['accountId']}/{result['target']['profileId']}")
    print(f"source_count={result['sourceCount']}")
    print(f"target_count_before={result['targetCountBefore']}")
    print(
        "added={added} updated={updated} deleted={deleted}".format(
            added=len(result["added"]),
            updated=len(result["updated"]),
            deleted=len(result["deleted"]),
        )
    )
    if result.get("selectedIndexes") is not None:
        print("scope=selected mode=merge")
    if result.get("dryRun"):
        print("dry_run=true")
        if "expectedTargetCount" in result:
            print(f"expected_target_count={result['expectedTargetCount']}")
    if "targetCountAfter" in result:
        print(f"target_count_after={result['targetCountAfter']}")
    if "backup" in result:
        print(f"backup={result['backup']}")
    if result.get("overallSame"):
        print("overall_same=true")


def command_list(args: argparse.Namespace) -> int:
    layout = ClaudeLayout(args.claude_dir, args.projects_dir)
    rows = layout.summarize_profiles()
    if args.json:
        print_json(
            {
                "activeAccountId": layout.active_account_id(),
                "previousAccountId": layout.previous_account_id(),
                "profiles": [
                    {
                        "accountId": row.ref.account_id,
                        "profileId": row.ref.profile_id,
                        "sessionDir": str(row.ref.session_dir),
                        "sessionCount": row.session_count,
                        "newestSessionMtime": row.newest_session_mtime,
                        "localAgentMtime": row.local_agent_mtime,
                        "isCurrentAccount": row.is_current_account,
                        "isPreviousAccount": row.is_previous_account,
                    }
                    for row in rows
                ],
            }
        )
        return 0

    print(f"Claude dir: {layout.claude_dir}")
    print(f"Current account: {layout.active_account_id() or '-'}")
    print(f"Previous account: {layout.previous_account_id() or '-'}")
    print()
    print(f"{'role':<18} {'sessions':>8} {'newest session':<20} {'account/profile'}")
    for row in rows:
        roles: list[str] = []
        if row.is_current_account:
            roles.append("current")
        if row.is_previous_account:
            roles.append("previous")
        role = ",".join(roles) or "-"
        print(f"{role:<18} {row.session_count:>8} {format_mtime(row.newest_session_mtime):<20} {row.ref.label}")
    return 0


def command_sessions(args: argparse.Namespace) -> int:
    from .workflow import source_sessions

    layout = ClaudeLayout(args.claude_dir, args.projects_dir)
    ref = layout.resolve_profile(args.account, args.profile)
    rows = source_sessions(layout, ref)

    def fold(value: str) -> str:
        return unicodedata.normalize("NFKC", value).casefold()

    words = fold(args.search).split()
    if words:
        def matches(row: dict) -> bool:
            text = fold(" ".join(row[key] or "" for key in ("indexName", "title", "cwd")))
            return all(word in text for word in words)
        rows = [row for row in rows if matches(row)]
    if args.issues:
        rows = [row for row in rows if row["invalid"]]
    if args.json:
        print_json({"accountId": ref.account_id, "profileId": ref.profile_id, "sessions": rows})
        return 0

    print(f"profile={ref.label} sessions={len(rows)}")
    for row in rows:
        # Escape terminal control characters in user-authored titles and file names.
        name = json.dumps(row["indexName"], ensure_ascii=False)
        title = json.dumps(row["title"], ensure_ascii=False)
        print(f"{name}  {row['issue'] or 'ok'}  {row['lastActivityAtIso'] or '-'}  {title}")
    return 0


def _cli_source(layout: ClaudeLayout, args: argparse.Namespace) -> ProfileRef:
    return layout.resolve_profile(args.source, args.source_profile).select_indexes(args.session)


def command_diff(args: argparse.Namespace) -> int:
    layout = ClaudeLayout(args.claude_dir, args.projects_dir)
    source = _cli_source(layout, args)
    target = layout.resolve_profile(args.target, args.target_profile)
    plan = compute_plan(source, target, delete=not args.no_delete and source.selected_indexes is None)
    data = plan_to_dict(plan)
    if args.json:
        print_json(data)
    else:
        print_plan(data | {"dryRun": True})
        for key in ("added", "updated", "deleted"):
            values = data[key]
            if values:
                print(f"\n{key}:")
                for item in values:
                    print(f"  {item['name']}")
    return 1 if plan.changed and args.fail_on_change else 0


def command_mirror(args: argparse.Namespace) -> int:
    layout = ClaudeLayout(args.claude_dir, args.projects_dir)
    source = _cli_source(layout, args)
    target = layout.resolve_profile(args.target, args.target_profile)
    selected = source.index_hashes() if source.selected_indexes is not None else None
    if selected and not args.dry_run and not doctor_profile(layout, source)["ok"]:
        raise SyncError("选中的会话包含无效索引或异常转录。请先运行 doctor 检查。")
    result = mirror_sessions(
        layout,
        source,
        target,
        dry_run=args.dry_run,
        delete=not args.no_delete and source.selected_indexes is None,
        allow_empty_source=args.allow_empty_source,
        backup_root=args.backup_root,
        expected_source=selected,
    )
    if args.json:
        print_json(result)
    else:
        print_plan(result)
    return 0


def command_doctor(args: argparse.Namespace) -> int:
    layout = ClaudeLayout(args.claude_dir, args.projects_dir)
    profile = layout.resolve_profile(args.account, args.profile).select_indexes(args.session)
    result = doctor_profile(layout, profile, deep=not args.quick)
    if args.json:
        print_json(result)
    else:
        print(f"profile={result['profile']}")
        print(f"session_dir={result['sessionDir']}")
        print(f"index_count={result['indexCount']}")
        print(f"invalid_indexes={len(result['invalidIndexes'])}")
        print(f"missing_transcripts={len(result['missingTranscripts'])}")
        print(f"invalid_transcripts={len(result['invalidTranscripts'])}")
        print(f"sampled_transcripts={result['sampledTranscripts']}")
        print(f"ok={str(result['ok']).lower()}")
        if result["invalidIndexes"]:
            print("\ninvalid:")
            for name in result["invalidIndexes"]:
                print(f"  {name}")
        if result["missingTranscripts"]:
            print("\nmissing transcripts:")
            for item in result["missingTranscripts"]:
                print(f"  {item['index']} -> {item['cliSessionId']}")
        if result["invalidTranscripts"]:
            print("\ninvalid transcripts:")
            for item in result["invalidTranscripts"]:
                line = f":{item['line']}" if item["line"] else ""
                print(f"  {item['index']} -> {item['cliSessionId']}{line} ({item['reason']})")
    return 0 if result["ok"] else 1


def command_watch(args: argparse.Namespace) -> int:
    if not math.isfinite(args.interval) or args.interval <= 0:
        raise SyncError("Polling interval must be a positive, finite number of seconds.")
    layout = ClaudeLayout(args.claude_dir, args.projects_dir)
    source = layout.resolve_profile(args.source, args.source_profile)
    target = layout.resolve_profile(args.target, args.target_profile)
    print(f"watching source={source.label} target={target.label} interval={args.interval}s")
    last_signature: str | None = None
    while True:
        signature = directory_signature(source.session_dir)
        if signature != last_signature:
            result = mirror_sessions(
                layout,
                source,
                target,
                dry_run=False,
                delete=not args.no_delete,
                allow_empty_source=args.allow_empty_source,
                backup_root=args.backup_root,
            )
            print(
                f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] "
                f"added={len(result['added'])} updated={len(result['updated'])} deleted={len(result['deleted'])} "
                f"count={result.get('targetCountAfter', result['targetCountBefore'])}"
            )
            last_signature = signature
        time.sleep(args.interval)


def command_ui(args: argparse.Namespace) -> int:
    from .server import run_ui

    return run_ui(
        host=args.host,
        port=args.port,
        open_browser=not args.no_browser,
        claude_dir=args.claude_dir,
        projects_dir=args.projects_dir,
        state_dir=args.state_dir,
    )


def directory_signature(directory: Path) -> str:
    h = hashlib.sha256()
    for path in local_json_files(directory):
        h.update(path.name.encode("utf-8", "surrogateescape"))
        h.update(str(file_stamp(path.lstat())).encode("ascii"))
    return h.hexdigest()


def add_common_path_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--claude-dir",
        type=Path,
        default=default_claude_dir(),
        help="Claude Desktop application support directory.",
    )
    parser.add_argument(
        "--projects-dir",
        type=Path,
        default=default_projects_dir(),
        help="Claude Code transcript projects directory.",
    )


def add_source_target_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--from", dest="source", default="previous", help="Source account id or alias: current, previous.")
    parser.add_argument("--to", dest="target", default="current", help="Target account id or alias: current, previous.")
    parser.add_argument("--source-profile", help="Source profile/org id or unique prefix.")
    parser.add_argument("--target-profile", help="Target profile/org id or unique prefix.")
    parser.add_argument("--no-delete", action="store_true", help="Do not delete target local_*.json files missing from source.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="claude-recent-sync",
        description="Mirror Claude Desktop Code Recents between local Claude accounts.",
    )
    parser.add_argument("--version", action="version", version=f"claude-recent-sync {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    list_parser = subparsers.add_parser("list", help="List detected Claude accounts and profile directories.")
    add_common_path_args(list_parser)
    list_parser.add_argument("--json", action="store_true")
    list_parser.set_defaults(func=command_list)

    sessions_parser = subparsers.add_parser("sessions", help="List session index names, titles, dates and quick-check results.")
    add_common_path_args(sessions_parser)
    sessions_parser.add_argument("account", nargs="?", default="current", help="Account id or alias to inspect.")
    sessions_parser.add_argument("--profile", help="Profile/org id or unique prefix.")
    sessions_parser.add_argument("--search", default="", help="Match all words across titles, project paths or index names.")
    sessions_parser.add_argument("--issues", action="store_true", help="Show only invalid or unlinked sessions.")
    sessions_parser.add_argument("--json", action="store_true")
    sessions_parser.set_defaults(func=command_sessions)

    diff_parser = subparsers.add_parser("diff", help="Show session-index differences between two accounts.")
    add_common_path_args(diff_parser)
    add_source_target_args(diff_parser)
    diff_parser.add_argument("--json", action="store_true")
    diff_parser.add_argument("--fail-on-change", action="store_true", help="Exit 1 when any difference is found.")
    diff_parser.set_defaults(func=command_diff)

    mirror_parser = subparsers.add_parser("mirror", help="Mirror source local_*.json indexes into target.")
    add_common_path_args(mirror_parser)
    add_source_target_args(mirror_parser)
    mirror_parser.add_argument("--dry-run", action="store_true", help="Print planned changes without writing.")
    mirror_parser.add_argument("--allow-empty-source", action="store_true", help="Allow an empty source to clear the target.")
    mirror_parser.add_argument("--backup-root", type=Path, help="Backup directory root.")
    mirror_parser.add_argument("--json", action="store_true")
    mirror_parser.set_defaults(func=command_mirror)

    doctor_parser = subparsers.add_parser("doctor", help="Check session indexes and validate every record in linked transcripts.")
    add_common_path_args(doctor_parser)
    doctor_parser.add_argument("account", nargs="?", default="current", help="Account id or alias to inspect.")
    doctor_parser.add_argument("--profile", help="Profile/org id or unique prefix.")
    doctor_parser.add_argument("--json", action="store_true")
    doctor_parser.add_argument("--quick", action="store_true", help="Check first and last records of large transcripts.")
    for command in (diff_parser, mirror_parser, doctor_parser):
        command.add_argument("--session", metavar="INDEX", action="append",
                             help="Exact local_*.json name from sessions. Repeat to select more. Transfers never delete unselected indexes.")
    doctor_parser.set_defaults(func=command_doctor)

    watch_parser = subparsers.add_parser("watch", help="Poll source and mirror changes into target.")
    add_common_path_args(watch_parser)
    add_source_target_args(watch_parser)
    watch_parser.add_argument("--interval", type=float, default=10.0, help="Polling interval in seconds.")
    watch_parser.add_argument("--allow-empty-source", action="store_true")
    watch_parser.add_argument("--backup-root", type=Path)
    watch_parser.set_defaults(func=command_watch)

    ui_parser = subparsers.add_parser("ui", help="Launch the local visual interface.")
    add_common_path_args(ui_parser)
    ui_parser.add_argument("--host", default="127.0.0.1")
    ui_parser.add_argument("--port", type=int, default=47631, help="Loopback port (0 selects a free port).")
    ui_parser.add_argument("--state-dir", type=Path, help="Local settings and migration package directory.")
    ui_parser.add_argument("--no-browser", action="store_true")
    ui_parser.set_defaults(func=command_ui)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130
    except (SyncError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

"""Verified writes shared by cross-Mac migration and explicit snapshot restores."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import tempfile
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable

from .bundles import GLOBAL_NAMES, valid_payload_path
from .cli import (
    ClaudeLayout, ProfileRef, SyncError, check_profile_path, doctor_profile, file_sha256, index_hashes, utc_stamp, write_guard,
)
from .restore_preview import RestoreReview
from .shared_files import projected_health, protect_deletions, references, related_ids
from .workflow import (
    backup_gaps, backup_target, detailed_plan, gap_warning, iso_now, require_idle_branches, resolve_backup,
    stale_resume_ids, unchanged_gaps, unresolved,
    validate_backup_indexes,
)


def checked_destination(root: Path, relative: str) -> Path:
    """Reject aliases, links (including dangling ones), and non-regular files."""
    if not isinstance(relative, str) or "\0" in relative or "\\" in relative:
        raise SyncError("无效的迁移文件路径。")
    name = PurePosixPath(relative)
    if not name.parts or name.is_absolute() or ".." in name.parts or str(name) != relative:
        raise SyncError("迁移文件路径越界或格式无效。")
    path = root
    try:
        for part in name.parts:
            if not stat.S_ISDIR(path.lstat().st_mode):
                raise SyncError("迁移目录包含符号链接或被文件占用。")
            path /= part
        if not stat.S_ISREG(path.lstat().st_mode):
            raise SyncError("迁移目标包含符号链接或非普通文件。")
    except FileNotFoundError:
        # None of the remaining components exist yet.
        return root / name
    return path


def _stamp(path: Path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise SyncError("迁移文件不是普通文件。")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _verified_version(path: Path):
    version = _stamp(path)
    if version is None:
        return None, None
    digest = file_sha256(path)
    if version != _stamp(path):
        raise SyncError("目标文件在校验期间已改变，请刷新比较。")
    return digest, version


def _digest(path: Path) -> str | None:
    return _verified_version(path)[0]


def _remove(path: Path, version) -> None:
    if version is None or _stamp(path) != version:
        raise SyncError("文件在移除前已改变，请刷新比较。")
    path.unlink()


def atomic_copy(source: Path, target: Path) -> None:
    """Publish verified bytes on the destination volume, leaving partial copies hidden."""
    _publish(source, target, expected=None, target_stamp=_stamp(target))


# The injected copier is only used to exercise interrupted writes in tests.
_default_copy = atomic_copy


def _publish(source: Path, target: Path, expected: str | None, *, target_stamp=None) -> None:
    source_stamp = _stamp(source)
    if source_stamp is None or target.parent.is_symlink():
        raise SyncError("迁移来源缺失或目标目录无效。")
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if target_stamp != _stamp(target):
        raise SyncError("复制前文件已改变，请重新比较。")
    fd, filename = tempfile.mkstemp(prefix=".crsync-", dir=target.parent)
    os.close(fd)
    temporary = Path(filename)
    try:
        shutil.copy2(source, temporary)
        if (file_sha256(temporary) != (expected or file_sha256(source)) or _stamp(source) != source_stamp
                or _stamp(target) != target_stamp):
            raise SyncError("复制期间文件已改变，请刷新后重试。")
        if target_stamp is None:
            os.link(temporary, target)  # An unexpected concurrent addition must survive.
        else:
            os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _context_rows(mutations: list[dict], *, restoring: bool = False) -> list[dict]:
    """Share the package allowlist with restores, including old v0.4 manifests."""
    if not isinstance(mutations, list):
        raise SyncError("上下文文件清单无效。")
    rows = []
    seen = set()
    for row in mutations:
        if not isinstance(row, dict) or not isinstance(row.get("relative"), str):
            raise SyncError("上下文文件清单无效。")
        relative = row["relative"]
        first = relative.partition("/")[0]
        if first in GLOBAL_NAMES:
            valid_payload_path("global/" + relative)
        elif first in ("projects", "file-history"):
            valid_payload_path(relative)
        else:
            raise SyncError("文件不属于允许迁移的上下文。")
        # Default macOS volumes can fold both case and Unicode composition.
        key = unicodedata.normalize("NFD", relative).casefold()
        if key in seen:
            raise SyncError("上下文文件路径重复。")
        seen.add(key)
        old, new = row.get("beforeSha256"), row.get("sha256")
        if ("sha256" not in row or (not restoring and "beforeSha256" not in row)
                or (restoring and row.get("existed") is not (old is not None))
                or any(d is not None and (not isinstance(d, str) or not re.fullmatch("[a-f0-9]{64}", d))
                       for d in (old, new))):
            raise SyncError("上下文文件校验清单无效。")
        rows.append({"relative": relative, "beforeSha256": old, "sha256": new, "existed": old is not None})
    if any(str(parent) in seen for key in seen for parent in PurePosixPath(key).parents):
        raise SyncError("上下文目录和文件路径冲突。")
    return rows


@dataclass(frozen=True)
class _Change:
    root: Path
    source: Path
    section: str
    relative: str
    before: str | None
    after: str | None

    @property
    def destination(self) -> Path:
        if self.section == "target-before-sync":
            # Recheck all profile ancestors, including during a delayed rollback.
            deployment = self.root.parents[2]
            return checked_destination(deployment, (self.root.relative_to(deployment) / self.relative).as_posix())
        return checked_destination(self.root, self.relative)

    def saved(self, backup: Path) -> Path:
        return checked_destination(backup / self.section, self.relative)

    def payload(self) -> Path:
        path = checked_destination(self.source, self.relative)
        if _digest(path) != self.after:
            raise SyncError("待写入的来源文件已改变，请重新比较。")
        return path


def _snapshot(layout, source, target, initial, rows, before, after, changes, *, restoring):
    layout.backup_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    label = "restore" if restoring else "import"
    backup = Path(tempfile.mkdtemp(prefix=f"{utc_stamp()}-{label}-", dir=layout.backup_root))
    try:
        indexes = backup / "target-before-sync"
        indexes.mkdir(mode=0o700)
        for name in before:
            _publish(checked_destination(target.session_dir, name), indexes / name, before[name])
        if index_hashes(indexes) != before:
            raise SyncError("备份期间目标索引已改变。")
        for change in changes:
            if change.section == "context-before" and change.before is not None:
                _publish(change.destination, change.saved(backup), change.before)
        manifest = {
            "kind": "account-import", "createdAt": iso_now(),
            "claudeHome": str(layout.projects_dir.parent.resolve()),
            "source": {"account_id": source.account_id, "profile_id": source.profile_id},
            "target": {"account_id": target.account_id, "profile_id": target.profile_id,
                       "deployment": layout.claude_dir.name, "session_dir": str(target.session_dir.resolve())},
            "sourceCount": initial["sourceCount"], "targetCountBefore": len(before),
            "added": initial["added"], "updated": initial["updated"], "deleted": initial["deleted"],
            "mutations": rows, "indexHashes": before, "appliedIndexHashes": after,
        }
        # History must never advertise an incomplete snapshot as restorable.
        temporary = backup / ".manifest.tmp"
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(manifest, stream, ensure_ascii=True)
        temporary.replace(backup / "manifest.json")
        return backup
    except BaseException:
        shutil.rmtree(backup, ignore_errors=True)
        raise


def _rollback(applied: list[_Change], backup: Path, layout, original_refs, ids) -> int:
    failed = 0
    protected = None
    for change in reversed(applied):
        try:
            # Indexes were written last, so we see the actual surviving indexes,
            # including external edits and new aliases, before touching their files.
            if change.section == "context-before":
                if protected is None:
                    try:
                        current_refs = references(layout, ids)
                        protected = {sid for sid in ids if current_refs[sid] - original_refs[sid]}
                    except (SyncError, OSError):
                        protected = ids
                if related_ids(change.relative) & protected:
                    failed += 1
                    continue
            destination = change.destination
            current, version = _verified_version(destination)
            if current == change.before:
                continue
            if current != change.after:
                # Another writer owns this version. Preserve it and report the backup.
                failed += 1
                continue
            if change.before is None:
                _remove(destination, version)
            else:
                _publish(change.saved(backup), destination, change.before, target_stamp=version)
            if _digest(destination) != change.before:
                failed += 1
        except (SyncError, OSError):
            failed += 1
    return failed


def _transaction(*, layout, source, target, initial, stage, rows, incoming, before, delete,
                 verify, copy, restoring=False):
    check_profile_path(layout, target)
    if source.session_dir.resolve() == target.session_dir.resolve():
        raise SyncError("来源和目标不能是同一个会话目录。")
    incoming, before = dict(incoming), dict(before)
    after = incoming if delete else before | incoming
    home = layout.projects_dir.parent
    changes = [_Change(home, stage, "context-before", row["relative"], row["beforeSha256"], row["sha256"])
               for row in rows]
    ids = {sid for row in rows for sid in related_ids(row["relative"])}
    original_refs = references(layout, ids)
    protect_deletions(layout, target, rows)
    conflicts = stale_resume_ids(initial)
    for change in changes:
        path = Path(change.relative)
        if (change.before is not None and path.parts[0] == "projects" and path.suffix == ".jsonl"
                and "memory" not in path.parts[2:-1]):
            conflicts.add(path.stem)
        if _digest(change.destination) != change.before:
            raise SyncError("目标上下文已改变，请刷新比较。")
        if change.after is not None:
            change.payload()

    def check_indexes(expected):
        check_profile_path(layout, target)
        if (not source.session_dir.is_dir() or index_hashes(source.session_dir) != incoming
                or index_hashes(target.session_dir) != expected):
            raise SyncError("来源或目标会话已改变，请刷新比较。")

    check_indexes(before)
    require_idle_branches(target, conflicts)
    changes.extend(
        _Change(target.session_dir, source.session_dir, "target-before-sync", name, before.get(name), after.get(name))
        for name in sorted(before.keys() | after.keys()) if before.get(name) != after.get(name)
    )
    backup = _snapshot(layout, source, target, initial, rows, before, after, changes, restoring=restoring)

    def check_results():
        check_indexes(after)
        protect_deletions(layout, target, rows)
        for change in changes:
            if change.section == "context-before" and _digest(change.destination) != change.after:
                raise SyncError("写入后的上下文或记忆已改变，请检查并重新比较。")

    # Stage and verify everything before touching the target. Check again at
    # each write because backups and the final delayed verification can be slow.
    check_indexes(before)
    require_idle_branches(target, conflicts)
    protect_deletions(layout, target, rows)
    if references(layout, ids) != original_refs:
        raise SyncError("备份期间共享转录的引用已改变，请刷新比较。")
    applied = []
    try:
        for change in changes:
            payload = change.payload() if change.after is not None else None
            destination = change.destination
            current, version = _verified_version(destination)
            if current != change.before:
                raise SyncError("目标文件已改变，请刷新比较。")
            if change.before == change.after:
                continue
            # A copy can raise after publishing. Rollback also accepts an untouched file.
            applied.append(change)
            if payload is None:
                _remove(destination, version)
            elif copy is _default_copy:
                _publish(payload, destination, change.after, target_stamp=version)
            else:
                copy(payload, destination)
        check_results()
        if verify is not None:
            verify()
            check_results()
    except BaseException as exc:
        failed = _rollback(applied, backup, layout, original_refs, ids)
        if failed:
            raise SyncError(f"有 {failed} 个文件未能安全回滚，请检查备份 {backup}") from exc
        raise
    return backup


def apply_import(*, layout: ClaudeLayout, source: ProfileRef, target: ProfileRef, initial: dict,
                 stage: Path, mutations: list[dict], incoming: dict[str, str], before: dict[str, str],
                 delete: bool, verify: Callable[[], None], copy: Callable[[Path, Path], None]) -> Path:
    """Back up, commit and verify one prepared import. Never scan unrelated files on rollback."""
    if not incoming:
        raise SyncError("迁移包来源没有会话。")
    with write_guard(layout):
        return _transaction(layout=layout, source=source, target=target, initial=initial, stage=stage,
                            rows=_context_rows(mutations), incoming=incoming, before=before, delete=delete,
                            verify=verify, copy=copy)


def restore_context(directory: Path, layout: ClaudeLayout, data: dict, *, guarded=False) -> list[dict]:
    """Verify the saved context and compute exactly the changes for a restore."""
    home = layout.projects_dir.parent
    saved_home = data.get("claudeHome")
    if (not isinstance(saved_home, str) or not saved_home or "\0" in saved_home
            or Path(saved_home).resolve() != home.resolve()):
        raise SyncError("备份属于其他 Claude 目录。")
    stage = directory / "context-before"
    rows = []
    for row in _context_rows(data.get("mutations"), restoring=True):
        relative = row["relative"]
        current = _digest(checked_destination(home, relative))
        saved = row["beforeSha256"]
        if _digest(checked_destination(stage, relative)) != saved:
            raise SyncError("备份的上下文或记忆文件校验失败。")
        if current == saved:
            continue
        if guarded and current != row["sha256"]:
            raise SyncError("上下文已被其他程序修改，不能自动回滚。")
        rows.append({"relative": relative, "existed": current is not None,
                     "beforeSha256": current, "sha256": saved})
    return rows


def restore_import(backup: Path, layout: ClaudeLayout, create_safety_backup=True, *,
                   review: RestoreReview | None = None) -> dict:
    """Restore the complete saved target, retaining a reversible snapshot of the current state."""
    started = iso_now()
    directory, data = resolve_backup(layout, backup.name)
    if backup.is_symlink() or directory != backup.resolve() or data.get("kind") != "account-import":
        raise SyncError("无效的上下文备份。")
    layout, target = backup_target(layout, data)
    incoming = validate_backup_indexes(directory, data)
    before = index_hashes(target.session_dir)
    source = ProfileRef("backup", backup.name, directory / "target-before-sync", None)
    stage = directory / "context-before"
    rows = restore_context(directory, layout, data, guarded=not create_safety_backup)
    if review is not None:
        review.verify(directory, data, target, incoming, before, rows, layout=layout)
    protect_deletions(layout, target, rows)
    allowed = backup_gaps(projected_health(layout, source, rows, stage), incoming, before)
    health = {}

    def verify_restore():
        health.update(doctor_profile(layout, target))
        if not unchanged_gaps(health, allowed, index_hashes(target.session_dir), before):
            raise SyncError("恢复后的会话缺少有效转录，已停止恢复。")

    if not create_safety_backup:
        # Legacy callers could request automatic rollback. Never guess which
        # indexes this import wrote if the snapshot predates post-write hashes.
        applied = data.get("appliedIndexHashes")
        if not isinstance(applied, dict) or any(
                before.get(name) not in (incoming.get(name), applied.get(name))
                for name in before.keys() | incoming.keys() | applied.keys()):
            raise SyncError("会话版本已改变或旧版备份缺少校验信息，不能自动回滚。")
    initial = detailed_plan(source, target)
    with write_guard(layout):
        safety = _transaction(layout=layout, source=source, target=target, initial=initial, stage=stage,
                              rows=rows, incoming=incoming, before=before, delete=True,
                              verify=verify_restore, copy=atomic_copy, restoring=True)
    if not create_safety_backup:
        shutil.rmtree(safety, ignore_errors=True)
    return {
        "id": uuid.uuid4().hex, "operation": "restore", "startedAt": started,
        "status": "success" if health["ok"] else "warning", "targetHealth": health,
        "warning": gap_warning(len(unresolved(health))),
        "completedAt": iso_now(), "backupId": backup.name, "backup": str(safety) if create_safety_backup else None,
        "target": {"accountId": target.account_id, "profileId": target.profile_id,
                   "deployment": layout.claude_dir.name, "accountKey": f"{layout.claude_dir.name}/{target.account_id}"},
        "targetCountAfter": len(incoming), "counts": initial["counts"],
        "exactSame": True, "semanticSame": True, "stoppedBackends": [],
    }

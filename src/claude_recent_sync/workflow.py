from __future__ import annotations

import json
import math
import os
import re
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from .restore_preview import RestoreReview
from .cli import (
    ClaudeLayout,
    MirrorPlan,
    ProfileRef,
    SyncError,
    check_component,
    check_profile_path,
    compute_plan,
    doctor_profile,
    file_sha256,
    index_files,
    index_hashes,
    inspect_profile,
    local_json_files,
    mirror_sessions,
    plan_to_dict,
    index_metadata,
    safe_load_json,
)


SESSION_COMPARE_FIELDS = (
    "title",
    "cliSessionId",
    "completedTurns",
    "lastActivityAt",
    "cwd",
    "originCwd",
    "isArchived",
)
SEMANTIC_FIELDS = frozenset(SESSION_COMPARE_FIELDS)
RESUME_PATTERN = re.compile(r"(?:^|\s)--resume(?:=|\s+)([0-9a-fA-F-]{36})(?:\s|$)")

ProgressCallback = Callable[[str, str, str, Optional[str]], None]


def app_state_dir() -> Path:
    return Path.home() / ".claude" / "claude-recent-sync"


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def timestamp_seconds(value: Any) -> float | None:
    """Normalize numeric seconds, JavaScript milliseconds and older ISO fields."""
    try:
        if isinstance(value, str):
            value = value.strip()
            try:
                value = float(value)
            except ValueError:
                stamp = datetime.fromisoformat(value.removesuffix("Z") + ("+00:00" if value.endswith("Z") else ""))
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                return stamp.timestamp()
        if type(value) not in (int, float) or not math.isfinite(value):
            return None
        return value / 1000 if abs(value) > 10_000_000_000 else float(value)
    except (OSError, OverflowError, ValueError):
        return None


def timestamp_to_iso(value: Any) -> str | None:
    seconds = timestamp_seconds(value)
    if seconds is None:
        return None
    try:
        return datetime.fromtimestamp(seconds, timezone.utc).isoformat()
    except (OSError, OverflowError, ValueError):
        return None


def session_view(path: Path | None, *, name: str) -> dict[str, Any] | None:
    if path is None or not path.exists():
        return None
    data = index_metadata(path)
    if not data:
        return {
            "indexName": name,
            "title": "Invalid session index",
            "invalid": True,
        }
    title = data.get("title")
    if not isinstance(title, str) or not title.strip():
        title = "Untitled session"
    completed_turns = data.get("completedTurns")
    if isinstance(completed_turns, str) and completed_turns.isdecimal() and len(completed_turns) < 16:
        completed_turns = int(completed_turns)
    if type(completed_turns) is float and completed_turns.is_integer():
        completed_turns = int(completed_turns)
    if type(completed_turns) is not int or completed_turns < 0:
        completed_turns = 0
    return {
        "indexName": name,
        "sessionId": data.get("sessionId"),
        "title": title,
        "cliSessionId": data.get("cliSessionId"),
        "completedTurns": completed_turns,
        "createdAt": data.get("createdAt"),
        "createdAtIso": timestamp_to_iso(data.get("createdAt")),
        "lastActivityAt": data.get("lastActivityAt"),
        "lastActivityAtIso": timestamp_to_iso(data.get("lastActivityAt")),
        "lastFocusedAt": data.get("lastFocusedAt"),
        "lastFocusedAtIso": timestamp_to_iso(data.get("lastFocusedAt")),
        "cwd": data.get("cwd"),
        "originCwd": data.get("originCwd"),
        "model": data.get("model"),
        "isArchived": bool(data.get("isArchived", False)),
        "invalid": False,
    }


def session_field_changes(source: dict[str, Any] | None, target: dict[str, Any] | None) -> list[str]:
    if source is None or target is None:
        return []
    return [field for field in SESSION_COMPARE_FIELDS if source.get(field) != target.get(field)
            and not (field == "lastActivityAt" and source.get("lastActivityAtIso")
                     and source["lastActivityAtIso"] == target.get("lastActivityAtIso"))]


def target_ahead(source: dict | None, target: dict | None) -> bool:
    if not source or not target:
        return False
    if (target.get("completedTurns") or 0) > (source.get("completedTurns") or 0):
        return True
    left = timestamp_seconds(source.get("lastActivityAt", source.get("lastActivityAtIso")))
    right = timestamp_seconds(target.get("lastActivityAt", target.get("lastActivityAtIso")))
    return right is not None and right > 0 and (left is None or right > left)


def retained_issues(plan: dict, health: dict) -> set[str]:
    affected = set(health.get("invalidIndexes", []))
    for group in ("missingTranscripts", "invalidTranscripts"):
        affected.update(row["index"] for row in health.get(group, []))
    return {row["indexName"] for row in plan["sessions"]
            if row["kind"] == "retained" and row["indexName"] in affected}


def unresolved(health: dict) -> dict[str, str]:
    return {item["index"]: item["cliSessionId"] for item in health.get("missingTranscripts", [])}


def unchanged_gaps(health: dict, allowed: dict[str, str], current: dict, before: dict) -> bool:
    """An unrelated, byte-identical entry may stay unlinked. Never introduce a new gap."""
    if health.get("ok"):
        return True
    if not health.get("missingTranscripts") or health.get("invalidIndexes") or health.get("invalidTranscripts"):
        return False
    return all(allowed.get(name) == session and name in before and current.get(name) == before[name]
               for name, session in unresolved(health).items())


def backup_gaps(health: dict, incoming: dict, before: dict) -> dict[str, str]:
    gaps = unresolved(health)
    if not unchanged_gaps(health, gaps, incoming, before):
        raise SyncError("备份中的索引或关联对话记录无效。")
    return gaps


def gap_warning(count: int) -> str | None:
    return (f"目标原有 {count} 个入口无法定位转录。已原样保留，未修复或替换这些入口。"
            if count else None)


def detailed_plan(source: ProfileRef, target: ProfileRef, *, delete: bool = True) -> dict[str, Any]:
    plan = compute_plan(source, target, delete=delete)
    source_files = {path.name: path for path in source.index_paths()}
    target_files = {path.name: path for path in local_json_files(target.session_dir)}
    added = {item.name for item in plan.added}
    updated = {item.name for item in plan.updated}
    deleted = {item.name for item in plan.deleted}

    sessions: list[dict[str, Any]] = []
    for name in sorted(set(source_files) | set(target_files)):
        source_data = session_view(source_files.get(name), name=name)
        target_data = session_view(target_files.get(name), name=name)
        if name in added:
            kind = "added"
        elif name in updated:
            kind = "updated"
        elif name in deleted:
            kind = "deleted"
        elif name not in source_files:
            kind = "retained"
        else:
            kind = "unchanged"
        field_changes = session_field_changes(source_data, target_data)
        activity_values = [timestamp_seconds((item or {}).get("lastActivityAt")) or 0
                           for item in (source_data, target_data)]
        sessions.append(
            {
                "indexName": name,
                "kind": kind,
                "fieldChanges": field_changes,
                "branchChanged": "cliSessionId" in field_changes,
                "targetAhead": kind == "updated" and target_ahead(source_data, target_data),
                "source": source_data,
                "target": target_data,
                "sortActivity": max(activity_values, default=0),
            }
        )

    sessions.sort(key=lambda item: (-item["sortActivity"], item["indexName"]))
    counts = {
        "all": len(sessions),
        "added": len(plan.added),
        "updated": len(plan.updated),
        "deleted": len(plan.deleted),
        "unchanged": sum(item["kind"] == "unchanged" for item in sessions),
        "branchChanged": sum(item["branchChanged"] for item in sessions),
        "targetAhead": sum(item["targetAhead"] for item in sessions),
        "retained": sum(item["kind"] == "retained" for item in sessions),
    }
    return plan_to_dict(plan) | {"sessions": sessions, "counts": counts}


def source_sessions(layout: ClaudeLayout, ref: ProfileRef) -> list[dict[str, Any]]:
    """Lightweight picker entries from the whole workspace, independent of the active filter."""
    health, links = inspect_profile(layout, ref)
    issues = {name: "invalid_index" for name in health["invalidIndexes"]}
    issues.update({row["index"]: "missing_transcript" for row in health["missingTranscripts"]})
    issues.update({row["index"]: row["reason"] for row in health["invalidTranscripts"]})
    sessions = []
    for link in links:
        name = link.index.name
        entry = session_view(link.index, name=name)
        if entry is None:
            raise SyncError("来源会话已改变，请刷新后重试。")
        issue = issues.get(name)
        size = None
        if link.transcript:
            try:
                size = link.transcript.stat().st_size
            except OSError:
                issue = "unreadable"
        sessions.append({"indexName": name, "title": entry["title"], "cwd": entry.get("cwd"),
                         "completedTurns": entry.get("completedTurns", 0),
                         "lastActivityAtIso": entry.get("lastActivityAtIso"),
                         "linked": size is not None, "transcriptBytes": size,
                         "invalid": issue is not None, "issue": issue})
    sessions.sort(key=lambda item: item["lastActivityAtIso"] or "", reverse=True)
    return sessions


def profile_summary(layout: ClaudeLayout, ref: ProfileRef) -> dict[str, Any]:
    files = ref.index_paths()
    newest = max((path.stat().st_mtime for path in files), default=None)
    health = doctor_profile(layout, ref)
    return {
        "accountId": ref.account_id,
        "profileId": ref.profile_id,
        "label": ref.label,
        "sessionDir": str(ref.session_dir),
        "sessionCount": len(files),
        "newestSessionMtime": newest,
        "newestSessionIso": datetime.fromtimestamp(newest, timezone.utc).isoformat() if newest else None,
        "health": health,
    }


def dashboard_snapshot(
    layout: ClaudeLayout,
    *,
    source_value: str = "previous",
    target_value: str = "current",
    source_profile: str | None = None,
    target_profile: str | None = None,
) -> dict[str, Any]:
    source = layout.resolve_profile(source_value, source_profile)
    target = layout.resolve_profile(target_value, target_profile)
    profiles = []
    for row in layout.summarize_profiles():
        profiles.append(
            {
                "accountId": row.ref.account_id,
                "profileId": row.ref.profile_id,
                "label": row.ref.label,
                "sessionCount": row.session_count,
                "newestSessionMtime": row.newest_session_mtime,
                "newestSessionIso": (
                    datetime.fromtimestamp(row.newest_session_mtime, timezone.utc).isoformat()
                    if row.newest_session_mtime
                    else None
                ),
                "isCurrentAccount": row.is_current_account,
                "isPreviousAccount": row.is_previous_account,
            }
        )
    return {
        "generatedAt": iso_now(),
        "activeAccountId": layout.active_account_id(),
        "previousAccountId": layout.previous_account_id(),
        "source": profile_summary(layout, source),
        "target": profile_summary(layout, target),
        "plan": detailed_plan(source, target),
        "profiles": profiles,
    }


def stale_resume_ids(plan: dict[str, Any]) -> set[str]:
    stale: set[str] = set()
    for item in plan["sessions"]:
        if item["kind"] not in {"updated", "deleted"}:
            continue
        source_id = (item.get("source") or {}).get("cliSessionId")
        target_id = (item.get("target") or {}).get("cliSessionId")
        if isinstance(target_id, str) and target_id and target_id != source_id:
            stale.add(target_id)
    # A branch may also be referenced by another index that survives the operation.
    for item in plan["sessions"]:
        surviving = item.get("target") if item["kind"] == "retained" else item.get("source")
        branch = (surviving or {}).get("cliSessionId")
        if isinstance(branch, str):
            stale.discard(branch)
    return stale


def target_backend_processes(target: ProfileRef, resume_ids: set[str] | None = None) -> list[dict[str, Any]]:
    if resume_ids is not None and not resume_ids:
        return []
    try:
        output = subprocess.check_output(
            ["ps", "-Ao", "pid=,ppid=,comm="],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise SyncError("无法检查 Claude 后台进程，请稍后重试。") from exc

    markers = (
        f"/{target.account_id}/{target.profile_id}/",
        f"/{target.profile_id}/{target.account_id}/",
    )
    matches: list[dict[str, Any]] = []
    for line in output.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) != 3:
            continue
        pid_text, ppid_text, command = parts
        executable = Path(command).name
        if executable not in {"claude", "disclaimer"}:
            continue
        try:
            args = subprocess.check_output(["ps", "-p", pid_text, "-o", "args="], text=True,
                                           stderr=subprocess.DEVNULL).strip()
        except subprocess.CalledProcessError:
            continue
        if not any(marker in args for marker in markers):
            continue
        resume_match = RESUME_PATTERN.search(args)
        if not resume_match:
            continue
        resume_id = resume_match.group(1)
        if resume_ids is not None and resume_id not in resume_ids:
            continue
        matches.append(
            {
                "pid": int(pid_text),
                "ppid": int(ppid_text),
                "executable": executable,
                "resumeId": resume_id,
            }
        )
    return matches


def require_idle_branches(target: ProfileRef, resume_ids: set[str]) -> None:
    """Leave active Claude work alone, including during automatic transfers."""
    conflicts = target_backend_processes(target, resume_ids)
    if conflicts:
        raise SyncError(f"目标仍有 {len(conflicts)} 个相关会话在运行。请先保存工作并关闭相关会话，再刷新比较。")


def health_error(label: str, health: dict[str, Any]) -> str:
    return (f"{label}检查未通过：{len(health['invalidIndexes'])} 个无效索引，"
            f"{len(health['missingTranscripts'])} 份转录缺失，"
            f"{len(health.get('invalidTranscripts', []))} 份转录异常。")


def semantic_plan_same(plan: dict[str, Any]) -> bool:
    for item in plan["sessions"]:
        if item["kind"] in {"added", "deleted"}:
            return False
        if SEMANTIC_FIELDS.intersection(item["fieldChanges"]):
            return False
    return True


def no_op_mirror_result(plan: MirrorPlan) -> dict[str, Any]:
    return plan_to_dict(plan) | {
        "dryRun": False,
        "targetCountAfter": plan.target_count,
        "overallSame": True,
        "backup": None,
    }


def run_sync_workflow(
    layout: ClaudeLayout,
    source: ProfileRef,
    target: ProfileRef,
    *,
    progress: ProgressCallback | None = None,
    settle_delay: float = 5.0,
    delete: bool = True,
    automatic: bool = False,
    expected_source: dict[str, str] | None = None,
    expected_target: dict[str, str] | None = None,
    retained_missing: dict[str, str] | None = None,
    switch_guard: Callable[[], None] | None = None,
) -> dict[str, Any]:
    def emit(step_id: str, label: str, state: str, detail: str | None = None) -> None:
        if progress:
            progress(step_id, label, state, detail)

    if source.session_dir.resolve() == target.session_dir.resolve():
        raise SyncError("请选择不同的来源和目标工作区。")

    if automatic:
        from .continuity import automatic_merge
        if delete or retained_missing is not None:
            raise SyncError("自动同步只允许保留目标的合并，失联入口须由程序现场核对。")
        return automatic_merge(layout, source, target, expected_source=expected_source, expected_target=expected_target,
                               emit=emit, settle_delay=settle_delay, guard=switch_guard)

    started_at = iso_now()
    emit("scan", "扫描会话索引", "running", None)
    if expected_source is None:
        expected_source = source.index_hashes()
    if expected_target is None:
        expected_target = index_hashes(target.session_dir)
    source_health = doctor_profile(layout, source)
    if not source_health["ok"]:
        raise SyncError(health_error("来源", source_health))
    if not source_health["indexCount"]:
        raise SyncError("来源工作区没有会话，已停止同步。")
    initial_detail = detailed_plan(source, target, delete=delete)
    initial_plan = compute_plan(source, target, delete=delete)
    allowed = {} if delete else (retained_missing or {})
    if not delete:
        existing = doctor_profile(layout, target)
        retained = retained_issues(initial_detail, existing)
        missing = unresolved(existing)
        if retained != allowed.keys() or any(missing.get(name) != allowed[name] for name in retained):
            raise SyncError("要保留的目标会话存在异常。请先检查目标工作区的索引和转录。")
    emit("scan", "扫描会话索引", "completed", f"发现 {initial_plan.source_count} 个会话")

    emit("conflicts", "检查运行中的会话分支", "running", None)
    require_idle_branches(target, stale_resume_ids(initial_detail))
    emit("conflicts", "检查运行中的会话分支", "completed", "没有需要关闭的旧分支")

    def verify_links(health, label):
        if not health["ok"] and not unchanged_gaps(health, allowed, index_hashes(target.session_dir), expected_target):
            raise SyncError(health_error(label, health))

    def verify_target() -> None:
        emit("validate", "检查会话关联", "running", None)
        target_health = doctor_profile(layout, target)
        verify_links(target_health, "目标")
        if compute_plan(source, target, delete=delete).changed:
            raise SyncError("写入后会话列表已变化，请刷新比较。")
        emit("validate", "检查会话关联", "completed",
             gap_warning(len(unresolved(target_health))) or "会话索引与转录关联有效")

    action = "备份并镜像" if delete else "备份并合并"
    emit("mirror", action, "running", None)
    if initial_plan.changed:
        mirror_result = mirror_sessions(
            layout, source, target, dry_run=False, delete=delete, allow_empty_source=False,
            expected_source=expected_source, expected_target=expected_target, verify_target=verify_target,
        )
    else:
        if source.index_hashes() != expected_source or index_hashes(target.session_dir) != expected_target:
            raise SyncError("来源或目标会话已改变，请刷新后重试。")
        mirror_result = no_op_mirror_result(initial_plan)
        verify_target()
    emit("mirror", action, "completed", f"目标已有 {mirror_result['targetCountAfter']} 个会话")

    # A delayed check must never turn a no-op into a write or reapply an old
    # decision to a newly created session. Only a new preview can authorize that.
    emit("settle", "等待 Claude Desktop 稳定", "running", f"{settle_delay:g} 秒后只读复查")
    if settle_delay > 0:
        time.sleep(settle_delay)
    final_plan = detailed_plan(source, target, delete=delete)
    exact_same = not final_plan["changed"]
    semantic_same = semantic_plan_same(final_plan)
    final_health = doctor_profile(layout, target)
    verify_links(final_health, "延迟复查")
    warning = gap_warning(len(unresolved(final_health)))
    if exact_same:
        settle_detail = "延迟复查无差异"
    elif semantic_same:
        settle_detail = "对话分支一致，Claude 刷新了本地元数据"
    else:
        settle_detail = "同步后再次出现对话分支差异"
    emit("settle", "等待 Claude Desktop 稳定", "completed" if semantic_same else "failed", settle_detail)

    result = {
        "id": str(uuid.uuid4()),
        "operation": "sync",
        "status": "success" if exact_same and not warning else ("warning" if semantic_same else "failed"),
        "warning": warning,
        "startedAt": started_at,
        "completedAt": iso_now(),
        "source": {
            "accountId": source.account_id,
            "profileId": source.profile_id,
            "label": source.label,
        },
        "target": {
            "accountId": target.account_id,
            "profileId": target.profile_id,
            "label": target.label,
        },
        "counts": initial_detail["counts"],
        "mode": "mirror" if delete else "merge",
        "sourceCount": initial_plan.source_count,
        "targetCountBefore": initial_plan.target_count,
        "targetCountAfter": len(local_json_files(target.session_dir)),
        "backup": mirror_result.get("backup"),
        "stoppedBackends": [],
        "retryAttempts": [],
        "sourceHealth": source_health,
        "targetHealth": final_health,
        "exactSame": exact_same,
        "semanticSame": semantic_same,
        "remainingPlan": final_plan,
    }
    if not semantic_same:
        raise SyncError("延迟复查发现新的会话差异。已保留最新记录，请刷新比较后决定是否再次同步。")
    return result


class JsonStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.RLock()

    def read(self, default: Any) -> Any:
        with self.lock:
            if self.path.is_symlink() or not self.path.is_file():
                return default
            try:
                value = safe_load_json(self.path)
            except (ValueError, RecursionError):
                return default
            return value if value is not None else default

    def write(self, value: Any) -> None:
        with self.lock:
            if self.path.is_symlink() or (self.path.exists() and not self.path.is_file()):
                raise SyncError("设置文件无效，请检查本地目录。")
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            temp_path = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}")
            fd = os.open(temp_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(value, fh, indent=2, ensure_ascii=False, sort_keys=True)
                    fh.write("\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                temp_path.replace(self.path)
            finally:
                temp_path.unlink(missing_ok=True)


class HistoryStore:
    # Store only what the activity view needs. A workflow may return an entire
    # session comparison, process IDs or local project paths alongside the totals.
    FIELDS = (
        "jobId", "id", "operation", "automatic", "status", "startedAt", "completedAt",
        "error", "warning", "mode", "sourceCount", "targetCountBefore", "targetCountAfter",
        "sourceAccountKey", "targetAccountKey", "backup", "backupId", "size", "packagePath",
        "downloadUrl", "exactSame", "semanticSame",
    )
    ACCOUNT_FIELDS = ("accountId", "profileId", "account_id", "profile_id", "accountKey", "deployment")
    NUMBERS = {"size", "sourceCount", "targetCountBefore", "targetCountAfter", "projectCount",
               "transcriptCount", "memoryFileCount", "memoryBytes", "all", "added", "updated",
               "deleted", "retained", "unchanged", "branchChanged", "targetAhead", "skipped", "sourceCovered",
               "sourceUnavailable", "keptNewer", "continuedBranches", "manualReview", "priorCount",
               "priorUnavailable", "retainedMissing", "missingProjectDirs", "missingArchivedDirs",
               "growingTranscripts", "verifiedMemory", "sourceMemory"}
    FLAGS = {"automatic", "exactSame", "semanticSame", "globalMemoryPresent"}
    SUBFIELDS = {
        "source": ACCOUNT_FIELDS,
        "target": ACCOUNT_FIELDS,
        "counts": ("all", "added", "updated", "deleted", "retained", "unchanged", "branchChanged", "targetAhead", "skipped"),
        "context": ("projectCount", "transcriptCount", "memoryFileCount", "memoryBytes",
                    "globalMemoryPresent", "storage", "sourceCovered", "sourceUnavailable", "keptNewer",
                    "continuedBranches", "manualReview", "priorCount", "priorUnavailable", "retainedMissing",
                    "missingProjectDirs", "missingArchivedDirs", "growingTranscripts", "verifiedMemory", "sourceMemory"),
    }

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or app_state_dir() / "history.jsonl"
        self.lock = threading.RLock()

    @classmethod
    def _summary(cls, item: dict[str, Any]) -> dict[str, Any]:
        def select(data, keys):
            summary = {}
            for key in keys:
                if key not in data:
                    continue
                value = data[key]
                if key in cls.NUMBERS:
                    if type(value) is int and value >= 0:
                        summary[key] = value
                elif key in cls.FLAGS:
                    if isinstance(value, bool):
                        summary[key] = value
                elif isinstance(value, str):
                    summary[key] = value[:4096].encode("utf-8", "replace").decode("utf-8")
            return summary

        result = select(item, cls.FIELDS)
        for key, fields in cls.SUBFIELDS.items():
            if isinstance(item.get(key), dict):
                result[key] = select(item[key], fields)
        if not re.fullmatch(r"/api/packages/[a-f0-9]{32}\.crsync", result.get("downloadUrl", "")):
            result.pop("downloadUrl", None)
        return result

    def append(self, item: dict[str, Any]) -> None:
        line = json.dumps(self._summary(item), ensure_ascii=False, sort_keys=True).encode("utf-8") + b"\n"
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if self.path.is_symlink() or (self.path.exists() and (
                    not self.path.is_file() or self.path.stat().st_nlink != 1)):
                raise SyncError("运行记录文件无效。")
            flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            with os.fdopen(os.open(self.path, flags, 0o600), "a+b") as fh:
                os.fchmod(fh.fileno(), 0o600)
                # A previous interrupted append must not swallow this event.
                if fh.seek(0, os.SEEK_END):
                    fh.seek(-1, os.SEEK_END)
                    if fh.read(1) != b"\n":
                        line = b"\n" + line
                fh.write(line)

    @staticmethod
    def _newest_lines(fh):
        """Read the tail only, allowing large legacy records and UTF-8 across blocks."""
        offset = fh.seek(0, os.SEEK_END)
        fragments = []
        while offset:
            size = min(offset, 65536)
            offset -= size
            fh.seek(offset)
            parts = fh.read(size).split(b"\n")
            fragments.append(parts.pop())
            if parts:
                yield b"".join(reversed(fragments))
                yield from reversed(parts[1:])
                fragments = [parts[0]]
        if fragments:
            yield b"".join(reversed(fragments))

    def list(self, limit: int = 100) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        with self.lock:
            items = []
            if self.path.is_symlink() or not self.path.is_file():
                return []
            try:
                if self.path.stat().st_nlink != 1:
                    return []
                stream = self.path.open("rb")
            except FileNotFoundError:
                return []
            with stream:
                for line in self._newest_lines(stream):
                    if not line:
                        continue
                    try:
                        value = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(value, dict):
                        item = self._summary(value)
                        if item.get("operation") == "export":
                            path = self.path.parent / "exports" / Path(item.get("downloadUrl", "")).name
                            item["downloadAvailable"] = (not path.parent.is_symlink()
                                                         and not path.is_symlink() and path.is_file())
                        if item:
                            items.append(item)
                            if len(items) == limit:
                                break
            return items


def backup_target(layout: ClaudeLayout, manifest: dict[str, Any]) -> tuple[ClaudeLayout, ProfileRef]:
    """Match a backup to one known deployment; never write to a manifest-supplied path."""
    target = manifest.get("target")
    if not isinstance(target, dict):
        raise SyncError("备份缺少目标账号信息。")
    account = target.get("account_id") or target.get("accountId")
    profile = target.get("profile_id") or target.get("profileId")
    check_component(account)
    check_component(profile)
    deployment = target.get("deployment")
    saved = target.get("session_dir", target.get("sessionDir"))
    if saved is not None and (
        not isinstance(saved, str) or not saved or "\0" in saved or ".." in Path(saved).parts
    ):
        raise SyncError("备份的目标目录无效。")

    candidates = [layout]
    if layout.claude_dir.name in {"Claude", "Claude-3p"}:
        sibling = layout.claude_dir.with_name("Claude-3p" if layout.claude_dir.name == "Claude" else "Claude")
        if sibling.is_dir():
            other = ClaudeLayout(sibling, layout.projects_dir)
            other.backup_root = layout.backup_root
            candidates.append(other)
    matches = []
    for candidate in candidates:
        if deployment is not None and deployment != candidate.claude_dir.name:
            continue
        ref = candidate.profile_ref(account, profile)
        if saved and Path(saved).resolve() != ref.session_dir.resolve():
            continue
        # Early backups without a deployment or path must identify one existing profile.
        if not saved and not deployment and not ref.session_dir.is_dir() and ref.local_agent_dir is None:
            continue
        check_profile_path(candidate, ref)
        matches.append((candidate, ref))
    if len(matches) != 1:
        raise SyncError("无法确定备份对应的账号、组织和部署模式。")
    return matches[0]


def _check_backup_inventory(directory: Path, manifest: dict[str, Any], files: dict[str, Path]) -> None:
    count = manifest.get("targetCountBefore")
    if not directory.is_dir() or type(count) is not int or count != len(files):
        raise SyncError("备份目录缺失或会话文件数量不符。")
    if "indexHashes" not in manifest and "kind" not in manifest:
        return  # v0.4 and older index-only snapshots recorded a count, not hashes.
    hashes = manifest.get("indexHashes")
    if (not isinstance(hashes, dict) or hashes.keys() != files.keys()
            or any(not isinstance(d, str) or not re.fullmatch("[0-9a-f]{64}", d) for d in hashes.values())):
        raise SyncError("备份会话文件与校验清单不符。")


def validate_backup_indexes(backup_dir: Path, manifest: dict[str, Any]) -> dict[str, str]:
    directory = backup_dir / "target-before-sync"
    files = index_files(directory)
    _check_backup_inventory(directory, manifest, files)
    hashes = {name: file_sha256(path) for name, path in files.items()}
    if "indexHashes" in manifest and manifest["indexHashes"] != hashes:
        raise SyncError("备份会话内容校验失败。")
    return hashes


def resolve_backup(layout: ClaudeLayout, backup_id: str) -> tuple[Path, dict[str, Any]]:
    check_component(backup_id)
    directory = layout.backup_root.resolve() / backup_id
    path = directory / "manifest.json"
    if directory.is_symlink() or not directory.is_dir() or path.is_symlink() or not path.is_file():
        raise SyncError("未找到有效的备份目录或清单。")
    try:
        manifest = safe_load_json(path)
    except (OSError, ValueError, RecursionError) as exc:
        raise SyncError("无法读取备份清单。") from exc
    if not isinstance(manifest, dict) or manifest.get("kind") not in (None, "index-mirror", "account-import"):
        raise SyncError("备份清单无效。")
    return directory, manifest


def list_backups(layout: ClaudeLayout, limit: int = 100) -> list[dict[str, Any]]:
    if limit <= 0 or not layout.backup_root.is_dir():
        return []
    # Random suffixes and different deployment time zones make name order unreliable.
    dated = []
    for directory in layout.backup_root.iterdir():
        try:
            dated.append((directory.lstat().st_mtime_ns, directory))
        except FileNotFoundError:
            continue
    backups: list[dict[str, Any]] = []
    for _, directory in sorted(dated, reverse=True):
        try:
            _, manifest = resolve_backup(layout, directory.name)
        except (SyncError, OSError):
            continue
        files: dict[str, Path] = {}
        target = None
        error = None
        try:
            selected, ref = backup_target(layout, manifest)
            deployment = selected.claude_dir.name
            target = manifest["target"] | {
                "accountId": ref.account_id, "profileId": ref.profile_id,
                "deployment": deployment, "accountKey": f"{deployment}/{ref.account_id}",
            }
            indexes = directory / "target-before-sync"
            files = index_files(indexes)
            # Listing checks names and counts only. Hash the actual bytes on restore.
            _check_backup_inventory(indexes, manifest, files)
        except SyncError as exc:
            error = str(exc)
        except (OSError, RuntimeError):
            error = "无法读取备份文件或目标目录。"
        backups.append(
            {
                "id": directory.name,
                "path": str(directory),
                "kind": manifest.get("kind", "index-mirror"),
                "integrity": "invalid" if error else ("checksummed" if "indexHashes" in manifest else "legacy"),
                "restoreError": error,
                "createdAt": manifest.get("createdAt"),
                "source": manifest.get("source"),
                "target": target,
                "sourceCount": manifest.get("sourceCount", 0),
                "targetCountBefore": manifest.get("targetCountBefore", len(files)),
                "backupFileCount": len(files),
                "contextFileCount": len(manifest["mutations"]) if isinstance(manifest.get("mutations"), list) else 0,
                "counts": {
                    key: len(manifest[key]) if isinstance(manifest.get(key), list) else 0
                    for key in ("added", "updated", "deleted")
                },
            }
        )
        if len(backups) >= limit:
            break
    return sorted(backups, key=lambda row: str(row["createdAt"]), reverse=True)


def restore_backup_workflow(
    layout: ClaudeLayout,
    backup_id: str,
    *,
    progress: ProgressCallback | None = None,
    review: RestoreReview | None = None,
) -> dict[str, Any]:
    def emit(step_id: str, label: str, state: str, detail: str | None = None) -> None:
        if progress:
            progress(step_id, label, state, detail)

    started_at = iso_now()
    emit("scan", "校验备份", "running")
    backup_dir, manifest = resolve_backup(layout, backup_id)
    if manifest.get("kind") == "account-import":
        raise SyncError("迁移备份需要同时恢复上下文和会话。")
    layout, target = backup_target(layout, manifest)
    source = ProfileRef("backup", backup_id, backup_dir / "target-before-sync", None)
    incoming = validate_backup_indexes(backup_dir, manifest)
    before = index_hashes(target.session_dir)
    if review is not None:
        review.verify(backup_dir, manifest, target, incoming, before, [], layout=layout)
    allowed = backup_gaps(doctor_profile(layout, source), incoming, before)
    emit("scan", "校验备份", "completed", f"发现 {len(incoming)} 个会话")
    plan_detail = detailed_plan(source, target)
    require_idle_branches(target, stale_resume_ids(plan_detail))
    emit("mirror", "恢复备份", "running", None)

    health: dict[str, Any] = {}

    def verify_target() -> None:
        health.update(doctor_profile(layout, target))
        if not health["ok"] and not unchanged_gaps(health, allowed, index_hashes(target.session_dir), before):
            raise SyncError("恢复后的索引或关联对话记录无效。")

    result = mirror_sessions(
        layout,
        source,
        target,
        dry_run=False,
        delete=True,
        allow_empty_source=True,
        expected_source=incoming,
        expected_target=before,
        verify_target=verify_target,
    )
    emit("mirror", "恢复备份", "completed", f"已恢复 {result['targetCountAfter']} 个会话")
    return {
        "id": str(uuid.uuid4()),
        "operation": "restore",
        "status": "success" if health["ok"] else "warning",
        "warning": gap_warning(len(unresolved(health))),
        "startedAt": started_at,
        "completedAt": iso_now(),
        "backupId": backup_id,
        "source": {"accountId": "backup", "profileId": backup_id, "label": backup_id},
        "target": {
            "accountId": target.account_id, "profileId": target.profile_id, "label": target.label,
            "deployment": layout.claude_dir.name, "accountKey": f"{layout.claude_dir.name}/{target.account_id}",
        },
        "counts": plan_detail["counts"],
        "targetCountAfter": result["targetCountAfter"],
        "backup": result.get("backup"),
        "stoppedBackends": [],
        "targetHealth": health,
        "exactSame": True,
        "semanticSame": True,
    }

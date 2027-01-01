from __future__ import annotations

import argparse
import errno
import hashlib
import json
import mimetypes
import os
import plistlib
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
import webbrowser
from datetime import datetime
from functools import lru_cache
from http import HTTPStatus
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import __version__
from .cli import (
    ClaudeLayout, SyncError, default_claude_dir, default_projects_dir, doctor_profile,
    file_stamp, safe_load_json, valid_component,
)
from .bundles import MAX_BYTES, check_password, export_bundle, export_version, open_bundle, private_dir
from .restore_preview import RestorePreviews
from .storage import package_inventory
from .transfers import AccountTransfers, restore_import
from .workflow import (
    HistoryStore,
    JsonStore,
    app_state_dir,
    health_error,
    iso_now,
    list_backups,
    restore_backup_workflow,
    run_sync_workflow,
)


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 47631
LAUNCH_AGENT_LABEL = "com.beiciccc.claude-recent-sync"


class SettingsStore:
    def __init__(self) -> None:
        self.store = JsonStore(app_state_dir() / "settings.json")
        self.auto_revision = 0

    def get(self) -> dict[str, Any]:
        value = self.store.read({})
        if not isinstance(value, dict):
            value = {}
        return {
            "autoSync": value.get("autoSync") is True,
            "launchAtLogin": launch_agent_path().exists(),
            **{key: value.get(key) if isinstance(value.get(key), str) else None
               for key in ("lastActiveAccountId", "lastAutoSyncAt", "lastAutoError", "lastAutoWarning")},
        }

    def update(self, values: dict[str, Any]) -> dict[str, Any]:
        # Serialize the entire read/modify/write against watcher and UI updates.
        with self.store.lock:
            current = self.store.read({})
            if not isinstance(current, dict):
                current = {}
            enabled = current.get("autoSync") is True
            current.update(values)
            self.store.write(current)
            if enabled != (current.get("autoSync") is True):
                self.auto_revision += 1
            return self.get()


def launch_agent_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCH_AGENT_LABEL}.plist"


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def ui_launcher_path() -> Path:
    source_launcher = repo_root() / "bin" / "claude-recent-sync-ui"
    if source_launcher.exists():
        return source_launcher
    installed = shutil.which("claude-recent-sync-ui")
    if installed:
        return Path(installed)
    raise SyncError("The UI launcher could not be located.")


def set_launch_at_login(enabled: bool, *, port: int) -> None:
    path = launch_agent_path()
    if not enabled:
        path.unlink(missing_ok=True)
        return

    state_dir = app_state_dir()
    state_dir.mkdir(parents=True, exist_ok=True)
    launcher = ui_launcher_path()
    payload = {
        "Label": LAUNCH_AGENT_LABEL,
        "ProgramArguments": [str(launcher), "--no-browser", "--port", str(port)],
        "WorkingDirectory": str(repo_root()),
        "RunAtLoad": True,
        "ProcessType": "Interactive",
        "LimitLoadToSessionType": "Aqua",
        "StandardOutPath": str(state_dir / "server.log"),
        "StandardErrorPath": str(state_dir / "server-error.log"),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".plist.tmp")
    with temporary.open("wb") as fh:
        plistlib.dump(payload, fh, sort_keys=True)
    temporary.replace(path)


class JobManager:
    MAX_JOBS = 32

    def __init__(self, layout: ClaudeLayout, history: HistoryStore) -> None:
        self.layout = layout
        self.history = history
        self.lock = threading.RLock()
        self.jobs: dict[str, dict[str, Any]] = {}
        self.running_id: str | None = None
        self.restore_previews = RestorePreviews(layout)

    def _new_job(self, operation: str, *, automatic: bool) -> dict[str, Any]:
        if self.running_id:
            raise SyncError("另一个任务正在运行，请等待完成。")
        while len(self.jobs) >= self.MAX_JOBS:
            self.jobs.pop(next(iter(self.jobs)))
        job_id = str(uuid.uuid4())
        job = {
            "id": job_id,
            "operation": operation,
            "automatic": automatic,
            "status": "queued",
            "createdAt": iso_now(),
            "completedAt": None,
            "steps": [],
            "result": None,
            "error": None,
        }
        self.jobs[job_id] = job
        self.running_id = job_id
        return job

    def _progress(self, job_id: str, step_id: str, label: str, state: str, detail: str | None = None) -> None:
        with self.lock:
            if self.running_id != job_id:
                return
            job = self.jobs[job_id]
            existing = next((item for item in job["steps"] if item["id"] == step_id), None)
            payload = {"id": step_id, "label": label, "state": state, "detail": detail}
            if existing is None:
                job["steps"].append(payload)
            else:
                existing.update(payload)
            job["status"] = "running"

    def _finish(self, job_id: str, result: dict[str, Any] | None, error: Exception | None,
                metadata: dict[str, Any] | None = None) -> None:
        with self.lock:
            if self.running_id != job_id:
                return
            job = self.jobs[job_id]
            job["completedAt"] = iso_now()
            try:
                if not isinstance(result, dict) or result.get("status", "success") not in ("success", "warning"):
                    error = error or SyncError((result.get("error") if isinstance(result, dict) else None)
                                               or "任务没有返回有效结果。")
                if error is None:
                    job["status"] = result.get("status", "success")
                    # /api/state embeds the latest job; never resend an entire comparison.
                    job["result"] = {k: v for k, v in result.items()
                                     if k not in ("remainingPlan", "stoppedBackends", "retryAttempts")}
                else:
                    job["status"] = "failed"
                    job["error"] = (str(error) or "任务未能完成。")[:4096]
                active_steps = [step for step in job["steps"] if step["state"] == "running"]
                if error and not active_steps:
                    active_steps.append({"id": "error", "label": "任务失败"})
                    job["steps"].extend(active_steps)
                for step in active_steps:
                    if error:
                        step.update({"state": "failed", "detail": job["error"]})
                    else:
                        step["state"] = "completed"

                event = dict(metadata or {})
                event.update(job["result"] or {})
                event.setdefault("id", job_id)
                event.update(jobId=job_id, operation=job["operation"], automatic=job["automatic"],
                             status=job["status"], startedAt=job["createdAt"], completedAt=job["completedAt"])
                if error:
                    event["error"] = job["error"]
                try:
                    self.history.append(event)
                except Exception:
                    # A logging failure cannot undo a completed transfer or mask a task failure.
                    job["historyError"] = "未能保存运行记录，请检查磁盘空间和目录权限。"
                    job["steps"].append({"id": "history", "label": "保存运行记录", "state": "failed",
                                         "detail": job["historyError"]})
            finally:
                self.running_id = None

    def _start(self, operation, run, *, automatic=False, metadata=None) -> str:
        with self.lock:
            job_id = self._new_job(operation, automatic=automatic)["id"]

        def worker():
            result = error = None
            try:
                result = run(lambda *args: self._progress(job_id, *args))
            except Exception as exc:
                error = exc
            finally:
                self._finish(job_id, result, error, metadata)

        try:
            threading.Thread(target=worker, name=f"{operation}-{job_id[:8]}", daemon=False).start()
        except Exception as exc:
            self._finish(job_id, None, exc, metadata)
            raise SyncError("无法启动任务，请稍后重试。") from exc
        return job_id

    def start_task(self, operation, run) -> str:
        return self._start(operation, run)

    @staticmethod
    def _valid_id(value) -> bool:
        return (isinstance(value, str) and value.strip() == value and bool(value)
                and not value.startswith(".") and value not in ("current", "previous")
                and not any(c in value for c in ("/", "\\", "\x00")))

    def _exact_profile(self, account, profile, *, source: bool):
        # The CLI accepts aliases, prefixes and mtime ranking. None of them are
        # reliable identities for a background write.
        from .cli import NON_ACCOUNT_DIRS, index_files

        roots = (self.layout.code_sessions_dir, self.layout.local_agent_dir)
        if not self._valid_id(account) or account in NON_ACCOUNT_DIRS:
            raise SyncError("账号标识无效，请手动选择同步账号。")
        if self.layout.claude_dir.is_symlink() or any(root.is_symlink() or (root / account).is_symlink() for root in roots):
            raise SyncError("账号目录含符号链接，已跳过自动同步。")
        if not any(p.name == account and p.is_dir() for root in roots if root.is_dir() for p in root.iterdir()):
            raise SyncError("账号已变化，请手动选择同步账号。")
        profiles = self.layout.profile_ids_for_account(account)
        if profile is not None:
            profiles = [p for p in profiles if p == profile]
        populated = []
        for candidate in profiles:
            if (not self._valid_id(candidate)
                    or any((root / account / candidate).is_symlink() for root in roots)):
                raise SyncError("工作区目录无效，请检查账号。")
            directory = self.layout.code_sessions_dir / account / candidate
            if index_files(directory):
                populated.append(candidate)
        if source and not populated:
            raise SyncError("来源账号没有可同步的 Code 会话。")
        choices = populated or profiles
        if len(choices) != 1:
            raise SyncError("无法确定唯一的 Code 工作区，请手动选择工作区后同步。")
        return self.layout.profile_ref(account, choices[0])

    def start_sync(
        self,
        *,
        source_value: str,
        target_value: str,
        source_profile: str | None = None,
        target_profile: str | None = None,
        automatic: bool = False,
        settle_delay: float = 5.0,
        check_enabled=None,
    ) -> str:
        def run(progress):
            if automatic and source_value == target_value:
                raise SyncError("来源与目标账号相同。")
            source = self._exact_profile(source_value, source_profile, source=True)
            target = self._exact_profile(target_value, target_profile, source=False)

            def check_target():
                if check_enabled:
                    check_enabled()
                if (self.layout.active_account_id() != target_value or not self.ordinary_mode()
                        or not source.same_code_workspace(self._exact_profile(source_value, source_profile, source=True))
                        or not target.same_code_workspace(self._exact_profile(target_value, target_profile, source=False))):
                    raise SyncError("登录账号或工作区已变化，已停止自动同步。")

            def report(step, label, state, detail=None):
                if automatic and state == "running" and step in ("conflicts", "mirror"):
                    check_target()
                progress(step, label, state, detail)

            if automatic:
                check_target()
            result = run_sync_workflow(
                self.layout, source, target, progress=report, settle_delay=settle_delay,
                delete=not automatic, automatic=automatic, switch_guard=check_target if automatic else None,
            )
            deployment = self.layout.claude_dir.name
            for key, ref in (("source", source), ("target", target)):
                result.setdefault(key, {}).update(accountId=ref.account_id, profileId=ref.profile_id,
                                                   accountKey=deployment + "/" + ref.account_id, deployment=deployment)
            result["mode"] = "merge" if automatic else "mirror"
            return result

        metadata = {"mode": "merge" if automatic else "mirror"}
        for side, account in (("source", source_value), ("target", target_value)):
            if self._valid_id(account):
                metadata[side] = {"accountId": account, "deployment": self.layout.claude_dir.name}
        return self._start("sync", run, automatic=automatic, metadata=metadata)

    def ordinary_mode(self) -> bool:
        if self.layout.claude_dir.name != "Claude":
            return False
        config = self.layout.claude_dir / "claude_desktop_config.json"
        if not config.exists():
            return True
        data = JsonStore(config).read(None)
        return isinstance(data, dict) and data.get("deploymentMode") != "3p"

    def start_restore(self, *, backup_id: str, restore_plan_id: str | None = None) -> str:
        def run(progress):
            from .workflow import resolve_backup
            directory, manifest = resolve_backup(self.layout, backup_id)
            if manifest.get("kind") == "account-import":
                progress("restore", "恢复账号与记忆", "running")
                return restore_import(directory, self.layout, review=review)
            return restore_backup_workflow(self.layout, backup_id, progress=progress, review=review)

        with self.lock:
            if self.running_id:
                raise SyncError("另一个任务正在运行，请等待完成。")
            review = self.restore_previews.consume(backup_id, restore_plan_id)
            return self._start("restore", run, metadata={"backupId": backup_id})

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self.lock:
            if job_id in self.jobs:
                return json.loads(json.dumps(self.jobs[job_id]))
        # A browser can still be polling after a server restart or cache eviction.
        if not re.fullmatch(r"[0-9a-f-]{36}", job_id):
            return None
        for event in self.history.list():
            if event.get("jobId") != job_id or event.get("status") not in ("success", "warning", "failed"):
                continue
            failed = event["status"] == "failed"
            if event.get("downloadAvailable") is False:
                event.pop("downloadUrl", None)
            return {
                "id": job_id, "operation": event.get("operation", "sync"), "automatic": event.get("automatic", False),
                "status": event["status"], "createdAt": event.get("startedAt"), "completedAt": event.get("completedAt"),
                "steps": [{"id": "history", "label": "任务失败" if failed else "任务已完成",
                           "state": "failed" if failed else "completed", "detail": event.get("error")}],
                "result": None if failed else event, "error": event.get("error"),
            }
        return None

    @staticmethod
    def summary(job: dict[str, Any] | None) -> dict[str, Any] | None:
        if job is None:
            return None
        return {key: job[key] for key in ("id", "operation", "status", "automatic")}

    def latest(self, *, summary: bool = False) -> dict[str, Any] | None:
        with self.lock:
            if not self.jobs:
                return None
            job = next(reversed(self.jobs.values()))
            if summary:
                # Do not even serialize the step details or results on the polling path.
                return self.summary(job)
            return json.loads(json.dumps(job))


class AutoSyncWatcher:
    # Desktop writes the login marker before initializing a new Code workspace.
    POLL_SECONDS = 1.0
    WORKSPACE_GRACE = 45.0

    def __init__(self, layout: ClaudeLayout, jobs: JobManager, settings: SettingsStore) -> None:
        self.layout = layout
        self.jobs = jobs
        self.settings = settings
        self.stop_event = threading.Event()
        self.pending: tuple[str, str] | None = None
        self.baseline: str | None = None
        self.candidate: tuple[str, str | None] | None = None
        self.candidate_since = 0.0
        self.settling_login: str | None = None
        self.interrupted = False
        self.auto_revision = settings.auto_revision
        self.thread = threading.Thread(target=self._run, name="account-switch-watcher", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()

    def _check_enabled(self) -> None:
        if (self.stop_event.is_set() or not self.settings.get()["autoSync"]
                or self.auto_revision != self.settings.auto_revision):
            raise SyncError("自动同步设置已变化，本次操作已停止。")

    def _tick(self) -> None:
        if self.pending:
            job_id, target = self.pending
            job = self.jobs.get(job_id)
            current = self.layout.active_account_id()
            if not self.jobs.ordinary_mode():
                self.interrupted = True
            if job and job["status"] in {"queued", "running"}:
                # A second switch during the read-only settle window can be
                # verified again after this job. Never queue a chain of logins.
                if self.jobs._valid_id(current) and current != target:
                    settled = any(row["id"] == "settle" for row in job["steps"])
                    if not settled or self.settling_login not in (None, current):
                        self.interrupted = True
                    self.settling_login = current
                elif current == target:
                    self.settling_login = None
                return
            values: dict[str, Any] = {"lastActiveAccountId": target, "lastAutoWarning": None}
            self.baseline = None
            if job and job["status"] in {"success", "warning"}:
                result = job.get("result") or {}
                values.update({"lastAutoSyncAt": job.get("completedAt") or iso_now(),
                               "lastAutoWarning": result.get("warning"),
                               "lastAutoError": job.get("historyError")})
                last = self.jobs.latest(summary=True) or {}
                if (not self.interrupted and last.get("id") == job_id
                        and self.settling_login in (None, current)
                        and not (result.get("context") or {}).get("manualReview")):
                    self.baseline = target
                elif current and current != target:
                    values["lastAutoError"] = "换号期间登录或工作区再次变化，后续账号未自动写入。请手动核对。"
            else:
                values["lastAutoError"] = (job or {}).get("error") or "自动同步失败，请手动核对账号。"
            self.settings.update(values)
            self.pending = None
            self.settling_login = None
            self.interrupted = False

        with self.settings.store.lock:
            settings = self.settings.get()
            revision = self.settings.auto_revision
        current = self.layout.active_account_id()
        enabled = settings["autoSync"] and self.jobs.ordinary_mode()
        if not enabled or self.auto_revision != revision:
            self.baseline = self.candidate = None
            self.auto_revision = revision
        if not self.jobs._valid_id(current):
            self.candidate = None
            return
        if not self.baseline or self.baseline == current:
            # Observe a fresh baseline on startup and when enabled. A persisted
            # login may be stale after an offline switch or manual import.
            if settings.get("lastActiveAccountId") != current:
                self.settings.update({"lastActiveAccountId": current})
            self.baseline = current if enabled else None
            self.candidate = None
            return
        # Confirm two consecutive observations with no intervening manual job.
        # Checking the marker and reserving the next slot must be atomic.
        try:
            with self.jobs.lock:
                marker = next(reversed(self.jobs.jobs), None)
                if self.jobs.running_id or (self.candidate and self.candidate[1] != marker):
                    raise SyncError("换号期间有另一个任务，已跳过自动同步，请手动核对。")
                if self.candidate != (current, marker):
                    self.candidate = (current, marker)
                    self.candidate_since = time.monotonic()
                    return
                if (not self.layout.profile_ids_for_account(current)
                        and time.monotonic() - self.candidate_since < self.WORKSPACE_GRACE):
                    # Keep the confirmed source until the destination actually exists.
                    return
                job_id = self.jobs.start_sync(source_value=self.baseline, target_value=current,
                                              automatic=True, check_enabled=self._check_enabled)
        except SyncError as exc:
            self.candidate = None
            self.baseline = current
            self.settings.update({"lastActiveAccountId": current, "lastAutoError": str(exc), "lastAutoWarning": None})
            return
        self.candidate = None
        self.pending = (job_id, current)

    def _run(self) -> None:
        while not self.stop_event.is_set():
            try:
                self._tick()
            except (OSError, ValueError, RecursionError, SyncError):
                # A login file may be unavailable while Claude replaces it.
                self.baseline = self.candidate = None
                if self.pending:
                    self.interrupted = True
            self.stop_event.wait(self.POLL_SECONDS)


def _metadata_stamp(path: Path) -> tuple[int, ...] | None:
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return file_stamp(info) if stat.S_ISREG(info.st_mode) else None


@lru_cache(maxsize=16)
def _login_field(path: Path, stamp: tuple[int, ...] | None, field: str) -> str | None:
    # Cache only the selected value for this file version, never a full Claude config.
    if stamp is None:
        return None
    data = safe_load_json(path)
    value = data.get(field) if isinstance(data, dict) else None
    if field == "deploymentMode":
        return "3p" if value == "3p" else None
    return value if valid_component(value) and len(value) <= 255 else None


class AppContext:
    def __init__(self, layout: ClaudeLayout, *, port: int, state_dir: Path | None = None) -> None:
        self.layout = layout
        self.port = port
        self.csrf_token = secrets.token_urlsafe(32)
        # A public incarnation ID changes on restart, independently of the private CSRF token.
        self.server_id = uuid.uuid4().hex
        self.state_dir = private_dir(state_dir or app_state_dir())
        if state_dir is not None:
            layout.backup_root = self.state_dir / "backups"
        self.settings = SettingsStore()
        self.settings.store = JsonStore(self.state_dir / "settings.json")
        self.history = HistoryStore(self.state_dir / "history.jsonl")
        self.jobs = JobManager(layout, self.history)
        self.transfers = AccountTransfers(layout, self.state_dir)
        self.watcher = AutoSyncWatcher(layout, self.jobs, self.settings)
        current = layout.active_account_id()
        if current and not self.settings.get().get("lastActiveAccountId"):
            self.settings.update({"lastActiveAccountId": current})

    def activity(self) -> dict[str, Any]:
        """Cheap hints for visible windows. Never generate a preview or read session data here."""
        return self._activity(self.jobs.latest(summary=True))

    def _activity(self, job: dict[str, Any] | None) -> dict[str, Any]:
        primary = self.layout.claude_dir
        roots = [primary]
        if primary.name in {"Claude", "Claude-3p"}:
            roots = [primary.with_name("Claude"), primary.with_name("Claude-3p")]
        signed_in = []
        for root in roots:
            if root.is_symlink():
                continue
            path = root / "cowork-enabled-cli-ops.json"
            account = _login_field(path, _metadata_stamp(path), "ownerAccountId")
            if account:
                signed_in.append(f"{root.name}/{account}")
        active = signed_in[0] if signed_in else None
        if len(signed_in) > 1:
            config = roots[0] / "claude_desktop_config.json"
            if _login_field(config, _metadata_stamp(config), "deploymentMode") == "3p":
                active = signed_in[1]

        # A revision includes display labels and the login item, but neither the
        # actual labels nor possibly sensitive settings/errors are returned here.
        revision = (_metadata_stamp(self.settings.store.path), launch_agent_path().exists(),
                    _metadata_stamp(self.state_dir / "account-emails.json"))
        return {
            "version": __version__, "serverId": self.server_id,
            "activeAccountKey": active, "signedInKeys": signed_in,
            "settingsRevision": hashlib.blake2s(repr(revision).encode(), digest_size=12).hexdigest(),
            "latestJob": job,
        }

    def state(self, query: dict[str, list[str]]) -> dict[str, Any]:
        source_value = first_query_value(query, "source", None)
        target_value = first_query_value(query, "target", None)
        source_profile = first_query_value(query, "sourceProfile", None)
        target_profile = first_query_value(query, "targetProfile", None)
        try:
            mappings = json.loads(first_query_value(query, "mappings", "{}"))
            if not isinstance(mappings, dict):
                raise ValueError()
        except (ValueError, TypeError) as exc:
            raise SyncError("项目路径映射无效。") from exc
        snapshot = self.transfers.preview(
            source_key=source_value,
            target_key=target_value,
            source_profile=source_profile,
            target_profile=target_profile,
            include_global=first_query_value(query, "includeGlobal", "true") == "true",
            mappings=mappings,
            mode=first_query_value(query, "mode", "mirror"),
            selected_indexes=query.get("selectedIndexes"),
        )
        latest = self.jobs.latest()
        return snapshot | {
            "csrfToken": self.csrf_token,
            "version": __version__,
            "settings": self.settings.get(),
            "latestJob": latest,
            "activity": self._activity(self.jobs.summary(latest)),
        }

    def check_profile(self, key: str, profile: str) -> str:
        rows = self.transfers.accounts()
        layout, ref = self.transfers.catalog.resolve(key, profile, rows=rows)
        target = {"accountId": ref.account_id, "profileId": ref.profile_id, **self.transfers.identity(key, rows)}

        def run(progress):
            def report(done, total):
                progress("check", "逐行检查会话转录", "running", f"{done} / {total} 个会话")

            health = doctor_profile(layout, ref, deep=True, progress=report)
            warning = None if health["ok"] else health_error("完整", health)
            progress("check", "逐行检查会话转录", "completed",
                     warning or f"已检查 {health['indexCount']} 个会话")
            return {"id": uuid.uuid4().hex, "operation": "check", "completedAt": iso_now(),
                    "status": "warning" if warning else "success", "warning": warning,
                    "target": target, "targetCountAfter": health["indexCount"], "targetHealth": health}

        return self.jobs.start_task("check", run)

    def remove_copy(self, item_id: str) -> str:
        def run(progress):
            progress("cleanup", "核对并移除本机副本", "running")
            result = self.transfers.remove_copy(item_id)
            progress("cleanup", "已移除本机副本", "completed", "备份和 Claude 工作区保持不变")
            return {"id": uuid.uuid4().hex, "operation": "cleanup", "status": "success",
                    "completedAt": iso_now(), "removedItemId": result["id"], "size": result["size"],
                    "removedAccountKey": result.get("accountKey")}

        return self.jobs.start_task("cleanup", run)

    def upload_capacity(self):
        free = shutil.disk_usage(self.state_dir).free
        # Upload, encrypted working copy, and clear tar archive can coexist.
        available = max(0, free - 64 * 1024 ** 2)
        return {"availableBytes": free, "maxUploadBytes": min(MAX_BYTES, available // 3)}

    def export_account(self, body):
        key = str(body.get("source") or "")
        layout, ref = self.transfers.catalog.resolve(key, body.get("sourceProfile"))
        ref = ref.select_indexes(body.get("selectedIndexes"))
        reviewed = required_text(body, "exportVersion", "来源版本") if "exportVersion" in body else None
        # Older clients lack a preview version. Still hold them to the state accepted here.
        version = export_version(layout, ref, expected=reviewed)
        identity = self.transfers.identity(key)
        token = uuid.uuid4().hex
        path = private_dir(self.state_dir / "exports") / (token + ".crsync")

        def run(progress):
            result = export_bundle(layout, ref, path, str(body.get("password") or ""),
                                   include_global=body.get("includeGlobal", True), progress=progress,
                                   account_email=identity["email"], expected_version=version)
            result["downloadUrl"] = "/api/packages/" + path.name
            return result

        return self.jobs.start_task("export", run)

    def open_account(self, body):
        upload = str(body.get("uploadId") or "")
        if not re.fullmatch(r"[a-f0-9]{32}", upload):
            raise SyncError("无效的上传文件。")
        path = self.state_dir / "uploads" / (upload + ".crsync")
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            raise SyncError("上传文件不存在。")
        token = uuid.uuid4().hex
        destination = private_dir(self.state_dir / "imports") / token

        def run(progress):
            progress("package", "解密并校验迁移包", "running", None)
            data = open_bundle(path, destination, str(body.get("password") or ""), progress=progress)
            path.unlink()
            return {"id": token, "operation": "import", "status": "success", "completedAt": iso_now(),
                    "sourceAccountKey": "package:" + token, "targetCountAfter": data["indexCount"],
                    "source": {"accountId": data["accountId"], "profileId": data["profileId"],
                               **self.transfers.identity("package:" + token)},
                    "context": data["context"]}

        return self.jobs.start_task("import", run)


def first_query_value(query: dict[str, list[str]], key: str, default: str | None) -> str | None:
    values = query.get(key)
    if not values:
        return default
    value = values[0].strip()
    return value or default


class RequestError(SyncError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def required_text(body: dict[str, Any], key: str, label: str) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise SyncError(f"请提供有效的{label}。")
    return value


def preview_query(body: dict[str, Any]) -> dict[str, list[str]]:
    """Adapt the CSRF-protected JSON preview to the same state path used at first load."""
    fields = {"source": "来源账号", "target": "目标账号", "sourceProfile": "来源工作区", "targetProfile": "目标工作区"}
    if body.keys() - fields.keys() - {"mode", "mappings", "includeGlobal", "selectedIndexes"}:
        raise SyncError("比较参数无效，请重新选择会话。")
    query = {key: [required_text(body, key, label)] for key, label in fields.items() if body.get(key) is not None}
    mode = body.get("mode", "merge")
    include_global = body.get("includeGlobal", False)
    mappings = body.get("mappings", {})
    if mode not in ("merge", "mirror") or not isinstance(include_global, bool):
        raise SyncError("同步方式或全局记忆选项无效。")
    if not isinstance(mappings, dict) or not all(isinstance(value, str) for value in mappings.values()):
        raise SyncError("项目路径映射无效。")
    query.update(mode=[mode], includeGlobal=[json.dumps(include_global)], mappings=[json.dumps(mappings)])
    if body.get("selectedIndexes") is not None:
        query["selectedIndexes"] = body["selectedIndexes"]
    return query


def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise SyncError("请求包含重复字段，请刷新后重试。")
    return data


class AppRequestHandler(BaseHTTPRequestHandler):
    server_version = f"ClaudeRecentSync/{__version__}"
    timeout = 15
    upload_timeout = 60

    @property
    def context(self) -> AppContext:
        return self.server.context  # type: ignore[attr-defined]

    @property
    def static_dir(self) -> Path:
        return self.server.static_dir  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:
        return

    def end_headers(self) -> None:
        self.response_started = True
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        super().end_headers()

    def send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8", "backslashreplace")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_error_json(self, status: int, message: str) -> None:
        # Never append a second HTTP response to an interrupted download.
        if self.response_started:
            self.close_connection = True
            return
        try:
            self.send_json({"error": message}, status=status)
        except (ConnectionError, socket.timeout):
            self.close_connection = True

    def dispatch(self) -> None:
        self.response_started = False
        try:
            self.require_local_host()
            try:
                parsed = urllib.parse.urlsplit(self.path)
            except ValueError as exc:
                raise SyncError("请求地址无效。") from exc
            if parsed.scheme or parsed.netloc or not parsed.path.startswith("/") or "\x00" in parsed.path:
                raise SyncError("请求地址无效。")
            if self.command == "POST":
                self.require_csrf()
                self.handle_post(parsed.path)
            else:
                self.handle_get(parsed.path, parsed.query)
        except RequestError as exc:
            self.send_error_json(exc.status, str(exc))
        except SyncError as exc:
            self.send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
        except (socket.timeout, TimeoutError):
            self.send_error_json(HTTPStatus.REQUEST_TIMEOUT, "接收请求超时，请重新提交。")
        except ConnectionError:
            self.close_connection = True
        except OSError as exc:
            if exc.errno in {errno.ENOSPC, errno.EDQUOT}:
                self.send_error_json(HTTPStatus.INSUFFICIENT_STORAGE, "磁盘空间不足，请清理后重试。")
            else:
                self.send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, "无法读写本机数据，请检查目录和权限。")
        except Exception:
            self.send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, "本机服务处理请求失败，请刷新后重试。")

    do_GET = do_HEAD = do_POST = dispatch

    def handle_get(self, path: str, query_string: str) -> None:
        if path == "/api/ping":
            self.send_json({"app": "claude-recent-sync", "version": __version__})
            return
        if path == "/api/activity":
            self.send_json(self.context.activity())
            return
        if path == "/api/switch-check":
            from .continuity import switch_readiness
            self.send_json(switch_readiness(self.context.layout, self.context.jobs,
                                            self.context.settings.get()["autoSync"]))
            return
        if path == "/api/state":
            try:
                query = urllib.parse.parse_qs(query_string, keep_blank_values=True, errors="strict", max_num_fields=64)
            except ValueError as exc:
                raise SyncError("比较参数无效，请检查账号和路径。") from exc
            if any(len(values) != 1 for values in query.values()):
                raise SyncError("比较参数重复，请刷新后重试。")
            if "selectedIndexes" in query:
                raise SyncError("选择部分会话时请使用 POST /api/preview。")
            if query.get("includeGlobal", ["true"])[0] not in {"true", "false"}:
                raise SyncError("全局记忆选项必须是 true 或 false。")
            try:
                self.send_json(self.context.state(query))
            except RecursionError as exc:
                raise SyncError("项目路径映射无效。") from exc
            return
        if path == "/api/packages/capacity":
            self.send_json(self.context.upload_capacity())
            return
        if path == "/api/storage":
            inventory = package_inventory(self.context.state_dir)
            inventory["availableBytes"] = shutil.disk_usage(self.context.state_dir).free
            self.send_json(inventory)
            return
        if path == "/api/history":
            self.send_json(
                {
                    "events": self.context.history.list(),
                    "backups": list_backups(self.context.layout),
                }
            )
            return
        if path.startswith("/api/packages/"):
            self.download_package(path[len("/api/packages/"):])
            return
        if path.startswith("/api/jobs/"):
            job_id = path[len("/api/jobs/"):]
            job = self.context.jobs.get(job_id)
            if not job:
                raise RequestError(HTTPStatus.NOT_FOUND, "任务不存在或已过期，请刷新后查看运行记录。")
            self.send_json(job)
            return
        if path.startswith("/api/"):
            raise RequestError(HTTPStatus.NOT_FOUND, "请求的接口不存在。")
        self.serve_static(path)

    def download_package(self, name: str) -> None:
        if not re.fullmatch(r"[a-f0-9]{32}\.crsync", name):
            raise RequestError(HTTPStatus.NOT_FOUND, "未知的迁移包。")
        path = self.context.state_dir / "exports" / name
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            raise RequestError(HTTPStatus.NOT_FOUND, "迁移包不存在，请重新导出。")
        try:
            stream = path.open("rb")
        except FileNotFoundError as exc:
            raise RequestError(HTTPStatus.NOT_FOUND, "迁移包不存在，请重新导出。") from exc
        with stream:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/octet-stream")
            stamp = datetime.fromtimestamp(os.fstat(stream.fileno()).st_mtime).strftime("%Y%m%d-%H%M")
            filename = f"Claude-Recent-Sync-{stamp}-{name[:8]}.crsync"
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Content-Length", str(os.fstat(stream.fileno()).st_size))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                shutil.copyfileobj(stream, self.wfile)

    def handle_post(self, path: str) -> None:
        if path == "/api/packages/upload":
            self.upload_package()
            return
        body = self.read_json_body()
        if path == "/api/preview":
            self.send_json(self.context.state(preview_query(body)))
            return
        if path == "/api/check":
            key = required_text(body, "accountKey", "账号")
            profile = required_text(body, "profileId", "工作区")
            job_id = self.context.check_profile(key, profile)
            self.send_json({"jobId": job_id}, status=HTTPStatus.ACCEPTED)
            return
        if path == "/api/storage/remove":
            item_id = required_text(body, "id", "迁移包编号")
            job_id = self.context.remove_copy(item_id)
            self.send_json({"jobId": job_id}, status=HTTPStatus.ACCEPTED)
            return
        if path == "/api/accounts/email":
            key = required_text(body, "accountKey", "账号")
            account = self.context.transfers.bind_email(key, body.get("email"))
            self.send_json({"account": account})
            return
        if path == "/api/sync":
            if "selectedIndexes" in body:
                raise SyncError("会话范围已绑定到比较结果，请重新比较后再同步。")
            plan_id = required_text(body, "planId", "比较结果")
            job_id = self.context.jobs.start_task(
                "sync", lambda progress: self.context.transfers.run(plan_id, progress))
            self.send_json({"jobId": job_id}, status=HTTPStatus.ACCEPTED)
            return
        if path in {"/api/packages/export", "/api/packages/open"}:
            check_password(required_text(body, "password", "迁移口令"))
            if path == "/api/packages/export":
                if body.keys() - {"source", "sourceProfile", "includeGlobal", "password", "selectedIndexes", "exportVersion"}:
                    raise SyncError("导出参数无效，请重新选择来源和会话范围。")
                required_text(body, "source", "来源账号")
                if body.get("sourceProfile") is not None:
                    required_text(body, "sourceProfile", "来源组织")
                if "includeGlobal" in body and not isinstance(body["includeGlobal"], bool):
                    raise SyncError("全局记忆选项必须是布尔值。")
                job_id = self.context.export_account(body)
            else:
                required_text(body, "uploadId", "上传文件编号")
                job_id = self.context.open_account(body)
            self.send_json({"jobId": job_id}, status=HTTPStatus.ACCEPTED)
            return
        if path in {"/api/restore/preview", "/api/restore"}:
            backup_id = required_text(body, "backupId", "备份编号")
            if path == "/api/restore/preview":
                self.send_json(self.context.jobs.restore_previews.preview(backup_id))
                return
            job_id = self.context.jobs.start_restore(backup_id=backup_id, restore_plan_id=body.get("restorePlanId"))
            self.send_json({"jobId": job_id}, status=HTTPStatus.ACCEPTED)
            return
        if path == "/api/settings":
            if not body or body.keys() - {"autoSync", "launchAtLogin"}:
                raise SyncError("请选择有效的设置项。")
            if not all(isinstance(value, bool) for value in body.values()):
                raise SyncError("设置开关必须是布尔值。")
            if "launchAtLogin" in body:
                set_launch_at_login(body["launchAtLogin"], port=self.context.port)
            settings = self.context.settings.update(body)
            self.send_json({"settings": settings})
            return
        if path == "/api/reveal":
            path_value = required_text(body, "path", "文件路径")
            try:
                file_path = Path(path_value).expanduser().resolve()
            except (ValueError, RuntimeError) as exc:
                raise SyncError("文件路径无效。") from exc
            allowed = [self.context.layout.backup_root.resolve(), (self.context.state_dir / "exports").resolve()]
            if not any(root in file_path.parents or file_path == root for root in allowed):
                raise SyncError("只能打开本工具的备份或迁移包。")
            if not file_path.exists():
                raise RequestError(HTTPStatus.NOT_FOUND, "文件已移动或删除。")
            subprocess.Popen(["open", "-R", str(file_path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.send_json({"ok": True})
            return
        raise RequestError(HTTPStatus.NOT_FOUND, "请求的接口不存在。")

    def require_csrf(self) -> None:
        tokens = self.headers.get_all("X-CSRF-Token", [])
        if (len(tokens) != 1 or not tokens[0].isascii()
                or not secrets.compare_digest(tokens[0], self.context.csrf_token)):
            raise RequestError(HTTPStatus.FORBIDDEN, "请求凭证无效，请刷新页面后重试。")
        origins = self.headers.get_all("Origin", [])
        if origins and (len(origins) != 1 or origins[0].lower() != "http://" + self.headers["Host"].lower()):
            raise RequestError(HTTPStatus.FORBIDDEN, "只允许从本机应用页面提交请求。")

    def require_local_host(self) -> None:
        hosts = self.headers.get_all("Host", [])
        host = hosts[0].lower() if len(hosts) == 1 else ""
        match = re.fullmatch(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::([0-9]{1,5}))?", host)
        if not match or (match[1] and int(match[1]) != self.server.server_port):
            raise RequestError(HTTPStatus.FORBIDDEN, "只允许本机访问。")

    def content_length(self, limit: int) -> int:
        if "Transfer-Encoding" in self.headers:
            raise SyncError("请使用带有明确内容长度的请求。")
        values = self.headers.get_all("Content-Length", [])
        if not values:
            raise RequestError(HTTPStatus.LENGTH_REQUIRED, "请求缺少内容长度。")
        if len(values) != 1 or not re.fullmatch(r"[0-9]{1,20}", values[0]):
            raise SyncError("请求内容长度无效。")
        length = int(values[0])
        if not length:
            raise SyncError("请求内容不能为空。")
        if length > limit:
            raise RequestError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "请求内容过大。")
        return length

    def read_json_body(self) -> dict[str, Any]:
        # Large workspaces can have thousands of explicit index names. Keep
        # the lower limit for settings and other small, fixed-size requests.
        path = self.path.partition("?")[0]
        length = self.content_length(1024 ** 2 if path in ("/api/preview", "/api/packages/export") else 64 * 1024)
        if self.headers.get_content_type() != "application/json":
            raise RequestError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "请使用 JSON 格式提交请求。")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise SyncError("请求内容不完整，请重新提交。")
        try:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
        except (ValueError, RecursionError) as exc:
            raise SyncError("请求内容不是有效的 UTF-8 JSON。") from exc
        if not isinstance(data, dict):
            raise SyncError("请求内容必须是 JSON 对象。")
        return data

    def upload_package(self) -> None:
        length = self.content_length(MAX_BYTES)
        capacity = self.context.upload_capacity()
        if length > capacity["maxUploadBytes"]:
            mib = 1024 ** 2
            needed = 64 + (length * 3 + mib - 1) // mib
            free = capacity["availableBytes"] // mib
            raise RequestError(HTTPStatus.INSUFFICIENT_STORAGE,
                               f"上传和解密至少需要 {needed} MiB 临时空间，当前可用 {free} MiB。")
        root = self.context.state_dir / "uploads"
        if root.is_symlink():
            raise SyncError("请检查迁移包上传目录。")
        private_dir(root)
        self.connection.settimeout(self.upload_timeout)
        token = uuid.uuid4().hex
        destination = root / (token + ".crsync")
        # A partial upload must never appear in the list of completed packages.
        # Link only after close so we also avoid replacing an existing package.
        output = tempfile.NamedTemporaryFile(dir=root, prefix=".", suffix=".part", delete=False)
        temporary = Path(output.name)
        try:
            with output:
                remaining = length
                while remaining:
                    block = self.rfile.read(min(1024 ** 2, remaining))
                    if not block:
                        raise SyncError("迁移包上传中断，请重新选择文件。")
                    output.write(block)
                    remaining -= len(block)
            os.link(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
        try:
            self.send_json({"uploadId": token})
        except OSError:
            destination.unlink(missing_ok=True)
            raise

    def serve_static(self, request_path: str) -> None:
        relative = request_path.lstrip("/") or "index.html"
        candidate = (self.static_dir / relative).resolve()
        static_root = self.static_dir.resolve()
        if static_root not in candidate.parents and candidate != static_root:
            raise RequestError(HTTPStatus.NOT_FOUND, "文件不存在。")
        if not candidate.is_file():
            if Path(relative).suffix:
                raise RequestError(HTTPStatus.NOT_FOUND, "文件不存在。")
            candidate = (static_root / "index.html").resolve()
        if not candidate.is_file() or static_root not in candidate.parents:
            raise RequestError(HTTPStatus.SERVICE_UNAVAILABLE, "本机界面尚未构建，请重新安装应用。")
        # Only content-hashed bundle files may be cached forever.
        hashed_asset = candidate.parent == static_root / "assets" and re.fullmatch(
            r".+-[A-Za-z0-9_-]{6,}\.[^.]+", candidate.name)
        body = candidate.read_bytes()
        mime_type = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime_type)
        self.send_header("Content-Length", str(len(body)))
        cache = "public, max-age=31536000, immutable" if hashed_asset else "no-cache"
        self.send_header("Cache-Control", cache)
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'",
        )
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)


class AppHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], context: AppContext, static_dir: Path) -> None:
        if address[0] not in {"127.0.0.1", "localhost"}:
            raise SyncError("只允许在本机地址启动服务。")
        if not 0 <= address[1] <= 65535:
            raise SyncError("本机服务端口无效。")
        super().__init__(address, AppRequestHandler)
        self.context = context
        self.static_dir = static_dir


def existing_server_url(host: str, port: int) -> str | None:
    if host not in {"127.0.0.1", "localhost"} or not 1 <= port <= 65535:
        return None
    # Probe the loopback address directly, without environment proxies or redirects.
    connection = HTTPConnection(host, port, timeout=0.5)
    try:
        connection.request("GET", "/api/ping")
        with connection.getresponse() as response:
            if response.status != HTTPStatus.OK:
                return None
            raw = response.read(4097)
            if len(raw) > 4096:
                return None
            payload = json.loads(raw.decode("utf-8"))
    except (OSError, HTTPException, ValueError, RecursionError):
        return None
    finally:
        connection.close()
    if isinstance(payload, dict) and payload.get("app") == "claude-recent-sync":
        return f"http://{host}:{port}"
    return None


def run_ui(
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    open_browser: bool = True,
    claude_dir: Path | None = None,
    projects_dir: Path | None = None,
    state_dir: Path | None = None,
) -> int:
    if host not in {"127.0.0.1", "localhost"}:
        raise SyncError("账号数据服务只支持本机地址 127.0.0.1 或 localhost。")
    existing = existing_server_url(host, port)
    if existing:
        if open_browser:
            webbrowser.open(existing)
        return 0

    static_dir = Path(__file__).resolve().parent / "web_dist"
    layout = ClaudeLayout(claude_dir or default_claude_dir(), projects_dir or default_projects_dir())
    context = AppContext(layout, port=port, state_dir=state_dir)
    try:
        server = AppHTTPServer((host, port), context, static_dir)
    except OSError as exc:
        raise SyncError(f"Cannot start the local interface on {host}:{port}: {exc}") from exc

    # Port 0 asks the OS to choose a free port. Use the bound address for
    # the browser, the startup message and any login item configured via the UI.
    context.port = server.server_port
    context.watcher.start()
    url = f"http://{host}:{context.port}"
    if open_browser:
        threading.Timer(0.35, lambda: webbrowser.open(url)).start()
    print(f"Claude Recent Sync is running at {url}", flush=True)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        context.watcher.stop()
        server.server_close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Launch the Claude Recent Sync local interface.")
    parser.add_argument("--version", action="version", version=f"claude-recent-sync-ui {__version__}")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Loopback port (0 selects a free port).")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--claude-dir", type=Path, default=default_claude_dir())
    parser.add_argument("--projects-dir", type=Path, default=default_projects_dir())
    parser.add_argument("--state-dir", type=Path, help="Local settings and migration package directory.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return run_ui(
            host=args.host,
            port=args.port,
            open_browser=not args.no_browser,
            claude_dir=args.claude_dir,
            projects_dir=args.projects_dir,
            state_dir=args.state_dir,
        )
    except SyncError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

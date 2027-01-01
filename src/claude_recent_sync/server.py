from __future__ import annotations

import argparse
import errno
import json
import mimetypes
import os
import plistlib
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import uuid
import webbrowser
from http import HTTPStatus
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import __version__
from .cli import ClaudeLayout, SyncError, default_claude_dir, default_projects_dir
from .bundles import MAX_BYTES, check_password, export_bundle, open_bundle, private_dir
from .transfers import AccountTransfers, restore_import
from .workflow import (
    HistoryStore,
    JsonStore,
    app_state_dir,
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

    def get(self) -> dict[str, Any]:
        value = self.store.read({})
        if not isinstance(value, dict):
            value = {}
        return {
            "autoSync": bool(value.get("autoSync", False)),
            "launchAtLogin": launch_agent_path().exists(),
            "lastActiveAccountId": value.get("lastActiveAccountId"),
            "lastAutoSyncAt": value.get("lastAutoSyncAt"),
            "lastAutoError": value.get("lastAutoError"),
        }

    def update(self, values: dict[str, Any]) -> dict[str, Any]:
        current = self.store.read({})
        if not isinstance(current, dict):
            current = {}
        current.update(values)
        self.store.write(current)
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
    def __init__(self, layout: ClaudeLayout, history: HistoryStore) -> None:
        self.layout = layout
        self.history = history
        self.lock = threading.RLock()
        self.jobs: dict[str, dict[str, Any]] = {}
        self.running_id: str | None = None

    def _new_job(self, operation: str, *, automatic: bool) -> dict[str, Any]:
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

    def _progress(self, job_id: str, step_id: str, label: str, state: str, detail: str | None) -> None:
        with self.lock:
            job = self.jobs[job_id]
            existing = next((item for item in job["steps"] if item["id"] == step_id), None)
            payload = {"id": step_id, "label": label, "state": state, "detail": detail}
            if existing is None:
                job["steps"].append(payload)
            else:
                existing.update(payload)
            job["status"] = "running"

    def _finish(self, job_id: str, result: dict[str, Any] | None, error: Exception | None) -> None:
        with self.lock:
            job = self.jobs[job_id]
            job["completedAt"] = iso_now()
            if error is None and result is not None:
                job["status"] = result.get("status", "success")
                job["result"] = result
                for step in job["steps"]:
                    if step["state"] == "running":
                        step["state"] = "completed"
                self.history.append(result | {"jobId": job_id, "automatic": job["automatic"]})
            else:
                job["status"] = "failed"
                job["error"] = str(error or "Unknown error")
                running_step = next(
                    (item for item in reversed(job["steps"]) if item["state"] == "running"),
                    None,
                )
                if running_step:
                    running_step.update({"state": "failed", "detail": job["error"]})
                elif not job["steps"]:
                    job["steps"].append(
                        {"id": "error", "label": "任务失败", "state": "failed", "detail": job["error"]}
                    )
                self.history.append(
                    {
                        "jobId": job_id,
                        "id": job_id,
                        "operation": job["operation"],
                        "automatic": job["automatic"],
                        "status": "failed",
                        "startedAt": job["createdAt"],
                        "completedAt": job["completedAt"],
                        "error": job["error"],
                    }
                )
            if self.running_id == job_id:
                self.running_id = None

    def start_task(self, operation, run) -> str:
        with self.lock:
            if self.running_id:
                raise SyncError("另一个任务正在运行，请等待完成。")
            job_id = self._new_job(operation, automatic=False)["id"]

        def worker():
            try:
                result = run(lambda *args: self._progress(job_id, *args))
                self._finish(job_id, result, None)
            except Exception as exc:
                self._finish(job_id, None, exc)

        threading.Thread(target=worker, name=f"account-{job_id[:8]}", daemon=True).start()
        return job_id

    def start_sync(
        self,
        *,
        source_value: str,
        target_value: str,
        source_profile: str | None = None,
        target_profile: str | None = None,
        automatic: bool = False,
        settle_delay: float = 5.0,
    ) -> str:
        with self.lock:
            if self.running_id:
                raise SyncError("Another synchronization task is already running.")
            job = self._new_job("sync", automatic=automatic)
            job_id = job["id"]

        def worker() -> None:
            try:
                source = self.layout.resolve_profile(source_value, source_profile)
                target = self.layout.resolve_profile(target_value, target_profile)
                result = run_sync_workflow(
                    self.layout,
                    source,
                    target,
                    progress=lambda *args: self._progress(job_id, *args),
                    settle_delay=settle_delay,
                )
                self._finish(job_id, result, None)
            except Exception as exc:
                self._finish(job_id, None, exc)

        threading.Thread(target=worker, name=f"sync-{job_id[:8]}", daemon=True).start()
        return job_id

    def start_restore(self, *, backup_id: str) -> str:
        with self.lock:
            if self.running_id:
                raise SyncError("Another synchronization task is already running.")
            job = self._new_job("restore", automatic=False)
            job_id = job["id"]

        def worker() -> None:
            try:
                from .workflow import resolve_backup
                directory, manifest = resolve_backup(self.layout, backup_id)
                if manifest.get("kind") == "account-import":
                    self._progress(job_id, "restore", "恢复账号与记忆", "running", None)
                    result = restore_import(directory, self.layout)
                else:
                    result = restore_backup_workflow(
                        self.layout,
                        backup_id,
                        progress=lambda *args: self._progress(job_id, *args),
                    )
                self._finish(job_id, result, None)
            except Exception as exc:
                self._finish(job_id, None, exc)

        threading.Thread(target=worker, name=f"restore-{job_id[:8]}", daemon=True).start()
        return job_id

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self.lock:
            job = self.jobs.get(job_id)
            return json.loads(json.dumps(job)) if job else None

    def latest(self) -> dict[str, Any] | None:
        with self.lock:
            if not self.jobs:
                return None
            job = next(reversed(self.jobs.values()))
            return json.loads(json.dumps(job))


class AutoSyncWatcher:
    def __init__(self, layout: ClaudeLayout, jobs: JobManager, settings: SettingsStore) -> None:
        self.layout = layout
        self.jobs = jobs
        self.settings = settings
        self.stop_event = threading.Event()
        self.pending: tuple[str, str] | None = None
        self.thread = threading.Thread(target=self._run, name="account-switch-watcher", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()

    def _run(self) -> None:
        while not self.stop_event.wait(3.0):
            current = self.layout.active_account_id()
            if not current:
                continue
            settings = self.settings.get()
            previous_active = settings.get("lastActiveAccountId")
            if not isinstance(previous_active, str) or not previous_active:
                self.settings.update({"lastActiveAccountId": current})
                continue

            if self.pending:
                job_id, pending_target = self.pending
                job = self.jobs.get(job_id)
                if job and job["status"] in {"queued", "running"}:
                    continue
                values: dict[str, Any] = {"lastActiveAccountId": pending_target}
                if job and job["status"] in {"success", "warning"}:
                    values.update({"lastAutoSyncAt": iso_now(), "lastAutoError": None})
                else:
                    values["lastAutoError"] = (job or {}).get("error", "Automatic synchronization failed.")
                self.settings.update(values)
                self.pending = None
                continue

            if current == previous_active:
                continue
            if not settings["autoSync"]:
                self.settings.update({"lastActiveAccountId": current})
                continue
            try:
                job_id = self.jobs.start_sync(
                    source_value=previous_active,
                    target_value=current,
                    automatic=True,
                )
            except SyncError:
                continue
            self.pending = (job_id, current)


class AppContext:
    def __init__(self, layout: ClaudeLayout, *, port: int, state_dir: Path | None = None) -> None:
        self.layout = layout
        self.port = port
        self.csrf_token = secrets.token_urlsafe(32)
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
        )
        return snapshot | {
            "csrfToken": self.csrf_token,
            "version": __version__,
            "settings": self.settings.get(),
            "latestJob": self.jobs.latest(),
        }

    def export_account(self, body):
        key = str(body.get("source") or "")
        layout, ref = self.transfers.catalog.resolve(key, body.get("sourceProfile"))
        identity = self.transfers.identity(key)
        token = uuid.uuid4().hex
        path = private_dir(self.state_dir / "exports") / (token + ".crsync")

        def run(progress):
            result = export_bundle(layout, ref, path, str(body.get("password") or ""),
                                   include_global=body.get("includeGlobal", True), progress=progress,
                                   account_email=identity["email"])
            result["downloadUrl"] = "/api/packages/" + path.name
            return result

        return self.jobs.start_task("export", run)

    def open_account(self, body):
        upload = str(body.get("uploadId") or "")
        if not re.fullmatch(r"[a-f0-9]{32}", upload):
            raise SyncError("无效的上传文件。")
        path = self.state_dir / "uploads" / (upload + ".crsync")
        if not path.is_file():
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
        if path == "/api/state":
            try:
                query = urllib.parse.parse_qs(query_string, keep_blank_values=True, errors="strict", max_num_fields=64)
            except ValueError as exc:
                raise SyncError("比较参数无效，请检查账号和路径。") from exc
            if any(len(values) != 1 for values in query.values()):
                raise SyncError("比较参数重复，请刷新后重试。")
            if query.get("includeGlobal", ["true"])[0] not in {"true", "false"}:
                raise SyncError("全局记忆选项必须是 true 或 false。")
            try:
                self.send_json(self.context.state(query))
            except RecursionError as exc:
                raise SyncError("项目路径映射无效。") from exc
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
            self.send_header("Content-Disposition", f'attachment; filename="account-{name}"')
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
        if path == "/api/accounts/email":
            key = required_text(body, "accountKey", "账号")
            account = self.context.transfers.bind_email(key, body.get("email"))
            self.send_json({"account": account})
            return
        if path == "/api/sync":
            plan_id = required_text(body, "planId", "比较结果")
            job_id = self.context.jobs.start_task(
                "sync", lambda progress: self.context.transfers.run(plan_id, progress))
            self.send_json({"jobId": job_id}, status=HTTPStatus.ACCEPTED)
            return
        if path in {"/api/packages/export", "/api/packages/open"}:
            check_password(required_text(body, "password", "迁移口令"))
            if path == "/api/packages/export":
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
        if path == "/api/restore":
            backup_id = required_text(body, "backupId", "备份编号")
            if "/" in backup_id or backup_id in {".", ".."}:
                raise SyncError("备份编号无效。")
            job_id = self.context.jobs.start_restore(backup_id=backup_id)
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
        length = self.content_length(64 * 1024)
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
        if length > shutil.disk_usage(self.context.state_dir).free:
            raise RequestError(HTTPStatus.INSUFFICIENT_STORAGE, "磁盘空间不足，无法上传迁移包。")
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

    context.watcher.start()
    url = f"http://{host}:{port}"
    if open_browser:
        threading.Timer(0.35, lambda: webbrowser.open(url)).start()
    print(f"Claude Recent Sync is running at {url}")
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
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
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

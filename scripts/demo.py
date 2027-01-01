#!/usr/bin/env python3
"""Run the built UI with disposable local data. Select lin@example.com to compare.

    python3 scripts/demo.py --port 47800
    python3 scripts/demo.py --scenario single
    python3 scripts/demo.py --scenario empty

The first output line is the local URL. Stop with Ctrl-C to remove the demo.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from claude_recent_sync import server, workflow
from claude_recent_sync.accounts import project_key
from claude_recent_sync.cli import ClaudeLayout, SyncError

DISPLAY_HOME = "/Users/demo"
STATIC_DIR = ROOT / "src/claude_recent_sync/web_dist"


def write(path, value, at=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n"
    path.write_text(value, encoding="utf-8")
    if at:
        os.utime(path, (at.timestamp(), at.timestamp()))


def seed(context, scenario, home):
    if scenario == "empty":
        return
    layout = context.layout
    now = datetime.now(timezone.utc).replace(microsecond=0)
    write(layout.claude_dir / "cowork-enabled-cli-ops.json", {"ownerAccountId": "me"})
    write(home / ".claude.json", {"oauthAccount": {"accountUuid": "me", "emailAddress": "me@example.com"}})
    write(home / ".claude/CLAUDE.md", "优先使用中文，说明测试结果。\n")

    def session(ref, name, title, project, turns, minutes, *, branch="main"):
        cwd = home / "Projects" / project
        cwd.mkdir(parents=True, exist_ok=True)
        activity = now - timedelta(minutes=minutes)
        identifier = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{name}.{branch}.example.com"))
        write(ref.session_dir / f"local_{name}.json", {
            "sessionId": f"local_{name}", "cliSessionId": identifier, "title": title,
            "cwd": str(cwd), "originCwd": str(cwd), "completedTurns": turns,
            "lastActivityAt": int(activity.timestamp() * 1000),
            "createdAt": int((activity - timedelta(minutes=turns * 2)).timestamp() * 1000),
        }, activity)
        root = layout.projects_dir / project_key(str(cwd))
        write(root / f"{identifier}.jsonl", {
            "type": "user", "sessionId": identifier, "cwd": str(cwd), "message": {"content": title},
        })
        write(root / "memory/MEMORY.md", f"# {project}\n\n更新后请核对示例和文档。\n")

    target = layout.profile_ref("me", "personal")
    common = [
        ("navigation", "设计稿 · 导航与搜索", "Studio", 18, 44),
        ("themes", "统一深色模式的界面配色", "Studio", 12, 320),
        ("weekly", "生成每周项目摘要", "Notes", 7, 760),
        ("holidays", "日历订阅与节假日配置", "Calendar", 25, 1800),
        ("drafts", "给草稿箱加上离线保存", "Notes", 16, 4200),
    ]
    for row in common:
        session(target, *row)
    session(target, "calendar", "日历视图的时间显示", "Calendar", 9, 610, branch="previous")
    session(target, "shortcuts", "补全快捷键说明", "Studio", 4, 1620)
    session(target, "outline", "分享会提纲", "Notes", 11, 85)
    session(target, "ideas", "应用图标备选方案", "Studio", 6, 2860)
    if scenario == "single":
        return

    write(home / ".claude.json.backup", {"oauthAccount": {"accountUuid": "lin", "emailAddress": "lin@example.com"}})
    source = layout.profile_ref("lin", "studio")
    for row in common:
        session(source, *row)
    session(source, "interviews", "整理访谈记录", "Notes", 14, 8)
    session(source, "calendar", "修复日历视图的时区偏移", "Calendar", 26, 23)
    session(source, "shortcuts", "补全快捷键说明", "Studio", 17, 125)
    session(source, "export", "导出 Markdown 会议纪要", "Notes", 19, 240)
    session(source, "widgets", "调整桌面小组件布局", "Calendar", 6, 850)
    session(layout.profile_ref("lin", "archive"), "archive", "归档用户访谈", "Notes", 12, 18000)
    third = ClaudeLayout(layout.claude_dir.with_name("Claude-3p"), layout.projects_dir)
    session(third.profile_ref("team", "work"), "roadmap", "梳理团队里程碑", "Studio", 21, 310)
    context.transfers.bind_email("Claude-3p/team", "team@example.com")

    if scenario == "gaps":
        # Unlinked indexes in this throwaway home simulate old Desktop entries.
        for ref, name in ((target, "ideas"), (source, "widgets")):
            path = ref.session_dir / f"local_{name}.json"
            write(path, json.loads(path.read_text()) | {"cliSessionId": f"missing-{name}"}, now)
        return

    # Generate a real snapshot and its inverse. Both can be restored in the UI.
    sync = workflow.run_sync_workflow(layout, source, target, settle_delay=0)
    restore = workflow.restore_backup_workflow(layout, Path(sync["backup"]).name)
    for result, minutes in ((sync, 2160), (restore, 2000)):
        stamp = now - timedelta(minutes=minutes)
        result.update(startedAt=stamp.isoformat(), completedAt=(stamp + timedelta(seconds=5)).isoformat())
        manifest = Path(result["backup"]) / "manifest.json"
        write(manifest, json.loads(manifest.read_text(encoding="utf-8")) | {"createdAt": stamp.isoformat()})
        context.history.append(result)


class DemoContext(server.AppContext):
    def state(self, query):
        # Resolve edits to the paths shown by DemoHandler inside the disposable home.
        if "mappings" in query:
            query = dict(query)
            home = json.dumps(str(Path.home()))[1:-1]
            query["mappings"] = [value.replace(DISPLAY_HOME, home) for value in query["mappings"]]
        return super().state(query)


class DemoHandler(server.AppRequestHandler):
    def read_json_body(self):
        body = super().read_json_body()
        if urlparse(self.path).path == "/api/reveal":
            raise SyncError("演示模式不会打开访达。")
        return body

    def send_json(self, payload, status=200):
        # Show stable example paths in screenshots while all files stay inside the temporary home.
        home = str(Path.home())
        home_key, display_key = project_key(home), project_key(DISPLAY_HOME)

        def public(value):
            if isinstance(value, str):
                return value.replace(home, DISPLAY_HOME).replace(home_key, display_key)
            if isinstance(value, list):
                return [public(item) for item in value]
            if isinstance(value, dict):
                return {key: public(item) for key, item in value.items()}
            return value

        super().send_json(public(payload), status)


def isolate(home):
    # This script runs as a separate process. No production account, login item,
    # Finder action or Claude process is needed to exercise the real API.
    os.environ["HOME"] = str(home)
    workflow.target_backend_processes = lambda *args, **kwargs: []
    server.launch_agent_path = lambda: home / "login-enabled"

    def set_login(enabled, *, port):
        if enabled:
            server.launch_agent_path().touch()
        else:
            server.launch_agent_path().unlink(missing_ok=True)

    server.set_launch_at_login = set_login


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0, help="Loopback port (0 chooses an available port)")
    parser.add_argument("--scenario", choices=("default", "single", "empty", "gaps"), default="default")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535 or args.port == server.DEFAULT_PORT:
        parser.error("Choose a valid demo port other than the installed app's port.")
    if not (STATIC_DIR / "index.html").is_file():
        parser.error("Build the UI first with npm run build in frontend/.")

    def stop(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        with tempfile.TemporaryDirectory(prefix="recent-sync-demo-") as tmp:
            home = Path(tmp).resolve()
            isolate(home)
            layout = ClaudeLayout(home / "Library/Application Support/Claude", home / ".claude/projects")
            context = DemoContext(layout, port=args.port, state_dir=home / ".claude/claude-recent-sync")
            seed(context, args.scenario, home)
            with server.AppHTTPServer(("127.0.0.1", args.port), context, STATIC_DIR) as httpd:
                httpd.RequestHandlerClass = DemoHandler
                context.port = httpd.server_port
                print(f"http://127.0.0.1:{httpd.server_port}", flush=True)
                httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

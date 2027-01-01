#!/usr/bin/env python3
"""Probe Claude Code session resumption with invented messages and a loopback-only model.

Run explicitly on macOS. The client may write only to the temporary fixture. No
actual account is switched, and the stub keeps no request bodies or access logs.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from claude_recent_sync.accounts import project_key
from claude_recent_sync.cli import ClaudeLayout, doctor_profile, index_hashes
from claude_recent_sync.server import AppContext

SANDBOX = Path("/usr/bin/sandbox-exec")
DEFAULT_CLIENT = Path.home() / "Library/Application Support/Claude/claude-code-fixed/a/claude.app/Contents/MacOS/claude"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def token():
    return "check" + uuid.uuid4().hex


def write(path, value):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text((json.dumps(value) if isinstance(value, dict) else value) + "\n", encoding="utf-8")


def response(model, answer, stream):
    message = {
        "type": "message", "id": "msg_" + uuid.uuid4().hex, "role": "assistant", "model": model,
        "stop_reason": None, "stop_sequence": None, "content": [],
        "usage": {"input_tokens": 40, "output_tokens": 1},
    }
    if not stream:
        message.update(content=[{"type": "text", "text": answer}], stop_reason="end_turn")
        return "application/json", json.dumps(message).encode()
    events = [
        ("message_start", {"message": message}),
        ("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": answer}}),
        ("content_block_stop", {"index": 0}),
        ("message_delta", {"delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 2}}),
        ("message_stop", {}),
    ]
    chunks = (f"event: {kind}\ndata: {json.dumps(dict(type=kind, **value))}\n\n" for kind, value in events)
    return "text/event-stream", "".join(chunks).encode()


class Stub(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        size = int(self.headers.get("content-length", 0))
        if self.path.partition("?")[0] != "/v1/messages" or not 0 < size < 2 ** 20:
            self.send_error(404)
            return
        raw = self.rfile.read(size)
        if self.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        body = json.loads(raw)
        messages = body.get("messages", [])
        text = json.dumps([body.get("system", []), messages])
        marks = self.server.markers
        found = {key for key, value in marks.items() if value in text}
        current = json.dumps(messages[-1:])  # Only record calls carrying the current probe.
        answer = "OK"
        if marks[self.server.question] in current:
            self.server.observed.append((found, bool(body.get("tools"))))
            if self.server.question in ("first", "second"):
                answer = marks[self.server.question + "_reply"]
        mime, payload = response(body.get("model"), answer, body.get("stream"))
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def sandbox_policy(binary, root, owner, port):
    # A standalone executable needs only its own file. A Desktop bundle also
    # loads resources relative to its app directory.
    app = next((p for p in binary.parents if p.suffix == ".app"), None)

    def quote(path):
        return json.dumps(str(path), ensure_ascii=False)

    client = f"(subpath {quote(app)})" if app else f"(literal {quote(binary)})"
    return f"""(version 1)
    (allow default)
    (deny network*)
    (allow network-outbound (remote ip "localhost:{port}"))
    (deny file-write*)
    (allow file-write* (subpath {quote(root)}) (literal "/dev/null") (literal "/dev/tty"))
    (deny file-read* (subpath {quote(owner)}) (subpath "/Volumes"))
    (allow file-read* {client} (subpath {quote(root)}))
    """


def exercise(root, binary, owner, stub):
    home = root / "test-home"
    os.environ["HOME"] = str(home)
    cwd, other = home / "Example", home / "Independent"
    cfg = home / ".claude"
    keys = ("first", "first_reply", "second", "second_reply", "third", "fresh", "separate",
            "global", "project", "memory", "other")
    marks = stub.markers = {key: token() for key in keys}
    write(cfg / ".claude.json", {"hasCompletedOnboarding": True, "projects": {
        str(path): {"hasTrustDialogAccepted": True} for path in (cwd, other)
    }})
    write(cfg / "settings.json", {"disableAllHooks": True, "autoMemoryEnabled": True})
    write(cfg / "CLAUDE.md", "Global rule " + marks["global"])
    write(cwd / "CLAUDE.md", "Project rule " + marks["project"])
    other.mkdir()
    for folder, key in ((cwd, "memory"), (other, "other")):
        write(cfg / "projects" / project_key(str(folder)) / "memory/MEMORY.md", "Memory " + marks[key])
    policy = sandbox_policy(binary, root, owner, stub.server_port)
    env = {
        "HOME": str(home), "TMPDIR": str(root), "CLAUDE_CONFIG_DIR": str(cfg),
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "en_US.UTF-8", "TERM": "dumb",
        "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{stub.server_port}", "NO_PROXY": "127.0.0.1,localhost",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY": "1",
        "DISABLE_AUTOUPDATER": "1", "DISABLE_TELEMETRY": "1", "DISABLE_ERROR_REPORTING": "1",
        "CLAUDE_CODE_MAX_RETRIES": "0", "API_TIMEOUT_MS": "15000",
    }
    layout = ClaudeLayout(home / "Desktop/Claude", cfg / "projects")
    a, b = (layout.profile_ref("example-" + key, "local") for key in ("a", "b"))
    b.session_dir.mkdir(parents=True)
    login = layout.claude_dir / "cowork-enabled-cli-ops.json"
    index = "local_example.json"

    def ask(question, expected, session=None, folder=cwd):
        stub.question = question
        stub.observed = []
        args = [SANDBOX, "-p", policy, binary, "-p", "--output-format", "json", "--tools", "",
                "--no-chrome", "--strict-mcp-config", "--disable-slash-commands", "--permission-mode", "dontAsk",
                "--model", "claude-sonnet-4-6"]
        if session:
            args.extend(("--resume", session))
        args.append("Test request " + marks[question])
        proc = subprocess.run(args, cwd=folder, env=env, check=False, capture_output=True, timeout=35)
        require(proc.returncode == 0 and stub.observed, f"{question}: no successful request to the isolated stub")
        result = json.loads(proc.stdout)
        require(not result.get("is_error"), f"{question}: client error")
        require(all(found == expected | {question} and not tools for found, tools in stub.observed),
                f"{question}: unexpected context, project leakage or enabled tools")
        require(not session or session == result["session_id"], "Session ID changed during resume")
        return result["session_id"]

    def switch(source, target):
        write(login, {"ownerAccountId": source.account_id})
        context = AppContext(layout, port=0, state_dir=home / "state")
        context.settings.update({"autoSync": True})
        watcher = context.watcher
        watcher._tick()
        write(login, {"ownerAccountId": target.account_id})
        watcher._tick()
        watcher._tick()
        require(watcher.pending, "Synthetic login did not trigger a merge")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            job = context.jobs.get(watcher.pending[0])
            if job and job["status"] not in {"queued", "running"}:
                require(job["status"] == "success", "Automatic merge did not complete cleanly")
                require(index_hashes(source.session_dir) == index_hashes(target.session_dir), "Index mismatch")
                require(doctor_profile(layout, target, deep=True)["ok"], "Transcript health check failed")
                env["ANTHROPIC_API_KEY"] = "local-only-" + token()
                return json.loads((target.session_dir / index).read_text())["cliSessionId"]
            time.sleep(0.05)
        raise RuntimeError("Synthetic merge timed out")

    common = {"global", "project", "memory"}
    env["ANTHROPIC_API_KEY"] = "local-only-" + token()
    sid = ask("first", common)
    entry = {"sessionId": "local_example", "cliSessionId": sid, "cwd": str(cwd),
             "originCwd": str(cwd), "completedTurns": 1, "lastActivityAt": 1000}
    write(a.session_dir / index, entry)
    first_turn = {"first", "first_reply"}
    require(ask("second", common | first_turn, switch(a, b)) == sid, "Wrong conversation in B")
    require(ask("fresh", common) != sid, "New session inherited the original ID")
    ask("separate", {"global", "other"}, folder=other)
    write(b.session_dir / index, entry | {"completedTurns": 2, "lastActivityAt": 2000})
    require(ask("third", common | first_turn | {"second", "second_reply"}, switch(b, a)) == sid,
            "Wrong conversation after returning to A")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=DEFAULT_CLIENT, help="Claude Code executable to test")
    args = parser.parse_args()
    require(sys.platform == "darwin" and SANDBOX.is_file(), "This test requires macOS sandbox-exec")
    binary = args.binary.expanduser().resolve(strict=True)
    require(binary.is_file() and os.access(binary, os.X_OK), "Claude Code executable was not found")
    owner = Path.home().resolve()
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="code-resume-") as tmp, ThreadingHTTPServer(("127.0.0.1", 0), Stub) as stub:
        thread = threading.Thread(target=stub.serve_forever, daemon=True)
        thread.start()
        try:
            exercise(Path(tmp).resolve(), binary, owner, stub)
        finally:
            stub.shutdown()
            thread.join()
    print("Passed A → B → A, same-project memory and separate-project isolation with synthetic messages.")


if __name__ == "__main__":
    main()

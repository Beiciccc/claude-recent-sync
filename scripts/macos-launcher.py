"""Entry point for the signed app, its Finder applet and its login item."""

from __future__ import annotations

import http.client
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

# The wrapper uses Python's isolated mode. Import only the bundled runtime,
# regardless of the current directory, PYTHONPATH or per-user site packages.
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))

from claude_recent_sync import __version__, server
from claude_recent_sync.workflow import app_state_dir


def check_install() -> str:
    """Exercise the bundled imports and check Vite's emitted entry points."""
    root = Path(server.__file__).parent / "web_dist"
    html = (root / "index.html").read_text(encoding="utf-8")
    assets = re.findall(r"""(?:src|href)=["']/([^"']+)""", html)
    if not any(name.startswith("assets/") and name.endswith(".js") for name in assets):
        raise RuntimeError("Missing frontend entry point. Run npm ci and npm run build in frontend/.")
    for name in assets:
        path = root / name
        if not path.is_file() or not path.stat().st_size:
            raise RuntimeError(f"Missing frontend asset: {name}. Rebuild the frontend and retry.")
    return __version__


def ready(port: int) -> bool:
    """Only open a browser for a matching local service. Never follow redirects."""
    connection = http.client.HTTPConnection(server.DEFAULT_HOST, port, timeout=1)
    try:
        connection.request("GET", "/api/ping")
        response = connection.getresponse()
        data = json.loads(response.read(4096)) if response.status == 200 else None
    except ConnectionRefusedError:
        return False
    except (OSError, http.client.HTTPException, ValueError):
        data = None
    finally:
        connection.close()
    if not isinstance(data, dict) or data.get("app") != "claude-recent-sync":
        raise RuntimeError(f"无法识别本机端口 {port} 上的服务。请检查端口占用后重试。")
    if data.get("version") != __version__:
        raise RuntimeError(
            f"后台仍在运行其他版本。请等待当前任务完成，退出并重新登录 macOS，再打开 Claude Recent Sync {__version__}。"
        )
    return True


def app_url(port: int = server.DEFAULT_PORT) -> str:
    url = f"http://{server.DEFAULT_HOST}:{port}"
    if ready(port):
        return url

    log = app_state_dir() / "launcher.log"
    log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
    with os.fdopen(os.open(log, flags, 0o600), "wb") as stream:
        child = subprocess.Popen(
            [sys.executable, "-IB", __file__, "--no-browser", "--port", str(port)],
            start_new_session=True, stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
        )
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if ready(port):
            return url
        if child.poll() is not None:
            break
        time.sleep(0.1)
    raise RuntimeError(f"本地服务未能就绪。请重试，或查看启动日志：{log}")


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--check-install"]:
            print(check_install())
        elif sys.argv[1:] == ["--app-url"]:
            print(app_url())
        else:
            sys.argv[0] = "claude-recent-sync-ui"
            raise SystemExit(server.main())
    except (OSError, RuntimeError) as error:
        sys.exit(str(error))

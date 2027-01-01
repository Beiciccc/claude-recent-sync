"""The installer smoke test uses a temporary home and an ephemeral loopback port."""

from __future__ import annotations

import importlib.util
import json
import os
import plistlib
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from claude_recent_sync import __version__, server

ROOT = Path(__file__).resolve().parents[1]


def load_launcher(path):
    spec = importlib.util.spec_from_file_location("macos_launcher", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ReadinessTests(unittest.TestCase):
    def test_startup_failure_reports_private_log_without_opening_a_browser(self):
        launcher = load_launcher(ROOT / "scripts/macos-launcher.py")
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp) / "private"
            with mock.patch.object(launcher, "app_state_dir", return_value=state), \
                    mock.patch.object(launcher, "ready", return_value=False), \
                    mock.patch("subprocess.Popen") as start:
                start.return_value.poll.return_value = 1
                with self.assertRaisesRegex(RuntimeError, "launcher.log"):
                    launcher.app_url(12345)
                self.assertIn("--no-browser", start.call_args.args[0])
                self.assertEqual((state / "launcher.log").stat().st_mode & 0o077, 0)

    def test_unexpected_or_older_service_never_opens_or_starts_a_second_server(self):
        launcher = load_launcher(ROOT / "scripts/macos-launcher.py")
        with mock.patch("http.client.HTTPConnection") as connection, mock.patch("subprocess.Popen") as start:
            response = connection.return_value.getresponse.return_value
            for status, payload, message in [
                (302, {}, "无法识别"),
                (200, {"app": "other"}, "无法识别"),
                (200, {"app": "claude-recent-sync", "version": "0.0.1"}, "其他版本"),
            ]:
                response.status = status
                response.read.return_value = json.dumps(payload).encode()
                with self.assertRaisesRegex(RuntimeError, message):
                    launcher.app_url(12345)
            start.assert_not_called()


@unittest.skipUnless(sys.platform == "darwin", "macOS bundle and code signing tools required")
class InstallerTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory(prefix="recent sync ")
        self.addCleanup(workspace.cleanup)
        self.home = Path(workspace.name)
        self.target = self.home / "应用 Apps"
        self.app = self.target / "Claude Recent Sync.app"
        self.bin = self.app / "Contents/Resources/bin"
        self.launcher = self.bin / "claude-recent-sync-ui"
        python = self.home / "Python's $test"
        python.symlink_to(sys.executable)
        self.env = dict(os.environ, HOME=str(self.home), PYTHON_BIN=str(python))
        for name in ("scripts", "assets", "src"):
            shutil.copytree(ROOT / name, self.home / name)

    def install(self, *, success=True):
        result = subprocess.run(
            [self.home / "scripts/install-macos-app.sh", self.target], cwd=self.home,
            env=self.env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode == 0, success, result.stderr)
        self.assertEqual(list(self.target.glob(".claude-recent-sync.*")), [])
        if success:
            self.assertEqual(Path(result.stdout.strip()), self.app)
            subprocess.run(["codesign", "--verify", "--strict", "--deep", self.app], check=True)
        return result

    def check_startup(self):
        launcher = load_launcher(self.bin / "macos-launcher.py")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.assertNotEqual(port, server.DEFAULT_PORT)
        spawn = subprocess.Popen
        children = []

        def start(*args, **kwargs):
            child = spawn(*args, **kwargs)
            children.append(child)
            return child

        try:
            with mock.patch.dict(os.environ, self.env), mock.patch("subprocess.Popen", side_effect=start):
                for _ in range(2):
                    self.assertEqual(launcher.app_url(port), f"http://127.0.0.1:{port}")
                self.assertEqual(len(children), 1)
                self.assertTrue((self.home / ".claude/claude-recent-sync/launcher.log").exists())
        finally:
            for child in children:
                child.terminate()
                child.wait(timeout=5)

    def test_install_reuse_and_upgrade_only_after_validation(self):
        source = self.home / "src/claude_recent_sync"
        extras = ("settings.json", "workflow 2.py", "web_dist/theme-init 2.js", "web_dist/assets/index-obsolete.js")
        for name in extras:
            (source / name).write_text("not shipped")
        self.install()
        for name in extras:
            self.assertFalse((self.bin.parent / "runtime/claude_recent_sync" / name).exists())
        original = self.app.stat().st_ino
        info = self.app / "Contents/Info.plist"
        metadata = plistlib.loads(info.read_bytes())
        self.assertEqual(metadata["CFBundleShortVersionString"], __version__)
        self.assertNotIn("CFBundleIconName", metadata)
        self.assertNotIn("NSMicrophoneUsageDescription", metadata)
        self.assertNotIn("NSCameraUsageDescription", metadata)
        self.assertTrue((self.bin.parent / metadata["CFBundleIconFile"]).is_file())
        self.assertFalse((self.bin.parent / "Assets.car").exists())
        help_text = subprocess.check_output([self.launcher, "--help"], env=self.env, text=True)
        self.assertIn("claude-recent-sync-ui", help_text)
        self.assertIn("--no-browser", help_text)
        self.check_startup()
        self.assertFalse(list(self.app.rglob("__pycache__")))
        subprocess.run(["codesign", "--verify", "--strict", "--deep", self.app], check=True)

        package = self.home / "src/claude_recent_sync"
        with (package / "__init__.py").open("a") as source:
            source.write('\n__version__ = "99.8.7"\n')
        script = package / "web_dist/theme-init.js"
        original_script = script.read_bytes()
        script.write_bytes(b"")
        self.assertIn("Missing frontend asset", self.install(success=False).stderr)
        self.assertEqual(self.app.stat().st_ino, original)
        self.assertEqual(subprocess.check_output([self.launcher, "--check-install"], env=self.env, text=True).strip(),
                         __version__)
        script.write_bytes(original_script)
        self.install()
        self.assertNotEqual(self.app.stat().st_ino, original)
        self.assertEqual(plistlib.loads(info.read_bytes())["CFBundleVersion"], "99.8.7")

    def test_unrelated_directory_is_preserved(self):
        self.app.mkdir(parents=True)
        marker = self.app / "Notes.txt"
        marker.write_text("keep")
        self.assertIn("unrecognized application", self.install(success=False).stderr)
        self.assertEqual(marker.read_text(), "keep")

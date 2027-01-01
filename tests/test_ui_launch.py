"""Both CLI launch paths must use the selected port and isolated storage."""

from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from claude_recent_sync import __version__, cli, server


class UILaunchTests(unittest.TestCase):
    def test_cli_and_ui_report_the_installed_version(self):
        for entrypoint, name in ((cli.main, "claude-recent-sync"), (server.main, "claude-recent-sync-ui")):
            text = io.StringIO()
            with self.subTest(name=name), redirect_stdout(text), self.assertRaises(SystemExit) as result:
                entrypoint(["--version"])
            self.assertEqual(result.exception.code, 0)
            self.assertEqual(text.getvalue().strip(), f"{name} {__version__}")

    def test_automatic_port_and_state_directory_work_for_both_entrypoints(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = ["--port", "0", "--claude-dir", str(root / "Claude"), "--projects-dir",
                    str(root / "projects"), "--state-dir", str(root / "state")]
            for entrypoint, prefix in ((cli.main, ["ui"]), (server.main, [])):
                output = io.StringIO()
                with self.subTest(prefix=prefix), redirect_stdout(output), \
                        patch.object(server.AppHTTPServer, "serve_forever", autospec=True) as serve, \
                        patch.object(server, "launch_agent_path", return_value=root / "agent.plist"), \
                        patch.object(server, "AutoSyncWatcher"), patch.object(server.webbrowser, "open") as browser, \
                        patch.object(server.threading.Timer, "start", server.threading.Timer.run):
                    self.assertEqual(entrypoint(prefix + args), 0)
                    bound = serve.call_args.args[0]
                    self.assertGreater(bound.server_port, 0)
                    self.assertEqual(bound.context.port, bound.server_port)
                    self.assertEqual(bound.context.state_dir, root / "state")
                    self.assertEqual(bound.context.layout.backup_root, root / "state" / "backups")
                    url = f"http://127.0.0.1:{bound.server_port}"
                    self.assertIn(url, output.getvalue())
                    browser.assert_called_once_with(url)

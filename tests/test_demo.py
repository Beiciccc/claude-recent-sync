"""Exercise the demo in its own process, just like a browser QA run."""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import tempfile
import unittest
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlsplit


class DemoTests(unittest.TestCase):
    def start_demo(self, scenario):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        home, tmp = root / "host", root / "tmp"
        home.mkdir()
        tmp.mkdir()
        script = Path(__file__).resolve().parents[1] / "scripts" / "demo.py"
        proc = subprocess.Popen(
            [sys.executable, "-B", str(script), "--scenario", scenario, "--port", "0"],
            cwd=root, env=dict(os.environ, HOME=str(home), TMPDIR=str(tmp)),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

        def stop():
            proc.terminate()
            try:
                _, errors = proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                raise
            self.assertEqual(proc.returncode, 0, errors)
            self.assertEqual(list(home.iterdir()), [])
            self.assertEqual(list(tmp.glob("recent-sync-demo-*")), [])

        self.addCleanup(stop)
        self.assertTrue(select.select([proc.stdout], [], [], 10)[0], "Demo did not start")
        url = urlsplit(proc.stdout.readline().strip())
        self.assertEqual(url.hostname, "127.0.0.1")
        self.port = url.port

    def request(self, path, body=None, *, status=200):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            if body is None:
                connection.request("GET", path)
            else:
                connection.request("POST", path, json.dumps(body),
                                   {"Content-Type": "application/json", "X-CSRF-Token": self.token})
            with connection.getresponse() as response:
                raw = response.read()
                self.assertEqual(response.status, status, raw[:200])
                self.assertNotIn(b"recent-sync-demo-", raw)
                return json.loads(raw)
        finally:
            connection.close()

    def test_default_snapshot_and_isolated_settings(self):
        self.start_demo("default")
        initial = self.request("/api/state")
        self.token = initial["csrfToken"]
        self.assertIsNone(initial["source"])
        self.assertEqual(initial["target"]["email"], "me@example.com")
        selected = self.request("/api/state?source=Claude/lin&target=Claude/me")
        self.assertEqual(selected["source"]["email"], "lin@example.com")
        self.assertEqual(selected["source"]["profileId"], "studio")
        self.assertEqual(selected["blockers"], [])
        self.assertGreater(selected["plan"]["counts"]["branchChanged"], 0)
        self.assertTrue(selected["plan"]["sessions"][0]["source"]["cwd"].startswith("/Users/demo/Projects/"))
        history = self.request("/api/history")
        self.assertEqual([row["operation"] for row in history["events"]], ["restore", "sync"])
        self.assertEqual(len(history["backups"]), 2)
        reply = self.request("/api/reveal", {"path": history["backups"][0]["path"]}, status=400)
        self.assertIn("演示模式", reply["error"])
        for enabled in (True, False):
            settings = self.request("/api/settings", {"launchAtLogin": enabled})["settings"]
            self.assertEqual(settings["launchAtLogin"], enabled)

    def test_single(self):
        self.start_demo("single")
        state = self.request("/api/state")
        self.assertEqual(len(state["accounts"]), 1)
        self.assertEqual(state["target"]["email"], "me@example.com")
        self.assertEqual(self.request("/api/history")["events"], [])

    def test_empty(self):
        self.start_demo("empty")
        state = self.request("/api/state")
        self.assertEqual(state["accounts"], [])
        self.assertIsNone(state["planId"])
        self.assertIsNone(state["target"])

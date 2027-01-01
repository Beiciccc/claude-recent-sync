from __future__ import annotations

import errno
import json
import socket
import tempfile
import threading
import time
import unittest
from contextlib import closing
from http.client import HTTPConnection, IncompleteRead
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from claude_recent_sync import server
from test_accounts import Fixture


class RequestTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        agent = patch.object(server, "launch_agent_path", return_value=root / "agent.plist")
        agent.start()
        self.addCleanup(agent.stop)
        launcher = patch.object(server, "set_launch_at_login")
        self.launcher = launcher.start()
        self.addCleanup(launcher.stop)
        fixture = Fixture(root / "mac")
        self.context = server.AppContext(fixture.layout, port=0, state_dir=root / "state")
        self.uploads = self.context.state_dir / "uploads"
        self.web = root / "web"
        self.web.mkdir()
        self.httpd = server.AppHTTPServer(("127.0.0.1", 0), self.context, self.web)
        self.port = self.httpd.server_port
        self.origin = f"http://127.0.0.1:{self.port}"
        self.headers = {"X-CSRF-Token": self.context.csrf_token, "Origin": self.origin,
                        "Content-Type": "application/json; charset=utf-8"}
        self.upload_headers = {**self.headers, "Content-Type": "application/octet-stream"}
        thread = threading.Thread(target=self.httpd.serve_forever, args=(.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def connect(self):
        return closing(HTTPConnection("127.0.0.1", self.port, timeout=3))

    def request(self, path, body=None, *, method=None, headers=None, truncate=False):
        with self.connect() as connection:
            if isinstance(body, dict):
                body = json.dumps(body).encode("utf-8")
            connection.request(method or ("GET" if body is None else "POST"), path, body,
                               headers={**self.headers, **(headers or {})})
            if truncate:
                connection.sock.shutdown(socket.SHUT_WR)
            with connection.getresponse() as response:
                return response.status, response.headers, response.read()

    def assert_error(self, status, path, *args, **kwargs):
        actual, headers, data = self.request(path, *args, **kwargs)
        self.assertEqual(actual, status, data)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertRegex(json.loads(data)["error"], r"[\u4e00-\u9fff]")

    def test_settings_check_all_switches_before_any_side_effect(self):
        for body in (
            {"autoSync": "false"}, {"autoSync": 0}, {"launchAtLogin": 1},
            {"launchAtLogin": True, "autoSync": None}, {"unexpected": True}, {},
            b'{"autoSync":false,"autoSync":true}',
        ):
            with self.subTest(body=body):
                self.assert_error(400, "/api/settings", body)
        self.launcher.assert_not_called()
        self.assertFalse(self.context.settings.get()["autoSync"])
        for value in (True, False):
            status, _, reply = self.request("/api/settings", {"autoSync": value})
            self.assertEqual(status, 200)
            self.assertIs(json.loads(reply)["settings"]["autoSync"], value)

    def test_json_body_must_be_complete_bounded_and_utf8(self):
        path = "/api/settings"
        for length, status in (("-1", 400), ("bad", 400), ("0", 400), ("65537", 413)):
            self.assert_error(status, path, b"", headers={"Content-Length": length})
        for body in (b"{", b'"\xff"', b"[]"):
            self.assert_error(400, path, body)
        self.assert_error(415, path, {}, headers={"Content-Type": "text/plain"})
        self.assert_error(400, path, {"autoSync": True}, headers={"Content-Length": "80"}, truncate=True)
        self.assertFalse(self.context.settings.get()["autoSync"])

    def test_missing_content_length_is_reported_without_waiting(self):
        with self.connect() as connection:
            connection.putrequest("POST", "/api/settings")
            for key, value in self.headers.items():
                connection.putheader(key, value)
            connection.endheaders()
            with connection.getresponse() as response:
                self.assertEqual(response.status, 411)
                self.assertIn("长度", json.loads(response.read())["error"])

    def test_invalid_arguments_do_not_start_a_job(self):
        for path, body in (
            ("sync", {"planId": []}),
            ("restore", {"backupId": "  "}),
            ("packages/open", {"uploadId": 8, "password": "example-passphrase"}),
            ("packages/export", {"source": "Claude/account-a", "sourceProfile": [],
                                 "password": "example-passphrase"}),
            ("packages/export", {"source": "Claude/account-a", "includeGlobal": "false",
                                 "password": "example-passphrase"}),
        ):
            self.assert_error(400, "/api/" + path, body)
        self.assertIsNone(self.context.jobs.latest())
        for query in ("includeGlobal=1", "source=a&source=b", "includeGlobal="):
            self.assert_error(400, "/api/state?" + query)
        self.assert_error(404, "/api/jobs/missing")

    def test_request_origin_and_token_must_match_the_local_service(self):
        for headers in ({"X-CSRF-Token": "expired"}, {"Origin": "https://127.0.0.1:" + str(self.port)},
                        {"Host": "localhost:123"}, {"Host": "example.org"}):
            self.assert_error(403, "/api/settings", {"autoSync": True}, headers=headers)
        self.assertFalse(self.context.settings.get()["autoSync"])

    def test_upload_is_listable_only_after_final_byte(self):
        payload = b"a" * (1024 ** 2 + 1)
        with self.connect() as connection:
            connection.request("POST", "/api/packages/upload", payload[:1],
                               {**self.upload_headers, "Content-Length": str(len(payload))})
            deadline = time.monotonic() + 2
            while not list(self.uploads.glob("*.part")) and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual(len(list(self.uploads.glob("*.part"))), 1)
            self.assertFalse(list(self.uploads.glob("*.crsync")))
            connection.send(payload[1:])
            with connection.getresponse() as response:
                self.assertEqual(response.status, 200)
                token = json.loads(response.read())["uploadId"]
        published = self.uploads / (token + ".crsync")
        self.assertEqual(list(self.uploads.iterdir()), [published])
        self.assertEqual(published.stat().st_mode & 0o777, 0o600)
        self.assertEqual(published.read_bytes(), payload)

    def test_dropped_or_idle_uploads_remove_partial_files(self):
        path = "/api/packages/upload"
        headers = {**self.upload_headers, "Content-Length": "100"}
        self.assert_error(400, path, b"part", headers=headers, truncate=True)
        self.assertFalse(list(self.uploads.iterdir()))
        with patch.object(server.AppRequestHandler, "upload_timeout", .1):
            self.assert_error(408, path, b"part", headers=headers)
        self.assertFalse(list(self.uploads.iterdir()))
        self.assertEqual(self.request("/api/ping")[0], 200)

    def test_upload_size_and_storage_errors(self):
        path = "/api/packages/upload"
        self.assert_error(413, path, b"", headers={**self.upload_headers, "Content-Length": str(server.MAX_BYTES + 1)})
        with patch.object(server.shutil, "disk_usage", return_value=SimpleNamespace(free=0)):
            self.assert_error(507, path, b"file", headers=self.upload_headers)
        with patch.object(server.shutil, "disk_usage", return_value=SimpleNamespace(free=64 * 1024 ** 2 + 6)):
            self.assert_error(507, path, b"file", headers=self.upload_headers)
            self.assertFalse(self.uploads.exists())
        with patch.object(server.os, "link", side_effect=OSError(errno.ENOSPC, "no space")):
            self.assert_error(507, path, b"file", headers=self.upload_headers)
        self.assertFalse(list(self.uploads.iterdir()))

    def test_static_and_download_headers(self):
        (self.web / "index.html").write_bytes(b"index")
        (self.web / "assets").mkdir()
        (self.web / "assets/manifest.json").write_bytes(b"{}")
        self.assertEqual(self.request("/assets/manifest.json")[1]["Cache-Control"], "no-cache")
        status, headers, body = self.request("/", method="HEAD")
        self.assertEqual((status, headers["Content-Length"], body), (200, "5", b""))
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        exports = self.context.state_dir / "exports"
        exports.mkdir(exist_ok=True)
        name = "a" * 32 + ".crsync"
        url = "/api/packages/" + name
        self.assert_error(404, url)
        (exports / name).write_bytes(b"package")
        status, headers, body = self.request(url, method="HEAD")
        self.assertEqual((status, headers["Content-Length"], body), (200, "7", b""))
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn("attachment", headers["Content-Disposition"])
        self.assertRegex(headers["Content-Disposition"], r"Claude-Recent-Sync-\d{8}-\d{4}-[a-f0-9]{8}\.crsync")
        self.assertEqual(self.request(url)[2], b"package")

    def test_interrupted_download_cannot_append_a_json_error_to_the_file(self):
        exports = self.context.state_dir / "exports"
        exports.mkdir(exist_ok=True)
        name = "b" * 32 + ".crsync"
        (exports / name).write_bytes(b"package")

        def copy_prefix(source, output):
            output.write(source.read(1))
            raise OSError(errno.EIO, "read failed")

        with patch.object(server.shutil, "copyfileobj", side_effect=copy_prefix):
            with self.assertRaises(IncompleteRead) as raised:
                self.request("/api/packages/" + name)
        self.assertEqual(raised.exception.partial, b"p")

    def test_running_service_probe_is_local_and_bounded(self):
        self.assertEqual(server.existing_server_url("127.0.0.1", self.port), self.origin)
        for status, data in ((200, b"[]"), (200, b"\xff"), (200, b" " * 4097), (302, b"")):
            with patch.object(server, "HTTPConnection") as factory:
                connection = factory.return_value
                response = connection.getresponse.return_value.__enter__.return_value
                response.status = status
                response.read.return_value = data
                self.assertIsNone(server.existing_server_url("127.0.0.1", self.port))
                connection.close.assert_called_once()
                if status == 200:
                    response.read.assert_called_once_with(4097)
                else:
                    response.read.assert_not_called()

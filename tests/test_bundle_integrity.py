from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_accounts import Fixture
from claude_recent_sync import bundles
from claude_recent_sync.cli import SyncError
from claude_recent_sync.transfers import AccountTransfers


PASSWORD = "fixture-only-passphrase"


class BundleIntegrityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.fixture = Fixture(self.root / "source")
        self.bundle = self.root / "exports/account.crsync"
        self.destination = self.root / "state/imports/snapshot"

    def export(self, **kwargs):
        return bundles.export_bundle(self.fixture.layout, self.fixture.source, self.bundle, PASSWORD, **kwargs)

    def test_interrupt_during_export_does_not_publish_a_partial_file(self):
        def interrupted(archive, path, password):
            path.write_bytes(b"incomplete")
            self.assertFalse(self.bundle.exists())
            raise KeyboardInterrupt

        with patch.object(bundles, "encrypt", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
            self.export()
        self.assertEqual(list(self.bundle.parent.iterdir()), [])

    def test_import_is_invisible_until_verified_and_is_cleaned_on_interrupt(self):
        self.export()
        service = AccountTransfers(self.fixture.layout, self.root / "state")

        def interrupt(*args):
            self.assertFalse(self.destination.exists())
            self.assertEqual(service.packages(), {})
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            bundles.open_bundle(self.bundle, self.destination, PASSWORD, progress=interrupt)
        self.assertEqual(list(self.destination.parent.iterdir()), [])
        bundles.open_bundle(self.bundle, self.destination, PASSWORD)
        self.assertEqual(list(service.packages()), ["package:snapshot"])
        self.assertEqual(self.destination.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.destination / "manifest.json").stat().st_mode & 0o777, 0o600)

    def test_existing_package_and_import_are_never_replaced(self):
        self.export()
        original = self.bundle.read_bytes()
        self.destination.mkdir(parents=True)
        marker = self.destination / "keep"
        marker.write_text("existing snapshot")
        with self.assertRaises(SyncError):
            self.export()
        with self.assertRaises(SyncError):
            bundles.open_bundle(self.bundle, self.destination, PASSWORD)
        self.assertEqual(self.bundle.read_bytes(), original)
        self.assertEqual(marker.read_text(), "existing snapshot")

    def test_replaced_file_with_original_size_and_mtime_stops_export(self):
        source = self.fixture.memory / "MEMORY.md"

        def replace_after_scan(key, label, status, detail):
            if (key, status) == ("scan", "completed"):
                previous = source.stat()
                new = source.with_suffix(".tmp")
                new.write_bytes(b"x" * previous.st_size)
                os.utime(new, ns=(previous.st_atime_ns, previous.st_mtime_ns))
                new.replace(source)

        with self.assertRaisesRegex(SyncError, "打包期间改变"):
            self.export(progress=replace_after_scan)
        self.assertEqual(list(self.bundle.parent.iterdir()), [])

    def test_export_rejects_packages_exceeding_import_limits(self):
        for limit in ("MAX_MEMBERS", "MAX_MANIFEST_BYTES", "MAX_BYTES"):
            with self.subTest(limit=limit), patch.object(bundles, limit, 2), self.assertRaises(SyncError):
                self.export()
            self.assertFalse(self.bundle.exists())

    def test_hardlinked_binary_artifacts_round_trip_as_independent_files(self):
        source = self.fixture.memory / "one.bin"
        contents = bytes(range(256)) * 5000
        source.write_bytes(contents)
        os.link(source, self.fixture.memory / "two.bin")
        self.export()
        bundles.open_bundle(self.bundle, self.destination, PASSWORD)
        first, second = sorted(self.destination.rglob("*.bin"))
        self.assertEqual(first.read_bytes(), contents)
        self.assertEqual(second.read_bytes(), contents)
        self.assertFalse(first.samefile(second))

"""Fast release checks use only the standard library and checked-in assets."""

from __future__ import annotations

import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from claude_recent_sync import __version__

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("check_release", ROOT / "scripts/check_release.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


class ReleaseTests(unittest.TestCase):
    def scratch(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return Path(temp.name)

    def test_current_versions_and_built_assets_match(self):
        self.assertEqual(release.check_versions(ROOT), __version__)
        release.check_ui(ROOT)

    def test_sync_changes_only_top_level_metadata_and_is_idempotent(self):
        root = self.scratch()
        files = [release.PACKAGE / "__init__.py", Path("pyproject.toml"),
                 Path("frontend/package.json"), Path("frontend/package-lock.json")]
        for path in files:
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / path, root / path)
        (root / files[0]).write_text('__version__ = "98.76.54"\n')
        before = {path: (root / path).read_bytes() for path in files}
        with self.assertRaisesRegex(ValueError, "Version mismatch"):
            release.check_versions(root)
        self.assertEqual(before, {path: (root / path).read_bytes() for path in files})
        release.check_versions(root, sync=True)
        self.assertEqual(release.check_versions(root), "98.76.54")
        lock = json.loads((root / files[-1]).read_text())
        expected = json.loads(before[files[-1]])
        expected["version"] = expected["packages"][""]["version"] = "98.76.54"
        self.assertEqual(lock, expected)
        synced = {path: (root / path).read_bytes() for path in files}
        release.check_versions(root, sync=True)
        self.assertEqual(synced, {path: (root / path).read_bytes() for path in files})

    def test_stale_icons_and_missing_javascript_are_detected(self):
        root = self.scratch()
        for folder in [release.WEB, Path("frontend/public")]:
            shutil.copytree(ROOT / folder, root / folder)
        unexpected = root / release.WEB / "theme-init 2.js"
        unexpected.write_text("stale")
        with self.assertRaisesRegex(ValueError, "Unexpected built"):
            release.check_ui(root)
        unexpected.unlink()
        icon = root / release.WEB / "favicon.svg"
        icon.write_text("<svg/>")
        with self.assertRaisesRegex(ValueError, "favicon.svg"):
            release.check_ui(root)
        shutil.copyfile(ROOT / release.WEB / "favicon.svg", icon)
        for path in (root / release.WEB / "assets").glob("*.js"):
            path.unlink()
        with self.assertRaisesRegex(ValueError, r"assets/.*\.js"):
            release.check_ui(root)

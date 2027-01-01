#!/usr/bin/env python3
"""Verify source metadata, built UI and (optionally) both Python distributions.

    python3 scripts/check_release.py --sync-version   # after editing __version__
    python3 -m build
    python3 scripts/check_release.py --dist dist
"""

from __future__ import annotations

import argparse
import json
import re
import tarfile
import zipfile
from configparser import ConfigParser
from email.parser import BytesHeaderParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = Path("src/claude_recent_sync")
WEB = PACKAGE / "web_dist"
ICON = Path("assets/app-icon.svg")


def check_versions(root: Path, sync: bool = False) -> str:
    """Use the same literal as the CLI and macOS installer, without importing the app."""
    text = (root / PACKAGE / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__\s*=\s*"([0-9][0-9A-Za-z.+-]*)"$', text, re.MULTILINE)
    if not match:
        raise ValueError("No valid __version__ found in the Python package")
    version = match[1]
    updates = {}
    # The project supports Python 3.9, where tomllib is unavailable. Only
    # replace this project's single literal version and preserve all other text.
    project = root / "pyproject.toml"
    text = project.read_text(encoding="utf-8")
    fields = list(re.finditer(r'^version\s*=\s*"([^"]+)"$', text, re.MULTILINE))
    if len(fields) != 1:
        raise ValueError("Expected a single project version in pyproject.toml")
    field = fields[0]
    if field[1] != version:
        updates[project] = text[:field.start(1)] + version + text[field.end(1):]
    for name in ("package.json", "package-lock.json"):
        path = root / "frontend" / name
        data = json.loads(path.read_text(encoding="utf-8"))
        records = [data] if name == "package.json" else [data, data["packages"][""]]
        if any(item.get("version") != version for item in records):
            for item in records:
                item["version"] = version
            updates[path] = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if updates and not sync:
        names = ", ".join(str(path.relative_to(root)) for path in updates)
        raise ValueError(f"Version mismatch ({version}) in {names}. Run scripts/check_release.py --sync-version")
    for path, content in updates.items():
        path.write_text(content, encoding="utf-8")
    return version


def check_ui(root: Path) -> None:
    web = root / WEB
    html = (web / "index.html").read_text(encoding="utf-8")
    names = set(re.findall(r"""(?:src|href)=["']/([^"']+)["']""", html))
    for extension in ("js", "css"):
        if not any(name.startswith("assets/") and name.endswith("." + extension) for name in names):
            raise ValueError(f"Missing built {extension} entry in {WEB}/index.html")
    for name in names:
        path = web / name
        if web.resolve() not in path.resolve().parents or not path.is_file() or not path.stat().st_size:
            raise ValueError(f"Missing or invalid UI asset: {name}")
    extras = {path.relative_to(web).as_posix() for path in web.rglob("*")
              if path.is_file() and not path.name.startswith(".")} - names - {"index.html"}
    if extras:
        raise ValueError("Unexpected built files: " + ", ".join(sorted(extras)) + ". Run npm run build in frontend/")
    for name in ("favicon-32.png", "favicon.svg", "apple-touch-icon.png", "theme-init.js"):
        if name not in names or (web / name).read_bytes() != (root / "frontend/public" / name).read_bytes():
            raise ValueError(f"Stale or unreferenced UI asset: {name}. Run npm run build in frontend/")
    if not (root / ICON).stat().st_size:
        raise ValueError(f"Empty app icon: {ICON}")


def check_dist(root: Path, directory: Path, version: str) -> None:
    """Compare packaged bytes in place. No extraction, installation or network required."""
    base = f"claude_recent_sync-{version}"
    runtime = [*sorted((root / PACKAGE).glob("*.py")), *sorted((root / WEB).rglob("*"))]
    with zipfile.ZipFile(directory / f"{base}-py3-none-any.whl") as wheel, \
            tarfile.open(directory / f"{base}.tar.gz", "r:gz") as source:
        def sdist(name):
            member = source.getmember(f"{base}/{name}")
            if not member.isfile():
                raise ValueError(f"Expected a regular file in sdist: {name}")
            with source.extractfile(member) as stream:
                return stream.read()

        for raw in (wheel.read(f"{base}.dist-info/METADATA"), sdist("PKG-INFO")):
            metadata = BytesHeaderParser().parsebytes(raw)
            if metadata["Name"] != "claude-recent-sync" or metadata["Version"] != version:
                raise ValueError("Distribution metadata does not match the source package")
        entry_points = ConfigParser()
        entry_points.read_string(wheel.read(f"{base}.dist-info/entry_points.txt").decode("utf-8"))
        for name, module in (("claude-recent-sync", "cli"), ("claude-recent-sync-ui", "server")):
            if entry_points["console_scripts"].get(name) != f"claude_recent_sync.{module}:main":
                raise ValueError(f"Missing or incorrect wheel command: {name}")
        for path in [*runtime, root / ICON]:
            if not path.is_file() or path.name.startswith(".") or " " in path.name:
                continue
            target = (f"claude_recent_sync/{ICON.name}" if path == root / ICON
                      else path.relative_to(root / "src").as_posix())
            expected = path.read_bytes()
            if wheel.read(target) != expected or sdist(path.relative_to(root).as_posix()) != expected:
                raise ValueError(f"Distribution is out of date: {target}")
        for name in ("bin/claude-recent-sync", "bin/claude-recent-sync-ui", "scripts/install-macos-app.sh",
                     "scripts/macos-launcher.py", "pyproject.toml", "frontend/package.json", "frontend/package-lock.json"):
            if sdist(name) != (root / name).read_bytes():
                raise ValueError(f"Source distribution is out of date: {name}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sync-version", action="store_true", help="Apply Python's __version__ to package metadata.")
    parser.add_argument("--dist", type=Path, help="Check the wheel and source archive in this directory.")
    args = parser.parse_args()
    try:
        version = check_versions(ROOT, args.sync_version)
        check_ui(ROOT)
        if args.dist:
            check_dist(ROOT, args.dist, version)
    except (OSError, KeyError, ValueError, tarfile.TarError, zipfile.BadZipFile) as error:
        parser.error(str(error))
    print(f"Claude Recent Sync {version}: metadata and UI verified" + (", wheel and sdist verified" if args.dist else ""))


if __name__ == "__main__":
    main()

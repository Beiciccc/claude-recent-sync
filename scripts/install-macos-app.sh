#!/bin/zsh -f
set -euo pipefail

repo_root=${0:A:h:h}
install_root="${1:-$HOME/Applications}"
install_root=${install_root:a}
app_path="$install_root/Claude Recent Sync.app"

if ! python_bin="$(whence -p -- "${PYTHON_BIN:-python3}")" ||
   ! "$python_bin" -IB -c 'import sys; sys.exit(sys.version_info < (3, 9))'; then
  print -u2 "Python 3.9 or newer is required. Set PYTHON_BIN to a working Python executable."
  exit 1
fi
python_bin=${python_bin:a}

# Build on the destination volume. Until the final swap, the old app stays intact.
mkdir -p "$install_root"
work_dir="$(mktemp -d "$install_root/.claude-recent-sync.XXXXXXXX")"
trap 'rm -rf -- "$work_dir"' EXIT
staged="$work_dir/Claude Recent Sync.app"

cat > "$work_dir/launcher.applescript" <<'APPLESCRIPT'
on run
  try
    set launcherPath to POSIX path of (path to resource "claude-recent-sync-ui" in directory "bin")
    set serverURL to do shell script (quoted form of launcherPath & " --app-url")
    open location serverURL
  on error reason number errorNumber
    if errorNumber is not -128 then
      display alert "无法打开 Claude Recent Sync" message reason as critical buttons {"好"} default button 1
    end if
  end try
end run
APPLESCRIPT
osacompile -o "$staged" "$work_dir/launcher.applescript"

resources="$staged/Contents/Resources"
mkdir -p "$resources/bin" "$resources/runtime"
# Only stage application modules and browser assets that belong to this build.
# File providers sometimes leave "name 2.js" or an older bundle in the checkout.
"$python_bin" -IB - "$repo_root/src/claude_recent_sync" "$resources/runtime/claude_recent_sync" <<'PY'
import re
import shutil
import sys
from pathlib import Path

source, package = map(Path, sys.argv[1:3])
package.mkdir()
for module in source.glob("*.py"):
    if module.stem.isidentifier() and module.is_file() and not module.is_symlink():
        shutil.copyfile(module, package / module.name)
web = source / "web_dist"
html = (web / "index.html").read_text(encoding="utf-8")
assets = set(re.findall(r"""(?:src|href)=["']/([^"']+)["']""", html))
for name in sorted(assets | {"index.html"}):
    path = web / name
    if (Path(name).is_absolute() or ".." in Path(name).parts or path.is_symlink()
            or not path.is_file() or not path.stat().st_size or path.resolve() != web.resolve() / name):
        sys.exit(f"Missing frontend asset: {name}. Rebuild the frontend and retry.")
    destination = package / "web_dist" / name
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(path, destination)
PY
cp "$repo_root/scripts/macos-launcher.py" "$resources/bin/"
launcher="$resources/bin/claude-recent-sync-ui"
{
  print -r -- '#!/bin/zsh -f'
  print -r -- "preferred=${(q)python_bin}"
  cat <<'LAUNCHER'
# A previously selected Python may have moved during an OS or Homebrew update.
for candidate in "$preferred" /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
  if [[ -x "$candidate" ]] && "$candidate" -IB -c 'import sys; sys.exit(sys.version_info < (3, 9))' >/dev/null 2>&1; then
    exec "$candidate" -IB "${0:A:h}/macos-launcher.py" "$@"
  fi
done
print -u2 "未找到可用的 Python 3.9 或更高版本。请安装 Python 后重新安装 Claude Recent Sync。"
exit 1
LAUNCHER
} > "$launcher"
chmod +x "$launcher"
version="$("$launcher" --check-install)"

icon_svg="$repo_root/assets/app-icon.svg"
icon_png="$work_dir/app-icon.svg.png"
iconset="$work_dir/AppIcon.iconset"
mkdir -p "$iconset"
if ! qlmanage -t -s 1024 -o "$work_dir" "$icon_svg" >/dev/null 2>&1 || [[ ! -s "$icon_png" ]]; then
  sips -s format png -Z 1024 "$icon_svg" --out "$icon_png" >/dev/null
fi
for size in 16 32 128 256 512; do
  sips -z "$size" "$size" "$icon_png" --out "$iconset/icon_${size}x${size}.png" >/dev/null
  sips -z "$((size * 2))" "$((size * 2))" "$icon_png" --out "$iconset/icon_${size}x${size}@2x.png" >/dev/null
done
iconutil -c icns "$iconset" -o "$resources/applet.icns"

bundle_id="com.beiciccc.claude-recent-sync"
plist="$staged/Contents/Info.plist"
# New osacompile versions also ship the generic Script Editor icon in an
# asset catalog. Finder gives that catalog priority over our .icns file.
if [[ -f "$resources/Assets.car" ]]; then
  mv "$resources/Assets.car" "$work_dir/"
fi
# osacompile inserts permission strings for unrelated AppleScript applications.
# This launcher runs the bundled local server and opens the browser.
for key in NSCameraUsageDescription NSMicrophoneUsageDescription NSCalendarsUsageDescription \
    NSAppleMusicUsageDescription NSContactsUsageDescription NSHomeKitUsageDescription \
    NSPhotoLibraryUsageDescription NSRemindersUsageDescription NSSiriUsageDescription \
    NSSystemAdministrationUsageDescription; do
  plutil -remove "$key" "$plist" >/dev/null 2>&1 || true
done
plutil -remove CFBundleIconName "$plist" >/dev/null 2>&1 || true
plutil -remove LSMinimumSystemVersionByArchitecture "$plist" >/dev/null 2>&1 || true
plutil -replace CFBundleIconFile -string "applet.icns" "$plist"
plutil -replace CFBundleName -string "Claude Recent Sync" "$plist"
plutil -replace CFBundleDisplayName -string "Claude Recent Sync" "$plist"
plutil -replace CFBundleIdentifier -string "$bundle_id" "$plist"
plutil -replace CFBundleShortVersionString -string "$version" "$plist"
plutil -replace CFBundleVersion -string "$version" "$plist"
plutil -replace LSMinimumSystemVersion -string "12.0" "$plist"
# Finder or a file provider can attach these to a freshly compiled applet.
# Only clean the staged app, leaving source files and other attributes alone.
/usr/bin/xattr -rd com.apple.ResourceFork "$staged"
/usr/bin/xattr -rd com.apple.FinderInfo "$staged"
codesign --force --deep --sign - --timestamp=none "$staged" >/dev/null
codesign --verify --strict --deep "$staged"

# On macOS renamex_np exchanges two nonempty directories in one operation.
# A failed swap leaves the old app at its original path. On success the trap
# removes the previous copy, now inside the temporary directory.
"$python_bin" -IB - "$staged" "$app_path" "$bundle_id" <<'PY'
import ctypes
import os
import plistlib
import sys
from pathlib import Path

staged, installed = map(Path, sys.argv[1:3])
RENAME_SWAP, RENAME_EXCL = 0x02, 0x04
if installed.is_symlink():
    sys.exit(f"Refusing to replace a symbolic link: {installed}")
if installed.exists():
    try:
        info = plistlib.loads((installed / "Contents/Info.plist").read_bytes())
    except (OSError, ValueError, plistlib.InvalidFileException):
        info = {}
    if not isinstance(info, dict) or info.get("CFBundleIdentifier") != sys.argv[3]:
        sys.exit(f"Refusing to replace an unrecognized application: {installed}")
    mode = RENAME_SWAP
else:
    mode = RENAME_EXCL

rename = ctypes.CDLL(None, use_errno=True).renamex_np
if rename(os.fsencode(staged), os.fsencode(installed), mode):
    sys.exit(f"Cannot install {installed}: {os.strerror(ctypes.get_errno())}")
PY

printf '%s\n' "$app_path"

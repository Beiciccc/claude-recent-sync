"""Read-only checks for the shared transcripts behind a Desktop Code switch."""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from .cli import (
    QUICK_SCAN_BYTES,
    ClaudeLayout,
    ProfileRef,
    SyncError,
    _open_regular,
    file_stamp,
    inspect_profile,
    inspect_transcript,
)


def switch_health(layout: ClaudeLayout, profile: ProfileRef) -> dict:
    """Keep a questionable file in place and skip only its associated entries."""
    health, links = inspect_profile(layout, profile)
    health["onlyApiErrors"] = 0
    for link in links:
        if not link.transcript:
            continue
        check = inspect_transcript(link.transcript, deep=False)
        if check.conversation_issue:
            health["ok"] = False
            health["missingTranscripts"].append({
                "index": link.index.name, "cliSessionId": link.identifier, "reason": check.conversation_issue,
            })
        elif check.only_api_errors:
            health["onlyApiErrors"] += 1
    return health


def unreadable_count(index: dict[str, Path], identifiers: set[str]) -> int:
    count = 0
    for sid in identifiers:
        check = inspect_transcript(index[sid], deep=False) if sid in index else None
        if not check or check.reason or check.conversation_issue:
            count += 1
    return count


def _fingerprint(path: Path, version: tuple[int, ...], size: int) -> bytes:
    """Compare the old prefix after growth, bounding I/O on multi-GB files."""
    digest = hashlib.sha256()
    with open(path, "rb", opener=_open_regular) as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or file_stamp(opened) != version:
            raise SyncError("换号期间转录已更改，请稍后再试。")
        if size <= QUICK_SCAN_BYTES:
            digest.update(stream.read(size))
        else:
            window = 16 * 1024
            digest.update(stream.read(window))
            stream.seek(size - window)
            digest.update(stream.read(window))
        if file_stamp(os.fstat(stream.fileno())) != version or file_stamp(path.lstat()) != version:
            raise SyncError("换号期间转录仍在变化，请稍后再试。")
    return digest.digest()


@dataclass(frozen=True)
class WatchedTranscript:
    path: Path
    stamp: tuple[int, ...]
    digest: bytes

    @classmethod
    def capture(cls, path: Path) -> WatchedTranscript:
        version = file_stamp(path.lstat())
        return cls(path, version, _fingerprint(path, version, version[2]))

    def check(self, path: Path | None) -> bool:
        """Return whether the file grew. Never copy stale text back over a running session."""
        if path != self.path:
            raise SyncError("换号期间关联转录已移动或失联，请检查本机会话。")
        now = file_stamp(self.path.lstat())
        if now == self.stamp:
            return False
        if now[:2] != self.stamp[:2] or now[2] < self.stamp[2]:
            raise SyncError("换号期间关联转录被替换或截短，请检查本机会话。")
        if (_fingerprint(self.path, now, self.stamp[2]) != self.digest
                or (now[2] == self.stamp[2] and now[2] > QUICK_SCAN_BYTES)):
            raise SyncError("换号期间已有转录内容发生变化，请检查本机会话。")
        return now[2] > self.stamp[2]


def watch_transcripts(layout: ClaudeLayout, heads: set[str], prior: set[str]) -> dict[str, WatchedTranscript]:
    files = layout.build_transcript_index(requested=heads | prior)
    if not heads.issubset(files):
        raise SyncError("换号期间主转录已失联，请刷新检查。")
    try:
        return {sid: WatchedTranscript.capture(path) for sid, path in files.items()}
    except OSError as exc:
        raise SyncError("换号期间无法读取关联转录，请检查本机会话。") from exc


def check_transcripts(files: dict[str, Path], expected: dict[str, WatchedTranscript]) -> int:
    try:
        return sum(record.check(files.get(sid)) for sid, record in expected.items())
    except OSError as exc:
        raise SyncError("复查时无法读取关联转录，请检查本机会话。") from exc

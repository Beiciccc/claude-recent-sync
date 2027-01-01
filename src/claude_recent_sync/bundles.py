from __future__ import annotations

import codecs
import gzip
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import stat
import struct
import subprocess
import tarfile
import tempfile
import uuid
import zlib
from collections import defaultdict, deque
from contextlib import contextmanager
from functools import lru_cache
from itertools import zip_longest
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

from .accounts import account_context, project_key
from .cli import (
    MAX_TRANSCRIPT_LINE_BYTES, ClaudeLayout, ProfileRef, SyncError, file_sha256, file_stamp,
    inspect_transcript, read_session_index, valid_component,
)
from .shared_files import LINK_FIELDS
from .project_paths import check_export_projects, record_transcript_project
from .workflow import iso_now

MAGIC = b"CRSYNC1\n"
ITERATIONS = 200_000
MAX_BYTES = 32 * 1024 ** 3
MAX_MANIFEST_BYTES = 64 * 1024 ** 2
MAX_INDEX_BYTES = 32 * 1024 ** 2
MAX_MEMBERS = 200_000  # Includes manifest.json.
GLOBAL_NAMES = {"CLAUDE.md", "rules", "commands", "agents", "skills", "codex-context"}
PATH_FIELDS = {"cwd", "originCwd", "projectPath", "fullPath", "worktreePath", "originalCwd", "transcriptPath"}
LINK_MARKERS = tuple(f'"{key}"'.encode() for key in LINK_FIELDS | {"agentId"})


def private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)
    return path


def check_password(password: str) -> None:
    if len(password) < 12 or "\n" in password or "\r" in password or len(password) > 1024:
        raise SyncError("迁移口令至少 12 个字符，不能包含换行。")


@lru_cache(maxsize=4)
def salt_options(executable: str) -> list[str]:
    help_result = subprocess.run([executable, "enc", "-help"], capture_output=True)
    # Pin the salt size for interoperability with macOS LibreSSL.
    return ["-saltlen", "8"] if b"-saltlen" in help_result.stdout + help_result.stderr else []


def encrypt(source: Path, destination: Path, password: str, *, executable="openssl") -> None:
    check_password(password)
    salt = secrets.token_bytes(16)
    header = json.dumps({"version": 1, "salt": salt.hex(), "iterations": ITERATIONS}).encode()
    key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS)
    with tempfile.TemporaryDirectory(dir=destination.parent) as folder:
        cipher = Path(folder) / "cipher"
        result = subprocess.run(
            [executable, "enc", "-aes-256-cbc", "-pbkdf2", *salt_options(executable), "-iter", str(ITERATIONS),
             "-md", "sha256", "-salt", "-in", str(source), "-out", str(cipher), "-pass", "stdin"],
            input=(password + "\n").encode(), capture_output=True,
        )
        if result.returncode:
            raise SyncError("加密失败，请确认本机 OpenSSL 支持 PBKDF2。")
        prefix = MAGIC + struct.pack(">I", len(header)) + header
        digest = hmac.new(key, prefix, hashlib.sha256)
        with destination.open("xb") as output, cipher.open("rb") as stream:
            destination.chmod(0o600)
            output.write(prefix)
            for block in iter(lambda: stream.read(1024 ** 2), b""):
                digest.update(block)
                output.write(block)
            output.write(digest.digest())


def decrypt(source: Path, destination: Path, password: str, *, executable="openssl") -> None:
    check_password(password)
    with source.open("rb") as stream:
        if stream.read(len(MAGIC)) != MAGIC:
            raise SyncError("不是受支持的账号迁移包。")
        length_bytes = stream.read(4)
        if len(length_bytes) != 4:
            raise SyncError("迁移包头部不完整。")
        length = struct.unpack(">I", length_bytes)[0]
        if length > 4096:
            raise SyncError("迁移包头部无效。")
        raw = stream.read(length)
        try:
            header = json.loads(raw)
            salt = bytes.fromhex(header["salt"])
            if header["version"] != 1 or header["iterations"] != ITERATIONS or len(salt) != 16:
                raise ValueError()
        except (ValueError, KeyError, TypeError) as exc:
            raise SyncError("迁移包头部无效。") from exc
        size = source.stat().st_size - len(MAGIC) - 4 - length - 32
        if size <= 0 or size > MAX_BYTES:
            raise SyncError("迁移包大小无效。")
        key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS)
        digest = hmac.new(key, MAGIC + length_bytes + raw, hashlib.sha256)
        with tempfile.TemporaryDirectory(dir=destination.parent) as folder:
            cipher = Path(folder) / "cipher"
            with cipher.open("wb") as output:
                remaining = size
                while remaining:
                    block = stream.read(min(1024 ** 2, remaining))
                    if not block:
                        raise SyncError("迁移包不完整。")
                    output.write(block)
                    digest.update(block)
                    remaining -= len(block)
            if not hmac.compare_digest(digest.digest(), stream.read(32)):
                raise SyncError("口令不正确，或迁移包已损坏。")
            result = subprocess.run(
                [executable, "enc", "-d", "-aes-256-cbc", "-pbkdf2", *salt_options(executable), "-iter", str(ITERATIONS),
                 "-md", "sha256", "-in", str(cipher), "-out", str(destination), "-pass", "stdin"],
                input=(password + "\n").encode(), capture_output=True,
            )
            if result.returncode:
                raise SyncError("迁移包解密失败。")
            destination.chmod(0o600)


def valid_payload_path(value: str) -> PurePosixPath:
    p = PurePosixPath(value)
    if p.is_absolute() or ".." in p.parts or "\\" in value or "\x00" in value or str(p) != value:
        raise SyncError("迁移包包含非法路径。")
    parts = p.parts
    if len(parts) == 2 and parts[0] == "indexes" and parts[1].startswith("local_") and p.suffix == ".json":
        return p
    if len(parts) >= 3 and parts[0] == "projects" and parts[1].startswith("-"):
        return p
    if len(parts) >= 3 and parts[0] == "file-history":
        return p
    if (len(parts) >= 2 and parts[0] == "global" and parts[1] in GLOBAL_NAMES
            and (parts[1] != "CLAUDE.md" or len(parts) == 2)):
        return p
    raise SyncError("迁移包包含未允许的文件。")


def regular_files(root: Path, *, mirror: Path | None = None):
    if root.is_symlink() or not root.is_dir():
        return

    def visit(directory):
        with os.scandir(directory) as entries:
            for entry in sorted(entries, key=lambda item: item.name):
                if entry.name in {".DS_Store", "__pycache__"}:
                    continue
                path = Path(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    yield from visit(path)
                elif entry.is_file(follow_symlinks=False) and path != mirror:
                    yield path
                elif mirror is not None and (path == mirror or mirror in path.parents):
                    # Imported project memory is mirrored. Omitting a linked file
                    # here would incorrectly mark a target memory for deletion.
                    raise SyncError("项目记忆含有链接或特殊文件，无法完整迁移。请检查记忆目录后重试。")

    try:
        yield from visit(root)
    except OSError as exc:
        raise SyncError("无法完整读取来源目录，请检查访问权限后重试。") from exc


class _SourceVersion(NamedTuple):
    size: int
    stamp: tuple[int, ...]


def _signature(path: Path) -> _SourceVersion:
    try:
        info = path.lstat()
    except OSError as exc:
        raise SyncError("来源文件无法读取，请刷新后重试。") from exc

    if not stat.S_ISREG(info.st_mode):
        raise SyncError("来源包含链接或非普通文件，无法迁移。")
    return _SourceVersion(info.st_size, file_stamp(info))


@contextmanager
def _source_stream(path: Path, version: _SourceVersion):
    def opener(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    try:
        stream = open(path, "rb", opener=opener)
    except OSError as exc:
        raise SyncError("来源文件在打包期间改变，请刷新后重试。") from exc
    with stream:
        if file_stamp(os.fstat(stream.fileno())) != version.stamp:
            raise SyncError("来源文件在打包期间改变，请刷新后重试。")
        yield stream


def _check_space(directory: Path, size: int) -> int:
    free = shutil.disk_usage(directory).free
    mib = 1024 ** 2
    available = free - 64 * mib
    if size > available:
        needed = (size + mib - 1) // mib + 64
        raise SyncError(f"迁移临时空间不足。此步骤至少需要 {needed} MiB，当前剩余 {free // mib} MiB。")
    return available


def _absolute(value) -> bool:
    return (isinstance(value, str) and value.startswith("/") and "\x00" not in value
            and ".." not in PurePosixPath(value).parts)


def _is_transcript(relative: PurePosixPath) -> bool:
    return (len(relative.parts) >= 2 and relative.suffix == ".jsonl"
            and not {"memory", "tool-results", "__pycache__"}.intersection(relative.parts[1:-1]))


class _DigestReader:
    """Hash exactly the bytes written to tar, without a second disk read."""

    def __init__(self, stream):
        self.stream = stream
        self.digest = hashlib.sha256()

    def read(self, size):
        block = self.stream.read(size)
        if len(block) != size:
            raise SyncError("来源文件在打包期间改变，请刷新后重试。")
        self.digest.update(block)
        return block


def _linked_transcripts(layout, indexes, signatures):
    transcript_index = layout.build_transcript_index()
    cwd_by_root: dict[str, str] = {}
    linked: dict[str, str] = {}
    pending = deque()
    primary = set()

    def reference(value, cwd):
        if isinstance(value, str) and value in transcript_index and value not in linked:
            linked[value] = cwd
            pending.append(value)
        elif isinstance(value, list):
            for item in value:
                reference(item, cwd)
        elif isinstance(value, dict):
            for field in ("sessionId", "cliSessionId"):
                reference(value.get(field), cwd)

    for index in indexes:
        data = read_session_index(index)
        cwd = data.get("cwd")
        if not _absolute(cwd):
            raise SyncError("来源会话缺少有效项目路径。")
        sid = data.get("cliSessionId")
        if not isinstance(sid, str) or sid not in transcript_index:
            raise SyncError("来源会话缺少关联转录，请刷新后重试。")
        primary.add(sid)
        for candidate in (cwd, data.get("originCwd")):
            if _absolute(candidate):
                cwd_by_root.setdefault(project_key(candidate), candidate)
        # A title, message or bridge ID that happens to equal another local session
        # ID is not a link. Follow only local session references.
        for field, value in data.items():
            if (field in LINK_FIELDS or field in {"priorSessions", "parentSession", "forkedFrom"}
                    or field.lower().endswith(("clisessionid", "clisessionids"))):
                reference(value, cwd)

    selected = set()
    fallback_roots = {}
    while pending:
        sid = pending.popleft()
        path = transcript_index[sid]
        relative = path.relative_to(layout.projects_dir)
        if not _is_transcript(relative) or not valid_component(sid):
            raise SyncError("来源会话缺少有效的项目转录。")
        signatures[path] = _signature(path)
        if sid in primary and inspect_transcript(path).reason:
            raise SyncError("来源会话的转录内容无效，请检查后再导出。")
        selected.add(path)
        key = relative.parts[0]
        found_project = False
        # Older CLI versions stored subagent files at the project root. Follow
        # those links once even when the transcript graph contains cycles.
        with _source_stream(path, signatures[path]) as stream:
            for line in iter(lambda: stream.readline(MAX_TRANSCRIPT_LINE_BYTES + 1), b""):
                if len(line) > MAX_TRANSCRIPT_LINE_BYTES:
                    raise SyncError("关联转录中的单条记录超过 32 MiB，无法导出。")
                if (found_project or b'"cwd"' not in line) and not any(marker in line for marker in LINK_MARKERS):
                    continue
                try:
                    row = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(row, dict):
                    continue
                if not found_project and _absolute(row.get("cwd")) and project_key(row["cwd"]) == key:
                    record_transcript_project(cwd_by_root, key, row["cwd"])
                    found_project = True
                for field in LINK_FIELDS:
                    reference(row.get(field), linked[sid])
                tool_result = row.get("toolUseResult")
                for agent in (row.get("agentId"), tool_result.get("agentId") if isinstance(tool_result, dict) else None):
                    if isinstance(agent, str):
                        reference(agent if agent.startswith("agent-") else "agent-" + agent, linked[sid])
        fallback_roots.setdefault(key, linked[sid])
    # A parent path is only a fallback for older records lacking a cwd. Do
    # not let it override project metadata from another linked transcript.
    for key, cwd in fallback_roots.items():
        cwd_by_root.setdefault(key, cwd)
    return selected, cwd_by_root


def _bundle_inputs(layout, indexes, roots, selected, include_global):
    for path in indexes:
        yield path, "indexes/" + path.name

    # Only a selected transcript's own sibling directory contains its artifacts.
    # An unrelated session can have an identical file or folder name deeper down.
    artifact_roots = {path.with_suffix("") for path in selected}
    for root in roots:
        if root.is_symlink() or not root.is_dir():
            raise SyncError("项目目录在打包期间改变，请刷新后重试。")
        for path in regular_files(root, mirror=root / "memory"):
            rel = path.relative_to(root)
            if (rel.parts[0] == "memory" or path in selected
                    or any(parent in artifact_roots for parent in path.parents)):
                yield path, "projects/" + root.name + "/" + rel.as_posix()

    history = layout.projects_dir.parent / "file-history"
    if not history.is_symlink():
        for sid in sorted(path.stem for path in selected):
            folder = history / sid
            for path in regular_files(folder):
                yield path, "file-history/" + sid + "/" + path.relative_to(folder).as_posix()
    if include_global:
        for name in sorted(GLOBAL_NAMES):
            root = layout.projects_dir.parent / name
            if root.is_symlink():
                continue
            if root.is_file():
                yield root, "global/" + name
            elif root.is_dir():
                for path in regular_files(root):
                    yield path, "global/" + name + "/" + path.relative_to(root).as_posix()


def export_version(layout: ClaudeLayout, ref: ProfileRef, *, indexes: dict[str, str] | None = None,
                   expected: str | None = None) -> str:
    """Identify exactly the local workspace, selection policy and index bytes being exported."""
    if indexes is None:
        indexes = ref.index_hashes()
    # An explicit subset must stay distinct from exporting an entire workspace,
    # even when that subset currently contains every index in the workspace.
    scope = (layout.claude_dir.name, ref.account_id, ref.profile_id,
             ref.selected_indexes is not None, sorted(indexes.items()))
    version = hashlib.sha256(json.dumps(scope, separators=(",", ":")).encode()).hexdigest()
    if expected is not None and version != expected:
        raise SyncError("来源工作区或所选会话已改变，请刷新并重新核对后再导出。")
    return version


def export_bundle(layout: ClaudeLayout, ref: ProfileRef, output: Path, password: str,
                  include_global: bool = True, progress=None, account_email: str | None = None, *,
                  selected_indexes: list[str] | None = None, expected_version: str | None = None) -> dict[str, Any]:
    check_password(password)
    ref = ref.select_indexes(selected_indexes)
    if progress:
        progress("scan", "关联会话分支与记忆", "running", None)
    if output.exists() or output.is_symlink():
        raise SyncError("迁移包文件已存在，请选择新的文件名。")
    if expected_version is not None:
        export_version(layout, ref, expected=expected_version)
    indexes = ref.index_paths()
    signatures = {p: _signature(p) for p in indexes}
    if any(signature.size > MAX_INDEX_BYTES for signature in signatures.values()):
        raise SyncError("单个会话索引超过 32 MiB，无法导出。")
    context = account_context(layout, ref, deep=True)
    if context["missingTranscripts"] or context.get("invalidTranscripts") or not indexes:
        raise SyncError("来源为空，或对话记录缺失或无效，无法导出。")
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    selected, cwd_by_root = _linked_transcripts(layout, indexes, signatures)
    roots = sorted({Path(root) for root in context["projectRoots"]}
                   | {layout.projects_dir / path.relative_to(layout.projects_dir).parts[0] for path in selected})
    if any(root.name not in cwd_by_root for root in roots):
        raise SyncError("无法确定项目目录的原始路径。")
    projects = {root.name: cwd_by_root[root.name] for root in roots}
    check_export_projects(layout, projects)
    inputs = []
    memories = []
    for path, name in _bundle_inputs(layout, indexes, roots, selected, include_global):
        if len(inputs) >= MAX_MEMBERS - 1:
            raise SyncError("账号文件过多，超出迁移包文件数上限。")
        inputs.append((path, name))
        if path not in signatures:
            signatures[path] = _signature(path)
        if name.startswith("projects/") and name.split("/", 3)[2] == "memory":
            memories.append(path)
    context["projectCount"] = len(roots)
    context["memoryFileCount"] = len(memories)
    context["memoryBytes"] = sum(signatures[path].size for path in memories)
    context["globalMemoryPresent"] = any(name == "global/CLAUDE.md" for _, name in inputs)
    context["transcriptFileCount"] = sum(
        name.startswith("projects/") and _is_transcript(PurePosixPath(name.removeprefix("projects/")))
        for _, name in inputs)
    if progress:
        progress("scan", "关联会话分支与记忆", "completed", f"{len(indexes)} 个会话")
    total = sum(signatures[path].size for path, _ in inputs)
    if total > MAX_BYTES:
        raise SyncError("账号数据超过当前 32 GiB 迁移包上限。")
    records = []
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".crsync-export-") as folder:
        archive = Path(folder) / "account.tar.gz"
        with tarfile.open(archive, "w:gz", compresslevel=6, copybufsize=1024 ** 2) as tar:
            for number, (path, name) in enumerate(inputs, 1):
                valid_payload_path(name)
                # Materialize hard-linked files independently. Import accepts regular files only.
                info = tarfile.TarInfo(name)
                info.size, info.mode = signatures[path].size, 0o600
                with _source_stream(path, signatures[path]) as stream:
                    reader = _DigestReader(stream)
                    tar.addfile(info, reader)
                records.append({"path": name, "size": info.size, "sha256": reader.digest.hexdigest()})
                if progress and (number == 1 or number % 250 == 0):
                    progress("package", "打包账号上下文", "running", f"{number} / {len(inputs)}")
            if expected_version is not None:
                # Verify the bytes actually stored in the archive as well as the live files.
                packed = {r["path"].removeprefix("indexes/"): r["sha256"] for r in records
                          if r["path"].startswith("indexes/")}
                export_version(layout, ref, indexes=packed, expected=expected_version)
            manifest = {"format": 1, "createdAt": iso_now(), "sourceHome": str(layout.projects_dir.parent.parent),
                        "accountId": ref.account_id, "profileId": ref.profile_id, "accountEmail": account_email,
                        "deployment": layout.claude_dir.name, "indexCount": len(indexes),
                        "roots": [{"key": root.name, "cwd": cwd_by_root[root.name]} for root in roots],
                        "context": context, "includeGlobal": include_global, "files": records}
            if ref.selected_indexes is not None:
                manifest["partialExport"] = True
            validate_manifest(manifest)
            _primary_transcripts(ref.session_dir, manifest)
            payload = json.dumps(manifest, ensure_ascii=True).encode()
            if len(payload) > MAX_MANIFEST_BYTES or total + len(payload) > MAX_BYTES:
                raise SyncError("迁移清单或账号数据超出迁移包上限。")
            info = tarfile.TarInfo("manifest.json")
            info.size, info.mode = len(payload), 0o600
            tar.addfile(info, io.BytesIO(payload))
        # Check membership as well as individual signatures. A newly created
        # memory file must not silently disappear from a mirrored snapshot.
        check_export_projects(layout, projects)
        fresh = _bundle_inputs(layout, ref.index_paths(), roots, selected, include_global)
        if any(before != after for before, after in zip_longest(inputs, fresh)):
            raise SyncError("来源文件列表在打包期间改变，请等待会话结束后重试。")
        for path, signature in signatures.items():
            if not path.exists() or _signature(path) != signature:
                raise SyncError("来源记录在打包期间改变，请等待会话结束后重试。")
        if progress:
            progress("package", "打包账号上下文", "completed", f"{len(inputs)} 个文件")
            progress("encrypt", "加密迁移包", "running", None)
        staged = Path(folder) / "export.crsync"
        # The temporary cipher and final package coexist until publication.
        _check_space(staged.parent, 2 * archive.stat().st_size + 4096)
        encrypt(archive, staged, password)
        if staged.stat().st_size > MAX_BYTES:
            raise SyncError("加密后的迁移包超过 32 GiB，无法导入。")
        if expected_version is not None:
            export_version(layout, ref, expected=expected_version)
        # Publish only a completed package, without replacing an existing export.
        try:
            os.link(staged, output)
        except FileExistsError as exc:
            raise SyncError("迁移包文件已存在，请选择新的文件名。") from exc
    return {"id": str(uuid.uuid4()), "operation": "export", "status": "success",
            "completedAt": iso_now(), "packagePath": str(output), "size": output.stat().st_size,
            "source": {"accountId": ref.account_id, "profileId": ref.profile_id, "email": account_email,
                       "accountKey": layout.claude_dir.name + "/" + ref.account_id},
            "targetCountAfter": len(indexes), "context": context}


def open_bundle(encrypted: Path, destination: Path, password: str, progress=None) -> dict[str, Any]:
    if destination.exists() or destination.is_symlink():
        raise SyncError("迁移包导入目录已存在。")
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Account discovery scans imports/*/manifest.json concurrently. Keep the working
    # copy one level deeper until all files, including the manifest, have been checked.
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".crsync-import-") as temp:
        archive = Path(temp) / "archive.tar.gz"
        _check_space(archive.parent, 2 * _signature(encrypted).size)
        decrypt(encrypted, archive, password)
        staged = private_dir(Path(temp) / "payload")
        _extract_archive(archive, staged)
        archive.unlink()
        data = validate_bundle(staged)
        if progress:
            progress("package", "校验账号迁移包", "completed", f"{len(data['files'])} 个文件")
        if destination.exists() or destination.is_symlink():
            raise SyncError("迁移包导入目录已存在。")
        staged.rename(destination)
        return data


def _extract_archive(archive: Path, destination: Path) -> None:
    seen: set[str] = set()
    total = available = 0
    try:
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar:
                if (not member.isfile() or member.name in seen or member.size < 0
                        or len(seen) >= MAX_MEMBERS):
                    raise SyncError("迁移包包含重复文件、非普通文件或文件数量超限。")
                seen.add(member.name)
                if member.name != "manifest.json":
                    valid_payload_path(member.name)
                elif member.size > MAX_MANIFEST_BYTES:
                    raise SyncError("迁移清单过大。")
                total += member.size
                if total > MAX_BYTES:
                    raise SyncError("解包后的数据超过 32 GiB。")
                # Budget groups of small files without a disk usage syscall per entry.
                if len(seen) % 128 == 1 or member.size > available:
                    available = _check_space(destination, member.size)
                available -= member.size
                path = destination / member.name
                path.parent.mkdir(parents=True, exist_ok=True)
                stream = tar.extractfile(member)
                if stream is None:
                    raise SyncError("迁移包文件无法读取。")
                with stream, path.open("xb") as output:
                    shutil.copyfileobj(stream, output, length=1024 ** 2)
                path.chmod(0o600)
    except (tarfile.TarError, gzip.BadGzipFile, zlib.error, EOFError, FileExistsError, NotADirectoryError) as exc:
        raise SyncError("迁移包文件不完整或路径冲突，请重新导出。") from exc


def validate_manifest(data: dict[str, Any]) -> dict[str, dict]:
    """Check the version-1 metadata without reading payload files during previews."""
    try:
        if (type(data["format"]) is not int or data["format"] != 1
                or type(data["indexCount"]) is not int or data["indexCount"] < 1
                or not isinstance(data["files"], list) or len(data["files"]) >= MAX_MEMBERS
                or not isinstance(data["roots"], list) or not data["roots"]
                or not isinstance(data["context"], dict) or not _absolute(data["sourceHome"])
                or type(data.get("includeGlobal", True)) is not bool
                or type(data.get("partialExport", False)) is not bool):
            raise ValueError()
        if (not isinstance(data["createdAt"], str) or not data["createdAt"].strip()
                or any(not valid_component(data[key]) for key in ("accountId", "profileId", "deployment"))):
            raise ValueError()

        keys = set()
        for row in data["roots"]:
            key = row["key"]
            if (not isinstance(key, str) or not key.startswith("-") or key in keys
                    or any(c in key for c in ("/", "\\", "\x00")) or not _absolute(row["cwd"])):
                raise ValueError()
            keys.add(key)

        records = {}
        total = index_count = 0
        for record in data["files"]:
            path = valid_payload_path(record["path"])
            size = record["size"]
            if (str(path) in records or type(size) is not int or size < 0
                    or not re.fullmatch(r"[a-f0-9]{64}", record["sha256"])):
                raise ValueError()
            records[str(path)] = record
            total += size
            if path.parts[0] == "indexes":
                if not 0 < size <= MAX_INDEX_BYTES:
                    raise ValueError()
                index_count += 1
            elif path.parts[0] == "projects" and path.parts[1] not in keys:
                raise ValueError()
            elif path.parts[0] == "global" and not data.get("includeGlobal", True):
                raise ValueError()
        if total > MAX_BYTES or index_count != data["indexCount"]:
            raise ValueError()
        return records
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        raise SyncError("迁移包清单无效，请重新导出。") from exc


def _primary_transcripts(index_dir: Path, data: dict) -> set[str]:
    # Match the local scanner: a direct project transcript takes priority over
    # legacy nested copies. A memory log is never a conversation transcript.
    direct, nested = defaultdict(list), defaultdict(list)
    history = set()
    linked_keys = set()
    for record in data["files"]:
        path = PurePosixPath(record["path"])
        if path.parts[0] == "file-history":
            history.add(path.parts[1])
        elif path.parts[0] == "projects" and _is_transcript(path.relative_to("projects")):
            linked_keys.add(path.parts[1])
            candidates = direct if len(path.parts) == 3 else nested
            candidates[path.stem].append(path)
    if history.difference(direct, nested):
        raise SyncError("迁移包包含未关联的文件历史。")

    roots = {row["key"]: row["cwd"] for row in data["roots"]}
    primary = set()
    for record in data["files"]:
        if not record["path"].startswith("indexes/"):
            continue
        session = read_session_index(index_dir / PurePosixPath(record["path"]).name)
        sid = session.get("cliSessionId")
        if not valid_component(sid) or not _absolute(session.get("cwd")):
            raise SyncError("迁移包包含无效的会话索引。")
        candidates = direct.get(sid) or nested.get(sid, [])
        if len(candidates) != 1:
            raise SyncError("无法为迁移包中的会话找到唯一的对话记录。")
        path = candidates[0]
        key = path.parts[1]
        locations = [cwd for cwd in (session["cwd"], session.get("originCwd")) if _absolute(cwd)]
        session_keys = {project_key(cwd) for cwd in locations}
        linked_keys.update(session_keys)
        if (key not in session_keys and roots[key] not in locations
                and not any(PurePosixPath(roots[key]) in PurePosixPath(cwd).parents for cwd in locations)):
            raise SyncError("迁移包中的会话与项目路径不匹配。")
        primary.add(str(path))
    if not linked_keys.issuperset(roots):
        raise SyncError("迁移包包含未关联的项目目录。")
    return primary


def validate_bundle(root: Path) -> dict[str, Any]:
    try:
        manifest = root / "manifest.json"
        if (root.is_symlink() or manifest.is_symlink() or not manifest.is_file()
                or manifest.stat().st_size > MAX_MANIFEST_BYTES):
            raise ValueError()
        data = json.loads(manifest.read_bytes())
        records = validate_manifest(data)
        if manifest.stat().st_size + sum(row["size"] for row in records.values()) > MAX_BYTES:
            raise ValueError()
        actual = set()
        for path in root.rglob("*"):
            if path.is_symlink():
                raise ValueError()
            if path.is_dir() or path == manifest:
                continue
            relative = path.relative_to(root).as_posix()
            if (relative not in records or not path.is_file()
                    or path.stat().st_size != records[relative]["size"]):
                raise ValueError()
            actual.add(relative)
        if actual != records.keys():
            raise ValueError()

        primary = _primary_transcripts(root / "indexes", data)
        for relative, record in records.items():
            path = root / relative
            if relative in primary:
                check = inspect_transcript(path)
                if check.reason:
                    raise SyncError("迁移包中的会话转录内容无效，请检查来源后重新导出。")
                digest = check.sha256
            else:
                digest = file_sha256(path)
            if digest != record["sha256"]:
                raise ValueError()
        return data
    except (ValueError, KeyError, TypeError, OSError, RecursionError) as exc:
        raise SyncError("迁移包清单或文件校验失败。") from exc


# Recorded conversation fields are user content, even when an entire message
# happens to be an absolute path. Runtime path fields are handled separately.
CONTENT_FIELDS = {
    "message", "messages", "prompt", "title", "summary", "description", "content", "text",
    "input", "output", "tooluseresult", "history", "systemprompt", "body",
}
INDEX_PATH_SUFFIXES = ("path", "paths", "directory", "directories", "root", "cwd", "folder")


class PathMapping:
    def __init__(self, source_home: str, target_home: str, overrides: dict[str, str] | None = None):
        if (not _absolute(source_home) or not _absolute(target_home)
                or (overrides is not None and not isinstance(overrides, dict))):
            raise SyncError("项目映射必须是完整的绝对路径。")
        self.rules = dict(overrides or {})
        self.rules.setdefault(source_home, target_home)
        for source, target in self.rules.items():
            if not _absolute(source) or not _absolute(target) or source.endswith("/") or not target.rstrip("/"):
                raise SyncError("项目映射必须是完整的绝对路径。")
        self._sources = None

    def path(self, value: str) -> str:
        """Match a complete directory prefix, including spaces, without cascading."""
        if not value.startswith("/"):
            return value
        prefix = value
        # A metadata string may start with a slash but contain megabytes of
        # payload. Only directory prefixes within the longest rule can match.
        if len(value) > 1024:
            longest = max(map(len, self.rules))
            if len(value) > longest:
                prefix = value[:longest + 1].rpartition("/")[0]
        while prefix:
            if prefix in self.rules:
                return self.rules[prefix].rstrip("/") + value[len(prefix):]
            prefix = prefix.rpartition("/")[0]
        return value

    def text(self, value: str) -> str:
        if "/" not in value:
            return value
        # Project storage rules are added after the initial project paths are mapped.
        # Compile once per rule set, not once per line of a memory file.
        sources = tuple(self.rules)
        if sources != self._sources:
            names = "|".join(re.escape(a) for a in sorted(sources, key=len, reverse=True))
            self._pattern = re.compile(
                r"(?:(?<![\w/.-])|(?<=file://))(?:" + names + r")(?=/|$|[\s\"'<>,:;)\]}\x60，。；])")
            self._sources = sources
        return self._pattern.sub(lambda match: self.rules[match.group(0)].rstrip("/"), value)

    def value(self, value, *, index=False):
        if isinstance(value, str):
            if index:
                return value
            return self.path(value) if value.startswith("/") else self.text(value)
        if isinstance(value, list):
            return [self.value(item, index=index) for item in value]
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                destination = self.path(key)
                if destination in result:
                    raise SyncError("路径映射会合并不同的记录，请调整项目路径。")
                if key.lower() in CONTENT_FIELDS:
                    result[destination] = item
                else:
                    # In indexes, keep arbitrary user-authored strings verbatim.
                    restricted = index and not key.lower().endswith(INDEX_PATH_SUFFIXES)
                    result[destination] = self.value(item, index=restricted)
            return result
        return value


_JSON_SPACE = re.compile(r"[ \t\r\n]*")
_DECODER = json.JSONDecoder()


def _map_record(raw: bytes, mapping: PathMapping, metadata_only: bool) -> bytes:
    """Patch only the relevant value spans so message bytes and line endings survive."""
    if b"/" not in raw and b"\\u002" not in raw:
        return raw
    try:
        # JSON delimiters are ASCII. A one-byte view lets the decoder return byte
        # offsets without expanding a very large message to four bytes per character.
        # Only keys and values being mapped need their actual UTF-8 text.
        line = raw.decode("latin-1")
        view = memoryview(raw)
        pos = _JSON_SPACE.match(line, 3 if raw.startswith(codecs.BOM_UTF8) else 0).end()
        if not line.startswith("{", pos):
            return raw
        pieces = []
        start = 0
        metadata_keys = set()
        while True:
            key_start = _JSON_SPACE.match(line, pos + 1).end()
            key, key_end = _DECODER.raw_decode(line, key_start)
            pos = _JSON_SPACE.match(line, key_end).end()
            if not isinstance(key, str) or not line.startswith(":", pos):
                return raw
            if metadata_only:
                if not key.isascii():
                    key = json.loads(raw[key_start:key_end])
                destination = mapping.path(key)
                if destination in metadata_keys:
                    raise SyncError("路径映射会合并不同的记录，请调整项目路径。")
                metadata_keys.add(destination)
                if destination != key:
                    pieces.extend((view[start:key_start], json.dumps(destination).encode("ascii")))
                    start = key_end
            value_start = _JSON_SPACE.match(line, pos + 1).end()
            value, pos = _DECODER.raw_decode(line, value_start)
            if key in PATH_FIELDS and isinstance(value, str):
                if not value.isascii():
                    value = json.loads(raw[value_start:pos])
                mapped = mapping.path(value)
            elif metadata_only and key.lower() not in CONTENT_FIELDS:
                value = json.loads(raw[value_start:pos])
                mapped = mapping.value(value)
            else:
                mapped = value
            if mapped is not value and mapped != value:
                pieces.extend((view[start:value_start], json.dumps(mapped, separators=(",", ":")).encode("ascii")))
                start = pos
            del value, mapped
            pos = _JSON_SPACE.match(line, pos).end()
            if line.startswith("}", pos):
                if not pieces or _JSON_SPACE.match(line, pos + 1).end() != len(line):
                    return raw
                if not raw.isascii():
                    # Preserve malformed auxiliary records verbatim.
                    decoder = codecs.getincrementaldecoder("utf-8")()
                    for offset in range(0, len(raw), 256 * 1024):
                        decoder.decode(view[offset:offset + 256 * 1024])
                    decoder.decode(b"", final=True)
                pieces.append(view[start:])
                return b"".join(pieces)
            if not line.startswith(",", pos):
                return raw
    except (ValueError, RecursionError):
        # Auxiliary JSONL files may also contain plain text records.
        return raw


def _map_lines(source: Path, target: Path, mapping: PathMapping, metadata_only: bool) -> None:
    with source.open("rb") as reader, target.open("wb") as writer:
        for line in iter(lambda: reader.readline(MAX_TRANSCRIPT_LINE_BYTES + 1), b""):
            if len(line) > MAX_TRANSCRIPT_LINE_BYTES:
                # Primary records were checked at import. An oversized auxiliary
                # line may be an opaque artifact; copy its remainder in chunks.
                writer.write(line)
                while line and not line.endswith(b"\n"):
                    line = reader.readline(1024 ** 2)
                    writer.write(line)
            elif source.suffix == ".md":
                if b"\x00" in line:
                    raise UnicodeError
                writer.write(mapping.text(line.decode("utf-8")).encode("utf-8"))
            else:
                mapped = _map_record(line, mapping, metadata_only)
                if len(mapped) > MAX_TRANSCRIPT_LINE_BYTES:
                    raise SyncError("路径映射后的单条记录超过 32 MiB，请缩短目标路径。")
                writer.write(mapped)


def materialize_file(source: Path, target: Path, mapping: PathMapping, *, index: bool = False,
                     metadata_only: bool = False) -> None:
    size = _signature(source).size
    if target.is_symlink() or (target.exists() and target.samefile(source)):
        raise SyncError("迁移文件的目标位置无效。")
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.suffix in {".jsonl", ".md"}:
        try:
            _map_lines(source, target, mapping, metadata_only)
        except UnicodeError:
            # Some attachments have text extensions yet contain binary bytes.
            shutil.copyfile(source, target)
    elif source.suffix == ".json" and (index or size <= MAX_INDEX_BYTES):
        if size > MAX_INDEX_BYTES:
            raise SyncError("单个会话索引超过 32 MiB，无法导入。")
        try:
            data = json.loads(source.read_text(encoding="utf-8-sig"))
            if index:
                if not isinstance(data, dict) or not data:
                    raise ValueError()
                for key in ("bridgeSessionIds", "remoteMcpServersConfig"):
                    if key in data:
                        data[key] = []
            mapped = mapping.value(data, index=index)
        except (ValueError, RecursionError) as exc:
            if index:
                raise SyncError("迁移包包含无效的会话索引。") from exc
            shutil.copyfile(source, target)
        else:
            if not index and mapped == data:
                shutil.copyfile(source, target)
            else:
                payload = (json.dumps(mapped, ensure_ascii=True, indent=2) + "\n").encode("utf-8")
                if index and len(payload) > MAX_INDEX_BYTES:
                    raise SyncError("路径映射后的会话索引超过 32 MiB。")
                target.write_bytes(payload)
    else:
        shutil.copyfile(source, target)
    shutil.copystat(source, target)

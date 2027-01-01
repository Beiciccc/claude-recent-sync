"""Explicit cleanup of this app's local migration copies, never live Claude data."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .bundles import MAGIC, MAX_BYTES, MAX_MANIFEST_BYTES, MAX_MEMBERS, valid_payload_path
from .cli import SyncError
from .identities import valid_email

# Directories and suffixes come from the server, never from a client-supplied path.
_BUCKETS = {"import": ("imports", ""), "export": ("exports", ".crsync"), "upload": ("uploads", ".crsync")}
_ITEM_ID = re.compile(r"(import|export|upload):([0-9a-f]{32})")
_INVALID = (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError, SyncError)


def _check(condition: bool) -> None:
    if not condition:
        raise ValueError("Unrecognized package entry")


@contextmanager
def _directory(name, parent=None):
    # Keep every operation relative to an opened directory. A symlink anywhere
    # under the state directory must never redirect a scan or a removal.
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        if parent is not None:
            _check(os.fstat(fd).st_dev == os.fstat(parent).st_dev)
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _bucket(state, kind):
    # Default macOS volumes may match names ignoring case. Only use the
    # literal names we would show in the inventory, even on those volumes.
    dirname, _ = _BUCKETS[kind]
    if dirname not in os.listdir(state):
        raise FileNotFoundError()
    with _directory(dirname, state) as bucket:
        yield bucket


def _regular_file(folder, name):
    info = os.stat(name, dir_fd=folder, follow_symlinks=False)
    _check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_dev == os.fstat(folder).st_dev)
    return info


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def _read(folder, name, info):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    with os.fdopen(fd, "rb") as stream:
        _check(_stamp(info) == _stamp(os.fstat(fd)))
        yield stream
        _check(_stamp(info) == _stamp(os.fstat(fd)))


def _manifest(folder):
    info = _regular_file(folder, "manifest.json")
    _check(0 < info.st_size <= MAX_MANIFEST_BYTES)
    with _read(folder, "manifest.json", info) as stream:
        data = json.loads(stream.read(info.st_size + 1))
    _check(isinstance(data, dict) and type(data["format"]) is int and data["format"] == 1)
    _check(isinstance(data["files"], list) and 0 < len(data["files"]) < MAX_MEMBERS)
    _check(type(data["indexCount"]) is int)
    _check(all(isinstance(data[field], str) and data[field] for field in ("accountId", "profileId", "deployment")))

    # Build an exact tree from the manifest. Never recursively delete a folder
    # just because it happens to have a UUID-shaped name.
    tree: dict[str, Any] = {}
    count = 0
    size = info.st_size
    for row in data["files"]:
        _check(isinstance(row, dict) and isinstance(row["path"], str))
        path = valid_payload_path(row["path"])
        _check(type(row["size"]) is int and row["size"] >= 0)
        _check(isinstance(row["sha256"], str) and re.fullmatch("[a-f0-9]{64}", row["sha256"]) is not None)
        folder_node = tree
        for part in path.parts[:-1]:
            folder_node = folder_node.setdefault(part, {})
            _check(isinstance(folder_node, dict))
        _check(path.name not in folder_node)
        folder_node[path.name] = (row["size"], row["sha256"])
        count += path.parts[0] == "indexes"
        size += row["size"]
        _check(size <= MAX_BYTES)
    _check(0 < count == data["indexCount"])
    tree["manifest.json"] = (info.st_size, None)
    return data, info, tree, size


def _inspect_tree(folder, tree, *, verify):
    """Check every name and file type; hash contents only on explicit removal."""
    _check(set(os.listdir(folder)) == tree.keys())
    checked = {}
    for name, entry in tree.items():
        if isinstance(entry, dict):
            with _directory(name, folder) as child:
                info = os.fstat(child)
                children = _inspect_tree(child, entry, verify=verify)
        else:
            size, digest = entry
            info = _regular_file(folder, name)
            _check(info.st_size == size)
            children = None
            if verify and digest is not None:
                sha = hashlib.sha256()
                with _read(folder, name, info) as stream:
                    for block in iter(lambda: stream.read(1024 ** 2), b""):
                        sha.update(block)
                _check(sha.hexdigest() == digest)
        if verify:
            checked[name] = (info, children)
    return checked


def _remove_empty_dir(parent, name, before):
    current = os.stat(name, dir_fd=parent, follow_symlinks=False)
    _check(os.path.samestat(before, current))
    os.rmdir(name, dir_fd=parent)


def _remove_tree(folder, checked):
    for name, (before, children) in checked.items():
        if children is None:
            _check(_stamp(_regular_file(folder, name)) == _stamp(before))
            os.unlink(name, dir_fd=folder)
        else:
            with _directory(name, folder) as child:
                _check(_stamp(os.fstat(child)) == _stamp(before))
                _remove_tree(child, children)
            _remove_empty_dir(folder, name, before)


def _item(bucket, kind, token, *, remove=False):
    name = token + _BUCKETS[kind][1]
    if remove and name not in os.listdir(bucket):
        raise FileNotFoundError()
    item = {"id": f"{kind}:{token}", "kind": kind}
    if kind == "import":
        with _directory(name, bucket) as folder:
            info = os.fstat(folder)
            data, manifest, tree, size = _manifest(folder)
            checked = _inspect_tree(folder, tree, verify=remove)
            item.update(size=size, sessionCount=data["indexCount"], accountKey="package:" + token)
            email = valid_email(data.get("accountEmail"))
            if email and email.isprintable():
                item["email"] = email
            if remove:
                _check(_stamp(checked["manifest.json"][0]) == _stamp(manifest))
                _check(_stamp(os.fstat(folder)) == _stamp(info))
                _remove_tree(folder, checked)
        if remove:
            _remove_empty_dir(bucket, name, info)
    else:
        # An upload may have failed to open precisely because its contents are
        # invalid. It still belongs to the app's private upload staging area.
        info = _regular_file(bucket, name)
        if kind == "export":
            with _read(bucket, name, info) as stream:
                _check(stream.read(len(MAGIC)) == MAGIC)
        item["size"] = info.st_size
        if remove:
            _check(_stamp(_regular_file(bucket, name)) == _stamp(info))
            os.unlink(name, dir_fd=bucket)
    if not remove:
        item["modifiedAt"] = datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat()
    return item


def _bucket_items(state, kind):
    suffix = _BUCKETS[kind][1]
    with _bucket(state, kind) as bucket:
        for name in os.listdir(bucket):
            token = name.removesuffix(suffix)
            if name != token + suffix or not re.fullmatch("[0-9a-f]{32}", token):
                continue
            try:
                yield _item(bucket, kind, token)
            except _INVALID:
                # Ignore an unrecognized copy or one being replaced.
                continue


def package_inventory(state_dir: Path) -> dict[str, Any]:
    """List recognized copies newest first without creating or changing files."""
    items = []
    try:
        with _directory(state_dir) as state:
            for kind in _BUCKETS:
                try:
                    items.extend(_bucket_items(state, kind))
                except (FileNotFoundError, NotADirectoryError, ValueError):
                    continue
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError as exc:
        raise SyncError("无法读取本机迁移包目录，请检查访问权限。") from exc
    items.sort(key=lambda row: (row["modifiedAt"], row["id"]), reverse=True)
    return {"items": items, "totalBytes": sum(row["size"] for row in items)}


def remove_package(state_dir: Path, item_id: str) -> dict[str, Any]:
    """Remove one app-owned copy. The caller must serialize this with active jobs."""
    match = _ITEM_ID.fullmatch(item_id) if isinstance(item_id, str) else None
    if not match:
        raise SyncError("迁移包标识无效。")
    kind, token = match.groups()
    try:
        with _directory(state_dir) as state, _bucket(state, kind) as bucket:
            item = _item(bucket, kind, token, remove=True)
    except FileNotFoundError as exc:
        raise SyncError("本机迁移包已不存在，请刷新列表。") from exc
    except _INVALID as exc:
        raise SyncError("无法安全移除此副本，请检查内容和访问权限后重试。") from exc
    result = {"removed": True, "id": item_id, "kind": kind, "size": item["size"]}
    if kind == "import":
        result["accountKey"] = item["accountKey"]
    return result

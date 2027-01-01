"""A single file inventory for the migration preview and the verified write."""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from .accounts import project_key
from .bundles import PathMapping, materialize_file, regular_files
from .cli import SyncError, file_sha256, file_stamp
from .migration_writes import checked_destination
from .shared_files import check_paths, references, transcript_id


def file_plan(rows: list[dict]) -> dict:
    counts = dict.fromkeys(("added", "updated", "deleted", "unchanged", "shared"), 0)
    for row in rows:
        counts[row["kind"]] += 1
    return {"files": sorted(rows, key=lambda row: row["path"]), "counts": counts,
            "changed": sum(counts[kind] for kind in ("added", "updated", "deleted"))}


def plan_signature(context: str, *plans: dict) -> str:
    digest = hashlib.sha256(context.encode())
    for plan in plans:
        digest.update(json.dumps(plan.get("sharedWorkspaces", []), sort_keys=True).encode())
        for row in plan["files"]:
            digest.update(json.dumps(row, sort_keys=True, separators=(",", ":")).encode())
            digest.update(b"\0")
    return digest.hexdigest()


def _destination(rel: Path, keys: dict[str, str], include_global: bool):
    if rel.parts[0] == "indexes":
        return None
    if rel.parts[0] == "global":
        return (Path(*rel.parts[1:]), "global") if include_global else None
    if rel.parts[0] == "file-history":
        return rel, "history"
    path = Path("projects", keys[rel.parts[1]], *rel.parts[2:])
    if rel.parts[2] == "memory":
        return path, "memory"
    if rel.suffix == ".jsonl" and "tool-results" not in rel.parts[2:-1]:
        return path, "transcript"
    return path, "artifact"


def check_transcript_paths(layout, data, paths):
    keys = {row["key"]: project_key(row["target"]) for row in paths}
    destinations = (_destination(Path(record["path"]), keys, False) for record in data["files"])
    check_paths(layout, (record[0].as_posix() for record in destinations
                         if record is not None and record[1] == "transcript"))


def shared_overwrites(layout, target, plan):
    """Bind other workspaces to the preview and identify potentially shorter replacements."""
    updates = [row for row in plan["files"] if row["category"] == "transcript" and row["kind"] == "updated"]
    ids = {transcript_id(row["path"]) for row in updates}
    owners = references(layout, ids, exclude=target)
    workspaces = set()
    shared = 0
    shorter = 0
    for row in updates:
        refs = {owner.workspace for owner in owners.get(transcript_id(row["path"]), ())}
        workspaces.update(refs)
        if refs:
            row["sharedBy"] = len(refs)
            shared += 1
        if row["size"] < row["currentSize"]:
            shorter += 1
    plan.update(sharedUpdates=shared, shorterUpdates=shorter,
                sharedWorkspaces=[{"accountKey": key, "profileId": profile}
                                  for key, profile in sorted(workspaces)])


def _normalized(value: str) -> str:
    return unicodedata.normalize("NFD", value).casefold()


@dataclass
class Inventory:
    memory: dict
    payload: dict
    mutations: list[dict]


def inspect_files(*, home: Path, root: Path, data: dict, paths: list[dict], mapping: PathMapping,
                  include_global: bool, work: Path, stage: Path | None = None, progress=None) -> Inventory:
    """Compare only mapped destinations. Keep staged bytes only when preparing an actual write.

    For a new file, the preview reports source size; its bytes are authorized by
    the verified manifest and the exact mapping. No need to transcode gigabytes
    just to display a file that isn't on this Mac yet.
    """
    keys = {row["key"]: project_key(row["target"]) for row in paths}
    seen: set[str] = set()
    memory, payload, mutations = [], [], []
    with tempfile.TemporaryDirectory(dir=work, prefix=".compare-") as tmp:
        for number, record in enumerate(data["files"]):
            rel = Path(record["path"])
            resolved = _destination(rel, keys, include_global)
            if resolved is None:
                continue
            dst, category = resolved
            name = dst.as_posix()
            canonical = _normalized(name)
            if canonical in seen:
                raise SyncError("多个来源文件将写入同一位置，请检查路径映射。")
            seen.add(canonical)
            path = checked_destination(home, name)
            source = checked_destination(root, record["path"])
            try:
                version = file_stamp(source.lstat())
            except OSError as exc:
                raise SyncError("迁移包中缺少文件，请重新导入。") from exc
            if source.stat().st_size != record["size"]:
                raise SyncError("迁移包内容已改变，请重新导入。")
            current = file_sha256(path) if path.exists() else None
            mapped = category not in {"history", "artifact"} and rel.suffix in {".md", ".jsonl", ".json"}
            size, incoming = record["size"], record["sha256"]
            staged = stage / dst if stage is not None else Path(tmp) / "sample"
            if mapped and (stage is not None or current is not None):
                materialize_file(source, staged, mapping,
                                 metadata_only=rel.parts[:3] == ("global", "codex-context", "index"))
                incoming = file_sha256(staged)
                if current is not None:
                    size = staged.stat().st_size
            kind = "added" if current is None else "unchanged" if current == incoming else "updated"
            if stage is not None and kind != "unchanged":
                if not mapped:
                    staged.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, staged)
                mutations.append({"relative": name, "beforeSha256": current, "sha256": incoming})
            elif mapped:
                staged.unlink(missing_ok=True)
            if file_stamp(source.lstat()) != version:
                raise SyncError("迁移包在比较期间改变，请重新导入。")
            rows = memory if category in {"memory", "global"} else payload
            rows.append({"path": name, "kind": kind, "category": category, "size": size,
                         "currentSha256": current, "currentSize": path.stat().st_size if current else None})
            if progress and number % 100 == 0:
                progress(number + 1, len(data["files"]))

    # Only top-level project memory is mirrored. Files not listed in this
    # preview, including Finder metadata, cannot become deletion candidates.
    for key in keys.values():
        directory = home / "projects" / key / "memory"
        checked_destination(home, f"projects/{key}/memory/.inventory")
        for path in regular_files(directory, mirror=directory):
            name = path.relative_to(home).as_posix()
            if _normalized(name) in seen:
                continue
            current = file_sha256(checked_destination(home, name))
            memory.append({"path": name, "kind": "deleted", "category": "memory",
                           "size": path.stat().st_size, "currentSha256": current})
            mutations.append({"relative": name, "beforeSha256": current, "sha256": None})
    return Inventory(file_plan(memory), file_plan(payload), mutations)

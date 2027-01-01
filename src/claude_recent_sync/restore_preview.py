"""Compare a verified snapshot with its actual destination before restoring it."""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .cli import ClaudeLayout, ProfileRef, SyncError, doctor_profile, file_sha256, file_stamp, index_hashes, profile_links
from .shared_files import projected_health, protect_deletions, references, related_ids


def _signature(directory: Path, manifest: dict, target: ProfileRef, incoming: dict,
               before: dict, context: list[dict], layout: ClaudeLayout) -> str:
    # The old index-only format has no manifest checksums. Include the actual
    # incoming bytes in both formats, as well as the destination's current bytes.
    source = ProfileRef("backup", directory.name, directory / "target-before-sync", None)
    links = [(link.index.name, link.identifier, str(link.transcript),
              file_stamp(link.transcript.lstat()) if link.transcript else None)
             for link in profile_links(layout, source)]
    ids = {sid for row in context for sid in related_ids(row["relative"])}
    owners = {sid: sorted((ref.workspace, ref.index, ref.digest) for ref in refs)
              for sid, refs in references(layout, ids).items()}
    values = [str(directory), manifest, file_sha256(directory / "manifest.json"), links, owners,
              target.account_id, target.profile_id, str(target.session_dir.resolve()),
              incoming, before, context]
    return hashlib.sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class RestoreReview:
    backup_id: str
    signature: str
    expires_at: float

    def verify(self, directory: Path, manifest: dict, target: ProfileRef, incoming: dict,
               before: dict, context: list[dict], *, layout: ClaudeLayout) -> None:
        # Called *inside* the worker with the exact inventory passed on to the
        # transaction. A fresh scan must not silently replace what was reviewed.
        if self.signature != _signature(directory, manifest, target, incoming, before, context, layout):
            raise SyncError("备份、目标工作区或共享文件在预览后已改变，请重新核对恢复差异。")


class RestorePreviews:
    """One-shot restore decisions. Cache only bounded, short-lived fingerprints."""

    MAX_PLANS = 32
    MAX_SESSIONS = 30
    LIFETIME = 15 * 60

    def __init__(self, layout: ClaudeLayout) -> None:
        self.layout = layout
        self._plans: dict[str, RestoreReview] = {}
        self._lock = threading.Lock()

    def _store(self, backup_id: str, signature: str) -> str:
        with self._lock:
            while len(self._plans) >= self.MAX_PLANS:
                self._plans.pop(next(iter(self._plans)))
            token = secrets.token_urlsafe(24)
            self._plans[token] = RestoreReview(backup_id, signature, time.monotonic() + self.LIFETIME)
            return token

    def consume(self, backup_id: str, token: str | None) -> RestoreReview:
        if not isinstance(token, str) or not token.strip():
            raise SyncError("请刷新页面，先核对恢复差异，再确认恢复。")
        with self._lock:
            review = self._plans.pop(token, None)
        if review is None or review.backup_id != backup_id or time.monotonic() >= review.expires_at:
            raise SyncError("恢复预览已过期、已使用或与备份不匹配，请重新核对。")
        return review

    def preview(self, backup_id: str) -> dict:
        from .workflow import backup_gaps, backup_target, detailed_plan, resolve_backup, validate_backup_indexes

        directory, manifest = resolve_backup(self.layout, backup_id)
        layout, target = backup_target(self.layout, manifest)
        source = ProfileRef("backup", backup_id, directory / "target-before-sync", None)
        incoming = validate_backup_indexes(directory, manifest)
        before = index_hashes(target.session_dir)
        context = []
        gaps = {}
        shared = dict.fromkeys(("added", "updated", "deleted", "unchanged"), 0)
        if manifest.get("kind") == "account-import":
            # A migration can itself restore a missing transcript. Inspect the
            # saved files, not whether all transcripts exist in the live home.
            from .migration_writes import restore_context

            context = restore_context(directory, layout, manifest)
            protect_deletions(layout, target, context)
            health = projected_health(layout, source, context, directory / "context-before")
            gaps = backup_gaps(health, incoming, before)
            for row in context:
                if row["beforeSha256"] is None:
                    shared["added"] += 1
                elif row["sha256"] is None:
                    shared["deleted"] += 1
                else:
                    shared["updated"] += 1
            shared["unchanged"] = len(manifest["mutations"]) - len(context)
        else:
            gaps = backup_gaps(doctor_profile(layout, source), incoming, before)

        plan = detailed_plan(source, target)
        if incoming != index_hashes(source.session_dir) or before != index_hashes(target.session_dir):
            raise SyncError("比较过程中会话已改变，请重新核对恢复差异。")
        changed = [row for row in plan["sessions"] if row["kind"] != "unchanged"]
        # Keep removals and newer local work visible even when many indexes
        # would be added. Within each group keep the plan's most recent first.
        changed.sort(key=lambda row: (row["kind"] != "deleted", not row["targetAhead"],
                                      not row["branchChanged"], row["kind"] == "added"))
        sessions = [
            {"indexName": row["indexName"], "kind": row["kind"],
             "title": (row["source"] or row["target"] or {}).get("title"),
             "currentTitle": (row["target"] or {}).get("title"),
             "branchChanged": row["branchChanged"], "targetAhead": row["targetAhead"]}
            for row in changed[:self.MAX_SESSIONS]
        ]
        token = None
        if changed or context:
            token = self._store(backup_id, _signature(directory, manifest, target, incoming, before, context, layout))
        deployment = layout.claude_dir.name
        return {
            "backupId": backup_id, "restorePlanId": token, "retainedMissing": sorted(gaps),
            "createdAt": manifest.get("createdAt") if isinstance(manifest.get("createdAt"), str) else None,
            "kind": manifest.get("kind") or "index-mirror",
            "integrity": "checksummed" if "indexHashes" in manifest else "legacy",
            "target": {"accountKey": f"{deployment}/{target.account_id}", "deployment": deployment,
                       "accountId": target.account_id, "profileId": target.profile_id},
            "targetCountBefore": len(before), "targetCountAfter": len(incoming), "counts": plan["counts"],
            "contextCounts": shared, "contextFileCount": len(context), "changed": token is not None,
            "files": sorted(
                [{"path": row["relative"],
                  "kind": "deleted" if row["sha256"] is None else "added" if row["beforeSha256"] is None else "updated"}
                 for row in context], key=lambda row: (row["kind"] != "deleted", row["path"]),
            )[:self.MAX_SESSIONS],
            "sessions": sessions, "omittedSessions": len(changed) - len(sessions),
        }

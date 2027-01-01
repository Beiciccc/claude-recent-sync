"""Plan and verify non-destructive Desktop Code account switches."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .accounts import account_context
from .cli import (
    ClaudeLayout, ProfileRef, SyncError, doctor_profile, index_hashes, index_metadata,
    inspect_transcript, mirror_sessions, read_session_index, valid_component,
)
from .workflow import (
    detailed_plan, health_error, iso_now, require_idle_branches, stale_resume_ids,
    target_ahead, unchanged_gaps, unresolved,
)


def prior_ids(path: Path) -> set[str]:
    """Only an explicit local continuation list establishes ancestry, never a title or fork."""
    values = read_session_index(path).get("priorCliSessionIds")
    if not isinstance(values, list):
        return set()
    return {value for value in values if valid_component(value)}


def same_project(left: dict, right: dict) -> bool:
    return all(left.get(field) == right.get(field) for field in ("cwd", "originCwd"))


@dataclass
class SwitchScope:
    # Names and IDs live for the duration of the operation only. History gets counts.
    accepted: dict[str, str] = field(default_factory=dict)
    protected: dict[str, str] = field(default_factory=dict)
    previous: set[str] = field(default_factory=set)
    conflicts: set[str] = field(default_factory=set)
    missing: dict[str, str] = field(default_factory=dict)
    retained_gaps: dict[str, str] = field(default_factory=dict)
    changed: set[str] = field(default_factory=set)

    @property
    def covered(self):
        return self.accepted | self.protected


def choose_scope(source, target, plan, source_health, target_health):
    scope = SwitchScope(missing=unresolved(source_health), retained_gaps=unresolved(target_health))
    for row in plan["sessions"]:
        name = row["indexName"]
        left, right = row["source"], row["target"]
        if not left or name in scope.missing:
            continue
        sid = left["cliSessionId"]
        if name in scope.retained_gaps:
            # An unavailable target cannot safely be replaced or subsequently restored.
            scope.conflicts.add(name)
            continue
        if right and row["branchChanged"]:
            tid = right["cliSessionId"]
            source_continues = tid in prior_ids(source.session_dir / name)
            target_continues = sid in prior_ids(target.session_dir / name)
            if same_project(left, right) and target_continues and not source_continues and not target_ahead(right, left):
                scope.protected[name] = sid
                scope.previous.add(name)
                continue
            if not (source_continues and not target_continues and not row["targetAhead"] and same_project(left, right)):
                scope.conflicts.add(name)
                continue
        elif right and row["targetAhead"]:
            if same_project(left, right):
                scope.protected[name] = sid
            else:
                scope.conflicts.add(name)
            continue
        scope.accepted[name] = sid
        if row["kind"] != "unchanged":
            scope.changed.add(name)
    if not scope.covered:
        if scope.conflicts:
            raise SyncError("会话分支不同或目标已有更新进度，无法确认接续关系，请手动核对。")
        raise SyncError("来源工作区没有可接续的转录。所有入口均已保留，请手动核对。")
    return scope


def verify_coverage(layout, source, target, scope, original_primary, original_prior, original_roots):
    """Check reachable branches after the write, including newer target continuations."""
    available = layout.build_transcript_index(requested=original_primary | original_prior)
    if not original_primary.issubset(available):
        raise SyncError("换号期间来源转录已变化，请刷新检查。")
    for name, sid in scope.covered.items():
        path = target.session_dir / name
        landing = index_metadata(path)
        origin = index_metadata(source.session_dir / name)
        if not same_project(origin, landing):
            raise SyncError("目标项目目录已变化，请核对工作区。")
        if landing.get("cliSessionId") != sid and sid not in prior_ids(path):
            raise SyncError("目标没有接续原来的对话分支，请手动核对。")
        if inspect_transcript(available[sid], deep=False).reason:
            raise SyncError("换号期间关联转录无法读取，请稍后重新检查。")
    context = account_context(layout, target)
    if not original_roots.issubset(context.pop("projectRoots")):
        raise SyncError("目标工作区缺少原会话的共享项目记忆目录。")
    missing_prior = sum(sid not in available or bool(inspect_transcript(available[sid], deep=False).reason)
                        for sid in original_prior)
    context.update({"sourceCovered": len(scope.covered), "sourceUnavailable": len(scope.missing),
                    "keptNewer": len(scope.protected), "continuedBranches": len(scope.previous),
                    "manualReview": len(scope.conflicts), "priorCount": len(original_prior),
                    "priorUnavailable": missing_prior, "retainedMissing": len(scope.retained_gaps)})
    return context


def automatic_merge(layout: ClaudeLayout, source: ProfileRef, target: ProfileRef, *,
                    expected_source, expected_target, emit, settle_delay, guard):
    """Merge the safe subset, keeping every unselected target byte-for-byte intact."""
    started = iso_now()
    emit("scan", "核对换号工作区", "running")
    incoming = source.index_hashes()
    before = index_hashes(target.session_dir)
    if ((expected_source is not None and incoming != expected_source)
            or (expected_target is not None and before != expected_target)):
        raise SyncError("来源或目标工作区在换号期间已改变。")
    left, right = doctor_profile(layout, source), doctor_profile(layout, target)
    for name, health in (("来源", left), ("目标", right)):
        if health["invalidIndexes"] or health["invalidTranscripts"]:
            raise SyncError(health_error(name, health))
    if not incoming:
        raise SyncError("来源工作区没有会话，已停止自动同步。")
    plan = detailed_plan(source, target, delete=False)
    scope = choose_scope(source, target, plan, left, right)
    covered = source.select_indexes(list(scope.covered))
    primary = set(scope.covered.values())
    prior = {sid for path in covered.index_paths() for sid in prior_ids(path)} - primary
    roots = set(account_context(layout, covered)["projectRoots"])
    emit("scan", "核对换号工作区", "completed",
         f"共 {len(incoming)} 个入口，保留 {len(scope.protected)} 个较新目标，待核对 {len(scope.conflicts)} 个")
    emit("conflicts", "检查运行中的会话分支", "running")
    selected = source.select_indexes(list(scope.accepted)) if scope.accepted else None
    selected_plan = detailed_plan(selected, target, delete=False) if selected else None
    stale = stale_resume_ids(selected_plan) if selected_plan else set()

    def ready():
        if guard:
            guard()
        if source.index_hashes() != incoming:
            raise SyncError("来源在换号期间已改变，已停止写入。")
        require_idle_branches(target, stale)

    def verify():
        health = doctor_profile(layout, target)
        if not unchanged_gaps(health, scope.retained_gaps, index_hashes(target.session_dir), before):
            raise SyncError(health_error("目标", health))
        return health, verify_coverage(layout, source, target, scope, primary, prior, roots)

    def verify_written():
        if guard:
            guard()
        emit("validate", "核对会话与记忆", "running")
        verify()
        emit("validate", "核对会话与记忆", "completed", "已检查接续分支及共享项目目录")

    ready()
    emit("conflicts", "检查运行中的会话分支", "completed")
    emit("mirror", "备份并合并会话入口", "running")
    backup = None
    if scope.changed:
        result = mirror_sessions(
            layout, selected, target, dry_run=False, delete=False, allow_empty_source=False,
            expected_source={key: incoming[key] for key in scope.accepted}, expected_target=before,
            before_commit=ready, verify_target=verify_written,
        )
        backup = result["backup"]
    else:
        if index_hashes(target.session_dir) != before:
            raise SyncError("目标在换号期间已改变，请重新核对。")
        verify_written()
    emit("mirror", "备份并合并会话入口", "completed", f"写入 {len(scope.changed)} 个入口")
    emit("settle", "只读复查接续状态", "running", f"{settle_delay:g} 秒后重新检查")
    if settle_delay > 0:
        time.sleep(settle_delay)
    health, context = verify()
    after = index_hashes(target.session_dir)
    warnings = []
    if scope.missing:
        warnings.append(f"来源有 {len(scope.missing)} 个入口无法定位转录，未复制这些入口。")
    if scope.retained_gaps:
        warnings.append(f"目标有 {len(scope.retained_gaps)} 个原有失联入口，已原样保留。")
    if scope.conflicts:
        warnings.append(f"{len(scope.conflicts)} 个入口的分支接续关系不明确，已保留目标，请手动核对。")
    if context["priorUnavailable"]:
        warnings.append(f"{context['priorUnavailable']} 份旧分支转录暂时不可用。")
    if source.index_hashes() != incoming:
        warnings.append("来源在写入后发生了变化，请重新比较。")
    if any(after.get(name) != incoming[name] for name in scope.accepted):
        warnings.append("目标已继续活动或刷新元数据，未重复写入。")
    emit("settle", "只读复查接续状态", "completed",
         f"已接续 {len(scope.covered)}/{len(incoming)} 个入口，关联 {context['memoryFileCount']} 个项目记忆文件")
    counts = dict(plan["counts"])
    counts.update(
        added=sum(name not in before for name in scope.changed),
        updated=sum(name in before for name in scope.changed),
        branchChanged=sum(row["indexName"] in scope.changed and row["branchChanged"] for row in plan["sessions"]),
        retained=len(before.keys() - scope.accepted.keys()),
        unchanged=len(scope.accepted) - len(scope.changed),
        skipped=len(scope.missing) + len(scope.conflicts),
    )
    return {"id": str(uuid.uuid4()), "operation": "sync", "mode": "merge", "startedAt": started,
            "completedAt": iso_now(), "status": "warning" if warnings else "success",
            "warning": "".join(warnings) or None, "sourceCount": len(incoming),
            "targetCountBefore": len(before), "targetCountAfter": len(after), "backup": backup,
            "source": {"accountId": source.account_id, "profileId": source.profile_id, "label": source.label},
            "target": {"accountId": target.account_id, "profileId": target.profile_id, "label": target.label},
            "counts": counts, "sourceHealth": left, "targetHealth": health, "context": context,
            "exactSame": incoming == after, "semanticSame": len(incoming) == len(scope.covered),
            "stoppedBackends": [], "retryAttempts": []}

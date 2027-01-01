"""Plan and verify non-destructive Desktop Code account switches."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import workflow
from .accounts import account_context, memory_hash
from .bundles import regular_files
from .cli import (
    ClaudeLayout,
    ProfileRef,
    SyncError,
    index_hashes,
    index_metadata,
    mirror_sessions,
    read_session_index,
    valid_component,
)
from .switch_transcripts import (
    check_transcripts,
    switch_health,
    unreadable_count,
    watch_transcripts,
)
from .workflow import (
    detailed_plan,
    health_error,
    iso_now,
    require_idle_branches,
    session_view,
    target_ahead,
    unchanged_gaps,
    unresolved,
)


def branch_chain(path: Path, sid: str) -> frozenset[str] | None:
    """Include the head. Neither titles nor fork references prove continuity."""
    data = read_session_index(path)
    if not valid_component(sid) or data.get("cliSessionId") != sid:
        return None
    prior = data.get("priorCliSessionIds")
    if prior is None:
        return frozenset({sid})
    if not isinstance(prior, list) or any(not valid_component(value) or value == sid for value in prior):
        return None
    return frozenset([sid, *prior])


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
    chains: dict[str, frozenset[str]] = field(default_factory=dict)
    landings: dict[str, dict] = field(default_factory=dict)
    write_targets: set[str] = field(default_factory=set)

    @property
    def prior(self):
        return {sid for name, chain in self.chains.items() for sid in chain
                if sid != self.landings[name]["cliSessionId"]}

    @property
    def covered(self):
        return self.accepted | self.protected


def _landing(row, left_chain, right_chain):
    """Choose a whole index only when it preserves both recorded histories."""
    left, right = row["source"], row["target"]
    if not left_chain:
        return None
    if not right:
        return left
    if not right_chain or not same_project(left, right):
        return None
    # A cycle is not an ordering. The newer branch must explicitly contain
    # every known older ID, even when the two indexes now share a head.
    if (row["branchChanged"] and left["cliSessionId"] in right_chain
            and right["cliSessionId"] in left_chain):
        return None
    if not row["targetAhead"] and right_chain <= left_chain:
        return left
    if left_chain <= right_chain and (
        (not row["branchChanged"] and row["targetAhead"]) or not target_ahead(right, left)
    ):
        return right
    return None


def choose_scope(source, target, plan, source_health, target_health):
    scope = SwitchScope(missing=unresolved(source_health), retained_gaps=unresolved(target_health))
    updated = {row["target"]["cliSessionId"] for row in plan["sessions"] if row["kind"] == "updated"}
    busy = {proc.get("resumeId") for proc in workflow.target_backend_processes(target, updated)}
    for row in plan["sessions"]:
        name = row["indexName"]
        left, right = row["source"], row["target"]
        if not left or name in scope.missing:
            continue
        sid = left["cliSessionId"]
        left_chain = branch_chain(source.session_dir / name, sid)
        right_chain = branch_chain(target.session_dir / name, right["cliSessionId"]) if right else None
        preferred = _landing(row, left_chain, right_chain)
        if (name in scope.retained_gaps or preferred is None or
                (preferred is left and row["kind"] == "updated" and right["cliSessionId"] in busy)):
            scope.conflicts.add(name)
            continue
        scope.landings[name] = preferred
        scope.chains[name] = left_chain if preferred is left else right_chain
        if preferred is right:
            scope.protected[name] = sid
            if row["branchChanged"]:
                scope.previous.add(name)
            continue
        scope.accepted[name] = sid
        if row["kind"] != "unchanged":
            scope.changed.add(name)
            if right:
                scope.write_targets.add(right["cliSessionId"])
    if not scope.covered:
        if scope.conflicts:
            raise SyncError("现有项目、分支或运行状态不支持安全更新，请手动核对。")
        raise SyncError("来源工作区没有可接续的转录。所有入口均已保留，请手动核对。")
    return scope


def memory_versions(layout, roots):
    """Fingerprint only the shared files in scope. Do not save names or contents in history."""
    versions = {path: memory_hash(path) for root in roots for path in regular_files(Path(root) / "memory")}
    global_file = layout.projects_dir.parent / "CLAUDE.md"
    if global_file.is_file() and not global_file.is_symlink():
        versions[global_file] = memory_hash(global_file)
    return versions


def unavailable_directories(sessions):
    """A reachable conversation does not guarantee that its working tree exists."""
    active, archived = set(), set()
    for session in sessions:
        path = session.get("cwd")
        try:
            exists = path and Path(path).is_absolute() and Path(path).is_dir()
        except (OSError, ValueError):
            exists = False
        if not exists:
            (archived if session.get("isArchived") else active).add(path or "")
    return active, archived - active


def verify_coverage(layout, source, target, scope, heads, prior, original_roots, snapshots):
    """Check reachable branches after the write, including newer target continuations."""
    available = layout.build_transcript_index(requested=heads | prior)
    if unreadable_count(available, heads):
        raise SyncError("换号期间来源转录已变化，请刷新检查。")
    growing = check_transcripts(available, snapshots)
    verified = []
    for name in scope.covered:
        path = target.session_dir / name
        landing = session_view(path, name=name)
        expected = scope.landings[name]
        origin = index_metadata(source.session_dir / name)
        if not landing or landing.get("invalid") or not same_project(expected, landing) or not same_project(origin, landing):
            raise SyncError("目标项目目录已变化，请核对工作区。")
        actual = branch_chain(path, landing.get("cliSessionId"))
        if not actual or not scope.chains[name].issubset(actual):
            raise SyncError("目标没有接续原来的对话分支，请手动核对。")
        if target_ahead(landing, expected):
            raise SyncError("目标对话进度在复查时发生回退，已停止后续操作，请手动核对。")
        verified.append(landing)
    unavailable_dirs, old_dirs = unavailable_directories(verified)
    context = account_context(layout, target)
    if not original_roots.issubset(context.pop("projectRoots")):
        raise SyncError("目标工作区缺少原会话的共享项目记忆目录。")
    missing_prior = unreadable_count(available, prior)
    context.update({"sourceCovered": len(scope.covered), "sourceUnavailable": len(scope.missing),
                    "keptNewer": len(scope.protected), "continuedBranches": len(scope.previous),
                    "missingProjectDirs": len(unavailable_dirs), "missingArchivedDirs": len(old_dirs),
                    "manualReview": len(scope.conflicts), "priorCount": len(prior), "growingTranscripts": growing,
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
    left, right = switch_health(layout, source), switch_health(layout, target)
    for name, health in (("来源", left), ("目标", right)):
        if health["invalidIndexes"] or health["invalidTranscripts"]:
            raise SyncError(health_error(name, health))
    if not incoming:
        raise SyncError("来源工作区没有会话，已停止自动同步。")
    plan = detailed_plan(source, target, delete=False)
    scope = choose_scope(source, target, plan, left, right)
    covered = source.select_indexes(list(scope.covered))
    heads = set(scope.covered.values()) | {entry["cliSessionId"] for entry in scope.landings.values()}
    prior = scope.prior
    snapshots = watch_transcripts(layout, heads, prior)
    original = account_context(layout, covered)
    roots = set(original.pop("projectRoots"))
    memories = memory_versions(layout, roots)
    emit("scan", "核对换号工作区", "completed",
         f"共 {len(incoming)} 个入口，保留 {len(scope.protected)} 个较新目标，待核对 {len(scope.conflicts)} 个")
    emit("conflicts", "检查运行中的会话分支", "running")
    selected = source.select_indexes(list(scope.accepted)) if scope.accepted else None

    def ready():
        if guard:
            guard()
        if source.index_hashes() != incoming:
            raise SyncError("来源在换号期间已改变，已停止写入。")
        check_transcripts(layout.build_transcript_index(requested=set(snapshots)), snapshots)
        require_idle_branches(target, scope.write_targets)

    def verify():
        health = switch_health(layout, target)
        if not unchanged_gaps(health, scope.retained_gaps, index_hashes(target.session_dir), before):
            raise SyncError(health_error("目标", health))
        return health, verify_coverage(layout, source, target, scope, heads, prior, roots, snapshots)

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
    current_memory = memory_versions(layout, roots)
    context["verifiedMemory"] = sum(current_memory.get(path) == digest for path, digest in memories.items())
    context["sourceMemory"] = len(memories)
    warnings = []
    if context["verifiedMemory"] != len(memories):
        warnings.append("换号期间有共享记忆被其他程序更新或移除，请核对最新内容。")
    if context["growingTranscripts"]:
        warnings.append(f"换号期间有 {context['growingTranscripts']} 份转录继续写入，请确认最新进度。")
    if scope.missing:
        warnings.append(f"来源有 {len(scope.missing)} 个入口缺少可用对话记录，未复制这些入口。")
    if scope.retained_gaps:
        warnings.append(f"目标有 {len(scope.retained_gaps)} 个原有失联入口，已原样保留。")
    if scope.conflicts:
        warnings.append(f"{len(scope.conflicts)} 个入口的项目、分支或运行状态需手动核对，已保留目标。")
    if context["missingProjectDirs"]:
        warnings.append(f"已关联的会话中有 {context['missingProjectDirs']} 个在用项目目录不可用，请核对原路径或挂载磁盘。")
    if context["priorUnavailable"]:
        warnings.append(f"{context['priorUnavailable']} 份旧分支转录暂时不可用。")
    if source.index_hashes() != incoming:
        warnings.append("来源在写入后发生了变化，请重新比较。")
    if (any(after.get(name) != incoming[name] for name in scope.accepted)
            or any(after.get(name) != before[name] for name in scope.protected)):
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


def switch_readiness(layout: ClaudeLayout, jobs, enabled: bool) -> dict:
    """Read-only snapshot of the actual ordinary-mode source and eligible destinations."""
    if not jobs.ordinary_mode():
        raise SyncError("自动换号仅适用于普通模式。第三方模式请手动选择工作区。")
    current = layout.active_account_id()
    if not current:
        raise SyncError("未检测到普通模式登录账号，请先在 Claude Desktop 打开 Code。")
    source = jobs._exact_profile(current, None, source=True)
    initial = source.index_hashes()
    left = switch_health(layout, source)
    if left["invalidIndexes"] or left["invalidTranscripts"]:
        raise SyncError(health_error("来源", left))
    missing = unresolved(left)
    usable = sorted(initial.keys() - missing.keys())
    if not usable:
        raise SyncError("当前工作区没有可接续的主转录，请先检查会话。")
    context = account_context(layout, source.select_indexes(usable))
    roots = context.pop("projectRoots")
    versions = memory_versions(layout, roots)
    active_missing = 0
    available_entries = []
    previous = set()
    primary = set()
    for name in initial:
        path = source.session_dir / name
        meta = index_metadata(path)
        if name in missing:
            active_missing += not meta.get("isArchived")
            continue
        primary.add(meta["cliSessionId"])
        previous.update(branch_chain(path, meta["cliSessionId"]) or ())
        available_entries.append(meta)
    unavailable_dirs, old_dirs = unavailable_directories(available_entries)
    previous.difference_update(primary)
    index = layout.build_transcript_index(requested=previous)
    unavailable_prior = unreadable_count(index, previous)
    rows = []
    for account in layout.account_ids():
        if account == current:
            continue
        item = {"accountKey": f"{layout.claude_dir.name}/{account}"}
        try:
            target = jobs._exact_profile(account, None, source=False)
            before = index_hashes(target.session_dir)
            right = switch_health(layout, target)
            if right["invalidIndexes"] or right["invalidTranscripts"]:
                raise SyncError(health_error("目标", right))
            plan = detailed_plan(source, target, delete=False)
            scope = choose_scope(source, target, plan, left, right)
            retained_dirs, _ = unavailable_directories(
                row["target"] for row in plan["sessions"]
                if row["kind"] == "retained" and row["indexName"] not in scope.retained_gaps
            )
            landing_prior = scope.prior
            landing_index = layout.build_transcript_index(requested=landing_prior)
            missing_prior = unreadable_count(landing_index, landing_prior)
            if index_hashes(target.session_dir) != before:
                raise SyncError("目标列表在检查中发生变化，请重新检查。")
            caution = (scope.conflicts or scope.missing or scope.retained_gaps
                       or unavailable_prior or missing_prior or unavailable_dirs)
            item.update({
                "status": "warning" if caution else "ready", "profileId": target.profile_id,
                "covered": len(scope.covered), "keptNewer": len(scope.protected),
                "continued": len(scope.previous), "manualReview": len(scope.conflicts),
                "missingPrior": missing_prior, "retainedMissingDirs": len(retained_dirs - unavailable_dirs),
                "retainedMissing": len(scope.retained_gaps),
                "add": sum(name not in before for name in scope.changed),
                "update": sum(name in before for name in scope.changed),
            })
        except (OSError, SyncError) as error:
            item.update(status="blocked", reason=str(error) if isinstance(error, SyncError) else "无法读取目标工作区。")
        rows.append(item)
    if (layout.active_account_id() != current or not jobs.ordinary_mode()
            or source.index_hashes() != initial or not source.same_code_workspace(jobs._exact_profile(current, None, source=True))):
        raise SyncError("登录账号、工作区或来源会话已变化，请重新检查。")
    return {
        "checkedAt": iso_now(), "enabled": enabled, "accountKey": f"{layout.claude_dir.name}/{current}",
        "profileId": source.profile_id, "sourceCount": len(initial), "available": len(usable),
        "onlyApiErrors": left["onlyApiErrors"],
        "activeCount": active_missing + sum(not row.get("isArchived") for row in available_entries),
        "activeMissing": active_missing, "unlinked": len(missing), "priorCount": len(previous),
        "missingPrior": unavailable_prior, "projectCount": context["projectCount"],
        "memoryFiles": context["memoryFileCount"], "checkedFiles": len(versions),
        "globalGuide": context["globalMemoryPresent"], "sampled": left["sampledTranscripts"],
        "missingProjectDirs": len(unavailable_dirs), "missingArchivedDirs": len(old_dirs),
        "destinations": rows,
    }

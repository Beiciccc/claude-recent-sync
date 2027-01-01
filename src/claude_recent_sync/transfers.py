from __future__ import annotations

from collections import Counter
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .accounts import AccountCatalog, account_context, context_signature, default_selections, memory_hash, project_key
from .bundles import (
    GLOBAL_NAMES, MAX_MANIFEST_BYTES, PathMapping, export_version, materialize_file, private_dir, regular_files,
    validate_bundle, validate_manifest,
)
from .cli import ProfileRef, SyncError, doctor_profile, file_sha256, index_hashes, local_json_files, safe_load_json
from .migration_plan import check_transcript_paths, file_plan, inspect_files, plan_signature, shared_overwrites
from .migration_writes import apply_import, atomic_copy, restore_import as restore_import
from .project_paths import colliding_targets
from .storage import remove_package
from .workflow import detailed_plan, iso_now, profile_summary, retained_issues, run_sync_workflow, source_sessions, target_ahead, unresolved


class MappingIssue(SyncError):
    """A valid package whose destination paths need to be edited."""

    def __init__(self, detail, paths, affected, data):
        super().__init__(detail)
        self.paths = paths
        self.affected = sorted(set(affected))
        self.has_global = any(record["path"].startswith("global/") for record in data["files"])


class AccountTransfers:
    def __init__(self, layout, state_dir: Path):
        self.state_dir = private_dir(state_dir)
        self.catalog = AccountCatalog(layout, self.state_dir / "account-emails.json")
        self.plans: dict[str, dict[str, Any]] = {}
        self.lock = threading.RLock()

    def packages(self) -> dict[str, tuple[Path, dict]]:
        results = {}
        directory = self.state_dir / "imports"
        if directory.is_symlink():
            return results
        for root in sorted(directory.glob("*")):
            # A partial or unreadable import must not hide the user's local accounts.
            manifest = root / "manifest.json"
            try:
                if (root.name.startswith(".") or root.is_symlink() or not root.is_dir()
                        or manifest.is_symlink() or not manifest.is_file()
                        or manifest.stat().st_size > MAX_MANIFEST_BYTES):
                    continue
                data = safe_load_json(manifest)
            except (OSError, UnicodeError, ValueError, RecursionError):
                continue
            if (not isinstance(data, dict) or data.get("format") != 1
                    or any(not isinstance(data.get(field), str) or not data[field].strip()
                           for field in ("accountId", "profileId", "deployment", "createdAt"))
                    or type(data.get("indexCount")) is not int or data["indexCount"] <= 0):
                continue
            results["package:" + root.name] = (root, data)
        return results

    def accounts(self) -> list[dict[str, Any]]:
        rows = self.catalog.accounts()
        for key, (_, data) in self.packages().items():
            rows.append({"key": key, "accountId": data["accountId"], "deployment": data["deployment"],
                         **self.catalog.identities.lookup(key, data.get("accountEmail")),
                         "modeLabel": "迁移包 · " + ("第三方模式" if data["deployment"] == "Claude-3p" else "普通模式"),
                         "isPackage": True, "createdAt": data["createdAt"], "isLoggedIn": False,
                         "partialExport": data.get("partialExport") is True,
                         "defaultProfileId": data["profileId"], "sessionCount": data["indexCount"],
                         "profiles": [{"profileId": data["profileId"], "sessionCount": data["indexCount"]}]})
        for number, row in enumerate(sorted(rows, key=lambda row: row["key"]), 1):
            row["displayName"] = row["email"] or f"待绑定账号 {number}"
        return rows

    def bind_email(self, key, email):
        with self.lock:
            if not any(row["key"] == key for row in self.accounts()):
                raise SyncError("选中的账号已不存在，请刷新账号列表。")
            self.catalog.identities.bind(key, email)
            return next(row for row in self.accounts() if row["key"] == key)

    def remove_copy(self, item_id):
        # The server also serializes this with imports, exports, restores and syncs.
        with self.lock:
            result = remove_package(self.state_dir, item_id)
            key = result.get("accountKey")
            if key:
                self.plans = {token: plan for token, plan in self.plans.items()
                              if plan["params"]["source_key"] != key}
                if self.catalog.identities.lookup(key).get("emailSource") == "manual":
                    self.catalog.identities.bind(key, "")
            return result

    def identity(self, key, rows=None):
        if rows is None:
            rows = self.accounts()
        row = next((row for row in rows if row["key"] == key), None)
        if row is None:
            raise SyncError("选中的账号已不存在，请刷新账号列表。")
        return {"accountKey": key, "email": row["email"], "displayName": row["displayName"],
                "deployment": row["deployment"]}

    def package_summary(self, key, profile, rows):
        identity = self.identity(key, rows)
        row = next(row for row in rows if row["key"] == key)
        if profile and profile != row["defaultProfileId"]:
            raise SyncError("迁移包工作区不匹配，请重新选择来源。")
        return {**identity, "accountId": row["accountId"], "profileId": row["defaultProfileId"],
                "label": key, "sessionCount": row["sessionCount"], "newestSessionIso": row["createdAt"],
                "partialExport": row["partialExport"],
                "health": {"ok": True, "invalidIndexes": [], "missingTranscripts": [],
                           "invalidTranscripts": []}}

    @staticmethod
    def shared_memory(layout, roots, include_global):
        files = [p for root in roots for p in regular_files(Path(root) / "memory")]
        if include_global:
            for name in GLOBAL_NAMES:
                p = layout.projects_dir.parent / name
                if p.is_file() and not p.is_symlink():
                    files.append(p)
                elif p.is_dir() and not p.is_symlink():
                    files.extend(regular_files(p))
        return file_plan([{"path": str(p.relative_to(layout.projects_dir.parent)), "kind": "shared",
                           "size": p.stat().st_size, "currentSha256": memory_hash(p)}
                          for p in files])

    def _package_view(self, key, target_layout, mappings, include_global, index_dir):
        pair = self.packages().get(key)
        if pair is None:
            raise SyncError("账号迁移包已不存在，请重新导入。")
        root, data = pair
        if (not isinstance(data.get("sourceHome"), str) or not isinstance(data.get("roots"), list)
                or not isinstance(data.get("context"), dict) or not isinstance(data.get("files"), list)):
            raise SyncError("迁移包清单不完整，请重新导入。")
        validate_manifest(data)
        mapping = PathMapping(data["sourceHome"], str(target_layout.projects_dir.parent.parent), mappings)
        project_paths = [{"source": row["cwd"], "target": mapping.path(row["cwd"]), "key": row["key"]}
                         for row in data["roots"]]
        for row in project_paths:
            mapping.rules[data["sourceHome"] + "/.claude/projects/" + row["key"]] = (
                str(target_layout.projects_dir / project_key(row["target"])))
        keys = Counter(project_key(row["target"]).casefold() for row in project_paths)
        too_long = [row["target"] for row in project_paths if len(project_key(row["target"])) > 255]
        if too_long:
            raise MappingIssue("映射后的项目目录名过长，请指定较短的目标路径。", project_paths, too_long, data)
        collisions = [row["target"] for row in project_paths if keys[project_key(row["target"]).casefold()] > 1]
        if collisions:
            raise MappingIssue("多个来源项目映射到同一位置，请分别指定不同的目标路径。",
                               project_paths, collisions, data)
        missing = [row["target"] for row in project_paths if not Path(row["target"]).is_dir()]
        if missing:
            raise MappingIssue("目标项目目录不存在，请先迁移项目文件或调整路径。", project_paths, missing, data)
        occupied = colliding_targets(target_layout, project_paths)
        if occupied:
            raise MappingIssue("目标目录会与本机其他项目共用同一记忆目录。请映射到原项目或选择其他路径。",
                               project_paths, occupied, data)
        try:
            check_transcript_paths(target_layout, data, project_paths)
        except SyncError as issue:
            raise MappingIssue(str(issue), project_paths, [row["target"] for row in project_paths], data) from issue
        # Materialize only for the duration of this request. Leaving a deterministic
        # cache behind would preserve private indexes even after removing a package.
        records = {item["path"]: item for item in data["files"] if item["path"].startswith("indexes/")}
        actual = local_json_files(root / "indexes")
        if len(actual) != len(records):
            raise SyncError("迁移包会话索引不完整，请重新导入。")
        for path in actual:
            record = records.get("indexes/" + path.name)
            if (not record or path.is_symlink() or path.parent.is_symlink()
                    or file_sha256(path) != record["sha256"]):
                raise SyncError("迁移包会话索引校验失败，请重新导入。")
            materialize_file(path, index_dir / path.name, mapping, index=True)
        ref = ProfileRef(data["accountId"], data["profileId"], index_dir, None)
        scope = dict(data["context"])
        scope.pop("projectRoots", None)
        scope["storage"] = "package"
        scope["globalMemoryPresent"] = include_global and (root / "global/CLAUDE.md").exists()
        return root, data, mapping, project_paths, ref, scope

    def preview(self, source_key=None, target_key=None, source_profile=None, target_profile=None,
                include_global=True, mappings=None, mode="mirror", selected_indexes=None):
        if selected_indexes is not None and (
                mode != "merge" or not source_key or source_key.startswith("package:")):
            raise SyncError("请选择本机来源账号并使用合并模式，才能限定会话范围。")
        if source_key and source_key.startswith("package:"):
            with self.lock, tempfile.TemporaryDirectory(dir=self.state_dir, prefix=".preview-") as folder:
                return self._preview(source_key, target_key, source_profile, target_profile, include_global,
                                     mappings, mode, Path(folder), None)
        return self._preview(source_key, target_key, source_profile, target_profile, include_global,
                             mappings, mode, None, selected_indexes)

    def _preview(self, source_key, target_key, source_profile, target_profile, include_global,
                 mappings, mode, index_dir, selected_indexes):
        if mode not in ("mirror", "merge"):
            raise SyncError("请选择合并或镜像模式。")
        rows = self.accounts()
        source_default, target_default = default_selections(self.catalog, rows=rows)
        source_key = source_key or source_default
        target_key = target_key or target_default
        choices = []
        if source_key and not source_key.startswith("package:"):
            source_layout, workspace = self.catalog.resolve(source_key, source_profile, rows=rows)
            source = workspace.select_indexes(selected_indexes)
            selected_indexes = list(source.selected_indexes) if source.selected_indexes is not None else None
            incoming = source.index_hashes()
            choices = source_sessions(source_layout, workspace)
        empty = {"sessions": [], "changed": False, "counts": dict.fromkeys(
            ["all", "added", "updated", "deleted", "unchanged", "branchChanged", "retained", "targetAhead"], 0)}
        if not source_key or not target_key:
            source_summary = target_summary = scope = None
            if source_key:
                if source_key.startswith("package:"):
                    source_summary = self.package_summary(source_key, source_profile, rows)
                else:
                    source_summary = profile_summary(source_layout, source)
                    source_summary.update(self.identity(source_key, rows))
                    scope = account_context(source_layout, source)
                    scope.pop("projectRoots", None)
                    if source.index_hashes() != incoming:
                        raise SyncError("比较过程中会话已改变，请刷新比较。")
                    source_summary["exportVersion"] = export_version(source_layout, source, indexes=incoming)
            if target_key:
                target_layout, target = self.catalog.resolve(target_key, target_profile, rows=rows)
                target_summary = profile_summary(target_layout, target)
                target_summary.update(self.identity(target_key, rows))
            message = "请选择目标账号。" if source_key else "请选择来源账号。"
            if not any(not row.get("isPackage") for row in rows):
                message = "请先在 Claude Desktop 登录并创建一次 Code 会话。"
            return {"accounts": rows, "source": source_summary, "target": target_summary, "plan": empty,
                    "selectedIndexes": selected_indexes, "sourceSessions": choices,
                    "planId": None, "context": scope, "blockers": [message], "generatedAt": iso_now(),
                    "includeGlobal": include_global, "mode": mode}
        target_layout, target = self.catalog.resolve(target_key, target_profile, rows=rows)
        before = index_hashes(target.session_dir)
        is_package = source_key.startswith("package:")
        paths = []
        payload = file_plan([])
        has_global = False
        if is_package:
            source_summary = self.package_summary(source_key, source_profile, rows)
            try:
                root, data, mapping, paths, source, scope = self._package_view(
                    source_key, target_layout, mappings or {}, include_global, index_dir)
            except MappingIssue as issue:
                # Keep the source and path editor visible; a failed default mapping must
                # be repairable without touching any target or materializing a file.
                target_summary = profile_summary(target_layout, target)
                target_summary.update(self.identity(target_key, rows))
                return {"accounts": rows, "source": source_summary, "target": target_summary, "plan": empty,
                        "planId": None, "mode": mode, "context": None, "blockers": [str(issue)],
                        "projectMappings": issue.paths, "missingPaths": issue.affected, "mappingError": True,
                        "includeGlobal": include_global, "hasGlobal": issue.has_global, "generatedAt": iso_now(),
                        "selectedIndexes": None, "sourceSessions": []}
            source_layout = None
            incoming = source.index_hashes()
            fingerprint = file_sha256(root / "manifest.json")
            inventory = inspect_files(home=target_layout.projects_dir.parent, root=root, data=data,
                                      paths=paths, mapping=mapping, include_global=include_global, work=index_dir)
            memory, payload = inventory.memory, inventory.payload
            shared_overwrites(target_layout, target, payload)
            has_global = any(record["path"].startswith("global/") for record in data["files"])
        else:
            source_summary = profile_summary(source_layout, source)
            source_summary["exportVersion"] = export_version(source_layout, source, indexes=incoming)
            scope = account_context(source_layout, source)
            roots = scope.pop("projectRoots", [])
            fingerprint = context_signature(source_layout, source, indexes=incoming)
            memory = self.shared_memory(source_layout, roots, include_global)
        source_summary.update(self.identity(source_key, rows))
        target_summary = profile_summary(target_layout, target)
        target_summary.update(self.identity(target_key, rows))
        plan = detailed_plan(source, target, delete=mode == "mirror")
        # The picker must keep warning about newer target rows even when those
        # rows have just been removed from the selected set.
        destinations = {row["indexName"]: row.get("target") for row in plan["sessions"]}
        for choice in choices:
            choice["targetAhead"] = target_ahead(choice, destinations.get(choice["indexName"]))
        if index_hashes(target.session_dir) != before or source.index_hashes() != incoming:
            raise SyncError("比较过程中会话已改变，请刷新比较。")
        blockers = []
        invalid = retained_issues(plan, target_summary["health"])
        missing = unresolved(target_summary["health"])
        # A local merge never writes the retained index or the shared transcript.
        # Package imports can replace shared files, so keep their stricter check.
        gaps = {} if is_package else {name: missing[name] for name in invalid if name in missing}
        invalid -= gaps.keys()
        for item in plan["sessions"]:
            if item["indexName"] in gaps:
                item["retainedMissing"] = True
        if invalid:
            blockers.append(f"要保留的目标会话中有 {len(invalid)} 个索引或转录异常，请先检查目标工作区。")
        if source.session_dir.resolve() == target.session_dir.resolve():
            blockers.append("来源与目标相同。")
        if not source_summary["sessionCount"]:
            blockers.append("来源账号没有会话。")
        if not source_summary["health"]["ok"]:
            blockers.append("来源账号有缺失或无效的对话记录。")
        missing_paths = sorted({row["target"] for row in paths if not Path(row["target"]).is_dir()})
        if missing_paths:
            blockers.append("目标项目路径不存在，请先同步项目文件或调整路径。")
        plan_id = uuid.uuid4().hex
        params = {"source_key": source_key, "target_key": target_key, "source_profile": source.profile_id,
                  "target_profile": target.profile_id, "include_global": include_global,
                  "mappings": dict(mappings or {}), "mode": mode,
                  "selected_indexes": selected_indexes.copy() if selected_indexes is not None else None}
        target_signature = plan_signature(context_signature(target_layout, target, indexes=before), memory, payload)
        with self.lock:
            self.plans[plan_id] = {"params": params, "fingerprint": fingerprint, "incoming": incoming,
                                   "before": before, "targetFingerprint": target_signature, "blockers": blockers,
                                   "retainedMissing": gaps}
            if len(self.plans) > 128:
                self.plans.pop(next(iter(self.plans)))
        return {"accounts": rows, "source": source_summary, "target": target_summary,
                "selectedIndexes": selected_indexes, "sourceSessions": choices,
                "plan": plan, "planId": plan_id, "context": scope, "mode": mode,
                "projectMappings": paths, "missingPaths": missing_paths, "blockers": blockers,
                "generatedAt": iso_now(), "includeGlobal": include_global, "memoryPlan": memory,
                "retainedMissing": sorted(gaps), "payloadPlan": payload, "hasGlobal": has_global}

    def run(self, plan_id, progress=None, settle_delay=5):
        with self.lock:
            reviewed = self.plans.pop(plan_id, None)
        if reviewed is None:
            raise SyncError("比较结果已过期，请刷新后重试。")
        if reviewed["blockers"]:
            raise SyncError(" ".join(reviewed["blockers"]))
        params = reviewed["params"]
        target_layout, target = self.catalog.resolve(params["target_key"], params["target_profile"])
        if params["source_key"].startswith("package:"):
            with tempfile.TemporaryDirectory(dir=self.state_dir, prefix=".apply-") as folder:
                result = self._import(reviewed, target_layout, target, progress, settle_delay, Path(folder))
            result["source"].update(self.identity(params["source_key"]))
            result["target"].update(self.identity(params["target_key"]))
            return result
        fresh = self.preview(**params)
        with self.lock:
            current = self.plans.pop(fresh["planId"], None)
        if (not current or current["incoming"] != reviewed["incoming"] or current["before"] != reviewed["before"]
                or current["retainedMissing"] != reviewed["retainedMissing"]
                or current["fingerprint"] != reviewed["fingerprint"]
                or current["targetFingerprint"] != reviewed["targetFingerprint"] or current["blockers"]):
            raise SyncError("账号数据自比较后已改变，请刷新差异再同步。")
        source_layout, source = self.catalog.resolve(params["source_key"], params["source_profile"])
        source = source.select_indexes(params["selected_indexes"])
        before_context = account_context(source_layout, source)
        result = run_sync_workflow(target_layout, source, target, progress=progress, settle_delay=settle_delay,
                                   delete=params["mode"] == "mirror", expected_source=reviewed["incoming"],
                                   expected_target=reviewed["before"], retained_missing=reviewed["retainedMissing"])
        context = account_context(target_layout, target)
        if (not set(before_context["projectRoots"]).issubset(context["projectRoots"])
                or not set(context["missingTranscripts"]).issubset(reviewed["retainedMissing"])
                or context.get("invalidTranscripts")):
            raise SyncError("目标会话与共享项目记忆的关联验证失败。")
        context.pop("projectRoots", None)
        result.update({"context": context, "sourceAccountKey": params["source_key"], "targetAccountKey": params["target_key"]})
        result["source"].update(self.identity(params["source_key"]))
        result["target"].update(self.identity(params["target_key"]))
        if progress:
            progress("memory", "核验关联记忆", "completed", f"{context['memoryFileCount']} 个共享项目记忆文件")
        return result

    def _import(self, reviewed, layout, target, progress, settle_delay, work):
        def emit(key, title, state, detail=None):
            if progress:
                progress(key, title, state, detail)

        started = iso_now()
        params = reviewed["params"]
        delete = params["mode"] == "mirror"
        emit("scan", "验证迁移包", "running")
        root, data, mapping, paths, source, _ = self._package_view(
            params["source_key"], layout, params["mappings"], params["include_global"], work / "indexes")
        if (file_sha256(root / "manifest.json") != reviewed["fingerprint"]
                or index_hashes(source.session_dir) != reviewed["incoming"]
                or index_hashes(target.session_dir) != reviewed["before"]
                or any(not Path(row["target"]).is_dir() for row in paths)):
            raise SyncError("迁移包、工作区或项目路径已改变，请刷新差异再同步。")
        if validate_bundle(root) != data:
            raise SyncError("迁移包已改变，请重新打开。")
        emit("scan", "验证迁移包", "completed", f"{data['indexCount']} 个会话")
        initial = detailed_plan(source, target, delete=delete)
        stage = private_dir(work / "files")
        emit("prepare", "准备转录、附件与记忆", "running")
        inventory = inspect_files(
            home=layout.projects_dir.parent, root=root, data=data, paths=paths, mapping=mapping,
            include_global=params["include_global"], work=work, stage=stage,
            progress=lambda done, total: emit("prepare", "准备转录、附件与记忆", "running", f"{done} / {total}"),
        )
        shared_overwrites(layout, target, inventory.payload)
        signature = plan_signature(context_signature(layout, target), inventory.memory, inventory.payload)
        if signature != reviewed["targetFingerprint"]:
            raise SyncError("目标转录、附件或记忆自比较后已改变，请刷新差异再同步。")
        emit("prepare", "准备转录、附件与记忆", "completed", f"{len(inventory.mutations)} 个文件有变更")
        context, health = {}, {}

        def verify():
            emit("mirror", "备份并写入变更", "completed")
            emit("settle", "延迟复查", "running", f"{settle_delay:g} 秒后检查目标工作区")
            if settle_delay > 0:
                time.sleep(settle_delay)
            health.update(doctor_profile(layout, target))
            context.update(account_context(layout, target))
            context.pop("projectRoots", None)
            if not health["ok"] or context["missingTranscripts"] or context.get("invalidTranscripts"):
                raise SyncError("目标会话与关联转录未通过检查，请核对项目路径和工作区。")

        check_transcript_paths(layout, data, paths)
        if colliding_targets(layout, paths):
            raise SyncError("准备迁移期间出现项目路径冲突，请刷新并重新检查路径。")
        backup = None
        if initial["changed"] or inventory.mutations:
            emit("mirror", "备份并写入变更", "running")
            backup = apply_import(
                layout=layout, source=source, target=target, initial=initial, stage=stage,
                mutations=inventory.mutations, incoming=reviewed["incoming"], before=reviewed["before"],
                delete=delete, verify=verify, copy=atomic_copy,
            )
        else:
            verify()
            if (index_hashes(target.session_dir) != reviewed["before"]
                    or source.index_hashes() != reviewed["incoming"]
                    or plan_signature(context_signature(layout, target), inventory.memory,
                                      inventory.payload) != reviewed["targetFingerprint"]):
                raise SyncError("复查时会话或共享记录已改变，未执行写入。请刷新差异。")
        emit("settle", "延迟复查", "completed", "会话关联和写入文件校验通过")
        return {
            "id": uuid.uuid4().hex, "operation": "sync", "status": "success",
            "startedAt": started, "completedAt": iso_now(), "counts": initial["counts"],
            "context": context, "mode": params["mode"], "targetHealth": health,
            "source": {"accountId": source.account_id, "profileId": source.profile_id},
            "target": {"accountId": target.account_id, "profileId": target.profile_id},
            "sourceAccountKey": params["source_key"], "targetAccountKey": params["target_key"],
            "sourceCount": len(reviewed["incoming"]), "targetCountBefore": len(reviewed["before"]),
            "targetCountAfter": len(local_json_files(target.session_dir)), "backup": str(backup) if backup else None,
            "exactSame": True, "semanticSame": True, "stoppedBackends": [],
        }

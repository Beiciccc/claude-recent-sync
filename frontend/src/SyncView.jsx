import {
  AlertCircle, ArrowDown, ArrowLeftRight, ArrowRight, CheckCircle2, ChevronDown, ChevronRight, CircleHelp,
  Database, FileCheck2, ListChecks, Folder, FolderInput, GitBranch, HardDrive, Library, LoaderCircle, PackageOpen, Pencil,
  RefreshCw, ShieldCheck, UserRoundPlus,
} from "lucide-react";
import { useState } from "react";
import Comparison from "./Comparison";
import { workspaceOptions } from "./scope.js";
import { countChanges } from "./api.js";
import { accountName, formatDate, formatRelative, healthCount, modeName, shortId } from "./format.js";
import { Address, Avatar, Dialog, IconButton } from "./ui";
import "./sync.css";

function Picker({ side, snapshot, selection, onSelect, onEmail, onInspect, onScope, disabled, loading }) {
  const source = side === "source";
  const title = source ? "来源" : "目标";
  const data = snapshot[side];
  const key = selection[side];
  const selected = snapshot.accounts.find((account) => account.key === key);
  const local = snapshot.accounts.filter((a) => !a.isPackage);
  const packages = source ? snapshot.accounts.filter((a) => a.isPackage) : [];
  const name = selected ? accountName(selected) : "";
  const health = data?.health;
  const profile = selected?.profiles.find((p) => p.profileId === (selection[side + "Profile"] || selected.defaultProfileId));
  const showHealth = !loading && data && data.accountKey === key && health;
  const hasAccounts = local.length + packages.length > 0;
  const sharedEmail = selected && local.filter((row) => row.email && row.email === selected.email).length > 1;
  function option(row) {
    const duplicate = local.filter((other) => other.email && row.email === other.email).length > 1;
    return <option key={row.key} value={row.key}>
      {accountName(row)}{duplicate ? " · " + shortId(row.accountId) : ""} · {row.modeLabel} · {row.sessionCount} 个会话
      {row.isLoggedIn ? " · 当前登录" : ""}{row.isPackage ? " · " + formatDate(row.createdAt) : ""}
    </option>;
  }

  return <section className={`picker picker-${side}`} aria-label={title + "工作区信息"}>
    <div className="picker-caption">
      <strong>{title}账号</strong>
      {selected && <IconButton className="picker-edit" label={`编辑${title}邮箱`} disabled={disabled} onClick={() => onEmail(selected)}>
        <Pencil size={12} />
      </IconButton>}
      {showHealth && !selected?.isPackage && (
        <button type="button" className={`health-link ${!health.ok ? "has-issue" : ""}`}
          title="查看检查详情或启动完整检查" aria-label={`检查${title}工作区 · ${!health.ok ? `${healthCount(health)} 项异常` : health.sampledTranscripts ? "快检通过" : "检查通过"}`}
          onClick={() => onInspect(data)} disabled={disabled}>
          {health.ok ? <ShieldCheck size={14} /> : <AlertCircle size={14} />}
          {!health.ok ? `${healthCount(health)} 项异常` : health.sampledTranscripts ? "快检通过" : "检查通过"}
          <ChevronRight size={12} />
        </button>
      )}
      {showHealth && selected?.isPackage && <small><PackageOpen size={13} /> 迁移包快照</small>}
    </div>
    <label className={`identity-picker ${!selected ? "unselected" : ""}`} title={name || undefined}>
      {selected ? <Avatar label={name} /> : <span className="avatar avatar-missing"><UserRoundPlus size={17} /></span>}
      <span className="picker-name">
        <b>{name ? <Address name={name} /> : `选择${title}账号`}</b>
        <span>{!selected ? (hasAccounts ? source ? "从本机账号或迁移包中选择" : "选择接收会话的工作区" : "暂未发现本机账号") : <>
          {selected.modeLabel}
          {selected.isLoggedIn && <em>当前登录</em>}
          {selected.emailSource === "manual" && " · 手动绑定"}
          {sharedEmail && " · " + shortId(selected.accountId)}
          {selected.isPackage && " · " + formatDate(selected.createdAt)}
        </>}</span>
      </span>
      <ChevronDown className="picker-chevron" size={16} />
      <select aria-label={title + "账号"} value={key || ""} disabled={disabled || !hasAccounts}
        onChange={(e) => onSelect(side, e.target.value || null)}>
        <option value="" disabled={!source}>选择{title}账号</option>
        {local.length > 0 && <optgroup label="本机账号">{local.map(option)}</optgroup>}
        {packages.length > 0 && <optgroup label="已打开的迁移包">{packages.map(option)}</optgroup>}
      </select>
    </label>
    <div className="picker-workspace">
      {selected ? <>
        <label className="workspace-picker" title={profile?.profileId}>
          <Folder size={14} />
          <span>{shortId(profile?.profileId)}</span><ChevronDown size={12} />
          <select aria-label={title + "工作区"} value={profile?.profileId || ""} disabled={disabled}
            onChange={(e) => onSelect(side, e.target.value, true)}>
            {selected.profiles.map((p) => <option key={p.profileId} value={p.profileId}>{p.profileId} · {p.sessionCount} 个会话</option>)}
          </select>
        </label>
        {source && !selected.isPackage && snapshot.sourceSessions?.length > 0 ?
          <button type="button" className={`scope-button ${snapshot.selectedIndexes ? "restricted" : ""}`}
            title="选择要合并或导出的会话" onClick={onScope} disabled={disabled || loading}>
            <ListChecks size={14} />
            {snapshot.selectedIndexes ? `已选 ${snapshot.selectedIndexes.length}/${snapshot.sourceSessions.length}` :
              `全部 ${snapshot.sourceSessions.length} 个会话`}<ChevronDown size={12} />
          </button> : <span className="picker-total">{profile?.sessionCount ?? "—"} 个会话</span>}
        {showHealth && data.newestSessionIso && <span className="picker-date" title={formatDate(data.newestSessionIso)}>
          {formatRelative(data.newestSessionIso)}{selected.isPackage ? "导出" : "更新"}
        </span>}
      </> : <span>{source ? "选择账号后可切换工作区" : "在 Claude Desktop 登录后刷新"}</span>}
    </div>
  </section>;
}

function Welcome({ snapshot, selection, onSelect, onImport, onRefresh, onExport, disabled }) {
  const target = selection.target;
  const needsTarget = Boolean(selection.source && !target);
  const local = snapshot.accounts.filter((item) => !item.isPackage);
  const options = workspaceOptions(snapshot.accounts, selection, needsTarget);
  const tones = new Map(snapshot.accounts.map((row, index) => [row.key, index % 4]));
  if (!local.length) return <section className="welcome-guide">
    <div className="welcome-illustration"><FolderInput size={26} /></div>
    <div><h2>连接本机 Claude Desktop</h2>
      <p>在 Claude Desktop 登录并创建一个 Code 会话，然后回来重新检测。普通网页聊天不会出现在这里。</p>
    </div>
    <button type="button" className="secondary-button" disabled={disabled} onClick={onRefresh}><RefreshCw size={15} />重新检测</button>
  </section>;
  if (!options.length) {
    return <section className="welcome-guide">
      <div className="welcome-illustration"><HardDrive size={26} /></div>
      <div><h2>{local.length === 1 ? "已发现一个本机账号" : "暂时没有其他可用会话"}</h2>
        <p>换号后刷新列表，或选择已有账号作为来源，导出到另一台 Mac。也可以直接导入迁移包。</p>
      </div>
      <button type="button" className="secondary-button" disabled={disabled} onClick={onImport}><PackageOpen size={15} />导入迁移包</button>
    </section>;
  }
  return <section className="source-options">
    <div className="options-heading">
      <h2>{needsTarget ? "选择目标工作区" : "选择来源工作区"}</h2>
      {needsTarget && !selection.source?.startsWith("package:") ?
        <button type="button" disabled={disabled} onClick={onExport}>只导出来源账号 <ArrowRight size={14} /></button> :
        <button type="button" disabled={disabled} onClick={onImport}><PackageOpen size={15} />导入迁移包</button>}
    </div>
    <div className="quick-options">
      {options.map(({ account: row, profile }) => {
        const last = profile.newestSessionMtime || 0;
        const duplicate = row.email && snapshot.accounts.filter((other) => other.email === row.email).length > 1;
        return <button type="button" key={JSON.stringify([row.key, profile.profileId])} className="quick-choice" data-tone={tones.get(row.key)}
          disabled={disabled} title={row.displayName + " · " + profile.profileId}
          onClick={() => onSelect(needsTarget ? "target" : "source", row.key, false, profile.profileId)}>
          {row.isPackage ? <span className="avatar"><PackageOpen size={15} /></span> : <Avatar label={row.displayName} />}
          <span className="choice-details">
            <strong><Address name={row.displayName} /></strong>
            <small>{row.modeLabel} · {duplicate && shortId(row.accountId) + " · "}{shortId(profile.profileId)}
              {row.key === target && " · 同账号其他工作区"}{row.isPackage && " · " + formatDate(row.createdAt)}</small>
          </span>
          <span className="choice-count">{profile.sessionCount} 个会话<small>{last > 0 ? formatRelative(last * 1000) : ""}</small></span>
          <ChevronRight size={16} />
        </button>;
      })}
    </div>
    <p className="options-hint"><ShieldCheck size={15} />选择来源只会生成预览。确认同步后才会写入目标工作区。</p>
  </section>;
}

function MappingPanel({ snapshot, selection, disabled, onDraft, onApply, changed }) {
  const missing = snapshot.missingPaths || [];
  const [open, setOpen] = useState(missing.length > 0);
  const sorted = [...snapshot.projectMappings].sort((a,b) => Number(missing.includes(b.target)) - Number(missing.includes(a.target)));
  return <section className="mapping-panel">
    <button className="mapping-trigger" type="button" aria-expanded={open} onClick={() => setOpen(!open)}>
      <ChevronDown className="mapping-chevron" size={16} />项目路径映射
      <span className={missing.length ? "mapping-warning" : ""}>{changed ? "有未检查的路径" : missing.length ? `${missing.length} 个目录待调整` : "目录检查通过"}</span>
    </button>
    {changed && <p className="mapping-draft" role="status">请先应用或取消路径修改，再切换账号或同步方式。</p>}
    {open && <form onSubmit={(e) => { e.preventDefault(); onApply(selection); }}>
      {sorted.map((row) => <label className="mapping-row" key={row.key}>
        <span title={row.source}>{row.source}</span><ArrowRight size={15} />
        <input aria-label={`目标路径 ${row.source}`} pattern="/.+" title="请输入以 / 开头的完整路径" value={selection.mappings[row.source] ?? row.target} disabled={disabled}
          aria-invalid={missing.includes(row.target) && !changed} required
          onChange={(event) => onDraft({ ...selection, mappings: { ...selection.mappings, [row.source]: event.target.value } })} />
      </label>)}
      <div className="mapping-actions">
        <button type="button" className="secondary-button" disabled={disabled} onClick={() => onApply({ ...selection, mappings: {} })}>恢复自动映射</button>
        {changed && <button type="button" className="secondary-button" disabled={disabled}
          onClick={() => onApply({ ...selection, mappings: Object.fromEntries(snapshot.projectMappings.map((p) => [p.source, p.target])) })}>取消修改</button>}
        <button type="submit" className="primary-button" disabled={disabled}>应用并检查</button>
      </div>
    </form>}
  </section>;
}

export function SyncReview({ snapshot, pending, onClose, onConfirm }) {
  const { source, target, plan, memoryPlan, payloadPlan, mode } = snapshot;
  const counts = plan.counts;
  const fromPackage = Boolean(source?.accountKey?.startsWith("package:"));
  const destructive = counts.deleted || memoryPlan?.counts.deleted || payloadPlan?.counts.updated || counts.targetAhead;
  const needsAcknowledgement = Boolean(payloadPlan?.sharedUpdates || payloadPlan?.shorterUpdates);
  const [acknowledged, setAcknowledged] = useState(false);
  const impact = [
    ["新增会话", counts.added], ["更新入口", counts.updated],
    [mode === "merge" ? "保留入口" : "移除入口", mode === "merge" ? counts.retained : counts.deleted],
  ];
  return <Dialog title="核对同步内容" onClose={onClose} pending={pending} name="review-dialog">
    <div className="review-pair">
      {[source, target].map((item, i) => <div key={i}>
        <span>{i ? "目标" : "来源"}</span>
        <div><strong>{accountName(item, snapshot.accounts)}</strong>
          <small>{!i && fromPackage && "迁移包 · "}{modeName(item)} · {item.profileId}</small>
          <small>账号 ID {item.accountId}</small>
        </div>
      </div>)}
    </div>
    <div className="review-impact">{impact.map(([label, n]) =>
      <div key={label}><strong>{n || 0}</strong><span>{label}</span></div>)}</div>
    <div className="review-info">
      {source.partialExport && <p className="review-warning">这份迁移包只包含部分来源会话。{mode === "mirror" && "镜像将移除包中没有的目标入口。"}</p>}
      <p>{snapshot.selectedIndexes ? `只合并已选的 ${snapshot.selectedIndexes.length} 个会话，其他入口保持不变。` :
        mode === "merge" ? "合并会保留目标独有的会话入口。" : "镜像后，目标列表将与来源一致。移除入口会保留原始转录。"}
        按入口 ID 匹配，相同 ID 以来源为准。标题相同的不同会话可同时保留。</p>
      {snapshot.retainedMissing?.length > 0 && <p className="review-warning">目标有 {snapshot.retainedMissing.length} 个入口暂时找不到转录。它们会原样保留，本次合并不会修复这些入口。</p>}
      {counts.branchChanged > 0 && <p>{counts.branchChanged} 个入口将切换对话分支。</p>}
      {counts.targetAhead > 0 && <p className="review-warning">{counts.targetAhead} 个目标会话的活动时间更晚或轮数更多，同步将覆盖其入口。</p>}
      {fromPackage && <p className="review-warning">将新增或修改 {payloadPlan?.changed ?? 0} 个转录、附件和文件历史，新增或修改 {(memoryPlan?.counts.added || 0) + (memoryPlan?.counts.updated || 0)} 个记忆文件，移除 {memoryPlan?.counts.deleted || 0} 个项目记忆文件。共享文件会影响本机其他账号。</p>}
      {needsAcknowledgement && <div className="shared-impact">
        {payloadPlan.shorterUpdates > 0 && <strong>{payloadPlan.shorterUpdates} 份新转录比本机文件小，可能缺少本机较晚的消息。</strong>}
        {payloadPlan.sharedUpdates > 0 && <>
          <strong>{payloadPlan.sharedUpdates} 份将被覆盖的转录也供以下工作区使用</strong>
          <ul>{payloadPlan.sharedWorkspaces.map((owner) => <li key={JSON.stringify(owner)}>
            {accountName(owner, snapshot.accounts)} · {owner.accountKey.startsWith("Claude-3p/") ? "第三方模式" : "普通模式"} · {owner.profileId}
          </li>)}</ul>
        </>}
        <label className="option-check"><input type="checkbox" checked={acknowledged} disabled={pending}
          onChange={(e) => setAcknowledged(e.target.checked)} />我已核对转录差异，允许覆盖本机版本</label>
      </div>}
      {fromPackage && snapshot.includeGlobal && <p>全局记忆已勾选，包中同名的全局文件会覆盖本机文件。</p>}
      <p className="review-note"><ShieldCheck size={15} />请先保存正在进行的工作。写入前会创建备份，便于恢复。</p>
    </div>
    <div className="dialog-actions">
      <button className="secondary-button" type="button" data-autofocus disabled={pending} onClick={onClose}>取消</button>
      <button className={`primary-button ${destructive ? "destructive" : ""}`} type="button" disabled={pending || (needsAcknowledgement && !acknowledged)} onClick={onConfirm}>
        {pending ? <LoaderCircle size={15} className="spin" /> : <ArrowRight size={15} />}确认{mode === "merge" ? "合并" : "镜像"}
      </button>
    </div>
  </Dialog>;
}

const reasons = {
  empty: "转录为空", invalid_json: "记录格式异常", invalid_record: "记录结构异常", unreadable: "无法读取",
  changed: "检查期间有变化", record_too_large: "单条记录超过 32 MiB",
};
export function HealthIssues({ health }) {
  if (!health || health.ok) return null;
  return <ul className="health-issues" tabIndex={0}>
    {(health.invalidIndexes || []).map((name) => <li key={name}><code>{name}</code> 索引无效</li>)}
    {(health.missingTranscripts || []).map((item) => <li key={item.index}><code>{item.index}</code> 无法定位唯一转录<small>会话 ID {item.cliSessionId}</small></li>)}
    {(health.invalidTranscripts || []).map((item) => <li key={item.index}><code>{item.index}</code> {reasons[item.reason] || "转录异常"}{item.line ? ` · 第 ${item.line} 行` : ""}</li>)}
  </ul>;
}

export function HealthDialog({ account, pending, onClose, onCheck }) {
  const h = account.health;
  return <Dialog title="工作区检查" onClose={onClose} pending={pending}>
    <p className="dialog-meta">{account.displayName} · {modeName(account)} · {account.profileId}</p>
    <p className="review-note">{h.ok ? <CheckCircle2 size={17} /> : <AlertCircle size={17} />}
      已检查 {h.indexCount} 个会话，{healthCount(h) ? `发现 ${healthCount(h)} 项异常` : "未发现异常"}。</p>
    <HealthIssues health={h} />
    <p className="dialog-note">{h.sampledTranscripts ? `其中 ${h.sampledTranscripts} 份大转录只检查了首尾记录。` : ""}
      完整检查会逐行读取整个工作区的关联主转录，核对记录格式。检查期间不会改写会话，请等待文件稳定后运行。</p>
    <div className="dialog-actions">
      <button type="button" className="secondary-button" onClick={onClose} disabled={pending}>关闭</button>
      <button type="button" className="primary-button" disabled={pending || !h.indexCount} onClick={onCheck}><ShieldCheck size={16} />完整检查</button>
    </div>
  </Dialog>;
}

export default function SyncView({ snapshot, selection, onSelection, onDraft, onEmail, onInspect, onImport, onExport,
  onReview, onRefresh, onScope, loading, busy, dirty, mappingDraft, error }) {
  const { source, target, plan, context } = snapshot;
  const locked = busy || loading;
  const [filter, setFilter] = useState(null);
  const fromPackage = selection.source?.startsWith("package:");
  const paired = source && target && source.accountKey === selection.source && target.accountKey === selection.target;
  const same = paired && source.accountKey === target.accountKey && source.profileId === target.profileId;
  const ready = paired && !same;
  const changes = countChanges(snapshot);
  const merge = selection.mode === "merge";
  const counts = plan.counts;

  function select(side, value, profileOnly = false, profile = null) {
    const next = { ...selection, mappings: side === "source" ? {} : selection.mappings, ...(profileOnly
      ? { [side + "Profile"]: value }
      : { [side]: value, [side + "Profile"]: profile }) };
    if (side === "source") {
      next.selectedIndexes = null;
      next.mode = "merge";
      if (!profileOnly) next.includeGlobal = false;
    }
    setFilter(null);
    onSelection(next);
  }
  function swap() {
    setFilter(null);
    onSelection({ ...selection, source: selection.target, sourceProfile: selection.targetProfile,
      target: selection.source, targetProfile: selection.sourceProfile, mappings: {}, includeGlobal: false,
      selectedIndexes: null, mode: "merge" });
  }
  const picker = { snapshot, selection, onSelect: select, onEmail, onInspect, onScope, disabled: locked || mappingDraft, loading: loading || dirty };
  const impact = [
    ["added", "新增"], ["updated", "更新"], merge ? ["retained", snapshot.selectedIndexes ? "保留" : "保留独有"] : ["deleted", "移除入口"], ["unchanged", "一致"],
  ];

  return <>
    <section className="transfer-card" aria-label="同步方向">
      <div className="route-grid">
        <Picker side="source" {...picker} />
        <div className="transfer-direction">
          {paired && !fromPackage ?
            <IconButton className="swap-button" label="交换来源和目标" onClick={swap} disabled={locked || same}>
              <ArrowRight className="to-target" size={16} />
              <ArrowLeftRight className="can-swap" size={16} />
            </IconButton> :
            <span className="direction-symbol" aria-label="从来源到目标" role="img"><ArrowRight size={17} /><ArrowDown size={17} /></span>}
        </div>
        <Picker side="target" {...picker} />
      </div>
      {ready && <div className="strategy">
        <div className="strategy-side">
          <div className="strategy-options" role="group" aria-label="同步方式">
            {[["merge", "合并"], ["mirror", "镜像"]].map(([mode, label]) =>
              <button type="button" key={mode} aria-pressed={selection.mode === mode}
                title={mode === "mirror" && snapshot.selectedIndexes ? "选择全部来源会话后可以使用镜像" : undefined}
                aria-disabled={locked || mappingDraft || Boolean(mode === "mirror" && snapshot.selectedIndexes)}
                onClick={() => { if (!locked && !mappingDraft && !(mode === "mirror" && snapshot.selectedIndexes) && selection.mode !== mode) { setFilter(null); onSelection({ ...selection, mode }); } }}>
                {label}
              </button>)}
          </div>
          <span className={merge ? "" : "mirror-warning"}>
            {snapshot.selectedIndexes ? "仅合并已选会话" : merge ? "保留目标独有入口" : "移除目标独有入口"}
            {!dirty && !snapshot.blockers.length && <span className="projected-count">同步后 {target.sessionCount + counts.added - counts.deleted} 个会话</span>}
          </span>
        </div>
        <button className="send-button" type="button" disabled={locked || dirty || !snapshot.planId || !!snapshot.blockers.length}
          onClick={() => changes ? onReview(snapshot) : onRefresh()}>
          {loading ? <><LoaderCircle size={16} className="spin" />正在比较</> :
            dirty ? "请先更新比较" : snapshot.blockers.length ? "请先处理异常" :
            changes ? <>核对并同步 <span>{changes}</span><ArrowRight size={16} /></> :
            <><RefreshCw size={15} />重新比较</>}
        </button>
      </div>}
    </section>
    {loading && !ready && <p role="status" className="sync-inline"><LoaderCircle className="spin" size={15} />正在读取工作区</p>}
    {!loading && same && <div className="callout callout-warning"><CircleHelp size={16} />
      来源与目标是同一工作区。可切换账号或工作区，也可以直接导出来源。</div>}
    {!loading && !paired && !error && <Welcome snapshot={snapshot} selection={selection}
      onSelect={select} onImport={onImport} onRefresh={onRefresh} onExport={onExport} disabled={locked} />}
    {ready && <>
      {snapshot.blockers.length > 0 && !loading && <div role="alert" className="callout callout-danger">
        <AlertCircle size={16} /><span>{snapshot.blockers.join(" ")}</span>
        {!fromPackage && !source.health?.ok && snapshot.sourceSessions?.some((row) => !row.invalid) &&
          <button type="button" className="secondary-button" disabled={locked} onClick={onScope}>选择可用会话</button>}
      </div>}
      {!dirty && snapshot.retainedMissing?.length > 0 &&
        <button type="button" className="caution-row" disabled={locked} onClick={() => onInspect(target)}>
          <AlertCircle size={15} />目标原有 {snapshot.retainedMissing.length} 个入口暂时找不到转录，合并时会原样保留
          <ChevronRight size={15} />
        </button>}
      {fromPackage && <div className="migration-scope">
        <Database size={16} />
        <span>{source.partialExport && "此包只包含部分来源会话。"}导入会镜像相关项目的共享记忆，影响本机其他账号。</span>
        <label><input type="checkbox" checked={selection.includeGlobal}
          disabled={locked || mappingDraft || snapshot.hasGlobal === false}
          onChange={(e) => onSelection({ ...selection, includeGlobal: e.target.checked })} />
          {snapshot.hasGlobal === false ? "包内无全局记忆" : "包含全局记忆"}
        </label>
      </div>}
      {fromPackage && snapshot.projectMappings?.length > 0 &&
        <MappingPanel key={snapshot.planId || snapshot.generatedAt} snapshot={snapshot} selection={selection}
          disabled={locked} onDraft={onDraft} onApply={onSelection} changed={mappingDraft} />}
      {!dirty && Boolean(snapshot.payloadPlan?.sharedUpdates || snapshot.payloadPlan?.shorterUpdates) &&
        <button type="button" className="caution-row" onClick={() => setFilter({ tab: "payload", kind: "updated" })}>
          <AlertCircle size={15} />
          <span>{snapshot.payloadPlan.sharedUpdates > 0 && `${snapshot.payloadPlan.sharedUpdates} 份转录也被其他工作区引用。`}
            {snapshot.payloadPlan.shorterUpdates > 0 && `${snapshot.payloadPlan.shorterUpdates} 份新转录比本机文件小。`}查看将被覆盖的文件</span>
          <ChevronRight size={15} />
        </button>}
      {!dirty && counts.targetAhead > 0 &&
        <button type="button" className="caution-row" onClick={() => setFilter({ tab: "sessions", kind: "targetAhead" })}>
          <AlertCircle size={15} />{counts.targetAhead} 个目标会话的进度较新，写入前请核对
          <ChevronRight size={15} />
        </button>}
      {!dirty && !snapshot.mappingError && <div className="summary-line">
        <div className="summary-items" role="group" aria-label="会话差异摘要">
          {impact.map(([kind, label]) => (
            <button key={kind} className={`summary-${kind}`} title={`查看${label}的会话`} type="button"
              onClick={() => setFilter({ tab: "sessions", kind })}><i />{label} <b>{counts[kind] || 0}</b></button>
          ))}
          {counts.branchChanged > 0 && <button type="button" title="查看分支变更" onClick={() => setFilter({ tab: "sessions", kind: "branchChanged" })}>
            <GitBranch size={13} />分支变更 <b>{counts.branchChanged}</b>
          </button>}
        </div>
        <span className="scope-items">
          {context && <span><Folder size={13} />{context.projectCount} 个项目</span>}
          <button type="button" onClick={() => setFilter({ tab: "memory", kind: "all" })}>
            <Library size={13} />{fromPackage ? `${snapshot.memoryPlan?.changed || 0} 项记忆变更` :
              `${context?.memoryFileCount || 0} 份共享记忆`}
          </button>
          {fromPackage && snapshot.payloadPlan?.files?.length > 0 &&
            <button type="button" onClick={() => setFilter({ tab: "payload", kind: "changed" })}>
              <FileCheck2 size={13} />{snapshot.payloadPlan.changed} 项文件变更
            </button>}
        </span>
      </div>}
      {!dirty && !changes && !snapshot.blockers.length && <p className="sync-inline"><CheckCircle2 size={16} />
        {merge && counts.retained ? "已包含全部来源会话，目标独有会话保持不变。" : "没有需要写入的差异。"}</p>}
      {!snapshot.mappingError && (!dirty || loading) && <Comparison key={selection.mode + (snapshot.selectedIndexes?.join(";") || "")} snapshot={snapshot} loading={loading} focusFilter={filter} />}
    </>}
  </>;
}

import {
  AlertCircle, Archive, ArchiveRestore, ArrowLeftRight, ArrowRight, CheckCircle2, ChevronDown,
  CircleHelp, Clock3, Download, FileCheck2, FolderOpen, History, LoaderCircle, Search, Shield, Trash2, Upload, X,
} from "lucide-react";
import { useEffect, useId, useMemo, useRef, useState } from "react";
import { accountName, shortId } from "./format.js";
import "./history.css";

const tasks = {
  sync: ["账号同步", ArrowLeftRight],
  auto: ["自动同步", Clock3],
  check: ["完整检查", FileCheck2],
  export: ["导出账号", Download],
  import: ["打开迁移包", Upload],
  cleanup: ["移除迁移包副本", Trash2],
  restore: ["恢复备份", ArchiveRestore],
};
const snapshots = {
  "index-mirror": ["会话索引", Archive],
  "account-import": ["索引与上下文", Archive],
};
const outcomes = {
  success: ["成功", CheckCircle2],
  warning: ["需留意", AlertCircle],
  failed: ["失败", AlertCircle],
};
const integrity = {
  checksummed: ["有校验清单", Shield],
  legacy: ["旧版备份", Clock3],
  invalid: ["无法恢复", AlertCircle],
};
const time = new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
const day = new Intl.DateTimeFormat("zh-CN", { year: "numeric", month: "long", day: "numeric" });
const fullDate = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "medium", hourCycle: "h23" });
const noFilters = { query: "", kind: "", status: "" };

function calendarDate(date) {
  return [date.getFullYear(), date.getMonth() + 1, date.getDate()]
    .map((n) => String(n).padStart(2, "0")).join("-");
}

function dayHeading(date) {
  if (!date) return "时间未记录";
  const today = new Date();
  if (date.toDateString() === today.toDateString()) return "今天";
  today.setDate(today.getDate() - 1);
  return date.toDateString() === today.toDateString() ? "昨天" : day.format(date);
}

function packageSize(bytes) {
  const units = ["B", "KiB", "MiB", "GiB"];
  let size = bytes;
  let index = 0;
  while (size >= 1024 && index < units.length - 1) {
    size /= 1024;
    index++;
  }
  return size.toFixed(index ? 1 : 0) + " " + units[index];
}

function identity(account, accounts) {
  if (!account) return {};
  const name = accountName(account, accounts);
  const mode = account.deployment || String(account.accountKey || "").split("/")[0];
  const label = mode === "Claude-3p" ? "第三方模式" : mode === "Claude" ? "普通模式" : "";
  const id = account.accountId || account.account_id;
  const profile = account.profileId || account.profile_id;
  const workspace = profile && shortId(String(profile));
  return {
    name, label, workspace,
    summary: [name, label, workspace].filter(Boolean).join(" · "),
    detail: [name, label, id && "账号 ID " + id, profile && "工作区 " + profile].filter(Boolean).join(" · "),
  };
}

function makeRow(item, backup, accounts, index) {
  const action = backup
    ? item.kind || (item.contextFileCount ? "account-import" : "index-mirror")
    : item.automatic && (!item.operation || item.operation === "sync") ? "auto" : item.operation || "sync";
  const result = backup ? (item.restoreError ? "invalid" : item.integrity) : item.status;
  const kinds = backup ? snapshots : tasks;
  const statuses = backup ? integrity : outcomes;
  const kind = Object.prototype.hasOwnProperty.call(kinds, action) ? action : "other";
  const status = Object.prototype.hasOwnProperty.call(statuses, result) ? result : "unknown";
  const [title, Icon] = kinds[kind] || [backup ? "其他备份" : "其他任务", History];
  const [label, StatusIcon] = statuses[status] || ["未记录", CircleHelp];
  const mode = item.mode === "mirror" ? "镜像" : item.mode === "merge" ? "合并" : "";
  const exported = kind === "export" && status === "success";
  const canDownload = exported && item.downloadAvailable !== false &&
    /^\/api\/packages\/[a-f0-9]{32}\.crsync$/.test(item.downloadUrl);
  const from = identity(!backup && kind !== "restore" && kind !== "check" && item.source, accounts);
  const to = identity(item.target, accounts);
  const stamp = item.completedAt || item.createdAt || item.startedAt;
  const date = stamp && Number.isFinite(Date.parse(stamp)) ? new Date(stamp) : null;
  const heading = dayHeading(date);
  const timestamp = date && fullDate.format(date);
  const search = [
    title, label, mode, from.detail, to.detail,
    item.error, item.warning, item.restoreError, item.id, item.jobId, item.backupId,
    item.backup, item.path, item.packagePath, timestamp, heading, date && calendarDate(date), date && day.format(date),
  ].filter(Boolean).join(" ").toLowerCase();
  return {
    item, id: item.jobId || item.id || String(index), backup, kind, title, Icon, status, label, StatusIcon,
    from, to, mode, date, heading, timestamp, exported, canDownload, search,
  };
}

function groupRows(rows, filters) {
  const terms = filters.query.toLowerCase().trim().split(/\s+/);
  const groups = new Map();
  for (const row of rows) {
    if (filters.kind && row.kind !== filters.kind) continue;
    if (filters.status && row.status !== filters.status) continue;
    if (!terms.every((term) => row.search.includes(term))) continue;
    if (!groups.has(row.heading)) groups.set(row.heading, []);
    groups.get(row.heading).push(row);
  }
  return Array.from(groups.values());
}

function Filter({ name, label, options, filters, change }) {
  return (
    <div className="journal-select">
      <select value={filters[name]} aria-label={label} onChange={(e) => change({ [name]: e.target.value })}>
        <option value="">{label}</option>
        {Object.entries(options).map(([value, [text]]) => <option key={value} value={value}>{text}</option>)}
      </select>
      <ChevronDown size={14} aria-hidden="true" />
    </div>
  );
}

function Counts({ counts }) {
  return (
    <span className="journal-counts">
      <span className="journal-added">新增 {counts.added ?? 0}</span>
      <span className="journal-updated">更新 {counts.updated ?? 0}</span>
      <span className="journal-deleted">删除 {counts.deleted ?? 0}</span>
      {counts.retained > 0 && <span>保留 {counts.retained}</span>}
    </span>
  );
}

function Description({ row }) {
  const { item, backup, from, to } = row;
  if (row.kind === "cleanup") {
    const text = Number.isFinite(item.size) ? "副本大小 " + packageSize(item.size) : "本机迁移包";
    return <span className="journal-summary">{item.error || text}</span>;
  }
  if (backup) return <span className="journal-summary" title={to.detail}>{to.summary || "目标账号未记录"}</span>;
  if (from.name && to.name) {
    // Put the distinguishing field first so ellipses don't hide the direction.
    const name = (account) => {
      const prefix = from.label !== to.label ? account.label : account.workspace;
      return from.name === to.name && prefix ? prefix + " · " + account.name : account.name;
    };
    return (
      <span className="journal-route" title={from.summary + " → " + to.summary}>
        <span>{name(from)}</span>
        <ArrowRight size={13} aria-hidden="true" /><span className="visually-hidden">到</span>
        <span>{name(to)}</span>
      </span>
    );
  }
  return <span className="journal-summary">{from.name || to.name || item.error || "账号信息未记录"}</span>;
}

function Details({ row, backups, openBackup, onReveal }) {
  const { item, from, to, backup, status, kind, timestamp, exported, canDownload } = row;
  const associated = !backup && item.backup && backups.find((entry) => entry.path === item.backup);
  const original = kind === "restore" && item.backupId && backups.find((entry) => entry.id === item.backupId);
  const warning = item.warning || (status === "warning" && item.semanticSame && !item.exactSame
    ? "会话分支一致，Claude 刷新了本地元数据。" : "");
  const issue = item.restoreError || item.error || (status === "invalid" && "备份清单或文件不完整。");
  const context = item.context;
  const fields = [
    [backup ? "创建时间" : "任务时间", timestamp],
    ["来源账号", from.detail],
    [kind === "check" ? "检查账号" : "目标账号", to.detail],
    [kind === "cleanup" ? "副本大小" : "包大小", (exported || kind === "cleanup") && Number.isFinite(item.size) && packageSize(item.size)],
    ["分支更新", !backup && item.counts?.branchChanged > 0 && item.counts.branchChanged + " 个会话"],
    [kind === "check" ? "已查会话" : "会话数量", Number.isInteger(item.targetCountAfter) &&
      (Number.isInteger(item.targetCountBefore) ? item.targetCountBefore + " → " : "") + item.targetCountAfter],
    ["换号接续", Number.isInteger(context?.sourceCovered) && [
      `${context.sourceCovered} / ${item.sourceCount} 个来源入口`,
      context.keptNewer > 0 && `保留 ${context.keptNewer} 个较新目标`,
      context.continuedBranches > 0 && `${context.continuedBranches} 个已接续至后续分支`,
    ].filter(Boolean).join(" · ")],
    ["旧分支", Number.isInteger(context?.priorCount) && `${context.priorCount - context.priorUnavailable} / ${context.priorCount} 份可用`],
    ["项目目录", Number.isInteger(context?.missingProjectDirs) && [
      context.missingProjectDirs > 0 ? `${context.missingProjectDirs} 个在用目录不可用` : "未发现缺失的在用目录",
      context.missingArchivedDirs > 0 && `${context.missingArchivedDirs} 个归档目录不可用`,
    ].filter(Boolean).join(" · ")],
    ["记忆与指令", Number.isInteger(context?.sourceMemory) && `${context.verifiedMemory} / ${context.sourceMemory} 份内容未变`],
    ["关联数据", context && [
      Number.isInteger(context.projectCount) && context.projectCount + " 个项目",
      Number.isInteger(context.memoryFileCount) && context.memoryFileCount + " 个记忆文件",
      Number.isInteger(context.transcriptCount) && context.transcriptCount + " 份转录",
    ].filter(Boolean).join(" · ")],
    ["备份位置", backup && item.path],
    ["恢复来源", kind === "restore" && item.backupId],
    ["任务 ID", !backup && (item.jobId || item.id)],
  ];
  return (
    <div className="journal-details">
      {issue && <p className="journal-problem">{issue}</p>}
      {warning && <p className="journal-warning">{warning}</p>}
      {status === "legacy" && <p className="journal-warning">旧版备份没有逐文件校验值，恢复前请核对目标工作区。</p>}
      {status === "checksummed" && <p>恢复前会根据清单逐一校验备份文件。</p>}
      {backup && item.backupFileCount === 0 && <p className="journal-warning">恢复后，目标工作区的会话列表将为空。</p>}
      {exported && !canDownload && <p className="journal-warning">原迁移包不可下载，请重新导出。</p>}
      <dl>{fields.filter(([, value]) => value).map(([label, value]) => (
        <div key={label}><dt>{label}</dt><dd>{value}</dd></div>
      ))}</dl>
      {(associated || original || canDownload) && (
        <div className="journal-links">
          {original && <button type="button" className="secondary-button" onClick={() => openBackup(original.id)}>查看恢复来源</button>}
          {associated && <button type="button" className="secondary-button" onClick={() => openBackup(associated.id)}>
            <Archive size={14} />{kind === "restore" ? "查看恢复前备份" : "查看同步前备份"}
          </button>}
          {canDownload && <a className="secondary-button" href={item.downloadUrl} download><Download size={14} />下载迁移包</a>}
          {canDownload && item.packagePath && <button type="button" className="secondary-button" onClick={() => onReveal(item.packagePath)}>
            <FolderOpen size={14} />在 Finder 中显示
          </button>}
        </div>
      )}
    </div>
  );
}

function Record({ row, open, toggle, currentRef, busy, onRestore, onReveal, ...detailProps }) {
  const { item, backup, title, Icon, date, label, status, StatusIcon } = row;
  const detailsId = useId();
  const count = backup ? item.backupFileCount : item.targetCountAfter;
  return (
    <li className={"journal-row" + (open ? " is-open" : "")}>
      <button id={detailsId + "-label"} type="button" className="journal-toggle" onClick={toggle} ref={open ? currentRef : null}
        aria-expanded={open} aria-controls={open ? detailsId : undefined}>
        <span className="journal-icon"><Icon size={17} aria-hidden="true" /></span>
        <span className="journal-info">
          <strong>{title}{row.mode && <small>{row.mode}</small>}</strong>
          <Description row={row} />
        </span>
        <span className="journal-stat">
          {!backup && row.kind !== "check" && item.counts
            ? <Counts counts={item.counts} /> : Number.isInteger(count) && count + " 个会话"}
          {backup && item.contextFileCount > 0 && <span>{item.contextFileCount} 个上下文文件</span>}
          {row.exported && !row.canDownload && <span className="journal-warning">无法下载</span>}
        </span>
        <span className={"journal-status journal-" + status}><StatusIcon aria-hidden="true" size={14} />{label}</span>
        <time dateTime={date?.toISOString()} title={row.timestamp || undefined}>{date ? time.format(date) : "—"}</time>
        <ChevronDown className="journal-chevron" size={16} aria-hidden="true" />
      </button>
      {backup && (
        <div className="journal-actions">
          <button type="button" className="icon-button" aria-label="在 Finder 中显示" title="在 Finder 中显示"
            aria-describedby={detailsId + "-label"} disabled={!item.path} onClick={() => onReveal(item.path)}><FolderOpen size={16} /></button>
          <button type="button" className="secondary-button" disabled={busy || status === "invalid" || !item.id}
            aria-describedby={detailsId + "-label"} title={item.restoreError || undefined} onClick={() => onRestore(item)}>
            <ArchiveRestore size={14} aria-hidden="true" />恢复
          </button>
        </div>
      )}
      {open && <div id={detailsId} className="journal-expanded"><Details row={row} {...detailProps} onReveal={onReveal} /></div>}
    </li>
  );
}

export default function HistoryView({ data, accounts, onReveal, onRestore, busy, initialEventId, onClearInitialEvent }) {
  const [tab, setTab] = useState("events");
  const [criteria, setCriteria] = useState({ events: noFilters, backups: noFilters });
  const [opened, setOpened] = useState({});
  const [jump, setJump] = useState(null);
  const current = useRef(null);
  const handled = useRef(null);
  const search = useRef(null);
  const backup = tab === "backups";
  const filters = criteria[tab];
  const change = (patch) => setCriteria((prev) => ({ ...prev, [tab]: { ...prev[tab], ...patch } }));
  const reset = () => { change(noFilters); search.current.focus(); };
  const rows = useMemo(() => (data?.[tab] || [])
    .map((item, index) => makeRow(item, backup, accounts, index))
    .sort((a, b) => b.date - a.date), [data, accounts, tab, backup]);
  const groups = useMemo(() => groupRows(rows, filters), [rows, filters]);

  const goTo = (scope, id) => {
    setTab(scope);
    setCriteria((prev) => ({ ...prev, [scope]: noFilters }));
    setOpened((prev) => ({ ...prev, [scope]: id }));
    setJump({ scope, id });
  };
  useEffect(() => {
    if (!initialEventId) handled.current = null;
    if (!data || !initialEventId || handled.current === initialEventId) return;
    handled.current = initialEventId;
    const event = data.events.find((item) => item.jobId === initialEventId || item.id === initialEventId);
    if (event) goTo("events", event.jobId || event.id);
    onClearInitialEvent?.();
  }, [initialEventId, data, onClearInitialEvent]);

  useEffect(() => {
    if (!jump) return;
    const frame = requestAnimationFrame(() => {
      current.current?.focus({ preventScroll: true });
      current.current?.scrollIntoView({ block: "center" });
      setJump(null);
    });
    return () => cancelAnimationFrame(frame);
  }, [jump]);

  if (!data) return <div className="loading-block" role="status"><LoaderCircle className="spin" size={18} />读取运行记录</div>;

  const EmptyIcon = rows.length ? Search : backup ? Archive : History;
  const count = groups.reduce((total, group) => total + group.length, 0);
  const filtered = Boolean(filters.kind || filters.status || filters.query.trim());
  const placeholder = backup ? "搜索账号、日期或备份" : "搜索账号、日期或错误";
  return (
    <div className="journal">
      <div className="journal-toolbar">
        <div className="journal-switch" role="group" aria-label="记录类别">
          <button type="button" aria-pressed={!backup} onClick={() => setTab("events")}>
            <History size={15} aria-hidden="true" />最近任务<span>{data.events.length}</span>
          </button>
          <button type="button" aria-pressed={backup} onClick={() => setTab("backups")}>
            <Archive size={15} aria-hidden="true" />本机备份<span>{data.backups.length}</span>
          </button>
        </div>
        <div className="journal-tools">
          <Filter name="kind" label="全部类型" options={backup ? snapshots : tasks} filters={filters} change={change} />
          <Filter name="status" label="全部状态" options={backup ? integrity : outcomes} filters={filters} change={change} />
          <div className="journal-search">
            <Search size={15} aria-hidden="true" />
            <input ref={search} value={filters.query} aria-label={placeholder} placeholder={placeholder}
              onChange={(e) => change({ query: e.target.value })}
              onKeyDown={(e) => { if (e.key === "Escape" && !e.nativeEvent.isComposing) change({ query: "" }); }} />
            {filters.query && <button className="icon-button" type="button" aria-label="清除搜索"
              onClick={() => { change({ query: "" }); search.current.focus(); }}><X size={13} /></button>}
          </div>
        </div>
      </div>
      <div className={filtered && count ? "journal-results" : "visually-hidden"}>
        <span role="status">找到 {count} 条{backup ? "备份" : "任务"}记录</span>
        {filtered && count > 0 && <button type="button" onClick={reset}>清除筛选</button>}
      </div>
      <div className="journal-list">
        {groups.map((group) => (
          <section key={group[0].heading}>
            <h2>{group[0].heading}<span>{group.length} 项</span></h2>
            <ul>{group.map((row) => (
              <Record key={row.id} row={row} open={opened[tab] === row.id} currentRef={current}
                toggle={() => setOpened({ ...opened, [tab]: opened[tab] === row.id ? null : row.id })}
                backups={data.backups} onReveal={onReveal} onRestore={onRestore} busy={busy}
                openBackup={(id) => goTo("backups", id)} />
            ))}</ul>
          </section>
        ))}
        {!count && (
          <div className="empty-state">
            <span className="empty-icon"><EmptyIcon size={20} aria-hidden="true" /></span>
            <strong>{rows.length ? "没有匹配的记录" : backup ? "尚无备份" : "尚无运行记录"}</strong>
            {rows.length ? (
              <button className="secondary-button" type="button" onClick={reset}>清除筛选</button>
            ) : <span>{backup ? "同步或恢复前，目标账号的原有记录会保存在这里。" : "任务结束后，可在此查看结果和详细信息。"}</span>}
          </div>
        )}
      </div>
    </div>
  );
}

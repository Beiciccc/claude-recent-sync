import { AlertCircle, ChevronDown, Folder, ListFilter, Search, X } from "lucide-react";
import { useMemo, useRef, useState } from "react";
import { formatBytes, formatRelative } from "./format.js";
import { scopeMatches, scopeRows, scopeSummary, toggleScope, toScope } from "./scope.js";
import { Dialog, IconButton } from "./ui";
import "./scope.css";

const PAGE = 50;
const defaults = { query: "", project: "", sort: "active", onlySelected: false };
const issues = {
  invalid_index: "索引无效", missing_transcript: "转录缺失", empty: "转录为空",
  record_too_large: "单行过长", unreadable: "无法读取", changed: "检查时有变更",
};

export default function ScopeDialog({ snapshot, onClose, onApply }) {
  const { sourceSessions: sessions, selectedIndexes } = snapshot;
  const rows = useMemo(() => scopeRows(sessions), [sessions]);
  const newer = useMemo(() => new Set(snapshot.plan.sessions.filter((entry) => entry.targetAhead)
    .map((entry) => entry.indexName)), [snapshot.plan]);
  const newerRows = rows.filter((row) => newer.has(row.indexName));
  const projects = useMemo(() => [...new Set(rows.map((row) => row.cwd).filter(Boolean))]
    .sort((a, b) => a.localeCompare(b, "zh-CN")), [rows]);
  const [selected, setSelected] = useState(() => {
    const previouslySelected = selectedIndexes && new Set(selectedIndexes);
    const candidates = previouslySelected ? rows.filter((row) => previouslySelected.has(row.indexName)) : rows;
    return toggleScope(new Set(), candidates, true);
  });
  const [filters, setFilters] = useState(defaults);
  const [limit, setLimit] = useState(PAGE);
  const [anchor, setAnchor] = useState(null);
  const list = useRef(null);
  const { bytes, projects: totalProjects } = useMemo(() => scopeSummary(rows, selected), [rows, selected]);
  const matches = useMemo(() => scopeMatches(rows, filters, selected), [rows, filters, selected]);
  const available = matches.filter((row) => !row.invalid);
  const marked = available.filter((row) => selected.has(row.indexName)).length;
  const allShown = marked > 0 && marked === available.length;
  const partial = selected.size !== rows.length;
  const disabled = rows.length - rows.filter((row) => !row.invalid).length;
  function change(values) {
    setFilters((old) => ({ ...old, ...values }));
    setLimit(PAGE);
    setAnchor(null);
    if (list.current) list.current.scrollTop = 0;
  }
  function toggle(row, index, checked, range) {
    const from = anchor && matches.findIndex((item) => item.indexName === anchor);
    const affected = range && from != null && from >= 0 ?
      matches.slice(Math.min(from,index), Math.max(from,index) + 1) : [row];
    setSelected((old) => toggleScope(old, affected, checked));
    setAnchor(row.indexName);
  }
  return <Dialog title="选择来源会话" name="scope-dialog" onClose={onClose}>
    <p className="scope-subtitle">{snapshot.source.displayName} · {snapshot.source.profileId} · 共 {rows.length} 个会话</p>
    <div className="scope-tools">
      <label className="scope-search">
        <Search size={15} />
        <input type="search" aria-label="搜索来源会话" data-autofocus autoComplete="off" placeholder="搜索标题、目录或索引名"
          value={filters.query} onChange={(e) => change({ query: e.target.value })} />
        {filters.query && <IconButton label="清空会话搜索" onClick={() => change({ query: "" })}><X size={14} /></IconButton>}
      </label>
      <label className="scope-menu"><Folder size={14} /><span>{filters.project?.split("/").pop() || "全部项目"}</span><ChevronDown size={13} />
        <select aria-label="筛选来源项目" value={filters.project} onChange={(e) => change({ project: e.target.value })}>
          <option value="">全部项目</option>
          {projects.map((project) => <option value={project} key={project}>{project}</option>)}
        </select>
      </label>
      <label className="scope-menu"><ListFilter size={14} /><span>{filters.sort === "active" ? "最近活动" : "转录大小"}</span><ChevronDown size={13} />
        <select aria-label="来源会话排序" value={filters.sort} onChange={(e) => change({ sort: e.target.value })}>
          <option value="active">最近活动</option><option value="size">转录大小</option>
        </select>
      </label>
    </div>
    <div className="scope-bulk">
      <label><input type="checkbox" disabled={!available.length} checked={allShown}
        ref={(el) => { if (el) el.indeterminate = marked > 0 && !allShown; }}
        onChange={(e) => {
          setSelected(toggleScope(selected, available, e.target.checked));
          setAnchor(null);
        }} />选择匹配项（{available.length}）</label>
      {newerRows.length > 0 && <button type="button" disabled={!newerRows.some((row) => selected.has(row.indexName))}
        onClick={() => { setSelected(toggleScope(selected, newerRows, false)); setAnchor(null); }}>
        跳过目标较新的 {newerRows.length} 个
      </button>}
      <button type="button" aria-pressed={filters.onlySelected}
        onClick={() => change({ onlySelected: !filters.onlySelected })}>只看已选</button>
      <button type="button" disabled={!selected.size} onClick={() => { setSelected(new Set()); setAnchor(null); }}>清空选择</button>
    </div>
    <div className="scope-list" ref={list} role="group" aria-label="可选会话">
      {matches.slice(0, limit).map((row, index) => (
        <label key={row.indexName} className={row.invalid ? "scope-invalid" : ""}>
          <input type="checkbox" disabled={row.invalid} checked={selected.has(row.indexName)}
            onChange={(e) => toggle(row, index, e.target.checked, e.nativeEvent.shiftKey)} />
          <span className="scope-text">
            <strong title={row.label}>{row.label}</strong>
            <span title={row.cwd}>{row.cwd || row.indexName}</span>
          </span>
          <span className="scope-meta">{newer.has(row.indexName) && <em>目标进度较新</em>}{row.invalid ? issues[row.issue] || "转录异常" : formatBytes(row.transcriptBytes)}
            <span>{formatRelative(row.lastActivityAtIso)}</span></span>
        </label>))}
      {matches.length > limit && <button type="button" className="scope-more"
        onClick={() => setLimit(limit + PAGE)}>显示接下来的 {Math.min(PAGE, matches.length - limit)} 个会话</button>}
      {!matches.length && <div className="scope-none">没有匹配的会话 <button type="button" onClick={() => change(defaults)}>重置筛选</button></div>}
    </div>
    <div className="scope-notes">
      <strong aria-live="polite">已选 {selected.size} 个会话 · {totalProjects} 个项目 · 主转录约 {formatBytes(bytes)}</strong>
      {disabled > 0 && <span className="scope-warning"><AlertCircle size={14} />{disabled} 个异常会话已排除，请在工作区检查中查看原因。</span>}
      <span>{partial ? "只合并已选会话，未选中的目标入口保持不变。" : "全部会话都将参与比较。"}
        导出还会包含关联分支、附件和所选项目的共享记忆。</span>
    </div>
    <div className="dialog-actions">
      <button type="button" className="secondary-button" onClick={onClose}>取消</button>
      <button type="button" className="primary-button" disabled={!selected.size} onClick={() => onApply(toScope(selected, sessions))}>应用范围</button>
    </div>
  </Dialog>;
}

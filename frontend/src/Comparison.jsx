import {
  ArrowDownWideNarrow, Check, ChevronDown, ChevronLeft, ChevronRight, Copy, FileCheck2, Folder,
  GitBranch, Library, ListFilter, LoaderCircle, Search, X,
} from "lucide-react";
import { useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import {
  filterRows, indexRows, memoryScope, pageSize, sessionFields, sessionTitle, statusLabels,
} from "./comparisonData";
import "./comparison.css";

const tabs = [
  { id: "sessions", label: "会话比较", icon: FileCheck2 },
  { id: "memory", label: "记忆比较", icon: Library },
];
const defaults = { kind: "all", sort: "default", search: "", page: 1 };
const initialView = { tab: "sessions", sessions: defaults, memory: defaults };
const empty = [];
const shortTime = new Intl.DateTimeFormat("zh-CN", {
  month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});
const fullTime = new Intl.DateTimeFormat("zh-CN", {
  year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit",
  hourCycle: "h23", fractionalSecondDigits: 3,
});

function time(value, format) {
  const stamp = Date.parse(value);
  return Number.isFinite(stamp) ? format.format(stamp) : "—";
}

function bytes(size) {
  if (!Number.isFinite(size)) return "—";
  if (size < 1024) return `${size} B`;
  if (size < 1024 ** 2) return `${(size / 1024).toFixed(1)} KB`;
  return `${(size / 1024 ** 2).toFixed(1)} MB`;
}

function Status({ row }) {
  const kind = row.branchChanged ? "branchChanged" : row.kind;
  return (
    <span className="cmp-status" data-kind={kind}>
      {kind === "branchChanged" && <GitBranch size={12} aria-hidden="true" />}
      {statusLabels[kind]}
    </span>
  );
}

function Side({ record, label }) {
  const branch = typeof record?.cliSessionId === "string" ? record.cliSessionId : "";
  return (
    <span className="cmp-side">
      <span className="cmp-side-label">{label}</span>
      {!record || record.invalid ? <span className="cmp-absent">{record ? "索引无效" : "无此会话"}</span> : (
        <>
          <span className="cmp-activity">
            <span>{Number.isInteger(record.completedTurns) ? record.completedTurns : 0} 轮</span>
            <span>{time(record.lastActivityAtIso, shortTime)}</span>
          </span>
          <code title={branch}>{branch.length > 12 ? branch.slice(0, 8) + "…" : branch || "分支未知"}</code>
        </>
      )}
    </span>
  );
}

function RowSummary({ row, memory }) {
  const record = row.source || row.target;
  const title = memory ? row.path.split("/").pop() : sessionTitle(record);
  const dir = memory ? row.path.slice(0, -(title.length + 1)) : record?.cwd || record?.originCwd;
  const path = typeof dir === "string" && dir ? dir : memory ? "全局目录" : "未记录目录";
  return (
    <summary className="cmp-grid">
      <Status row={row} />
      <span className="cmp-identity">
        <strong title={title}>{title}</strong>
        <span title={path}><Folder size={13} aria-hidden="true" /><span className="cmp-path"><bdi dir="ltr">{path}</bdi></span></span>
      </span>
      {memory ? (
        <>
          <span className="cmp-scope">{memoryScope(row)}</span>
          <span className="cmp-size">{bytes(row.size)}</span>
        </>
      ) : (
        <>
          <Side record={row.source} label="来源" />
          <Side record={row.target} label="目标" />
        </>
      )}
      <ChevronRight className="cmp-chevron" size={15} aria-hidden="true" />
    </summary>
  );
}

function FieldValue({ record, name }) {
  const value = record?.[name];
  if (value == null || value === "") return "—";
  if (name === "title") return sessionTitle(record);
  if (name === "isArchived") return value ? "已归档" : "未归档";
  if (name.endsWith("At")) return time(record[name + "Iso"], fullTime);
  if (typeof value !== "string" && typeof value !== "number") return "—";
  return typeof value === "string" ? <code>{value}</code> : value;
}

const sessionActions = {
  added: "将此会话加入目标账号。",
  deleted: "此会话仅在目标账号中，镜像后将从目标会话列表移除。",
  retained: "此会话仅在目标账号中，同步后仍会保留。",
  updated: "目标会话索引将更新为来源记录。",
  branchChanged: "目标会话将改用来源的对话分支。同步前请先结束正在运行的会话。",
  unchanged: "两端的会话索引一致。",
};
const memoryActions = {
  added: "将在本机创建此记忆文件。",
  updated: "迁移包中的文件将覆盖本机同名文件。",
  deleted: "此文件仅在目标项目中，导入时将删除。",
  unchanged: "本机文件与迁移包中的内容一致。",
  shared: "本机账号共用此文件。同步会话索引时不会覆盖它。",
};

function RowDetails({ row, memory }) {
  const [copied, setCopied] = useState("");
  const [showAll, setShowAll] = useState(false);
  const name = memory ? row.path : row.indexName;
  const fields = memory ? [] : sessionFields(row);
  const differences = fields.filter((field) => field.changed);
  const hasOtherFields = differences.length > 0 && differences.length < fields.length;
  const visibleFields = hasOtherFields && !showAll ? differences : fields;
  const action = memory ? memoryActions[row.kind] : sessionActions[row.branchChanged ? "branchChanged" : row.kind];
  const sides = ["source", "target"].filter((side) => row[side]);
  async function copy() {
    try {
      await navigator.clipboard.writeText(name);
      setCopied("已复制");
    } catch {
      setCopied("请选中文字手动复制");
    }
  }
  return (
    <div className="cmp-details">
      <div className="cmp-impact">
        <span>
          {action}
          {!memory && row.kind === "updated" && !differences.length && "下方常用字段一致，差异位于其他索引数据中。"}
        </span>
        {hasOtherFields && (
          <button type="button" aria-expanded={showAll} onClick={() => setShowAll(!showAll)}>
            {showAll ? "仅看变更字段" : "显示全部字段"}<ChevronDown size={13} aria-hidden="true" />
          </button>
        )}
      </div>
      {fields.length > 0 && (
        <table aria-label="会话字段比较">
          <thead>
            <tr>
              <th scope="col">字段</th>
              {sides.map((side) => <th key={side} scope="col">{side === "source" ? "来源记录" : "目标记录"}</th>)}
            </tr>
          </thead>
          <tbody>
            {visibleFields.map(({ key, label, changed }) => (
              <tr key={key} className={changed ? "cmp-difference" : ""}>
                <th scope="row">{label}{changed && <span>有变更</span>}</th>
                {sides.map((side) => <td key={side}><FieldValue record={row[side]} name={key} /></td>)}
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <div className="cmp-metadata">
        <span>{memory ? "相对路径" : "索引文件"}</span>
        <code>{name}</code>
        <button type="button" onClick={copy}>
          {copied === "已复制" ? <Check size={13} aria-hidden="true" /> : <Copy size={13} aria-hidden="true" />}
          <span aria-live="polite">{copied || (memory ? "复制路径" : "复制文件名")}</span>
        </button>
      </div>
      {memory && row.currentSha256 && (
        <div className="cmp-metadata"><span>本机 SHA-256</span><code>{row.currentSha256}</code></div>
      )}
    </div>
  );
}

function ComparisonRow({ row, memory }) {
  const [open, setOpen] = useState(false);
  return (
    <details onToggle={(event) => setOpen(event.currentTarget.open)}>
      <RowSummary row={row} memory={memory} />
      {open && <RowDetails row={row} memory={memory} />}
    </details>
  );
}

function FilterBar({ result, options, change, memory, available }) {
  const { counts } = result;
  const kinds = Object.keys(statusLabels).filter((key) => {
    if (key === "all" || key === options.kind) return true;
    if (key === "changed") return available ? ["added", "updated", "deleted"].some((kind) => available[kind]) : counts.changed;
    return available?.[key] || counts[key];
  });
  return (
    <div className="cmp-toolbar">
      <div className="cmp-filters" role="group" aria-label="按状态筛选">
        {kinds.map((kind) => (
          <button type="button" key={kind} aria-pressed={options.kind === kind} onClick={() => change({ kind })}
            title={kind === "branchChanged" ? "仅查看更新中切换了对话分支的会话" : undefined}>
            {kind === "branchChanged" && <GitBranch size={13} aria-hidden="true" />}
            {statusLabels[kind]}<span>{counts[kind]}</span>
          </button>
        ))}
      </div>
      <label className="cmp-select cmp-compact">
        <ListFilter size={14} aria-hidden="true" />
        <select aria-label="按状态筛选" value={options.kind} onChange={(event) => change({ kind: event.target.value })}>
          {kinds.map((kind) => <option key={kind} value={kind}>{statusLabels[kind]} {counts[kind]}</option>)}
        </select>
        <ChevronDown size={13} aria-hidden="true" />
      </label>
      <label className="cmp-select">
        <ArrowDownWideNarrow size={14} aria-hidden="true" />
        <select aria-label="排序方式" value={options.sort} onChange={(event) => change({ sort: event.target.value })}>
          <option value="default">{memory ? "文件路径" : "最近活动"}</option>
          <option value="changes">变更优先</option>
          <option value={memory ? "size" : "title"}>{memory ? "文件大小" : "会话标题"}</option>
        </select>
        <ChevronDown size={13} aria-hidden="true" />
      </label>
    </div>
  );
}

function Pagination({ result, onPage }) {
  const { current, pages } = result;
  if (pages < 2) return null;
  function jump(event) {
    event.preventDefault();
    onPage(Number(event.currentTarget.elements.page.value));
  }
  return (
    <form className="cmp-pages" aria-label="比较结果分页" onSubmit={jump}>
      <button type="button" aria-label="上一页" disabled={current === 1} onClick={() => onPage(current - 1)}>
        <ChevronLeft size={15} aria-hidden="true" />
      </button>
      {pages > 5 ? (
        <>
          <input key={current} name="page" type="number" inputMode="numeric" min={1} max={pages} required
            aria-label="跳转页码" defaultValue={current} onFocus={(event) => event.target.select()} />
          <span> / {pages}</span>
          <button type="submit">跳转</button>
        </>
      ) : <span>{current} / {pages}</span>}
      <button type="button" aria-label="下一页" disabled={current === pages} onClick={() => onPage(current + 1)}>
        <ChevronRight size={15} aria-hidden="true" />
      </button>
    </form>
  );
}

export default function Comparison({ snapshot, loading, focusFilter }) {
  const [view, setView] = useState(initialView);
  const base = useId();
  const buttons = useRef({});
  const searchInput = useRef(null);
  const { tab } = view;
  const options = view[tab];
  const memory = tab === "memory";
  const data = { sessions: snapshot.plan?.sessions || empty, memory: snapshot.memoryPlan?.files || empty };
  const rows = data[tab];
  const index = useMemo(() => indexRows(rows, memory), [rows, memory]);
  const result = useMemo(() => filterRows(index, options), [index, options]);
  const filtered = options.kind !== "all" || Boolean(options.search.trim());
  const pair = JSON.stringify([snapshot.source, snapshot.target].map((side) => [
    side?.accountKey || side?.accountId, side?.profileId,
  ]));

  function change(patch) {
    setView((current) => ({ ...current, [tab]: { ...current[tab], page: 1, ...patch } }));
  }
  function focusTab(id) {
    buttons.current[id]?.focus({ preventScroll: true });
    buttons.current[id]?.scrollIntoView({ block: "start" });
  }
  function keyTab(event) {
    const other = memory ? "sessions" : "memory";
    const keys = { Home: "sessions", End: "memory", ArrowLeft: other, ArrowRight: other };
    const next = keys[event.key];
    if (!next) return;
    event.preventDefault();
    setView({ ...view, tab: next });
    buttons.current[next]?.focus();
  }

  useLayoutEffect(() => { setView(initialView); }, [pair]);

  // Each click on a summary sends a fresh command, including repeated clicks on the same status.
  useLayoutEffect(() => {
    if (!focusFilter) return;
    const next = focusFilter.tab === "memory" ? "memory" : "sessions";
    const kind = Object.prototype.hasOwnProperty.call(statusLabels, focusFilter.kind) ? focusFilter.kind : "all";
    setView((current) => ({ ...current, tab: next, [next]: { ...defaults, kind } }));
    focusTab(next);
  }, [focusFilter]);

  const start = (result.current - 1) * pageSize + 1;
  const range = result.pages > 1 ? `${start}–${start + result.rows.length - 1} / ` : "";
  return (
    <section className="crs-compare" aria-label="差异比较" aria-busy={Boolean(loading)}>
      <div className="cmp-head">
        <div role="tablist" aria-label="比较内容" onKeyDown={keyTab}>
          {tabs.map(({ id, label, icon: Icon }) => (
            <button type="button" role="tab" key={id} id={base + id} aria-selected={tab === id}
              aria-controls={base + id + "-panel"} tabIndex={tab === id ? 0 : -1}
              ref={(node) => { buttons.current[id] = node; }} onClick={() => setView({ ...view, tab: id })}>
              <Icon size={16} aria-hidden="true" />{label}<span>{data[id].length}</span>
            </button>
          ))}
        </div>
        <div className="cmp-search">
          <Search size={15} aria-hidden="true" />
          <input type="search" value={options.search} ref={searchInput} autoComplete="off"
            placeholder={memory ? "搜索文件名、路径或范围" : "搜索会话、项目路径或 ID"}
            aria-label={memory ? "搜索记忆文件或路径" : "搜索会话或目录"}
            onChange={(event) => change({ search: event.target.value })} />
          {options.search && (
            <button type="button" aria-label="清除搜索" onClick={() => { change({ search: "" }); searchInput.current.focus(); }}>
              <X size={14} aria-hidden="true" />
            </button>
          )}
        </div>
      </div>
      {tabs.map(({ id }) => (
        <div key={id} role="tabpanel" id={base + id + "-panel"} aria-labelledby={base + id} hidden={tab !== id}>
          {tab === id && (loading ? (
            <div className="cmp-blank" role="status"><LoaderCircle size={20} className="spin" aria-hidden="true" />正在更新比较结果</div>
          ) : (
            <>
              <FilterBar result={result} options={options} change={change} memory={memory}
                available={memory ? snapshot.memoryPlan?.counts : snapshot.plan?.counts} />
              <div className={filtered ? "cmp-hint" : "visually-hidden"}>
                <span role="status">{range}{result.total} {memory ? "个文件" : "个会话"}</span>
                <span>搜索和筛选不会改变同步范围</span>
              </div>
              {result.total > 0 ? (
                <div className={memory ? "cmp-memory" : "cmp-sessions"} key={snapshot.planId}>
                  <div className="cmp-grid cmp-columns" aria-hidden="true">
                    <span>状态</span><span>{memory ? "记忆文件" : "会话与项目"}</span>
                    <span>{memory ? "范围" : "来源记录"}</span><span>{memory ? "大小" : "目标记录"}</span>
                  </div>
                  {result.rows.map((row) => <ComparisonRow row={row} key={memory ? row.path : row.indexName} memory={memory} />)}
                </div>
              ) : (
                <div className="cmp-blank">
                  {filtered ? (
                    <>
                      <Search size={20} aria-hidden="true" />
                      {memory ? "没有匹配的记忆文件" : "没有匹配的会话"}
                      <button type="button" onClick={() => { change(defaults); searchInput.current.focus(); }}>清除搜索与筛选</button>
                    </>
                  ) : memory ? <><Library size={20} aria-hidden="true" />没有关联的记忆文件</> : <><FileCheck2 size={20} aria-hidden="true" />两端都还没有会话</>}
                </div>
              )}
              <Pagination result={result} onPage={(page) => { change({ page }); focusTab(tab); }} />
            </>
          ))}
        </div>
      ))}
    </section>
  );
}

import {
  AlertTriangle, ArrowDownWideNarrow, Check, ChevronDown, ChevronLeft, ChevronRight, Copy, FileCheck2, Folder,
  GitBranch, Info, Library, ListFilter, LoaderCircle, Paperclip, Search, X,
} from "lucide-react";
import { useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import {
  fileCategory, filterRows, indexRows, pageSize, payloadCategories, sessionFields, sessionTitle, statusLabels,
} from "./comparisonData";
import "./comparison.css";

const localTabs = [
  {
    id: "sessions", label: "会话比较", icon: FileCheck2, search: "搜索会话或目录",
    placeholder: "搜索会话、项目路径或 ID", columns: ["会话与项目", "来源记录", "目标记录"], item: "会话",
  },
  {
    id: "memory", label: "记忆比较", icon: Library, search: "搜索记忆文件或路径",
    placeholder: "搜索文件名、路径或范围", columns: ["记忆文件", "范围", "大小"], item: "记忆文件",
  },
];
const packageTabs = [
  ...localTabs,
  {
    id: "payload", label: "转录与附件", icon: Paperclip, search: "搜索转录、附件或文件历史",
    placeholder: "搜索文件名、路径或类型", columns: ["文件与目录", "类型", "大小"], item: "文件",
  },
];
const defaults = { kind: "all", sort: "default", search: "", page: 1, category: "" };
const initialView = { tab: "sessions", sessions: defaults, memory: defaults, payload: defaults };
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
  if (size < 1024 ** 3) return `${(size / 1024 ** 2).toFixed(1)} MB`;
  return `${(size / 1024 ** 3).toFixed(1)} GB`;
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

function RowSummary({ row, tab }) {
  const file = tab !== "sessions";
  const record = row.source || row.target;
  const title = file ? row.path.split("/").pop() : sessionTitle(record);
  const dir = file ? row.path.slice(0, -(title.length + 1)) : record?.cwd || record?.originCwd;
  const path = typeof dir === "string" && dir ? dir : tab === "memory" ? "全局目录" : "未记录目录";
  return (
    <summary className="cmp-grid">
      <Status row={row} />
      <span className="cmp-identity">
        <span className="cmp-name">
          <strong title={title}>{title}</strong>
          {row.sharedBy > 0 && <span className="cmp-ahead"><AlertTriangle size={13} aria-hidden="true" />其他工作区也在用</span>}
          {row.retainedMissing && <span className="cmp-ahead"><AlertTriangle size={13} aria-hidden="true" />转录未定位</span>}
          {row.targetAhead && (
            <span className="cmp-ahead"><AlertTriangle size={13} aria-hidden="true" />目标进度较新</span>
          )}
        </span>
        <span title={path}><Folder size={13} aria-hidden="true" /><span className="cmp-path"><bdi dir="ltr">{path}</bdi></span></span>
      </span>
      {file ? (
        <>
          <span className="cmp-scope">{fileCategory(row, tab)}</span>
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
const payloadActions = {
  added: "将在本机写入迁移包中的文件。",
  updated: "迁移包将覆盖本机相同路径的文件。",
  unchanged: "本机文件与迁移包中的内容一致。",
};
const actions = { sessions: sessionActions, memory: memoryActions, payload: payloadActions };

function RowDetails({ row, tab }) {
  const [copied, setCopied] = useState("");
  const [showAll, setShowAll] = useState(false);
  const file = tab !== "sessions";
  const name = file ? row.path : row.indexName;
  const fields = file ? [] : sessionFields(row);
  const differences = fields.filter((field) => field.changed);
  const hasOtherFields = differences.length > 0 && differences.length < fields.length;
  const visibleFields = hasOtherFields && !showAll ? differences : fields;
  const action = actions[tab][row.branchChanged ? "branchChanged" : row.kind];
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
          {file && row.kind === "updated" && Number.isFinite(row.currentSize) &&
            ` 目前 ${bytes(row.currentSize)}，写入后 ${bytes(row.size)}。`}
          {row.sharedBy > 0 && ` 还会影响 ${row.sharedBy} 个使用此转录的工作区。`}
          {row.retainedMissing && "这个目标入口暂时找不到唯一转录，合并不会修复其关联。"}
          {row.targetAhead && "覆盖前请核对两端的对话轮数与最近活动时间。"}
          {!file && row.kind === "updated" && !differences.length && "下方常用字段一致，差异位于其他索引数据中。"}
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
        <span>{file ? "相对路径" : "索引文件"}</span>
        <code>{name}</code>
        <button type="button" onClick={copy}>
          {copied === "已复制" ? <Check size={13} aria-hidden="true" /> : <Copy size={13} aria-hidden="true" />}
          <span aria-live="polite">{copied || (file ? "复制路径" : "复制文件名")}</span>
        </button>
      </div>
      {file && row.currentSha256 && (
        <div className="cmp-metadata"><span>本机 SHA-256</span><code>{row.currentSha256}</code></div>
      )}
    </div>
  );
}

function ComparisonRow({ row, tab }) {
  const [open, setOpen] = useState(false);
  return (
    <details onToggle={(event) => setOpen(event.currentTarget.open)}>
      <RowSummary row={row} tab={tab} />
      {open && <RowDetails row={row} tab={tab} />}
    </details>
  );
}

function FilterBar({ result, options, change, file, available }) {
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
            {kind === "targetAhead" && <AlertTriangle size={13} aria-hidden="true" />}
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
          <option value="default">{file ? "文件路径" : "最近活动"}</option>
          <option value="changes">变更优先</option>
          <option value={file ? "size" : "title"}>{file ? "文件大小" : "会话标题"}</option>
        </select>
        <ChevronDown size={13} aria-hidden="true" />
      </label>
    </div>
  );
}

function PayloadScope({ category, change }) {
  return (
    <div className="cmp-payload-scope">
      <span><Info size={14} aria-hidden="true" />这些文件由本机账号共用，更新后也会影响其他账号。</span>
      <label className="cmp-select">
        <Paperclip size={14} aria-hidden="true" />
        <select aria-label="按文件类型筛选" value={category} onChange={(event) => change({ category: event.target.value })}>
          <option value="">全部类型</option>
          {Object.entries(payloadCategories).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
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
  const plans = { sessions: snapshot.plan, memory: snapshot.memoryPlan, payload: snapshot.payloadPlan };
  const tabs = plans.payload?.files?.length ? packageTabs : localTabs;
  const active = tabs.find((item) => item.id === view.tab) || tabs[0];
  const tab = active.id;
  const options = view[tab];
  const file = tab !== "sessions";
  const data = {
    sessions: plans.sessions?.sessions || empty,
    memory: plans.memory?.files || empty,
    payload: plans.payload?.files || empty,
  };
  const rows = data[tab];
  const index = useMemo(() => indexRows(rows, tab), [rows, tab]);
  const result = useMemo(() => filterRows(index, options), [index, options]);
  const filtered = options.kind !== "all" || Boolean(options.search.trim() || options.category);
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
    const index = tabs.indexOf(active);
    const keys = {
      Home: 0, End: tabs.length - 1,
      ArrowLeft: (index + tabs.length - 1) % tabs.length,
      ArrowRight: (index + 1) % tabs.length,
    };
    const next = tabs[keys[event.key]]?.id;
    if (!next) return;
    event.preventDefault();
    setView({ ...view, tab: next });
    buttons.current[next]?.focus();
  }

  useLayoutEffect(() => { setView(initialView); }, [pair, tabs]);

  // Each click on a summary sends a fresh command, including repeated clicks on the same status.
  useLayoutEffect(() => {
    if (!focusFilter) return;
    const next = focusFilter.tab || "sessions";
    if (!tabs.some(({ id }) => id === next)) return;
    const kind = Object.prototype.hasOwnProperty.call(statusLabels, focusFilter.kind) ? focusFilter.kind : "all";
    setView((current) => ({ ...current, tab: next, [next]: { ...defaults, kind } }));
    focusTab(next);
  }, [focusFilter, tabs]);

  const start = (result.current - 1) * pageSize + 1;
  const range = result.pages > 1 ? `${start}–${start + result.rows.length - 1} / ` : "";
  return (
    <section className="crs-compare" aria-label="差异比较" aria-busy={Boolean(loading)}>
      <div className={tabs === packageTabs ? "cmp-head cmp-with-payload" : "cmp-head"}>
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
            placeholder={active.placeholder} aria-label={active.search}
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
              <FilterBar result={result} options={options} change={change} file={file} available={plans[tab]?.counts} />
              {tab === "payload" && <PayloadScope category={options.category} change={change} />}
              <div className={filtered ? "cmp-hint" : "visually-hidden"}>
                <span role="status">{range}{result.total} {file ? "个文件" : "个会话"}</span>
                <span>搜索和筛选不会改变同步范围</span>
              </div>
              {result.total > 0 ? (
                <div className={file ? "cmp-files" : "cmp-sessions"} key={snapshot.planId}>
                  <div className="cmp-grid cmp-columns" aria-hidden="true">
                    <span>状态</span>{active.columns.map((column) => <span key={column}>{column}</span>)}
                  </div>
                  {result.rows.map((row) => <ComparisonRow row={row} key={file ? row.path : row.indexName} tab={tab} />)}
                </div>
              ) : (
                <div className="cmp-blank">
                  {filtered ? (
                    <>
                      <Search size={20} aria-hidden="true" />
                      没有匹配的{active.item}
                      <button type="button" onClick={() => { change(defaults); searchInput.current.focus(); }}>清除搜索与筛选</button>
                    </>
                  ) : (
                    <>
                      <active.icon size={20} aria-hidden="true" />
                      {file ? `没有关联的${active.item}` : "两端都还没有会话"}
                    </>
                  )}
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

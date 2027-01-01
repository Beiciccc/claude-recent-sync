export const statusLabels = {
  all: "全部",
  changed: "有变更",
  added: "新增",
  updated: "更新",
  deleted: "删除",
  retained: "保留",
  unchanged: "一致",
  shared: "共享",
  branchChanged: "分支变更",
};

export const pageSize = 20;
const changes = new Set(["added", "updated", "deleted"]);
const priority = { deleted: 0, branchChanged: 1, updated: 2, added: 3, retained: 4, shared: 5, unchanged: 6 };
const names = new Intl.Collator("zh-CN", { numeric: true, sensitivity: "base" });
const fold = (value) => value.normalize("NFKC").toLowerCase();

export function sessionTitle(record) {
  if (record?.invalid) return "无效的会话索引";
  const title = record?.title;
  return typeof title === "string" && title.trim() && title !== "Untitled session" ? title : "无标题会话";
}

export function memoryScope(file) {
  return file.path.startsWith("projects/") ? "项目记忆" : "全局记忆";
}

// Search both sides, including the old title and branch, even when the summary shows only the source.
export function indexRows(rows, memory) {
  return rows.map((row) => {
    const fields = memory ? [row.path, memoryScope(row), row.currentSha256] : [row.indexName];
    if (!memory) {
      for (const record of [row.source, row.target]) {
        if (record) fields.push(sessionTitle(record), record.cwd, record.originCwd, record.sessionId, record.cliSessionId, record.model);
      }
    }
    return { row, text: fold(fields.filter((value) => typeof value === "string").join("\n")) };
  });
}

function rank(row) {
  return row.branchChanged ? priority.branchChanged : priority[row.kind] ?? 7;
}

const orders = {
  changes: (a, b) => rank(a) - rank(b),
  title: (a, b) => names.compare(sessionTitle(a.source || a.target), sessionTitle(b.source || b.target)),
  size: (a, b) => b.size - a.size,
};

// Counts are scoped to the search. A branch change is also an update and must only count once.
export function filterRows(index, { search, kind, sort, page }) {
  const words = fold(search.trim()).split(/\s+/).filter(Boolean);
  const counts = Object.fromEntries(Object.keys(statusLabels).map((key) => [key, 0]));
  const matches = [];
  for (const { row, text } of index) {
    if (!words.every((word) => text.includes(word))) continue;
    counts.all++;
    counts[row.kind]++;
    if (changes.has(row.kind)) counts.changed++;
    if (row.branchChanged) counts.branchChanged++;
    if (kind === "all" || row.kind === kind || (kind === "changed" && changes.has(row.kind)) ||
        (kind === "branchChanged" && row.branchChanged)) {
      matches.push(row);
    }
  }
  // The server already sends sessions by recent activity and memory files by path.
  if (orders[sort]) matches.sort(orders[sort]);
  const pages = Math.max(1, Math.ceil(matches.length / pageSize));
  const current = Math.min(Math.max(1, page), pages);
  const start = (current - 1) * pageSize;
  return { counts, total: matches.length, rows: matches.slice(start, start + pageSize), pages, current };
}

const fields = [
  ["title", "会话标题"],
  ["cliSessionId", "对话分支 ID"],
  ["completedTurns", "对话轮数"],
  ["lastActivityAt", "最后活动"],
  ["cwd", "项目目录"],
  ["originCwd", "原始目录"],
  ["isArchived", "归档状态"],
  ["model", "模型"],
  ["sessionId", "会话 ID"],
  ["createdAt", "创建时间"],
  ["lastFocusedAt", "最后打开"],
];

export function sessionFields(row) {
  const { source, target } = row;
  return fields.flatMap(([key, label]) => {
    if (source?.[key] == null && target?.[key] == null) return [];
    if (key === "originCwd" && [source, target].every((side) => !side || side.originCwd === side.cwd)) return [];
    const changed = Boolean(source && target && (row.fieldChanges?.includes(key) || source[key] !== target[key]));
    return [{ key, label, changed }];
  });
}

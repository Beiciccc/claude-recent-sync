import assert from "node:assert/strict";
import test from "node:test";
import { fileCategory, filterRows, indexRows, pageSize, sessionFields, sessionTitle } from "../src/comparisonData.js";

const side = { title: "项目 10", cwd: "/Users/demo/Café", originCwd: "/Users/demo/Café", cliSessionId: "second" };
const prior = { ...side, title: "Before", cliSessionId: "first", model: "demo-model" };
const updated = {
  kind: "updated", source: side, target: prior, indexName: "local_run.json",
  fieldChanges: ["title", "cliSessionId"], branchChanged: true,
};
const sessions = [
  { kind: "added", source: { title: "项目 2", cwd: "/new" } },
  updated,
  { kind: "retained", target: { title: "目标独有", originCwd: "/old" } },
  { kind: "deleted", target: { title: "废弃" } },
  { kind: "updated", source: { title: "项目 1", sessionId: "session-42" } },
  { kind: "unchanged", source: { title: "未改动" } },
];
const lookup = (index, options) => filterRows(index, { search: "", kind: "all", page: 1, sort: "default", ...options });
const records = indexRows(sessions, "sessions");

test("session search covers either side, normalized paths, branch and index IDs", () => {
  for (const search of ["  before  SECOND ", "Cafe\u0301 first", "local_RUN.json", "ＭＯＤＥＬ"]) {
    assert.deepEqual(lookup(records, { search }).rows, [updated]);
  }
  assert.equal(lookup(records, { search: "/old" }).rows[0].kind, "retained");
  assert.equal(lookup(records, { search: "session-42" }).total, 1);
  assert.equal(lookup(records, { search: "  " }).total, sessions.length);
});

test("changes exclude retained and unchanged rows and count branch updates exactly once", () => {
  const { counts, rows } = lookup(records, { kind: "changed", sort: "changes" });
  assert.equal(counts.changed, 4);
  assert.equal(counts.updated, 2);
  assert.equal(counts.branchChanged, 1);
  assert.deepEqual(rows.map((row) => row.kind), ["deleted", "updated", "updated", "added"]);
  assert.equal(rows[1], updated);
  assert.deepEqual(lookup(records, { kind: "branchChanged" }).rows, [updated]);
  assert.deepEqual(lookup(records, { kind: "retained" }).rows, [sessions[2]]);
  assert.equal(lookup(records, { kind: "deleted", search: "before" }).counts.all, 1);
  assert.equal(lookup(records, { kind: "deleted", search: "before" }).total, 0);
});

test("memory search distinguishes shared, project and global files and sorts by bytes", () => {
  const project = { path: "projects/-alpha/memory/MEMORY.md", currentSha256: "abcd", kind: "shared", size: 9 };
  const global = { path: "rules/style.md", kind: "shared", size: 1200 };
  const memory = indexRows([project, global], "memory");
  assert.equal(fileCategory(project, "memory"), "项目记忆");
  assert.equal(fileCategory(global, "memory"), "全局记忆");
  assert.deepEqual(lookup(memory, { search: "全局" }).rows, [global]);
  assert.deepEqual(lookup(memory, { search: "alpha ABC" }).rows, [project]);
  assert.deepEqual(lookup(memory, { kind: "shared", sort: "size" }).rows, [global, project]);
  assert.equal(lookup(memory, { kind: "changed" }).total, 0);
});

test("pagination follows filtering and stable sorting, and clamps after a refresh", () => {
  const large = Array.from({ length: pageSize * 100 + 1 }, (_, i) => ({ kind: "added", source: { title: "会话 " + i } }));
  const index = indexRows(large, "sessions");
  assert.deepEqual(lookup(index, { page: 101 }).rows, [large[large.length - 1]]);
  assert.equal(lookup(index, { page: 50 }).rows.length, pageSize);
  const filtered = lookup(index, { page: 101, search: "会话 2000" });
  assert.equal(filtered.current, 1);
  assert.equal(filtered.total, 1);
  assert.equal(lookup(index, { search: "不存在" }).pages, 1);
  assert.deepEqual(lookup(records, { sort: "title", search: "项目" }).rows.map((item) => item.source.title), ["项目 1", "项目 2", "项目 10"]);
  assert.deepEqual(lookup(records).rows, sessions);
});

test("details highlight visible field changes and handle missing or malformed records", () => {
  const details = sessionFields(updated);
  assert.deepEqual(details.filter((field) => field.changed).map((field) => field.key), ["title", "cliSessionId", "model"]);
  assert.equal(details.some((field) => field.key === "originCwd"), false);
  assert.equal(sessionFields(sessions[2]).some((field) => field.changed), false);
  assert.equal(sessionTitle({ invalid: true }), "无效的会话索引");
  assert.equal(sessionTitle({ title: { unexpected: true } }), "无标题会话");
});

test("a newer target and a branch switch are independently filterable within one update", () => {
  const newer = { ...updated, targetAhead: true };
  const aheadOnly = { ...newer, branchChanged: false };
  const index = indexRows([updated, newer, aheadOnly], "sessions");
  const { rows, counts } = lookup(index, { sort: "changes" });
  assert.equal(counts.changed, 3);
  assert.equal(counts.updated, 3);
  assert.equal(counts.targetAhead, 2);
  assert.equal(counts.branchChanged, 2);
  assert.deepEqual(rows, [newer, aheadOnly, updated]);
  assert.deepEqual(lookup(index, { kind: "targetAhead" }).rows, [newer, aheadOnly]);
  assert.deepEqual(lookup(index, { kind: "branchChanged" }).rows, [updated, newer]);
});

test("package files use declared categories, even under projects, and keep file and status filters independent", () => {
  const transcript = { path: "projects/-alpha/session.jsonl", kind: "updated", size: 313, category: "transcript" };
  const artifact = { path: "projects/-alpha/session/notes.txt", kind: "added", size: 2200, category: "artifact" };
  const history = { path: "file-history/session/xyz", kind: "unchanged", size: 1100, category: "history" };
  const index = indexRows([transcript, artifact, history], "payload");
  assert.equal(lookup(index, { search: "记忆" }).total, 0);
  assert.deepEqual(lookup(index, { search: "转录 ALPHA", kind: "updated" }).rows, [transcript]);
  assert.deepEqual(lookup(index, { category: "artifact", search: "附件" }).rows, [artifact]);
  assert.deepEqual(lookup(index, { search: "文件历史" }).rows, [history]);
  assert.equal(lookup(index, { category: "history", kind: "changed" }).total, 0);
  assert.equal(lookup(index, { category: "artifact" }).counts.added, 1);
  assert.deepEqual(lookup(index, { sort: "size" }).rows, [artifact, history, transcript]);
});

test("the same activity timestamp in seconds and milliseconds is not flagged as a visible change", () => {
  const lastActivityAtIso = "2026-03-01T00:00:00Z";
  const result = sessionFields({
    source: { lastActivityAtIso, lastActivityAt: 1772323200 },
    target: { lastActivityAtIso, lastActivityAt: 1772323200000 },
  });
  assert.equal(result.find((row) => row.key === "lastActivityAt").changed, false);
});

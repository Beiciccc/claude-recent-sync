import { test } from "node:test";
import assert from "node:assert/strict";
import { scopeMatches, scopeRows, scopeSummary, toScope, toggleScope, workspaceOptions } from "../src/scope.js";

const rows = scopeRows([
  { indexName: "01", title: "Part Ａ", cwd: "/tmp/设计", transcriptBytes: 10 },
  { indexName: "02", title: "会议纪要", cwd: "/tmp/设计", transcriptBytes: 11 },
  { indexName: "03", title: "Part B", cwd: "/tmp/app", transcriptBytes: 12 },
  { indexName: "04", title: "Not available", invalid: true, transcriptBytes: null },
]);
const all = toggleScope(new Set(), rows, true);

test("filtering by text and project cannot remove selected items in other projects", () => {
  const matches = scopeMatches(rows, { query: "a 设计", project: "/tmp/设计" }, all);
  assert.deepEqual(matches.map((m) => m.indexName), ["01"]);
  const retained = toggleScope(all, matches, false);
  assert.deepEqual(toScope(retained, rows), ["02", "03"]);
  assert.deepEqual([...all], ["01", "02", "03"]);
  assert.deepEqual(scopeSummary(rows, retained), { projects: 2, bytes: 23 });
});

test("an explicit scope never becomes a full sync after clearing all", () => {
  assert.deepEqual(toScope(all, rows), ["01", "02", "03"]);
  assert.equal(toScope(all, rows.slice(0, 3)), null);
  assert.throws(() => toScope(new Set(), rows));
  assert.deepEqual(scopeMatches(rows, { query: "", onlySelected: true, sort: "size" }, all).map((r) => r.indexName),
    ["03", "02", "01"]);
});

test("shortcuts identify an exact non-empty source and never route the target back to itself", () => {
  const accounts = [
    { key: "local", profiles: [
      { profileId: "active", sessionCount: 90 }, { profileId: "old", sessionCount: 3 }, { profileId: "empty", sessionCount: 0 },
    ] },
    { key: "other", defaultProfileId: "lab", profiles: [
      { profileId: "notes", sessionCount: 4 }, { profileId: "lab", sessionCount: 12 },
    ] },
    { key: "package", isPackage: true, profiles: [{ profileId: "backup", sessionCount: 15 }] },
  ];
  const selection = { target: "local", targetProfile: "active", source: "other", sourceProfile: "lab" };
  const sources = workspaceOptions(accounts, selection, false).map(({ profile }) => profile.profileId);
  const targets = workspaceOptions(accounts, selection, true).map(({ profile }) => profile.profileId);
  assert.deepEqual(sources, ["old", "lab", "notes", "backup"]);
  assert.deepEqual(targets, ["active", "old", "empty", "notes"]);
});

import { test } from "node:test";
import assert from "node:assert/strict";
import { countChanges, emptySelection, previewUrl, selectionForJob } from "../src/api.js";
import { formatBytes, healthCount } from "../src/format.js";

test("explicit strategy, profile binding and non-ASCII project paths survive URL serialization", () => {
  const selection = emptySelection();
  const url = new URL(previewUrl(selection), "http://localhost");
  assert.equal(url.searchParams.get("mode"), "merge");
  assert.equal(url.searchParams.get("includeGlobal"), "false");
  assert(!url.searchParams.has("source"));
  const next = { ...selection, source: "Claude/fred", sourceProfile: "lab #1", mode: "mirror",
    mappings: { "/Users/demo/工作": "/Users/new/笔记 & 日历" } };
  const params = new URL(previewUrl(next), url).searchParams;
  assert.equal(params.get("mode"), "mirror");
  assert.equal(params.get("sourceProfile"), next.sourceProfile);
  assert.deepEqual(JSON.parse(params.get("mappings")), next.mappings);
});

test("only an accepted import or the removal of that package changes the current source", () => {
  const current = { ...emptySelection(), source: "Claude/a", sourceProfile: "old",
    includeGlobal: true, target: "Claude/b", targetProfile: "work" };
  const imported = { operation: "import", status: "success", result: { sourceAccountKey: "package:abc" } };
  assert.equal(selectionForJob(current, { ...imported, status: "failed" }), current);
  const next = selectionForJob(current, imported);
  assert.equal(next.source, "package:abc");
  assert.equal(next.sourceProfile, null);
  assert.equal(next.targetProfile, "work");
  assert.equal(next.includeGlobal, false);
  const cleanup = { operation: "cleanup", status: "success", result: { removedAccountKey: "package:abc" } };
  assert.equal(selectionForJob(current, cleanup), current);
  assert.equal(selectionForJob(next, cleanup).source, null);
});

test("change count excludes retained indexes, shared memory and overlapping risk badges", () => {
  const snapshot = { plan: { counts: { added: 1, updated: 2, deleted: 0, branchChanged: 1, targetAhead: 1, retained: 12 } },
    memoryPlan: { changed: 0, counts: { shared: 20 } }, payloadPlan: { changed: 3 } };
  assert.equal(countChanges(snapshot), 6);
  assert.equal(healthCount({ invalidTranscripts: [{ reason: "empty" }], missingTranscripts: ["a"] }), 2);
  assert.equal(formatBytes(0), "0 B");
  assert.equal(formatBytes(1024 * 1536), "1.5 MiB");
});

test("a package can never inherit another source's selected scope or mirror strategy", () => {
  const scope = { ...emptySelection(), sourceProfile: "lab", mode: "mirror", selectedIndexes: ["local_a.json"] };
  const next = selectionForJob(scope, { operation: "import", status: "success", result: { sourceAccountKey: "package:123" } });
  assert.equal(next.selectedIndexes, null);
  assert.equal(next.mode, "merge");
});

import { test } from "node:test";
import assert from "node:assert/strict";
import { monitorActivity } from "../src/useActivity.js";

// Advance only scheduled callbacks; these tests have no network or wall-clock dependencies.
class TestWindow extends EventTarget {
  timers = new Map();
  serial = 0;
  setTimeout(callback, delay) {
    this.timers.set(++this.serial, { callback, delay });
    return this.serial;
  }
  clearTimeout(id) { this.timers.delete(id); }
  next(delay) {
    const [id, timer] = [...this.timers.entries()].sort((a, b) => a[1].delay - b[1].delay)[0];
    this.timers.delete(id);
    assert.equal(timer.delay, delay);
    return timer.callback();
  }
}

const base = {
  version: "0.4.0", serverId: "a", settingsRevision: "initial",
  activeAccountKey: "Claude/a", signedInKeys: ["Claude/a"], latestJob: null,
};

function harness(initial = base) {
  const host = new TestWindow();
  const page = new EventTarget();
  const calls = [], changes = [], statuses = [];
  const state = { current: base, jobId: null };
  const stop = monitorActivity({
    initial, host, page, read: (signal) => {
      calls.push(signal);
      if (state.current instanceof Error) throw state.current;
      return state.current;
    },
    getJobId: () => state.jobId,
    onChange: (next, flags) => changes.push([next, Object.keys(flags).filter((key) => flags[key]).sort()]),
    onStatus: (...values) => statuses.push(values),
  });
  function visibility(hidden) {
    page.hidden = hidden;
    page.dispatchEvent(new Event("visibilitychange"));
  }
  return { host, page, state, calls, changes, statuses, stop, visibility };
}

test("no opening alert or extra polling on idle, coalesces focus and pageshow", async () => {
  const h = harness(null);
  assert.equal(h.calls.length, 0);
  await h.host.next(8000);
  await h.host.next(8000);
  h.host.dispatchEvent(new Event("focus"));
  h.host.dispatchEvent(new Event("pageshow"));
  h.visibility(false);
  assert.equal(h.host.timers.size, 1);
  await h.host.next(80);
  assert.equal(h.calls.length, 3);
  assert.equal(h.changes.length, 0);
  h.visibility(true);
  h.host.dispatchEvent(new Event("focus"));
  assert.equal(h.host.timers.size, 0);
  h.stop();
  h.visibility(false);
  h.host.dispatchEvent(new Event("focus"));
  assert.equal(h.host.timers.size, 0);
});

test("observes even fast jobs once and leaves own progress to the job endpoint", async () => {
  const h = harness();
  async function observe(id, status) {
    h.state.current = { ...base, latestJob: { id, operation: "sync", status } };
    await h.host.next(8000);
  }
  await observe("other", "queued");
  await observe("other", "running");
  await observe("other", "success");
  await observe("other", "success");
  await observe("fast", "failed");
  h.state.jobId = "own";
  await observe("own", "running");
  await observe("own", "warning");
  assert.deepEqual(h.changes.map(([{ latestJob }, flags]) => [latestJob.id, flags]), [
    ["other", ["jobStarted"]], ["other", ["jobFinished"]], ["fast", ["jobFinished"]],
  ]);
  h.stop();
});

test("offline failures back off, then report a restart, version and login changes together", async () => {
  const h = harness();
  h.state.current = new Error("offline");
  for (const delay of [8000, 2000, 4000, 8000, 16000, 30000, 30000]) await h.host.next(delay);
  assert.deepEqual(h.statuses, [[true, base.version]]);
  assert.equal(h.changes.length, 0);
  h.state.current = { ...base, serverId: "b", version: "0.5.0", settingsRevision: "later",
    signedInKeys: [base.activeAccountKey, "Claude-3p/c"] };
  h.host.dispatchEvent(new Event("focus"));
  await h.host.next(80);
  assert.deepEqual(h.statuses.at(-1), [false, "0.5.0"]);
  assert.deepEqual(h.changes, [[h.state.current, ["accounts", "reconnected", "restarted", "settings", "version"]]]);
  await h.host.next(8000);
  assert.equal(h.changes.length, 1);
  h.state.current = { ...h.state.current, activeAccountKey: "Claude-3p/c" };
  await h.host.next(8000);
  assert.deepEqual(h.changes.at(-1)[1], ["accounts"]);
  h.stop();
});

test("focus during a pending request cannot overlap it; hidden and stopped pages ignore old responses", async () => {
  const h = harness();
  const old = Promise.withResolvers();
  h.state.current = old.promise;
  const pending = h.host.next(8000);
  h.host.dispatchEvent(new Event("focus"));
  assert.equal(h.host.timers.size, 1); // request deadline only
  assert.equal(h.calls.length, 1);
  h.visibility(true);
  assert.equal(h.calls[0].aborted, true);
  h.visibility(false);
  h.state.current = base;
  await h.host.next(80);
  old.resolve({ ...base, serverId: "stale" });
  await pending;
  assert.equal(h.changes.length, 0);
  const next = Promise.withResolvers();
  h.state.current = next.promise;
  const last = h.host.next(8000);
  h.stop();
  assert.equal(h.calls.at(-1).aborted, true);
  next.reject(new Error("connection lost"));
  await last;
  assert.deepEqual(h.statuses, []);
  assert.equal(h.host.timers.size, 0);
});

test("a hung fetch times out and a same-version restart still invalidates the old service", async () => {
  const h = harness();
  const hung = Promise.withResolvers();
  h.state.current = hung.promise;
  const pending = h.host.next(8000);
  h.host.next(4000);
  assert.equal(h.calls[0].aborted, true);
  hung.reject(new DOMException("timeout", "AbortError"));
  await pending;
  h.state.current = { ...base, serverId: "new-id" };
  await h.host.next(2000);
  assert.deepEqual(h.changes, [[h.state.current, ["reconnected", "restarted"]]]);
  h.stop();
});

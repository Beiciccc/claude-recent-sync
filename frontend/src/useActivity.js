import { useEffect, useRef, useState } from "react";
import { apiRequest, terminalStatuses } from "./api.js";

const interval = 8000;
const heartbeat = (signal) => apiRequest("/api/activity", { signal });

function changesSince(previous, current, jobId, reconnected) {
  const job = current.latestJob;
  const other = job && job.id !== jobId;
  const newJob = previous?.latestJob?.id !== job?.id;
  const ended = terminalStatuses.has(job?.status);
  return {
    reconnected,
    restarted: previous.serverId !== current.serverId,
    version: previous.version !== current.version,
    accounts: previous.activeAccountKey !== current.activeAccountKey ||
      JSON.stringify(previous.signedInKeys) !== JSON.stringify(current.signedInKeys),
    settings: previous.settingsRevision !== current.settingsRevision,
    jobStarted: Boolean(other && newJob && !ended),
    // A short task may begin and finish entirely between two observations.
    jobFinished: Boolean(other && ended && (newJob || !terminalStatuses.has(previous.latestJob?.status))),
  };
}

// Keep the timer independent from renders and from useTasks' own progress requests.
// A full state response supplies a new baseline, including the service incarnation.
export function monitorActivity({
  initial, getJobId, onChange, onStatus, read = heartbeat, page = document, host = window,
}) {
  let previous = initial;
  let failures = 0;
  let timer;
  let currentRequest = null;
  let stopped = false;

  function schedule(delay) {
    host.clearTimeout(timer);
    if (!stopped && !page.hidden && !currentRequest) timer = host.setTimeout(poll, delay);
  }

  function wake() {
    if (page.hidden) {
      currentRequest?.abort();
      currentRequest = null;
    }
    // Visibility, pageshow and focus often arrive in the same frame.
    schedule(80);
  }

  async function poll() {
    if (stopped || page.hidden || currentRequest) return;
    const request = new AbortController();
    currentRequest = request;
    const timeout = host.setTimeout(() => request.abort(), 4000);
    let current;
    try {
      current = await read(request.signal);
    } catch {
      // An unavailable or restarting loopback server must not dismiss an active dialog.
    } finally {
      host.clearTimeout(timeout);
    }
    if (currentRequest !== request || stopped) return;
    currentRequest = null;
    if (!current?.serverId || !current.version || !Array.isArray(current.signedInKeys)) {
      if (!failures) onStatus(true, previous?.version);
      failures += 1;
      schedule(Math.min(30000, 2000 * 2 ** (failures - 1)));
      return;
    }

    const changes = changesSince(previous || current, current, getJobId(), failures > 0);
    if (changes.reconnected || changes.version || !previous) onStatus(false, current.version);
    failures = 0;
    previous = current;
    schedule(interval);
    if (Object.values(changes).some(Boolean)) onChange(current, changes);
  }

  page.addEventListener("visibilitychange", wake);
  host.addEventListener("focus", wake);
  host.addEventListener("pageshow", wake);
  schedule(interval);
  return () => {
    stopped = true;
    host.clearTimeout(timer);
    currentRequest?.abort();
    page.removeEventListener("visibilitychange", wake);
    host.removeEventListener("focus", wake);
    host.removeEventListener("pageshow", wake);
  };
}

export function useActivity({ snapshot, jobId, onChange }) {
  const [offline, setOffline] = useState(false);
  const [versionChanged, setVersionChanged] = useState(false);
  const originalVersion = useRef(null);
  const callback = useRef(onChange);
  const localJob = useRef(null);
  callback.current = onChange;
  // Keep suppressing the job this window followed after its results dialog closes.
  if (jobId) localJob.current = jobId;

  const initial = snapshot?.activity;
  useEffect(() => {
    function report(offline, version) {
      setOffline(offline);
      if (version) {
        originalVersion.current ??= version;
        setVersionChanged(originalVersion.current !== version);
      }
    }
    if (initial) report(false, initial.version);
    return monitorActivity({
      initial, onStatus: report, getJobId: () => localJob.current,
      onChange: (activity, changes) => callback.current?.(activity, changes),
    });
  }, [initial]);

  return { offline, versionChanged };
}

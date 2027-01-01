export const terminalStatuses = new Set(["success", "warning", "failed", "unknown"]);
export const offlineMessage = "无法连接本机服务，请确认 Claude Recent Sync 仍在运行。";

export async function apiRequest(path, { method = "GET", body, token, signal, timeout = 0 } = {}) {
  const timer = timeout ? new AbortController() : null;
  const handle = timer && setTimeout(() => timer.abort(), timeout);
  let response, payload;
  try {
    response = await fetch(path, {
      method, signal: signal || timer?.signal, cache: "no-store",
      headers: {
        ...(body ? { "Content-Type": "application/json" } : {}),
        ...(token ? { "X-CSRF-Token": token } : {}),
      },
      body: body ? JSON.stringify(body) : undefined,
    });
    payload = await response.json();
  } catch (error) {
    if (signal?.aborted) throw error;
    throw new Error(offlineMessage);
  } finally {
    clearTimeout(handle);
  }
  if (!response.ok) {
    throw Object.assign(new Error(payload.error || `请求失败 (${response.status})`), { status: response.status });
  }
  return payload;
}

export function previewUrl(selection) {
  const query = new URLSearchParams();
  for (const key of ["source", "target", "sourceProfile", "targetProfile", "mode"]) {
    if (selection[key]) query.set(key, selection[key]);
  }
  query.set("includeGlobal", String(selection.includeGlobal));
  if (Object.keys(selection.mappings).length) query.set("mappings", JSON.stringify(selection.mappings));
  return `/api/state?${query}`;
}

export function emptySelection() {
  // The GUI always requests an explicit strategy. Older HTTP clients still default to mirror.
  return { source: null, sourceProfile: null, target: null, targetProfile: null,
    includeGlobal: false, mode: "merge", mappings: {}, selectedIndexes: null };
}

export function selectionForJob(selection, job) {
  if (job.status !== "success") return selection;
  const result = job.result || {};
  if (job.operation === "import" && result.sourceAccountKey) {
    return { ...selection, source: result.sourceAccountKey, sourceProfile: null, mappings: {}, includeGlobal: false, selectedIndexes: null, mode: "merge" };
  }
  if (job.operation === "cleanup" && result.removedAccountKey && result.removedAccountKey === selection.source) {
    return { ...selection, source: null, sourceProfile: null, mappings: {}, includeGlobal: false, selectedIndexes: null, mode: "merge" };
  }
  return selection;
}

export function countChanges(snapshot) {
  const counts = snapshot.plan.counts;
  return counts.added + counts.updated + counts.deleted +
    (snapshot.memoryPlan?.changed || 0) + (snapshot.payloadPlan?.changed || 0);
}

// Send file bytes directly to loopback. Use XHR so the user can see and cancel a large upload.
export function uploadPackage(file, token, progress, signal) {
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open("POST", "/api/packages/upload");
    request.setRequestHeader("X-CSRF-Token", token);
    request.setRequestHeader("Content-Type", "application/octet-stream");
    request.responseType = "json";
    request.upload.onprogress = (event) => {
      if (event.lengthComputable) progress(event.loaded / event.total);
    };
    const abort = () => request.abort();
    signal.addEventListener("abort", abort, { once: true });
    request.onloadend = () => signal.removeEventListener("abort", abort);
    request.onerror = () => reject(new Error(offlineMessage));
    request.onabort = () => reject(new DOMException("上传已取消", "AbortError"));
    request.onload = () => {
      const { uploadId, error } = request.response || {};
      if (!uploadId || request.status !== 200) reject(new Error(error || "迁移包上传失败，请重试。"));
      else resolve(uploadId);
    };
    request.send(file);
  });
}

import { AlertCircle, Check, CheckCircle2, Circle, Download, LoaderCircle, Minus, RefreshCw, X } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { apiRequest, terminalStatuses } from "./api.js";
import { formatBytes } from "./format.js";
import { IconButton, useDialogFocus } from "./ui";
import { HealthIssues } from "./SyncView";

const names = {
  check: "完整检查", cleanup: "移除副本", restore: "恢复备份", export: "导出账号", import: "打开迁移包",
};
const doneTitles = {
  check: "完整检查已结束", cleanup: "本机副本已移除", restore: "备份已恢复",
  export: "加密迁移包已就绪", import: "迁移包已打开", sync: "同步完成",
};

export function eventTitle(event) {
  return names[event.operation] || (event.automatic ? "自动同步" : "账号同步");
}

export function useTasks(onFinished) {
  const [job, setJob] = useState(null);
  const [minimized, setMinimized] = useState(false);
  const [connectionError, setConnectionError] = useState(null);
  const [retry, setRetry] = useState(0);
  const external = useRef(false);
  const onFinish = useRef(onFinished);
  onFinish.current = onFinished;
  const active = Boolean(job?.id && !terminalStatuses.has(job.status));
  const id = job?.id;

  function follow(next, background = false) {
    external.current = background;
    setConnectionError(null);
    setMinimized(background);
    setJob(next);
  }
  useEffect(() => {
    if (!active) return;
    let stopped = false;
    let timer;
    let failures = 0;
    const schedule = (ms) => { timer = window.setTimeout(tick, ms); };
    async function tick() {
      let next;
      try {
        next = await apiRequest(`/api/jobs/${encodeURIComponent(id)}`, { timeout: 8000 });
      } catch (err) {
        if (stopped) return;
        if (err.status === 404) {
          const missing = { id, status: "unknown", operation: job.operation, error: err.message, steps: [] };
          setConnectionError(null);
          setJob(missing);
          onFinish.current(missing, external.current);
          return;
        }
        setConnectionError("暂时无法连接。任务可能仍在运行，正在尝试重新连接。");
        schedule(Math.min(8000, 800 * 2 ** failures++));
        return;
      }
      if (stopped) return;
      failures = 0;
      setConnectionError(null);
      setJob(next);
      if (terminalStatuses.has(next.status)) onFinish.current(next, external.current);
      else schedule(600);
    }
    schedule(80);
    return () => { stopped = true; window.clearTimeout(timer); };
  }, [active, id, job?.operation, retry]);

  return {
    job, active, follow, minimized, connectionError, retry: () => setRetry((n) => n + 1),
    hide: () => active ? setMinimized(true) : setJob(null),
    show: () => setMinimized(false),
  };
}

function Results({ job }) {
  const result = job.result;
  if (!result) return null;
  const { operation } = job;
  if (operation === "cleanup") return <p className="task-message">已移除 {formatBytes(result.size)} 的本机副本。备份与工作区未改动。</p>;
  const values = [
    [result.targetCountAfter ?? result.sourceCount, operation === "check" ? "已检查会话" : "会话"],
    [result.context?.projectCount, "关联项目"],
    [result.context?.memoryFileCount, "项目记忆"],
    [operation === "export" && formatBytes(result.size), "迁移包大小"],
  ].filter(([value]) => value !== false && value != null);
  return <>
    {values.length > 0 && <div className="result-grid">
      {values.map(([value, label]) => <div key={label}><strong>{value}</strong><span>{label}</span></div>)}
    </div>}
    {Number.isInteger(result.context?.sourceCovered) && <p className="task-message">
      接续 {result.context.sourceCovered} / {result.sourceCount} 个来源入口，保留 {result.context.keptNewer} 个较新目标。
      {result.context.verifiedMemory} / {result.context.sourceMemory} 份记忆与全局指令内容未变。
    </p>}
    {result.warning && operation !== "check" && <p className="task-message review-warning">{result.warning}</p>}
    <HealthIssues health={result.targetHealth} />
    {operation === "import" && <p className="task-message">已在本机解密，尚未写入目标工作区。请继续核对项目路径和差异。</p>}
    {result.backup && <p className="task-message">可在「运行记录 → 本机备份」中查看操作前的备份。</p>}
  </>;
}

export function TaskDialog({ task, retryImport }) {
  const { job, active, connectionError, retry, hide } = task;
  const dialog = useRef(null);
  useDialogFocus(dialog, hide);
  const successful = job.status === "success";
  const warning = job.status === "warning";
  const title = connectionError ? "正在重连本机服务" : active ? "正在处理" :
    job.status === "unknown" ? "暂时无法确认结果" : successful ? doneTitles[job.operation] || "任务完成" :
    warning ? job.operation === "check" ? "检查发现异常" : job.result?.warning ? "已完成，有事项需留意" : "会话已同步，元数据有变化" : "任务未完成";
  const steps = job.steps || [];
  const errorShown = steps.some((step) => step.state === "failed" && step.detail === job.error);
  return <div className="modal-backdrop">
    <section className="dialog progress-dialog" role="dialog" aria-modal="true" aria-label="任务进度" ref={dialog} tabIndex={-1}>
      <div className="dialog-header">
        <div className={`dialog-symbol ${successful ? "dialog-success" : !active ? "dialog-failed" : ""}`}>
          {active ? <LoaderCircle className="spin" size={22} /> :
            successful ? <CheckCircle2 size={22} /> : <AlertCircle size={22} />}
        </div>
        <div>
          <span className="eyebrow">{eventTitle(job)}</span>
          <h2 role="status">{title}</h2>
        </div>
        <IconButton label={active ? "收起进度" : "关闭"} onClick={hide}>{active ? <Minus size={18} /> : <X size={18} />}</IconButton>
      </div>
      {connectionError && <div className="reconnect" role="alert">
        <span>{connectionError}</span>
        <button className="secondary-button" type="button" onClick={retry}><RefreshCw size={14} />立即重试</button>
      </div>}
      {!!(active || steps.length) && <div className="progress-steps">
        {(steps.length ? steps : [{ id: "waiting", label: "准备任务", state: "running" }]).map((step) => (
          <div className={`progress-step step-${step.state}`} key={step.id}>
            <span className="step-icon">
              {step.state === "completed" ? <Check size={14} strokeWidth={2.4} /> : step.state === "failed" ?
                <X size={14} /> : step.state === "running" ? <LoaderCircle className="spin" size={14} /> : <Circle size={10} />}
            </span>
            <div><strong>{step.label}</strong>{step.detail && <span>{step.detail}</span>}</div>
          </div>
        ))}
      </div>}
      {job.error && !errorShown && <div className="job-error">{job.error}</div>}
      {job.status === "unknown" && <p className="task-message">请先查看运行记录和当前差异，再决定是否重新提交。</p>}
      <Results job={job} />
      <div className="dialog-actions">
        {retryImport && job.operation === "import" && job.status === "failed" &&
          <button type="button" className="primary-button" onClick={retryImport}>重新输入口令</button>}
        {job.result?.downloadUrl && <a className="primary-button" href={job.result.downloadUrl} download>
          <Download size={16} />下载加密迁移包</a>}
        <button type="button" className="secondary-button" onClick={hide}>{active ? "在后台继续" : "完成"}</button>
      </div>
    </section>
  </div>;
}

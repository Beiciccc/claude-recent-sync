import { AlertCircle, ArrowRight, CheckCircle2, LoaderCircle, RefreshCw, ShieldCheck } from "lucide-react";
import { useEffect, useState } from "react";
import { apiRequest } from "./api.js";
import { accountName, shortId } from "./format.js";
import { Dialog } from "./ui";
import "./switch-check.css";

function nameOf(row, accounts) {
  const account = accounts.find((candidate) => candidate.key === row.accountKey);
  return account ? accountName(account) : shortId(row.accountKey.split("/").pop());
}

function Destination({ row, total, accounts }) {
  const blocked = row.status === "blocked";
  const ready = row.status === "ready";
  return <li className={`handoff-dest is-${row.status}`}>
    <div className="handoff-dest-head">
      {ready ? <CheckCircle2 size={16} /> : <AlertCircle size={16} />}
      <strong>{nameOf(row, accounts)}</strong>
      <span>{blocked ? "需手动核对" : `${row.covered} / ${total} 可关联`}</span>
    </div>
    {blocked ? <p>{row.reason}</p> : <>
      <p title={row.profileId}>{shortId(row.profileId)} · 新增 {row.add} · 更新 {row.update}
        {row.keptNewer > 0 && ` · 保留较新进度 ${row.keptNewer}`}
      </p>
      {row.continued > 0 && <p>其中 {row.continued} 个会话将从目标已有的后续分支继续。</p>}
      {row.retainedMissing > 0 && <p className="handoff-alert">目标原有 {row.retainedMissing} 个失联入口，合并时会原样保留。</p>}
      {row.missingPrior > 0 && <p className="handoff-alert">合并后仍有 {row.missingPrior} 份旧分支记录不可用。</p>}
      {row.retainedMissingDirs > 0 && <p>目标独有的会话中另有 {row.retainedMissingDirs} 个在用项目目录不可用。</p>}
      {row.manualReview > 0 && <p className="handoff-alert">{row.manualReview} 个入口的项目路径、历史分支或运行状态需要手动核对。</p>}
    </>}
  </li>;
}

function Report({ result, accounts }) {
  const { available, sourceCount, unlinked, activeCount, activeMissing, missingPrior, missingProjectDirs, missingArchivedDirs } = result;
  return <>
    <div className="handoff-origin">
      <div className="handoff-source-line">
        <span>当前登录 · 普通模式</span>
        <span className={result.enabled ? "enabled" : "handoff-alert"}>自动同步{result.enabled ? "已开启" : "已关闭"}</span>
      </div>
      <strong>{nameOf(result, accounts)}</strong>
      <span title={result.profileId}>工作区 {shortId(result.profileId)}</span>
    </div>
    <dl className="handoff-totals">
      <div><dt>未归档转录</dt><dd>{activeCount ? `${activeCount - activeMissing} / ${activeCount}` : "无"}</dd></div>
      <div><dt>全部主转录</dt><dd>{available} / {sourceCount}</dd></div>
      <div><dt>旧分支</dt><dd>{result.priorCount ? `${result.priorCount - missingPrior} / ${result.priorCount}` : "无"}</dd></div>
      <div><dt>项目记忆文件</dt><dd>{result.memoryFiles}</dd></div>
    </dl>
    <p className="handoff-memory">关联 {result.projectCount} 个项目，记忆在本机共享。{result.globalGuide ? "已找到全局 CLAUDE.md" : "未发现全局 CLAUDE.md"}。</p>
    {!result.enabled && <p className="handoff-note">以下为模拟结果。需先在设置中开启换号自动同步。</p>}
    {unlinked > 0 && <p className="handoff-note">来源有 {unlinked} 个入口缺少可用记录，其中 {unlinked - activeMissing} 个已归档。合并时将跳过这些入口。</p>}
    {result.onlyApiErrors > 0 && <p className="handoff-detail">有 {result.onlyApiErrors} 份转录的助手回复均为 API 报错。原记录会保留。</p>}
    {missingPrior > 0 && <p className="handoff-note">有 {missingPrior} 份旧分支记录无法读取，请先核对本机文件。</p>}
    {(missingProjectDirs > 0 || missingArchivedDirs > 0) && <p className="handoff-note">
      {missingProjectDirs > 0 && `${missingProjectDirs} 个在用项目目录当前不可用。`}
      {missingArchivedDirs > 0 && `${missingArchivedDirs} 个仅与归档会话关联的目录当前不可用。`}
      继续相关会话前请检查项目路径或挂载磁盘。
    </p>}
    <h3>切换到其他账号</h3>
    {result.destinations.length > 0 ?
      <ul className="handoff-list">{result.destinations.map((row) =>
        <Destination key={row.accountKey} total={sourceCount} accounts={accounts} row={row} />)}</ul> :
      <p className="handoff-empty">本机还没有其他普通模式账号。首次登录新账号后请打开一次 Code。</p>}
    <p className="handoff-next"><strong>换号后在 Code 中打开原会话。</strong> 同项目新建的会话可用共享记忆，不会自动带入原对话。</p>
    <p className="handoff-explainer">
      <ShieldCheck size={15} />
      <span>自检只读本机文件。{result.sampled > 0 && `其中 ${result.sampled} 份大转录只检查了首尾记录。`}
        关联数量包含目标已有的较新分支。云端聊天、运行中的任务和未保存的消息不在范围内。</span>
    </p>
  </>;
}

export default function SwitchCheck({ accounts, onClose, onSettings }) {
  const [result, setResult] = useState(null);
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);
  useEffect(() => {
    const request = new AbortController();
    setError("");
    setResult(null);
    apiRequest("/api/switch-check", { signal: request.signal }).then((data) => {
      if (!request.signal.aborted) setResult(data);
    }).catch((err) => {
      if (!request.signal.aborted) setError(err.message);
    });
    return () => request.abort();
  }, [refresh]);
  return <Dialog title="换号自检" name="handoff-dialog" onClose={onClose}>
    {error ? <p className="handoff-note" role="alert">{error}</p> :
      !result ? <div className="loading-block" role="status"><LoaderCircle className="spin" size={16} />正在核对工作区、转录与共享记忆</div> :
      <Report result={result} accounts={accounts} />}
    <div className="dialog-actions">
      {result && !result.enabled && <button type="button" className="text-action" onClick={onSettings}>前往设置<ArrowRight size={14} /></button>}
      <button type="button" className="secondary-button" onClick={() => setRefresh((n) => n + 1)} disabled={!error && !result}>
        <RefreshCw size={14} />重新检查</button>
      <button type="button" className="primary-button" onClick={onClose}>完成</button>
    </div>
  </Dialog>;
}

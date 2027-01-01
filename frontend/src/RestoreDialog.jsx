import { ArchiveRestore, CheckCircle2, LoaderCircle, RefreshCw, ShieldCheck } from "lucide-react";
import { useEffect, useState } from "react";
import { apiRequest } from "./api.js";
import { accountName, formatDate, modeName } from "./format.js";
import { Dialog } from "./ui";

const labels = { added: "找回", updated: "替换", deleted: "移除" };

function Changes({ sessions, omittedSessions, files, contextFileCount }) {
  return <>
    {sessions.length > 0 && <details className="restore-details" open={sessions.some((row) => row.kind === "deleted" || row.targetAhead)}>
      <summary>会话入口变更 · {sessions.length + omittedSessions}</summary>
      <ol tabIndex={0}>
        {sessions.map((row) => <li key={row.indexName}>
          <span className={`restore-${row.kind}`}>{labels[row.kind]}</span>
          <div>
            <strong>{row.currentTitle && row.title !== row.currentTitle && row.kind === "updated" ? row.currentTitle + " → " : ""}{row.title || row.indexName}</strong>
            <small>{row.targetAhead && "当前进度较新 · "}{row.branchChanged && "切换分支 · "}{row.indexName}</small>
          </div>
        </li>)}
        {omittedSessions > 0 && <li>另有 {omittedSessions} 个入口。此处优先列出将移除和进度较新的会话。</li>}
      </ol>
    </details>}
    {contextFileCount > 0 && <details className="restore-details">
      <summary>共享文件变更 · {contextFileCount}</summary>
      <ol tabIndex={0}>
        {files.map((row) => <li key={row.path}>
          <span className={`restore-${row.kind}`}>{labels[row.kind]}</span>
          <div>{row.path}</div>
        </li>)}
        {contextFileCount > files.length && <li>另有 {contextFileCount - files.length} 个文件。</li>}
      </ol>
    </details>}
  </>;
}

export default function RestoreDialog({ backup, accounts, token, onCancel, onConfirm, pending }) {
  const [review, setReview] = useState(null);
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    const request = new AbortController();
    setReview(null);
    setError("");
    apiRequest("/api/restore/preview", {
      method: "POST", token, body: { backupId: backup.id }, signal: request.signal,
    }).then((payload) => {
      if (!request.signal.aborted) setReview(payload);
    }).catch((err) => {
      if (!request.signal.aborted) setError(err.message);
    });
    return () => request.abort();
  }, [backup.id, token, retry]);
  async function restore() {
    if (!review?.restorePlanId || pending) return;
    try { await onConfirm({ backupId: backup.id, restorePlanId: review.restorePlanId }); }
    catch (err) {
      setReview(null);
      setError(err.status ? err.message : "无法确认恢复任务是否已启动，重试前请先查看运行记录。");
    }
  }
  const target = review?.target || backup.target;
  const { counts, contextCounts } = review || {};
  return <Dialog name="restore-dialog" title="核对恢复内容" onClose={onCancel} pending={pending}>
    <div className="restore-target">
      <strong>{accountName(target, accounts)}</strong>
      <span>{modeName(target)} · {target.profileId || target.profile_id}</span>
      <span>账号 ID　{target.accountId || target.account_id}</span>
      <span>备份时间　{formatDate(backup.createdAt)}</span>
    </div>
    {error ? <p className="form-error" role="alert">{error}</p> : !review ?
      <p className="review-note" role="status"><LoaderCircle size={15} className="spin" />正在校验备份并比较工作区</p> :
      !review.changed ?
        <p role="status" className="review-note"><CheckCircle2 size={16} />目标与这份备份已经一致，无需恢复。</p> : <>
        <div className="restore-count" role="status">
          <span>当前 {review.targetCountBefore} 个会话</span><span aria-hidden="true">→</span>
          <strong>恢复后 {review.targetCountAfter} 个会话</strong>
        </div>
        <div className="review-impact">
          {Object.entries(labels).map(([kind, label]) => <div key={kind}>
            <strong className={counts[kind] > 0 ? `restore-${kind}` : ""}>{counts[kind]}</strong>
            <span>{label}入口</span>
          </div>)}
        </div>
        {review.targetCountAfter === 0 && review.targetCountBefore > 0 &&
          <p className="form-error">这份备份的列表为空，恢复后会清空此工作区的会话入口。</p>}
        {counts.targetAhead > 0 && <p className="review-warning">{counts.targetAhead} 个会话的当前进度较新，恢复将替换这些入口。</p>}
        {review.retainedMissing?.length > 0 && <p className="review-warning">目标有 {review.retainedMissing.length} 个入口无法定位转录，备份中它们的内容与当前一致，恢复不会改动这些入口。</p>}
        {review.contextFileCount > 0 && <p className="review-warning">
          将找回 {contextCounts.added} 个、替换 {contextCounts.updated} 个、移除 {contextCounts.deleted} 个共享文件，可能影响本机其他账号。
        </p>}
        <Changes {...review} />
        {review.integrity === "legacy" && <p className="review-warning">旧版备份未保存原始校验值，无法验证备份当时的文件内容。</p>}
        <p className="review-note"><ShieldCheck size={15} />恢复前会备份当前状态。如需撤销，可在本机备份中恢复这次操作前的副本。</p>
      </>}
    <div className="dialog-actions">
      <button type="button" className="secondary-button" data-autofocus disabled={pending} onClick={onCancel}>{review && !review.changed ? "关闭" : "取消"}</button>
      {error ? <button type="button" className="primary-button" onClick={() => setRetry((n) => n + 1)}><RefreshCw size={15} />重新预览</button> :
        review?.changed && <button type="button" className={`primary-button ${counts.deleted || contextCounts.deleted ? "destructive" : ""}`}
          onClick={restore} disabled={pending || !review.restorePlanId}>
          {pending ? <LoaderCircle className="spin" size={15} /> : <ArchiveRestore size={16} />}确认恢复
        </button>}
    </div>
  </Dialog>;
}

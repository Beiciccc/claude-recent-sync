import { Archive, ChevronRight, Download, FileLock2, HardDrive, LoaderCircle, PackageOpen, Trash2, Upload } from "lucide-react";
import { useEffect, useState } from "react";
import { apiRequest } from "./api.js";
import { accountName, formatBytes, formatDate, shortId } from "./format.js";
import { Dialog, IconButton } from "./ui";

const types = {
  import: ["已解密的迁移包", PackageOpen, "可作为同步来源"],
  export: ["加密导出", FileLock2, "可再次下载"],
  upload: ["未打开的上传文件", Upload, "待解密或上次打开失败"],
};

function copyName(item, accounts) {
  if (item.source) return accountName(item.source, accounts);
  if (!item.accountKey) return types[item.kind][0];
  return accountName({ accountKey: item.accountKey, email: item.email }, accounts);
}

export default function Storage({ revision, accounts, busy, onRemove, onUse, onOpen, events = [] }) {
  const [state, setState] = useState(null);
  const [error, setError] = useState("");
  const [filter, setFilter] = useState("all");
  useEffect(() => {
    const request = new AbortController();
    setError("");
    setState(null);
    apiRequest("/api/storage", { signal: request.signal }).then((data) => {
      if (!request.signal.aborted) setState(data);
    }).catch((err) => { if (!request.signal.aborted) setError(err.message); });
    return () => request.abort();
  }, [revision]);
  if (error) return <p className="error-banner" role="alert">{error}</p>;
  if (!state) return <div className="loading-block" role="status"><LoaderCircle className="spin" size={18} />正在统计本机副本</div>;
  const rows = state.items.filter((item) => filter === "all" || item.kind === filter);
  const exports = new Map(events.filter((event) => event.operation === "export" && event.downloadUrl)
    .map((event) => [event.downloadUrl, event]));
  return <section className="storage-view">
    <div className="storage-metrics">
      <div className="disk-icon"><HardDrive size={23} /></div>
      <div><span>本机迁移包副本</span><strong>{formatBytes(state.totalBytes)}</strong></div>
      <div><span>磁盘可用空间</span><strong>{formatBytes(state.availableBytes)}</strong></div>
    </div>
    {!!state.items.length && <div className="storage-filters" role="group" aria-label="副本类型">
      {[["all", "全部"], ["import", "已解密"], ["export", "已导出"], ["upload", "未打开"]].map(([value, label]) =>
        <button key={value} type="button" aria-pressed={filter === value} onClick={() => setFilter(value)}>{label}
          <span>{value === "all" ? state.items.length : state.items.filter((item) => item.kind === value).length}</span>
        </button>)}
    </div>}
    <div className="storage-list">
      {!rows.length && <div className="storage-empty">
        <Archive size={27} />
        <strong>{state.items.length ? "此分类下没有副本" : "本机暂无迁移包副本"}</strong>
        {!state.items.length && <p>导出或打开迁移包后，可在这里检查文件大小、再次下载或移除本机副本。</p>}
      </div>}
      {rows.map((copy) => {
        const token = copy.id.split(":")[1];
        const event = copy.kind === "export" && exports.get(`/api/packages/${token}.crsync`);
        const item = event ? { ...copy, source: event.source, sessionCount: event.targetCountAfter } : copy;
        const [label, Icon, description] = types[item.kind];
        const name = copyName(item, accounts);
        return <div key={item.id} className="storage-row">
          <span className={`file-symbol file-${item.kind}`}><Icon size={18} /></span>
          <div className="storage-main"><strong>{name}</strong>
            <span>{item.kind === "import" || event ? label +
              (item.source?.profileId ? " · " + shortId(item.source.profileId) : "") +
              (item.sessionCount != null ? " · " + item.sessionCount + " 个会话" : "") : description}</span>
            <small>{formatDate(item.modifiedAt)} · {token.slice(0, 8)}</small>
          </div>
          <span className="file-size">{formatBytes(item.size)}</span>
          <div className="storage-actions">
            {item.kind === "export" && /^[a-f0-9]{32}$/.test(token) &&
              <a className="secondary-button" href={`/api/packages/${token}.crsync`} download><Download size={14} />下载</a>}
            {item.kind === "upload" && <button className="secondary-button" type="button" disabled={busy}
              onClick={() => onOpen({ uploadId: token, file: { name: token.slice(0, 8) + ".crsync", size: item.size } })}>
              继续打开<ChevronRight size={14} /></button>}
            {item.kind === "import" && <button className="secondary-button" type="button" disabled={busy}
              onClick={() => onUse(item.accountKey)}>设为来源<ChevronRight size={14} /></button>}
            <IconButton label={`移除${name}的本机副本 ${token.slice(0,8)}`} disabled={busy} onClick={() => onRemove(item)}>
              <Trash2 size={16} />
            </IconButton>
          </div>
        </div>;
      })}
    </div>
    <p className="dialog-note">只统计本工具识别的迁移包文件，按文件大小合计。这里不包含会话备份、Claude 工作区或下载文件夹。</p>
  </section>;
}

export function RemoveDialog({ item, accounts, pending, onClose, onConfirm }) {
  return <Dialog title="移除这份本机副本？" onClose={onClose} pending={pending}>
    <p className="review-name">{copyName(item, accounts)} · {formatBytes(item.size)}</p>
    <p className="dialog-meta">{formatDate(item.modifiedAt)} · {item.id.slice(-32, -24)}</p>
    <p className="review-info">{item.kind === "import" ? "已解密的内容将从本机移除。如需再次使用，请重新打开原迁移包。" :
      item.kind === "export" ? "移除后将无法从运行记录再次下载这份导出。请先确认已经另存需要的文件。" : "这份尚未打开的上传副本将被永久移除。"}</p>
    <p className="dialog-note">此操作无法撤销。Claude 数据、同步备份和已另存的文件保持不变。</p>
    <div className="dialog-actions">
      <button type="button" className="secondary-button" disabled={pending} data-autofocus onClick={onClose}>取消</button>
      <button type="button" className="primary-button destructive" disabled={pending} onClick={onConfirm}><Trash2 size={14} />确认移除</button>
    </div>
  </Dialog>;
}

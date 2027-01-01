import { useEffect, useRef, useState } from "react";
import {
  Activity, AlertCircle, ArchiveRestore, Check, Clock3, Copy, Download, Eye, EyeOff, Laptop,
  LoaderCircle, Lock, Mail, Monitor, Moon, Sun, Upload, X,
} from "lucide-react";
import { apiRequest } from "./api.js";
import { formatBytes, formatDate, modeName } from "./format.js";
import { Dialog, IconButton, Toggle, useDialogFocus } from "./ui";

const themeChoices = [
  ["light", "浅色", Sun],
  ["system", "跟随系统", Monitor],
  ["dark", "深色", Moon],
];
export function SettingsView({ settings, onUpdate, saving, theme, onThemeChange }) {
  return (
    <div className="settings-layout">
      <section className="card settings-panel">
        <div className="section-heading">
          <div>
            <span className="eyebrow">本机偏好</span>
            <h2>自动化</h2>
          </div>
        </div>
        <div className="setting-row">
          <div className="setting-icon">
            <Activity size={18} />
          </div>
          <div className="setting-copy">
            <strong>普通模式换号自动同步</strong>
            <span>普通模式换号后合并到新账号，保留目标独有入口。工作区不明确或目标进度更新时会暂停。</span>
          </div>
          <Toggle
            checked={settings.autoSync}
            onChange={(value) => onUpdate({ autoSync: value })}
            label="普通模式换号自动同步"
            disabled={saving}
          />
        </div>
        <div className="setting-row">
          <div className="setting-icon">
            <Laptop size={18} />
          </div>
          <div className="setting-copy">
            <strong>登录时运行</strong>
            <span>登录 Mac 后在后台运行本机服务，不会自动打开网页。</span>
          </div>
          <Toggle
            checked={settings.launchAtLogin}
            onChange={(value) => onUpdate({ launchAtLogin: value })}
            label="登录时运行"
            disabled={saving}
          />
        </div>
        <div className="setting-status">
          <Clock3 size={15} />
          <span>最近自动同步</span>
          <strong>{settings.lastAutoSyncAt ? formatDate(settings.lastAutoSyncAt) : "尚未运行"}</strong>
        </div>
        {settings.lastAutoError && (
          <div className="settings-error">
            <AlertCircle size={16} />
            {settings.lastAutoError}
          </div>
        )}
      </section>

      <section className="card settings-panel">
        <div className="section-heading">
          <div>
            <span className="eyebrow">界面</span>
            <h2>外观</h2>
          </div>
        </div>
        <div className="theme-options" role="radiogroup" aria-label="界面外观">
          {themeChoices.map(([value, label, Icon]) => (
            <label key={value} className={`theme-option ${theme === value ? "active" : ""}`}>
              <input type="radio" name="crs-theme" value={value} className="visually-hidden"
                checked={theme === value} onChange={() => onThemeChange(value)} />
              <span className={`theme-preview theme-preview-${value}`} aria-hidden="true">
                <span className="preview-sidebar" />
                <span className="preview-main"><i /><i /><i /></span>
              </span>
              <span className="theme-label"><Icon size={14} aria-hidden="true" />{label}</span>
            </label>
          ))}
        </div>
      </section>
    </div>
  );
}

export function EmailDialog({ account, token, onClose, onSaved }) {
  const [email, setEmail] = useState(account.email || "");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState(null);
  const save = async (value) => {
    setPending(true);
    setError(null);
    try {
      await apiRequest("/api/accounts/email", { method: "POST", token,
        body: { accountKey: account.key, email: value } });
      onSaved();
    } catch (err) { setError(err.message); }
    finally { setPending(false); }
  };
  return <Dialog title="账号邮箱" onClose={onClose} pending={pending} name="email-dialog">
    <form onSubmit={(event) => { event.preventDefault(); save(email.trim()); }}>
      <p className="dialog-meta">{account.displayName} · {account.modeLabel} · {account.sessionCount} 个会话</p>
      <label className="field-label">邮箱地址
        <div className="input-field"><Mail size={16} />
          <input type="email" aria-label="邮箱地址" autoComplete="email" maxLength={254} data-autofocus required
            value={email} onChange={(event) => setEmail(event.target.value)} disabled={pending} />
        </div>
      </label>
      <p className="dialog-note">只修改显示标签，不改变 Claude 登录状态或同步目标。</p>
      <details className="identity-details"><summary>账号标识</summary><code>{account.accountId}</code></details>
      {error && <p className="form-error" role="alert">{error}</p>}
      <div className="dialog-actions">
        {account.emailSource === "manual" && <button type="button" className="secondary-button" disabled={pending}
          onClick={() => save("")}>清除手动绑定</button>}
        <button className="primary-button" disabled={pending || !email.trim()}>
          {pending ? <LoaderCircle className="spin" size={16} /> : <Check size={16} />}保存邮箱
        </button>
      </div>
    </form>
  </Dialog>;
}

export function RestoreDialog({ backup, targetName, onCancel, onConfirm, pending }) {
  const dialog = useRef(null);
  useDialogFocus(dialog, () => { if (!pending) onCancel(); });
  return (
    <div className="modal-backdrop">
      <section className="dialog confirm-dialog" role="dialog" aria-modal="true" aria-label="确认恢复备份" ref={dialog} tabIndex={-1}>
        <div className="confirm-icon"><ArchiveRestore size={22} /></div>
        <h2>恢复这份同步前备份？</h2>
        <p>{backup.backupFileCount} 个会话 · {formatDate(backup.createdAt)}</p>
        <p>目标账号　{targetName} · {backup.target?.deployment === "Claude-3p" ? "第三方模式" : "普通模式"}</p>
        <p>工作区　{backup.target?.profileId || backup.target?.profile_id}</p>
        {backup.backupFileCount === 0 && <p className="form-error">这是一份空列表备份，恢复后此工作区的会话入口将清空。</p>}
        <p>恢复会替换目标列表。工具会先备份当前状态，供你撤销本次恢复。</p>
        {backup.integrity === "legacy" && <p>这是旧版备份，未保存逐文件校验值。</p>}
        {backup.contextFileCount > 0 && <p>还会恢复 {backup.contextFileCount} 个共享文件，影响本机使用它们的其他账号。</p>}
        <div className="confirm-actions">
          <button type="button" className="secondary-button" data-autofocus disabled={pending} onClick={onCancel}>取消</button>
          <button type="button" className="primary-button" disabled={pending} onClick={onConfirm}><ArchiveRestore size={16} />确认恢复</button>
        </div>
      </section>
    </div>
  );
}

export function PackageDialog({ mode, file, uploadId, source, selectedIndexes, pending, onClose, onSubmit, progress, cancelUpload }) {
  const exporting = mode === "export";
  const [password, setPassword] = useState(() => exporting
    ? Array.from(crypto.getRandomValues(new Uint8Array(16)), (n) => n.toString(16).padStart(2, "0")).join("") : "");
  const [includeGlobal, setIncludeGlobal] = useState(false);
  const [visible, setVisible] = useState(false);
  const [copied, setCopied] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState("");
  const input = useRef(null);
  const [capacity, setCapacity] = useState(null);
  useEffect(() => {
    if (exporting || uploadId) return;
    const request = new AbortController();
    apiRequest("/api/packages/capacity", { signal: request.signal })
      .then(setCapacity).catch(() => {}); // The server checks capacity again on upload.
    return () => request.abort();
  }, [exporting, uploadId]);
  const capacityError = !exporting && !uploadId && (
    !file.size ? "文件为空，请重新选择。" :
    file.size > 32 * 1024 ** 3 ? "迁移包超过 32 GiB，请重新选择。" :
    capacity && file.size > capacity.maxUploadBytes ?
      `上传和解密至少需要 ${formatBytes(file.size * 3 + 64 * 1024 ** 2)} 临时空间，当前可用 ${formatBytes(capacity.availableBytes)}。` : "");
  const valid = Array.from(password).length >= 12 && Array.from(password).length <= 1024;
  const canSubmit = !pending && !capacityError && valid && (!exporting || saved);
  async function submit(event) {
    event.preventDefault();
    if (!canSubmit) return;
    setError("");
    try { await onSubmit(password, includeGlobal); }
    catch (err) { if (err.name !== "AbortError") setError(err.message); }
  }

  async function copy() {
    try {
      await navigator.clipboard.writeText(password);
      setCopied(true);
    } catch {
      setVisible(true);
      input.current?.select();
      setError("无法使用剪贴板，请手动复制迁移口令。");
    }
  }

  return <Dialog title={exporting ? "导出账号迁移包" : "导入账号迁移包"} pending={pending} onClose={onClose} name="package-dialog">
    <form onSubmit={submit}>
      {exporting ? <>
        <p className="review-name">{source.displayName}</p>
        <p className="dialog-meta">{modeName(source)} · {source.profileId} · {source.sessionCount} 个会话</p>
        {selectedIndexes && <p className="dialog-note">仅导出选中的会话、关联分支和附件，包含这些项目的共享记忆。</p>}
        <label className="option-check"><input type="checkbox" checked={includeGlobal} disabled={pending}
          onChange={(event) => setIncludeGlobal(event.target.checked)} />包含全局记忆（规则、指令、技能等）</label>
      </> : <p className="dialog-meta package-file"><Lock size={14} />{file.name} · {formatBytes(file.size)}</p>}
      <label className="field-label" htmlFor="passphrase">迁移口令</label>
      <div className="input-field">
        <input id="passphrase" className="mono-input" ref={input} type={visible ? "text" : "password"} autoComplete="new-password"
          aria-describedby="passphrase-help" data-autofocus required disabled={pending} value={password}
          onChange={(event) => { setPassword(event.target.value); setCopied(false); setSaved(false); setError(""); }} />
        <IconButton label={visible ? "隐藏口令" : "显示口令"} onClick={() => setVisible(!visible)}>
          {visible ? <EyeOff size={16} /> : <Eye size={16} />}
        </IconButton>
        {exporting && <IconButton label="复制口令" onClick={copy}>{copied ? <Check size={16} /> : <Copy size={16} />}</IconButton>}
      </div>
      <p id="passphrase-help" className="dialog-note" aria-live="polite">{copied ? "口令已复制。请单独妥善保存。" : "使用 12 至 1024 个字符。"}
        {exporting ? "本工具不会保存口令，遗失后无法打开迁移包。" : "只在本机解密，确认同步后才写入目标工作区。"}</p>
      {exporting && <label className="option-check save-key"><input type="checkbox" checked={saved} disabled={pending}
        onChange={(event) => setSaved(event.target.checked)} />我已保存迁移口令</label>}
      {error && <p className="form-error" role="alert">{error}</p>}
      {capacityError && <p className="form-error" role="alert">{capacityError}</p>}
      {uploadId && !pending && <p className="dialog-note">将使用已上传的本机副本，无需再次传入文件。</p>}
      {progress != null && <div className="upload-meter">
        <progress value={progress} max="1" aria-label="传入本机服务进度" />
        <span>{Math.round(progress * 100)}%</span>
        <button type="button" className="secondary-button" onClick={cancelUpload}>取消上传</button>
      </div>}
      <button type="submit" className="primary-button dialog-submit" disabled={!canSubmit}>
        {pending ? <LoaderCircle className="spin" size={16} /> : exporting ? <Download size={16} /> : <Upload size={16} />}
        {pending ? (progress != null ? "正在传入本机服务" : "正在提交") : exporting ? "加密并导出" : "打开迁移包"}
      </button>
    </form>
  </Dialog>;
}

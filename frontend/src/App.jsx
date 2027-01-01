import {
  AlertCircle, ArrowLeftRight, Check, CheckCircle2, ChevronRight, CircleAlert, Download, HardDrive, History,
  LoaderCircle, Menu, PanelLeftClose, PanelLeftOpen, RefreshCw, Settings, ShieldCheck, Upload, X,
} from "lucide-react";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { apiRequest, countChanges, emptySelection, previewUrl, selectionForJob, terminalStatuses, uploadPackage } from "./api.js";
import { accountName, formatDate, formatRelative } from "./format.js";
import SwitchCheck from "./SwitchCheck";
import ScopeDialog from "./ScopeDialog";
import HistoryView from "./HistoryView";
import { EmailDialog, PackageDialog, SettingsView } from "./Preferences";
import RestoreDialog from "./RestoreDialog";
import Storage, { RemoveDialog } from "./Storage";
import SyncView, { HealthDialog, SyncReview } from "./SyncView";
import { useActivity } from "./useActivity.js";
import { eventTitle, TaskDialog, useTasks } from "./Tasks";
import { AppMark, Avatar, canFocus, Dialog, IconButton, trapTab } from "./ui";

const views = [
  { id: "sync", label: "账号同步", icon: ArrowLeftRight, intro: "选择来源和目标工作区，核对 Claude Code 会话与项目记忆。" },
  { id: "history", label: "运行记录", icon: History, intro: "查看任务详情，或从写入前的备份恢复。" },
  { id: "storage", label: "本机存储", icon: HardDrive, intro: "管理本机保存的迁移包、已解密副本和未打开的文件。" },
  { id: "settings", label: "设置", icon: Settings, intro: "管理本机自动同步、登录启动和界面外观。" },
];
const statuses = { success: "已完成", warning: "需注意", failed: "未完成" };

const THEME_KEY = "crs-theme";
const SIDEBAR_KEY = "crs-sidebar";

function readStored(key, fallback) {
  try {
    return window.localStorage.getItem(key) ?? fallback;
  } catch {
    return fallback;
  }
}

function writeStored(key, value) {
  try {
    if (value == null) window.localStorage.removeItem(key);
    else window.localStorage.setItem(key, value);
  } catch {
    // Storage can be unavailable in private windows; the choice then lasts for this visit only.
  }
}

function normalizeTheme(value) {
  return value === "light" || value === "dark" ? value : "system";
}

function applyTheme(theme) {
  const root = document.documentElement;
  const forced = theme === "light" || theme === "dark";
  if (forced) root.dataset.theme = theme;
  else delete root.dataset.theme;
  // Keep the browser chrome (Safari tab bar) in step with an explicit choice.
  document.querySelectorAll('meta[name="theme-color"][data-scheme]').forEach((meta) => {
    const scheme = meta.dataset.scheme;
    meta.setAttribute("media", forced ? (scheme === theme ? "all" : "not all") : `(prefers-color-scheme: ${scheme})`);
  });
}

function selectedView() {
  const id = window.location.hash.slice(1);
  return views.some((v) => v.id === id) ? id : "sync";
}

export default function App() {
  const [state, setState] = useState(null);
  const [view, setView] = useState(selectedView);
  const [historyData, setHistoryData] = useState(null);
  const [initialEventId, setInitialEventId] = useState(null);
  const [selection, setSelection] = useState(emptySelection);
  const [dirty, setDirty] = useState(true);
  const [mappingDraft, setMappingDraft] = useState(false);
  const [refreshing, setRefreshing] = useState(true);
  const [error, setError] = useState("");
  const [toast, setToast] = useState(null);
  const [pending, setPending] = useState(false);
  const [dialog, setDialog] = useState(null);
  const [retryFile, setRetryFile] = useState(null);
  const [progress, setProgress] = useState(null);
  const [revision, setRevision] = useState(0);
  const [theme, setTheme] = useState(() => normalizeTheme(readStored(THEME_KEY, "system")));
  const [sidebarCollapsed, setSidebarCollapsed] = useState(() => readStored(SIDEBAR_KEY, "") === "collapsed");
  const [drawerOpen, setDrawerOpen] = useState(false);

  const preview = useRef(null);
  const historyRequest = useRef(0);
  const uploadRequest = useRef(null);
  const requestLock = useRef(false);
  const fileInput = useRef(null);
  const mainRef = useRef(null);
  const menuButton = useRef(null);
  const drawerClose = useRef(null);
  const collapseButton = useRef(null);
  const expandButton = useRef(null);
  const sidebarRef = useRef(null);
  const sidebarToggled = useRef(false);
  const drawerWasOpen = useRef(false);
  const [refreshQueued, setRefreshQueued] = useState(false);
  const [loginChanged, setLoginChanged] = useState(false);
  const task = useTasks((job, external) => {
    // Another tab's import must not replace this tab's chosen source or drafts.
    const next = external && job.operation === "import" ? selection : selectionForJob(selection, job);
    if (!external && job.status === "success" && job.operation === "import") navigate("sync");
    if (job.operation === "cleanup" || job.operation === "export" || job.operation === "import") {
      setRevision((n) => n + 1);
    }
    if (external && (mappingDraft || dialog)) setRefreshQueued(true);
    else loadState(next);
    loadHistory(true);
  });
  const showProgress = task.job && !task.minimized && !dialog;
  const modalOpen = Boolean(showProgress || dialog);
  const service = useActivity({
    snapshot: state, jobId: task.job?.id,
    onChange(activity, changes) {
      if (changes.version) return;
      if (changes.jobStarted && !requestLock.current && !task.active && !modalOpen) {
        task.follow(activity.latestJob, true);
        return;
      }
      if (changes.accounts) setLoginChanged(true);
      if (changes.jobFinished || changes.settings || changes.reconnected || changes.restarted || changes.accounts) {
        setRefreshQueued(true);
      }
    },
  });
  const busy = task.active || pending || service.versionChanged;
  const hasSnapshot = state !== null;
  // Keep event-driven refreshes on the latest selection without re-running
  // an initial load every time a picker (or a background task) changes.
  const refreshCurrent = useRef(refresh);
  refreshCurrent.current = refresh;
  useEffect(() => {
    if (!refreshQueued || busy || modalOpen || mappingDraft || refreshing || service.offline) return;
    setRefreshQueued(false);
    refreshCurrent.current();
  }, [refreshQueued, busy, modalOpen, mappingDraft, refreshing, service.offline]);

  function navigate(id, eventId = null) {
    setInitialEventId(eventId);
    setDrawerOpen(false);
    setView(id);
    if (window.location.hash !== "#" + id) window.history.pushState(null, "", "#" + id);
    window.scrollTo(0, 0);
  }

  function chooseTheme(value) {
    setTheme(value);
    writeStored(THEME_KEY, value === "system" ? null : value);
  }

  function toggleSidebar(collapsed) {
    sidebarToggled.current = true;
    setSidebarCollapsed(collapsed);
  }

  function editMappings(next) {
    preview.current?.abort();
    setSelection(next);
    setRefreshing(false);
    setDirty(true);
    setMappingDraft(true);
  }

  async function loadState(next = selection) {
    preview.current?.abort();
    const request = new AbortController();
    preview.current = request;
    setSelection(next);
    setDirty(true);
    setRefreshing(true);
    setError("");
    try {
      const useBody = next.selectedIndexes != null || Object.keys(next.mappings).length > 0;
      let payload;
      if (useBody) {
        const readPreview = (token) => apiRequest("/api/preview", {
          method: "POST", token, body: next, signal: request.signal,
        });
        try { payload = await readPreview(state.csrfToken); }
        catch (err) {
          if (err.status !== 403) throw err;
          // Refresh a rotated token only for a read-only preview. Never replay a write.
          const renewed = await apiRequest("/api/state", { signal: request.signal });
          payload = await readPreview(renewed.csrfToken);
        }
      } else {
        payload = await apiRequest(previewUrl(next), { signal: request.signal });
      }
      if (request.signal.aborted) return;
      setState(payload);
      setSelection({ ...next, selectedIndexes: payload.selectedIndexes ?? null, source: payload.source?.accountKey || null, sourceProfile: payload.source?.profileId || null,
        target: payload.target?.accountKey || null, targetProfile: payload.target?.profileId || null });
      setMappingDraft(false);
      setDirty(false);
      const current = payload.latestJob;
      if (current && !terminalStatuses.has(current.status) && current.id !== task.job?.id) {
        task.follow(current, true);
      }
    } catch (err) {
      if (!request.signal.aborted) setError(err.message);
    } finally {
      if (!request.signal.aborted) setRefreshing(false);
    }
  }

  async function loadHistory(quiet = false) {
    const request = ++historyRequest.current;
    try {
      const history = await apiRequest("/api/history");
      if (request === historyRequest.current) setHistoryData(history);
    } catch (err) {
      if (!quiet && request === historyRequest.current) setError(err.message);
    }
  }

  function refresh() {
    loadState();
    loadHistory(view !== "history");
    setRevision((n) => n + 1);
  }

  useEffect(() => {
    refreshCurrent.current();
    const onPop = () => { setView(selectedView()); setDrawerOpen(false); };
    const onStorage = (event) => {
      if (event.key === THEME_KEY) setTheme(normalizeTheme(event.newValue));
    };
    window.addEventListener("popstate", onPop);
    window.addEventListener("storage", onStorage);
    return () => {
      preview.current?.abort();
      window.removeEventListener("popstate", onPop);
      window.removeEventListener("storage", onStorage);
    };
  }, []);
  useEffect(() => {
    document.title = (views.find((item) => item.id === view)?.label || "账号同步") + " · Claude Recent Sync";
    if (view === "history") loadHistory();
  }, [view]);
  useEffect(() => { applyTheme(theme); }, [theme]);
  useEffect(() => {
    if (!toast) return;
    const timer = window.setTimeout(() => setToast(null), 3000);
    return () => window.clearTimeout(timer);
  }, [toast]);
  useEffect(() => {
    writeStored(SIDEBAR_KEY, sidebarCollapsed ? "collapsed" : null);
    if (sidebarToggled.current) {
      sidebarToggled.current = false;
      (sidebarCollapsed ? expandButton : collapseButton).current?.focus();
    }
  }, [sidebarCollapsed]);

  useEffect(() => {
    const narrow = window.matchMedia("(max-width: 1000px)");
    const onChange = (event) => {
      if (event.matches) return;
      const hadFocus = sidebarRef.current?.contains(document.activeElement);
      setDrawerOpen(false);
      if (hadFocus) {
        window.requestAnimationFrame(() => {
          if (canFocus(document.activeElement)) return;
          [collapseButton.current, expandButton.current, document.querySelector(".sidebar-nav .active")].find(canFocus)?.focus();
        });
      }
    };
    narrow.addEventListener("change", onChange);
    return () => narrow.removeEventListener("change", onChange);
  }, []);

  // Layout effect so the page is interactive again before a closing dialog restores focus.
  useLayoutEffect(() => {
    if (mainRef.current) mainRef.current.inert = drawerOpen || modalOpen;
    if (sidebarRef.current) sidebarRef.current.inert = modalOpen;
    document.documentElement.classList.toggle("drawer-lock", drawerOpen || modalOpen);
  }, [drawerOpen, modalOpen, hasSnapshot]);

  useEffect(() => {
    if (!drawerOpen) {
      if (drawerWasOpen.current) {
        drawerWasOpen.current = false;
        if (window.matchMedia("(max-width: 1000px)").matches && !document.querySelector(".modal-backdrop")) {
          menuButton.current?.focus();
        }
      }
      return undefined;
    }
    drawerWasOpen.current = true;
    let frame;
    let tries = 0;
    const focusDrawer = () => {
      if (document.activeElement !== document.body && document.activeElement !== menuButton.current) return;
      drawerClose.current?.focus();
      if (document.activeElement !== drawerClose.current && tries++ < 4) frame = requestAnimationFrame(focusDrawer);
    };
    focusDrawer();
    const onKey = (event) => {
      if (event.key === "Tab" && sidebarRef.current && !document.querySelector(".modal-backdrop")) {
        trapTab(event, sidebarRef.current);
      }
      if (event.key === "Escape" && !document.querySelector(".modal-backdrop")) setDrawerOpen(false);
    };
    document.addEventListener("keydown", onKey);
    return () => {
      window.cancelAnimationFrame(frame);
      document.removeEventListener("keydown", onKey);
    };
  }, [drawerOpen]);

  // A submission owns the controls until the server accepts it. A failed POST
  // is never re-sent automatically: the server may have already started a job.
  async function submit(path, body, operation, { reportHere = true } = {}) {
    if (service.versionChanged) {
      setDialog(null);
      return;
    }
    if (task.active || requestLock.current) return;
    requestLock.current = true;
    setPending(true);
    setError("");
    try {
      const response = await apiRequest(path, { method: "POST", token: state.csrfToken, body });
      if (response.jobId) {
        // Keep only the local upload handle for retries. Never retain a passphrase or File.
        setRetryFile(operation === "import" ? { jobId: response.jobId, uploadId: body.uploadId,
          file: { name: dialog.file.name, size: dialog.file.size } } : null);
        setDialog(null);
        task.follow({ id: response.jobId, operation, status: "queued", steps: [] });
      } else if (response.settings) {
        setDialog(null);
        setState((old) => ({ ...old, settings: response.settings }));
        setToast("设置已保存");
      }
    } catch (err) {
      if (!reportHere) throw err;
      setDialog(null);
      if (operation === "sync" || !err.status || err.status === 403) setDirty(true);
      setError(err.status ? err.message : "无法确认本机服务是否收到请求，请先刷新并检查运行记录。");
    } finally {
      requestLock.current = false;
      setPending(false);
    }
  }

  function showImport() {
    setDrawerOpen(false);
    fileInput.current?.click();
  }
  function openUpload({ uploadId, file }) {
    if (task.job && !task.active) task.hide();
    setDialog({ type: "package", mode: "import", file, uploadId });
  }
  function showExport() {
    setDrawerOpen(false);
    setDialog({ type: "package", mode: "export", source: state.source, selectedIndexes: state.selectedIndexes });
  }
  async function runPackage(password, includeGlobal) {
    if (dialog.mode === "export") {
      return submit("/api/packages/export", {
        source: dialog.source.accountKey, sourceProfile: dialog.source.profileId, password, includeGlobal,
        selectedIndexes: dialog.selectedIndexes, exportVersion: dialog.source.exportVersion,
      }, "export", { reportHere: false });
    }
    if (requestLock.current) return;
    let uploadId = dialog.uploadId;
    if (!uploadId) {
      requestLock.current = true;
      setPending(true);
      setProgress(0);
      const request = new AbortController();
      uploadRequest.current = request;
      try {
        uploadId = await uploadPackage(dialog.file, state.csrfToken, setProgress, request.signal);
        setDialog((old) => ({ ...old, uploadId }));
      } finally {
        setProgress(null);
        setPending(false);
        requestLock.current = false;
        uploadRequest.current = null;
      }
    }
    return submit("/api/packages/open", { uploadId, password }, "import", { reportHere: false });
  }
  function updateSettings(updates) {
    if (updates.autoSync) setDialog({ type: "automatic" });
    else submit("/api/settings", updates);
  }
  function closeDialog() { if (!requestLock.current) setDialog(null); }
  function startSync() {
    if (dirty || !dialog.snapshot.planId || state.planId !== dialog.snapshot.planId) {
      setDialog(null);
      setError("比较结果已改变，请先刷新再核对。");
      return;
    }
    submit("/api/sync", { planId: dialog.snapshot.planId }, "sync");
  }
  if (!state) return (
    <main className="boot-screen">
      <AppMark size={40} className="boot-mark" />
      {refreshing ? <span className="boot-status" role="status"><LoaderCircle className="spin" size={16} />正在读取 Claude 本地会话</span> : <>
        <span className="boot-status boot-error" role="alert"><AlertCircle size={16} />{error || "无法读取本地会话"}</span>
        <button type="button" className="primary-button" onClick={() => loadState(emptySelection())}>重试</button>
      </>}
    </main>
  );

  const totalChanges = dirty || state.blockers.length ? 0 : countChanges(state);
  const loggedIn = state.accounts.filter((account) => account.isLoggedIn && !account.isPackage);
  const loginName = loggedIn.length > 1 ? `${loggedIn.length} 个已登录账号` : loggedIn.length ? accountName(loggedIn[0]) : "未检测到登录账号";
  const recentEvents = historyData?.events.slice(0, 5) || [];
  const page = views.find((item) => item.id === view);
  const exportDisabled = busy || dirty || !state.source?.sessionCount || !state.source?.health.ok ||
    state.source.accountKey.startsWith("package:");
  const offline = service.offline || task.connectionError || error.includes("本机服务");
  const activeLogin = state.accounts.find((row) => row.key === state.activity?.activeAccountKey);
  const usePackage = (key) => {
    navigate("sync");
    loadState({ ...selection, source: key, sourceProfile: null, includeGlobal: false,
      mappings: {}, selectedIndexes: null, mode: "merge" });
  };

  return <div className={`app-shell ${sidebarCollapsed ? "sidebar-collapsed" : ""} ${drawerOpen ? "drawer-open" : ""}`}>
    <aside className="sidebar" id="app-sidebar" aria-label="侧栏" ref={sidebarRef}
      role={drawerOpen ? "dialog" : undefined} aria-modal={drawerOpen || undefined}>
      <div className="sidebar-header">
        <div className="brand" title="Claude Recent Sync">
          <AppMark size={23} /><span className="brand-name">Claude Recent Sync</span>
        </div>
        <IconButton className="sidebar-collapse" label="收起侧栏" ref={collapseButton} aria-controls="app-sidebar"
          aria-expanded={!sidebarCollapsed} onClick={() => toggleSidebar(true)}><PanelLeftClose size={17} /></IconButton>
        <IconButton className="drawer-close" label="关闭侧栏" ref={drawerClose} onClick={() => setDrawerOpen(false)}><X size={18} /></IconButton>
      </div>
      <nav className="sidebar-nav" aria-label="视图">
        {views.map(({ id, label, icon: Icon }) =>
          <button type="button" key={id} className={`sidebar-item ${view === id ? "active" : ""}`} aria-label={id === "sync" && totalChanges ? `${label} ${totalChanges} 项待处理` : label}
            title={label} aria-current={view === id ? "page" : undefined} onClick={() => navigate(id)}>
            <Icon size={17} /><span className="sidebar-text">{label}</span>
            {id === "sync" && totalChanges > 0 && <span className="nav-count">{totalChanges}</span>}
          </button>)}
      </nav>
      <div className="sidebar-actions">
        <span className="sidebar-label">跨 Mac 迁移</span>
        <button type="button" className="sidebar-item" aria-label="导入迁移包" title="导入迁移包"
          disabled={busy || refreshing} onClick={showImport}><Upload size={16} /><span className="sidebar-text">导入迁移包</span></button>
        <button type="button" className="sidebar-item" aria-label="导出来源账号"
          title={exportDisabled ? "请先选择有可用会话的本机来源账号" : "导出来源账号"} disabled={exportDisabled} onClick={showExport}>
          <Download size={16} /><span className="sidebar-text">导出来源账号</span>
        </button>
        <input ref={fileInput} type="file" accept=".crsync" className="file-input" aria-label="账号迁移包文件"
          onChange={(event) => {
            const file = event.target.files?.[0];
            if (file) setDialog({ type: "package", mode: "import", file });
            event.target.value = "";
          }} />
      </div>
      <div className="sidebar-recents">
        <span className="sidebar-label">最近任务</span>
        {!recentEvents.length && <span className="sidebar-empty">尚无运行记录</span>}
        {recentEvents.map((event) => (
          <button type="button" className="recent-item" key={event.jobId || event.id}
            title={`${formatDate(event.completedAt)} · ${eventTitle(event)} · ${statuses[event.status] || "未知状态"}`}
            onClick={() => navigate("history", event.jobId || event.id)}>
            {event.status === "success" ? <CheckCircle2 className="recent-ok" size={14} /> :
              <CircleAlert className={event.status === "failed" ? "recent-error" : "recent-warn"} size={14} />}
            <span className="recent-title">{eventTitle(event)}<span className="visually-hidden">，{statuses[event.status]}</span></span>
            <span className="recent-time">{formatRelative(event.completedAt)}</span>
          </button>
        ))}
      </div>
      <div className="sidebar-footer">
        <div className="sidebar-account" title={loggedIn.map((a) => `${accountName(a)} · ${a.modeLabel}`).join("\n") || loginName}>
          <Avatar label={loggedIn.length === 1 ? loginName : null} />
          <div><strong>{loginName}</strong><span>{loggedIn.length === 1 ? loggedIn[0].modeLabel + " · 当前登录" :
            loggedIn.length > 1 ? "普通模式和第三方模式" : "打开 Claude Code 后刷新"}</span></div>
        </div>
        <div className="sidebar-meta"><span><ShieldCheck size={13} />仅在本机处理</span><span>v{state.version}</span></div>
      </div>
    </aside>
    <div className="drawer-scrim" aria-hidden="true" onClick={() => setDrawerOpen(false)} />
    <div className="main-column" ref={mainRef}>
      <header className="main-header">
        <IconButton className="menu-button" label="打开侧栏" ref={menuButton} aria-controls="app-sidebar"
          aria-expanded={drawerOpen} onClick={() => setDrawerOpen(true)}><Menu size={18} /></IconButton>
        {sidebarCollapsed && <IconButton className="expand-button" label="展开侧栏" ref={expandButton} aria-controls="app-sidebar"
          aria-expanded={false} onClick={() => toggleSidebar(false)}><PanelLeftOpen size={18} /></IconButton>}
        <div className="header-title"><AppMark size={18} className="header-mark" /><span>Claude Desktop</span>
          <ChevronRight size={13} /><span className="header-view">{page.label}</span>
        </div>
        <div className="header-actions">
          {view === "sync" && <button className="handoff-action" type="button" disabled={busy || refreshing || offline}
            onClick={() => setDialog({ type: "switch-check" })}><ShieldCheck size={15} />换号自检</button>}
          <span className={`local-status ${offline ? "offline" : ""}`}><span />{offline ? "连接中断" : "本机运行"}</span>
          <IconButton label="刷新" onClick={refresh} disabled={refreshing || busy}>
            <RefreshCw className={refreshing ? "spin" : ""} size={16} />
          </IconButton>
        </div>
      </header>
      <main className="workspace">
        <div className={`page-intro ${view === "sync" && state.source && state.target ? "is-paired" : ""}`}>
          <h1 tabIndex={-1}>{page.label}</h1>
          <p>{page.intro}</p>
        </div>
        {service.versionChanged && <div className="service-change" role="alert">
          <RefreshCw size={16} /><span>本机服务已更新。请重新载入界面后继续。</span>
          <button type="button" className="secondary-button" onClick={() => window.location.reload()}>重新载入</button>
        </div>}
        {service.offline && !error && !service.versionChanged && <div className="service-change" role="status">
          <AlertCircle size={16} /><span>与本机服务的连接已中断。已保留当前选择，正在尝试重连。</span>
        </div>}
        {loginChanged && view === "sync" && !refreshQueued && !refreshing && <div className="service-change" role="status">
          <AlertCircle size={16} /><span>Claude 登录状态已变化。请核对目标账号。</span>
          {activeLogin && activeLogin.key !== selection.target && <button type="button" className="secondary-button"
            disabled={busy || mappingDraft} onClick={() => {
              setLoginChanged(false);
              loadState({ ...selection, target: activeLogin.key, targetProfile: null });
            }}>使用当前登录账号</button>}
          <IconButton label="关闭账号提示" onClick={() => setLoginChanged(false)}><X size={15} /></IconButton>
        </div>}
        {error && <div className="error-banner" role="alert">
          <AlertCircle size={17} /><span>{error}</span>
          {dirty && <button type="button" className="secondary-button" onClick={() => loadState(emptySelection())}>重新选择</button>}
          {!dirty && <IconButton label="关闭" onClick={() => setError("")}><X size={16} /></IconButton>}
        </div>}
        {task.job && task.minimized && <div className="task-banner">
          <button onClick={task.show} type="button">
            {task.active ? <LoaderCircle className="spin" size={16} /> : task.job.status === "success" ? <CheckCircle2 size={16} /> : <AlertCircle size={16} />}
            <b>{eventTitle(task.job)}</b>
            <span>{task.connectionError ? "正在重连" : task.active ? "进行中" : statuses[task.job.status] || "需要核对"}</span>
            <span className="task-details">查看详情 <ChevronRight size={14} /></span>
          </button>
          {!task.active && <IconButton label="关闭任务提示" onClick={task.hide}><X size={14} /></IconButton>}
        </div>}
        {view === "sync" && <SyncView snapshot={state} selection={selection} onSelection={loadState} onDraft={editMappings}
          onScope={() => setDialog({ type: "scope", snapshot: state })}
          onEmail={(account) => setDialog({ type: "email", account })} onInspect={(account) => setDialog({ type: "health", account })}
          onReview={(snapshot) => setDialog({ type: "review", snapshot })} onImport={showImport} onExport={showExport}
          onRefresh={refresh} loading={refreshing} busy={busy || service.offline} dirty={dirty} mappingDraft={mappingDraft} error={error} />}
        {view === "history" && <HistoryView data={historyData} initialEventId={initialEventId} onClearInitialEvent={() => setInitialEventId(null)}
          accounts={state.accounts} onReveal={(path) => submit("/api/reveal", { path })}
          onRestore={(backup) => setDialog({ type: "restore", backup })} busy={busy} />}
        {view === "settings" && <SettingsView settings={state.settings} onUpdate={updateSettings}
          saving={busy || refreshing} theme={theme} onThemeChange={chooseTheme} />}
        {view === "storage" && <Storage revision={revision} accounts={state.accounts} busy={busy || refreshing}
          onRemove={(item) => setDialog({ type: "remove", item })} onUse={usePackage}
          onOpen={openUpload} events={historyData?.events} />}
        <p className="workspace-footnote"><ShieldCheck size={13} />仅处理本机数据，与 Anthropic 无官方关联。</p>
      </main>
    </div>
    {dialog?.type === "switch-check" && <SwitchCheck accounts={state.accounts} onClose={closeDialog}
      onSettings={() => { closeDialog(); navigate("settings"); }} />}
    {showProgress && <TaskDialog task={task}
      retryImport={retryFile?.jobId === task.job.id ? () => openUpload(retryFile) : null} />}
    {dialog?.type === "scope" && <ScopeDialog snapshot={dialog.snapshot} onClose={closeDialog}
      onApply={(selectedIndexes) => {
        setDialog(null);
        loadState({ ...selection, selectedIndexes, mode: selectedIndexes ? "merge" : selection.mode });
      }} />}
    {dialog?.type === "review" && <SyncReview snapshot={dialog.snapshot} onClose={closeDialog} onConfirm={startSync} pending={pending} />}
    {dialog?.type === "health" && <HealthDialog account={dialog.account} pending={pending} onClose={closeDialog} onCheck={() =>
      submit("/api/check", { accountKey: dialog.account.accountKey, profileId: dialog.account.profileId }, "check")} />}
    {dialog?.type === "restore" && <RestoreDialog backup={dialog.backup} token={state.csrfToken} accounts={state.accounts}
      onCancel={closeDialog} onConfirm={(body) => submit("/api/restore", body, "restore", { reportHere: false })} pending={pending} />}
    {dialog?.type === "package" && <PackageDialog {...dialog} pending={pending} onClose={closeDialog} onSubmit={runPackage}
      progress={progress} cancelUpload={() => uploadRequest.current?.abort()} />}
    {dialog?.type === "email" && <EmailDialog account={dialog.account} token={state.csrfToken} onClose={closeDialog}
      onSaved={() => { setDialog(null); loadState(); }} />}
    {dialog?.type === "remove" && <RemoveDialog item={dialog.item} accounts={state.accounts} pending={pending}
      onClose={closeDialog} onConfirm={() => submit("/api/storage/remove", { id: dialog.item.id }, "cleanup")} />}
    {dialog?.type === "automatic" && <Dialog title="开启换号自动同步？" onClose={closeDialog} pending={pending}>
      <p className="review-info">普通模式换号后，合并上个账号的可用入口。保留目标独有入口、同一转录的较新进度和已确认的后续分支。</p>
      <p className="dialog-note">找不到转录或分支有冲突时，跳过相关入口并提示核对。工作区不明确、索引损坏或登录变化时会停止写入。写入前自动备份。</p>
      <div className="dialog-actions">
        <button className="secondary-button" type="button" data-autofocus disabled={pending} onClick={closeDialog}>取消</button>
        <button className="primary-button" type="button" disabled={pending} onClick={() => submit("/api/settings", { autoSync: true })}>开启自动同步</button>
      </div>
    </Dialog>}
    {toast && <div className="toast" role="status"><Check size={15} />{toast}</div>}
  </div>;
}

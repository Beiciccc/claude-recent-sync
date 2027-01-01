# Changelog

## 0.5.2

- **保护往返换号的历史**　核对双边的完整分支 ID 和项目路径。保留目标较新进度，跳过正在运行的目标更新，检测延迟复查期间的回退、截短和替换。
- **说明哪些记录可用**　换号自检区分未归档会话、全部转录和旧分支。提示缺失的工作目录、只有 API 报错的记录和目标原有的异常。检查过全部记录的转录若只有元数据，或显式的会话标识均不匹配，将跳过自动合并。
- **隔离演练**　新增 `scripts/check_code_resume.py`，使用合成消息和本机测试服务，在不切换真实账号的情况下检查 A → B → A 续聊、项目记忆和项目隔离。

Automatic transfers now preserve both sides’ branch links and project paths and detect regressing progress. The switch check distinguishes active sessions, unavailable directories and failed requests. A macOS smoke test can exercise the installed Code client with a disposable workspace and a local test service. Existing backup and migration formats remain compatible.

## 0.5.1

- **换号自检**　从当前普通模式账号出发，只读检查各目标工作区可接续的会话、旧分支和共享记忆。
- **自动合并**　保留目标较新的同一分支或明确接续的后续分支，单独报告失联或冲突入口，继续合并其余可用会话。连续换号和新账号工作区延迟出现时会重新核对。
- **结果核验**　运行记录显示接续数量、较新目标、旧分支和记忆校验结果。文件可用性不保证模型能回忆所有旧消息。

The dashboard adds a read-only switch check. The watcher preserves newer continuations, separates unresolved entries from safe changes, rechecks the login before committing, and verifies linked transcripts and shared memory after the switch. Manual merge, mirror and package formats are unchanged.

## 0.5.0

[简体中文使用说明](docs/README.zh-CN.md) · [English guide](README.md)

- **合并与镜像**　图形界面默认合并。可按项目或会话选择范围，跳过目标进度较新的入口，确认前核对账号、工作区、分支和预计会话数量。
- **迁移与恢复**　新增共享文件覆盖提示、路径冲突检查、已上传文件重试、本机副本管理及恢复差异预览。保护其他工作区仍在使用的转录。
- **界面与性能**　浅色、深色与窄窗口重新排版，支持搜索、筛选、分页、任务收起、断线重连和多窗口状态同步。日常快检与逐行完整检查分开。
- **兼容性**　保留格式 1 迁移包和旧版索引备份读取。命令行完整镜像保持原语义。升级后请刷新旧页面，恢复操作须使用新的预览结果。

### Upgrade notes

- Default GUI and automatic transfers now merge. Target-only entries survive. Full CLI mirrors retain their previous default. Partial transfers are always merges.
- The source picker supports individual sessions, partial exports and newer-target warnings. Comparison filters only affect display. The CLI adds `sessions`, repeated `--session` options and `doctor --quick`.
- Backup previews verify snapshots and show shared-file changes. HTTP restores require a fresh, one-use `restorePlanId` from `POST /api/restore/preview`. Reload the dashboard after upgrading.
- Existing format 1 packages and legacy backups remain readable. Import can overwrite shared files even in merge mode. Review the memory, transcript and attachment lists before confirming.
- The macOS installer verifies a staged build before replacing the app. A service from a previous version must exit before the new one can start.

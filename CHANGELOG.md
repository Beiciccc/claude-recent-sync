# Changelog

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

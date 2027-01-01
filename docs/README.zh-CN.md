# Claude Recent Sync

[English](../README.md) · [版本记录](../CHANGELOG.md)

在同一台 Mac 上切换 Claude Desktop 账号后，找回 **Code** 会话入口。也可以选几个项目的会话，导出加密迁移包，在另一台 Mac 上继续工作。

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="dashboard-dark.png">
  <img alt="两个工作区合并预览，显示新增、更新、保留的会话和分支变化" src="dashboard.png">
</picture>

## 先选同步方式

| 你的目标 | 操作 | 目标工作区会发生什么 |
| --- | --- | --- |
| 日常换号，保留两边的会话 | **合并**，图形界面默认 | 新增来源入口，更新 ID 相同的入口，保留目标独有入口 |
| 只带走部分会话 | 点来源工作区旁的 **全部 … 个会话** | 只合并勾选的入口，目标其他入口不动 |
| 让目标列表与来源一致 | 手动选择 **镜像** | 还会移除目标独有入口。本机索引镜像会保留原始转录 |
| 把工作搬到另一台 Mac | **导出来源账号** → **导入迁移包** | 打开时仅解密和比较，核对并确认后才写入 |
| 撤销一次操作 | **运行记录 → 本机备份 → 恢复** | 先预览变更，再备份当前状态，最后按快照恢复 |

**合并按入口 ID 匹配。** 同一入口以来源为准，标题相同的两个不同会话仍能分别保留。列表搜索、筛选和排序只影响浏览。要限制写入范围，请使用来源工作区旁的会话选择器。

## 安装和升级

需要 macOS 12 或更高版本、Python 3.9 或更高版本，以及支持 PBKDF2 的 OpenSSL 或 LibreSSL。仓库包含构建好的界面，日常使用无需安装 Node.js。

```bash
git clone https://github.com/Beiciccc/claude-recent-sync.git
cd claude-recent-sync
./scripts/install-macos-app.sh
open "$HOME/Applications/Claude Recent Sync.app"
```

应用会在浏览器打开 [本机控制台](http://127.0.0.1:47631)。安装器使用本机 Python，先构建临时应用并检查资源和本地签名，验证成功后再替换旧版。通过 `PYTHON_BIN=/完整路径/python3 ./scripts/install-macos-app.sh` 可指定解释器。

已有仓库时，等待运行中的任务结束，在原仓库执行 `git pull --ff-only`，再运行安装脚本。重新打开应用后，若提示旧服务仍在运行，退出并重新登录 macOS，再打开应用。在已打开的旧标签页里刷新，确认左下角版本为 **0.5.1**。

## 本机换号

1. 在 Claude Desktop 登录目标账号，打开一次 Code。若尚未发现工作区，创建一个会话后刷新。
2. 在 **账号同步** 选择来源工作区。目标通常为当前登录账号，仍需核对邮箱、普通或第三方模式、工作区和箭头方向。不会根据修改时间替你选择来源账号。
3. 如需部分同步，点击来源旁的会话数量。按标题、目录或索引名搜索，按项目过滤，支持跨项目勾选。先清空选择再选中匹配项，就可以只带走当前项目。也可以跳过目标进度较新的会话。
4. 查看 **会话比较**。展开一行可对照标题、分支 ID、轮次、最近活动和路径。目标轮次更多或活动时间更晚时会提示。保存并结束相关工作，点 **核对并同步**，检查预计会话数，再确认。
5. 任务可收起到后台。连接中断时界面会尝试重连。延迟复查只读取数据，遇到新差异请重新核对。

![会话选择器按项目筛选，显示已选项目、会话数量和主转录体积](scope.png)

### 能看到什么

- **会话入口**是 Claude Desktop Code 的本地索引。**转录**保存对话记录，**项目记忆**由同一台 Mac 上使用该项目的账号共享。本机合并或镜像只改目标索引，不创建按账号隔离的记忆副本。
- 点击账号旁的检查状态查看异常。日常预览对不超过 1 MiB 的主转录逐行检查，对更大文件检查首尾记录。**完整检查**逐行检查整个工作区的关联主转录格式，单行上限 32 MiB。检查通过不保证 Claude 一定能续聊或找回未落盘的消息。
- 来源有异常时，可选择其余可用会话。手动本机合并允许原样保留目标中已存在、此次不改动的失联入口，并显示告警。它们仍需单独找回转录。新增缺失、索引损坏和异常转录不会被当作正常数据。
- 本机登录元数据和已知配置备份提供账号 ID 与邮箱的准确对应。点击铅笔可设置或清除显示标签，不会变更 Claude 登录或写入目标。相同邮箱在 `Claude` 和 `Claude-3p` 中仍是不同目标。标签存放在 `~/.claude/claude-recent-sync/account-emails.json`。

### 换号前检查与自动接续

点击 **账号同步 → 换号自检**。自检以普通模式下实际登录的账号为来源，按现有工作区估算切换后的可用入口。它只读取本机文件，不切换账号、不修改会话，也不创建备份。未开启自动同步时也能查看预测结果。

![模拟账号的换号自检，列出主转录、旧分支、项目记忆和每个目标的预计接续情况](switch-check.png)

1. 在 **设置** 中开启普通模式换号自动同步。登录启动是独立选项，负责登录 Mac 后在后台运行服务。新安装时两者默认关闭。
2. 保存并结束正在进行的操作，保持服务运行，再在 Claude Desktop 中换号。程序连续观察到同一个新账号后才会操作。首次登录没有工作区时，会等待最多 45 秒，请在 Claude Desktop 打开 Code。
3. 切换后看 **运行记录**。自动合并会保留目标独有入口、同一转录的较新进度，以及能通过旧分支列表确认的后续分支。无法定位的来源入口不复制，目标原有的失联入口原样保留。未能确认接续关系或仍在使用的分支会提示手动核对，其他可安全合并的会话可继续处理。
4. 在目标账号中打开原有 Code 会话，才能沿用该会话的对话记录。同项目新建会话可使用项目记忆，通常不会拥有另一会话的全部消息。

工作区不明确、文件损坏、未找到可用来源或写入前登录发生变化时，程序会停止自动写入。服务重启时以当下登录为起点，不重放停机期间的换号。运行记录中的记忆核验比较所涉项目的共享记忆文件和本机已有的全局 `CLAUDE.md`。这些文件不按账号拆分，也不会因为本机换号而重新复制。

自检不能判定模型是否会用到每条旧消息。Claude Code 会压缩长对话，且项目记忆有载入限制。请参阅 [Claude Code 项目记忆说明](https://code.claude.com/docs/zh-CN/memory)。Claude.ai 账号记忆另有[官方导入导出流程](https://support.claude.com/en/articles/12123587-import-and-export-your-memory-from-claude)。

### 在本机演练续聊

在支持 `sandbox-exec` 的 macOS 上，进入仓库运行 `python3 -B scripts/check_code_resume.py`。也可以加上 `--binary /路径/claude` 指定 Claude Code 客户端。

脚本创建两个临时工作区，用虚构会话演练 A → B → A。客户端的网络访问仅限本机测试服务。演练检查前两轮对话、项目记忆和指令是否随原会话进入请求，并检查新会话和不同项目之间的隔离。演练不会切换真实账号，也无法验证 Desktop 登录、侧栏刷新或云端模型回答。

## 迁移到另一台 Mac

**原 Mac** 选择来源账号、工作区和会话范围。即使没有目标账号也可导出。点击 **导出来源账号**，按需包含全局记忆，单独妥善保存口令，下载 `.crsync` 文件。自行使用移动硬盘、AirDrop 等方式传输。工具不会替你上传到云端。

**新 Mac** 先搬好项目文件，登录目标账号并打开 Code。点击 **导入迁移包**，选择文件并输入口令。输错后可直接重新输入，也可从 **本机存储** 继续打开，避免重复传入同一文件。

- 检查 **项目路径映射**。默认映射主目录。对目录缺失、路径过长、存储键冲突等情况，填写各自的绝对路径，点击 **应用并检查**。两个中文目录可能生成相同的 Claude 存储键。旧项目若只剩记忆文件，工具未必能判断归属，务必查看移除清单。
- 检查 **记忆比较** 和 **转录与附件**。新转录比本机文件小、其他工作区也使用这份转录时，界面会要求额外核对。体积变化只能提示风险，无法证明哪份内容更新。
- **合并只约束会话入口。** 迁移包会镜像相关项目的共享记忆目录，移除目标独有的记忆文件。全局记忆默认为不包含，启用后会覆盖包内同名全局文件。部分导出也可能带走所选会话关联项目的全部共享记忆。

| 数据 | 迁移包行为 |
| --- | --- |
| 所选入口、关联主转录、明确关联的旧分支 | 随包迁移，调整运行路径，保留历史消息原文 |
| 关联子会话、附件、文件历史 | 随所选会话打包。无关目标转录保留 |
| 全局记忆 | 可选，包括 `~/.claude/CLAUDE.md`、rules、commands、agents、skills 和已有的 codex-context |
| 项目代码、文档、项目根目录的 `CLAUDE.md` | 使用 Git、iCloud 或其他方式单独搬运 |
| 登录凭据、Cookie、钥匙串、远程授权及供应商设置 | 不作为登录配置迁移 |
| Claude.ai 网页和移动端云对话、云记忆 | 不在本工具处理范围内 |

### 本机文件与口令

迁移包沿用格式 1，使用 OpenSSL 或 LibreSSL 的 AES-256-CBC、PBKDF2 和 HMAC-SHA256。口令经标准输入交给加密进程，不写入设置或历史记录，遗失后工具无法找回。导入会先验证认证标签，再解密、检查路径及文件清单。加密文件和解包数据各有 32 GiB 上限，还需要解密、暂存和备份空间。

会话、项目记忆、附件和全局文件本身可能包含敏感内容。只打开可信的迁移包，尤其要核对规则、命令和技能。保护迁移包和已解密副本。**本机存储** 可重新下载加密导出、使用已打开的副本、继续解密或逐项移除副本。移除无法撤销，不会删除工作区、同步备份或另存的文件。

## 备份与恢复

**运行记录** 支持按类型、状态、日期和账号查找任务。打开 **本机备份** 可查看对应部署和工作区、会话数，以及是否有文件校验清单。点击 **恢复** 后会重新核验文件，预览将找回、替换和移除的入口及共享文件。目标与备份一致时无需写入。恢复空列表会清空此工作区的入口。

旧版索引备份可能只有文件计数，没有原始哈希。恢复导入备份若会移除其他工作区仍在使用的转录，工具会停止恢复。正常写入失败时会尝试回滚本次变更，遇到外部编辑会保留新版本并报告未能回滚的文件。断电或强制退出仍可能打断多文件操作，请保留重要数据的独立备份。

```text
~/.claude/backups/claude-recent-sync/   同步与恢复前的备份
~/.claude/claude-recent-sync/exports/  加密导出
~/.claude/claude-recent-sync/imports/  已解密副本
~/.claude/claude-recent-sync/uploads/  尚未打开的上传
```

## 命令行

```bash
./bin/claude-recent-sync list
./bin/claude-recent-sync sessions previous --search "项目名" --json
./bin/claude-recent-sync sessions current --issues
./bin/claude-recent-sync doctor current --quick
./bin/claude-recent-sync doctor current
./bin/claude-recent-sync diff --from previous --to current --no-delete
./bin/claude-recent-sync mirror --from previous --to current --no-delete --dry-run
./bin/claude-recent-sync ui
```

命令行保留原有语义。`previous` 按最近修改的非当前账号推断，重要操作请明确提供账号及工作区。完整 `mirror` 和 `watch` 默认镜像，使用 `--no-delete` 可保留目标独有入口。`diff`、`mirror` 和 `doctor` 支持重复传入 `--session local_实际索引名.json`，名称取自 `sessions`。指定部分入口的传输始终合并。

## 开发与演示

```bash
python3 -B scripts/demo.py --port 0
PYTHONPATH=src python3 -m unittest discover -s tests -v
cd frontend
npm ci
npm test
npm run build
npx playwright install chromium
npm run test:browser
cd ..
python3 scripts/check_release.py
```

演示服务使用临时目录与示例账号，关闭监听器，不操作真实工作区。支持 `--scenario single`、`empty`、`gaps`，按 Ctrl+C 清理。前端开发使用 Node.js 22.12+。浏览器测试默认使用本机 Chrome 或 Playwright Chromium，设置 `CRS_BROWSER=webkit` 或 `firefox` 可切换引擎。发布时需将构建输出 `src/claude_recent_sync/web_dist` 与源码一起提交。

这是非官方工具。Claude Desktop 的本地存储布局可能随版本变化。[MIT 许可证](../LICENSE)

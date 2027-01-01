# Claude Recent Sync

[![macOS 12+](https://img.shields.io/badge/macOS-12%2B-111111?logo=apple)](https://www.apple.com/macos/)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-d97757.svg)](LICENSE)

[简体中文](docs/README.zh-CN.md) · [Changes in 0.5.2](CHANGELOG.md)

Move **Claude Desktop Code** sessions between local accounts or continue selected projects on another Mac. Preview the destination before writing, inspect branch changes and restore from a backup if needed.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/dashboard-dark.png">
  <img alt="Preview of a merge between two workspaces, with added, updated and retained sessions" src="docs/dashboard.png">
</picture>

## Choose what to move

| Goal | Control in the app | Effect |
| --- | --- | --- |
| Keep work from both accounts | **合并** (Merge), the default in the interface | Add source entries, update matching IDs and retain target-only entries |
| Bring over a few sessions | **全部 … 个会话** (session picker) beside the source workspace | Merge only selected entries. Unselected entries stay in place |
| Make the destination list match the source | **镜像** (Mirror) | Also remove target-only entries. A local index mirror leaves the transcript files in place |
| Move to a different Mac | **导出来源账号** (Export) and **导入迁移包** (Import) | Opening the package prepares a preview. Confirm the transfer to write it |
| Undo an operation | **运行记录 → 本机备份 → 恢复** (History → Backups → Restore) | Compare with the saved snapshot, back up current state and apply the restore |

The tool matches entries by index ID. Two sessions can have the same title and remain separate. During manual transfers the source wins for a matching ID. Automatic switches protect newer progress and branch history. **Search and filters in the comparison only change the view.** Use the source session picker to restrict a transfer.

## Install or upgrade

Requires macOS 12+, Python 3.9+ and an OpenSSL or LibreSSL implementation that supports PBKDF2. The app ships with a built, Simplified Chinese interface. Node.js is only needed for frontend development.

```bash
git clone https://github.com/Beiciccc/claude-recent-sync.git
cd claude-recent-sync
./scripts/install-macos-app.sh
open "$HOME/Applications/Claude Recent Sync.app"
```

The app opens the [local dashboard](http://127.0.0.1:47631) in a browser. The installer stages the application on the destination volume, verifies its assets and ad-hoc signature, and then replaces a recognized installation. To select a Python interpreter, use `PYTHON_BIN=/path/to/python3 ./scripts/install-macos-app.sh`.

To upgrade an existing checkout, finish any active tasks, run `git pull --ff-only` and run the installer again. If the launcher detects an earlier service still running, sign out of macOS and sign back in, then open the app. Reload any old browser tabs and check for **v0.5.2** in the sidebar.

## Transfer on one Mac

1. Sign in to the intended target in Claude Desktop and open Code. If the workspace is missing, create a Code session and refresh the dashboard.
2. Under **账号同步**, choose the source account and workspace. Confirm the destination, including the ordinary or third-party deployment. The app can suggest the active target, but you always choose the source.
3. For a partial transfer, open the source session picker. Search by title, directory or index name, filter by project, sort by transcript size and select across projects. To move one project, clear the selection first, then select its matching entries. You can also deselect entries with newer target progress.
4. Expand rows under **会话比较** to compare titles, branches, turn counts, activity and paths. More turns or later activity on the target triggers a warning. Save and finish related work before proceeding.
5. Click **核对并同步** and check the account IDs, workspaces and expected changes before confirming. You can minimize the progress dialog. After an interrupted connection the app checks the task status again. The delayed verification is read-only.

![Selecting sessions in one project and reviewing the estimated size of the main transcripts](docs/scope.png)

### Shared data and checks

On one Mac, Desktop Code's account-specific entries point to transcripts and memory in a shared local project store. A local merge or mirror updates target entries only. Project memory remains shared across accounts.

Click an account's check status to see problems. Previews read all records in main transcripts up to 1 MiB and sample the first and last records in larger files. **完整检查** (Full check) reads the linked main transcripts for the whole workspace, with a 32 MiB limit per line. This checks file structure and linkage. Whether Claude can resume a particular conversation also depends on the local client and its runtime.

You can exclude problematic source entries in the picker. A manual local merge can retain an existing unlinked target entry byte for byte, with a warning. It does not recover the missing conversation. New gaps, invalid indexes and damaged records still require attention.

### Identity and automatic transfers

The app reads exact account UUID and email pairs from local CLI metadata and known configuration backups. It stores labels in `~/.claude/claude-recent-sync/account-emails.json`. Click the pencil to set or clear a display label. Labels do not change the login or the underlying destination. Ordinary `Claude` and third-party `Claude-3p` deployments remain separate even for the same email address.

### Check before switching

Click **换号自检** on the sync page. This read-only check uses the currently signed-in ordinary account, independently of the manual picker. It estimates coverage for each local destination, shows unavailable entries and prior branches, and checks shared memory. It works with automatic merging turned off.

The check separates unarchived sessions from all local entries. An entry can point to a valid transcript even if the project folder is gone or all assistant responses were API errors. Look for the corresponding notes and check the project path before continuing.

![A read-only account switch check using sample accounts](docs/switch-check.png)

1. Enable automatic merging under **设置**. Launch at login starts the background service and is a separate option. Both are off by default for a new installation.
2. Finish ongoing work. Leave the service running when you switch Claude Desktop logins. It requires two consistent observations of the destination. If a new account has no workspace yet, open Code while the watcher waits for up to 45 seconds.
3. Check **运行记录** for the outcome. Automatic merges retain target-only entries and protect newer progress on the same transcript. A newer continuation can satisfy an older entry when it explicitly lists that earlier branch. Unavailable source entries, existing unlinked targets and unresolved branches are reported separately. Independent eligible entries can still move.
4. Reopen the existing Code session for conversation history. A fresh session in the same project can use shared project memory without inheriting the earlier conversation.

Before changing an entry, the watcher checks that the chosen index preserves all known branch IDs from both sides and refers to the same working directory. A conflicting project, incomplete chain or busy target stays in place. A later read-only check detects a rollback of progress, file replacement or truncation. When a large transcript grows, the check samples the start and previous end. It cannot rule out edits to every intervening record. Run **完整检查** before switching for a full structural check of the main transcripts.

The service stops automatic writes for ambiguous workspaces, corrupt records, an unusable source or an intervening login change. On restart it establishes a fresh baseline and does not replay an offline switch. Memory verification compares the associated shared memory files and an existing global `CLAUDE.md` on the same Mac. It does not transfer credentials, running processes or unsaved state.

File availability cannot guarantee model recall. Long conversations can be compacted and [Claude Code project memory](https://code.claude.com/docs/en/memory) has loading limits. Claude.ai account memory has a [separate official import and export workflow](https://support.claude.com/en/articles/12123587-import-and-export-your-memory-from-claude).

### Rehearse a switch with the local Code client

On macOS with `sandbox-exec` available, run `python3 -B scripts/check_code_resume.py` from this checkout. Use `--binary /path/to/claude` to select a different Claude Code executable. The script creates two disposable workspaces, starts a loopback-only model stub and exercises A → B → A through the watcher. It checks that both turns, project memory and instructions reach the client request. It also checks that a new session and a different project stay separate. All messages and identities are synthetic. This does not exercise Desktop login, sidebar refresh or a hosted model.

## Move to another Mac

**On the source Mac**, choose the account, workspace and sessions. You can export without a target. Click **导出来源账号**, decide whether to include global memory, save the passphrase separately and download the encrypted `.crsync` file. Transfer it yourself using a drive, AirDrop or another channel you trust.

**On the destination Mac**, move the project files separately. Sign in to the intended account, open Code, select **导入迁移包** and enter the passphrase. If you mistype it, retry with the existing upload or resume it from **本机存储**.

- Review **项目路径映射**. The home directory is mapped automatically. Use absolute paths for moved projects and click **应用并检查**. Distinct names can map to the same flattened Claude directory. Only orphaned memory files may remain in an older project, so inspect removals even if no collision is detected.
- Review **记忆比较** and **转录与附件**. The app asks for additional confirmation when a replacement transcript is smaller or another workspace references it. Size alone does not establish which copy is newer.
- **Merge applies to session entries.** Import still mirrors the included shared project memory directories, including removal of target-only memory files. Global memory is opt-in in the interface and overwrites matching global files. Even a partial export can include all shared memory for the selected projects.

| Data | Migration scope |
| --- | --- |
| Selected indexes, main conversations and explicitly linked prior branches | Included. Runtime paths are mapped while the recorded message bodies are preserved |
| Related subagents, artifacts and file history | Included with their associated sessions. Unrelated target transcripts are retained |
| Global memory | Optional. Can include `~/.claude/CLAUDE.md`, rules, commands, agents, skills and an existing codex-context directory |
| Project code, documents and project-level `CLAUDE.md` | Move separately with Git, iCloud or your preferred workflow |
| Login credentials, cookies, Keychain, provider configuration and connector authorizations | Excluded as login and provider data |
| Claude.ai web or mobile chats, cloud memory, running processes and unsaved messages | Outside the transfer scope |

### Passphrases and local copies

Format 1 packages use OpenSSL or LibreSSL AES-256-CBC, PBKDF2 and an HMAC-SHA256 envelope. The passphrase goes to the encryption process through standard input. The app does not save it in settings or history and cannot recover a lost passphrase. Import checks the authentication tag before decryption, rejects invalid paths and links, and verifies the file manifest. The encrypted file and the unpacked payload each have a 32 GiB limit. Decryption, staging and backups require additional disk space.

Transcripts, attachments and memory files can themselves contain secrets. Open packages only from trusted sources, especially when they contain commands, rules or skills. Protect decrypted copies as you would your other Claude data. **本机存储** (Storage) lets you download an export again, select an opened snapshot, retry an upload or permanently remove an individual local copy. This leaves backups, Claude workspaces and separately saved downloads untouched.

## Backups and recovery

Search **运行记录** by account, date, task, status or error. The **本机备份** tab shows each backup's target, deployment, workspace and checksum availability. A restore rechecks the files and lists changes to entries and shared files before confirmation. If you restore an empty list, the target workspace loses its current entries. A new backup captures the state before restoring.

Legacy snapshots may have counts but no original file checksums. A restore stops if it would remove a transcript still referenced in another workspace. On a failed write, rollback attempts to undo the tool's own changes and preserve intervening edits. The app reports changes it cannot safely reverse. A crash or power loss can interrupt a multi-file operation. Keep an independent backup of important data.

```text
~/.claude/backups/claude-recent-sync/
~/.claude/claude-recent-sync/exports/
~/.claude/claude-recent-sync/imports/
~/.claude/claude-recent-sync/uploads/
```

## Command line

```bash
./bin/claude-recent-sync list
./bin/claude-recent-sync sessions previous --search "project" --json
./bin/claude-recent-sync sessions current --issues
./bin/claude-recent-sync doctor current --quick
./bin/claude-recent-sync doctor current
./bin/claude-recent-sync diff --from previous --to current --no-delete
./bin/claude-recent-sync mirror --from previous --to current --no-delete --dry-run
./bin/claude-recent-sync ui
```

The CLI retains its original aliases and defaults. `previous` uses the most recently modified non-current account. Prefer explicit account and profile IDs for important transfers. Full `mirror` and `watch` remove target-only entries unless you supply `--no-delete`. Use `--session local_example.json` with `diff`, `mirror` or `doctor`, substituting exact names from `sessions`. Repeat the option to select multiple entries. Partial transfers always merge.

## Development

Try the production UI with disposable example data in a temporary home. The demo prints its local URL, disables the real watcher and simulates login-item changes. Stop it with Ctrl+C. Alternative scenarios include `single`, `empty` and `gaps`.

```bash
python3 -B scripts/demo.py --port 0
```

Use Node.js 22.12+ for the development tools. The browser test uses an installed Mac Chrome or Playwright Chromium. To test other engines, install them with Playwright and set `CRS_BROWSER=webkit` or `CRS_BROWSER=firefox`.

```bash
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

Commit the production assets in `src/claude_recent_sync/web_dist` with UI changes. For a release, update `__version__` in `src/claude_recent_sync/__init__.py`, run `python3 scripts/check_release.py --sync-version`, then `python3 -m build` and `python3 scripts/check_release.py --dist dist`.

This is an unofficial utility with no Anthropic affiliation. Claude Desktop's local storage layout may change with future releases. [MIT license](LICENSE)

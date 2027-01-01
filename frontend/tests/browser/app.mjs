// Exercise the production build with a new temporary home and a kernel-selected port.
// There is intentionally no way to point this test at a user's running server.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { existsSync } from "node:fs";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";
import AxeBuilder from "@axe-core/playwright";
import { chromium, firefox, webkit } from "playwright";

const root = fileURLToPath(new URL("../../../", import.meta.url));
const availableChrome = existsSync("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome");
const engine = process.env.CRS_BROWSER || "chromium";
const browserType = { chromium, firefox, webkit }[engine];
if (!browserType?.launch) throw new Error("CRS_BROWSER must be chromium, firefox or webkit");
const browser = await browserType.launch(availableChrome && engine === "chromium" ? { channel: "chrome" } : {});

async function session(scenario, width, height, colorScheme, test) {
  const scratch = await mkdtemp(join(tmpdir(), "crsync-qa-"));
  const service = spawn(process.env.PYTHON || "python3", ["-B", "scripts/demo.py", "--scenario", scenario],
    { cwd: root, env: { ...process.env, HOME: scratch }, stdio: ["ignore", "pipe", "inherit"] });
  const exit = once(service, "exit");
  const lines = createInterface({ input: service.stdout });
  // Subscribe before waiting for a browser. Firefox can take longer to open
  // a window than the demo takes to print its one and only readiness line.
  const ready = Promise.race([once(lines, "line").then(([line]) => line), exit.then(() => null)]);
  const context = await browser.newContext({
    viewport: { width, height }, locale: "zh-CN", colorScheme, reducedMotion: "reduce",
  });
  const page = await context.newPage();
  page.setDefaultTimeout(10000);
  const failures = [];
  page.on("pageerror", (error) => failures.push(error.message));
  const btn = (name) => page.getByRole("button", { name, exact: typeof name === "string" });
  const label = (name) => page.getByLabel(name, { exact: true });
  const dialog = page.getByRole("dialog");
  async function audit(stage) {
    const dimensions = await page.evaluate(() => [document.documentElement.scrollWidth, innerWidth]);
    assert.equal(dimensions[0], dimensions[1], stage + " overflow");
    const report = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]).analyze();
    const errors = report.violations.map((v) => [v.id, v.nodes.slice(0, 3).map((n) => n.target)]);
    assert.deepEqual(errors, [], stage + " accessibility " + JSON.stringify(errors));
    assert.deepEqual(failures, []);
    console.log("✓", stage);
  }
  try {
    const base = await ready;
    assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/);
    assert.notEqual(new URL(base).port, "47631");
    await page.goto(base);
    await page.locator(".workspace").waitFor();
    await test({ page, base, btn, label, dialog, audit, scratch });
    assert.deepEqual(failures, []);
  } finally {
    await context.close();
    service.kill("SIGTERM");
    await exit;
    lines.close();
    await rm(scratch, { force: true, recursive: true });
  }
}

async function accountFlow({ page, base, btn, label, dialog, audit, scratch }) {
  const finish = async (text) => {
    await dialog.getByText(text, { exact: true }).waitFor({ timeout: 20000 });
    await btn("完成").click();
    await dialog.waitFor({ state: "hidden" });
  };
  const get = async (path) => (await page.request.get(base + path)).json();
  const targetCount = async () => (await get("/api/state")).target.sessionCount;
  const source = label("来源账号");
  await page.locator(".quick-choice").first().waitFor();
  await audit("explicit source picker");
  const originalEvents = await get("/api/history");
  await btn("换号自检").click();
  await dialog.getByText("需手动核对", { exact: true }).waitFor();
  await dialog.getByText("me@example.com", { exact: true }).waitFor();
  const totals = dialog.locator(".handoff-totals dd");
  assert.deepEqual(await totals.allTextContents(), ["9 / 9", "9 / 9", "无", "3"]);
  await dialog.getByText(/换号后在 Code 中打开原会话/).waitFor();
  await audit("read-only account switch check with ambiguous target");
  await page.route("**/api/switch-check", async route => {
    const response = await route.fetch();
    const sample = await response.json();
    sample.onlyApiErrors = 1;
    sample.missingProjectDirs = 1;
    sample.destinations = [{
      accountKey: "Claude/lin", profileId: "studio", status: "warning",
      covered: 8, add: 2, update: 1, retainedMissingDirs: 2, missingPrior: 1, manualReview: 1,
    }];
    await route.fulfill({ response, json: sample });
  }, { times: 1 });
  await btn("重新检查").click();
  await dialog.getByText(/助手回复均为 API 报错/).waitFor();
  await dialog.getByText("8 / 9 可关联").waitFor();
  await dialog.getByText(/另有 2 个在用项目目录不可用/).waitFor();
  await dialog.getByText(/1 份旧分支记录不可用/).waitFor();
  await dialog.getByText(/运行状态需要手动核对/).waitFor();
  await audit("switch check separates prior links and unavailable project paths");
  await btn("重新检查").click();
  await dialog.getByText("需手动核对", { exact: true }).waitFor();
  await btn("完成").click();
  assert.deepEqual(await get("/api/history"), originalEvents);
  assert.equal(await targetCount(), 9);
  await page.locator(".quick-choice").filter({ hasText: "lin@example.com" }).filter({ hasText: "studio" }).click();
  await page.locator(".cmp-sessions summary").first().waitFor();
  assert.equal(await source.inputValue(), "Claude/lin");
  assert.equal(await btn("合并").getAttribute("aria-pressed"), "true");
  assert.ok((await page.locator(".cmp-sessions summary").nth(1).boundingBox()).y < 760);
  await audit("merge preview at 1280 x 800");
  await btn("交换来源和目标").click();
  await page.waitForFunction(() => document.querySelector('[aria-label="来源账号"]').value === "Claude/me");
  await page.locator(".scope-button").click();
  await btn(/跳过目标较新的/).click();
  await dialog.getByText(/已选 7 个会话/).waitFor();
  await btn("取消").click();
  await btn("交换来源和目标").click();
  await btn("镜像").click();
  await page.locator(".summary-deleted").waitFor();
  await page.locator(".send-button").click();
  await btn("确认镜像").waitFor();
  assert.equal(await page.evaluate(() => document.activeElement.textContent), "取消");
  await page.keyboard.press("Escape");
  await dialog.waitFor({ state: "hidden" });
  assert.equal(await targetCount(), 9);
  await btn("合并").click();
  await page.locator(".summary-updated").click();
  await label("搜索会话或目录").fill("时区");
  await page.locator(".cmp-sessions summary").first().click();
  await page.getByRole("table", { name: "会话字段比较" }).waitFor();
  await audit("filtered conversation fields");
  await page.locator(".send-button").click();
  await audit("pre-write review");
  let interrupted = false;
  await page.route("**/api/jobs/*", async (route) => {
    if (!interrupted) { interrupted = true; await route.abort(); }
    else await route.continue();
  });
  await btn("确认合并").click();
  await btn("立即重试").click();
  await btn("在后台继续").click();
  await page.locator(".task-banner button").first().click();
  await finish("同步完成");
  assert.equal(await targetCount(), 12);
  await page.locator(".recent-item").first().click();
  await page.locator(".journal-expanded").waitFor();
  await btn(/本机备份/).click();
  await btn("恢复").first().click();
  await dialog.getByText("恢复后 9 个会话", { exact: true }).waitFor();
  assert.equal(await dialog.locator(".restore-details li").count(), 5);
  await audit("restore confirmation");
  await btn("确认恢复").click();
  await finish("备份已恢复");
  assert.equal(await targetCount(), 9);
  await page.locator("nav button").filter({ hasText: "账号同步" }).click();
  await btn(/检查来源工作区/).click();
  await btn("完整检查").click();
  await finish("完整检查已结束");
  await btn("导出来源账号").click();
  const password = await label("迁移口令").inputValue();
  assert.equal(await btn("加密并导出").isDisabled(), true);
  await label("我已保存迁移口令").check();
  await audit("export key acknowledgement");
  const posting = page.waitForRequest((request) => request.url().endsWith("/api/packages/export"));
  await btn("加密并导出").click();
  const submission = await posting;
  assert.match(submission.postDataJSON().exportVersion, /^[a-f0-9]{64}$/);
  const [download] = await Promise.all([page.waitForEvent("download"),
    page.getByRole("link", { name: "下载加密迁移包" }).click()]);
  const bundle = join(scratch, "example.crsync");
  await download.saveAs(bundle);
  assert.equal((await readFile(bundle)).subarray(0, 7).toString(), "CRSYNC1");
  await btn("完成").click();
  let uploads = 0;
  page.on("request", (request) => { if (request.url().endsWith("/api/packages/upload")) uploads++; });
  await label("账号迁移包文件").setInputFiles(bundle);
  await label("迁移口令").fill("wrong-demo-password");
  await btn("打开迁移包").click();
  await btn("重新输入口令").click();
  assert.equal(await label("迁移口令").inputValue(), "");
  await label("迁移口令").fill("still-wrong-demo-password");
  await btn("打开迁移包").click();
  await finish("任务未完成");
  await btn("本机存储").click();
  await btn("继续打开").click();
  await label("迁移口令").fill(password);
  await btn("打开迁移包").click();
  await finish("迁移包已打开");
  assert.equal(uploads, 1);
  assert.equal((await get("/api/storage")).items.filter((item) => item.kind === "upload").length, 0);
  console.log("✓ two wrong passphrases and recovery with a single upload");
  await page.getByRole("tab", { name: /转录与附件/ }).click();
  await page.locator(".cmp-files summary").first().waitFor();
  assert.match(await source.inputValue(), /^package:/);
  assert.equal(await targetCount(), 9);
  await audit("package preview without applying");
  await btn(/项目路径映射/).click();
  const path = page.locator(".mapping-row input").first();
  await path.fill("/Users/demo/" + "example/".repeat(40));
  assert.equal(await label("目标账号").isDisabled(), true);
  await btn("应用并检查").click();
  await page.getByText(/映射后的项目目录名过长/).waitFor();
  assert.equal(await path.isVisible(), true);
  assert.equal(await page.locator(".send-button").isDisabled(), true);
  await btn("恢复自动映射").click();
  await page.getByRole("tab", { name: /转录与附件/ }).waitFor();
  console.log("✓ editable mapping failures and reset");
  await btn("本机存储").click();
  await page.locator(".file-import").waitFor();
  await audit("local storage");
  await page.locator(".storage-row").filter({ has: page.locator(".file-import") }).getByRole("button", { name: /移除/ }).click();
  await btn("确认移除").click();
  await finish("本机副本已移除");
  assert.deepEqual((await get("/api/storage")).items.map((item) => item.kind), ["export"]);
  await page.locator("nav button").filter({ hasText: "账号同步" }).click();
  assert.equal(await source.inputValue(), "");
  assert.equal(await targetCount(), 9);
  console.log("✓ merge, reconnect, restore, check, encrypted round trip, cleanup");
}

try {
  await session("default", 1280, 800, "light", accountFlow);
  await session("default", 901, 748, "dark", async ({ page, btn, label, audit, dialog, base }) => {
    await label("来源账号").selectOption("Claude/lin");
    await page.locator(".scope-button").click();
    await btn("清空选择").click();
    assert.equal(await btn("应用范围").isDisabled(), true);
    await label("搜索来源会话").fill("访谈");
    await page.locator(".scope-list input").first().check();
    await label("搜索来源会话").fill("时区");
    await page.locator(".scope-list input").first().check();
    await btn("清空会话搜索").click();
    await btn("只看已选").click();
    assert.equal(await page.locator(".scope-list label").count(), 2);
    await audit("two selected sessions across projects");
    await page.setViewportSize({ width: 360, height: 720 });
    await audit("mobile session scope");
    await btn("应用范围").click();
    await page.locator(".scope-button.restricted").waitFor();
    assert.equal(await btn("镜像").getAttribute("aria-disabled"), "true");
    await page.locator(".send-button").click();
    await dialog.getByText(/只合并已选的 2 个会话/).waitFor();
    await btn("确认合并").click();
    await dialog.getByText("同步完成", { exact: true }).waitFor({ timeout: 20000 });
    await btn("完成").click();
    await page.getByText("已包含全部来源会话，目标独有会话保持不变。").waitFor();
    const state = await (await page.request.get(base + "/api/state")).json();
    assert.equal(state.target.sessionCount, 10);
    await page.locator(".scope-button").click();
    await label("选择匹配项（10）").check();
    await btn("应用范围").click();
    await page.locator(".send-button").getByText("3", { exact: true }).waitFor();
    await audit("selective merge preserved 8 unselected target entries");
  });
  await session("gaps", 1150, 800, "light", async ({ page, btn, label, audit, dialog }) => {
    await label("来源账号").selectOption("Claude/lin");
    await btn("选择可用会话").click();
    await dialog.getByText(/1 个异常会话已排除/).waitFor();
    await btn("应用范围").click();
    await page.locator(".scope-button.restricted").waitFor();
    await audit("unlinked source excluded and unlinked target flagged");
    await page.locator(".send-button").click();
    await dialog.getByText(/本次合并不会修复这些入口/).waitFor();
    await btn("确认合并").click();
    await dialog.getByText("已完成，有事项需留意", { exact: true }).waitFor({ timeout: 20000 });
    await dialog.getByText(/会话 ID.*missing-ideas/).waitFor();
    await audit("unresolved retained records are warnings, not silent successes");
  });
  await session("default", 1200, 800, "light", async ({ page, base, btn, label, audit, dialog }) => {
    const second = await page.context().newPage();
    await second.goto(base);
    await second.locator(".workspace").waitFor();
    const first = page;
    const wake = async () => {
      await first.bringToFront();
      await first.evaluate(() => window.dispatchEvent(new Event("focus")));
    };
    await wake();
    await label("来源账号").selectOption("Claude/lin");
    await page.locator(".cmp-sessions summary").first().waitFor();
    await second.bringToFront();
    await second.getByLabel("来源账号", { exact: true }).selectOption("Claude/lin");
    await second.getByRole("button", { name: "编辑来源邮箱" }).click();
    const longName = "shared.research-team.very-long-address.for-testing-2027@example.com";
    await second.getByLabel("邮箱地址", { exact: true }).fill(longName);
    await second.getByRole("button", { name: "保存邮箱" }).click();
    await second.locator(".picker-source .picker-name b").filter({ hasText: longName }).waitFor();
    await wake();
    await page.locator(".picker-source .picker-name b").filter({ hasText: longName }).waitFor();
    await page.setViewportSize({ width: 320, height: 500 });
    await page.locator(".send-button").click();
    await dialog.getByText(longName, { exact: true }).waitFor();
    assert.equal(await dialog.evaluate((element) => element.scrollTop), 0);
    await audit("small-window review starts at the account identities");
    await btn("取消").click();
    await page.setViewportSize({ width: 1200, height: 800 });
    await second.bringToFront();
    await second.locator(".send-button").click();
    await second.getByRole("button", { name: "确认合并" }).click();
    await second.getByRole("button", { name: "在后台继续" }).waitFor();
    await wake();
    await page.locator(".task-banner").getByText("进行中").waitFor();
    await page.locator(".task-banner").getByText("已完成").waitFor({ timeout: 16000 });
    assert.equal(await label("来源账号").inputValue(), "Claude/lin");
    assert.equal(await label("目标账号").inputValue(), "Claude/me");
    await second.close();
    await audit("two windows track the same operation without replacing selections");
    // Simulate a loopback service restart, then an installed version change.
    let status = "offline";
    await page.route("**/api/activity", async (route) => {
      if (status === "offline") return route.abort();
      const response = await route.fetch();
      const body = await response.json();
      if (status === "version") body.version = "99.0.0";
      if (status === "restart") body.serverId = "new-instance";
      return route.fulfill({ response, json: body });
    });
    await wake();
    await page.locator(".local-status.offline").waitFor();
    status = "restart";
    const reloaded = page.waitForResponse((reply) => reply.url().includes("/api/state?"));
    await wake();
    await reloaded;
    await page.locator(".local-status.offline").waitFor({ state: "hidden" });
    status = "version";
    await wake();
    await btn("重新载入").waitFor();
    assert.equal(await page.locator(".send-button").isDisabled(), true);
    await audit("service recovery and upgrade notice");
  });
  await session("single", 390, 844, "dark", async ({ page, btn, audit }) => {
    await page.locator(".welcome-guide").waitFor();
    await audit("one local account");
    await btn("换号自检").click();
    await page.getByText(/本机还没有其他普通模式账号/).waitFor();
    await audit("compact dark switch check");
    await btn("完成").click();
    await btn("打开侧栏").focus();
    await page.keyboard.press("Enter");
    await page.waitForFunction(() => document.activeElement?.getAttribute("aria-label") === "关闭侧栏");
    await btn("设置").click();
    await page.getByRole("switch", { name: "普通模式换号自动同步" }).click();
    await btn("取消").click();
    await audit("narrow dark settings");
  });
  await session("empty", 320, 650, "light", async ({ page, audit }) => {
    await page.locator(".welcome-guide").waitFor();
    await audit("empty first launch");
    await page.getByRole("button", {name: "换号自检"}).click();
    await page.getByRole("dialog").getByRole("alert").waitFor();
    await audit("empty switch check explains how to sign in");
  });
} finally {
  await browser.close();
}

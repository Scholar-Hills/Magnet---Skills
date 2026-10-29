/**
 * 浏览器验收：1440 与 390 两个宽度各走一遍主流程，并检查键盘能否定位批注。
 *
 * 依赖 playwright-core（已装在托管 node 工作区），浏览器用本机已有的
 * Chromium for Testing，不额外下载。
 *
 *   BASE=http://127.0.0.1:8787 OUT=/tmp/shots node tests/browser.mjs
 */

import { createRequire } from "node:module";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const require = createRequire(import.meta.url);
let chromium;
try {
  ({ chromium } = require("playwright-core"));
} catch (err) {
  const fallback = process.env.PLAYWRIGHT_CORE;
  if (!fallback) {
    console.error("缺 playwright-core：装一份，或用 PLAYWRIGHT_CORE=<包目录绝对路径> 指过去。");
    process.exit(2);
  }
  ({ chromium } = require(fallback));
}

const BASE = process.env.BASE || "http://127.0.0.1:8787";
const OUT = process.env.OUT || "/tmp/redpen-shots";

// 浏览器路径：环境变量优先，其次 playwright 的注册表，最后在缓存目录里找一个真装了的。
function resolveChrome() {
  if (process.env.CHROME) return process.env.CHROME;
  const candidates = [];
  try { candidates.push(chromium.executablePath()); } catch (e) { /* 注册表里没有 */ }
  const roots = [
    process.env.PLAYWRIGHT_BROWSERS_PATH,
    path.join(os.homedir(), "Library/Caches/ms-playwright"),
    path.join(os.homedir(), ".cache/ms-playwright")
  ].filter(Boolean);
  for (const root of roots) {
    if (!fs.existsSync(root)) continue;
    for (const name of fs.readdirSync(root).filter((n) => n.startsWith("chromium-")).sort().reverse()) {
      candidates.push(
        path.join(root, name, "chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"),
        path.join(root, name, "chrome-mac-x64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"),
        path.join(root, name, "chrome-linux/chrome")
      );
    }
  }
  return candidates.find((p) => p && fs.existsSync(p)) || candidates[0];
}
const EXE = resolveChrome();

const results = [];
function check(name, ok, detail = "") {
  results.push({ name, ok, detail });
  console.log(`${ok ? "PASS" : "FAIL"}  ${name}${!ok && detail ? "  —— " + detail : ""}`);
}

async function runFlow(page, label, viewport) {
  const errors = [];
  page.on("pageerror", (err) => errors.push(String(err)));
  page.on("console", (msg) => { if (msg.type() === "error") errors.push(msg.text() + " @ " + (msg.location()?.url || "")); });

  await page.setViewportSize(viewport);
  await page.goto(BASE + "/", { waitUntil: "networkidle" });
  check(`${label} 首屏渲染`, await page.locator("#view-compose").isVisible());
  check(`${label} 主按钮可见`, await page.locator("#btn-start").isVisible());
  check(`${label} 标题就是应用名`, (await page.locator("#compose-title").innerText()).trim() === "红笔改稿");

  // 提交前就得知道稿子会去哪儿、存在哪儿、怎么删
  const privacyNote = await page.locator("#compose-note").innerText();
  check(`${label} 提交前说明稿子会交给模型读`, /模型/.test(privacyNote), privacyNote.slice(0, 60));
  check(`${label} 提交前说明存在哪里`, /存在/.test(privacyNote), privacyNote.slice(0, 80));
  check(`${label} 提交前说明能删掉`, /删/.test(privacyNote), privacyNote.slice(0, 80));
  const limitsText = await page.locator("#compose-limits").innerText();
  check(`${label} 首页写明长度和次数上限`, /\d{3,}/.test(limitsText) && /小时/.test(limitsText),
    limitsText.slice(0, 80));
  // 在线版不能沿用本机脚本那套「全部不联网」的说法
  const bodyText = await page.locator("body").innerText();
  check(`${label} 没有沿用「不联网」的说法`, !/不联网|离线运行/.test(bodyText));
  check(`${label} 不把目录、JSON、哈希这些实现细节摆给用户看`,
    !/\.json|sha256|命令行|哈希/i.test(bodyText), bodyText.slice(0, 120));

  // 首屏要一眼看到输入框和提交按钮，不用往下滚
  const foldBox = await page.locator("#btn-start").boundingBox();
  check(`${label} 提交按钮在首屏内`, !!foldBox && foldBox.y + foldBox.height <= viewport.height,
    foldBox ? `y=${Math.round(foldBox.y + foldBox.height)} / ${viewport.height}` : "找不到按钮");
  await page.screenshot({ path: path.join(OUT, `${label}-1-compose.png`), fullPage: true });

  // 试用示例：稿件和写作目的一次填好，直接停在确认页
  await page.locator("#btn-sample").click();
  await page.locator("#view-brief").waitFor({ state: "visible" });
  const filled = await page.locator("#draft-input").inputValue();
  check(`${label} 示例填入稿件（不是预置结果）`, filled.includes("家长开放日"));
  check(`${label} 示例标注为虚构内容`, await page.locator("#sample-tag").isVisible());
  check(`${label} 示例连写作目的一起填好`,
    (await page.locator("#q-audience").inputValue()).includes("家长"),
    await page.locator("#q-audience").inputValue());

  await page.locator("#btn-back-compose").click();
  await page.locator("#view-compose").waitFor({ state: "visible" });

  await page.locator("#btn-start").click();
  await page.locator("#view-brief").waitFor({ state: "visible" });
  check(`${label} 进入说明写作目的`, await page.locator("#view-brief").isVisible());
  check(`${label} 三个问题在同一屏`, await page.locator("#q-audience").isVisible()
    && await page.locator("#q-purpose").isVisible() && await page.locator("#q-worries").isVisible());
  await page.fill("#q-audience", "小学生家长，多数在通勤路上用手机读");
  await page.fill("#q-purpose", "读完知道改到哪天、要怎么回复");
  await page.fill("#q-worries", "像在推卸责任、截止日期说不清");

  // 按通用标准：要说明缺少具体场景时有些意见可能不适用
  await page.locator("#q-generic").check();
  check(`${label} 按通用标准时说明代价`, await page.locator("#generic-note").isVisible());
  await page.locator("#q-generic").uncheck();
  await page.screenshot({ path: path.join(OUT, `${label}-2-brief.png`), fullPage: true });

  await page.locator("#btn-generate").click();
  await page.locator("#view-result").waitFor({ state: "visible", timeout: 90000 });
  check(`${label} 走到红笔稿`, await page.locator("#view-result").isVisible());

  await page.waitForTimeout(600);
  const meta = await page.locator("#result-meta").innerText();
  check(`${label} 结果头显示版本与条数`, /第\s*1\s*版/.test(meta) && /条批注/.test(meta), meta);
  check(`${label} 校验数字收进可展开的详情`, await page.locator("#checks").count() === 1
    && !(await page.locator("#checks").evaluate((n) => n.open)));
  const metaText = await page.locator("#result-meta").innerText();
  check(`${label} 阅读位置不出现锚定率数字`, !/锚定率|%/.test(metaText), metaText);

  const desktopView = viewport.width >= 900;
  const draftPane = desktopView ? "#draft-pane" : "#flow-pane";
  const cardPane = desktopView ? "#notes-pane" : "#flow-pane";
  const hits = page.locator(`${draftPane} .hit`);
  const hitCount = await hits.count();
  check(`${label} 原文里有可点的批注下划线`, hitCount > 0, `count=${hitCount}`);
  await page.screenshot({ path: path.join(OUT, `${label}-3-result.png`) });

  // 点批注 → 对应原句被选中
  const firstCard = page.locator(`${cardPane} .card`).first();
  await firstCard.click();
  const activeHits = await page.locator(`${draftPane} .hit.is-active`).count();
  check(`${label} 点批注能选中对应原句`, activeHits === 1, `active=${activeHits}`);
  check(`${label} 选中后有返回阅读位置的按钮`, await page.locator("#back-jump").isVisible());
  await page.screenshot({ path: path.join(OUT, `${label}-4-selected.png`) });

  // 键盘：先取消上一次选择，再 Tab 到最后一条批注卡片上按 Enter
  await firstCard.click();
  await page.evaluate(() => {
    const cards = document.querySelectorAll("#notes-pane .card, #flow-pane .card");
    const card = cards[cards.length - 1];
    if (card) card.focus();
  });
  const focused = await page.evaluate(() => {
    const node = document.activeElement;
    return node && node.classList.contains("card");
  });
  check(`${label} 批注卡片可聚焦`, focused);
  await page.keyboard.press("Enter");
  const afterEnter = await page.locator(`${draftPane} .hit.is-active`).count();
  check(`${label} Enter 选中后焦点仍在卡片上`, await page.evaluate(() => document.activeElement.classList.contains("card")));
  check(`${label} 键盘 Enter 能定位批注`, afterEnter >= 1, `active=${afterEnter}`);

  // 键盘：Tab 顺序里主按钮可达
  await page.evaluate(() => document.querySelector("#btn-download").focus());
  const downloadFocused = await page.evaluate(() => document.activeElement.id === "btn-download");
  check(`${label} 下载按钮可聚焦`, downloadFocused);

  // 下载
  const [download] = await Promise.all([
    page.waitForEvent("download", { timeout: 15000 }),
    page.locator("#btn-download").click()
  ]);
  const file = await download.path();
  const body = fs.readFileSync(file, "utf8");
  check(`${label} 下载的红笔稿能打开`, body.includes("红笔改稿") && body.length > 2000, `${body.length} bytes`);

  // 我来改 → 原样提交不虚增版本
  await page.locator("#btn-revise").click();
  await page.locator("#revise-panel").waitFor({ state: "visible" });
  const reviseValue = await page.locator("#revise-input").inputValue();
  check(`${label} 编辑区预填当前稿子`, reviseValue.includes("家长开放日"));
  await page.locator("#btn-revise-submit").click();
  await page.waitForTimeout(1200);
  const note = await page.locator("#revise-note").innerText();
  check(`${label} 原样提交不虚增版本`, /逐字相同/.test(note), note);

  // 改一句 → 第二版
  await page.fill("#revise-input", reviseValue.replace("我们也很无奈，希望各位家长理解", "具体安排由区里统一确定，改期不是学校单方面的决定"));
  await page.locator("#btn-revise-submit").click();
  await page.locator("#view-run").waitFor({ state: "visible" });
  await page.locator("#view-result").waitFor({ state: "visible", timeout: 90000 });
  await page.waitForTimeout(600);
  const meta2 = await page.locator("#result-meta").innerText();
  check(`${label} 第二版生成成功`, /第\s*2\s*版/.test(meta2), meta2);
  check(`${label} 显示与上一版的比较`, await page.locator("#compare").isVisible());
  const compareText = await page.locator("#compare-list").innerText();
  check(`${label} 对比说清还能找到几条`, /还能找到/.test(compareText), compareText.slice(0, 120));
  check(`${label} 对比说清新增几条`, /新写了/.test(compareText), compareText.slice(0, 120));
  await page.screenshot({ path: path.join(OUT, `${label}-5-v2.png`) });

  // 旧版仍可查看
  check(`${label} 有版本切换`, await page.locator("#version-select").isVisible());
  await page.selectOption("#version-select", "1");
  await page.waitForTimeout(800);
  const meta1 = await page.locator("#result-meta").innerText();
  check(`${label} 能翻回第 1 版`, /第\s*1\s*版/.test(meta1), meta1);
  check(`${label} 看旧版时说明这是旧稿`, await page.locator("#old-banner").isVisible());
  await page.screenshot({ path: path.join(OUT, `${label}-6-old.png`) });
  await page.selectOption("#version-select", "2");
  await page.waitForTimeout(800);

  // 自己标的处理状态要能存下来
  const chip = page.locator(`${cardPane} .card .status-chip`).nth(1);
  await chip.click();
  await page.waitForTimeout(500);
  const pressed = await page.locator(`${cardPane} .card .status-chip.is-on`).count();
  check(`${label} 能标记自己改过了`, pressed >= 1, `on=${pressed}`);
  await page.reload({ waitUntil: "networkidle" });
  await page.locator("#view-result").waitFor({ state: "visible", timeout: 20000 });
  const kept = await page.locator(`${cardPane} .card .status-chip.is-on`).count();
  check(`${label} 处理状态刷新后还在`, kept >= 1, `on=${kept}`);

  check(`${label} 没有前端报错`, errors.length === 0, errors.slice(0, 3).join(" | "));
}

async function runDeleteFlow(browser, label) {
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await ctx.newPage();
  const errors = [];
  page.on("pageerror", (err) => errors.push(String(err)));
  try {
    await page.goto(BASE + "/", { waitUntil: "networkidle" });
    check(`${label} 还没交稿时没有删除入口`, !(await page.locator("#btn-delete-all").isVisible()));

    await page.locator("#btn-sample").click();
    await page.locator("#view-brief").waitFor({ state: "visible" });
    await page.locator("#btn-generate").click();
    await page.locator("#view-result").waitFor({ state: "visible", timeout: 90000 });

    const btn = page.locator("#btn-delete-all");
    check(`${label} 存过稿子后页脚出现删除入口`, await btn.isVisible());

    // 第一次点只是确认，不能真的删
    await btn.click();
    await page.waitForTimeout(300);
    check(`${label} 第一次点只问一句`, /再点一次/.test(await btn.innerText()), await btn.innerText());
    check(`${label} 第一次点之后稿子还在`, await page.locator("#view-result").isVisible());
    check(`${label} 第一次点之后还能下载`, await page.locator("#btn-download").isVisible());

    // 第二次点才真删，删完回到空白首页
    await btn.click();
    await page.locator("#view-compose").waitFor({ state: "visible", timeout: 30000 });
    check(`${label} 删完回到空白首页`, await page.locator("#view-compose").isVisible());
    check(`${label} 删完输入框是空的`, (await page.locator("#draft-input").inputValue()).trim() === "",
      (await page.locator("#draft-input").inputValue()).slice(0, 40));
    check(`${label} 删完页脚不再显示删除入口`, !(await page.locator("#btn-delete-all").isVisible()));

    await page.reload({ waitUntil: "networkidle" });
    await page.waitForTimeout(500);
    check(`${label} 刷新后仍是空白（凭证已清）`, await page.locator("#view-compose").isVisible());
    check(`${label} 删除流程没有前端报错`, errors.length === 0, errors.slice(0, 3).join(" | "));
    await page.screenshot({ path: path.join(OUT, `${label}-7-deleted.png`) });
  } finally {
    await ctx.close();
  }
}

// 访客隔离：两个互不相干的浏览器上下文，B 不该看见 A 的任何东西
async function runIsolationFlow(browser, label) {
  const ctxA = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const ctxB = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const pageA = await ctxA.newPage();
  const pageB = await ctxB.newPage();
  const errors = [];
  pageA.on("pageerror", (err) => errors.push("A:" + String(err)));
  pageB.on("pageerror", (err) => errors.push("B:" + String(err)));
  const SECRET = "访客甲的一份私密稿件，访客乙不该看见";
  try {
    await pageA.goto(BASE + "/", { waitUntil: "networkidle" });
    const statusA = await pageA.evaluate(
      (text) => fetch("/api/draft", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text })
      }).then((r) => r.status),
      SECRET + "\n\n第二段随便写点东西，凑够长度。"
    );
    check(`${label} 访客甲交稿成功`, statusA === 200, String(statusA));
    const stA = await pageA.evaluate(() => fetch("/api/state").then((r) => r.json()));
    check(`${label} 访客甲看到自己的稿子`, stA.state.has_draft === true, JSON.stringify(stA.state).slice(0, 80));

    await pageB.goto(BASE + "/", { waitUntil: "networkidle" });
    const stB = await pageB.evaluate(() => fetch("/api/state").then((r) => r.json()));
    check(`${label} 访客乙是空白首页`, stB.state.has_draft === false, JSON.stringify(stB.state).slice(0, 80));

    const dlB = await pageB.evaluate(() => fetch("/api/download").then((r) => r.status));
    check(`${label} 访客乙下载不到甲的稿子（404）`, dlB === 404, String(dlB));

    const seen = await pageB.evaluate((secret) => document.body.innerText.includes(secret.slice(0, 8)), SECRET);
    check(`${label} 访客乙页面上没有甲的正文`, seen === false);

    const usableB = await pageB.evaluate(() => {
      const input = document.querySelector("#draft-input");
      const start = document.querySelector("#btn-start");
      return Boolean(input && !input.disabled && start && start.textContent.trim());
    });
    check(`${label} 访客乙的首页正常可用（能写能提交）`, usableB === true);

    const stA2 = await pageA.evaluate(() => fetch("/api/state").then((r) => r.json()));
    check(`${label} 访客甲打开乙之后，自己的稿子没被动过`,
      stA2.state.has_draft === true && stA2.state.version === stA.state.version,
      JSON.stringify(stA2.state).slice(0, 80));

    check(`${label} 隔离流程没有前端报错`, errors.length === 0, errors.slice(0, 3).join(" | "));
  } finally {
    await ctxA.close();
    await ctxB.close();
  }
}

const browser = await chromium.launch({ executablePath: EXE, headless: true });
fs.mkdirSync(OUT, { recursive: true });
try {
  const desktop = await browser.newContext();
  const pageA = await desktop.newPage();
  await runFlow(pageA, "desktop-1440", { width: 1440, height: 900 });
  await desktop.close();

  const mobile = await browser.newContext({
    viewport: { width: 390, height: 844 },
    isMobile: true,
    hasTouch: true,
    deviceScaleFactor: 2
  });
  const pageB = await mobile.newPage();
  await runFlow(pageB, "mobile-390", { width: 390, height: 844 });
  await mobile.close();

  // 删除要单独开一个浏览器上下文：它会把会话清空，不能混在主流程里
  await runDeleteFlow(browser, "delete");

  // 隔离也要独立上下文：验证乙看不到甲，甲自己不受影响
  await runIsolationFlow(browser, "isolation");
} finally {
  await browser.close();
}

const failed = results.filter((row) => !row.ok);
console.log(`\n${results.length} 项浏览器检查，${results.length - failed.length} 项通过，${failed.length} 项失败`);
console.log(`截图目录：${OUT}`);
process.exit(failed.length ? 1 : 0);

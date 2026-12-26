/**
 * 命令面板（⌘K）与设置页子路由的浏览器断言（配合 verify_palette_ui.py）。
 */
import fs from 'node:fs';
import path from 'node:path';
import {pathToFileURL} from 'node:url';

const BASE = process.env.WB_BASE;
const PASS = process.env.WB_PASS;
const OUT = process.env.WB_SHOTS;

async function loadPlaywright() {
  const candidates = [
    ...(process.env.WB_PLAYWRIGHT ? [process.env.WB_PLAYWRIGHT] : []),
    path.join(process.env.TEMP || '/tmp', 'wb-i18n-verify', 'node_modules', 'playwright-core', 'index.js'),
    'playwright-core',
  ];
  for (const c of candidates) {
    try {
      const mod = await import(c.startsWith('/') || /^[A-Za-z]:/.test(c) ? pathToFileURL(c).href : c);
      return mod.chromium ?? mod.default?.chromium;
    } catch { /* 试下一个 */ }
  }
  throw new Error(`找不到 playwright-core（试过：${candidates.join(', ')}）`);
}

function chromiumExecutable() {
  const root = path.join(process.env.LOCALAPPDATA || '', 'ms-playwright');
  if (!fs.existsSync(root)) return undefined;
  const dir = fs.readdirSync(root)
    .filter((d) => d.startsWith('chromium-') && !d.includes('headless_shell'))
    .sort().pop();
  if (!dir) return undefined;
  const exe = path.join(root, dir, 'chrome-win64', 'chrome.exe');
  return fs.existsSync(exe) ? exe : undefined;
}

const findings = [];
const step = (ok, label, detail = '') => {
  console.log(`  ${ok ? '✓ ' : '✗ '} ${label}${detail ? `\n       ${detail}` : ''}`);
  if (!ok) findings.push(label + (detail ? `: ${detail}` : ''));
};

fs.mkdirSync(OUT, {recursive: true});
const chromium = await loadPlaywright();
const browser = await chromium.launch({executablePath: chromiumExecutable()});
const ctx = await browser.newContext({viewport: {width: 1440, height: 1000}, locale: 'zh-CN'});
const page = await ctx.newPage();
const errors = [];
page.on('pageerror', (e) => errors.push(new URL(page.url()).pathname + ' ' + String(e)));
// 本次更新弹窗会挡住被测控件。验收只访问本机，跳过 GitHub 更新查询。
await page.route('**/api/system/changelog*', (r) => r.fulfill({json: {available: false}}));
await page.route('**/api/system/check-update*', (r) => r.fulfill({json: {has_any: false}}));

await page.goto(`${BASE}/login`, {waitUntil: 'domcontentloaded'});
await page.locator('button[type=submit]:enabled').waitFor({state: 'visible'});
// 校验错误的对象数组不能原样渲染，且不能把 input 原值显示在错误提示中。
await page.locator('button[type=submit]').click();
step(await page.locator('#username:focus').count() === 1, '空表单聚焦缺失的账号');
await page.route('**/api/login', (r) => r.fulfill({
  status: 422,
  json: {detail: [{msg: '示例校验错误', input: 'do-not-render'}]},
}), {times: 1});
await page.fill('#username', 'example');
await page.fill('#password', 'example');
await page.locator('button[type=submit]').click();
await page.getByRole('alert').filter({hasText: '示例校验错误'}).waitFor();
step(!(await page.locator('body').innerText()).includes('do-not-render'), '校验失败只显示错误说明');
// 模拟无 input 事件的密码管理器，然后触发两次语言重渲染。
await page.locator('#username').evaluate((el) => { el.value = 'admin'; });
await page.locator('#password').evaluate((el, value) => { el.value = value; }, PASS);
for (const language of ['English', '简体中文']) {
  await page.getByRole('combobox').click();
  await page.getByRole('option', {name: language}).click();
}
step((await page.inputValue('#username')) === 'admin' && (await page.inputValue('#password')) === PASS,
     '切换语言保留浏览器自动填充的内容');
await Promise.all([page.waitForURL(/dashboard/, {timeout: 10000}),
                   page.click('button[type=submit]')]);
await page.waitForTimeout(1500);

// ── 设置页子路由：/settings/upstream 必须真能打开（曾经 404） ──────
const resp = await page.goto(`${BASE}/settings/upstream`, {waitUntil: 'load'});
await page.waitForTimeout(2500);
let text = await page.locator('body').innerText();
step(resp === null || resp.status() < 400, 'GET /settings/upstream 不是 404',
     `HTTP ${resp ? resp.status() : '?'}`);
step(/上游配置/.test(text) || /默认上游|上游地址/.test(text),
     '直接打开 /settings/upstream 能看到「上游配置」这一屏',
     text.slice(0, 80).replace(/\n/g, ' '));
step(!/404|This page could not be found/.test(text), '页面上没有 404 文案');
await page.screenshot({path: `${OUT}/01-settings-upstream.png`, fullPage: true});

// 从 /settings 进来也要落到同一个地址（索引页 replace 到第一个 Tab）
await page.goto(`${BASE}/settings`, {waitUntil: 'load'});
await page.waitForTimeout(2500);
step(/\/settings\/upstream\/?$/.test(page.url()), '/settings 会落到 /settings/upstream',
     page.url());

// ── 命令面板：⌘K / Ctrl+K 打开，能搜索并跳转 ──────────────────────
await page.goto(`${BASE}/dashboard`, {waitUntil: 'load'});
await page.waitForTimeout(2000);
const dialogsBefore = await page.locator('[role=dialog]').count();
const searchButton = page.locator('[data-slot=command-palette-trigger]');
await searchButton.focus();
step(dialogsBefore === 0, '默认不显示命令面板（对话框数=0）', `对话框数=${dialogsBefore}`);

await page.keyboard.press('Control+k');
await page.waitForTimeout(900);
text = await page.locator('body').innerText();
const opened = /命令面板|跳转到|搜索/.test(text);
step(opened, 'Ctrl+K 打开命令面板（全局快捷键在静态导出下也装上了）',
     (text.match(/命令面板[^\n]{0,30}|搜索[^\n]{0,20}/) || ['（没打开）'])[0]);
await page.screenshot({path: `${OUT}/02-palette-open.png`, fullPage: true});

if (opened) {
  await page.keyboard.type('账号');
  await page.waitForTimeout(700);
  text = await page.locator('body').innerText();
  step(/账号/.test(text), '输入关键词后列表里有「账号」相关的目的地');
  await page.screenshot({path: `${OUT}/03-palette-search.png`, fullPage: true});
  await page.keyboard.press('Enter');
  await page.waitForTimeout(2500);
  step(/\/accounts\/?$/.test(page.url()), '回车跳到选中的页面', page.url());
  await page.screenshot({path: `${OUT}/04-after-jump.png`, fullPage: true});
  // Esc 关闭：打开后按 Esc，面板应消失
  await searchButton.focus();
  await page.keyboard.press('Control+k');
  await page.waitForTimeout(600);
  await page.keyboard.press('Escape');
  await page.waitForTimeout(800);
  const dialogsAfter = await page.locator('[role=dialog]').count();
  step(await searchButton.evaluate((el) => document.activeElement === el), '按 Esc 后焦点回到搜索入口');
  step(dialogsAfter === 0, 'Esc 能关掉命令面板（对话框数回到 0）', `对话框数=${dialogsAfter}`);
}

// #579：底栏切页不能重新加载文档，否则内存中的生成结果和进行中请求都会丢失。
// 仅检查页面生命周期，不发送任何生成请求。
await page.goto(BASE + '/image-studio', {waitUntil: 'load'});
await page.locator('[data-slot=dock-root]').waitFor({state: 'visible'});
await page.evaluate(() => { window.__sameDocument = true; });
await page.locator('[data-slot=dock-root] a[href*="/dashboard"]:visible').click();
await page.waitForURL(/\/dashboard\/?$/);
step(await page.evaluate(() => window.__sameDocument === true), '桌面底栏切页保留内存状态');

await page.setViewportSize({width: 320, height: 568});
const toggle = page.locator('[data-slot=dock-mobile-toggle]');
await toggle.click();
const mobileMenu = page.locator('[data-slot=dock-mobile-menu]');
await mobileMenu.getByRole('link', {name: '模型', exact: true}).click();
await page.waitForURL(/\/models\/?$/);
step(await page.evaluate(() => window.__sameDocument === true), '手机底栏切页保留内存状态');
await page.locator('[data-slot=section-tab][href*="/video-studio"]').waitFor({state: 'visible'});
step(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),
     '320px 下模型中心的四个入口不撑宽整个页面');

await mobileMenu.waitFor({state: 'hidden'});
step(await toggle.getAttribute('aria-expanded') === 'false', '手机底栏选择页面后自动收起');
const editions = page.locator('[role=tablist]').first().getByRole('tab');
await editions.first().focus();
await page.keyboard.press('ArrowRight');
step(await editions.nth(1).getAttribute('aria-selected') === 'true' &&
     await editions.nth(1).evaluate((el) => el === document.activeElement), '方向键切换版本并跟随焦点');
await page.keyboard.press('Home');
step(await editions.first().getAttribute('aria-selected') === 'true', 'Home 回到国内版');

await toggle.click();
await mobileMenu.waitFor({state: 'visible'});
await page.keyboard.press('Escape');
await mobileMenu.waitFor({state: 'hidden'});
step(await toggle.getAttribute('aria-expanded') === 'false', '手机底栏支持 Esc 收起');
await toggle.click();
await mobileMenu.getByRole('button', {name: '个人信息'}).click();
await mobileMenu.waitFor({state: 'hidden'});
const profile = page.locator('[role=dialog]');
step(await profile.count() === 1, '手机个人信息仅挂载一个弹窗');
step(await profile.getByRole('button', {name: '吊销所有会话'}).isVisible(), '管理员可见会话吊销入口');
step(await profile.evaluate((el) => el.scrollWidth <= el.clientWidth), '个人信息在手机上没有横向截断');
await page.keyboard.press('Control+k');
step(await page.locator('[data-slot=command-palette-input]').count() === 0, '个人信息弹窗内快捷键不会打开第二层弹窗');
await page.keyboard.press('Escape');
await profile.waitFor({state: 'hidden'});
step(await toggle.evaluate((el) => document.activeElement === el), '关闭个人信息后焦点回到手机底栏');

// 模拟子页面分块比主布局慢到达。工具栏不能在等待页面时被 React 重建。
await page.route('**/api/me', (route) => route.fulfill({json: {username: 'viewer', role: 'viewer'}}));
let delayedModelChunk = false;
await page.route('**/models/page-*.js', async (route) => {
  delayedModelChunk = true;
  await new Promise((resolve) => setTimeout(resolve, 150));
  await route.continue();
});
await page.addInitScript(() => {
  // 切到非默认语言，覆盖工具栏与子页面错开水合时翻译过早切换的问题。
  Object.defineProperty(navigator, 'languages', {value: ['en-US']});
  document.addEventListener('DOMContentLoaded', () => {
    window.__firstToolbar = document.querySelector('[data-slot=command-palette-trigger]');
  }, {once: true});
  for (const name of ['localStorage', 'sessionStorage']) {
    Object.defineProperty(window, name, {get() { throw new DOMException('blocked', 'SecurityError'); }});
  }
});
await page.reload({waitUntil: 'load'});
await toggle.waitFor({state: 'visible', timeout: 5000});
await page.getByRole('heading', {name: 'Models', level: 1}).waitFor({state: 'visible'});
await toggle.click();
await mobileMenu.waitFor({state: 'visible'});
step(delayedModelChunk && await page.evaluate(() => window.__firstToolbar?.isConnected === true), '等待模型页分块时保留首屏工具栏');
step(await page.locator('[data-slot=section-tab][href*="/video-studio"]').isVisible(),
     '禁用本地存储时仍可打开模型页和底栏');

step(await mobileMenu.locator('[data-slot=dock-quick-add]').count() === 0, '只读用户没有不可用的快捷新增入口');
await mobileMenu.getByRole('button', {name: 'Profile'}).click();
await mobileMenu.waitFor({state: 'hidden'});
await profile.getByText('Read-only', {exact: true}).waitFor({state: 'visible'});
step(await profile.getByRole('button', {name: 'Revoke all sessions'}).count() === 0, '只读用户不可见管理员的会话吊销入口');

step(errors.length === 0, '没有未捕获的前端异常', errors.slice(0, 2).join(' | '));

await browser.close();
console.log('\n=== 结果 ===');
if (findings.length) {
  console.log('FAILED:\n  - ' + findings.join('\n  - '));
  process.exit(1);
}
console.log('ALL CHECKS PASSED');

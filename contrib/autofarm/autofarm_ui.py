"""自动养号管理页（单文件内联 HTML/CSS/JS，由 wb_autofarm.py 的 /autofarm 路由返回）。

无外部依赖（CSP `script-src 'self' 'unsafe-inline'` 允许内联脚本），
接口全部同源：/api/autofarm/*（cookie 会话鉴权）。
"""

UI_HTML = r'''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>自动养号 · WorkBuddy</title>
<style>
:root{--bg:#f5f5f4;--card:#ffffff;--fg:#1c1917;--muted:#78716c;--line:#e7e5e4;--accent:#0f766e;--accent-fg:#ffffff;--danger:#b91c1c;--warn:#b45309;--ok:#15803d;--chip:#f4f4f5;--chip-on:#ccfbf1;}
@media (prefers-color-scheme:dark){:root{--bg:#1c1917;--card:#292524;--fg:#f5f5f4;--muted:#a8a29e;--line:#44403c;--accent:#2dd4bf;--accent-fg:#0f172a;--danger:#f87171;--warn:#fbbf24;--ok:#4ade80;--chip:#33302c;--chip-on:#134e4a;}}
*{box-sizing:border-box}
html,body{margin:0;padding:0}
body{background:var(--bg);color:var(--fg);font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif}
.wrap{max-width:1180px;margin:0 auto;padding:20px 16px 60px}
header h1{font-size:22px;margin:0 0 4px}
header .sub{color:var(--muted);font-size:12px}
header .sub a{color:var(--accent)}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px;margin-top:14px}
.card h2{font-size:15px;margin:0 0 10px;display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.card h2 .right{margin-left:auto;font-weight:400;font-size:12px;color:var(--muted)}
.row{display:flex;flex-wrap:wrap;gap:10px 18px;align-items:flex-end}
label.fld{display:flex;flex-direction:column;gap:3px;font-size:12px;color:var(--muted)}
label.fld>span{white-space:nowrap}
input[type=text],input[type=number],select{background:var(--card);color:var(--fg);border:1px solid var(--line);border-radius:8px;padding:5px 8px;font-size:13px;min-width:60px}
input[type=number]{width:78px}
select{max-width:280px}
button.btn{background:var(--chip);color:var(--fg);border:1px solid var(--line);border-radius:8px;padding:5px 12px;font-size:13px;cursor:pointer}
button.btn:hover{filter:brightness(.97)}
button.btn.primary{background:var(--accent);border-color:var(--accent);color:var(--accent-fg)}
button.btn:disabled{opacity:.5;cursor:default}
.chk{display:flex;align-items:center;gap:5px;font-size:13px;color:var(--fg);cursor:pointer;white-space:nowrap}
.muted{color:var(--muted)}
.small{font-size:12px}
.acc{border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin-top:10px;background:var(--card)}
.acc:first-child{margin-top:0}
.acc-head{display:flex;align-items:center;gap:8px;flex-wrap:wrap;cursor:pointer;user-select:none}
.acc-toggle{background:none;border:none;color:var(--muted);cursor:pointer;font-size:12px;line-height:1;padding:0 2px;width:16px;text-align:center;flex:0 0 auto}
.acc.collapsed .acc-body{display:none}
.acc.collapsed .acc-head > :not(.acc-toggle):not(.acc-name):not(.acc-state){display:none}
.acc.collapsed .acc-head{padding:2px 0}
.acc-name{font-weight:600;font-size:15px}
code{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:11px;background:var(--chip);border-radius:5px;padding:1px 5px;color:var(--muted)}
.badge{font-size:11px;border-radius:99px;padding:1px 8px;border:1px solid transparent}
.badge.ok{color:var(--ok);border-color:var(--ok)}
.badge.bad{color:var(--danger);border-color:var(--danger)}
.badge.credits{color:var(--muted);border-color:var(--line)}
.badge.warn{color:var(--warn);border-color:var(--warn)}
.pool-badges{display:flex;flex-wrap:wrap;gap:6px}
.pst{display:inline-block;font-size:11px;border-radius:99px;padding:1px 8px;border:1px solid var(--line);white-space:nowrap}
.pst.running{color:var(--warn);border-color:var(--warn)}
.pst.waiting{color:var(--muted);border-color:var(--line)}
.pst.done{color:var(--ok);border-color:var(--ok)}
.pst.partial,.pst.failed{color:var(--danger);border-color:var(--danger)}
.pst.paused{color:var(--warn);border-color:var(--warn)}
.pst.unconfigured,.pst.idle{color:var(--muted);border-color:var(--line)}
.acc .grid{display:flex;flex-wrap:wrap;gap:10px 16px;align-items:flex-end;margin-top:10px}
.topics-wrap{margin-top:10px}
.topics-label{font-size:12px;color:var(--muted);margin-bottom:5px}
.chips{display:flex;flex-wrap:wrap;gap:5px;margin-bottom:6px}
.chip{border:1px solid var(--line);background:var(--chip);color:var(--fg);font-size:12px;border-radius:99px;padding:2px 10px;cursor:pointer}
.chip.on{background:var(--chip-on);border-color:var(--accent);color:var(--fg);font-weight:600}
.f-extra-topics{width:100%;max-width:520px}
.acc-actions{display:flex;align-items:center;gap:10px;margin-top:10px;flex-wrap:wrap}
.persona-draft{border:1px dashed var(--accent);border-radius:10px;padding:10px 12px;margin-top:10px;background:var(--chip)}
.persona-draft.hidden{display:none}
.persona-draft .pd-title{font-weight:600;margin-bottom:6px}
.persona-draft .pd-row{margin-top:4px;font-size:13px;word-break:break-word}
.persona-draft .pd-actions{display:flex;gap:8px;margin-top:10px;flex-wrap:wrap}
table{width:100%;border-collapse:collapse;font-size:12px}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:middle}
th{color:var(--muted);font-weight:500}
tr.win{cursor:pointer}
tr.win:hover{background:var(--chip)}
.st{display:inline-block;font-size:11px;border-radius:99px;padding:1px 8px;border:1px solid var(--line)}
.st.done{color:var(--ok);border-color:var(--ok)}
.st.running{color:var(--warn);border-color:var(--warn)}
.st.failed,.st.partial{color:var(--danger);border-color:var(--danger)}
.st.planned{color:var(--muted)}
.st.skipped,.st.cancelled{color:var(--muted);text-decoration:line-through}
.err{color:var(--danger);font-size:12px}
.modal{position:fixed;inset:0;background:rgba(0,0,0,.45);display:flex;align-items:flex-start;justify-content:center;padding:40px 14px;overflow:auto;z-index:50}
.modal.hidden{display:none}
.modal-box{background:var(--card);border:1px solid var(--line);border-radius:14px;max-width:860px;width:100%;padding:16px 18px}
.modal-box h3{margin:0 0 8px;font-size:16px}
.msg{border:1px solid var(--line);border-radius:10px;padding:8px 10px;margin-top:8px}
.msg .head{display:flex;gap:8px;align-items:center;font-size:11px;color:var(--muted);margin-bottom:4px}
.msg .role{font-weight:600}
.msg.user{border-left:3px solid var(--accent)}
.msg.assistant{border-left:3px solid var(--fg)}
.msg .body{white-space:pre-wrap;word-break:break-word;font-size:13px}
.msg .err{margin-top:4px}
#toast{position:fixed;bottom:18px;left:50%;transform:translateX(-50%);background:var(--fg);color:var(--bg);padding:8px 16px;border-radius:99px;font-size:13px;opacity:0;transition:opacity .2s;pointer-events:none;z-index:100}
#toast.show{opacity:.92}
.note{font-size:12px;color:var(--muted);margin-top:6px}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>WorkBuddy 自动养号 <span class="muted small">· 独立实例</span></h1>
    <div class="sub">按账号人设每天自动模拟真实对话：每个窗口一段独立会话，经「测试台」同一条直连通道发给对应账号。
      返回 <a href="/">管理面板</a></div>
  </header>

  <section class="card" id="poolCard">
    <h2>号池状态 <span class="right" id="poolMeta"></span></h2>
    <div id="poolSummary"><div class="muted">加载中…</div></div>
    <div id="poolTable" style="margin-top:10px"></div>
    <div class="note">状态口径：<b>运行中</b>＝有窗口正在跑（含第几轮）；<b>待运行</b>＝今日还有到点的计划窗口；<b>今日已完成</b>＝今日窗口都跑完；<b>部分完成/失败</b>＝最近一个窗口没跑完整；<b>需暂停</b>＝账号冷却/停用/需重登/风控，或今日积分到上限；<b>未配置</b>＝没选人设或未启用；<b>待机</b>＝已启用但今日暂无窗口。</div>
  </section>

  <section class="card" id="cfgCard">
    <h2>全局设置</h2>
    <div class="row">
      <label class="chk"><input type="checkbox" id="cfgEnabled"> 启用自动排程（总开关）</label>
      <label class="chk" title="开启：WBM 手动冷却保护中的账号仍照常自动排程/试跑；关闭：手动冷却账号按不可用处理（跳过自动窗口、拒绝试跑）"><input type="checkbox" id="cfgFarmCooling"> 手动冷却保护期间仍养号</label>
      <label class="fld"><span>每日积分上限（0=不限）</span><input type="number" id="cfgCap" min="0" step="10" style="width:110px"></label>
      <label class="fld"><span>轮间停顿（秒）</span><span><input type="number" id="cfgPmin" min="0" max="600"> ~ <input type="number" id="cfgPmax" min="0" max="600"></span></label>
      <label class="fld"><span>默认对话模型</span><select id="cfgDefaultModel"></select></label>
      <button class="btn primary" id="btnSaveCfg">保存全局设置</button>
    </div>
    <div class="note">总开关打开后，已启用的账号每天会自动排 1~N 个窗口（活跃时段内随机时刻），到点自动执行。关闭总开关只停自动排程，手动试跑仍可用。「手动冷却保护期间仍养号」默认开启；关掉后手动冷却账号会显示不可用，自动排程跳过、试跑拒绝。</div>
  </section>

  <section class="card" id="simCard">
    <h2>模拟对话引擎 <span class="right">“用户”的发言由谁来写</span></h2>
    <div class="row">
      <label class="fld"><span>引擎</span><select id="cfgSimProvider">
        <option value="external">外部 API（外部模型主导，推荐）</option>
        <option value="workbuddy">WorkBuddy 账号（另一账号当编剧）</option>
      </select></label>
      <label class="fld"><span>外部 API 模式</span><select id="cfgExtMode">
        <option value="script">整场剧本（一次生成全部用户台词）</option>
        <option value="turn">每轮生成（带上下文每轮调一次）</option>
      </select></label>
    </div>
    <div class="row" id="extFields" style="margin-top:10px">
      <label class="fld"><span>外部 API Base（OpenAI 兼容）</span><input type="text" id="cfgExtBase" style="width:290px" placeholder="https://api.deepseek.com/v1"></label>
      <label class="fld"><span>模型</span><input type="text" id="cfgExtModel" style="width:180px" placeholder="deepseek-chat"></label>
      <label class="fld"><span>API Key <span id="extKeyState" class="muted"></span></span><input type="password" id="cfgExtKey" style="width:220px" placeholder="留空 = 不修改"></label>
      <label class="chk"><input type="checkbox" id="cfgExtKeyClear"> 清除 Key</label>
      <label class="fld"><span>超时（秒）</span><input type="number" id="cfgExtTimeout" min="5" max="300" style="width:78px"></label>
      <label class="fld"><span>代理（可选）</span><input type="text" id="cfgExtProxy" style="width:180px" placeholder="http://10.10.1.1:7890"></label>
      <button class="btn" id="btnExtTest">测试外部 API</button>
      <button class="btn primary" id="btnSaveCfg2">保存</button>
      <span id="extTestMsg" class="muted small"></span>
    </div>
    <div class="row" id="wbSimFields" style="margin-top:10px">
      <label class="fld"><span>WorkBuddy 账号引擎 · 模拟发言账号</span><select id="cfgSimAccount"></select></label>
      <label class="fld"><span>WorkBuddy 账号引擎 · 模拟发言模型</span><select id="cfgSimModel"></select></label>
    </div>
    <div class="note">外部 API 走 OpenAI 兼容的 <code>POST {base}/chat/completions</code>。<b>整场剧本</b>：窗口开始时一次生成这一窗全部“用户台词”，逐轮喂给目标账号（最自然、调用最少）；<b>每轮生成</b>：每轮带上下文调一次。外部未配置 → 回落 WorkBuddy 账号引擎；已配置但调用失败 → 模板句兜底（不去碰其它 WorkBuddy 账号）。</div>
  </section>

  <section class="card">
    <h2>账号人设
      <button class="btn" id="btnExpandAll" style="font-weight:400">全部展开</button>
      <button class="btn" id="btnCollapseAll" style="font-weight:400">全部折叠</button>
      <span class="right">人设、话题、模型、每日窗口都在这里手动配置</span>
    </h2>
    <div id="accounts"><div class="muted">加载中…</div></div>
    <div class="note">排程时段按人设：<b>老人</b> 6–21 点（宽松）；<b>中年人</b> 工作日只有早/中/晚（7–8:30、12–13:30、19–22:30），周末白天；<b>青年</b> 10–24 点（可熬夜）；<b>少年</b> 工作日下午 17 点–24 点、周末白天起；自定义人设用「活跃时段」。不同账号的窗口会错开、每个账号每天重新随机，不会固定同一时刻；没选人设的启用账号会从没人用的人设里随机分配一个（分完固定在同年龄层，不会跨年龄段乱跳；之后每月在同层内轮换一次子阶段/职业）；青年可再选子阶段（高中生 / 大学生 / 刚毕业，各自时段与情景不同）；标了「风控/受限」的账号在允许时段内多排 1~2 次（限流不算）。状态变化由服务端实时推送，无需轮询。</div>
  </section>

  <section class="card">
    <h2>今日窗口 <span class="right" id="todayStat"></span>
      <button class="btn" id="btnReplan" style="font-weight:400">按当前配置重排今日计划</button>
    </h2>
    <div id="todayWrap"><div class="muted">加载中…</div></div>
  </section>

  <section class="card" id="logCard">
    <h2>运行日志 <span class="right" id="logMeta"></span>
      <button class="btn" id="btnLogsRefresh" style="font-weight:400">刷新</button>
    </h2>
    <div class="row">
      <label class="fld"><span>时间范围</span><select id="logDays">
        <option value="1">今天</option>
        <option value="3">近 3 天</option>
        <option value="7" selected>近 7 天</option>
      </select></label>
      <label class="fld"><span>账号</span><select id="logAccount"><option value="">全部账号</option></select></label>
      <label class="fld"><span>状态</span><select id="logStatus">
        <option value="">全部状态</option>
        <option value="done">完成</option>
        <option value="partial">部分完成</option>
        <option value="failed">失败</option>
        <option value="skipped">跳过</option>
        <option value="cancelled">已取消</option>
        <option value="planned">待执行</option>
        <option value="running">进行中</option>
      </select></label>
    </div>
    <div id="logSummary" class="muted small" style="margin-top:8px"></div>
    <div id="logWrap" style="margin-top:8px"><div class="muted">加载中…</div></div>
    <div class="note">点击任意一行可查看完整对话记录（模型、tokens、积分、耗时、错误）。运行日志默认保留最近 7 天（超过自动清理）；「今日窗口」始终只显示当天计划。</div>
  </section>
</div>

<div class="modal hidden" id="modal">
  <div class="modal-box">
    <div style="display:flex;align-items:center;gap:10px">
      <h3 id="modalTitle" style="flex:1;margin:0">窗口详情</h3>
      <button class="btn" id="modalClose">关闭</button>
    </div>
    <div id="modalMeta" class="muted small" style="margin-top:4px"></div>
    <div id="modalMsgs"></div>
  </div>
</div>

<div id="toast"></div>

<script>
'use strict';
const $ = (s, el) => (el || document).querySelector(s);
const $$ = (s, el) => Array.from((el || document).querySelectorAll(s));

let OV = null;
let MODELS = {cn: [], global: []};
let accountsBuilt = false;
let refreshQueued = false;
let logsSeq = 0;
let logsRefreshTimer = null;
function scheduleRefresh() {
  if (refreshQueued) return;
  refreshQueued = true;
  setTimeout(() => { refreshQueued = false; refreshToday(); }, 400);
}
function scheduleLogsRefresh() {
  if (logsRefreshTimer) return;
  logsRefreshTimer = setTimeout(() => { logsRefreshTimer = null; loadLogs(); }, 1200);
}
function connectEvents() {
  if (!window.EventSource) { setInterval(() => { refreshToday(); loadLogs(); }, 60000); return; }  // 老浏览器兜底
  try {
    const es = new EventSource('/api/autofarm/events');
    es.addEventListener('change', () => { scheduleRefresh(); scheduleLogsRefresh(); });
    es.onopen = () => { scheduleRefresh(); scheduleLogsRefresh(); };  // 首次连接/断线重连后补拉一次
  } catch (e) { setInterval(() => { refreshToday(); loadLogs(); }, 60000); }
}

function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}
function fmtCredit(n) {
  const v = Number(n || 0);
  return (Math.round(v * 100) / 100).toString();
}
function fmtTime(ts) {
  if (!ts) return '—';
  const d = new Date(ts * 1000);
  const p = x => String(x).padStart(2, '0');
  return p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes());
}
function fmtClock(ts) {
  if (!ts) return '—';
  const d = new Date(ts * 1000);
  const p = x => String(x).padStart(2, '0');
  return p(d.getHours()) + ':' + p(d.getMinutes());
}
function toast(msg) {
  const el = $('#toast');
  el.textContent = msg;
  el.classList.add('show');
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.remove('show'), 2600);
}

async function api(path, opts) {
  const o = Object.assign({credentials: 'same-origin', headers: {'Content-Type': 'application/json'}}, opts || {});
  const res = await fetch(path, o);
  if (res.status === 401) { location.href = '/login'; throw new Error('未登录'); }
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch (e) { data = text; }
  if (!res.ok) {
    let detail = data;
    if (data && typeof data === 'object') detail = data.detail || (data.error && data.error.message) || JSON.stringify(data);
    throw new Error(typeof detail === 'string' ? detail : JSON.stringify(detail));
  }
  return data;
}

const STATUS_LABEL = {planned: '待执行', running: '进行中', done: '完成', partial: '部分完成', failed: '失败', skipped: '跳过', cancelled: '已取消'};
const PERSONA_EMPTY = '<option value="">— 未设置 —</option>';

function modelSelectHtml(realm, selected) {
  const list = MODELS[realm] || [];
  let html = '<option value="">跟随默认</option>';
  let found = false;
  for (const m of list) {
    const v = realm === 'global' ? ('global:' + m.id) : m.id;
    if (v === selected) found = true;
    html += '<option value="' + esc(v) + '"' + (v === selected ? ' selected' : '') + '>' + esc(m.name + ' (' + m.id + ')') + '</option>';
  }
  if (selected && !found) {
    html += '<option value="' + esc(selected) + '" selected>' + esc(selected + '（不在模型列表）') + '</option>';
  }
  return html;
}

function globalModelSelectHtml(selected) {
  let html = '<option value="auto">auto（自动）</option>';
  const list = MODELS.cn || [];
  let found = (selected === 'auto' || !selected);
  for (const m of list) {
    if (m.id === 'auto') continue;
    if (m.id === selected) found = true;
    html += '<option value="' + esc(m.id) + '"' + (m.id === selected ? ' selected' : '') + '>' + esc(m.name + ' (' + m.id + ')') + '</option>';
  }
  if (!found && selected) html += '<option value="' + esc(selected) + '" selected>' + esc(selected) + '</option>';
  return html;
}

const STATE_ORDER = ['running', 'waiting', 'done', 'partial', 'failed', 'paused', 'unconfigured', 'idle'];

function paintAccState(card, a) {
  const el = $('.acc-state', card);
  if (!el) return;
  const rs = (a && a.run_state) || {};
  const st = rs.state || 'idle';
  el.className = 'acc-state pst ' + st;
  el.textContent = rs.label || st;
  el.title = rs.detail || '';
}

function renderPool() {
  const pool = OV.pool || {};
  const c = pool.counts || {};
  const t = pool.today || {};
  const sumEl = $('#poolSummary');
  if (sumEl) {
    const bits = [];
    const add = (cls, text) => { bits.push('<span class="badge ' + cls + '">' + esc(text) + '</span>'); };
    add('credits', '账号 ' + (pool.total == null ? '—' : pool.total) + ' · 可用 ' + (pool.usable == null ? '—' : pool.usable));
    add('warn', '运行中 ' + (c.running || 0));
    add('credits', '待运行 ' + (c.waiting || 0));
    add('ok', '今日已完成 ' + (c.done || 0));
    add('bad', '失败/部分 ' + ((c.failed || 0) + (c.partial || 0)));
    add('warn', '需暂停 ' + (c.paused || 0));
    add('warn', '风控加权 ' + (pool.risk_weighted || 0));
    add('credits', '未配置 ' + (c.unconfigured || 0) + ' · 待机 ' + (c.idle || 0));
    add(pool.master_enabled ? 'ok' : 'credits', '总开关 ' + (pool.master_enabled ? '开' : '关'));
    add('credits', '今日窗口 ' + (t.total || 0) + '（完成 ' + (t.done || 0) + ' · 运行 ' + (t.running || 0) + ' · 待执行 ' + (t.planned || 0) + ' · 失败 ' + (t.failed || 0) + '）');
    add('credits', '今日 ' + (t.turns || 0) + ' 轮 · ' + fmtCredit(t.credits) + ' 积分' + ((pool.daily_credit_cap || 0) > 0 ? ' / 上限 ' + pool.daily_credit_cap : ''));
    const eng = pool.sim_provider === 'external'
      ? (pool.ext_configured ? '外部 API 已配置' : '外部 API 未配置 → 回落 WorkBuddy 账号')
      : 'WorkBuddy 账号引擎';
    add(pool.sim_provider === 'external' && !pool.ext_configured ? 'warn' : 'ok', '引擎：' + eng);
    sumEl.innerHTML = '<div class="pool-badges">' + bits.join('') + '</div>';
  }
  const meta = $('#poolMeta');
  if (meta) {
    const parts = [];
    if (pool.last_tick_at) parts.push('调度心跳 ' + fmtTime(pool.last_tick_at));
    if (pool.now || OV.now) parts.push('刷新 ' + fmtTime(pool.now || OV.now));
    meta.textContent = parts.join(' · ');
  }
  const wrap = $('#poolTable');
  if (!wrap) return;
  const rows = (OV.accounts || []).slice().sort((a, b) => {
    const sa = (a.run_state || {}).state || 'idle', sb = (b.run_state || {}).state || 'idle';
    const ia = STATE_ORDER.indexOf(sa), ib = STATE_ORDER.indexOf(sb);
    return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib);
  });
  if (!rows.length) { wrap.innerHTML = '<div class="muted">暂无账号</div>'; return; }
  let html = '<table><thead><tr><th>账号</th><th>状态</th><th>说明</th><th>今日进度</th><th>今日积分</th><th>当前/最近窗口</th></tr></thead><tbody>';
  for (const a of rows) {
    const rs = a.run_state || {};
    const st = rs.state || 'idle';
    let wcol = '—';
    if (rs.window_id) wcol = '#' + rs.window_id + ' 进行中 ' + (rs.done_turns || 0) + '/' + (rs.target_turns || 0) + ' 轮';
    else if (rs.last_window_id) wcol = '#' + rs.last_window_id + ' ' + (STATUS_LABEL[rs.last_status] || rs.last_status || '');
    html += '<tr>' +
      '<td><b>' + esc(a.nickname || a.uid.slice(0, 8)) + '</b> <code>' + esc(a.uid.slice(0, 8)) + '</code>' +
      (a.upstream_name ? ' <span class="badge credits">' + esc(a.upstream_name) + '</span>' : '') + '</td>' +
      '<td><span class="pst ' + esc(st) + '">' + esc(rs.label || st) + '</span></td>' +
      '<td>' + esc(rs.detail || '') + '</td>' +
      '<td>完成 ' + (rs.today_done || 0) + ' 窗 · 待执行 ' + (rs.today_planned || 0) + (rs.today_failed ? ' · 失败 ' + rs.today_failed : '') + ' · ' + (rs.today_turns || 0) + ' 轮</td>' +
      '<td>' + fmtCredit(rs.today_credits) + '</td>' +
      '<td>' + esc(wcol) + '</td>' +
      '</tr>';
  }
  html += '</tbody></table>';
  wrap.innerHTML = html;
}

function builtinScenes(personaCode, occCode, stageCode) {
  const p = (OV.personas || {})[personaCode];
  const out = p ? (p.topics || []).slice() : [];
  const sd = (p && p.stages && stageCode) ? p.stages[stageCode] : null;
  if (sd && sd.scenes) for (const t of sd.scenes) if (!out.includes(t)) out.push(t);
  const o = (OV.occupations || {})[occCode];
  let extra = [];
  if (o) {
    const sc = o.scenes || {};
    if (sc[personaCode]) {
      extra = sc[personaCode] || [];
    } else {
      for (const k of Object.keys(sc)) {
        for (const t of (sc[k] || [])) if (!extra.includes(t)) extra.push(t);
      }
    }
  }
  for (const t of extra) if (!out.includes(t)) out.push(t);
  return out;
}

function renderChips(card) {
  const personaCode = $('.f-persona', card).value;
  const occCode = $('.f-occupation', card).value;
  const stageSel = $('.f-stage', card);
  const stageCode = stageSel ? stageSel.value : '';
  const builtin = builtinScenes(personaCode, occCode, stageCode);
  const prevOn = new Set($$('.chip.on', card).map(b => b.textContent));
  const wrap = $('.chips', card);
  wrap.innerHTML = '';
  if (!builtin.length) {
    wrap.innerHTML = '<span class="muted small">该人设没有内置情景，请在下面填写自定义情景（不填则用通用情景）</span>';
    return;
  }
  for (const t of builtin) {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'chip' + (prevOn.has(t) ? ' on' : '');
    b.textContent = t;
    b.addEventListener('click', () => b.classList.toggle('on'));
    wrap.appendChild(b);
  }
  // 换了人设时旧勾选可能不在新列表里：把没出现在内置列表里的旧勾选写进自定义输入框
  const extraInput = $('.f-extra-topics', card);
  if (extraInput.value.trim() === '') {
    const extras = Array.from(prevOn).filter(t => !builtin.includes(t));
    if (extras.length) extraInput.value = extras.join(', ');
  }
}

function fillStageOptions(card, personaCode, curStage) {
  const stages = ((OV.personas || {})[personaCode] || {}).stages || {};
  const wrap = $('.f-stage-wrap', card);
  const sel = $('.f-stage', card);
  if (!wrap || !sel) return;
  let html = '<option value="">— 不指定 —</option>';
  for (const [sc, S] of Object.entries(stages)) {
    html += '<option value="' + esc(sc) + '"' + (curStage === sc ? ' selected' : '') + '>' + esc(S.name) + '</option>';
  }
  sel.innerHTML = html;
  wrap.style.display = Object.keys(stages).length ? '' : 'none';
}

function fmtHour(v) {
  const n = Number(v);
  if (!isFinite(n)) return '';
  const h = Math.floor(n), m = Math.round((n - h) * 60);
  return (h < 10 ? '0' : '') + h + ':' + (m < 10 ? '0' : '') + m;
}
function fmtBands(bands) {
  return (bands || []).map(b => fmtHour(b[0]) + '–' + fmtHour(b[1])).join('、');
}
function personaBandSet(persona, stage) {
  const p = (OV.personas || {})[persona] || {};
  const sd = (p.stages || {})[stage] || null;
  const wd = (sd && sd.bands && sd.bands.length) ? sd.bands : (p.bands || []);
  const we = (sd && sd.bands_weekend && sd.bands_weekend.length) ? sd.bands_weekend
    : ((p.bands_weekend && p.bands_weekend.length) ? p.bands_weekend : wd);
  if (!wd.length) return null;  // custom / 未选人设：用档案 active_start–active_end
  return {wd: wd, we: we};
}
function clipBands(bands, start, end) {
  const out = [];
  for (const [a, b] of bands) {
    const ca = Math.max(a, start), cb = Math.min(b, end);
    if (cb - ca >= 0.25) out.push([ca, cb]);
  }
  return out;
}
function renderBands(card) {
  const el = $('.f-bands', card);
  if (!el) return;
  const persona = $('.f-persona', card).value;
  const stageSel = $('.f-stage', card);
  const stage = stageSel ? stageSel.value : '';
  let start = Number($('.f-start', card).value), end = Number($('.f-end', card).value);
  if (!isFinite(start)) start = 8;
  if (!isFinite(end)) end = 23;
  const def = personaBandSet(persona, stage);
  let wd, we, note = '';
  if (!def) {
    wd = [[start, end]];
    we = wd;
    note = '（自定义/未选人设，按下方数值）';
  } else {
    wd = def.wd;
    we = def.we;
    if (!(start === 8 && end === 23)) {
      const cw = clipBands(wd, start, end), ce = clipBands(we, start, end);
      if (cw.length || ce.length) {
        wd = cw.length ? cw : wd;
        we = ce.length ? ce : we;
        note = '（人设时段，经下方收窄）';
      } else {
        note = '（收窄时段与人设无交集，仍按人设默认）';
      }
    } else {
      note = '（人设默认；下方 8~23 = 不额外收窄）';
    }
  }
  const same = JSON.stringify(wd) === JSON.stringify(we);
  el.textContent = (same ? fmtBands(wd) : '工作日 ' + fmtBands(wd) + '；周末 ' + fmtBands(we)) + note;
}

function rotationText(prof) {
  if (!prof || !prof.persona_auto) return '';
  const p = (OV.personas || {})[prof.persona] || {};
  const sd = ((p.stages || {})[prof.stage]) || null;
  const occ = (OV.occupations || {})[prof.occupation];
  const bits = [];
  if (sd && sd.name) bits.push(sd.name);
  if (occ && occ.name) bits.push(occ.name);
  return '自动人设：本月场景 ' + (bits.length ? bits.join(' / ') : '通用') +
    (prof.rotation_month ? ' · ' + prof.rotation_month : '') + '（每月在同年龄层内轮换）';
}

function paintRotateHint(card, prof) {
  const el = $('.f-rotate-hint', card);
  if (!el) return;
  const t = rotationText(prof);
  el.textContent = t;
  el.style.display = t ? '' : 'none';
}

function buildAccounts() {
  const wrap = $('#accounts');
  wrap.innerHTML = '';
  const st = OV.today.stats;
  for (const acc of OV.accounts) {
    const prof = acc.profile || {};
    const card = document.createElement('div');
    card.className = 'acc collapsed';
    card.dataset.uid = acc.uid;
    let personaOpts = PERSONA_EMPTY;
    for (const [code, p] of Object.entries(OV.personas || {})) {
      personaOpts += '<option value="' + esc(code) + '"' + (prof.persona === code ? ' selected' : '') + '>' + esc(p.name) + '</option>';
    }
    let winOpts = '';
    for (let i = 1; i <= 5; i++) winOpts += '<option value="' + i + '"' + ((prof.windows_per_day || 3) === i ? ' selected' : '') + '>' + i + '</option>';
    const stages0 = ((OV.personas || {})[prof.persona] || {}).stages || {};
    let stageOpts = '<option value="">— 不指定 —</option>';
    for (const [sc, S] of Object.entries(stages0)) {
      stageOpts += '<option value="' + esc(sc) + '"' + (prof.stage === sc ? ' selected' : '') + '>' + esc(S.name) + '</option>';
    }
    let occOpts = '<option value="">— 不指定 —</option>';
    for (const [code, o] of Object.entries(OV.occupations || {})) {
      occOpts += '<option value="' + esc(code) + '"' + (prof.occupation === code ? ' selected' : '') + '>' + esc(o.name) + '</option>';
    }
    const badge = acc.usable
      ? '<span class="badge ok" data-role="usable">可用</span>'
      : '<span class="badge bad" data-role="usable" title="' + esc(acc.block_reason) + '">' + esc(acc.block_reason || '不可用') + '</span>';
    const rs0 = acc.run_state || {};
    const st0 = rs0.state || 'idle';
    card.innerHTML =
      '<div class="acc-head" title="点击展开/收起账号配置">' +
        '<button type="button" class="acc-toggle" aria-expanded="false" title="展开/收起账号配置">▸</button>' +
        '<span class="acc-name">' + esc(acc.nickname || '(未命名)') + '</span>' +
        '<code>' + esc(acc.uid.slice(0, 8)) + '</code>' +
        (acc.upstream_name ? '<span class="badge credits" data-role="group" title="账号所属分组">' + esc(acc.upstream_name) + '</span>' : '') +
        badge +
        '<span class="badge credits" data-role="credits">积分 ' + esc(acc.credits == null ? '—' : acc.credits) + '</span>' +
        (acc.manual_cooling ? '<span class="badge ' + (acc.usable ? 'warn' : 'bad') + '" data-role="manualcool" title="' + esc(acc.manual_reason || '') + '">' + (acc.usable ? '手动冷却保护中 · 仍照常养号' : '手动冷却中 · 已暂停养号') + '</span>' : '') +
        '<span class="acc-state pst ' + esc(st0) + '" title="' + esc(rs0.detail || '') + '">' + esc(rs0.label || st0) + '</span>' +
        '<span class="muted small">' + (acc.realm === 'global' ? '国际版' : '国内版') + '</span>' +
      '</div>' +
      '<div class="acc-body">' +
      '<div class="grid">' +
        '<label class="fld"><span>人设' + (prof.persona_auto ? '（自动分配·每月同层轮换）' : '') + '</span><select class="f-persona">' + personaOpts + '</select></label>' +
        '<label class="fld f-stage-wrap"><span>子阶段（可选）</span><select class="f-stage">' + stageOpts + '</select></label>' +
        '<label class="fld"><span>职业（可选，按人设换算成对应身份）</span><select class="f-occupation">' + occOpts + '</select></label>' +
        '<label class="fld f-custom-wrap"><span>自定义人设描述</span><input type="text" class="f-persona-custom" style="width:260px" placeholder="例如：30 岁的幼儿园老师，爱聊孩子和烘焙" value="' + esc(prof.persona_custom || '') + '"></label>' +
        '<label class="fld"><span>对话模型</span><select class="f-model">' + modelSelectHtml(acc.realm, prof.model || '') + '</select></label>' +
        '<label class="fld"><span>每天窗口数（随机 1~N）</span><select class="f-windows">' + winOpts + '</select></label>' +
        '<label class="fld"><span>加权（默认 1）</span><input type="number" class="f-weight" min="1" max="5" value="' + esc(prof.weight || 1) + '"></label>' +
        '<label class="fld"><span>每窗轮数</span><span><input type="number" class="f-tmin" min="1" max="10" value="' + esc(prof.turns_min || 2) + '"> ~ <input type="number" class="f-tmax" min="1" max="20" value="' + esc(prof.turns_max || 5) + '"></span></label>' +
        '<label class="fld"><span>活跃时段（按人设/子阶段自动变化）</span><span class="f-bands muted small" style="max-width:420px">…</span></label>' +
        '<label class="fld"><span>时段收窄（可选；默认 8~23 = 不额外收窄）</span><span><input type="number" class="f-start" min="0" max="23" value="' + esc(prof.active_start == null ? 8 : prof.active_start) + '"> ~ <input type="number" class="f-end" min="1" max="24" value="' + esc(prof.active_end == null ? 23 : prof.active_end) + '"></span></label>' +
        '<label class="chk"><input type="checkbox" class="f-enabled"' + (prof.enabled ? ' checked' : '') + '> 启用该账号</label>' +
        '<label class="chk" title="标记后会视为受限/风控账号：在它允许的时段内每天多排 1~2 次对话（限流/冷却不算）"><input type="checkbox" class="f-riskflag"' + (prof.risk_flag ? ' checked' : '') + '> 标记风控/受限（+1~2 次）</label>' +
      '</div>' +
      '<div class="topics-wrap">' +
        '<div class="topics-label">生活背景（可选，会带进“模拟用户”的提示词；如：68 岁，退休教师，住县城，老伴在，一儿一女，血压偏高，爱下棋。不填就只用人设的通用描述）</div>' +
        '<input type="text" class="f-background" style="width:100%" placeholder="年龄、职业、住哪、家庭成员、身体小毛病、爱好…" value="' + esc(prof.background || '') + '">' +
      '</div>' +
      '<div class="topics-wrap">' +
        '<div class="topics-label">话题/情景（点亮 = 只用这些；一个都不点亮 = 用人设 + 职业的全部内置情景；可另加自定义情景）</div>' +
        '<div class="chips"></div>' +
        '<input type="text" class="f-extra-topics" placeholder="自定义话题/情景，用逗号分隔（会加到上面）" value="' + esc((prof.topics || []).filter(t => !builtinScenes(prof.persona, prof.occupation, prof.stage).includes(t)).join(', ')) + '">' +
      '</div>' +
      '<div class="acc-actions">' +
        '<button type="button" class="btn primary f-save">保存</button>' +
        '<button type="button" class="btn f-run">立即试跑一个窗口</button>' +
        '<button type="button" class="btn f-random-persona" title="从预置人设选项里随机抽一套（人设/子阶段/职业），再让大模型编一段生活背景；先预览，确认后才写入该账号">随机生成人设</button>' +
        '<span class="muted small f-msg"></span>' +
        '<span class="muted small f-rotate-hint"></span>' +
      '</div>' +
      '<div class="persona-draft hidden"></div>' +
      '</div>';

    wrap.appendChild(card);
    card.dataset.rotMonth = String(prof.rotation_month || '');

    renderChips(card);
    paintRotateHint(card, prof);
    // 预置已选话题为 on
    const selected = new Set(prof.topics || []);
    if (selected.size) {
      $$('.chips .chip', card).forEach(b => { if (selected.has(b.textContent)) b.classList.add('on'); });
    }
    // 若未设置话题(空) 且人设有内置话题，则保持全部未点亮（= 全部话题）

    const syncCustom = () => {
      const code = $('.f-persona', card).value;
      $('.f-custom-wrap', card).style.display = (code === 'custom' || code === '') ? '' : 'none';
    };
    const syncStage = () => {
      fillStageOptions(card, $('.f-persona', card).value, $('.f-stage', card).value);
    };
    syncCustom();
    syncStage();
    renderBands(card);
    $('.f-persona', card).addEventListener('change', () => { syncStage(); renderChips(card); syncCustom(); renderBands(card); });
    $('.f-stage', card).addEventListener('change', () => { renderChips(card); renderBands(card); });
    $('.f-occupation', card).addEventListener('change', () => renderChips(card));
    $('.f-start', card).addEventListener('input', () => renderBands(card));
    $('.f-end', card).addEventListener('input', () => renderBands(card));
    $('.acc-head', card).addEventListener('click', () => toggleCard(card));
    $('.f-save', card).addEventListener('click', () => saveProfile(card, false));
    $('.f-run', card).addEventListener('click', () => runNow(card));
    $('.f-random-persona', card).addEventListener('click', () => randomPersona(card));
  }
  accountsBuilt = true;
}

function setCardExpanded(card, expanded) {
  card.classList.toggle('collapsed', !expanded);
  const btn = $('.acc-toggle', card);
  if (btn) {
    btn.textContent = expanded ? '▾' : '▸';
    btn.setAttribute('aria-expanded', expanded ? 'true' : 'false');
  }
}
function toggleCard(card) {
  setCardExpanded(card, card.classList.contains('collapsed'));
}
function setAllCardsExpanded(expanded) {
  $$('.acc').forEach(c => setCardExpanded(c, expanded));
}

async function randomPersona(card, avoid) {
  const uid = card.dataset.uid;
  const msgEl = $('.f-msg', card);
  const btn = $('.f-random-persona', card);
  btn.disabled = true;
  btn.textContent = '大模型生成中…';
  msgEl.className = 'muted small f-msg';
  msgEl.textContent = '';
  const reqBody = {uid: uid};
  if (avoid) {
    reqBody.avoid_persona = avoid.persona || '';
    reqBody.avoid_stage = avoid.stage || '';
    reqBody.avoid_occupation = avoid.occupation || '';
  }
  try {
    const r = await api('/api/autofarm/personas/generate', {method: 'POST', body: JSON.stringify(reqBody)});
    card._personaDraft = r.draft;
    renderPersonaDraft(card, r);
  } catch (e) {
    msgEl.textContent = '生成失败：' + e.message;
    msgEl.className = 'err small f-msg';
    toast('生成人设失败：' + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = '随机生成人设';
  }
}

function renderPersonaDraft(card, r) {
  const d = r.draft || {};
  const el = $('.persona-draft', card);
  const stage = d.stage_name ? ' · ' + esc(d.stage_name) : '';
  el.innerHTML =
    '<div class="pd-title">随机生成的人设草稿（未生效，请确认）</div>' +
    '<div class="pd-row"><b>预置人设：</b>' + esc(d.persona_name || d.persona || '') + stage + '</div>' +
    '<div class="pd-row"><b>职业/身份：</b>' + esc(d.occupation_name || '') + (d.role ? '（' + esc(d.role) + '）' : '') + '</div>' +
    '<div class="pd-row"><b>生活背景：</b>' + esc(d.background || '') + '</div>' +
    ((d.hint_topics && d.hint_topics.length) ? '<div class="pd-row muted">随机话题方向：' + esc(d.hint_topics.join('；')) + '</div>' : '') +
    '<div class="pd-row muted small">确认后会写入该账号档案并立即保存；情景恢复为该人设/职业的全部预置情景。' + (r.model ? ' 生成模型：' + esc(r.model) : '') + '</div>' +
    '<div class="pd-actions">' +
      '<button type="button" class="btn primary pd-apply">确认应用</button>' +
      '<button type="button" class="btn pd-reroll">重新随机</button>' +
      '<button type="button" class="btn pd-cancel">取消</button>' +
    '</div>';
  el.classList.remove('hidden');
  $('.pd-apply', el).addEventListener('click', () => applyPersonaDraft(card));
  $('.pd-reroll', el).addEventListener('click', () => randomPersona(card, card._personaDraft));
  $('.pd-cancel', el).addEventListener('click', () => {
    card._personaDraft = null;
    el.classList.add('hidden');
    el.innerHTML = '';
  });
}

async function applyPersonaDraft(card) {
  const d = card._personaDraft;
  if (!d) return;
  const el = $('.persona-draft', card);
  const btn = $('.pd-apply', el);
  if (btn) btn.disabled = true;
  try {
    const pSel = $('.f-persona', card);
    pSel.value = d.persona;
    $('.f-custom-wrap', card).style.display = (d.persona === 'custom' || d.persona === '') ? '' : 'none';
    fillStageOptions(card, d.persona, d.stage || '');
    const stSel = $('.f-stage', card);
    if (stSel) stSel.value = d.stage || '';
    $('.f-occupation', card).value = d.occupation || '';
    $('.f-background', card).value = d.background || '';
    $('.f-extra-topics', card).value = '';
    $$('.chips .chip.on', card).forEach(b => b.classList.remove('on'));
    renderChips(card);
    renderBands(card);
    const ok = await saveProfile(card, true);
    if (!ok) {
      if (btn) btn.disabled = false;
      return;
    }
    card._personaDraft = null;
    el.classList.add('hidden');
    el.innerHTML = '';
    toast('已应用随机人设：' + (d.persona_name || '') + (d.occupation_name ? ' · ' + d.occupation_name : ''));
    const msgEl = $('.f-msg', card);
    msgEl.textContent = '已应用随机人设并保存 ' + new Date().toLocaleTimeString();
    msgEl.className = 'muted small f-msg';
  } catch (e) {
    if (btn) btn.disabled = false;
    toast('应用失败：' + e.message);
  }
}

function collectProfile(card) {
  const persona = $('.f-persona', card).value;
  const chips = $$('.chips .chip.on', card).map(b => b.textContent);
  const extra = $('.f-extra-topics', card).value.split(/[,，]/).map(s => s.trim()).filter(Boolean);
  const topics = Array.from(new Set([].concat(chips, extra)));
  return {
    persona: persona,
    persona_custom: $('.f-persona-custom', card).value,
    occupation: $('.f-occupation', card).value,
    stage: $('.f-stage', card) ? $('.f-stage', card).value : '',
    background: $('.f-background', card).value,
    topics: topics,
    model: $('.f-model', card).value,
    weight: Number($('.f-weight', card).value) || 1,
    risk_flag: $('.f-riskflag', card).checked,
    enabled: $('.f-enabled', card).checked,
    windows_per_day: Number($('.f-windows', card).value),
    turns_min: Number($('.f-tmin', card).value),
    turns_max: Number($('.f-tmax', card).value),
    active_start: Number($('.f-start', card).value),
    active_end: Number($('.f-end', card).value)
  };
}

async function saveProfile(card, silent) {
  const uid = card.dataset.uid;
  const msgEl = $('.f-msg', card);
  try {
    const body = collectProfile(card);
    const r = await api('/api/autofarm/profiles/' + encodeURIComponent(uid), {method: 'PUT', body: JSON.stringify(body)});
    msgEl.textContent = '已保存 ' + new Date().toLocaleTimeString();
    msgEl.className = 'muted small f-msg';
    if (!silent) toast('已保存 ' + (r.profile.nickname || uid.slice(0, 8)));
    return true;
  } catch (e) {
    msgEl.textContent = '保存失败：' + e.message;
    msgEl.className = 'err small f-msg';
    toast('保存失败：' + e.message);
    return false;
  }
}

async function runNow(card) {
  const ok = await saveProfile(card, true);
  if (!ok) return;
  const uid = card.dataset.uid;
  const msgEl = $('.f-msg', card);
  const btn = $('.f-run', card);
  const turns = Math.max(1, Math.min(20, Number($('.f-tmin', card).value) || 2));
  btn.disabled = true;
  msgEl.className = 'muted small f-msg';
  msgEl.textContent = '已提交试跑（' + turns + ' 轮）…';
  try {
    const r = await api('/api/autofarm/run-now', {method: 'POST', body: JSON.stringify({uid: uid, turns: turns})});
    toast('已开始窗口 #' + r.window_id + '，可稍后在「今日窗口」查看');
    msgEl.textContent = '窗口 #' + r.window_id + ' 已开始（在下方查看进度）';
    setTimeout(refreshToday, 1000);
    setTimeout(refreshToday, 4000);
  } catch (e) {
    msgEl.textContent = '试跑失败：' + e.message;
    msgEl.className = 'err small f-msg';
    toast('试跑失败：' + e.message);
  } finally {
    setTimeout(() => { btn.disabled = false; }, 1200);
  }
}

function renderToday(today) {
  const s = today.stats || {};
  $('#todayStat').textContent = today.day + ' · 窗口 ' + (s.total || 0) +
    '（待执行 ' + (s.planned || 0) + ' · 进行中 ' + (s.running || 0) + ' · 完成 ' + (s.done || 0) +
    (s.partial ? ' · 部分完成 ' + s.partial : '') +
    (s.failed ? ' · 失败 ' + s.failed : '') +
    (s.skipped ? ' · 跳过 ' + s.skipped : '') +
    (s.cancelled ? ' · 取消 ' + s.cancelled : '') + '）· 对话 ' + (s.turns || 0) + ' 轮 · 积分 ' + fmtCredit(s.credits);
  const rows = today.windows || [];
  const wrap = $('#todayWrap');
  if (!rows.length) {
    wrap.innerHTML = '<div class="muted">今天还没有窗口。启用账号并打开总开关后，到点会自动排程；也可以在上面点「立即试跑一个窗口」。</div>';
    return;
  }
  let html = '<table><thead><tr><th>计划时间</th><th>账号</th><th>话题</th><th>人设</th><th>模型</th><th>状态</th><th>进度</th><th>积分</th><th></th></tr></thead><tbody>';
  for (const w of rows) {
    const st = w.status || 'planned';
    html += '<tr class="win" data-wid="' + w.id + '">' +
      '<td>' + esc(fmtClock(w.planned_at)) + '<span class="muted"> ' + esc(w.source === 'manual' ? '手动' : '') + '</span></td>' +
      '<td>' + esc(w.nickname || w.uid.slice(0, 8)) + '</td>' +
      '<td>' + esc(w.topic) + '</td>' +
      '<td>' + esc(w.persona) + '</td>' +
      '<td><code>' + esc(w.model) + '</code></td>' +
      '<td><span class="st ' + esc(st) + '">' + esc(STATUS_LABEL[st] || st) + '</span>' + (w.error ? ' <span class="err" title="' + esc(w.error) + '">!</span>' : '') + '</td>' +
      '<td>' + (w.done_turns || 0) + '/' + (w.target_turns || 0) + '</td>' +
      '<td>' + fmtCredit(w.credits) + '</td>' +
      '<td>' + (st === 'planned' ? '<button class="btn f-cancel" data-wid="' + w.id + '">取消</button>' : '查看') + '</td>' +
      '</tr>';
  }
  html += '</tbody></table>';
  wrap.innerHTML = html;
  $$('tr.win', wrap).forEach(tr => {
    tr.addEventListener('click', (ev) => {
      if (ev.target && ev.target.classList && ev.target.classList.contains('f-cancel')) return;
      openWindow(Number(tr.dataset.wid));
    });
  });
  $$('.f-cancel', wrap).forEach(btn => {
    btn.addEventListener('click', async (ev) => {
      ev.stopPropagation();
      try { await api('/api/autofarm/windows/' + btn.dataset.wid + '/cancel', {method: 'POST'}); toast('已取消'); refreshToday(); }
      catch (e) { toast('取消失败：' + e.message); }
    });
  });
}

async function openWindow(id) {
  try {
    const d = await api('/api/autofarm/windows/' + id);
    const w = d.window;
    $('#modalTitle').textContent = '窗口 #' + w.id + ' · ' + (w.nickname || w.uid.slice(0, 8));
    $('#modalMeta').innerHTML = '话题：' + esc(w.topic) + ' · 人设：' + esc(w.persona) +
      ' · 模型：<code>' + esc(w.model) + '</code> · 状态：' + esc(STATUS_LABEL[w.status] || w.status) +
      ' · 计划 ' + esc(fmtTime(w.planned_at)) + (w.finished_at ? ' · 结束 ' + esc(fmtTime(w.finished_at)) : '') +
      (w.error ? '<div class="err">' + esc(w.error) + '</div>' : '');
    let html = '';
    for (const m of (d.messages || [])) {
      const who = m.role === 'user' ? '用户（模拟）' : '助手（' + esc(w.nickname || '') + '）';
      html += '<div class="msg ' + esc(m.role) + '">' +
        '<div class="head"><span class="role">' + who + '</span>' +
        '<span>' + esc(m.model || '') + '</span>' +
        '<span>' + (m.prompt_tokens || 0) + '→' + (m.completion_tokens || 0) + ' tok</span>' +
        '<span>积分 ' + fmtCredit(m.credit) + '</span>' +
        '<span>' + (m.latency_ms || 0) + ' ms</span></div>' +
        '<div class="body">' + esc(m.content || '（空）') + '</div>' +
        (m.error ? '<div class="err">' + esc(m.error) + '</div>' : '') +
        '</div>';
    }
    if (!html) html = '<div class="muted" style="margin-top:10px">还没有消息（窗口可能还在排队/执行）。</div>';
    $('#modalMsgs').innerHTML = html;
    $('#modal').classList.remove('hidden');
  } catch (e) {
    toast('加载窗口失败：' + e.message);
  }
}

function fillLogAccountFilter() {
  const sel = $('#logAccount');
  if (!sel) return;
  const cur = sel.value;
  const seen = new Set();
  let html = '<option value="">全部账号</option>';
  for (const a of ((OV && OV.accounts) || [])) {
    if (!a.uid || seen.has(a.uid)) continue;
    seen.add(a.uid);
    html += '<option value="' + esc(a.uid) + '">' +
      esc((a.nickname || a.uid.slice(0, 8)) + (a.upstream_name ? ' · ' + a.upstream_name : '')) + '</option>';
  }
  sel.innerHTML = html;
  if (cur && $$('#logAccount option').some(o => o.value === cur)) sel.value = cur;
}

async function loadLogs() {
  const wrap = $('#logWrap');
  if (!wrap) return;
  const seq = ++logsSeq;
  const qs = new URLSearchParams();
  qs.set('days', $('#logDays') ? $('#logDays').value : '7');
  qs.set('limit', '200');
  const uid = $('#logAccount') ? $('#logAccount').value : '';
  const status = $('#logStatus') ? $('#logStatus').value : '';
  if (uid) qs.set('uid', uid);
  if (status) qs.set('status', status);
  try {
    const d = await api('/api/autofarm/logs?' + qs.toString());
    if (seq !== logsSeq) return;
    const st = d.stats || {};
    const meta = $('#logMeta');
    if (meta) meta.textContent = '保留 ' + d.retention_days + ' 天 · 当前 ' + d.since_day + ' ~ ' + d.today;
    const bits = [
      '共 ' + (d.total || 0) + ' 个窗口',
      '完成 ' + (st.done || 0),
      '失败/部分 ' + ((st.failed || 0) + (st.partial || 0)),
      '跳过/取消 ' + ((st.skipped || 0) + (st.cancelled || 0)),
      '进行中 ' + (st.running || 0),
      '待执行 ' + (st.planned || 0),
      '对话 ' + (st.turns || 0) + ' 轮',
      '积分 ' + fmtCredit(st.credits)
    ];
    const sum = $('#logSummary');
    if (sum) sum.textContent = bits.join(' · ') + ((d.total || 0) > (d.windows || []).length ? '（仅显示最近 ' + (d.windows || []).length + ' 条）' : '');
    const rows = d.windows || [];
    if (!rows.length) { wrap.innerHTML = '<div class="muted">这个范围内没有运行记录。</div>'; return; }
    let html = '<div style="overflow-x:auto"><table><thead><tr><th>时间</th><th>账号</th><th>话题</th><th>状态</th><th>进度</th><th>积分</th><th>备注</th></tr></thead><tbody>';
    for (const w of rows) {
      const stc = w.status || 'planned';
      const when = w.finished_at ? fmtTime(w.finished_at) : fmtTime(w.planned_at);
      html += '<tr class="win log-row" data-wid="' + w.id + '">' +
        '<td>' + esc(when) + (w.finished_at ? '' : '<span class="muted"> 计划</span>') + '</td>' +
        '<td>' + esc(w.nickname || String(w.uid || '').slice(0, 8)) + '</td>' +
        '<td>' + esc(w.topic || '') + '</td>' +
        '<td><span class="st ' + esc(stc) + '">' + esc(STATUS_LABEL[stc] || stc) + '</span></td>' +
        '<td>' + (w.done_turns || 0) + '/' + (w.target_turns || 0) + '</td>' +
        '<td>' + fmtCredit(w.credits) + '</td>' +
        '<td>' + (w.error ? '<span class="err" title="' + esc(w.error) + '">' + esc(String(w.error).slice(0, 60)) + '</span>' : '<span class="muted">' + esc((w.source === 'manual' ? '手动' : '自动') + (w.model ? ' · ' + w.model : '')) + '</span>') + '</td>' +
        '</tr>';
    }
    html += '</tbody></table></div>';
    wrap.innerHTML = html;
    $$('tr.log-row', wrap).forEach(tr => {
      tr.addEventListener('click', () => openWindow(Number(tr.dataset.wid)));
    });
  } catch (e) {
    if (seq === logsSeq) wrap.innerHTML = '<div class="err">加载运行日志失败：' + esc(e.message) + '</div>';
  }
}

function syncSimProviderUI() {
  const ext = $('#cfgSimProvider').value === 'external';
  const ef = $('#extFields');
  if (ef) ef.style.opacity = ext ? '1' : '.45';
  const wf = $('#wbSimFields');
  if (wf) wf.style.opacity = ext ? '.55' : '1';
}

function fillConfigForm() {
  const c = OV.config || {};
  $('#cfgEnabled').checked = !!c.enabled;
  $('#cfgFarmCooling').checked = c.farm_manual_cooling !== false;
  $('#cfgCap').value = c.daily_credit_cap == null ? 0 : c.daily_credit_cap;
  $('#cfgPmin').value = c.turn_pause_min == null ? 4 : c.turn_pause_min;
  $('#cfgPmax').value = c.turn_pause_max == null ? 18 : c.turn_pause_max;
  $('#cfgSimProvider').value = c.sim_provider || 'external';
  $('#cfgExtMode').value = c.ext_mode || 'script';
  $('#cfgExtBase').value = c.ext_api_base || '';
  $('#cfgExtModel').value = c.ext_model || '';
  $('#cfgExtTimeout').value = c.ext_timeout == null ? 90 : c.ext_timeout;
  $('#cfgExtProxy').value = c.ext_proxy || '';
  $('#cfgExtKey').value = '';
  $('#cfgExtKeyClear').checked = false;
  $('#extKeyState').textContent = c.ext_api_key_set ? ('已保存 …' + (c.ext_api_key_tail || '')) : '未设置';
  // 模拟发言账号下拉
  let sel = '<option value="">自动（优先别的可用账号）</option>';
  for (const a of (OV.accounts || [])) {
    sel += '<option value="' + esc(a.uid) + '"' + ((c.sim_account_uid || '') === a.uid ? ' selected' : '') + '>' +
      esc((a.nickname || a.uid.slice(0, 8)) + (a.upstream_name ? ' · ' + a.upstream_name : '') + (a.usable ? '' : '（不可用）')) + '</option>';
  }
  $('#cfgSimAccount').innerHTML = sel;
  $('#cfgSimModel').innerHTML = '';
  for (const realm of ['cn', 'global']) {
    const list = MODELS[realm] || [];
    if (!list.length) continue;
    const og = document.createElement('optgroup');
    og.label = realm === 'global' ? '国际版' : '国内版';
    for (const m of list) {
      const v = realm === 'global' ? ('global:' + m.id) : m.id;
      const o = document.createElement('option');
      o.value = v; o.textContent = m.name + ' (' + m.id + ')';
      if (v === c.sim_model) o.selected = true;
      og.appendChild(o);
    }
    $('#cfgSimModel').appendChild(og);
  }
  if (!$$('#cfgSimModel option').some(o => o.selected) && c.sim_model) {
    const o = document.createElement('option');
    o.value = c.sim_model; o.textContent = c.sim_model; o.selected = true;
    $('#cfgSimModel').appendChild(o);
  }
  $('#cfgDefaultModel').innerHTML = globalModelSelectHtml(c.default_model || 'auto');
  syncSimProviderUI();
}

async function saveConfig(silent) {
  const body = {
    enabled: $('#cfgEnabled').checked,
    farm_manual_cooling: $('#cfgFarmCooling').checked,
    daily_credit_cap: Number($('#cfgCap').value) || 0,
    turn_pause_min: Number($('#cfgPmin').value) || 0,
    turn_pause_max: Number($('#cfgPmax').value) || 0,
    default_model: $('#cfgDefaultModel').value,
    sim_provider: $('#cfgSimProvider').value,
    ext_mode: $('#cfgExtMode').value,
    ext_api_base: $('#cfgExtBase').value.trim(),
    ext_model: $('#cfgExtModel').value.trim(),
    ext_timeout: Number($('#cfgExtTimeout').value) || 90,
    ext_proxy: $('#cfgExtProxy').value.trim(),
    sim_account_uid: $('#cfgSimAccount').value,
    sim_model: $('#cfgSimModel').value
  };
  const newKey = $('#cfgExtKey').value.trim();
  if ($('#cfgExtKeyClear').checked) body.ext_api_key_clear = true;
  else if (newKey) body.ext_api_key = newKey;
  try {
    const r = await api('/api/autofarm/config', {method: 'PUT', body: JSON.stringify(body)});
    OV.config = r.config;
    fillConfigForm();
    if (!silent) toast('全局设置已保存');
    refreshToday();
    return true;
  } catch (e) {
    toast('保存失败：' + e.message);
    return false;
  }
}

async function refreshToday() {
  try {
    const ov = await api('/api/autofarm/overview');
    OV.today = ov.today;
    OV.config = ov.config;
    if (!accountsBuilt) {
      OV = ov;
      buildAccounts();
      fillConfigForm();
    } else {
      // 只更新账号状态/积分徽章；仅当自动人设首次分配或月度轮换时才同步人设相关下拉
      OV.accounts = ov.accounts;
      OV.pool = ov.pool;
      OV.now = ov.now;
      for (const a of ov.accounts) {
        const card = document.querySelector('.acc[data-uid="' + CSS.escape(a.uid) + '"]');
        if (!card) continue;
        const badge = $('.badge[data-role="credits"]', card);
        if (badge) badge.textContent = '积分 ' + (a.credits == null ? '—' : a.credits);
        const ub = $('.badge[data-role="usable"]', card);
        if (ub) {
          if (a.usable) { ub.className = 'badge ok'; ub.textContent = '可用'; ub.title = ''; }
          else { ub.className = 'badge bad'; ub.textContent = a.block_reason || '不可用'; ub.title = a.block_reason || ''; }
        }
        let mc = $('.badge[data-role="manualcool"]', card);
        if (a.manual_cooling) {
          if (!mc) {
            mc = document.createElement('span');
            mc.dataset.role = 'manualcool';
            if (badge) badge.insertAdjacentElement('afterend', mc);
            else card.querySelector('.acc-head').appendChild(mc);
          }
          mc.className = 'badge ' + (a.usable ? 'warn' : 'bad');
          mc.textContent = a.usable ? '手动冷却保护中 · 仍照常养号' : '手动冷却中 · 已暂停养号';
          mc.title = a.manual_reason || '';
        } else if (mc) {
          mc.remove();
        }
        paintAccState(card, a);
        const prof2 = a.profile || {};
        const selP = $('.f-persona', card);
        if (selP && !selP.value && prof2.persona) {
          // 系统自动分配了人设：下拉还空着就同步过来
          selP.value = prof2.persona;
          const cw = $('.f-custom-wrap', card);
          if (cw) cw.style.display = 'none';
          fillStageOptions(card, prof2.persona, prof2.stage || '');
          const oc = $('.f-occupation', card);
          if (oc) oc.value = prof2.occupation || '';
          card.dataset.rotMonth = String(prof2.rotation_month || '');
          renderChips(card);
        } else if (prof2.persona_auto && prof2.rotation_month && card.dataset.rotMonth !== String(prof2.rotation_month)) {
          // 自动人设到了新月份：同步同层轮换后的子阶段/职业与情景 chips
          card.dataset.rotMonth = String(prof2.rotation_month);
          if (selP && prof2.persona) selP.value = prof2.persona;
          fillStageOptions(card, prof2.persona, prof2.stage || '');
          const oc = $('.f-occupation', card);
          if (oc) oc.value = prof2.occupation || '';
          renderChips(card);
        }
        paintRotateHint(card, prof2);
      }
    }
    renderToday(OV.today);
    renderPool();
  } catch (e) {
    // 静默；下次重试
  }
}

async function boot() {
  try {
    const m = await api('/api/autofarm/models');
    MODELS = m.models || {cn: [], global: []};
  } catch (e) { /* 模型列表拿不到也能跑，用空列表 */ }
  try {
    OV = await api('/api/autofarm/overview');
    buildAccounts();
    fillConfigForm();
    renderToday(OV.today);
    renderPool();
    fillLogAccountFilter();
    loadLogs();
  } catch (e) {
    $('#accounts').innerHTML = '<div class="err">加载失败：' + esc(e.message) + '</div>';
  }
  $('#btnExpandAll').addEventListener('click', () => setAllCardsExpanded(true));
  $('#btnCollapseAll').addEventListener('click', () => setAllCardsExpanded(false));
  $('#btnSaveCfg').addEventListener('click', () => saveConfig(false));
  $('#btnSaveCfg2').addEventListener('click', () => saveConfig(false));
  $('#cfgSimProvider').addEventListener('change', syncSimProviderUI);
  $('#btnExtTest').addEventListener('click', async () => {
    const msg = $('#extTestMsg');
    const ok = await saveConfig(true);
    if (!ok) return;
    msg.className = 'muted small';
    msg.textContent = '测试中…';
    try {
      const r = await api('/api/autofarm/ext-test', {method: 'POST', body: '{}'});
      if (r.ok) {
        msg.className = 'small';
        msg.textContent = '✅ 通：' + String(r.content || '').slice(0, 30) + '（' + (r.latency_ms || 0) + ' ms）';
      } else {
        msg.className = 'err small';
        msg.textContent = '❌ ' + (r.error || '调用失败');
      }
    } catch (e) {
      msg.className = 'err small';
      msg.textContent = '❌ ' + e.message;
    }
  });
  $('#btnReplan').addEventListener('click', async () => {
    try {
      const r = await api('/api/autofarm/replan', {method: 'POST', body: '{}'});
      toast('已按当前配置重排今日计划（新建 ' + (r.created || []).length + ' 个窗口）');
      refreshToday();
    } catch (e) { toast('重排失败：' + e.message); }
  });
  $('#btnLogsRefresh').addEventListener('click', loadLogs);
  $('#logDays').addEventListener('change', loadLogs);
  $('#logAccount').addEventListener('change', loadLogs);
  $('#logStatus').addEventListener('change', loadLogs);
  $('#modalClose').addEventListener('click', () => $('#modal').classList.add('hidden'));
  $('#modal').addEventListener('click', (ev) => { if (ev.target === $('#modal')) $('#modal').classList.add('hidden'); });
  connectEvents();  // 不轮询：窗口开始/每条消息/结束/配置保存/排程变化时由服务端 SSE 推一次，页面兜底拉一次 overview
}
boot();
</script>
</body>
</html>'''
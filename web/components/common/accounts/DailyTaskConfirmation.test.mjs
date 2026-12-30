import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {JSDOM} from 'jsdom';
import React, {act, createElement as h} from 'react';
import * as runtime from 'react/jsx-runtime';
import ts from 'typescript';
import * as schedule from '../../../lib/upstream-schedule.ts';
import * as validation from '../../../lib/schedule-validation.ts';

function compile(path, modules) {
  const code = ts.transpileModule(readFileSync(new URL(path, import.meta.url), 'utf8'), {
    fileName: path,
    compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
  }).outputText;
  const output = {};
  new Function('require', 'exports', code)(id => modules[id], output);
  return output;
}

// 保留实际的任务行、确认弹窗、Radix 键盘交互及 API 请求体，只替换传输层和无关控件。
async function mountTasks(t, {upstream, checkin, realm = 'cn', scheduler = null, toast} = {}) {
  const dom = new JSDOM('<div id="root"></div>', {pretendToBeVisual: true, url: 'http://localhost/tasks'});
  const globals = {window: dom.window, document: dom.window.document, IS_REACT_ACT_ENVIRONMENT: true};
  for (const key of ['HTMLElement', 'HTMLInputElement', 'MutationObserver', 'Node', 'NodeFilter',
    'CustomEvent', 'getComputedStyle']) globals[key] = dom.window[key];
  const previous = Object.getOwnPropertyDescriptors(globalThis);
  for (const [key, value] of Object.entries(globals)) {
    Object.defineProperty(globalThis, key, {value, configurable: true});
  }
  const {createRoot} = await import('react-dom/client');
  const root = createRoot(document.getElementById('root'));
  t.after(async () => {
    await act(async () => root.unmount());
    dom.window.close();
    for (const key of Object.keys(globals)) {
      if (previous[key]) Object.defineProperty(globalThis, key, previous[key]);
      else delete globalThis[key];
    }
  });

  const calls = [];
  const plan = Object.fromEntries(['checkin', 'compensation', 'claim', 'full']
    .map(task => [task, {enabled: false, hour: 9, last_run: ''}]));
  Object.assign(plan.checkin, checkin);
  const transport = {
    interceptors: {response: {use() {}}},
    post: async (url, body) => {
      calls.push([url, body]);
      if (url === '/api/accounts/refresh-plan/run') {
        return {data: {checked: 2, renewed: 2, failed: 0, last_run: 123, next_run: 456}};
      }
      if (url === '/api/settings/upstream') {
        Object.assign(upstream, body.schedule);
        return {data: {available: true, schedule: structuredClone(upstream)}};
      }
      assert.equal(url, '/api/accounts/daily-plan/run');
      plan[body.task].last_run = new Date().toLocaleDateString('sv-SE') + '-09';
      return {data: {ok: true, message: 'ok', task: body.task, plan: structuredClone(plan)}};
    },
    put: async (url, body) => {
      calls.push([url, body]);
      assert.equal(url, '/api/accounts/daily-plan');
      Object.assign(plan, structuredClone(body));
      return {data: structuredClone(plan)};
    },
  };
  const tr = key => key;
  const blank = new Proxy({}, {get: () => () => null});
  const api = compile('../../../lib/api.ts', {
    axios: {default: {create: () => transport}}, './base-path': {BASE_PATH: ''}, './i18n': {t: tr, tp: tr},
  });
  api.accountApi.dailyPlan = async () => structuredClone(plan);
  api.accountApi.taskScheduler = async () => scheduler;
  api.accountApi.refreshPlan = async () => ({enabled: false, interval_days: 5, hour: 9});
  api.settingsApi.upstream = async () => ({available: !!upstream, schedule: structuredClone(upstream)});
  const modules = {
    react: React, 'react/jsx-runtime': runtime, 'lucide-react': blank,
    '@/lib/api': api, '@/lib/upstream-schedule': schedule, '@/lib/toast': {notify: toast ?? blank},
    '@/lib/checkin-notice': compile('../../../lib/checkin-notice.ts', {}),
    '@/lib/base-path': {BASE_PATH: ''}, '@/lib/schedule-validation': validation, '@/lib/i18n/rich-text': blank,
    '@/lib/format': {fmtDateTime: v => 'marker-' + v},
    '@/lib/i18n/provider': {useT: () => tr, useI18n: () => ({t: tr, tp: tr})},
    '@/lib/realm-context': {useRealm: () => ({realm})}, '@/lib/utils': {cn: tr},
    '@/components/common/settings/UpstreamReloadNotice': blank, './CreditQueueSection': blank,
    '@/components/ui/alert-dialog': {
      ...await import('@radix-ui/react-alert-dialog'), AlertDialogHeader: 'div', AlertDialogFooter: 'div',
    },
    '@/components/ui/button': {Button: 'button'}, '@/components/ui/input': {Input: 'input'},
    '@/components/ui/label': {Label: 'label'},
    '@/components/ui/select': {
      Select: ({children, value, disabled, onValueChange}) => h('select', {
        value, disabled, 'aria-label': children[0].props['aria-label'],
        onChange: e => onValueChange(e.target.value),
      }, children[1].props.children),
      SelectItem: 'option', SelectContent: 'div', SelectValue: 'div', SelectTrigger: 'button',
    },
    '@/components/ui/switch': {Switch: ({checked, disabled, onCheckedChange, 'aria-label': label}) =>
      h('input', {type: 'checkbox', checked, disabled, onChange: e => onCheckedChange(e.target.checked), 'aria-label': label})},
  };
  modules['@/components/common/layout/ConfirmDialog'] = compile('../layout/ConfirmDialog.tsx', modules);
  modules['@/components/common/states/LoadError'] = compile('../states/LoadError.tsx', modules);
  const {RefreshPlanCard} = compile('./RefreshPlanCard.tsx', modules);
  let key = 0;
  const mount = () => act(async () => root.render(h(RefreshPlanCard, {key: ++key})));
  await mount();
  const toggle = name => document.querySelector('input[aria-label="accounts.daily' + name + '"]');
  const buttons = (element, text) => [...element.querySelectorAll('button')].filter(b => b.textContent === text);
  const run = name => act(async () => buttons(toggle(name).parentElement, 'tasks.planRunNow')[0].click());
  const save = () => act(async () => buttons(document, 'common.save').at(-1).click());
  const click = name => act(async () => toggle(name).click());
  const choose = (label, value) => act(async () => {
    const select = document.querySelector('select[aria-label="' + label + '"]');
    assert.ok(select && !select.disabled);
    select.value = value;
    select.dispatchEvent(new window.Event('change', {bubbles: true}));
  });
  const hours = () => [...document.querySelectorAll('select[aria-label^="accounts.dailyCheckin"]')].map(s => s.value);
  return {api, calls, toggle, run, save, click, choose, hours, mount};
}

test('the full daily run requires explicit confirmation every time and never saves the schedule', async t => {
  const {api, calls, toggle, run} = await mountTasks(t);
  for (const invalid of [undefined, false, 'true', 1]) {
    await assert.rejects(api.accountApi.runDailyTask('full', invalid), /dailyFullWarn/);
  }
  const dialog = () => document.querySelector('[role="alertdialog"]');
  const button = key => [...dialog().querySelectorAll('button')].find(b => b.textContent === key);
  await run('Full');
  assert.match(dialog().textContent, /tasks.dailyFullConfirmBody/);
  assert.equal(document.activeElement, button('common.cancel'));
  await act(async () => button('common.cancel').click());
  assert.equal(dialog(), null);
  await run('Full');
  await act(async () => document.dispatchEvent(new window.KeyboardEvent('keydown', {key: 'Escape'})));
  assert.equal(dialog(), null);
  assert.deepEqual(calls, []);

  await run('Full');
  await act(async () => {
    const confirm = button('tasks.runFullConfirmOk');
    confirm.click();
    confirm.click();
  });
  const endpoint = '/api/accounts/daily-plan/run';
  assert.equal(dialog(), null);
  assert.deepEqual(calls, [[endpoint, {task: 'full', confirm: true}]]);
  assert.equal(toggle('Full').checked, false);
  await run('Full');
  await act(async () => button('common.cancel').click());
  for (const task of ['Checkin', 'Compensation', 'Claim']) {
    await run(task);
    assert.equal(dialog(), null);
    assert.deepEqual(calls.at(-1), [endpoint, {task: task.toLowerCase()}]);
  }
  assert.equal(calls.length, 4);
});

test('run now shows unconfirmed check-ins separately and preserves real failures and group details', async t => {
  const notices = [];
  const toast = Object.fromEntries(['ok', 'info', 'err', 'warn']
    .map(level => [level, (...args) => notices.push([level, ...args])]));
  const {api, run} = await mountTasks(t, {toast});
  let message = '签到 0/0 成功（2 个未确认，未提交签到）';
  api.accountApi.runDailyTask = async () => ({ok: false, message, plan: await api.accountApi.dailyPlan()});
  await run('Checkin');
  assert.deepEqual(notices.pop(), ['info', 'accounts.checkinUnconfirmed', undefined]);
  message = '签到 1/2 成功（3 个今日已签）（Main 1/1；Group B 0/1）（1 个未确认，未提交签到）';
  await run('Checkin');
  assert.deepEqual(notices.pop(), ['warn', 'accounts.checkinPartial',
    'accounts.checkinPartialDetail accounts.checkinUnconfirmed accounts.checkinAlreadyNote Main 1/1；Group B 0/1']);
  message = 'unknown failure';
  await run('Checkin');
  assert.deepEqual(notices.pop(), ['warn', 'tasks.dailyRunFailed', message]);
});

test('run now refreshes only the run marker and keeps unsaved panel and upstream edits', async t => {
  const upstream = {checkin_enabled: true, checkin_hours: [7, 15, 21]};
  const {calls, click, choose, toggle, run, save, hours} = await mountTasks(t, {upstream});
  await click('Claim');
  await choose('accounts.dailyCheckin 2', '16');
  await run('Checkin');
  assert.deepEqual(calls, [['/api/accounts/daily-plan/run', {task: 'checkin'}]]);
  assert.equal(toggle('Claim').checked, true);
  assert.deepEqual(hours(), ['7', '16', '21']);
  assert.doesNotMatch(toggle('Checkin').parentElement.textContent, /tasks.dailyRan/);
  await run('Claim');
  assert.match(toggle('Claim').parentElement.textContent, /tasks.dailyRan/);
  await save();
  assert.equal(calls.length, 4);
  assert.equal(calls[2][1].claim.enabled, true);
  assert.deepEqual(calls[3], ['/api/settings/upstream', {schedule: {checkin_hours: [7, 16, 21]}}]);
});

test('pausing and resuming upstream check-in preserves all slots, including after a page refresh', async t => {
  const upstream = {checkin_enabled: true, checkin_hours: [7, 15, 21]};
  const {calls, click, hours, save, mount, toggle} = await mountTasks(t, {upstream, realm: 'global'});
  assert.deepEqual(hours(), ['7', '15', '21']);
  await click('Checkin');
  await save();
  assert.equal(toggle('Checkin').checked, false);
  assert.deepEqual(hours(), ['7', '15', '21']);
  await mount();
  assert.deepEqual(hours(), ['7', '15', '21']);
  await click('Checkin');
  await save();
  assert.match(toggle('Checkin').parentElement.textContent, /tasks.checkinUpstreamNote/);
  assert.deepEqual(calls, [
    ['/api/settings/upstream', {schedule: {checkin_enabled: false}}],
    ['/api/settings/upstream', {schedule: {checkin_enabled: true}}],
  ]);
});

test('an explicit executor choice while both schedules are off preserves each side’s hours', async t => {
  const upstream = {checkin_enabled: false, checkin_hours: [8, 20]};
  const {calls, click, choose, save, hours, toggle} = await mountTasks(t, {upstream, checkin: {hour: 11}});
  await choose('tasks.checkinExecutor', 'upstream');
  assert.deepEqual(hours(), ['8', '20']);
  await choose('tasks.checkinExecutor', 'panel');
  assert.deepEqual(hours(), ['11']);
  assert.deepEqual(calls, []);
  await click('Checkin');
  await save();
  assert.match(toggle('Checkin').parentElement.textContent, /tasks.checkinPanelNote/);
  assert.equal(calls.length, 1);
  assert.equal(calls[0][0], '/api/accounts/daily-plan');
  assert.equal(calls[0][1].checkin.hour, 11);
  assert.equal(calls[0][1].checkin.enabled, true);
  assert.deepEqual(upstream, {checkin_enabled: false, checkin_hours: [8, 20]});
});

test('active server settings override a remembered choice and unreadable upstream data cannot create a conflict', async t => {
  const upstream = {checkin_enabled: false, checkin_hours: [6, 18]};
  const {api, calls, choose, hours, mount, toggle} = await mountTasks(t, {upstream});
  await choose('tasks.checkinExecutor', 'upstream');
  const getPlan = api.accountApi.dailyPlan;
  api.accountApi.dailyPlan = async () => {
    const p = await getPlan();
    p.checkin = {enabled: true, hour: 14, last_run: ''};
    return p;
  };
  await mount();
  assert.ok(toggle('Checkin').checked);
  assert.deepEqual(hours(), ['14']);
  assert.equal(document.querySelector('[aria-label="tasks.checkinExecutor"]'), null);
  api.settingsApi.upstream = async () => ({available: false, error: 'unavailable'});
  api.accountApi.taskScheduler = async () => ({upstream: {available: false}, conflicts: ['checkin']});
  await mount();
  assert.doesNotMatch(document.body.textContent, /tasks.schedulerConflictTitle/);
  assert.match(document.body.textContent, /tasks.checkinPanelNote/);
  assert.deepEqual(calls, []);
});

test('manual token refresh keeps the pending schedule and updates only the timestamps', async t => {
  const {calls, choose} = await mountTasks(t);
  const token = () => document.querySelector('input[aria-label="tasks.planTokenSection"]');
  await act(async () => token().click());
  await choose('tasks.planHour', '12');
  await act(async () => document.querySelector('[title="tasks.planRunNowTitle"]').click());
  assert.equal(calls.length, 1);
  assert.equal(calls[0][0], '/api/accounts/refresh-plan/run');
  assert.equal(token().checked, true);
  assert.equal(document.querySelector('select[aria-label="tasks.planHour"]').value, '12');
  assert.match(document.body.textContent, /marker-123.*marker-456/);
});

test('a failed check-in schedule load can be retried in place without running or writing any task', async t => {
  const {api, calls, mount, toggle} = await mountTasks(t);
  const getPlan = api.accountApi.dailyPlan;
  api.accountApi.dailyPlan = async () => { throw new Error('offline'); };
  await mount();
  const section = document.getElementById('daily-checkin');
  assert.match(section.textContent, /state.loadFailed/);
  assert.equal(toggle('Checkin'), null);
  api.accountApi.dailyPlan = getPlan;
  await act(async () => section.querySelector('button').click());
  assert.ok(toggle('Checkin'));
  assert.deepEqual(calls, []);
});

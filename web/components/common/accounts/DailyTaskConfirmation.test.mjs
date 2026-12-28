import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {JSDOM} from 'jsdom';
import React, {act, createElement as h} from 'react';
import * as runtime from 'react/jsx-runtime';
import ts from 'typescript';
import * as schedule from '../../../lib/upstream-schedule.ts';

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
test('the full daily run requires explicit confirmation every time and never saves the schedule', async t => {
  const dom = new JSDOM('<div id="root"></div>', {pretendToBeVisual: true});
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
  const transport = {
    interceptors: {response: {use() {}}},
    post: async (url, body) => {
      calls.push([url, body]);
      return {data: {ok: true, message: 'ok'}};
    },
    put: async (url, body) => {calls.push([url, body]);},
  };
  const tr = key => key;
  const blank = new Proxy({}, {get: () => () => null});
  const api = compile('../../../lib/api.ts', {
    axios: {default: {create: () => transport}}, './base-path': {BASE_PATH: ''}, './i18n': {t: tr, tp: tr},
  });
  for (const invalid of [undefined, false, 'true', 1]) {
    await assert.rejects(api.accountApi.runDailyTask('full', invalid), /dailyFullWarn/);
  }
  const plan = Object.fromEntries(['checkin', 'compensation', 'claim', 'full']
    .map(task => [task, {enabled: false, hour: 9, last_run: ''}]));
  api.accountApi.dailyPlan = async () => plan;
  api.accountApi.taskScheduler = async () => null;
  api.accountApi.refreshPlan = async () => ({enabled: false, interval_days: 5, hour: 9});
  api.settingsApi.upstream = async () => ({available: false});
  const modules = {
    react: React, 'react/jsx-runtime': runtime, 'lucide-react': blank,
    '@/lib/api': api, '@/lib/upstream-schedule': schedule, '@/lib/toast': {notify: blank},
    '@/lib/i18n/provider': {useT: () => tr, useI18n: () => ({t: tr, tp: tr})},
    '@/lib/realm-context': {useRealm: () => ({realm: 'cn'})}, '@/lib/utils': {cn: tr},
    '@/components/common/settings/UpstreamReloadNotice': blank, './CreditQueueSection': blank,
    '@/components/ui/alert-dialog': {
      ...await import('@radix-ui/react-alert-dialog'), AlertDialogHeader: 'div', AlertDialogFooter: 'div',
    },
    '@/components/ui/button': {Button: 'button'}, '@/components/ui/input': {Input: 'input'},
    '@/components/ui/label': {Label: 'label'}, '@/components/ui/select': blank,
    '@/components/ui/switch': {Switch: ({checked, 'aria-label': label}) =>
      h('input', {type: 'checkbox', checked, readOnly: true, 'aria-label': label})},
  };
  modules['@/components/common/layout/ConfirmDialog'] = compile('../layout/ConfirmDialog.tsx', modules);
  const {RefreshPlanCard} = compile('./RefreshPlanCard.tsx', modules);
  await act(async () => root.render(h(RefreshPlanCard)));
  const toggle = name => document.querySelector('[aria-label="accounts.daily' + name + '"]');
  const run = name => act(async () => toggle(name).parentElement.querySelector('button').click());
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

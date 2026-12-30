import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {JSDOM} from 'jsdom';
import React, {act, createElement as h} from 'react';
import * as runtime from 'react/jsx-runtime';
import ts from 'typescript';
import * as queue from '../../../lib/credit-queue.ts';

// 挂载设置区和真实草稿校验。示例只读本地参数，不能为了预览而改动账号或触发查分。
test('credit queue illustrates a draft without writes and keeps restore separate from turning off', async t => {
  const dom = new JSDOM('<div id="root"></div>', {pretendToBeVisual: true});
  const globals = {window: dom.window, document: dom.window.document, IS_REACT_ACT_ENVIRONMENT: true};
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

  let plan = {enabled: false, slots: 2, threshold: 100, interval_minutes: 5, revision: 'first'};
  let managed = 0;
  let lastRound;
  let refresh;
  const calls = [];
  const status = () => ({
    plan, running: false, restoring: false,
    groups: [{id: 0, managed, pending: 0, exempt: 0, last_round: lastRound}],
  });
  const accountApi = {
    creditQueue: async () => {calls.push('read'); return status();},
    saveCreditQueue: async value => {
      calls.push(value.enabled ? 'on' : 'off');
      plan = {...value, revision: 'next'};
      return status();
    },
    restoreCreditQueue: async () => {
      calls.push('restore');
      managed = lastRound ? 0 : 1;
      lastRound = {restore: true, failed: managed};
      return status();
    },
    runCreditQueue: async () => {calls.push('run'); managed = 8; return status();},
  };
  const hide = () => null;
  const modules = {
    react: React, 'react/jsx-runtime': runtime, 'lucide-react': {Loader2: hide, Play: hide, Save: hide, RotateCcw: hide},
    '@/lib/credit-queue': queue, '@/lib/api': {accountApi},
    '@/lib/toast': {notify: {ok() {}}}, '@/lib/use-heartbeat': {useHeartbeat(load) {refresh = load;}},
    '@/lib/format': {fmtDateTime: () => 'now'},
    '@/lib/i18n/provider': {useT: () => (key, args) => [key, ...Object.values(args ?? {})].join(' ')},
    '@/components/ui/input': {Input: 'input'}, '@/components/ui/label': {Label: 'label'},
    '@/components/ui/button': {Button: 'button'},
    '@/components/ui/switch': {Switch: ({checked, onCheckedChange}) => h('button', {
      id: 'toggle', onClick: () => onCheckedChange(!checked),
    })},
    '@/components/common/layout/ConfirmDialog': {
      ConfirmDialog: ({trigger, onConfirm}) => React.cloneElement(trigger, {onClick: onConfirm}),
    },
  };
  const output = {};
  const code = ts.transpileModule(readFileSync(new URL('./CreditQueueSection.tsx', import.meta.url), 'utf8'), {
    fileName: 'CreditQueueSection.tsx',
    compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
  }).outputText;
  new Function('require', 'exports', code)(id => modules[id], output);
  const toggle = () => act(async () => document.getElementById('toggle').click());
  const find = key => Array.from(document.querySelectorAll('button')).find(el => el.textContent.trim() === key);
  const click = key => act(async () => find(key).click());
  const edit = (field, value) => act(async () => {
    const input = document.getElementById('credit-queue-' + field);
    Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set.call(input, value);
    input.dispatchEvent(new window.Event('input', {bubbles: true}));
  });
  const example = () => document.querySelector('aside')?.textContent;

  await act(async () => root.render(h(output.CreditQueueSection)));
  assert.equal(example(), undefined);
  await toggle();
  assert.match(example(), /example 10.*keep 2.*standby 8.*nextCheck 5.*below 100.*shortfall/);
  await edit('slots', '50');
  await edit('threshold', '0');
  await edit('interval_minutes', '1');
  assert.match(example(), /keep 10.*standby 0.*nextCheck 1.*noThreshold/);
  assert.doesNotMatch(example(), /shortfall/);
  await edit('slots', '');
  assert.equal(example(), undefined);
  assert.ok(find('common.save').disabled);
  await click('settings.revert');
  assert.deepEqual(calls, ['read']);

  await toggle();
  plan = {...plan, revision: 'other'};
  await act(refresh);
  assert.equal(example(), undefined);
  assert.ok(find('common.save').disabled);
  assert.match(document.body.textContent, /creditQueue.stale/);
  await click('settings.revert');
  assert.deepEqual(calls, ['read', 'read']);

  await toggle();
  await click('common.save');
  assert.equal(managed, 0);
  await click('tasks.planRunNow');
  await toggle();
  assert.match(document.body.textContent, /creditQueue.turnOff creditQueue.restore/);
  assert.equal(find('creditQueue.restore'), undefined);
  await click('common.save');
  assert.equal(managed, 8);
  assert.match(document.body.textContent, /creditQueue.parked 8/);
  assert.doesNotMatch(document.body.textContent, /creditQueue.remaining/);
  await click('creditQueue.restore');
  assert.match(document.body.textContent, /creditQueue.remaining 1/);
  await click('creditQueue.restore');
  assert.equal(find('creditQueue.restore'), undefined);
  assert.doesNotMatch(document.body.textContent, /creditQueue.remaining|creditQueue.parked/);
  assert.deepEqual(calls, ['read', 'read', 'on', 'read', 'run', 'read', 'off', 'read', 'restore', 'read', 'restore', 'read']);

  plan = {...plan, enabled: true, revision: 'active'};
  lastRound = {at: 1798555462, active: 6, enabled: 0, disabled: 0, failed: 0, unknown: 6, restore: false};
  await act(refresh);
  assert.match(document.body.textContent, /creditQueue.failures 6 0.*creditQueue.unverifiedKept/);
  assert.doesNotMatch(document.body.textContent, /creditQueue.unknownReason/);
  lastRound = {...lastRound, unknown_reasons: {schema: 4, group_mismatch: 2}};
  await act(refresh);
  assert.deepEqual([...document.querySelectorAll('li dl > div')].map(el => el.textContent), [
    'creditQueue.unknownReason.schema4', 'creditQueue.unknownReason.group_mismatch2',
  ]);
  lastRound = {...lastRound, unknown_reasons: {'private-account': 6}};
  await act(refresh);
  assert.doesNotMatch(document.body.textContent, /private-account|creditQueue.unknownReason/);
  lastRound = {...lastRound, active: 2, disabled: 4, unknown: 0};
  await act(refresh);
  assert.match(document.body.textContent, /creditQueue.results 2 0 4/);
  assert.doesNotMatch(document.body.textContent, /creditQueue.unknownReason|creditQueue.unverifiedKept/);
  assert.ok(calls.slice(-4).every(call => call === 'read'));
});

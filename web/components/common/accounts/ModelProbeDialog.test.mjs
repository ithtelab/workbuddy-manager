import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {JSDOM} from 'jsdom';
import React, {act, createElement as h} from 'react';
import * as runtime from 'react/jsx-runtime';
import ts from 'typescript';
import * as accountStatus from '../../../lib/account-status.ts';
import * as batches from '../../../lib/probe-batches.ts';

const account = {file: 'sample.json', nickname: 'Sample', uid: 'abc', needs_relogin: true};
const models = Array.from({length: 11}, (_, i) => ({id: 'm' + i}));

async function setup(t, accountApi) {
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
  const translate = (key, args) => [key, ...Object.values(args ?? {})].join(' ');
  const messages = [];
  const notify = Object.fromEntries(['ok', 'info', 'warn', 'err'].map(
    level => [level, (...args) => messages.push([level, ...args])],
  ));
  const modules = {
    react: React, 'react/jsx-runtime': runtime, 'lucide-react': new Proxy({}, {get: () => () => null}),
    '@/lib/i18n/provider': {useI18n: () => ({t: translate}), useT: () => translate},
    '@/lib/api': {accountApi, errText: e => e.message},
    '@/lib/use-async-data': {useAsyncAll: () => ({values: {catalog: {models}}})},
    '@/lib/probe-batches': batches, '@/lib/account-status': accountStatus, '@/lib/toast': {notify},
    '@/components/ui/button': {Button: 'button'}, '@/components/ui/badge': {Badge: 'span'},
    '@/components/animate-ui/radix/dialog': {
      Dialog: ({open, children}) => open ? children : null, DialogContent: ({children}) => children,
      DialogDescription: 'p', DialogFooter: 'footer', DialogHeader: 'header', DialogTitle: 'h2',
    },
    './AddAccountDialog': {AddAccountDialog: ({open, target}) => open ? h('output', null, target?.uid) : null},
  };
  const mount = async (name, component) => {
    const output = {};
    const code = ts.transpileModule(readFileSync(new URL(name, import.meta.url), 'utf8'), {
      fileName: name,
      compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
    }).outputText;
    new Function('require', 'exports', code)(id => modules[id], output);
    const render = (accounts, upstreamId = 7) => act(async () => root.render(h(output[component], {
      open: true, accounts, upstreamId, realm: 'personal',
      onSuccess: () => messages.push('success'),
    })));
    await render([account]);
    return render;
  };
  const click = key => act(async () => {
    const button = Array.from(document.querySelectorAll('button')).find(el => el.textContent === key);
    assert.ok(button && !button.disabled, key);
    button.click();
  });
  return {click, mount, messages};
}

test('probe matrix counts reserve skips across batches without a credit error or gateway warning', async t => {
  let skipped = true;
  const calls = [];
  const {click, mount} = await setup(t, {
    async probeModels(files, ids, group) {
      calls.push([files, ids.length, group]);
      const summary = {ok: 0, rate: 0, credit: 0, auth: 0, no_model: 0, error: 0};
      const results = ids.map(model => {
        const status = skipped && (model === 'm0' || model === 'm10') ? 'credit_reserve'
          : model === 'm1' ? 'credit' : 'ok';
        summary[status] = (summary[status] ?? 0) + 1;
        return {file: account.file, model, status, message: status, gateway_synced: status === 'ok' && skipped};
      });
      return {summary, results, requests: results.length};
    },
  });
  await mount('./ModelProbeDialog.tsx', 'ModelProbeDialog');
  await click('accounts.probeSelectAll');
  await click('accounts.probeRun');
  assert.deepEqual(calls, [[[account.file], 10, 7], [[account.file], 1, 7]]);
  assert.match(document.body.textContent, /accounts.probeStatusCreditReserve 2/);
  assert.match(document.body.textContent, /accounts.probeStatusCredit 1/);
  assert.match(document.body.textContent, /accounts.probeSynced 8/);
  assert.doesNotMatch(document.body.textContent, /accounts.probeSyncFailed|accounts.probeStatusError/);
  assert.equal(document.querySelector('[role="status"]').textContent, 'accounts.probeCreditReserveHint');
  const cells = document.querySelectorAll('tbody td span');
  for (const index of [0, 10]) {
    assert.equal(cells[index].textContent, 'accounts.probeStatusCreditReserve');
    assert.equal(cells[index].title, 'accounts.probeCreditReserveHint');
    assert.match(cells[index].className, /text-muted-foreground/);
  }
  // 模拟旧版服务端没有 credit_reserve 汇总字段，真正的网关同步失败仍要显示。
  skipped = false;
  await click('accounts.probeRun');
  assert.doesNotMatch(document.body.textContent, /accounts.probeStatusCreditReserve|accounts.probeCreditReserveHint|NaN/);
  assert.match(document.body.textContent, /accounts.probeSyncFailed/);
});

test('a skipped ping gives a neutral notice and leaves the relogin queue alone', async t => {
  const replies = [
    {ok: false, status: 'credit_reserve', message: 'skipped'},
    {ok: false, message: 'expired'},
    {ok: true, message: 'available'},
  ];
  const {click, mount, messages} = await setup(t, {test: async () => replies.shift()});
  await mount('./ReloginQueue.tsx', 'ReloginQueueDialog');
  await click('accounts.reloginQueuePing');
  assert.deepEqual(messages, [['info', 'accounts.probeStatusCreditReserve', 'accounts.probeCreditReserveHint']]);
  await click('accounts.reloginQueuePing');
  await click('accounts.reloginQueuePing');
  assert.deepEqual(messages.slice(1), [['warn', 'expired'], ['ok', 'available'], 'success']);
});

test('queue updates cannot retarget an open login dialog or turn it into a new login', async t => {
  const {click, mount} = await setup(t, {});
  const render = await mount('./ReloginQueue.tsx', 'ReloginQueueDialog');
  const other = {...account, file: 'other.json', uid: 'other'};
  await click('accounts.reloginQueueReloginCurrent');
  for (const accounts of [[other, account], [other], []]) {
    await render(accounts);
    assert.equal(document.querySelector('output').textContent, account.uid);
  }
  await render([other], 8);
  assert.equal(document.querySelector('output'), null);
  await render([account]);
  assert.equal(document.querySelector('output'), null);
});

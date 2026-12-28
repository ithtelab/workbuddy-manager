import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {JSDOM} from 'jsdom';
import React, {act, createElement as h} from 'react';
import * as runtime from 'react/jsx-runtime';
import ts from 'typescript';

const code = ts.transpileModule(readFileSync(new URL('./AccountCreditReserveDialog.tsx', import.meta.url), 'utf8'), {
  fileName: 'AccountCreditReserveDialog.tsx',
  compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
}).outputText;
const account = {file: 'same.json', uid: 'abc', nickname: 'Test', credit_reserve: 250};
const success = (file, points) => ({ok: true, file, credit_reserve: points});

async function mount(t, respond = success) {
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

  const writes = [];
  const effects = [];
  const modules = {
    react: React, 'react/jsx-runtime': runtime, 'lucide-react': {Coins: () => null, Loader2: () => null},
    '@/lib/i18n/provider': {useT: () => (key, args) => [key, ...Object.values(args ?? {})].join(' ')},
    '@/lib/api': {
      accountApi: {setCreditReserve: async (...args) => { writes.push(args); return respond(...args); }},
      errText: e => e.message,
    },
    '@/lib/toast': {notify: {info: (...args) => effects.push(args)}},
    '@/components/ui/input': {Input: 'input'}, '@/components/ui/label': {Label: 'label'},
    '@/components/ui/button': {Button: 'button'},
    '@/components/animate-ui/radix/dialog': {
      Dialog: ({open, children}) => open ? children : null, DialogContent: ({children}) => children,
      DialogBody: 'div', DialogDescription: 'p', DialogFooter: 'footer', DialogHeader: 'header', DialogTitle: 'h2',
    },
  };
  const output = {};
  new Function('require', 'exports', code)(id => modules[id], output);
  const render = props => act(async () => {
    root.render(h(output.AccountCreditReserveDialog, {
      open: true, account, upstreamId: 4, onOpenChange: open => effects.push(open),
      onSaved: () => effects.push('saved'), ...props,
    }));
  });
  const field = () => document.querySelector('input');
  const edit = value => act(async () => {
    Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set.call(field(), value);
    field().dispatchEvent(new window.Event('input', {bubbles: true}));
  });
  const button = key => Array.from(document.querySelectorAll('button')).find(el => el.textContent === key);
  const click = key => act(async () => button(key).click());
  // jsdom 不执行 Enter 的浏览器默认动作，直接触发与回车相同的原生表单提交路径。
  const submit = () => act(async () => field().form.requestSubmit());
  await render();
  return {writes, effects, render, field, edit, button, click, submit};
}

test('reserve accepts only whole credits, requires explicit zero and supports native form submission', async t => {
  const {writes, effects, field, edit, button, submit} = await mount(t);
  assert.equal(field().value, '250');
  assert.equal(field().labels[0].textContent, 'accounts.creditReserveLabel');
  assert.equal(field().form, button('common.save').form);
  assert.equal(document.getElementById(field().getAttribute('aria-describedby')).textContent, 'accounts.creditReserveHint');
  for (const value of ['', '   ', '-1', '0.5', '1e3', '0x10', '1,000', '1000001']) {
    await edit(value);
    assert.ok(button('common.save').disabled);
    await submit();
  }
  assert.equal(field().getAttribute('aria-invalid'), 'true');
  assert.deepEqual(writes, []);
  await edit('1000000');
  assert.equal(field().getAttribute('aria-invalid'), 'false');
  await submit();
  assert.deepEqual(writes, [['same.json', 1000000, 4, 'abc']]);
  assert.deepEqual(effects, [['accounts.creditReserveSaved 1000000', 'accounts.creditReservePending'], false, 'saved']);
});

test('zero only clears on save, closing discards the draft, and an unset reserve stays quiet', async t => {
  const {writes, effects, render, field, button, click} = await mount(t);
  await click('accounts.creditReserveReset');
  assert.equal(field().value, '0');
  await click('common.cancel');
  await render({open: false});
  assert.equal(field(), null);
  await render({account: null});
  assert.equal(field(), null);
  await render();
  assert.equal(field().value, '250');
  await render({upstreamId: null, account: {...account, credit_reserve: undefined}});
  assert.equal(field().value, '0');
  assert.ok(button('accounts.creditReserveReset').disabled);
  assert.equal(document.querySelector('[role="alert"]'), null);
  assert.deepEqual(effects, [false]);
  assert.deepEqual(writes, []);
  await render({open: false});
  await render({upstreamId: null});
  await click('accounts.creditReserveReset');
  assert.deepEqual(writes, []);
  await click('common.save');
  assert.deepEqual(writes, [['same.json', 0, null, 'abc']]);
  assert.deepEqual(effects.slice(1), [['accounts.creditReserveCleared', 'accounts.creditReservePending'], false, 'saved']);
});

test('reserve failures preserve the draft and allow retry without claiming activation after reload', async t => {
  let attempt = 0;
  const {effects, field, edit, button, click} = await mount(t, (file, points) => {
    if (++attempt === 1) throw new Error('retry me');
    if (attempt === 2) return {...success(file, points), ok: false};
    if (attempt === 3) return success('other.json', points);
    if (attempt === 4) return success(file, 0);
    return {...success(file, points), reload_triggered: true};
  });
  await edit('1');
  for (let i = 0; i < 4; i++) {
    await click('common.save');
    assert.equal(document.querySelector('[role="alert"]').textContent, i ? 'accounts.creditReserveFailed' : 'retry me');
    assert.equal(field().value, '1');
    assert.ok(!button('common.save').disabled);
    assert.deepEqual(effects, []);
  }
  await click('common.save');
  assert.deepEqual(effects, [['accounts.creditReserveSaved 1', 'accounts.creditReservePending'], false, 'saved']);
});

test('late responses and drafts cannot cross groups, accounts or dialog sessions', async t => {
  const pending = Promise.withResolvers();
  const {writes, effects, render, field, edit, button} = await mount(t, () => pending.promise);
  await edit('32');
  await act(async () => {
    field().form.requestSubmit();
    field().form.requestSubmit();
  });
  assert.ok(field().disabled && button('common.save').disabled);
  assert.deepEqual(writes, [['same.json', 32, 4, 'abc']]);
  await render({upstreamId: 5, account: {...account, credit_reserve: 77}});
  assert.equal(field().value, '77');
  await edit('88');
  await act(async () => pending.resolve(success(account.file, 32)));
  assert.equal(field().value, '88');
  assert.deepEqual(effects, []);
  await render({upstreamId: 5, account: {...account, file: 'new.json', credit_reserve: 100}});
  assert.equal(field().value, '100');
});

test('a failure from a previous session does not appear after reopening the same account', async t => {
  const pending = Promise.withResolvers();
  const {render, effects, field, edit, submit} = await mount(t, () => pending.promise);
  await edit('0');
  await submit();
  await render({open: false});
  await render();
  await edit('75');
  await act(async () => pending.reject(new Error('late failure')));
  assert.equal(field().value, '75');
  assert.equal(document.querySelector('[role="alert"]'), null);
  assert.deepEqual(effects, []);
});

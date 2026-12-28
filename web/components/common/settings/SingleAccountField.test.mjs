import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {JSDOM} from 'jsdom';
import React, {act, createElement as h} from 'react';
import * as runtime from 'react/jsx-runtime';
import ts from 'typescript';

// 挂载真实的设置页、数据刷新与字段组件，仅替换服务、外层导航和无关控件。
function compile(file) {
  const code = ts.transpileModule(readFileSync(new URL('../../../' + file, import.meta.url), 'utf8'), {
    fileName: file,
    compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
  }).outputText;
  return new Function('require', 'exports', code);
}
const sources = {
  '@/lib/async-state': compile('lib/async-state.ts'),
  '@/lib/use-async-data': compile('lib/use-async-data.ts'),
  '@/lib/settings-tabs': compile('lib/settings-tabs.ts'),
  '@/lib/upstream-schedule': compile('lib/upstream-schedule.ts'),
  '@/components/common/settings/SingleAccountField': compile('components/common/settings/SingleAccountField.tsx'),
  layout: compile('app/(main)/settings/layout.tsx'),
};
const connected = {
  connected: true,
  single_account: {
    enabled: true,
    cn: {uid: '12345678', state: 'ready'},
    global: {uid: '87654321', state: 'cooling', until: '2099-12-24T18:00:00Z'},
  },
};

async function mount(t, pool = {}, admin = true, status = connected) {
  const dom = new JSDOM('<div id="root"></div>', {pretendToBeVisual: true});
  const globals = {window: dom.window, document: dom.window.document, IS_REACT_ACT_ENVIRONMENT: true};
  const previous = Object.getOwnPropertyDescriptors(globalThis);
  for (const [key, value] of Object.entries(globals)) Object.defineProperty(globalThis, key, {value, configurable: true});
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

  const api = {
    reads: 0, writes: [], events: [], status, config: {available: true, pool},
    upstream: async () => api.config,
    saveUpstream: async body => {
      api.writes.push(body);
      api.config = {available: true, pool: {...api.config.pool, ...body.pool}};
      return api.config;
    },
    modelMap: async () => ({}), users: async () => [],
  };
  const tr = key => key;
  const notify = Object.fromEntries(['ok', 'warn', 'err', 'info'].map(name => [name, text => api.events.push([name, text])]));
  const modules = {
    react: React, 'react/jsx-runtime': runtime,
    'next/navigation': {usePathname: () => '/settings/upstream'},
    '@/lib/auth-context': {useAuth: () => ({isAdmin: admin})},
    '@/lib/display-prefs': {getExpiryDailyGroup: () => false},
    '@/lib/i18n/provider': {useI18n: () => ({locale: 'zh-CN', t: tr, tp: tr})},
    '@/lib/i18n': {t: tr, tp: tr},
    '@/lib/toast': {notify},
    '@/lib/api': {
      settingsApi: api, errText: e => e.message,
      upstreamApi: {status: async () => { api.reads++; return api.status; }, models: async () => ({models: []})},
    },
    '@/components/ui/tabs': {Tabs: ({children}) => children, TabsContent: ({value, children}) => value === 'upstream' && children},
    '@/components/ui/textarea': {Textarea: 'textarea'},
    '@/components/ui/button': {Button: ({children, onClick, disabled}) => h('button', {onClick, disabled}, children)},
    '@/components/ui/switch': {Switch: ({onCheckedChange, ...props}) =>
      h('input', {...props, type: 'checkbox', onChange: event => onCheckedChange(event.target.checked)})},
  };
  const none = () => null;
  const blank = new Proxy({}, {get: () => none});
  for (const [name, build] of Object.entries(sources)) build(id => modules[id] ?? blank, modules[name] = {});
  await act(async () => root.render(h(modules.layout.default)));
  const control = () => document.querySelector('label[for]').control;
  const text = () => document.querySelector('[role="status"]')?.textContent;
  const click = elem => act(async () => elem.click());
  const button = (target, container = document) => Array.from(container.querySelectorAll('button')).find(b => b.textContent === target);
  const save = () => {
    let row = control().parentElement;
    while (row && !button('common.save', row)) row = row.parentElement;
    return click(button('common.save', row));
  };
  const advanced = async () => {
    await click(Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('settings.advanced')));
    const header = Array.from(document.querySelectorAll('div')).find(e => e.textContent === 'pool').parentElement;
    const input = header.nextElementSibling;
    const write = async value => {
      await act(async () => {
        Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set.call(input, JSON.stringify(value));
        input.dispatchEvent(new window.Event('input', {bubbles: true}));
      });
      await click(button('common.save', header));
    };
    return {input, write};
  };
  const refresh = () => act(async () => document.dispatchEvent(new window.Event('visibilitychange')));
  return {api, control, text, click, save, advanced, refresh};
}

test('default off, drafts do not poll, structured save sends only changed fields, JSON can disable', async t => {
  const {api, control, click, save, advanced, text, refresh} = await mount(t, {credit_floor: 100});
  assert.equal(control().checked, false);
  assert.equal(control().labels[0].textContent, '单账号接单');
  await click(control());
  await refresh();
  assert.equal(api.reads, 0);
  assert.equal(text(), undefined);
  await save();
  assert.deepEqual(api.writes, [{pool: {single_account: true}, expected_single_account: false}]);
  assert.equal(api.reads, 1);
  assert.match(text(), /realm.cn12345678singleAccount.ready/);
  assert.match(text(), /realm.global87654321singleAccount.cooling/);
  assert.equal(document.querySelector('time').dateTime, connected.single_account.global.until);
  const {input, write} = await advanced();
  assert.deepEqual(JSON.parse(input.value), {credit_floor: 100, single_account: true});
  for (const val of [null, 0, 'false', {}]) await write({single_account: val});
  assert.equal(api.writes.length, 1);
  assert.deepEqual(api.events.at(-1), ['err', 'singleAccount.booleanRequired']);
  await write({single_account: false});
  assert.deepEqual(api.writes[1], {pool: {single_account: false}, expected_single_account: true});
  assert.equal(control().checked, false);
  await refresh();
  assert.equal(api.reads, 1);
  assert.equal(text(), undefined);
});

test('read-only view distinguishes pending reload, old upstream, connection loss and recovery', async t => {
  const {api, control, refresh, text} = await mount(t, {single_account: true}, false, {connected: true, single_account: {enabled: false}});
  assert.equal(control().disabled, true);
  assert.equal(text(), 'singleAccount.waiting');
  for (const [payload, state] of [
    [{connected: true}, 'unsupported'],
    [{connected: true, single_account: {enabled: true, cn: {state: '__proto__'}}}, 'offline'],
    [{...connected, connected: false}, 'offline'],
  ]) {
    api.status = payload;
    await refresh();
    assert.equal(text(), 'singleAccount.' + state);
  }
  api.status = connected;
  await refresh();
  assert.match(text(), /singleAccount.ready/);
});

test('a failed config refresh keeps confirmed save, late status cannot re-enable polling', async t => {
  const {api, control, click, text, save, refresh} = await mount(t, {single_account: true});
  let finish;
  api.status = new Promise(resolve => { finish = resolve; });
  await refresh();
  api.upstream = async () => { throw Error('config not readable'); };
  await click(control());
  await save();
  await act(async () => finish(connected));
  await refresh();
  assert.equal(control().checked, false);
  assert.equal(text(), undefined);
  assert.equal(api.reads, 2);
});

test('background tabs and pending requests do not trigger duplicate reads, reauthentication replaces stale account status', async t => {
  const {api, text, refresh} = await mount(t, {single_account: true});
  Object.defineProperty(document, 'hidden', {value: true, configurable: true});
  await refresh();
  assert.equal(api.reads, 1);
  Object.defineProperty(document, 'hidden', {value: false, configurable: true});
  let finish;
  api.status = new Promise(resolve => { finish = resolve; });
  await refresh();
  await refresh();
  assert.equal(api.reads, 2);
  await act(async () => finish({
    connected: true,
    single_account: {enabled: true, cn: {uid: '87654321', state: 'reauth'}, global: {state: 'idle'}},
  }));
  assert.match(text(), /realm.cn87654321singleAccount.reauth/);
  assert.match(text(), /realm.globalsingleAccount.idle/);
  assert.doesNotMatch(text(), /12345678|singleAccount.ready/);
});

test('a stale page or unsupported write never claims success or starts status polling', async t => {
  const {api, control, click, save} = await mount(t, {single_account: 'true'});
  assert.equal(control().checked, false);
  await click(control());
  api.saveUpstream = async () => { throw Error('refresh required'); };
  await save();
  assert.deepEqual(api.events, [['err', 'refresh required']]);
  api.saveUpstream = async () => ({pool: {}});
  await save();
  assert.deepEqual(api.events.at(-1), ['err', 'singleAccount.readbackFailed']);
  assert.equal(api.reads, 0);
});

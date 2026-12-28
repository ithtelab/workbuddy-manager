import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {JSDOM} from 'jsdom';
import React, {act} from 'react';
import * as runtime from 'react/jsx-runtime';
import ts from 'typescript';

// #590 / #602：从设置页进入。只测独立组件时，删掉页面入口仍会全绿。
function load(file, modules) {
  const code = ts.transpileModule(readFileSync(new URL(file, import.meta.url), 'utf8'), {
    fileName: file,
    compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
  }).outputText;
  const out = {};
  // 与账号复核无关的图标、面板和输入控件不渲染。
  const stub = () => null;
  const empty = new Proxy({}, {get: () => stub});
  new Function('require', 'exports', code)(id => {
    if (id in modules) return modules[id];
    if (id.startsWith('@/components/') || id === 'lucide-react') return empty;
    throw new Error('Unexpected dependency: ' + id);
  }, out);
  return out;
}

async function setup(t, api, isAdmin = true) {
  const dom = new JSDOM('<div id="root"></div>', {url: 'https://example.test/settings/upstream/'});
  const before = new Map();
  for (const [key, value] of Object.entries({
    window: dom.window, document: dom.window.document, IS_REACT_ACT_ENVIRONMENT: true,
  })) {
    before.set(key, Object.getOwnPropertyDescriptor(globalThis, key));
    Object.defineProperty(globalThis, key, {value, configurable: true});
  }
  const {createRoot} = await import('react-dom/client');
  const root = createRoot(document.getElementById('root'));
  t.after(async () => {
    await act(async () => root.unmount());
    dom.window.close();
    for (const [key, old] of before) {
      if (old) Object.defineProperty(globalThis, key, old);
      else delete globalThis[key];
    }
  });
  const label = key => key;
  const errors = [];
  const modules = {
    react: React, 'react/jsx-runtime': runtime,
    'next/navigation': {usePathname: () => window.location.pathname},
    'next/link': {default: 'a'},
    '@/lib/settings-tabs': load('../../lib/settings-tabs.ts', {}),
    '@/lib/model-prompts': load('../../lib/model-prompts.ts', {}),
    '@/lib/upstream-schedule': load('../../lib/upstream-schedule.ts', {}),
    '@/lib/async-state': load('../../lib/async-state.ts', {}), '@/lib/reload-state': {},
    '@/lib/i18n': {t: label, tp: label},
    '@/lib/i18n/provider': {useI18n: () => ({t: label, tp: label}), useT: () => label},
    '@/lib/i18n/rich-text': {RichText: () => null},
    '@/lib/realm-context': {useRealm: () => ({realm: 'cn'})},
    '@/lib/auth-context': {useAuth: () => ({isAdmin, verifiedUsername: isAdmin ? 'admin' : 'viewer'})},
    '@/lib/display-prefs': {getExpiryDailyGroup: () => false},
    '@/lib/format': {fmtDateTime: String}, '@/lib/tasklog-text': {},
    '@/lib/use-heartbeat': {useHeartbeat() {}},
    '@/lib/toast': {notify: {ok() {}, err: message => errors.push(message)}},
    '@/lib/api': {
      accountRiskApi: api, errText: error => error.message,
      settingsApi: {upstream: async () => ({available: false}), modelMap: async () => ({}), users: async () => []},
      upstreamApi: {models: async () => ({models: []})},
    },
    '@/components/ui/button': {
      Button: ({children, type, disabled, onClick}) => React.createElement('button', {type, disabled, onClick}, children),
    },
    '@/components/ui/tabs': {
      Tabs: ({children, value}) => React.Children.toArray(children).filter(child => !child.props?.value || child.props.value === value),
      TabsContent: ({children}) => children,
    },
  };
  modules['@/lib/use-async-data'] = load('../../lib/use-async-data.ts', modules);
  modules['@/components/common/accounts/AccountRiskWarnings'] = load('./accounts/AccountRiskWarnings.tsx', modules);
  const Layout = load('../../app/(main)/settings/layout.tsx', modules).default;
  await act(async () => root.render(React.createElement(Layout)));
  const toggle = document.querySelector('[data-slot="risk-review-toggle"]');
  assert.ok(toggle, '设置 → 上游配置应提供保护暂停复核入口');
  const button = key => [...document.querySelectorAll('button')].find(b => b.textContent === key);
  const click = target => act(async () => target.click());
  return {toggle, button, click, errors};
}

const paused = {id: 'event-A', group: 'default', uid: 'account-A', paused: true, needs_review: true};

test('acknowledging a warning keeps manual review available, failed resume can be retried', async t => {
  const actions = [];
  let item = paused;
  let fail = true;
  const {toggle, button, click, errors} = await setup(t, {
    async list(...args) {
      actions.push(['list', ...args]);
      return {items: item ? [item] : []};
    },
    async acknowledge(id) {
      actions.push(['ack', id]);
      item = {...item, acknowledged: true};
    },
    async resume(id) {
      actions.push(['resume', id]);
      if (fail) throw new Error('offline');
      item = null;
    },
  });
  assert.deepEqual(actions, [], '默认收起时不读取预警');
  await click(toggle);
  assert.deepEqual(actions, [['list', 'cn', null, true, false]]);
  await click(button('risk.acknowledge'));
  assert.ok(!button('risk.acknowledge'));
  assert.ok(button('risk.resume'));
  await click(button('risk.resume'));
  assert.deepEqual(errors, ['offline']);
  assert.equal(button('risk.resume').disabled, false);
  fail = false;
  await click(button('risk.resume'));
  assert.ok(!button('risk.resume'));
  assert.deepEqual(actions.filter(([kind]) => kind !== 'list'), [
    ['ack', paused.id], ['resume', paused.id], ['resume', paused.id],
  ]);
});

test('viewers can see the pending review but cannot acknowledge or resume it', async t => {
  const {toggle, button, click} = await setup(t, {list: async () => ({items: [paused]})}, false);
  await click(toggle);
  assert.match(document.body.textContent, /risk\.review/);
  assert.ok(!button('risk.acknowledge'));
  assert.ok(!button('risk.resume'));
});

test('closing review stops the remaining acknowledgements and reopening reloads current warnings', async t => {
  const first = Promise.withResolvers();
  const actions = [];
  const pending = [paused, {...paused, id: 'event-B', uid: 'account-B', needs_review: false}];
  const {toggle, button, click} = await setup(t, {
    async list() {
      actions.push('list');
      return {items: [...pending]};
    },
    async acknowledge(id) {
      actions.push(id);
      await first.promise;
      pending.shift();
    },
  });
  await click(toggle);
  await click(button('risk.acknowledge'));
  assert.deepEqual(actions, ['list', paused.id]);
  await click(toggle);
  await act(async () => first.resolve());
  assert.deepEqual(actions, ['list', paused.id], '关闭后不能继续确认其他账号的告警');
  await click(toggle);
  assert.deepEqual(actions, ['list', paused.id, 'list']);
  assert.match(document.body.textContent, /account-B/);
  assert.ok(!button('risk.resume'), '定时暂停无需人工复核');
});

import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import React, {act} from 'react';
import * as runtime from 'react/jsx-runtime';
import {JSDOM} from 'jsdom';
import ts from 'typescript';

function compile(path, modules) {
  const exports = {};
  const result = ts.transpileModule(readFileSync(new URL(path, import.meta.url), 'utf8'), {
    fileName: path, reportDiagnostics: true,
    compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
  });
  assert.deepEqual(result.diagnostics, []);
  new Function('require', 'exports', result.outputText)(id => {
    assert.ok(id in modules, `unexpected module: ${id}`);
    return modules[id];
  }, exports);
  return exports;
}

const catalog = (source = 'tencent', models = [], errors = []) => ({
  source, source_label: source, via: '', cached: false, cache_age: 0, models, errors,
  summary: {total: models.length, chat: models.length, image: 0, video: 0,
    reasoning: 0, max_context: 0, series: []},
});
const model = id => ({id, name: id, series: 'Example', efforts: [], context_length: 0, max_output_tokens: 0});

// Render the production page, production request-state hook and production LoadError.
// Only presentation-only widgets and modelApi are substituted; no server or account is used.
async function setup(t) {
  const dom = new JSDOM('<div id="root"></div>', {url: 'https://panel.example/models'});
  const previous = new Map();
  for (const [key, value] of Object.entries({window: dom.window, document: dom.window.document,
    navigator: dom.window.navigator, IS_REACT_ACT_ENVIRONMENT: true})) {
    previous.set(key, Object.getOwnPropertyDescriptor(globalThis, key));
    Object.defineProperty(globalThis, key, {value, configurable: true, writable: true});
  }
  const calls = [], notices = [];
  let realm = 'cn';
  const text = key => key;
  const element = tag => function TestElement({children, ...html}) {
    delete html.variant;
    delete html.size;
    return React.createElement(tag, html, children);
  };
  const icon = () => null;
  const modules = {
    react: React, 'react/jsx-runtime': runtime,
    'next/link': {default: element('a')},
    'lucide-react': new Proxy({}, {get: () => icon}),
    '@/lib/i18n/provider': {useT: () => text},
    '@/lib/realm-context': {useRealm: () => ({realm, label: realm})},
    '@/lib/utils': {cn: (...args) => args.filter(Boolean).join(' ')},
    '@/lib/toast': {notify: Object.fromEntries(['info', 'ok', 'err', 'dismiss'].map(kind =>
      [kind, (...args) => {notices.push([kind, ...args]); return 'pending';}]))},
    '@/lib/api': {modelApi: {catalog: (realm, force) => new Promise((resolve, reject) =>
      calls.push({realm, force, resolve, reject}))}},
    '@/components/ui/button': {Button: element('button')},
    '@/components/ui/badge': {Badge: element('span')},
    '@/components/ui/input': {Input: element('input')},
    '@/components/ui/table': Object.fromEntries(Object.entries({Table: 'table', TableBody: 'tbody',
      TableCell: 'td', TableHead: 'th', TableHeader: 'thead', TableRow: 'tr'})
      .map(([name, tag]) => [name, element(tag)])),
    '@/components/common/layout/PageHeader': {PageHeader: ({title, actions}) =>
      React.createElement('header', null, title, actions)},
    '@/components/common/layout/PageSectionTabs': {PageSectionTabs: () => null},
    '@/components/common/layout/EmptyState': {EmptyState: ({title, description}) =>
      React.createElement('section', {'data-empty': true}, title, description)},
    '@/components/common/layout/StatCard': {StatCard: ({label, value}) =>
      React.createElement('div', {'data-stat': true}, label, value)},
    '@/components/common/states/SkeletonBar': {SkeletonBar: () =>
      React.createElement('div', {'data-skeleton': true})},
    '@/components/common/models/ModelPromotion': {aliasSource: m => m.id,
      ModelAlias: () => null, ModelPromotion: () => null},
  };
  modules['@/lib/async-state'] = compile('./async-state.ts', modules);
  modules['@/lib/use-async-data'] = compile('./use-async-data.ts', modules);
  modules['@/components/common/states/LoadError'] = compile('../components/common/states/LoadError.tsx', modules);
  const {default: Page} = compile('../app/(main)/models/page.tsx', modules);
  const {createRoot} = await import('react-dom/client');
  const root = createRoot(document.getElementById('root'));
  t.after(async () => {
    await act(async () => root.unmount());
    dom.window.close();
    for (const [key, descriptor] of previous) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else delete globalThis[key];
    }
  });
  const render = () => act(async () => root.render(React.createElement(Page)));
  await render();
  return {
    calls, notices,
    doc: dom.window.document,
    resolve: (value, index = calls.length - 1) => act(async () => calls[index].resolve(value)),
    reject: () => act(async () => calls.at(-1).reject(new Error('offline transport failure'))),
    click: label => act(async () => {
      const button = [...document.querySelectorAll('button')].find(b => b.textContent === label);
      assert.ok(button, `missing button: ${label}`);
      button.click();
    }),
    switchRealm: async next => {realm = next; await render();},
  };
}

test('unavailable catalog is a load failure, not an empty catalog; retry can recover to a genuine empty result', async t => {
  const s = await setup(t);
  assert.ok(s.doc.querySelector('[data-skeleton]'));
  assert.equal(s.doc.querySelector('[data-empty]'), null);
  await s.resolve(catalog('none', [], ['model service temporarily unavailable']));
  assert.ok(s.doc.querySelector('[role="alert"]'), 'HTTP 200 source:none must render a load error');
  assert.equal(s.doc.querySelector('[data-empty]'), null);
  assert.equal(s.doc.querySelector('[data-stat]'), null, 'unavailable is not a zero-model count');
  assert.match(s.doc.querySelector('details').textContent, /model service temporarily unavailable/);
  await s.click('state.retry');
  assert.deepEqual(s.calls.map(({realm, force}) => ({realm, force})), [
    {realm: 'cn', force: false}, {realm: 'cn', force: false},
  ], 'existing retry keeps its original request parameters');
  await s.resolve(catalog());
  assert.equal(s.doc.querySelector('[role="alert"]'), null);
  assert.match(s.doc.querySelector('[data-empty]').textContent, /models.noModels/);
});

test('manual refresh reports source:none as failure, preserves previous models and shows current diagnostics until recovery', async t => {
  const s = await setup(t);
  await s.resolve(catalog('tencent', [model('existing-model')]));
  await s.click('models.refetch');
  assert.match(s.doc.querySelector('table').textContent, /existing-model/);
  assert.ok(s.doc.querySelector('header button').disabled);
  await s.resolve(catalog('none', [], ['new catalog failure']));
  assert.ok(s.notices.some(n => n[0] === 'err' && n[1] === 'models.refetchFailed'), 'must not announce success');
  assert.equal(s.notices.some(n => n[0] === 'ok'), false);
  assert.match(s.doc.querySelector('table').textContent, /existing-model/);
  assert.ok(s.doc.querySelector('[role="status"]'), 'refresh failure stays visible after the toast');
  assert.match(s.doc.querySelector('details').textContent, /new catalog failure/);
  await s.click('models.refetch');
  await s.resolve(catalog('tencent', [model('recovered-model')]));
  assert.equal(s.doc.querySelector('[role="status"]'), null);
  assert.equal(s.doc.querySelector('details'), null);
  assert.match(s.doc.querySelector('table').textContent, /recovered-model/);
  assert.doesNotMatch(s.doc.body.textContent, /existing-model|new catalog failure/);
  assert.ok(s.notices.some(n => n[0] === 'ok' && n[1] === 'models.refetchDone'));
  assert.deepEqual(s.calls.map(c => c.force), [false, true, true]);
});

test('transport failures, fallback success and realm changes keep their distinct states', async t => {
  const s = await setup(t);
  await s.reject();
  assert.ok(s.doc.querySelector('[role="alert"]'));
  await s.click('state.retry');
  await s.resolve(catalog('upstream', [model('fallback-model')], ['primary unavailable']));
  assert.equal(s.doc.querySelector('[role="alert"]'), null);
  assert.match(s.doc.body.textContent, /models.fallbackNote/);
  await s.click('models.refetch');
  await s.resolve(catalog('upstream', [model('fallback-model')], ['primary unavailable']));
  assert.ok(s.notices.some(n => n[0] === 'ok'), 'usable fallback is still a successful refresh');
  await s.click('models.refetch');
  await s.reject();
  assert.ok(s.doc.querySelector('[role="status"]'));
  assert.match(s.doc.querySelector('table').textContent, /fallback-model/);
  await s.switchRealm('global');
  assert.ok(s.doc.querySelector('[data-skeleton]'));
  assert.equal(s.doc.querySelector('table'), null);
  await s.resolve(catalog('none', [], ['global catalog unavailable']));
  assert.ok(s.doc.querySelector('[role="alert"]'));
  assert.doesNotMatch(s.doc.body.textContent, /fallback-model|primary unavailable/);
});

test('a late unavailable response from the previous realm does not replace the current catalog', async t => {
  const s = await setup(t);
  await s.switchRealm('global');
  await s.resolve(catalog('tencent', [model('global-model')]), 1);
  await s.resolve(catalog('none', [], ['old realm failure']), 0);
  assert.match(s.doc.querySelector('table').textContent, /global-model/);
  assert.equal(s.doc.querySelector('[role="alert"]'), null);
  assert.equal(s.doc.querySelector('[role="status"]'), null);
  assert.doesNotMatch(s.doc.body.textContent, /old realm failure/);
});


test('failed-refresh text is available in every supported locale', () => {
  for (const locale of ['zh-CN', 'zh-TW', 'en', 'ja', 'ko']) {
    const {models} = JSON.parse(readFileSync(new URL(`./i18n/locales/${locale}.json`, import.meta.url), 'utf8'));
    assert.ok(models.refetchFailedHint?.trim(), `${locale} must explain the failed update`);
  }
});

import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {JSDOM} from 'jsdom';
import React, {act, createElement as h} from 'react';
import * as runtime from 'react/jsx-runtime';
import ts from 'typescript';

function compile(path, modules) {
  const code = ts.transpileModule(readFileSync(new URL(path, import.meta.url), 'utf8'), {
    fileName: path,
    compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
  }).outputText;
  const output = {};
  new Function('require', 'exports', code)(id => modules[id], output);
  return output;
}

async function mount(t) {
  const dom = new JSDOM('<div id="root"></div>', {pretendToBeVisual: true});
  dom.window.innerWidth = 320;
  const globals = {
    window: dom.window, IS_REACT_ACT_ENVIRONMENT: true,
    ResizeObserver: class {observe() {} unobserve() {} disconnect() {}},
  };
  for (const key of ['document', 'Element', 'HTMLElement', 'HTMLInputElement', 'MutationObserver',
    'Node', 'NodeFilter', 'CustomEvent', 'getComputedStyle', 'requestAnimationFrame', 'cancelAnimationFrame']) {
    globals[key] = dom.window[key];
  }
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
  const blank = new Proxy({}, {get: () => () => null});
  const catalog = {source: 'tencent'};
  const modules = {
    react: React, 'react/jsx-runtime': runtime, 'lucide-react': blank,
    '@radix-ui/react-popover': await import('@radix-ui/react-popover'),
    '@/lib/utils': {cn: (...args) => args.join(' ')},
    '@/lib/i18n/provider': {useT: () => (key, args) => [key, ...Object.values(args ?? {})].join(' ')},
    '@/lib/realm-context': {useRealm: () => ({realm: 'cn'})},
    '@/lib/use-async-data': {useAsyncAll: () => ({values: {catalog}, errors: {}})},
    '@/lib/format': {fmtDateTime: String},
    '@/components/ui/button': {Button: 'button'}, '@/components/ui/badge': {Badge: 'span'},
    '@/components/ui/input': {Input: 'input'},
  };
  modules['@/components/ui/popover'] = compile('../../ui/popover.tsx', modules);
  modules['@/components/ui/table'] = compile('../../ui/table.tsx', modules);
  modules['@/lib/use-now'] = compile('../../../lib/use-now.ts', modules);
  modules['@/components/common/models/ModelPromotion'] = compile('./ModelPromotion.tsx', modules);
  const {default: Page} = compile('../../../app/(main)/models/page.tsx', new Proxy(modules, {
    get: (obj, id) => obj[id] ?? blank,
  }));
  return rows => act(async () => {
    catalog.models = rows.map(row => ({series: 'Other', efforts: [], ...row}));
    root.render(h(Page));
  });
}

test('offer details open at narrow widths, expire locally and leave the actual credit order intact', async t => {
  const render = await mount(t);
  const end = Math.floor(Date.now() / 1000) + 90;
  const hint = '活动期间积分优惠。'.repeat(18);
  await render([
    {id: 'a', credits: 'x2', promotion_numeric: false, promotion_label: '限时活动',
      promotion_hint: hint, promotion_ends_at: end, alias_of: 'provider/real-model'},
    {id: 'b', credits: 'x1', promotion_numeric: true},
    {id: 'c', tags: ['badge:legacy']},
  ]);
  const rows = () => Array.from(document.querySelectorAll('tbody tr'));
  assert.match(rows()[0].textContent, /models.aliasOf provider\/real-model/);
  assert.equal(rows()[1].querySelector('button').textContent, 'models.creditOffer');
  assert.equal(rows()[2].querySelector('button'), null);
  await act(async () => rows()[0].querySelector('button').click());
  const details = document.querySelector('[role="dialog"]');
  assert.equal(details.getAttribute('aria-label'), '限时活动');
  assert.ok(details.textContent.includes(hint));
  assert.ok(details.textContent.includes('models.offerEnds ' + end));
  assert.match(details.className, /100vw-2rem/);
  assert.match(details.className, /overflow-wrap:anywhere/);
  t.mock.method(Date, 'now', () => end * 1000);
  await act(async () => document.dispatchEvent(new window.Event('visibilitychange')));
  assert.equal(document.querySelector('[role="dialog"]'), null);
  assert.equal(rows()[0].querySelector('button'), null);
  const sort = Array.from(document.querySelectorAll('button')).find(b => b.textContent === 'models.sortByRatio');
  await act(async () => sort.click());
  assert.match(rows()[0].textContent, /x1/);
  assert.match(rows()[1].textContent, /x2/);
  assert.equal(rows()[2].querySelector('[title="models.creditRatioTitle"]'), null);
});

test('malformed, stale, unconfirmed or unsafe metadata never becomes an offer, alias or link', async t => {
  const render = await mount(t);
  const entries = [
    {promotion_label: '文字未确认'}, {promotion_numeric: 'true'}, {promotion_numeric: false},
    ...[0, -1, Number.NaN, Infinity, '123', Date.now()].map(end => ({promotion_numeric: true, promotion_ends_at: end})),
    ...[{}, [], 1, ' ', '长'.repeat(181), '<a href="x">', 'sk-test', 'https://fixture.invalid', 'a\u202Eb']
      .map(value => ({promotion_label: value, promotion_hint: value, promotion_numeric: false, alias_of: value})),
    {alias_of: 'same', id: 'same'}, {alias_of: 'bad/../path'},
  ];
  await render(entries.map((item, i) => ({id: 'model-' + i, ...item})));
  assert.equal(document.querySelector('tbody button, tbody a, tbody bdi'), null);
  assert.doesNotMatch(document.querySelector('tbody').textContent, /offerDetails|aliasOf|fixture|sk-test/);
});

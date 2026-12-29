import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {JSDOM} from 'jsdom';
import React, {act, createElement as h} from 'react';
import * as runtime from 'react/jsx-runtime';
import ts from 'typescript';

const read = file => readFileSync(new URL('../../../' + file, import.meta.url), 'utf8');
function compile(file) {
  const code = ts.transpileModule(read(file), {
    fileName: file,
    compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
  }).outputText;
  return new Function('require', 'exports', code);
}
const panel = compile('components/common/settings/ProxyPanel.tsx');
const regions = {};
compile('lib/proxy-regions.ts')(() => null, regions);
const dict = JSON.parse(read('lib/i18n/locales/zh-CN.json'));
function translate(key, values = {}) {
  const [section, name] = key.split('.');
  return (dict[section]?.[name] ?? key).replace(/\{(\w+)\}/g, (_, id) => values[id] ?? '');
}
const kids = ({children}) => children;
const click = node => act(async () => node.click());
const button = key => [...document.querySelectorAll('button')].find(b => b.textContent === translate(key));
const row = name => [...document.querySelectorAll('tbody tr')].find(r => r.textContent.includes(name));
const type = (node, value) => act(async () => {
  Object.getOwnPropertyDescriptor(Object.getPrototypeOf(node), 'value').set.call(node, value);
  node.dispatchEvent(new window.Event(node.tagName === 'SELECT' ? 'change' : 'input', {bubbles: true}));
});
const route = (name, probe) => ({name, masked: 'http://proxy.example:8080', bound: 0, weight: 1, enabled: true, probe});
const jp = {ok: true, ms: 28, at: 1766000000, country: 'jp', city: 'Kyoto', org: 'Example', exit_ip: '192.0.2.40'};

// Mount the actual panel and region helpers. Replace only I/O and the surrounding design primitives.
async function mount(t, initial = [], isAdmin = true) {
  const dom = new JSDOM('<div id="root"></div>', {pretendToBeVisual: true});
  const globals = {window: dom.window, document: dom.window.document, Event: dom.window.Event, IS_REACT_ACT_ENVIRONMENT: true};
  const previous = Object.getOwnPropertyDescriptors(globalThis);
  for (const [k, value] of Object.entries(globals)) Object.defineProperty(globalThis, k, {value, configurable: true});
  const {createRoot} = await import('react-dom/client');
  const root = createRoot(document.getElementById('root'));
  t.after(async () => {
    await act(async () => root.unmount());
    dom.window.close();
    for (const k of Object.keys(globals)) {
      if (previous[k]) Object.defineProperty(globalThis, k, previous[k]);
      else delete globalThis[k];
    }
  });

  const events = [], toast = [];
  const api = {
    reads: 0, settingsReads: 0,
    list: {routes: initial, pool: {enabled: false, strategy: 'priority', strategies: ['priority'], interval_seconds: 5}},
    routes: async () => { api.reads++; return api.list; },
    settings: async () => { api.settingsReads++; return {global_proxy_enabled: true}; },
  };
  window.addEventListener('reload', e => events.push(e.type));
  const notify = Object.fromEntries(['ok', 'warn', 'err'].map(k => [k, (...args) => toast.push([k, ...args])]));
  const modules = {
    react: React, 'react/jsx-runtime': runtime,
    '@/lib/api': {proxyApi: api, errText: e => e.message},
    '@/lib/auth-context': {useAuth: () => ({isAdmin})},
    '@/lib/format': {fmtDateTime: value => 'at-' + value},
    '@/lib/proxy-regions': regions,
    '@/lib/i18n/provider': {useI18n: () => ({locale: 'zh-CN', t: translate})},
    '@/lib/reload-state': {RELOAD_SCHEDULED_EVENT: 'reload'},
    '@/lib/toast': {notify},
    '@/components/ui/input': {Input: 'input'},
    '@/components/ui/textarea': {Textarea: 'textarea'},
    '@/components/ui/button': {Button: ({children, onClick, title, disabled, 'aria-label': label}) =>
      h('button', {onClick, title, disabled, 'aria-label': label}, children)},
    '@/components/ui/switch': {Switch: ({onCheckedChange, ...props}) =>
      h('input', {...props, type: 'checkbox', onChange: e => onCheckedChange(e.target.checked)})},
    '@/components/ui/table': {Table: 'table', TableHead: 'th', TableBody: 'tbody', TableCell: 'td', TableHeader: 'thead', TableRow: 'tr'},
    '@/components/ui/select': {
      Select: ({value, onValueChange, children}) =>
        h('select', {value, onChange: e => onValueChange(e.target.value)}, children),
      SelectTrigger: () => null, SelectContent: kids, SelectItem: 'option',
    },
    '@/components/common/layout/EmptyState': {EmptyState: ({title, children}) => h('div', {}, title, children)},
    '@/components/animate-ui/radix/dialog': {
      Dialog: ({open, children}) => open ? children : null, DialogHeader: kids, DialogContent: kids,
      DialogTitle: kids, DialogDescription: kids, DialogBody: kids, DialogFooter: kids,
    },
  };
  const absent = new Proxy({}, {get: () => () => null});
  const exports = {};
  panel(id => modules[id] ?? absent, exports);
  await act(async () => root.render(h(exports.ProxyPanel)));
  return {api, events, toast};
}

test('one URL per line, named routes, duplicates and retries containing only invalid lines', async t => {
  const {api, events, toast} = await mount(t);
  const submitted = [];
  api.import = async value => {
    submitted.push(value);
    if (submitted.length === 1) return {imported: 2, skipped: 1, problems: ['第 4 行：raw-secret'], reload_scheduled: true};
    return {imported: 0, skipped: 1, problems: []};
  };
  await click(button('settings.proxyImport'));
  const input = document.querySelector('textarea');
  const submit = button('settings.proxyImportRun');
  assert.equal(submit.disabled, true);
  assert.match(input.placeholder, /^https?:\/\/.+\nsocks5h?:\/\/.+\n\w+=/);
  const batch = 'http://user:example-only@a.example:8080\n# comment\nwork=socks5://example.org:80\u2028bad\nhttp://user:example-only@a.example:8080';
  await type(input, batch);
  await click(submit);
  assert.deepEqual(submitted, [batch]);
  assert.deepEqual(events, ['reload']);
  assert.equal(input.value, 'bad');
  const notice = document.querySelector('[role=alert]').textContent;
  assert.match(notice, /导入 2.*跳过 1.*1 行未导入.*4/);
  assert.doesNotMatch(notice, /raw-secret|example-only/);
  await type(input, 'http://a.example:8080');
  await click(submit);
  assert.equal(document.querySelector('textarea'), null);
  assert.match(toast.at(-1)[1], /跳过 1/);
  assert.deepEqual(events, ['reload']);
});

test('filter by verified region or exit without resurrecting a stale failed check', async t => {
  await mount(t, [route('east', jp), route('failed', {...jp, ok: false, error: 'secret-raw'}),
    route('west', {ok: true, exit_ip: '2001:db8::1', ms: 17, at: 1766000001}), route('untested')]);
  assert.equal(regions.proxyRegion(jp), 'JP');
  assert.equal(regions.regionLabel('JP', 'en'), 'Japan (JP)');
  assert.equal(regions.regionLabel('New Zealand', 'en'), 'New Zealand');
  assert.match(row('east').textContent, /28 ms.*at-1766000000.*192\.0\.2\.40.*日本 \(JP\).*Kyoto.*Example/);
  assert.doesNotMatch(row('failed').outerHTML, /192\.0\.2\.40|secret-raw|Kyoto/);
  const filter = document.querySelectorAll('select')[1];
  const search = document.querySelector('[type=search]');
  await type(filter, 'region:JP');
  assert.equal(document.querySelectorAll('tbody tr').length, 1);
  await type(search, '2001:db8');
  assert.equal(row('east'), undefined);
  await click(button('settings.proxyClearSearch'));
  assert.equal(filter.value, 'all');
  assert.equal(search.value, '');
  await type(filter, 'unknown');
  assert.equal(document.querySelectorAll('tbody tr').length, 3);
  await type(search, '2001:db8');
  assert.equal(document.querySelectorAll('tbody tr').length, 1);
  assert.ok(row('west'));
});

test('conflicting probe refreshes the authoritative row without replacing drafts or showing stale credentials', async t => {
  const {api, toast} = await mount(t, [route('east', jp)]);
  const draft = document.querySelector('input[placeholder]:not([type=search])');
  await type(draft, 'pending');
  api.probe = async () => {
    api.list.routes = [route('east', null)];
    throw Object.assign(new Error('sensitive'), {response: {status: 409}});
  };
  await click(row('east').querySelector('button[title="测试"]'));
  assert.equal(api.reads, 2);
  assert.equal(api.settingsReads, 1);
  assert.equal(draft.value, 'pending');
  assert.doesNotMatch(row('east').textContent, /Kyoto/);
  assert.match(row('east').textContent, /未测试/);
  assert.equal(toast.at(-1)[1], translate('settings.proxyProbeChanged'));
});

test('daily exit checks require an explicit successful save and ignore a delayed older list response', async t => {
  const {api, toast} = await mount(t, [route('east', jp)]);
  const daily = document.querySelector('label[for]').control;
  const late = Promise.withResolvers();
  const save = Promise.withResolvers();
  let writes = 0;
  api.saveProbeDaily = enabled => {
    assert.equal(enabled, true);
    return ++writes === 1 ? Promise.reject(new Error('offline')) : save.promise;
  };
  assert.equal(daily.checked, false);
  await click(daily);
  assert.equal(daily.checked, false);
  assert.deepEqual(toast.at(-1), ['err', 'offline']);
  api.probe = async () => jp;
  api.routes = () => late.promise;
  await click(row('east').querySelector('button[title="测试"]'));
  await click(daily);
  assert.equal(daily.disabled, true);
  assert.equal(daily.checked, false);
  await click(daily);
  assert.equal(writes, 2);
  await act(async () => save.resolve({enabled: true}));
  assert.equal(daily.checked, true);
  await act(async () => late.resolve({...api.list, probe_daily: false}));
  assert.equal(daily.checked, true);
  assert.equal(daily.disabled, false);
});

test('non-administrators cannot read exit details or control daily checks', async t => {
  const {api} = await mount(t, [route('east', jp)], false);
  assert.equal(api.reads + api.settingsReads, 0);
  assert.equal(document.querySelectorAll('button,input').length, 0);
  assert.doesNotMatch(document.body.textContent, /Kyoto/);
});

test('late lists cannot replace the most recent result from another concurrent probe', async t => {
  const {api} = await mount(t, [route('east', jp), route('north')]);
  const late = Promise.withResolvers();
  const oldList = api.list;
  const newest = {ok: true, ms: 18, at: 1766001000, country: 'CA', exit_ip: '192.0.2.67'};
  let reads = 0;
  api.probe = async name => name === 'east' ? jp : newest;
  api.routes = () => ++reads === 1 ? late.promise : {...oldList, routes: [route('east', jp), route('north', newest)]};
  const check = name => row(name).querySelector('button[title="测试"]');
  await click(check('east'));
  assert.equal(check('east').disabled, true);
  await click(check('north'));
  assert.match(row('north').textContent, /192\.0\.2\.67/);
  await act(async () => late.resolve(oldList));
  assert.match(row('north').textContent, /192\.0\.2\.67/);
  assert.match(row('east').textContent, /192\.0\.2\.40/);
  assert.equal(check('east').disabled, false);
});

test('import keeps comment-only input editable and reveals new routes outside the prior region filter', async t => {
  const {api} = await mount(t, [route('east', jp)]);
  api.import = async value => {
    if (value.startsWith('#')) return {imported: 0, problems: ['没有可导入的内容']};
    api.list.routes = [...api.list.routes, route('newly-added')];
    return {imported: 1, problems: []};
  };
  const filter = document.querySelectorAll('select')[1];
  await type(filter, 'region:JP');
  await click(button('settings.proxyImport'));
  const input = document.querySelector('textarea');
  await type(input, '# comment');
  await click(button('settings.proxyImportRun'));
  assert.equal(filter.value, 'region:JP');
  assert.equal(input.value, '# comment');
  assert.equal(document.querySelector('[role=alert]').textContent, translate('settings.proxyImportNoRows'));
  await type(input, 'http://example.org:80');
  await click(button('settings.proxyImportRun'));
  assert.equal(filter.value, 'all');
  assert.ok(row('newly-added'));
});

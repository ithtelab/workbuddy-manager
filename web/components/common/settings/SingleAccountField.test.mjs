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
  '@/lib/i18n/rich-text': compile('lib/i18n/rich-text.tsx'),
  '@/lib/async-state': compile('lib/async-state.ts'),
  '@/lib/use-async-data': compile('lib/use-async-data.ts'),
  '@/lib/settings-tabs': compile('lib/settings-tabs.ts'),
  '@/lib/upstream-schedule': compile('lib/upstream-schedule.ts'),
  '@/lib/model-prompts': compile('lib/model-prompts.ts'),
  '@/components/settings/ModelPromptRules': compile('components/settings/ModelPromptRules.tsx'),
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

async function mount(t, pool = {}, admin = true, status = connected, config = {}) {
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
    reads: 0, writes: [], events: [], status, config: {available: true, pool, ...config},
    upstream: async () => api.config,
    saveUpstream: async body => {
      api.writes.push(body);
      if (body.prompt) {
        api.config = {...api.config, prompt: {...api.config.prompt, ...body.prompt}, prompt_revision: 'updated'};
        return api.config;
      }
      api.config = {...api.config, pool: {...api.config.pool, ...body.pool}};
      return {available: true, pool: api.config.pool};
    },
    modelMap: async () => ({}), users: async () => [],
  };
  const tr = (key, params) => key === 'activeLimit.assigned' ? `assigned ${params.used}/${params.limit}` : key;
  const notify = Object.fromEntries(['ok', 'warn', 'err', 'info'].map(name => [name, text => api.events.push([name, text])]));
  const modules = {
    react: React, 'react/jsx-runtime': runtime,
    'next/navigation': {usePathname: () => '/settings/upstream'},
    '@/lib/auth-context': {useAuth: () => ({isAdmin: admin})},
    '@/lib/display-prefs': {getExpiryDailyGroup: () => false},
    '@/lib/i18n/provider': {useI18n: () => ({locale: 'zh-CN', t: tr, tp: tr}), useT: () => tr},
    '@/lib/i18n': {t: tr, tp: tr},
    '@/lib/toast': {notify},
    '@/lib/api': {
      settingsApi: api, errText: e => e.message,
      upstreamApi: {status: async () => { api.reads++; return api.status; }, models: async () => ({models: []})},
    },
    '@/components/ui/tabs': {Tabs: ({children}) => children, TabsContent: ({value, children}) => value === 'upstream' && children},
    '@/components/ui/input': {Input: 'input'},
    '@/components/ui/textarea': {Textarea: 'textarea'},
    '@/components/ui/button': {Button: ({children, onClick, disabled, 'aria-label': label, 'aria-pressed': pressed}) =>
      h('button', {onClick, disabled, 'aria-label': label, 'aria-pressed': pressed}, children)},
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
  return {api, control, text, click, save, advanced, refresh, button};
}

const poolCard = () => document.querySelector('[data-setting="pool"]');
const limitInput = () => [...poolCard().querySelectorAll('label[for]')].find(l => l.textContent === '固定接单人数').control;
const setLimit = value => act(async () => {
  const input = limitInput();
  Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set.call(input, value);
  input.dispatchEvent(new window.Event('input', {bubbles: true}));
});
const active = (limit, cn = 0, global = 0) => ({
  connected: true,
  single_account: {enabled: false},
  active_accounts: {limit, cn, global},
});

test('fixed account limits are opt-in and show confirmed assignments only after a matching reload', async t => {
  const {api, click, save, button, text, refresh} = await mount(t, {max_in_flight: 4}, true, active(0));
  assert.equal(limitInput().value, '0');
  assert.equal(button('activeLimit.off').getAttribute('aria-pressed'), 'true');
  assert.equal(api.reads, 0);
  await click(button('activeLimit.two'));
  assert.equal(limitInput().value, '2');
  assert.equal(button('activeLimit.two').getAttribute('aria-pressed'), 'true');
  assert.match(poolCard().textContent, /activeLimit.pending/);
  await refresh();
  assert.equal(api.reads, 0);
  await save();
  assert.deepEqual(api.writes, [{pool: {active_account_limit: 2}, expected_active_account_limit: 0}]);
  assert.equal(text(), 'singleAccount.waiting');
  api.status = active(2, 1, 2);
  await refresh();
  assert.equal(text(), 'realm.cnassigned 1/2realm.globalassigned 2/2');
  await setLimit('100');
  assert.equal(text(), 'realm.cnassigned 1/2realm.globalassigned 2/2');
  api.status = active(100, 88, 0);
  await save();
  assert.deepEqual(api.writes[1], {pool: {active_account_limit: 100}, expected_active_account_limit: 2});
  assert.equal(text(), 'realm.cnassigned 88/100realm.globalassigned 0/100');
  const checks = [];
  const schedule = window.setTimeout.bind(window);
  window.setTimeout = (fn, ms) => ms === 6000 ? checks.push(fn) : schedule(fn, ms);
  await click(button('activeLimit.off'));
  await save();
  assert.deepEqual(api.writes[2], {pool: {active_account_limit: 0}, expected_active_account_limit: 100});
  assert.equal(checks.length, 1);
  await act(async () => checks.shift()());
  assert.equal(text(), 'singleAccount.waiting');
  api.status = active(0);
  await refresh();
  assert.equal(text(), undefined);
  const n = api.reads;
  await refresh();
  assert.equal(api.reads, n);
});

test('single-account mode takes priority, preserves the count, and uses one runtime reader', async t => {
  const {api, control, click, save, button, text, refresh, advanced} =
    await mount(t, {active_account_limit: 2}, true, active(2, 1, 2));
  await click(control());
  assert.ok(limitInput().disabled && button('activeLimit.two').disabled && button('activeLimit.off').disabled);
  assert.equal(limitInput().value, '2');
  api.status = {...connected, active_accounts: {limit: 2, cn: 1, global: 1}};
  await save();
  assert.deepEqual(api.writes, [{pool: {single_account: true}, expected_single_account: false}]);
  assert.match(text(), /singleAccount.ready/);
  assert.doesNotMatch(text(), /assigned/);
  const reads = api.reads;
  await refresh();
  assert.equal(api.reads, reads + 1);
  await click(control());
  assert.match(poolCard().textContent, /activeLimit.resume/);
  await save();
  assert.equal(text(), 'singleAccount.stillEnabled');
  api.status = active(2, 1, 0);
  await refresh();
  assert.match(text(), /assigned 1\/2/);
  const {write} = await advanced();
  await write({single_account: true, active_account_limit: 7});
  assert.deepEqual(api.writes.at(-1), {pool: {single_account: true, active_account_limit: 7},
    expected_single_account: false, expected_active_account_limit: 2});
  assert.equal(limitInput().value, '7');
  assert.ok(limitInput().disabled);
});

test('invalid form and advanced limits are rejected without coercion or writes', async t => {
  const {api, save, advanced} = await mount(t);
  for (const value of ['2', '', '-1', '1.5', '101', '1e2']) {
    await setLimit(value);
    if (value === '2') continue;
    assert.equal(limitInput().getAttribute('aria-invalid'), 'true', value);
    await save();
    assert.equal(api.writes.length, 0, value);
  }
  const {write} = await advanced();
  for (const value of [false, true, null, {}, [], -1, '2', 0.1, 101]) {
    await write({active_account_limit: value});
    assert.equal(api.writes.length, 0);
    assert.deepEqual(api.events.at(-1), ['err', 'activeLimit.invalid']);
  }
});

test('an unavailable or incompatible upstream never reports the configured limit as applied', async t => {
  const {api, text, refresh, button} = await mount(t, {active_account_limit: 2}, false, {connected: true});
  assert.ok(limitInput().disabled && button('activeLimit.two').disabled && button('activeLimit.off').disabled);
  assert.equal(text(), 'activeLimit.unsupported');
  for (const invalid of [active(2, '1'), active(2, 3), active(2, 1.1), active(2, 0, -1),
    {...active(2, 2, 0), connected: false}]) {
    api.status = invalid;
    await refresh();
    assert.equal(text(), 'singleAccount.offline');
  }
  api.status = active(2, 2, 0);
  await refresh();
  assert.match(text(), /assigned 2\/2/);
});

test('readback failure and concurrent account-limit changes preserve the draft until explicit revert', async t => {
  const {api, click, save, button} = await mount(t, {}, true, active(0));
  await click(button('activeLimit.two'));
  api.saveUpstream = async () => ({pool: {active_account_limit: '2'}});
  await save();
  assert.deepEqual(api.events, [['err', 'activeLimit.readbackFailed']]);
  assert.equal(api.reads, 0);
  assert.equal(limitInput().value, '2');
  api.saveUpstream = async () => {
    api.config = {available: true, pool: {active_account_limit: 4}};
    throw Object.assign(Error('changed'), {response: {status: 409}});
  };
  await save();
  assert.deepEqual(api.events.at(-1), ['err', 'activeLimit.conflict']);
  assert.equal(limitInput().value, '2');
  assert.equal(button('common.save', poolCard()).disabled, true);
  await click(button('settings.revert', poolCard()));
  assert.equal(limitInput().value, '4');
});

test('credit expiry priority is opt-in, preserves other settings and checks JSON edits', async t => {
  const {api, click, save, advanced, control} = await mount(t, {expiring_soon: '0'});
  const priority = document.querySelector('[aria-label="临期积分优先"]');
  const description = priority.parentElement.querySelector('span').textContent;
  assert.match(description, /最早到期.*到期日相同.*剩余最多.*24 小时.*过期或用完.*批量签到.*按需查账.*重启网关/);
  assert.doesNotMatch(description, /5 分钟|不额外查询/);
  for (const locale of ['zh-CN', 'zh-TW', 'en', 'ja', 'ko']) {
    const file = new URL('../../../lib/i18n/locales/' + locale + '.json', import.meta.url);
    const dict = JSON.parse(readFileSync(file, 'utf8'));
    const translated = locale === 'zh-CN' ? description : dict.phrases[description];
    assert.match(translated, /24/, locale);
    assert.match(dict.creditPriority.groupScope, /60/, locale);
  }
  assert.equal(priority.checked, false);
  await click(priority);
  const hint = () => document.getElementById(priority.getAttribute('aria-describedby'))?.textContent;
  assert.equal(hint(), 'creditPriority.noWindow');
  await click(control());
  assert.equal(hint(), 'creditPriority.fixed');
  await click(control());
  await save();
  assert.deepEqual(api.writes, [{pool: {expiring_first: true}, expected_expiring_first: false}]);
  assert.equal(api.reads, 0);
  const {write} = await advanced();
  await write({expiring_first: 'false'});
  assert.equal(api.writes.length, 1);
  assert.deepEqual(api.events.at(-1), ['err', 'creditPriority.booleanRequired']);
  await write({expiring_first: false});
  assert.deepEqual(api.writes[1], {pool: {expiring_first: false}, expected_expiring_first: true});
  assert.equal(priority.checked, false);
  assert.equal(hint(), undefined);
});

test('default off, drafts do not poll, structured save sends only changed fields, JSON can disable', async t => {
  const {api, control, click, save, advanced, text, refresh} = await mount(t, {credit_floor: 100});
  assert.equal(control().checked, false);
  assert.equal(control().labels[0].textContent, '单账号接单');
  assert.equal(document.getElementById(control().getAttribute('aria-labelledby')), control().labels[0]);
  assert.ok(document.getElementById(control().getAttribute('aria-describedby')));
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

test('disabling checks the runtime once after reload and stops when the switch is applied', async t => {
  const {api, control, click, save, text, refresh} = await mount(t, {single_account: true});
  const checks = [];
  const schedule = window.setTimeout.bind(window);
  window.setTimeout = (fn, ms) => ms === 6000 ? checks.push(fn) : schedule(fn, ms);
  await click(control());
  await save();
  assert.equal(control().checked, false);
  assert.equal(checks.length, 1);
  assert.equal(text(), undefined);
  await act(async () => checks.shift()());
  assert.equal(text(), 'singleAccount.stillEnabled');
  api.status = {connected: true, single_account: {enabled: false}};
  await refresh();
  assert.equal(text(), undefined);
  const reads = api.reads;
  await refresh();
  assert.equal(api.reads, reads);
});

test('protected slots show explicit reasons and only future recovery times, with short IDs', async t => {
  const future = '2099-12-24T18:00:00Z';
  const status = {connected: true, single_account: {
    enabled: true,
    cn: {uid: '12345678private', state: 'unavailable', reason: 'restricted', until: future},
    global: {state: 'paused', until: future},
  }};
  const {api, text, refresh} = await mount(t, {single_account: true}, false, status);
  assert.match(text(), /12345678singleAccount.restricted/);
  assert.doesNotMatch(text(), /private/);
  assert.equal(document.querySelectorAll('time').length, 1);
  api.status = {connected: true, single_account: {
    enabled: true,
    global: {state: 'paused', until: '2021-01-01'},
    cn: {state: 'unavailable', reason: 'empty'},
  }};
  await refresh();
  assert.match(text(), /singleAccount.empty/);
  assert.equal(document.querySelector('time'), null);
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

// 两组设置共用同一个页面，同时编辑时必须保留另一组的草稿与原始版本。
const original = {
  prompt_revision: 'initial',
  prompt: {mode: 'passthrough', models: {example: {mode: 'append', text: 'original'}}},
};
const promptCard = () => document.querySelector('[data-setting="prompt"]');
const ruleText = () => promptCard().querySelector('textarea');
const editText = (input, text) => act(async () => {
  Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set.call(input, text);
  input.dispatchEvent(new window.Event('input', {bubbles: true}));
});

test('saving either editor preserves other drafts, even when readback omits prompts and refresh fails', async t => {
  const {api, control, click, save, button} = await mount(t, {}, true, connected, original);
  api.upstream = async () => { throw Error('offline'); };
  await editText(ruleText(), 'local draft');
  await click(control());
  await save();
  assert.equal(ruleText().value, 'local draft');
  assert.equal(control().checked, true);
  await click(control());
  await click(button('common.save', promptCard()));
  assert.deepEqual(api.writes[1], {
    prompt: {models: {example: {mode: 'append', text: 'local draft'}}},
    expected_prompt_revision: 'initial',
  });
  assert.equal(button('settings.revert', promptCard()), undefined);
  assert.equal(ruleText().value, 'local draft');
  assert.equal(control().checked, false);
  await save();
  assert.deepEqual(api.writes[2], {pool: {single_account: false}, expected_single_account: true});
  assert.equal(ruleText().value, 'local draft');
  await editText(ruleText(), 'next draft');
  await click(button('common.save', promptCard()));
  assert.equal(api.writes[3].expected_prompt_revision, 'updated');
});

test('adding a rule focuses the new ID and deleting the last rule explicitly clears the map', async t => {
  const {api, click, button} = await mount(t, {}, true, connected, original);
  await click(button('modelPrompts.add', promptCard()));
  const rows = promptCard().querySelectorAll('fieldset');
  assert.equal(rows.length, 2);
  assert.equal(document.activeElement, rows[1].querySelector('input'));
  await click(rows[1].querySelector('button[aria-label="modelPrompts.remove"]'));
  assert.equal(button('settings.revert', promptCard()), undefined);
  await click(rows[0].querySelector('button[aria-label="modelPrompts.remove"]'));
  await click(button('common.save', promptCard()));
  assert.deepEqual(api.writes, [{prompt: {models: {}}, expected_prompt_revision: 'initial'}]);
  assert.equal(ruleText(), null);
});

test('409 preserves the draft until explicit revert, then shows new rules', async t => {
  const {api, click, button} = await mount(t, {}, true, connected, original);
  await editText(ruleText(), 'unsaved');
  api.saveUpstream = async body => {
    api.writes.push(body);
    api.config = {...original, prompt_revision: 'other', prompt: {models: {example: {mode: 'append', text: 'new'}}}};
    throw Object.assign(Error('changed'), {response: {status: 409}});
  };
  await click(button('common.save', promptCard()));
  assert.equal(api.writes[0].expected_prompt_revision, 'initial');
  assert.equal(ruleText().value, 'unsaved');
  assert.equal(button('common.save', promptCard()).disabled, true);
  assert.deepEqual(api.events.at(-1), ['err', 'modelPrompts.conflict']);
  await click(button('settings.revert', promptCard()));
  assert.equal(ruleText().value, 'new');
});

test('advanced prompt JSON edits only global fields and honors the original revision', async t => {
  const {api, click, button, advanced, control, save} = await mount(t, {}, true, connected, original);
  await advanced();
  const prompt = document.querySelector('textarea[aria-label="prompt"]');
  const submit = () => click(button('common.save', prompt.parentElement));
  assert.deepEqual(JSON.parse(prompt.value), {mode: 'passthrough'});
  await editText(prompt, '{"models":{}}');
  await submit();
  assert.equal(api.writes.length, 0);
  assert.deepEqual(api.events.at(-1), ['err', 'modelPrompts.globalOnly']);
  await editText(prompt, '{"mode":"custom","file":"rules.txt"}');
  await click(control());
  await save();
  assert.equal(JSON.parse(prompt.value).file, 'rules.txt');
  await submit();
  assert.deepEqual(api.writes[1], {prompt: {mode: 'custom', file: 'rules.txt'}, expected_prompt_revision: 'initial'});
  assert.equal(ruleText().value, 'original');
  assert.equal(api.config.prompt.models.example.text, 'original');
});

test('mismatched prompt readback retains the draft without reporting success', async t => {
  const {api, click, button} = await mount(t, {}, true, connected, original);
  api.saveUpstream = async () => ({prompt: {models: {}}, prompt_revision: 'unexpected'});
  await editText(ruleText(), 'unsaved');
  await click(button('common.save', promptCard()));
  assert.equal(ruleText().value, 'unsaved');
  assert.deepEqual(api.events, [['err', 'modelPrompts.readbackFailed']]);
});

test('invalid prompts disable only the affected section', async t => {
  const {api, click, control, button, save} = await mount(t, {}, true, connected,
    {...original, prompt: {models: {broken: null}}});
  assert.equal(button('common.save', promptCard()).disabled, true);
  assert.equal(ruleText(), null);
  await click(control());
  await save();
  assert.deepEqual(api.writes, [{pool: {single_account: true}, expected_single_account: false}]);
});

test('viewers are never given an editor or prompt text in the advanced pane', async t => {
  const {advanced} = await mount(t, {}, false, connected, original);
  assert.equal(ruleText(), null);
  await advanced();
  const json = document.querySelector('textarea[aria-label="prompt"]');
  assert.ok(json.disabled);
  assert.doesNotMatch(json.value, /models|original/);
});

test('one status check after saving reports a failed prompt reload', async t => {
  const {api, click, button} = await mount(t, {}, true, {connected: true, prompt_reload: true, prompt_reload_error: true}, original);
  const delayed = [];
  const setTimeout = window.setTimeout.bind(window);
  window.setTimeout = (fn, ms) => ms === 6000 ? delayed.push(fn) : setTimeout(fn, ms);
  await editText(ruleText(), 'content');
  await click(button('common.save', promptCard()));
  assert.equal(api.reads, 0);
  assert.equal(delayed.length, 1);
  await act(async () => delayed.shift()());
  assert.equal(api.reads, 1);
  assert.match(promptCard().textContent, /modelPrompts.reloadFailed/);
  assert.equal(delayed.length, 0);
});

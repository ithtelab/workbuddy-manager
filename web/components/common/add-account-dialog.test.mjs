import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import React, {act} from 'react';
import {createRoot} from 'react-dom/client';
import * as runtime from 'react/jsx-runtime';
import {JSDOM} from 'jsdom';
import ts from 'typescript';
import {groupAccountProxies} from '../../lib/account-proxy-groups.ts';
import {regionLabel} from '../../lib/proxy-regions.ts';

// 挂载真实弹窗逻辑，只有外部接口、时钟和展示控件替换为可控对象。
// 每一个请求都独立结算，重现先后顺序反转，不靠 sleep 碰运气。
function compile(fileName) {
  const source = readFileSync(new URL('./accounts/' + fileName, import.meta.url), 'utf8');
  return ts.transpileModule(source, {
    fileName,
    compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
  }).outputText;
}
const code = compile('AddAccountDialog.tsx');
const optionsCode = compile('AccountProxyOptions.tsx');

async function mount(t) {
  const dom = new JSDOM('<div id="root"></div>', {pretendToBeVisual: true});
  const previous = new Map();
  for (const [key, value] of Object.entries({
    window: dom.window, document: dom.window.document, Event: dom.window.Event,
    IS_REACT_ACT_ENVIRONMENT: true,
  })) {
    previous.set(key, Object.getOwnPropertyDescriptor(globalThis, key));
    Object.defineProperty(globalThis, key, {value, configurable: true, writable: true});
  }
  const root = createRoot(document.getElementById('root'));
  t.after(async () => {
    await act(async () => root.unmount());
    dom.window.close();
    for (const [key, descriptor] of previous) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else delete globalThis[key];
    }
  });

  const intervals = new Map(), timers = new Map();
  let id = 0;
  window.setInterval = fn => { intervals.set(++id, fn); return id; };
  window.clearInterval = key => intervals.delete(key);
  window.setTimeout = (fn, ms) => { timers.set(++id, {fn, ms}); return id; };
  window.clearTimeout = key => timers.delete(key);
  const starts = [], polls = [], events = [], routes = [];
  const defer = queue => (...args) => new Promise((resolve, reject) => queue.push({args, resolve, reject}));
  let realm = 'cn';
  const box = ({children}) => children;
  const empty = () => null;
  const modules = {
    react: React, 'react/jsx-runtime': runtime,
    '@/lib/api': {
      accountApi: {start: defer(starts), poll: defer(polls), proxies: defer(routes)},
      errText: e => e.message,
    },
    '@/lib/toast': {notify: {ok: () => events.push('toast')}},
    '@/lib/i18n/provider': {
      useT: () => (key, params) => params?.want ? key + ':' + params.want : key,
      useI18n: () => ({locale: 'en', t: key => key}),
    },
    '@/lib/account-proxy-groups': {groupAccountProxies},
    '@/lib/proxy-regions': {regionLabel},
    './AccountProxyOptions': {},
    '@/lib/realm-context': {useRealm: () => ({realm, label: realm})},
    '@/components/animate-ui/radix/dialog': {
      Dialog: ({open, children}) => open ? children : null,
      DialogContent: box, DialogHeader: box, DialogTitle: box, DialogDescription: box,
    },
    '@/components/ui/button': {Button: 'button'},
    '@/components/ui/copy-button': {CopyButton: empty, ShareButton: empty},
    '@/components/ui/select': {
      Select: ({value, disabled, onValueChange, children}) => React.createElement('select', {
        value, disabled, onChange: event => onValueChange(event.target.value),
      }, children),
      SelectContent: box, SelectTrigger: empty, SelectLabel: empty,
      SelectGroup: ({children}) => React.createElement('optgroup', {
        label: children[0].props.children,
      }, children[1]),
      SelectItem: ({textValue, children, ...props}) => React.createElement('option', props, textValue ?? children),
    },
    'lucide-react': {Loader2: empty, AlertTriangle: empty, ExternalLink: empty, CheckCircle2: empty},
    'qrcode.react': {QRCodeSVG: empty},
  };
  const out = {};
  new Function('require', 'exports', optionsCode)(name => modules[name], modules['./AccountProxyOptions']);
  new Function('require', 'exports', code)(name => modules[name], out);
  window.addEventListener('workbuddy-manager:accounts-changed', () => events.push('changed'));
  const render = ({version = 'cn', mark = 'current', ...props} = {}) => act(async () => {
    realm = version;
    root.render(React.createElement(React.StrictMode, null, React.createElement(out.AddAccountDialog, {
      open: true,
      onSuccess: () => events.push(mark),
      onOpenChange: open => events.push([mark, open]),
      ...props,
    })));
  });
  const ready = () => act(async () => routes.at(-1).resolve({routes: ['proxy-A'], default: ''}));
  const issue = (index, state) => act(async () => starts[index].resolve({state, authUrl: 'https://example.test/' + state}));
  const wake = () => act(async () => window.dispatchEvent(new Event('focus')));
  return {render, ready, issue, wake, routes, starts, polls, intervals, timers, events};
}

test('a late start or poll cannot replace the selected group, unlock another poll or close the next dialog', async t => {
  const {render, ready, issue, wake, starts, polls, intervals, timers, events} = await mount(t);
  await render({upstreamId: 1});
  await ready();
  await render({upstreamId: 2});
  assert.equal(starts.length, 2);
  await issue(1, 'second');
  await issue(0, 'first');
  assert.equal(document.querySelector('a').href, 'https://example.test/second');
  assert.equal(intervals.size, 1);
  await wake();
  assert.deepEqual(polls[0].args, ['second', 'cn', undefined, 2]);

  await render({upstreamId: 3, version: 'global'});
  await issue(2, 'third');
  await wake();
  await act(async () => polls[0].resolve({status: 'success'}));
  assert.deepEqual(events, []);
  assert.equal(timers.size, 0);
  assert.equal(intervals.size, 1);
  await wake();
  assert.equal(polls.length, 2, 'an old finally must not unlock an in-flight replacement');
  assert.deepEqual(polls[1].args, ['third', 'global', undefined, 3]);
  await render({open: false});
  assert.equal(intervals.size, 0);
  await wake();
  assert.equal(polls.length, 2);
  await render({upstreamId: 3, version: 'global'});
  await ready();
  await issue(3, 'reopened');
  await act(async () => polls[1].resolve({status: 'success'}));
  assert.deepEqual(events, []);
  assert.equal(timers.size, 0);
  assert.equal(intervals.size, 1);
  await wake();
  assert.deepEqual(polls[2].args, ['reopened', 'global', undefined, 3]);
});

test('a changed account or group stops polling without issuing a second authorization', async t => {
  const {render, ready, issue, wake, starts, polls, intervals} = await mount(t);
  await render({upstreamId: 7});
  await ready();
  await issue(0, 'login');
  await wake();
  const conflict = Object.assign(new Error('group changed'), {response: {status: 409}});
  await act(async () => polls[0].reject(conflict));
  assert.match(document.body.textContent, /group changed/);
  assert.equal(intervals.size, 0);
  await wake();
  assert.equal(polls.length, 1);
  assert.equal(starts.length, 1);
});

test('closing cancels the success timer and reopening never exposes a previous link', async t => {
  const {render, ready, issue, wake, starts, polls, timers, events} = await mount(t);
  await render();
  await ready();
  await issue(0, 'first');
  await wake();
  await render({mark: 'fresh'});
  assert.equal(starts.length, 1, 'new parent callback identities must not issue another code');
  await act(async () => polls[0].resolve({status: 'success'}));
  assert.deepEqual(events, ['toast', 'changed', 'fresh']);
  const close = [...timers.values()][0];
  assert.equal(close.ms, 1600);
  await render({open: false});
  assert.equal(timers.size, 0);
  await render();
  assert.equal(document.querySelector('a'), null);
  await ready();
  await issue(1, 'second');
  await act(async () => close.fn());
  assert.deepEqual(events, ['toast', 'changed', 'fresh']);
  await wake();
  await act(async () => polls[1].resolve({status: 'success', updated: true}));
  assert.equal(timers.size, 0, 'a reused session needs a manual retry');
  assert.equal(document.querySelector('a'), null);
  await act(async () => [...document.querySelectorAll('button')].find(el => el.textContent === 'addAccount.retry').click());
  assert.equal(starts.length, 3);
  await render({open: false});
  await render();
  await ready();
  await issue(3, 'fourth');
  await act(async () => starts[2].reject(new Error('old error')));
  assert.equal(document.querySelector('a').href, 'https://example.test/fourth');
  assert.doesNotMatch(document.body.textContent, /old error/);
});

test('exit groups preserve the selected route and do not change the account registration region', async t => {
  const {render, routes, starts} = await mount(t);
  await render({version: 'global'});
  await act(async () => routes[0].resolve({
    routes: ['jp-a', 'unknown', 'jp-b'], default: '', regions: {'jp-a': 'JP', 'jp-b': 'jp'},
  }));
  const [proxy, registration] = document.querySelectorAll('select');
  assert.equal(proxy.value, 'default');
  const groups = [...proxy.querySelectorAll('optgroup')];
  assert.equal(groups.length, 2);
  assert.match(groups[0].label, /Japan \(JP\)/);
  assert.equal(groups[1].label, 'settings.proxyRegionUnknown');
  assert.deepEqual([...groups[0].children].map(x => x.value), ['route:jp-a', 'route:jp-b']);
  await act(async () => {
    registration.value = 'HK';
    registration.dispatchEvent(new Event('change', {bubbles: true}));
  });
  await act(async () => {
    proxy.value = 'route:jp-b';
    proxy.dispatchEvent(new Event('change', {bubbles: true}));
  });
  assert.deepEqual(starts.at(-1).args, ['global', undefined, 'HK', 'jp-b', undefined]);
});

test('region, proxy and uid identify a request, nickname and callback changes do not', async t => {
  const {render, ready, issue, wake, starts, polls, routes, events, timers} = await mount(t);
  await render({version: 'global'});
  assert.equal(routes.length, 1, 'StrictMode should not duplicate the route lookup');
  await ready();
  const choose = (index, value) => act(async () => {
    const select = document.querySelectorAll('select')[index];
    select.value = value;
    select.dispatchEvent(new Event('change', {bubbles: true}));
  });
  await choose(1, 'HK');
  await choose(0, 'route:proxy-A');
  assert.deepEqual(starts[2].args, ['global', undefined, 'HK', 'proxy-A', undefined]);
  const target = {realm: 'cn', uid: 'alice', nickname: 'Alice', proxy: 'account-route'};
  await render({version: 'global', target});
  assert.deepEqual(starts[3].args, ['cn', undefined, undefined, 'account-route', 'alice']);
  assert.equal(document.querySelector('select'), null, 'the original route is read-only');
  assert.match(document.body.textContent, /account-route/);
  await issue(3, 'cn');
  await issue(1, 'stale-region');
  await issue(2, 'stale-proxy');
  await wake();
  await render({target: {...target, nickname: 'Renamed'}});
  assert.equal(starts.length, 4);
  assert.deepEqual(polls[0].args, ['cn', 'cn', undefined, undefined]);
  await act(async () => polls[0].resolve({status: 'account_mismatch'}));
  assert.match(document.body.textContent, /addAccount.accountMismatch:Renamed/);
  await render({target: {...target, uid: 'bob'}});
  await issue(4, 'new-user');
  await wake();
  await act(async () => polls[1].resolve({status: 'success', updated: true}));
  await act(async () => [...timers.values()][0].fn());
  assert.deepEqual(events, ['toast', 'changed', 'current', ['current', false]]);
});

test('a previous route lookup and failed poll cannot affect the next attempt', async t => {
  const {render, ready, issue, wake, routes, starts, polls, intervals} = await mount(t);
  await render();
  await render({open: false});
  await render();
  await act(async () => routes[0].resolve({default: 'stale', routes: ['stale']}));
  assert.equal(starts.length, 0);
  await ready();
  await issue(0, 'first');
  await wake();
  await render({open: false});
  await render();
  await act(async () => routes.at(-1).reject(new Error('offline')));
  assert.deepEqual(starts[1].args, ['cn', undefined, undefined, undefined, undefined],
    'omit the route on lookup failure to preserve the configured server default');
  assert.equal(document.querySelector('select'), null);
  await issue(1, 'second');
  await act(async () => polls[0].reject(new Error('old failure')));
  for (let n = 1; n <= 3; n++) {
    await wake();
    await act(async () => polls[n].reject(new Error('new failure')));
    assert.equal(intervals.size, n < 3 ? 1 : 0);
  }
  assert.match(document.body.textContent, /new failure/);
  assert.doesNotMatch(document.body.textContent, /old failure/);
  await wake();
  assert.equal(polls.length, 4, 'a terminal state removes all wake listeners');
});

test('refreshing a successful relogin queue does not silently authorize the next account', async t => {
  const {render, routes, issue, wake, starts, polls, timers} = await mount(t);
  const first = {uid: 'alice', realm: 'global', nickname: 'Alice'};
  const next = {uid: 'bob', realm: 'cn', nickname: 'Bob'};
  await render({target: first, upstreamId: 1});
  assert.equal(routes.length, 0);
  await issue(0, 'first');
  await wake();
  await act(async () => polls[0].resolve({status: 'success', updated: true}));
  await render({target: null, upstreamId: 1});
  await render({target: next, upstreamId: 1});
  assert.equal(starts.length, 1);
  assert.equal(timers.size, 1);
  assert.match(document.body.textContent, /Alice/);
  await render({target: next, upstreamId: 2});
  assert.equal(timers.size, 0, 'switching pools cancels the previous success timer');
  assert.deepEqual(starts[1].args, ['cn', 2, undefined, '', 'bob']);
  await issue(1, 'second');
  await wake();
  await act(async () => polls[1].resolve({status: 'success', updated: true, revive: {ok: false}}));
  await render({target: null, upstreamId: 2});
  assert.match(document.body.textContent, /addAccount.reviveStillDisabled/);
  assert.equal(starts.length, 2);
  await render({open: false, upstreamId: 2});
  await render({target: first, upstreamId: 2});
  assert.equal(routes.length, 0);
  assert.deepEqual(starts[2].args, ['global', 2, undefined, '', 'alice']);
});

const clickButton = label => act(async () => {
  const button = [...document.querySelectorAll('button')].find(el => el.textContent === label);
  assert.ok(button, 'missing button ' + label);
  button.click();
  button.click();
});
const failed = (status, message, headers) => Object.assign(new Error(message), {response: {status, headers}});

test('a login throttle stops all automatic reads and unlocks only the original authorization', async t => {
  const {render, ready, starts, issue, wake, polls, intervals, timers} = await mount(t);
  await render();
  await ready();
  await issue(0, 'kept');
  await wake();
  await act(async () => polls[0].reject(failed(429, 'wait', {'retry-after': '47'})));
  assert.equal(intervals.size, 0);
  assert.match(document.body.textContent, /risk.retryAt/);
  await wake();
  await clickButton('addAccount.retryPoll');
  assert.equal(polls.length, 1);
  const resume = [...timers.values()].find(item => item.ms === 47000);
  assert.ok(resume);
  await act(async () => resume.fn());
  await wake();
  assert.equal(polls.length, 1, 'the end of a wait must not send a request');
  await clickButton('addAccount.retryPoll');
  assert.equal(polls.length, 2);
  assert.deepEqual(polls[1].args, polls[0].args);
  assert.equal(starts.length, 1);
  await act(async () => polls[1].reject(failed(409, 'denied')));
  assert.doesNotMatch(document.body.textContent, /retryPoll|risk.retryAt/);
  assert.match(document.body.textContent, /denied/);
  await wake();
  assert.equal(polls.length, 2);
});

test('a throttled start disables issuing a new code and cancels its timer on close', async t => {
  const {render, ready, starts, timers} = await mount(t);
  await render();
  await ready();
  await act(async () => starts[0].reject(failed(429, 'later', {get: k => k === 'Retry-After' ? '11' : null})));
  await clickButton('addAccount.retry');
  assert.equal(starts.length, 1);
  assert.deepEqual([...timers.values()].map(t => t.ms), [11000]);
  await render({open: false});
  assert.equal(timers.size, 0);
});

test('a save failure keeps the original authorization and route, with one manual retry per click', async t => {
  const {render, routes, starts, issue, wake, polls, intervals, events} = await mount(t);
  const target = {realm: 'global', uid: 'alice', proxy: 'bound-route', file: 'first.json'};
  await render({target, upstreamId: 3});
  assert.deepEqual(starts.map(s => s.args), [['global', 3, undefined, 'bound-route', 'alice']]);
  assert.equal(routes.length, 0);
  await act(async () => {
    const region = document.querySelector('select');
    region.value = 'HK';
    region.dispatchEvent(new Event('change', {bubbles: true}));
  });
  await issue(1, 'approved');
  await wake();
  await act(async () => polls[0].reject(failed(500, 'write failed', {'x-workbuddy-login': 'save-pending'})));
  assert.equal(intervals.size, 0);
  assert.equal(document.querySelector('a'), null);
  assert.equal(document.querySelector('select').disabled, true);
  assert.match(document.querySelector('[role="alert"]').textContent, /write failed/);
  await wake();
  assert.equal(polls.length, 1);
  await render({target: {...target, nickname: 'Renamed'}, upstreamId: 3, mark: 'updated'});
  await clickButton('addAccount.retrySave');
  await wake();
  assert.equal(polls.length, 2);
  assert.deepEqual(polls[1].args, ['approved', 'global', 'HK', 3]);
  assert.equal(starts.length, 2);
  assert.deepEqual(events, []);
  await act(async () => polls[1].reject(failed(503, 'unavailable')));
  assert.equal(intervals.size, 0);
  await clickButton('addAccount.retrySave');
  await act(async () => polls[2].resolve({status: 'success', updated: true}));
  assert.deepEqual(polls[2].args, polls[1].args);
  assert.deepEqual(events, ['toast', 'changed', 'updated']);
  assert.equal(starts.length, 2);
  assert.equal(document.querySelector('a'), null);
});

test('after a network interruption check the original code and resume polling only if still waiting', async t => {
  const {render, ready, starts, issue, wake, polls, intervals} = await mount(t);
  await render();
  await ready();
  await issue(0, 'original');
  for (let n = 0; n < 3; n++) {
    await wake();
    await act(async () => polls[n].reject(new Error('offline')));
  }
  assert.equal(intervals.size, 0);
  await clickButton('addAccount.retryPoll');
  assert.deepEqual(polls[3].args, polls[0].args);
  await act(async () => polls[3].resolve({status: 'waiting'}));
  assert.equal(intervals.size, 1);
  assert.equal(document.querySelector('a').href, 'https://example.test/original');
  await wake();
  assert.equal(polls.length, 5);
  assert.equal(starts.length, 1);
  await act(async () => polls[4].resolve({status: 'expired'}));
  assert.equal(document.querySelector('a'), null);
  await clickButton('addAccount.retry');
  assert.equal(starts.length, 2);
});

test('a save conflict or expired state requires fresh authorization and discards the old code', async t => {
  const {render, starts, issue, wake, polls, intervals} = await mount(t);
  await render({target: {uid: 'a', realm: 'cn'}});
  for (const [index, outcome] of ['invalid', 'expired', 'conflict'].entries()) {
    await issue(index, 'state-' + index);
    await wake();
    await act(async () => polls.at(-1).reject(failed(500, 'save', {'X-WorkBuddy-Login': 'save-pending'})));
    await clickButton('addAccount.retrySave');
    await act(async () => outcome === 'conflict'
      ? polls.at(-1).reject(failed(409, 'changed')) : polls.at(-1).resolve({status: outcome}));
    assert.equal(document.querySelector('a'), null);
    assert.equal(intervals.size, 0);
    assert.doesNotMatch(document.body.textContent, /retrySave|retryPoll/);
    await clickButton('addAccount.retry');
    assert.equal(starts.length, index + 2);
  }
});

test('changing pools while retrying a save cannot reuse the old authorization, account route or region', async t => {
  const {render, issue, wake, polls, starts, events} = await mount(t);
  const target = {uid: 'same', realm: 'global', proxy: 'first'};
  await render({upstreamId: 1, target});
  await act(async () => {
    const region = document.querySelector('select');
    region.value = 'HK';
    region.dispatchEvent(new Event('change', {bubbles: true}));
  });
  await issue(1, 'first');
  await wake();
  await act(async () => polls[0].reject(failed(500, 'save', {'x-workbuddy-login': 'save-pending'})));
  await clickButton('addAccount.retrySave');
  await render({upstreamId: 2, target: {...target, proxy: ''}});
  assert.deepEqual(starts[2].args, ['global', 2, undefined, '', 'same']);
  await issue(2, 'second');
  await act(async () => polls[1].resolve({status: 'success'}));
  assert.deepEqual(events, []);
  assert.equal(document.querySelector('a').href, 'https://example.test/second');
});

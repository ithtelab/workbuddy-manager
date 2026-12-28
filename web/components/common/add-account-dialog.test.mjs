import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import React, {act} from 'react';
import {createRoot} from 'react-dom/client';
import * as runtime from 'react/jsx-runtime';
import {JSDOM} from 'jsdom';
import ts from 'typescript';

// 挂载真实弹窗逻辑，只有外部接口、时钟和展示控件替换为可控对象。
// 每一个请求都独立结算，重现先后顺序反转，不靠 sleep 碰运气。
const source = readFileSync(new URL('./accounts/AddAccountDialog.tsx', import.meta.url), 'utf8');
const code = ts.transpileModule(source, {
  fileName: 'AddAccountDialog.tsx',
  compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
}).outputText;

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
    '@/lib/i18n/provider': {useT: () => (key, params) => params?.want ? key + ':' + params.want : key},
    '@/lib/realm-context': {useRealm: () => ({realm, label: realm})},
    '@/components/animate-ui/radix/dialog': {
      Dialog: ({open, children}) => open ? children : null,
      DialogContent: box, DialogHeader: box, DialogTitle: box, DialogDescription: box,
    },
    '@/components/ui/button': {Button: 'button'},
    '@/components/ui/copy-button': {CopyButton: empty, ShareButton: empty},
    '@/components/ui/select': {
      Select: ({value, onValueChange, children}) => React.createElement('select', {
        value, onChange: event => onValueChange(event.target.value),
      }, children),
      SelectContent: box, SelectItem: 'option', SelectTrigger: empty,
    },
    'lucide-react': {Loader2: empty, AlertTriangle: empty, ExternalLink: empty, CheckCircle2: empty},
    'qrcode.react': {QRCodeSVG: empty},
  };
  const out = {};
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
  const target = {realm: 'cn', uid: 'alice', nickname: 'Alice'};
  await render({version: 'global', target});
  assert.deepEqual(starts[3].args, ['cn', undefined, undefined, 'proxy-A', 'alice']);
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
  assert.deepEqual(starts[1].args, ['cn', undefined, undefined, '', undefined]);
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
  const {render, ready, issue, wake, starts, polls, timers} = await mount(t);
  const first = {uid: 'alice', realm: 'global', nickname: 'Alice'};
  const next = {uid: 'bob', realm: 'cn', nickname: 'Bob'};
  await render({target: first, upstreamId: 1});
  await ready();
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
  await ready();
  assert.deepEqual(starts[2].args, ['global', 2, undefined, '', 'alice']);
});

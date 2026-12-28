import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {JSDOM} from 'jsdom';
import React, {act, createElement as h} from 'react';
import * as runtime from 'react/jsx-runtime';
import ts from 'typescript';
import * as accountStatus from '../../../lib/account-status.ts';
import * as accountList from '../../../lib/account-list.ts';
import * as expiry from '../../../lib/dashboard-credits.ts';
import * as display from '../../../lib/display-prefs.ts';
import * as desktop from '../../../lib/desktop-switch.ts';
import * as flow from '../../../lib/credits-flow-chart.ts';

// 挂载两张真实页面。保留状态合并、独立的刷新请求、分组汇总和单账号状态组件。
function compile(path) {
  const file = new URL('../../../' + path, import.meta.url);
  const code = ts.transpileModule(readFileSync(file, 'utf8'), {
    fileName: path,
    compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
  }).outputText;
  return new Function('require', 'exports', code);
}
const sources = {
  '@/lib/async-state': compile('lib/async-state.ts'),
  '@/lib/use-async-data': compile('lib/use-async-data.ts'),
  '@/lib/format': compile('lib/format.ts'),
  '@/components/common/settings/SingleAccountField': compile('components/common/settings/SingleAccountField.tsx'),
  accounts: compile('app/(main)/accounts/page.tsx'),
  dashboard: compile('app/(main)/dashboard/page.tsx'),
};
const account = {
  file: 'a.json', uid: 'account-A', nickname: 'Alpha', realm: 'cn',
  expires_at: 2000000000, remain_seconds: 864000, is_expired: false, credits: 22,
};
const status = {
  connected: true,
  accounts: [{uid: account.uid, disabled: false}],
  single_account: {enabled: true, cn: {uid: '12345678hidden', state: 'ready'}, global: {state: 'paused'}},
};
const credit = value => ({
  credits: {[account.uid]: value}, meta: {[account.uid]: {cached: false, expiries: []}},
  total: 1, succeeded: value == null ? 0 : 1, failed: value == null ? ['failure'] : [],
});

async function mount(t, page, services) {
  const dom = new JSDOM('<div id="root"></div>', {url: 'https://panel.test/', pretendToBeVisual: true});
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

  let heartbeat;
  const tr = key => key;
  const none = () => null;
  const box = ({children}) => children;
  const blank = new Proxy({}, {get: () => none});
  const modules = {
    react: React, 'react/jsx-runtime': runtime, 'next/link': {default: box}, 'lucide-react': blank,
    '@/lib/i18n/provider': {useI18n: () => ({locale: 'en', t: tr, tp: tr}), useT: () => tr},
    '@/lib/i18n': {t: tr, intlLocale: () => 'en'},
    '@/lib/use-heartbeat': {useHeartbeat: fn => { heartbeat = fn; }},
    '@/lib/auth-context': {useAuth: () => ({isAdmin: true})},
    '@/lib/realm-context': {useRealm: () => ({realm: 'cn', label: 'CN'})},
    '@/lib/account-status': accountStatus, '@/lib/account-list': accountList, '@/lib/display-prefs': display,
    '@/lib/dashboard-credits': expiry, '@/lib/desktop-switch': desktop, '@/lib/credits-flow-chart': flow,
    '@/lib/toast': {notify: blank}, '@/lib/utils': {cn: (...args) => args.filter(Boolean).join(' ')},
    '@/lib/api': {
      accountApi: {
        list: services.list, refreshCredits: services.credits, order: async () => ({order: []}),
        checkin: services.checkin, refresh: services.refresh, setDisabled: services.setDisabled,
        desktopStatus: async () => ({ok: false}), adminApiStatus: async () => ({enabled: true}),
        proxies: async () => ({routes: []}),
      },
      errText: e => e.message, upstreamApi: {status: services.status},
      upstreamsApi: {list: async () => ({items: services.groups ?? []})},
      statsApi: {summary: async () => ({}), daily: async () => [], creditsFlow: async () => ({})},
    },
    '@/components/common/accounts/AddAccountDialog': {
      AddAccountDialog: ({open, target, onSuccess}) => open
        ? h('button', {id: 'login', onClick: () => onSuccess(target.uid)}, target?.uid) : null,
    },
    '@/components/common/layout/StatCard': {StatCard: ({label, value}) => h('div', {'data-stat': label}, value)},
    '@/components/common/states/LoadError': {LoadError: ({message}) => h('p', null, message)},
    '@/components/ui/button': {Button: ({children, title, disabled, onClick}) => h('button', {title, disabled, onClick}, children)},
    '@/components/ui/badge': {Badge: 'span'},
    '@/components/ui/table': {
      Table: 'table', TableHeader: 'thead', TableBody: 'tbody', TableRow: 'tr', TableCell: 'td', TableHead: 'th',
    },
    '@/components/ui/tooltip': {Tooltip: box, TooltipTrigger: box, TooltipContent: none},
  };
  for (const [name, build] of Object.entries(sources)) build(id => modules[id] ?? blank, modules[name] = {});
  await act(async () => root.render(h(React.StrictMode, null, h(modules[page].default))));
  return () => act(async () => heartbeat());
}

test('single refresh is serialized, removes stale live credits and rechecks authentication', async t => {
  const calls = [];
  let finish, lost = false;
  const fresh = {...account};
  const heartbeat = await mount(t, 'accounts', {
    list: async () => ({accounts: [{...fresh}]}),
    status: async () => {
      if (lost) throw Error('offline');
      return status;
    },
    credits: async (...args) => {
      calls.push(args);
      if (!args[0]) return credit(444);
      return new Promise(resolve => { finish = resolve; });
    },
  });
  const row = () => document.querySelector('tbody tr[data-uid="account-A"]');
  const button = () => row().querySelector('[title="accounts.refreshOneCredits"]');
  assert.equal(calls.length, 1, 'StrictMode must not duplicate the initial credit check');
  assert.match(row().textContent, /444accounts.live/);
  assert.match(document.body.textContent, /12345678singleAccount.ready/);
  assert.doesNotMatch(document.body.textContent, /hidden|singleAccount.paused/);
  await act(async () => { button().click(); button().click(); });
  assert.equal(button().disabled, true);
  assert.deepEqual(calls.slice(1), [[true, null, account.file]]);
  await act(async () => finish(credit(null)));
  assert.match(row().textContent, /22accounts.snapshot/);
  assert.doesNotMatch(row().textContent, /444|accounts.live/);
  await act(async () => button().click());
  fresh.needs_relogin = true;
  await act(async () => finish(credit(null)));
  assert.match(row().textContent, /accounts.badgeNeedsRelogin/);
  assert.match(row().textContent, /accounts.sessionInvalid/);
  assert.doesNotMatch(row().textContent, /22accounts.snapshot/);
  assert.equal(calls.length, 3);
  Object.assign(fresh, {needs_relogin: false, disabled: true, disabled_reason: '401 token revoked'});
  lost = true;
  await heartbeat();
  assert.match(row().textContent, /accounts.badgeRevoked/);
  assert.doesNotMatch(document.body.textContent, /singleAccount.ready|accounts.badgeOnline/);
  lost = false;
  await heartbeat();
  assert.match(row().textContent, /accounts.badgeOnline/);
});

const restrictedCredit = () => ({
  ...credit(null),
  meta: {[account.uid]: {cached: false, auth_status: 'account_restricted'}},
});

test('a restricted credit check hides the old snapshot and relogin advice until a successful recheck', async t => {
  let result = restrictedCredit();
  const fresh = {...account, needs_relogin: true};
  await mount(t, 'accounts', {
    list: async () => ({accounts: [{...fresh}]}),
    status: async () => status,
    credits: async () => result,
  });
  const row = () => document.querySelector('tbody tr[data-uid="account-A"]');
  assert.match(row().textContent, /accounts.badgeCreditRestricted/);
  assert.doesNotMatch(row().textContent, /22accounts.snapshot|badgeNeedsRelogin|badgeBanned|sessionInvalid/);
  assert.match(document.body.textContent, /accounts.creditRestrictedTitle/);
  const refresh = () => act(async () => row().querySelector('[title="accounts.refreshOneCredits"]').click());
  Object.assign(fresh, {needs_relogin: false, auth_status: 'account_restricted'});
  result = credit(null);
  await refresh();
  assert.match(row().textContent, /accounts.badgeCreditRestricted/);
  assert.doesNotMatch(row().textContent, /22accounts.snapshot/);
  result = credit(77);
  fresh.auth_status = null;
  await refresh();
  assert.match(row().textContent, /77accounts.live/);
  assert.match(row().textContent, /accounts.badgeOnline/);
  assert.doesNotMatch(row().textContent, /badgeCreditRestricted/);
});

test('dashboard keeps a restricted credit signal with a null balance scoped to its own group', async t => {
  await mount(t, 'dashboard', {
    groups: [1, 2].map(id => ({id, name: 'group-' + id, auth_dir: '/group-' + id})),
    list: async id => ({accounts: [{...account, needs_relogin: id === 1}]}),
    status: async () => status,
    credits: async (_, id) => id === 1 ? restrictedCredit() : credit(777),
  });
  assert.match(document.body.textContent, /accounts.badgeCreditRestricted/);
  assert.doesNotMatch(document.body.textContent, /accounts.badgeNeedsRelogin/);
  assert.match(document.querySelector('[data-stat="dashboard.availableCredits"]').textContent, /^777/);
});

test('a policy block can be manually paused but not cleared by login, and restoring a session is distinct from enabling', async t => {
  const calls = [];
  const row = () => document.querySelector('tbody tr[data-uid="account-A"]');
  const action = name => row().querySelector('button[title="' + name + '"]');
  const entry = {uid: account.uid, disabled: true, disabled_reason: 'account restricted by upstream (policy restriction)'};
  const heartbeat = await mount(t, 'accounts', {
    list: async () => ({accounts: [account]}),
    status: async () => ({...status, accounts: [{...entry}]}),
    credits: async () => credit(444),
    setDisabled: async (...args) => {
      calls.push(args);
      entry.manual_disabled = true;
      return {ok: true};
    },
  });
  assert.match(row().textContent, /accounts.badgeRestricted/);
  await act(async () => row().querySelector('input[type=checkbox]').click());
  assert.match(document.body.textContent, /accounts.batchEnableBlocked/);
  await act(async () => action('accounts.manualStopTitle').click());
  assert.deepEqual(calls, [[account.file, true, null]]);
  assert.equal(action('logs.hintRestricted').disabled, true);
  assert.equal(action('accounts.reloginQueueRelogin'), null);
  assert.equal(action('accounts.enableTitle'), null);
  entry.disabled_reason = '401 token revoked';
  await heartbeat();
  assert.equal(action('logs.hintRevoked').disabled, true);
  await act(async () => action('accounts.reloginQueueRelogin').click());
  assert.equal(document.getElementById('login').textContent, account.uid);
  entry.disabled = false;
  await act(async () => document.getElementById('login').click());
  assert.match(row().textContent, /accounts.badgeManualDisabled/);
  assert.match(row().textContent, /22accounts.snapshot/);
  assert.equal(action('accounts.enableTitle').disabled, false);
  assert.equal(calls.length, 1, 'a successful login must not re-enable a manually paused account');
});

test('a removed local file keeps the server restriction or revoked-session reason outside the live pool', async t => {
  let auth_status = 'account_restricted';
  const heartbeat = await mount(t, 'accounts', {
    list: async () => ({accounts: [{...account, disabled_by_panel: true, disabled: true, in_pool: false, auth_status}]}),
    status: async () => ({connected: true, accounts: []}),
    credits: async () => credit(null),
  });
  const row = () => document.querySelector('tbody tr[data-uid="account-A"]');
  const button = key => row().querySelector('button[title="' + key + '"]');
  assert.match(row().textContent, /accounts.badgeDisabledByPanel/);
  assert.equal(button('logs.hintRestricted').disabled, true);
  assert.equal(button('accounts.reloginQueueRelogin'), null);
  assert.match(document.body.textContent, /logs.hintRestricted/);
  auth_status = 'token_revoked';
  await heartbeat();
  assert.equal(button('logs.hintRevoked').disabled, true);
  assert.equal(button('accounts.reloginQueueRelogin').disabled, false);
  assert.match(document.body.textContent, /logs.hintRevoked/);
});

test('changing groups shows the local runtime, rejects a late balance and detects a pending setting', async t => {
  let pending, enabled = true;
  const groups = [
    {id: null, is_default: true, name: 'Default', auth_dir: '/main'},
    {id: 3, name: 'Focus', auth_dir: '/focus', enabled: true, local_group_pool: true, local_single_account: true},
  ];
  const heartbeat = await mount(t, 'accounts', {
    groups, list: async id => ({accounts: [account], local_group_pool: id === 3}),
    status: async id => id === 3 ? {...status, single_account: {
      enabled, cn: {uid: 'local123', state: 'cooling'}, global: {state: 'idle'},
    }} : status,
    credits: async (_, id) => id === 3 ? credit(333) : new Promise(resolve => { pending = resolve; }),
  });
  const focus = [...document.querySelectorAll('button')].find(button => button.textContent === 'Focus');
  await act(async () => focus.click());
  await act(async () => pending(credit(999)));
  assert.match(document.body.textContent, /local123singleAccount.cooling/);
  assert.match(document.body.textContent, /333accounts.live/);
  assert.doesNotMatch(document.body.textContent, /12345678|999accounts.live/);
  enabled = false;
  await heartbeat();
  assert.match(document.body.textContent, /singleAccount.waiting/);
  assert.doesNotMatch(document.body.textContent, /local123/);
});

test('empty check-in results and a credentials change drop old balances, even with a pending refresh', async t => {
  let finish, reward = null;
  await mount(t, 'accounts', {
    list: async () => ({accounts: [account]}),
    status: async () => status,
    credits: async force => force
      ? new Promise(resolve => { finish = resolve; })
      : {...credit(444), meta: {[account.uid]: {cached: true, expiries: []}}},
    checkin: async () => ({ok: true, credits: reward, expiries: []}),
    refresh: async () => ({ok: true}),
  });
  const row = () => document.querySelector('tbody tr[data-uid="account-A"]');
  const click = name => act(async () => row().querySelector('[title="accounts.' + name + '"]').click());
  assert.match(row().textContent, /444accounts.cache/);
  await click('checkin');
  assert.match(row().textContent, /22accounts.snapshot/);
  assert.doesNotMatch(row().textContent, /444|accounts.live/);
  reward = 0;
  await click('checkin');
  assert.match(row().textContent, /0accounts.live/);
  await click('refreshOneCredits');
  await click('refreshToken');
  await act(async () => finish(credit(999)));
  assert.match(row().textContent, /22accounts.snapshot/);
  assert.doesNotMatch(row().textContent, /999|accounts.live/);
});

test('dashboard reports a failed account query even when the group responds with HTTP success', async t => {
  await mount(t, 'dashboard', {
    groups: [{id: null, name: 'main', is_default: true, auth_dir: '/auths'}],
    list: async () => ({accounts: [account]}), status: async () => status,
    credits: async () => credit(null),
  });
  assert.match(document.body.textContent, /state.partialFailed/);
  assert.match(document.querySelector('[data-stat="dashboard.availableCredits"]').textContent, /^22/);
});

test('dashboard uses one group’s status and balance for the same account, without extra slot requests', async t => {
  const reads = [];
  await mount(t, 'dashboard', {
    groups: [1, 2].map(id => ({id, name: 'group-' + id, auth_dir: 'group-' + id})),
    list: async id => ({accounts: [{...account, nickname: 'group-' + id}]}),
    credits: async (_, id) => credit(id === 1 ? 444 : 999),
    status: async id => {
      reads.push(id);
      return id === 1 ? status : {
        connected: true,
        accounts: [{uid: account.uid, disabled: true, disabled_reason: '401 token revoked'}],
        single_account: {enabled: true, cn: {state: 'reauth'}, global: {state: 'busy'}},
      };
    },
  });
  assert.deepEqual(reads, [1, 2]);
  const stat = name => document.querySelector('[data-stat="dashboard.' + name + '"]').textContent;
  assert.equal(stat('valid'), '1');
  assert.match(stat('availableCredits'), /^444/);
  assert.doesNotMatch(stat('availableCredits'), /999/);
  assert.match(document.body.textContent, /accounts.badgeRevoked/);
  assert.match(document.body.textContent, /singleAccount.reauth/);
  assert.doesNotMatch(document.body.textContent, /singleAccount.busy|hidden/);
});

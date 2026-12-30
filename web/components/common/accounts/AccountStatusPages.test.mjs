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
  '@/lib/checkin-notice': compile('lib/checkin-notice.ts'),
  '@/lib/async-state': compile('lib/async-state.ts'),
  '@/lib/use-async-data': compile('lib/use-async-data.ts'),
  '@/lib/format': compile('lib/format.ts'),
  '@/lib/use-now': compile('lib/use-now.ts'),
  '@/lib/probe-batches': compile('lib/probe-batches.ts'),
  '@/components/common/states/LoadError': compile('components/common/states/LoadError.tsx'),
  '@/components/common/accounts/CreditCountdown': compile('components/common/accounts/CreditCountdown.tsx'),
  '@/components/common/accounts/CreditBalanceDetails': compile('components/common/accounts/CreditBalanceDetails.tsx'),
  '@/components/common/accounts/ModelProbeDialog': compile('components/common/accounts/ModelProbeDialog.tsx'),
  '@/components/common/settings/SingleAccountField': compile('components/common/settings/SingleAccountField.tsx'),
  '@/components/common/accounts/CheckinStatusButton': compile('components/common/accounts/CheckinStatusButton.tsx'),
  '@/components/common/accounts/OfficialUsageButton': compile('components/common/accounts/OfficialUsageButton.tsx'),
  '@/components/common/accounts/AccountCreditFlowDialog': compile('components/common/accounts/AccountCreditFlowDialog.tsx'),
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
  const globals = {window: dom.window, document: dom.window.document, Event: dom.window.Event, IS_REACT_ACT_ENVIRONMENT: true};
  const previous = Object.getOwnPropertyDescriptors(globalThis);
  for (const [key, value] of Object.entries(globals)) Object.defineProperty(globalThis, key, {value, configurable: true});
  if (services.dailyGroup) display.setExpiryDailyGroup(true);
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
  const tr = (key, params) => key === 'officialUsage.partial' ? key + ' ' + params.count :
    key === 'activeLimit.assigned' ? `assigned ${params.used}/${params.limit}` :
    key === 'credit.expiryTipTitle' ? `${key} ${params.total}` :
    key === 'dashboard.creditsExpiryDaily' ? `${key} ${params.amount}` : key;
  const none = () => null;
  const box = ({children}) => children;
  const blank = new Proxy({}, {get: () => none});
  const popover = React.createContext(null);
  const modules = {
    react: React, 'react/jsx-runtime': runtime, 'next/link': {default: box}, 'lucide-react': blank,
    '@/lib/i18n/provider': {useI18n: () => ({locale: 'en', t: tr, tp: tr}), useT: () => tr},
    '@/lib/i18n': {t: tr, intlLocale: () => 'en'},
    '@/lib/use-heartbeat': {useHeartbeat: fn => { heartbeat = fn; }},
    '@/lib/auth-context': {useAuth: () => ({isAdmin: services.isAdmin ?? true})},
    '@/lib/realm-context': {useRealm: () => ({realm: services.realm ?? 'cn', label: 'CN'})},
    '@/lib/account-status': accountStatus, '@/lib/account-list': accountList, '@/lib/display-prefs': display,
    '@/lib/dashboard-credits': expiry, '@/lib/desktop-switch': desktop, '@/lib/credits-flow-chart': flow,
    '@/lib/toast': {notify: services.toast ?? blank}, '@/lib/utils': {cn: (...args) => args.filter(Boolean).join(' ')},
    '@/lib/api': {
      accountApi: {
        list: services.list, refreshCredits: services.credits, order: async () => ({order: []}),
        checkin: services.checkin, checkinAll: services.checkinAll, checkinStatus: services.checkinStatus,
        officialUsage: services.officialUsage, probeModels: services.probeModels,
        creditFlow: services.creditFlow,
        refresh: services.refresh, setDisabled: services.setDisabled,
        desktopStatus: async () => ({ok: false}), adminApiStatus: async () => ({enabled: true}),
        proxies: async () => ({routes: []}),
      },
      errText: e => e.message, upstreamApi: {status: services.status},
      modelApi: {catalog: async () => ({models: [{id: 'model-A'}]})},
      upstreamsApi: {list: async () => ({items: services.groups ?? []})},
      statsApi: {summary: async () => ({}), daily: async () => [], creditsFlow: async () => ({})},
    },
    '@/components/common/accounts/AddAccountDialog': {
      AddAccountDialog: ({open, target, onSuccess}) => open
        ? h('button', {id: 'login', 'data-route': target?.proxy, onClick: () => onSuccess(target.uid)}, target?.uid) : null,
    },
    '@/components/common/layout/PageHeader': {PageHeader: ({actions}) => services.showActions ? actions : null},
    '@/components/animate-ui/radix/dialog': {
      Dialog: box, DialogContent: 'section', DialogHeader: box, DialogFooter: box, DialogTitle: box, DialogDescription: box,
    },
    '@/components/common/layout/StatCard': {StatCard: ({label, value, hint}) =>
      h('div', {'data-stat': label, 'data-hint': hint}, value)},
    '@/components/ui/button': {Button: ({children, title, disabled, onClick, 'aria-label': label}) =>
      h('button', {title, disabled, onClick, 'aria-label': label}, children)},
    '@/components/ui/popover': {
      Popover: ({children, ...value}) => h(popover.Provider, {value}, children),
      PopoverTrigger: ({children}) => {
        const {open, onOpenChange} = React.useContext(popover);
        return React.cloneElement(children, {onClick: () => onOpenChange(!open)});
      },
      PopoverContent: ({children}) => React.useContext(popover).open ? h('aside', null, children) : null,
    },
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

const checkinServices = {
  list: async () => ({accounts: [{...account, checkin_today: 1770000000}]}),
  credits: async () => credit(22), status: async () => status,
};

test('status failure with live credits reports a safe cause and retries only the two status reads', async t => {
  let snapshot = status;
  let reads = 0, polls = 0, bills = 0;
  const heartbeat = await mount(t, 'accounts', {
    isAdmin: false,
    list: async () => { reads++; return {accounts: [account]}; },
    status: async () => { polls++; return snapshot; },
    credits: async () => { bills++; return credit(3746.89); },
  });
  const row = () => document.querySelector('tbody tr[data-uid="account-A"]');
  assert.match(row().textContent, /accounts.badgeOnline/);
  snapshot = {connected: false, status_error: 'unauthorized', error: 'private-message'};
  await heartbeat();
  assert.match(row().textContent, /accounts.badgeUnknown/);
  assert.match(row().textContent, /3,746\.89accounts.live/);
  assert.doesNotMatch(document.body.textContent, /private-message|accounts.badgeOnline|accounts.badgeNotLoaded/);
  const warning = [...document.querySelectorAll('[role="status"]')]
    .find(e => e.textContent.includes('accounts.upstreamUnauthorized'));
  assert.ok(warning);
  const previous = [reads, polls, bills];
  snapshot = status;
  await act(async () => warning.querySelector('button').click());
  assert.deepEqual([reads, polls, bills], [previous[0] + 1, previous[1] + 1, previous[2]]);
  assert.match(row().textContent, /accounts.badgeOnline/);
  assert.doesNotMatch(document.body.textContent, /accounts.upstreamUnauthorized|accounts.badgeUnknown/);
});

test('session mismatch, missing status, explicit empty pool and a recovered account stay distinct', async t => {
  let snapshot = {connected: true, accounts: [{uid: account.uid, refresh_succeeded_at: 90}]};
  const heartbeat = await mount(t, 'accounts', {
    list: async () => ({accounts: [{...account, refresh_succeeded_at: 100}]}),
    status: async () => snapshot, credits: async () => credit(22),
  });
  const row = () => document.querySelector('tbody tr[data-uid="account-A"]');
  assert.match(document.body.textContent, /accounts.upstreamSessionMismatch/);
  assert.ok(row().querySelector('[title="accounts.upstreamSessionMismatch"]'));
  for (const [result, reason] of [
    [{connected: true}, 'upstreamIncomplete'],
    [{connected: true, accounts: [null]}, 'upstreamIncomplete'],
    [{connected: false, error: 'private-message'}, 'upstreamStatusFailed'],
  ]) {
    snapshot = result;
    await heartbeat();
    assert.ok(document.body.textContent.includes('accounts.' + reason));
    assert.match(row().textContent, /accounts.badgeUnknown/);
    assert.doesNotMatch(document.body.textContent, /private-message|accounts.upstreamSessionMismatch/);
  }
  snapshot = {connected: true, accounts: []};
  await heartbeat();
  assert.match(row().textContent, /accounts.badgeNotLoaded/);
  assert.doesNotMatch(document.body.textContent, /accounts.upstreamIncomplete|accounts.upstreamStatusFailed/);
  snapshot = status;
  await heartbeat();
  assert.match(row().textContent, /accounts.badgeOnline/);
});

test('dashboard does not expose remote status errors or count disconnected balances as available', async t => {
  await mount(t, 'dashboard', {
    groups: [{id: null, is_default: true, name: 'Default', auth_dir: '/main'}],
    list: async () => ({accounts: [account]}),
    status: async () => ({connected: false, status_error: 'timeout', error: 'private-message', accounts: status.accounts}),
    credits: async () => credit(42),
  });
  assert.match(document.body.textContent, /accounts.upstreamTimeout/);
  assert.doesNotMatch(document.body.textContent, /private-message|accounts.badgeOnline/);
  assert.match(document.querySelector('[data-stat="dashboard.availableCredits"]').textContent, /^0/);
});
const statusButton = () => document.querySelector('tbody [title="checkinStatus.query"]');
const inspect = () => act(async () => statusButton().click());
const statusText = () => document.querySelector('aside [role="status"]')?.textContent;
const recheck = () => act(async () => [...document.querySelectorAll('aside button')]
  .find(button => button.textContent === 'common.refresh').click());

const usageButton = () => document.querySelector('tbody [title="officialUsage.query"]');
const openUsage = () => act(async () => usageButton().click());
const closeUsage = () => act(async () => document.querySelector('aside [aria-label="common.close"]').click());
const usagePeriod = key => [...document.querySelectorAll('aside [aria-label="officialUsage.period"] button')]
  .find(button => button.textContent === 'officialUsage.' + key);
const selectUsagePeriod = key => act(async () => usagePeriod(key).click());
const usage = {
  ok: true, code: 0, day: '2026-12-28', total: 17, sampled: 17, credits: 0.00000001, complete: true, cached: false,
};

const flowRevision = 'abcdef12345678abcdef9012';
const withFlow = {
  ...checkinServices,
  list: async () => ({accounts: [{...account, account_revision: flowRevision}]}),
};

const detailButton = () => document.querySelector('tbody [aria-label="accounts.creditDetails.open"]');
test('a timed hold keeps the credit details and cooldown actions after the gateway timer was reset', async t => {
  const timed = {...status.accounts[0], healthy: false, manual_disabled: true, cooling: false,
    manual_reason: '手动冷却（到期 2099-12-31T23:59:59+00:00）：示例'};
  await mount(t, 'accounts', {
    ...withFlow, status: async () => ({...status, accounts: [timed]}),
    credits: async () => ({credits: {[account.uid]: 70.01}, meta: {[account.uid]: {
      account_revision: flowRevision, cached: false, credit_checked_at: 1800000000,
      credit_breakdown: {general: 70.01, frozen: 0},
    }}}),
  });
  const row = document.querySelector('tbody tr[data-uid="account-A"]');
  assert.match(row.textContent, /accounts.badgeCooling/);
  assert.ok(row.querySelector('[title="accounts.adjustCooling"]'));
  assert.equal(row.querySelector('[title="accounts.enableTitle"]'), null);
  await act(async () => detailButton().click());
  assert.match(row.textContent, /creditDetails.general70\.01/);
});
const detailText = () => document.querySelector('tbody aside')?.textContent;
const verified = {
  credit_checked_at: 1800000000,
  credit_breakdown: {general: 1000.00000001, frozen: 3, plan_base: 900, benefit: 0,
    plan_bonus: 100.00000001, model_exclusive: 200},
};

test('balance details preserve exact amounts and leave missing sources absent without another request', async t => {
  let calls = 0;
  let revision = flowRevision;
  const heartbeat = await mount(t, 'accounts', {
    ...withFlow,
    list: async () => ({accounts: [{...account, account_revision: revision}]}),
    credits: async () => {
      calls++;
      return {credits: {[account.uid]: 1200.00000001}, meta: {[account.uid]: {
        cached: true, cache_age: 18, account_revision: flowRevision, ...verified,
        expiries: [{at: 1, amount: 17}, {at: 2100000000, amount: 200}],
      }}};
    },
  });
  assert.equal(detailText(), undefined);
  await act(async () => detailButton().click());
  assert.match(detailText(), /balance1,200\.00000001.*general1,000\.00000001.*frozen3/);
  assert.match(detailText(), /plan_base900.*plan_bonus100\.00000001.*benefit0.*model_exclusive200.*exclusiveHint/);
  assert.match(detailText(), /creditDetails.next.*creditDetails.checked/);
  assert.doesNotMatch(detailText(), /addon|unconfirmed/);
  assert.equal(document.querySelectorAll('tbody aside [style*="width"]').length, 3);
  await act(async () => document.querySelector('tbody aside [aria-label="common.close"]').click());
  assert.equal(detailText(), undefined);
  await act(async () => detailButton().click());
  revision = 'changed';
  await heartbeat();
  assert.equal(detailText(), undefined);
  assert.equal(detailButton(), null);
  assert.equal(calls, 1);
});

test('a verified zero and a missing breakdown stay distinct, with no made-up credits', async t => {
  await mount(t, 'accounts', {...withFlow, credits: async () => ({
    credits: {[account.uid]: 0}, meta: {[account.uid]: {
      cached: false, account_revision: flowRevision, credit_checked_at: verified.credit_checked_at,
    }},
  })});
  await act(async () => detailButton().click());
  assert.match(detailText(), /balance0.*unconfirmed.*checked/);
  assert.doesNotMatch(detailText(), /general|frozen|plan_base|next/);
});

test('a matching account cache is historical when the current refresh fails', async t => {
  await mount(t, 'accounts', {...withFlow,
    list: async () => ({accounts: [{...account, ...verified, credits: 1200.00000001, account_revision: flowRevision}]}),
    credits: async () => credit(null),
  });
  await act(async () => detailButton().click());
  assert.match(detailText(), /previous1,200\.00000001.*general1,000\.00000001/);
  assert.doesNotMatch(document.querySelector('tbody').textContent, /accounts.live|accounts.snapshot/);
});

test('a failed refresh preserves only this session’s last confirmed amount and time', async t => {
  let calls = 0;
  const row = () => document.querySelector('tbody tr[data-uid="account-A"]');
  const refresh = () => act(async () => row().querySelector('[title="accounts.refreshOneCredits"]').click());
  await mount(t, 'accounts', {...withFlow, credits: async () => {
    calls++;
    return {credits: {[account.uid]: calls === 1 ? 70.01 : null}, meta: {[account.uid]: {
      account_revision: calls === 3 ? 'replacement' : flowRevision, cached: false,
      ...(calls === 1 ? {credit_checked_at: 1800000000, credit_breakdown: {general: 70.01}}
        : {credit_query_failed: true}),
    }}, failed: calls === 1 ? [] : ['unavailable']};
  }});
  assert.match(row().textContent, /70\.01accounts.live/);
  await refresh();
  assert.match(row().textContent, /70\.01accounts.creditDetails.previous/);
  await act(async () => detailButton().click());
  assert.match(detailText(), /creditDetails.previous70\.01.*general70\.01.*frozenaccounts.creditDetails.notProvided/);
  assert.doesNotMatch(row().textContent, /accounts.live|expiryTip/);
  await refresh();
  assert.equal(detailButton(), null);
  assert.doesNotMatch(row().textContent, /70\.01|creditDetails.previous/);
  assert.equal(calls, 3);
});
const flowData = {
  day: '2027-01-01', today: '2027-01-01', page: 1, page_size: 30, total: 3,
  income: 20, expense: 0.00000001, net: 19.99999999, ambiguous: true, missing_credit: 1,
  items: [
    {ts: 3, time: '23:59:59', kind: 'expense', credits: 0.00000001, model: 'model-alpha'},
    {ts: 2, time: '12:45:56', kind: 'expense', credits: null, model: null},
    {ts: 1, time: '03:45:11', kind: 'income', credits: 20, model: null},
  ],
};
const flowButton = () => document.querySelector('tbody [title="creditFlow.title"]');
const openFlow = () => act(async () => flowButton().click());
const flowAction = name => document.querySelector(`section button[aria-label="${name}"]`);
const flowText = () => document.querySelector('section:has([aria-label="creditFlow.date"])')?.textContent;

test('daily credit activity uses an encoded local GET with revision, optional date, page and group', async () => {
  const calls = [], client = {interceptors: {response: {use() {}}}, get: async (url, {signal}) => {
    calls.push([url, signal]); return {data: flowData};
  }};
  const modules = {axios: {default: {create: () => client}}, './base-path': {BASE_PATH: ''}, './i18n': {}};
  const api = {};
  compile('lib/api.ts')(id => modules[id], api);
  const {signal} = new AbortController();
  assert.deepEqual(await api.accountApi.creditFlow('a #?.json', null, flowRevision, undefined, 1, signal), flowData);
  await api.accountApi.creditFlow('b.json', 7, flowRevision, '2026-12-31', 2, signal);
  assert.deepEqual(calls, [
    [`/api/accounts/a%20%23%3F.json/credit-flow?account_revision=${flowRevision}&page=1`, signal],
    [`/api/accounts/b.json/credit-flow?upstream_id=7&account_revision=${flowRevision}&day=2026-12-31&page=2`, signal],
  ]);
});

test('read-only viewer can inspect local activity with missing charges, cross-year days and stable paging', async t => {
  const reads = [];
  await mount(t, 'accounts', {
    ...withFlow, isAdmin: false,
    creditFlow: async (file, group, rev, day, page, signal) => {
      reads.push({file, group, rev, day, page, signal});
      return {...flowData, day: day ?? flowData.today, page, page_size: 2,
        items: flowData.items.slice((page - 1) * 2, page * 2)};
    },
  });
  assert.equal(reads.length, 0);
  assert.equal(usageButton(), null);
  await openFlow();
  const active = () => reads.filter(r => !r.signal.aborted).at(-1);
  assert.deepEqual([active().file, active().group, active().rev, active().day, active().page],
    [account.file, null, flowRevision, undefined, 1]);
  assert.match(flowText(), /creditFlow.income20creditFlow.expense0\.00000001creditFlow.net\+19\.99999999/);
  assert.match(flowText(), /creditFlow.missingcreditFlow.ambiguous.*model-alpha23:59:59−0\.00000001.*creditFlow.unknown/);
  assert.equal(flowAction('creditFlow.nextDay').disabled, true);
  await act(async () => flowAction('common.nextPage').click());
  assert.equal(active().day, '2027-01-01');
  assert.equal(active().page, 2);
  assert.match(flowText(), /creditFlow.deposit03:45:11\+20/);
  await act(async () => flowAction('creditFlow.prevDay').click());
  assert.equal(active().day, '2026-12-31');
  assert.equal(active().page, 1);
  await act(async () => flowAction('creditFlow.nextDay').click());
  assert.equal(active().day, '2027-01-01');
});

test('changing daily activity dates and groups cancels old requests and never shows a late response', async t => {
  const reads = [];
  const heartbeat = await mount(t, 'accounts', {
    ...withFlow, groups: [{id: 3, name: 'Focus', enabled: true, auth_dir: '/focus'}],
    creditFlow: (file, group, rev, day, page, signal) => new Promise(resolve =>
      reads.push({group, day, signal, resolve})),
  });
  await openFlow();
  const first = reads.at(-1);
  await act(async () => first.resolve(flowData));
  await act(async () => flowAction('creditFlow.prevDay').click());
  const old = reads.at(-1);
  assert.equal(old.day, '2026-12-31');
  assert.doesNotMatch(flowText(), /model-alpha/);
  await act(async () => flowAction('creditFlow.prevDay').click());
  assert.ok(old.signal.aborted);
  await act(async () => old.resolve({...flowData, day: old.day}));
  assert.doesNotMatch(flowText(), /model-alpha/);
  const last = reads.at(-1);
  await act(async () => [...document.querySelectorAll('button')].find(b => b.textContent === 'Focus').click());
  assert.ok(last.signal.aborted);
  await act(async () => last.resolve({...flowData, day: last.day}));
  assert.equal(flowText(), undefined);
  await heartbeat();
  await openFlow();
  assert.equal(reads.at(-1).group, 3);
});

test('credit activity isolates account changes and uses safe errors and a true empty state', async t => {
  let result, rev = flowRevision;
  const heartbeat = await mount(t, 'accounts', {
    ...withFlow,
    list: async () => ({accounts: [{...account, account_revision: rev}]}),
    creditFlow: async () => {
      if (!result) throw Object.assign(Error('private details'), {response: {status: 409}});
      return result;
    },
  });
  await openFlow();
  assert.match(flowText(), /creditFlow.changed/);
  assert.doesNotMatch(flowText(), /private details/);
  rev = 'aaaaaaaaaaaaaaabbbbbbbbb';
  await heartbeat();
  assert.equal(flowText(), undefined);
  result = {...flowData, items: [], total: 0, missing_credit: 0, ambiguous: false, income: 0, expense: 0, net: 0};
  await openFlow();
  assert.match(flowText(), /creditFlow.empty/);
  assert.doesNotMatch(flowText(), /creditFlow.missing|creditFlow.ambiguous/);
});

test('manual pause messaging uses the successful operation, independently of prior state', async t => {
  const notices = [];
  await mount(t, 'accounts', {
    ...checkinServices, toast: {ok: msg => notices.push(msg), err: msg => notices.push(msg)},
    setDisabled: async () => ({ok: true, disabled: true, via: 'manual_disabled', message: 'legacy message'}),
  });
  await act(async () => document.querySelector('tbody [title="accounts.disableTitle"]').click());
  assert.deepEqual(notices, ['accounts.manualDisabled']);
});

test('official usage sends only a cancellable, encoded GET to the selected account and group', async () => {
  const calls = [], client = {interceptors: {response: {use() {}}}, get: async (url, {signal}) => {
    calls.push([url, signal]);
    return {data: usage};
  }};
  const modules = {axios: {default: {create: () => client}}, './base-path': {BASE_PATH: ''}, './i18n': {}};
  const api = {};
  compile('lib/api.ts')(id => modules[id], api);
  const {signal} = new AbortController();
  assert.deepEqual(await api.accountApi.officialUsage('a #?.json', null, signal), usage);
  await api.accountApi.officialUsage('a.json', 7, signal);
  const revision = '1234567890abcdef12345678';
  await api.accountApi.officialUsage('b.json', 7, signal, '7d', revision);
  await api.accountApi.officialUsage('b.json', null, signal, 'month');
  await api.accountApi.officialUsage('b.json', null, signal, 'today', revision);
  assert.deepEqual(calls, [
    ['/api/accounts/a%20%23%3F.json/official-usage', signal],
    ['/api/accounts/a.json/official-usage?upstream_id=7', signal],
    ['/api/accounts/b.json/official-usage?upstream_id=7&period=7d&account_revision=' + revision, signal],
    ['/api/accounts/b.json/official-usage?period=month', signal],
    ['/api/accounts/b.json/official-usage?account_revision=' + revision, signal],
  ]);
});

test('switching usage periods cancels prior requests and never reuses a late result', async t => {
  const reads = [];
  const revision = 'abcdef12345678abcdef9012';
  const heartbeat = await mount(t, 'accounts', {
    ...checkinServices, list: async () => ({accounts: [{...account, account_revision: revision}]}),
    officialUsage: (file, group, signal, period, rev) =>
      new Promise(resolve => reads.push({file, group, signal, period, rev, resolve})),
  });
  assert.equal(reads.length, 0);
  await openUsage();
  await selectUsagePeriod('today');
  assert.equal(reads.length, 1);
  await selectUsagePeriod('last7');
  assert.equal(reads[0].signal.aborted, true);
  assert.equal(usagePeriod('last7').getAttribute('aria-pressed'), 'true');
  assert.equal(statusText(), 'common.loading');
  await selectUsagePeriod('month');
  assert.equal(reads[1].signal.aborted, true);
  assert.equal(usagePeriod('month').getAttribute('aria-pressed'), 'true');
  await act(async () => reads[2].resolve({
    ...usage, period: 'month', start_day: '2026-12-01', sampled: 100, total: 250, credits: 88.5, complete: true,
  }));
  await act(async () => {
    reads[0].resolve({code: 401, message: 'secret'});
    reads[1].resolve({...usage, period: '7d', start_day: '2026-12-22', credits: 999});
  });
  await heartbeat();
  assert.deepEqual(reads.map(r => r.period), ['today', '7d', 'month']);
  assert.ok(reads.every(r => r.rev === revision));
  assert.match(statusText(), /officialUsage.subtotal88\.5officialUsage.partial 100.*2026-12-01 – 2026-12-28/);
  assert.doesNotMatch(statusText(), /officialUsage\.credits|999|secret/);
  await closeUsage();
  await openUsage();
  assert.equal(reads[3].period, 'today');
  await closeUsage();
  assert.equal(reads[3].signal.aborted, true);
});

test('usage never labels an old server response or an invalid calendar range as period totals', async t => {
  let data;
  await mount(t, 'accounts', {...checkinServices, officialUsage: async () => data});
  await openUsage();
  for (const [key, result, label] of [
    ['month', usage, 'periodUnsupported'],
    ['last7', {...usage, period: '7d', start_day: '2026-12-21'}, 'failed'],
    ['month', {...usage, period: '7d', start_day: '2026-12-22'}, 'failed'],
    ['last7', {...usage, period: '7d', start_day: '2026-02-25', day: '2026-02-31'}, 'failed'],
    ['month', {...usage, period: 'month', start_day: '2026-12-02'}, 'failed'],
  ]) {
    data = result;
    await selectUsagePeriod(key);
    assert.equal(statusText(), 'officialUsage.' + label);
  }
  data = {...usage, period: '7d', start_day: '2024-02-26', day: '2024-03-03'};
  await selectUsagePeriod('last7');
  assert.match(statusText(), /officialUsage.credits0\.00000001.*2024-02-26 – 2024-03-03/);
});

test('official usage authorization failures and server waits block period switches', async t => {
  let code, calls = 0;
  await mount(t, 'accounts', {
    ...checkinServices, officialUsage: async () => { calls++; return {code}; },
  });
  for (code of [429, 401, 403, 12153, -2]) {
    await openUsage();
    const before = calls;
    assert.equal(usagePeriod('month').disabled, true);
    await selectUsagePeriod('month');
    assert.equal(calls, before);
    await closeUsage();
  }
});

test('usage is click-only, distinguishes totals from partial credits and preserves precision and zero', async t => {
  let reads = 0, result = usage;
  const heartbeat = await mount(t, 'accounts', {
    ...checkinServices, officialUsage: async () => { reads++; return result; },
  });
  await heartbeat();
  assert.equal(reads, 0);
  await openUsage();
  await heartbeat();
  assert.equal(reads, 1);
  assert.match(statusText(), /officialUsage.requests17officialUsage.credits0\.00000001/);
  assert.match(statusText(), /officialUsage.serverDay 2026-12-28accounts.live/);
  for (const total of [111, null]) {
    await closeUsage();
    result = {...usage, total, sampled: 100, credits: 7.25, complete: false, cached: true};
    await openUsage();
    assert.ok(statusText().includes('officialUsage.requests' + (total ?? 'metric.unknown')));
    assert.match(statusText(), /officialUsage.subtotal7\.25officialUsage.partial 100.*accounts.cache/);
    assert.doesNotMatch(statusText(), /officialUsage.credits/);
  }
  await closeUsage();
  result = {...usage, total: 0, sampled: 0, credits: 0};
  await openUsage();
  assert.match(statusText(), /officialUsage.requests0officialUsage.credits0/);
  assert.equal(reads, 4);
});

test('usage hides for viewers and never sends background queries', async t => {
  let reads = 0;
  const heartbeat = await mount(t, 'accounts', {...checkinServices, isAdmin: false, officialUsage: async () => { reads++; }});
  await heartbeat();
  assert.equal(document.querySelector('[title="officialUsage.query"]'), null);
  assert.equal(reads, 0);
});

test('unroutable editions suppress queries and login prompts until the next healthy snapshot', async t => {
  let blocked = true;
  const heartbeat = await mount(t, 'accounts', {
    ...checkinServices, realm: 'global', showActions: true,
    list: async () => ({accounts: [{...account, realm: 'global', ...(blocked && {
      realm_unavailable: true, needs_relogin: true, disabled_by_panel: true,
    })}]}),
  });
  const find = key => document.querySelector('button[title="accounts.' + key + '"]');
  assert.match(document.body.textContent, /accounts.badgeRealmUnavailable/);
  assert.match(document.body.textContent, /accounts.realmUnavailableTitle/);
  assert.match(document.body.textContent, /accounts.groupUsable0.*accounts.groupAttention1/);
  assert.doesNotMatch(document.body.textContent, /badgeOnline|badgeNeedsRelogin|accounts.sessionInvalid/);
  assert.ok(!usageButton());
  assert.ok(!statusButton());
  assert.equal(find('reloginQueueTitleTip').textContent, 'accounts.reloginQueueTitle');
  for (const key of ['refreshTokensTitle', 'refreshCreditsTitle', 'probeTitle', 'checkinAllNoneTitle']) {
    assert.equal(find(key).disabled, true, key);
  }
  for (const key of ['reloginQueueRelogin', 'refreshOneCredits', 'refreshToken', 'test', 'checkin']) {
    assert.ok(!find(key), key);
  }
  blocked = false;
  await heartbeat();
  assert.match(document.body.textContent, /accounts.badgeOnline/);
  assert.ok(usageButton());
  assert.ok(statusButton());
  assert.equal(find('probeTitle').disabled, false);
});

test('an open probe dialog excludes accounts whose edition has become unavailable', async t => {
  const calls = [];
  let blocked = false;
  const heartbeat = await mount(t, 'accounts', {
    ...checkinServices, showActions: true,
    list: async () => ({accounts: [
      {...account, realm_unavailable: blocked},
      {...account, nickname: 'Beta', uid: 'account-B', file: 'b.json'},
    ]}),
    probeModels: async (...args) => {
      calls.push(args);
      return {results: [], requests: 1, summary: {ok: 1}};
    },
  });
  await act(async () => document.querySelector('button[title="accounts.probeTitle"]').click());
  await act(async () => document.querySelector('span[title="model-A"]').closest('label').querySelector('input').click());
  blocked = true;
  await heartbeat();
  await act(async () => [...document.querySelectorAll('button')].find(b => b.textContent === 'accounts.probeRun').click());
  assert.deepEqual(calls, [[['b.json'], ['model-A'], null]]);
});

test('a disabled edition cannot count toward valid accounts or usable credits on the dashboard', async t => {
  await mount(t, 'dashboard', {
    ...checkinServices,
    groups: [{id: null, name: 'main', is_default: true, auth_dir: '/auths'}],
    list: async () => ({accounts: [{...account, invalid_reason_code: 'realm_unavailable'}]}),
    status: async () => ({...status, realm_totals: {cn: {total: 1, healthy: 1, cooling: 0, disabled: 0}}}),
    credits: async () => credit(1234),
  });
  const stat = name => document.querySelector('[data-stat="dashboard.' + name + '"]').textContent;
  assert.equal(stat('valid'), '0');
  assert.match(stat('availableCredits'), /^0.*22/);
  assert.match(document.body.textContent, /dashboard.healthyAccounts0/);
  assert.doesNotMatch(document.body.textContent, /singleAccount.ready/);
  assert.match(document.body.textContent, /accounts.badgeRealmUnavailable/);
  assert.match(document.body.textContent, /accounts.realmUnavailableTitle/);
  assert.doesNotMatch(document.body.textContent, /badgeOnline|badgeNeedsRelogin/);
});

test('only managed personal accounts in an available pool offer official usage', async t => {
  const scenarios = [
    {enterprise_id: 'org'}, {is_expired: true}, {needs_relogin: true}, {disabled_by_panel: true},
    {realm_unavailable: true}, {invalid_reason_code: 'realm_unavailable'},
    {domain: 'test.workbuddy.cn.example.org'}, {domain: 'https://www.codebuddy.cn'}, {domain: 'www.workbuddy.ai'},
    {creditRestricted: true}, {invalid_reason: 'missing token'}, {source: 'pool'}, {file: ''},
    {disabled: true}, {manual_disabled: true}, {healthy: false}, {refresh_risk: {paused: true}}, {cooling: true},
  ];
  const rows = [account, ...scenarios.map((extra, i) => ({
    ...account, uid: 'uid-' + i, file: 'f-' + i + '.json', ...extra,
  }))];
  await mount(t, 'accounts', {
    ...checkinServices, list: async () => ({accounts: rows}), status: async () => ({...status, accounts: rows}),
  });
  const buttons = document.querySelectorAll('tbody [title="officialUsage.query"]');
  assert.equal(buttons.length, 1);
  assert.ok(buttons[0].closest('tr').textContent.includes(account.uid));
});

test('usage is suppressed for unmanaged groups, unknown pools and accounts absent from the pool', async t => {
  let manageable = false, pool = status;
  const heartbeat = await mount(t, 'accounts', {
    ...checkinServices, list: async () => ({accounts: [account], manageable}), status: async () => pool,
  });
  assert.equal(usageButton(), null);
  manageable = true;
  for (const snapshot of [{connected: false}, {connected: true, accounts: []}]) {
    pool = snapshot;
    await heartbeat();
    assert.equal(usageButton(), null);
  }
  pool = status;
  await heartbeat();
  assert.ok(usageButton());
});

test('usage queries abort on closing or changing groups and discard late results', async t => {
  const reads = [];
  await mount(t, 'accounts', {
    ...checkinServices,
    groups: [{id: 3, name: 'Focus', enabled: true, auth_dir: '/focus'}],
    officialUsage: (file, group, signal) => new Promise(resolve => reads.push({file, group, signal, resolve})),
  });
  await openUsage();
  assert.equal(statusText(), 'common.loading');
  assert.equal(reads[0].file, account.file);
  assert.equal(reads[0].group, null);
  await closeUsage();
  assert.equal(reads[0].signal.aborted, true);
  await openUsage();
  await act(async () => [...document.querySelectorAll('button')].find(button => button.textContent === 'Focus').click());
  assert.equal(reads[1].signal.aborted, true);
  assert.equal(statusText(), undefined);
  await openUsage();
  assert.equal(reads[2].group, 3);
  await act(async () => reads[2].resolve(usage));
  await act(async () => {
    for (const call of reads.slice(0, 2)) call.resolve({ok: false, code: 401, message: 'secret'});
  });
  assert.match(statusText(), /officialUsage.credits0\.00000001/);
  assert.equal(reads.length, 3);
});

test('usage failures and malformed data show only safe localized messages', async t => {
  let result;
  await mount(t, 'accounts', {
    ...checkinServices, officialUsage: async () => {
      if (result === null) throw Object.assign(Error('secret'), {response: {status: 404}});
      return result;
    },
  });
  for (const [data, label] of [
    [{code: 404}, 'unsupported'], [{code: 405}, 'unsupported'], [{code: 401}, 'auth'],
    [{code: 403}, 'restricted'], [{code: 429}, 'throttled'], [{code: -2}, 'unavailable'],
    [{code: -1}, 'failed'], [null, 'unavailable'], [{...usage, credits: 'secret'}, 'failed'],
    [{...usage, day: 'secret'}, 'failed'], [{...usage, sampled: 101, total: 102}, 'failed'],
  ]) {
    result = data && {...data, message: 'secret', prompt: 'secret'};
    await openUsage();
    assert.equal(statusText(), 'officialUsage.' + label);
    assert.doesNotMatch(document.querySelector('aside').textContent, /secret/);
    await closeUsage();
  }
});

test('check-in status uses only an encoded, cancellable GET scoped to the chosen group', async () => {
  const calls = [], client = {interceptors: {response: {use() {}}}, get: async (url, {signal}) => {
    calls.push([url, signal]);
    return {data: {ok: true}};
  }};
  const modules = {axios: {default: {create: () => client}}, './base-path': {BASE_PATH: ''}, './i18n': {}};
  const api = {};
  compile('lib/api.ts')(id => modules[id], api);
  const {signal} = new AbortController();
  assert.deepEqual(await api.accountApi.checkinStatus('a #?.json', null, signal), {ok: true});
  await api.accountApi.checkinStatus('a.json', 7, signal);
  assert.deepEqual(calls, [
    ['/api/accounts/a%20%23%3F.json/checkin-status', signal],
    ['/api/accounts/a.json/checkin-status?upstream_id=7', signal],
  ]);
});

test('status checks require an admin click, even after a check-in, without submitting or polling', async t => {
  let reads = 0, writes = 0;
  let response = {ok: true, code: 0, active: false, today_checked_in: null};
  const heartbeat = await mount(t, 'accounts', {
    ...checkinServices,
    checkin: async () => { writes++; },
    checkinStatus: async () => { reads++; return response; },
  });
  await heartbeat();
  assert.equal(reads, 0);
  assert.equal(document.querySelector('tbody [title="accounts.checkinDoneTitle"]').disabled, true);
  await inspect();
  assert.match(statusText(), /checkinStatus.closed.*metric.unknown/);
  await heartbeat();
  assert.equal(reads, 1);
  response = {ok: true, code: 0, active: true, today_checked_in: false};
  await recheck();
  assert.match(statusText(), /checkinStatus.open.*checkinStatus.pending/);
  response = {ok: true, code: 0, active: null, today_checked_in: true};
  await recheck();
  assert.match(statusText(), /metric.unknown.*checkinStatus.done/);
  assert.equal(reads, 3);
  assert.equal(writes, 0);
});

test('viewers never see or request check-in status', async t => {
  let reads = 0;
  await mount(t, 'accounts', {...checkinServices, isAdmin: false, checkinStatus: async () => { reads++; }});
  assert.equal(document.querySelector('[title="checkinStatus.query"]'), null);
  assert.equal(reads, 0);
});

test('closing and switching groups discard late status responses for matching filenames and UIDs', async t => {
  const calls = [];
  await mount(t, 'accounts', {
    ...checkinServices,
    groups: [{id: 3, name: 'Focus', enabled: true, auth_dir: '/focus'}],
    checkinStatus: (file, group, signal) => new Promise(resolve => calls.push({file, group, signal, resolve})),
  });
  await inspect();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].group, null);
  assert.equal(calls[0].file, account.file);
  assert.equal(statusText(), 'common.loading');
  await act(async () => document.querySelector('aside [aria-label="common.close"]').click());
  assert.equal(calls[0].signal.aborted, true);
  await inspect();
  await act(async () => [...document.querySelectorAll('button')].find(button => button.textContent === 'Focus').click());
  assert.equal(calls[1].signal.aborted, true);
  assert.equal(statusText(), undefined);
  await inspect();
  assert.equal(calls[2].group, 3);
  await act(async () => calls[2].resolve({ok: true, code: 0, active: true, today_checked_in: true}));
  await act(async () => {
    for (const call of calls.slice(0, 2)) call.resolve({ok: false, code: 401, message: 'secret'});
  });
  assert.match(statusText(), /checkinStatus.open.*checkinStatus.done/);
  assert.equal(calls.length, 3);
});

test('failures use safe localized summaries, never a gateway message or an automatic check-in', async t => {
  let code = 404, writes = 0;
  await mount(t, 'accounts', {
    ...checkinServices, checkin: async () => { writes++; },
    checkinStatus: async () => {
      if (!code) throw Object.assign(Error('secret'), {response: {status: 404}});
      return {ok: false, code, message: 'secret', active: true, today_checked_in: true};
    },
  });
  await inspect();
  for (const [next, label] of [[404, 'unsupported'], [405, 'unsupported'], [401, 'auth'], [12153, 'auth'],
    [403, 'restricted'], [429, 'throttled'], [-1, 'failed'], [-2, 'unavailable'], [null, 'unavailable']]) {
    code = next;
    if (code !== 404) await recheck();
    assert.equal(statusText(), 'checkinStatus.' + label);
    assert.doesNotMatch(document.body.textContent, /secret/);
  }
  assert.equal(writes, 0);
});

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

function withRevision(response, revision) {
  response.meta[account.uid].account_revision = revision;
  return response;
}

test('another administrator can replace a file without leaving the old credit restriction on screen', async t => {
  let revision = 'first', reads = 0;
  const heartbeat = await mount(t, 'accounts', {
    list: async () => ({accounts: [{...account, account_revision: revision}]}),
    status: async () => status,
    credits: async () => { reads++; return withRevision(restrictedCredit(), 'first'); },
  });
  assert.match(document.body.textContent, /accounts.badgeCreditRestricted/);
  revision = 'second';
  await heartbeat();
  assert.doesNotMatch(document.body.textContent, /accounts.badgeCreditRestricted|accounts.creditRestrictedTitle/);
  assert.match(document.body.textContent, /22accounts.snapshot/);
  assert.equal(reads, 1);
});

test('the existing heartbeat expires a temporary credit warning without making another query', async t => {
  const initial = Date.now();
  const now = t.mock.method(Date, 'now', () => initial);
  let reads = 0;
  const heartbeat = await mount(t, 'accounts', {
    list: async () => ({accounts: [{...account, account_revision: 'unchanged'}]}),
    status: async () => status,
    credits: async () => { reads++; return withRevision(restrictedCredit(), 'unchanged'); },
  });
  now.mock.mockImplementation(() => initial + 30_000);
  await heartbeat();
  assert.match(document.body.textContent, /accounts.badgeCreditRestricted/);
  now.mock.mockImplementation(() => initial + 61_000);
  await heartbeat();
  assert.doesNotMatch(document.body.textContent, /accounts.badgeCreditRestricted/);
  assert.match(document.body.textContent, /accounts.badgeOnline/);
  assert.equal(reads, 1);
});

test('a changed revision cancels the old check-in and usage views and rejects a late balance result', async t => {
  let revision = 'old', finish;
  const reports = [];
  const report = (file, group, signal) => new Promise(resolve => reports.push({file, group, signal, resolve}));
  const heartbeat = await mount(t, 'accounts', {
    list: async () => ({accounts: [{...account, account_revision: revision}]}),
    status: async () => status, checkinStatus: report, officialUsage: report,
    credits: async () => new Promise(resolve => { finish = resolve; }),
  });
  await inspect();
  await openUsage();
  await heartbeat();
  assert.equal(reports.length, 2);
  assert.ok(reports.every(r => !r.signal.aborted));
  revision = 'new';
  await heartbeat();
  assert.ok(reports.every(r => r.signal.aborted));
  await act(async () => {
    reports[0].resolve({ok: false, code: 401});
    reports[1].resolve({ok: false, code: 401});
    finish(withRevision(credit(999), 'old'));
  });
  assert.equal(document.querySelector('aside'), null);
  assert.doesNotMatch(document.body.textContent, /999accounts.live|checkinStatus.auth|officialUsage.auth/);
  assert.match(document.body.textContent, /22accounts.snapshot/);
  assert.equal(reports.length, 2);
});

test('legacy file refresh timestamps drop older live balances when the uid and filename stay the same', async t => {
  let refreshed = 1, reads = 0;
  const heartbeat = await mount(t, 'accounts', {
    list: async () => ({accounts: [{...account, refresh_succeeded_at: refreshed}]}),
    status: async () => status,
    credits: async () => { reads++; return credit(888); },
  });
  assert.match(document.body.textContent, /888accounts.live/);
  refreshed++;
  await heartbeat();
  assert.doesNotMatch(document.body.textContent, /888accounts.live/);
  assert.match(document.body.textContent, /22accounts.snapshot/);
  assert.equal(reads, 1);
});

test('the dashboard rejects a different revision’s credit balance and restriction', async t => {
  const response = withRevision(credit(777), 'old');
  response.meta[account.uid].expiries = [{at: Math.floor(Date.now() / 1000) + 3600, amount: 777}];
  await mount(t, 'dashboard', {
    groups: [{id: null, name: 'main', is_default: true, auth_dir: '/auths'}],
    list: async () => ({accounts: [{...account, account_revision: 'new'}]}),
    status: async () => status,
    credits: async () => response,
  });
  const card = document.querySelector('[data-stat="dashboard.availableCredits"]');
  assert.match(card.textContent, /^22/);
  assert.doesNotMatch(card.textContent, /777|credit\.expire/);
  assert.doesNotMatch(document.body.textContent, /777accounts.live/);
});

test('balance labels preserve tiny positive credits, localization and eight-place ledger precision', () => {
  const fmt = {};
  let locale = 'en';
  sources['@/lib/format'](() => ({intlLocale: () => locale}), fmt);
  for (const [amount, expected] of [
    [null, '—'], [undefined, '—'], [NaN, '—'], [Infinity, '—'], [0, '0'], [0.00000001, '<0.01'],
    [0.00999999, '<0.01'], [0.01, '0.01'], [0.1 + 0.2, '0.3'], [0.29 + 0.035, '0.33'],
    [0.006, '<0.01'], [0.006 + 0.006, '0.01'], [99.99999999, '100'], [100.00000001, '100'],
    [9999.99999999, '10,000'], [1234.12345678, '1,234.12'],
  ]) assert.equal(fmt.fmtCreditAmount(amount), expected);
  assert.equal(fmt.fmtCreditDetail(1234.12345678), '1,234.12345678');
  locale = 'de';
  assert.equal(fmt.fmtCreditAmount(0.00000001), '<0,01');
  assert.equal(fmt.fmtCreditAmount(1234.12345678), '1.234,12');
});

for (const page of ['accounts', 'dashboard']) {
  test(`${page} rounds only after grouping, preserves the exact expiry and excludes undated balances`, async t => {
    const at = (day, hour) => new Date(2026, 11, day, hour).getTime() / 1000;
    t.mock.method(Date, 'now', () => at(29, 8) * 1000);
    const response = credit(1098.12745679);
    const batches = [
      {at: at(29, 21), amount: 123.12345678}, {at: at(29, 22), amount: 0.004},
      {at: at(30, 21), amount: 0.00000001}, {at: at(31, 23), amount: 500},
      {at: at(32, 1), amount: 30}, {at: null, amount: 445},
    ];
    response.meta[account.uid].expiries = batches;
    const original = structuredClone(response);
    await mount(t, page, {
      realm: 'global', dailyGroup: true,
      groups: [{id: null, name: 'main', is_default: true, auth_dir: '/auths'}],
      list: async () => ({accounts: [{...account, realm: 'global'}]}),
      status: async () => ({...status, accounts: [{uid: account.uid, realm: 'global'}]}),
      credits: async () => response,
    });
    const host = document.querySelector(page === 'accounts' ? 'tbody' : '[data-stat="dashboard.availableCredits"]');
    const balance = host.querySelector('span[title$="1,098.12745679"]');
    assert.equal(balance.textContent, '1,098.13');
    if (page === 'dashboard') assert.equal(host.dataset.hint, 'dashboard.creditsExpiryDaily 123.13');
    const badge = host.querySelector('button[title^="credit.expiryTipTitle"]');
    assert.match(badge.textContent, /^123\.13 · /);
    assert.match(badge.title, /^credit\.expiryTipTitle 653\.13\n123\.13 · 12\/29\/2026\n<0\.01 · 12\/30\/2026/);
    assert.match(badge.title, /500 · 12\/31\/2026\n30 · 1\/1\/2027/);
    assert.doesNotMatch(badge.title, /445|12345678/);
    await act(async () => badge.click());
    const total = document.querySelector('aside h3');
    assert.equal(total.textContent, 'credit.expiryTipTitle 653.13');
    assert.equal(total.title, '653.12745679');
    const rows = () => [...document.querySelectorAll('aside li')].map(li => li.lastElementChild);
    assert.deepEqual(rows().map(el => el.textContent), ['123.13', '<0.01', '500', '30']);
    assert.equal(rows()[0].title, '123.12745678');
    await act(async () => [...document.querySelectorAll('aside button')].find(b =>
      b.textContent === 'credit.expiryByBatch').click());
    assert.deepEqual(rows().map(el => el.textContent), ['123.12', '<0.01', '<0.01', '500', '30']);
    assert.deepEqual(rows().map(el => el.title), ['123.12345678', '0.004', '0.00000001', '500', '30']);
    assert.deepEqual(response, original);
  });
}

for (const dailyGroup of [false, true]) {
  test(`dashboard advances without polling or replacing the balance (daily grouping ${dailyGroup})`, async t => {
    const start = new Date(2026, 11, 28, 12).getTime();
    t.mock.timers.enable({apis: ['Date', 'setTimeout'], now: start});
    const response = credit(650);
    response.meta[account.uid].expiries = [
      {at: start / 1000 - 1, amount: 111}, {at: start / 1000 + 1, amount: 222},
      {at: start / 1000 + 10, amount: 333},
    ];
    let reads = 0;
    await mount(t, 'dashboard', {
      dailyGroup,
      groups: [{id: null, name: 'main', is_default: true, auth_dir: '/auths'}],
      list: async () => ({accounts: [account]}),
      status: async () => status,
      credits: async () => { reads++; return response; },
    });
    const card = () => document.querySelector('[data-stat="dashboard.availableCredits"]');
    assert.match(card().textContent, dailyGroup ? /^650555 · / : /^650222 · /);
    const title = card().querySelector('[title^="credit.expiryTipTitle"]').title;
    if (dailyGroup) {
      assert.match(title, /555 · /);
      assert.doesNotMatch(title, /222 · |333 · /);
    } else {
      assert.match(title, /222 · /);
      assert.match(title, /333 · /);
    }
    assert.doesNotMatch(title, /111 · /);
    const initialReads = reads;
    await act(async () => t.mock.timers.tick(1_000));
    assert.match(card().textContent, /^650333 · /);
    await act(async () => t.mock.timers.tick(9_000));
    assert.match(card().textContent, /^650dashboard.unavailableCredits/);
    assert.equal(reads, initialReads);
  });
}

for (const realm of ['cn', 'global']) {
  test(`${realm} daily expiry keeps both years and offers a full per-batch breakdown`, async t => {
    const at = (day, hour) => new Date(2026, 11, day, hour).getTime() / 1000;
    const now = t.mock.method(Date, 'now', () => at(29, 7) * 1000);
    const response = credit(600);
    response.meta[account.uid].expiries = [
      {at: at(29, 6), amount: 998}, {at: at(29, 21), amount: 2.57}, {at: at(30, 21), amount: 8},
      {at: at(31, 8), amount: 10}, {at: at(31, 17), amount: 100}, {at: at(31, 21), amount: 7},
      ...Array.from({length: 15}, (_, i) => ({at: at(32 + i, 3), amount: 30})),
    ];
    await mount(t, 'accounts', {
      realm, dailyGroup: true, list: async () => ({accounts: [{...account, realm}]}),
      status: async () => ({...status, accounts: [{uid: account.uid, realm}]}), credits: async () => response,
    });
    const badge = () => document.querySelector('tbody [title^="credit.expiryTipTitle"]');
    assert.match(badge().title, /2\.57 · 12\/29\/2026\n8 · 12\/30\/2026\n117 · 12\/31\/2026\n30 · 1\/1\/2027/);
    assert.doesNotMatch(badge().title, /998 · |100 · /);
    await act(async () => badge().click());
    const rows = () => [...document.querySelectorAll('aside li')];
    assert.equal(rows().length, 18);
    assert.match(rows().at(-1).textContent, /1\/15\/2027/);
    await act(async () => [...document.querySelectorAll('aside button')].find(b =>
      b.textContent === 'credit.expiryByBatch').click());
    assert.equal(rows().length, 20);
    assert.equal(rows()[3].lastElementChild.textContent, '100');
    now.mock.mockImplementation(() => at(31, 8) * 1000);
    await act(async () => document.dispatchEvent(new window.Event('visibilitychange')));
    assert.match(badge().textContent, /^107 · /);
    assert.match(badge().title, /107 · 12\/31/);
    assert.equal(rows().length, 17);
    await act(async () => display.setExpiryDailyGroup(false));
    assert.match(badge().title, /100 · /);
    assert.doesNotMatch(badge().title, /107 · /);
    await act(async () => {
      window.localStorage.setItem('wb.expiry-daily-group', '1');
      window.dispatchEvent(new window.StorageEvent('storage', {key: 'wb.expiry-daily-group'}));
    });
    assert.match(badge().title, /107 · /);
    assert.match(badge().textContent, /^107 · /);
  });
}

test('account countdown and tooltip drop expired batches when the tab becomes visible', async t => {
  const start = new Date(2026, 11, 28, 12).getTime();
  const now = t.mock.method(Date, 'now', () => start);
  const response = credit(225);
  response.meta[account.uid].expiries = [
    {at: start / 1000 - 10, amount: 101}, {at: start / 1000 + 10, amount: 102},
    {at: start / 1000 + 30, amount: 123},
  ];
  let reads = 0;
  await mount(t, 'accounts', {
    list: async () => ({accounts: [account]}), status: async () => status,
    credits: async () => { reads++; return response; },
  });
  const badge = () => document.querySelector('tbody [title^="credit.expiryTipTitle"]');
  assert.match(badge().textContent, /^225 · /);
  assert.doesNotMatch(badge().title, /101 · /);
  assert.match(badge().title, /102 · /);
  assert.match(badge().title, /123 · /);
  const resume = async elapsed => {
    now.mock.mockImplementation(() => start + elapsed);
    await act(async () => document.dispatchEvent(new window.Event('visibilitychange')));
  };
  await resume(10_000);
  assert.match(badge().textContent, /^123 · /);
  assert.doesNotMatch(badge().title, /102 · /);
  await resume(30_000);
  assert.equal(badge(), null);
  assert.equal(reads, 1);
});

test('same-uid status for another edition and ambiguous upstream identities never prompt a relogin', async t => {
  let snapshot = {connected: true, accounts: [{uid: account.uid, realm: 'cn',
    disabled: true, disabled_reason: '401 token revoked'}]};
  const heartbeat = await mount(t, 'accounts', {
    realm: 'global', showActions: true,
    list: async () => ({accounts: [{...account, realm: 'global'}]}),
    status: async () => snapshot,
    credits: async () => credit(444),
  });
  const checkConflict = () => {
    assert.match(document.body.textContent, /creditQueue.reason.ambiguous/);
    assert.doesNotMatch(document.body.textContent, /badgeRevoked|badgeNeedsRelogin|444accounts.live/);
    assert.ok(!statusButton());
    assert.ok(!usageButton());
    assert.equal(document.querySelector('tbody [title="accounts.reloginQueueRelogin"]'), null);
  };
  checkConflict();
  snapshot = {...status, ambiguous_uids: [account.uid]};
  await heartbeat();
  checkConflict();
  snapshot = {connected: true, accounts: [{uid: account.uid, realm: 'global', realm_unavailable: true}]};
  await heartbeat();
  assert.match(document.body.textContent, /accounts.badgeRealmUnavailable/);
  assert.ok(!statusButton());
  assert.ok(!usageButton());
  snapshot = {connected: true, accounts: [{uid: account.uid, realm: 'global', healthy: true}]};
  await heartbeat();
  assert.match(document.body.textContent, /accounts.badgeOnline/);
  assert.ok(statusButton());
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
    list: async () => ({accounts: [{...account, proxy: 'bound-route'}]}),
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
  assert.equal(document.getElementById('login').dataset.route, 'bound-route');
  entry.disabled = false;
  await act(async () => document.getElementById('login').click());
  assert.match(row().textContent, /accounts.badgeManualDisabled/);
  assert.match(row().textContent, /22accounts.snapshot/);
  assert.equal(action('accounts.enableTitle').disabled, false);
  assert.equal(calls.length, 1, 'a successful login must not re-enable a manually paused account');
});

for (const order of [['list', 'status'], ['status', 'list']]) {
  test('successful login waits for both snapshots without reviving a stale warning, first response ' + order[0], async t => {
    const replies = {};
    let pending = false;
    let checks = 0;
    const initial = {uid: account.uid, disabled: true, disabled_reason: '401 token revoked', manual_disabled: true};
    const fresh = {
      list: {accounts: [{...account, account_revision: 'new'}]},
      status: {...status, accounts: [{uid: account.uid, disabled: false, manual_disabled: true}]},
    };
    await mount(t, 'accounts', {
      list: async () => pending ? new Promise(resolve => { replies.list = resolve; })
        : {accounts: [{...account, account_revision: 'old', needs_relogin: true}]},
      status: async () => pending ? new Promise(resolve => { replies.status = resolve; })
        : {...status, accounts: [initial]},
      credits: async () => { checks++; return withRevision(credit(992), 'old'); },
    });
    const row = () => document.querySelector('tbody tr[data-uid="account-A"]');
    const relogin = () => row().querySelector('[title="accounts.reloginQueueRelogin"]');
    await act(async () => relogin().click());
    pending = true;
    await act(async () => document.getElementById('login').click());
    assert.equal(relogin(), null);
    assert.match(row().textContent, /addAccount.checking/);
    await act(async () => replies[order[0]](fresh[order[0]]));
    assert.match(row().textContent, /addAccount.checking/);
    assert.doesNotMatch(row().textContent, /sessionInvalid|badgeRevoked|badgeOnline|992/);
    await act(async () => replies[order[1]](fresh[order[1]]));
    assert.match(row().textContent, /accounts.badgeManualDisabled/);
    assert.doesNotMatch(row().textContent, /sessionInvalid|badgeRevoked|addAccount.checking|992/);
    assert.equal(checks, 1);
  });
}

test('failed list verification after login never restores the previous credential warning', async t => {
  let stage = 'old';
  const heartbeat = await mount(t, 'accounts', {
    list: async () => {
      if (stage === 'offline') throw Error('temporarily offline');
      return {accounts: [{...account, account_revision: stage, needs_relogin: stage === 'old'}]};
    },
    status: async () => stage === 'old' ? {...status, accounts: [{
      uid: account.uid, disabled: true, disabled_reason: '401 token revoked', manual_disabled: true,
    }]} : status,
    credits: async () => withRevision(credit(992), 'old'),
  });
  const row = () => document.querySelector('tbody tr[data-uid="account-A"]');
  await act(async () => row().querySelector('[title="accounts.reloginQueueRelogin"]').click());
  stage = 'offline';
  await act(async () => document.getElementById('login').click());
  assert.match(document.body.textContent, /accounts.refreshFailed/);
  assert.match(row().textContent, /accounts.badgeUnknown/);
  assert.doesNotMatch(row().textContent, /sessionInvalid|badgeRevoked|badgeNeedsRelogin|992|addAccount.checking/);
  stage = 'new';
  await heartbeat();
  assert.match(row().textContent, /accounts.badgeOnline/);
  assert.doesNotMatch(row().textContent, /badgeUnknown|992/);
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

test('assignment counts are realm-scoped, shared groups never inherit the upstream fixed limit', async t => {
  const groups = [
    {id: null, is_default: true, name: 'Default', auth_dir: '/main'},
    {id: 3, name: 'Local', auth_dir: '/local', enabled: true, local_group_pool: true},
  ];
  const reads = [];
  await mount(t, 'accounts', {
    groups, list: async id => ({accounts: [account], local_group_pool: id === 3}),
    credits: async () => credit(99),
    status: async id => {
      reads.push(id);
      return {...status, single_account: {enabled: false}, active_accounts: {limit: 2, cn: 1, global: 2}};
    },
  });
  assert.match(document.body.textContent, /realm.cnassigned 1\/2/);
  assert.doesNotMatch(document.body.textContent, /assigned 2\/2/);
  await act(async () => [...document.querySelectorAll('button')].find(button => button.textContent === 'Local').click());
  assert.doesNotMatch(document.body.textContent, /assigned \d/);
  assert.deepEqual(reads, [null, 3]);
});

test('dashboard displays only counts from compatible upstream groups using existing requests', async t => {
  const reads = [];
  await mount(t, 'dashboard', {
    groups: [1, 2, 3].map(id => ({id, name: 'group-' + id, auth_dir: 'group-' + id, local_group_pool: id === 3})),
    list: async () => ({accounts: [account]}), credits: async () => credit(25),
    status: async id => {
      reads.push(id);
      return {...status, single_account: {enabled: false},
        active_accounts: id === 2 ? undefined : {limit: 4, cn: id, global: 4}};
    },
  });
  assert.deepEqual(reads, [1, 2, 3]);
  assert.match(document.body.textContent, /realm.cnassigned 1\/4/);
  assert.doesNotMatch(document.body.textContent, /assigned [234]\/4/);
});

test('a skipped preflight is neutral for single and batch check-in, actual failures still warn', async t => {
  const notices = [];
  const toast = Object.fromEntries(['ok', 'info', 'err', 'warn']
    .map(level => [level, (...args) => notices.push([level, ...args])]));
  let single = {ok: false, skipped: true, unconfirmed: true, code: -4, message: '未能确认签到活动，已跳过签到'};
  let batch = {total: 0, succeeded: 0, already: 1, unconfirmed: 2};
  await mount(t, 'accounts', {
    ...checkinServices, showActions: true, toast,
    list: async () => ({accounts: [account]}),
    checkin: async () => single, checkinAll: async () => batch,
  });
  const click = name => act(async () => document.querySelector('button[title="accounts.' + name + '"]').click());
  await click('checkin');
  assert.deepEqual(notices.pop(), ['info', single.message]);
  single = {ok: false, message: 'rejected'};
  await click('checkin');
  assert.deepEqual(notices.pop(), ['err', 'rejected']);
  await click('checkinAllTitle');
  assert.deepEqual(notices.pop(), ['info', 'accounts.checkinUnconfirmed', 'accounts.checkinAlreadyNote']);
  batch = {total: 1, succeeded: 1, unconfirmed: 1};
  await click('checkinAllTitle');
  assert.deepEqual(notices.pop(), ['info', 'accounts.checkinUnconfirmed', 'accounts.checkinAllDoneDetail']);
  batch = {total: 2, succeeded: 1, unconfirmed: 1};
  await click('checkinAllTitle');
  assert.deepEqual(notices.pop(), ['warn', 'accounts.checkinPartial',
    'accounts.checkinPartialDetail accounts.checkinUnconfirmed']);
  batch = {total: 1, succeeded: 1};
  await click('checkinAllTitle');
  assert.deepEqual(notices.pop(), ['ok', 'accounts.checkinAllDone', 'accounts.checkinAllDoneDetail']);
  assert.deepEqual(notices, []);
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

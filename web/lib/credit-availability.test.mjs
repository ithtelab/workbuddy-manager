import assert from 'node:assert/strict';
import {
  accountBalance, availabilityLabelKey, availabilityTitleKey, availabilityOf, canCheckin, disabledReasonText,
  groupCreditKey, isAccountBanned, mergePoolStatus, needsRelogin, partitionCredits, rateLimitedModels,
  sessionInvalid, tagGroup, updateLiveCredits, withCreditStatus,
} from './account-status.ts';
import {collectScopedExpiries} from './dashboard-credits.ts';

const online = {uid: 'ok', in_pool: true, healthy: true, credits: 50};
const byGroup = (id, row) => tagGroup([online], {connected: true, accounts: [{uid: 'ok', ...row}]}, id, 'test')[0];
const healthyGroup = byGroup(null, {});
const pausedGroup = byGroup(2, {manual_disabled: true});
const staleGroup = byGroup(3, {disabled: true, disabled_reason: '401 token revoked'});
const bySource = {
  [groupCreditKey(null, 'ok')]: 22,
  [groupCreditKey(2, 'ok')]: 99,
  [groupCreditKey(3, 'ok')]: 300,
};
assert.equal(accountBalance(healthyGroup, bySource), 22);
assert.equal(accountBalance(pausedGroup, bySource), 99);
assert.equal(accountBalance(staleGroup, bySource), null);
assert.equal(accountBalance(byGroup(4, {}), bySource), 50);
for (const rows of [
  [healthyGroup, pausedGroup, staleGroup, byGroup(4, {})],
  [byGroup(4, {}), pausedGroup, staleGroup, healthyGroup],
]) {
  const totals = partitionCredits(rows, bySource);
  assert.deepEqual([totals.known, totals.available, totals.unavailable], [1, 22, 0]);
  assert.deepEqual(collectScopedExpiries(totals.usableAccounts, {
    [groupCreditKey(null, 'ok')]: {expiries: [{at: 222, amount: 22}]},
    [groupCreditKey(2, 'ok')]: {expiries: [{at: 999, amount: 99}]},
    [groupCreditKey(3, 'ok')]: {expiries: [{at: 3000, amount: 300}]},
  }), [{at: 222, amount: 22}]);
}
const withSnapshot = (a, row) => mergePoolStatus([a], {connected: true, accounts: [{uid: a.uid, ...row}]})[0];
const fresh = withSnapshot({
  ...online, success_count: 0, err_total: 7, cool_remaining_sec: 42,
  last_success: '2020-01-01', rate_limited_models: [{model: 'test', until: '2099-01-01'}],
}, {success_count: 1, last_success: '2026-12-27'});
assert.equal(availabilityOf(fresh), 'online');
assert.equal(fresh.last_success, '2026-12-27');
assert.equal(fresh.cool_remaining_sec, null);
assert.deepEqual(rateLimitedModels(fresh), []);
assert.equal(availabilityOf(withSnapshot(fresh, {err_total: 3})), 'neverSucceeded');
for (const accounts of [undefined, null, {}, [null], [{bogus: 'row'}]]) {
  const [a] = mergePoolStatus([online], {connected: true, accounts});
  assert.equal(availabilityOf(a), 'unknown');
}
assert.equal(availabilityOf(mergePoolStatus([online], {connected: true, accounts: []})[0]), 'notLoaded');
const prev = {ok: 444, other: 3};
assert.deepEqual(updateLiveCredits({ok: null}, prev), {other: 3});
assert.deepEqual(updateLiveCredits({ok: 0, nan: NaN}, prev), {ok: 0, other: 3});
assert.deepEqual(prev, {ok: 444, other: 3});
for (const [code, reason, badge, hint] of [
  ['token_revoked', '401 token revoked', 'badgeRevoked', 'hintRevoked'],
  ['token_expired', '401 token expired', 'badgeTokenExpired', 'hintExpired'],
  ['session_dead', '12153 session dead, re-login required', 'badgeNeedsRelogin', 'hintSession'],
  ['auth_rejected', '401 auth rejected', 'badgeNeedsRelogin', 'hintSession'],
]) {
  for (const account of [
    {...online, disabled: true, auth_status: code},
    withSnapshot(online, {disabled: true, disabled_reason: reason}),
  ]) {
    const tier = availabilityOf(account);
    assert.equal(tier, 'needsRelogin', code);
    assert.equal(availabilityLabelKey(tier, account), 'accounts.' + badge);
    assert.equal(availabilityTitleKey(tier, account), 'logs.' + hint);
    assert.equal(needsRelogin(account), true);
    assert.equal(sessionInvalid(account), true);
    assert.equal(accountBalance(account, prev), null);
    assert.equal(needsRelogin({...account, manual_disabled: true}), false);
    assert.equal(availabilityOf(withSnapshot(account, {disabled: false})), 'online');
  }
}
for (const disabled_reason of ['maintenance', '11-128 request illegal', '401', '11140 rate limit']) {
  const account = {...online, disabled: true, disabled_reason};
  assert.equal(availabilityOf(account), 'disabled');
  assert.equal(needsRelogin(account), false);
}
const held = withSnapshot(online, {cooling: true, cool_reason: '401 auth rejected'});
assert.equal(availabilityOf(held), 'cooling');
assert.equal(needsRelogin(held), false);
assert.equal(availabilityLabelKey('cooling', held), 'accounts.badgeAuthCooling');
assert.equal(availabilityTitleKey('cooling', held), 'accounts.badgeAuthCoolingTitle');
assert.equal(accountBalance(held, prev), null);
assert.equal(partitionCredits([held], prev).usableAccounts.length, 0);
assert.equal(needsRelogin({...held, needs_relogin: true}), true);
for (const cool_reason of ['401 token expired', '12153 session dead']) {
  const coolingAuth = withSnapshot(online, {cooling: true, cool_reason});
  assert.equal(availabilityOf(coolingAuth), 'needsRelogin');
  assert.equal(accountBalance(coolingAuth, prev), null);
  const recovered = withSnapshot(coolingAuth, {cooling: true, cool_reason: '429 rate limit'});
  assert.equal(availabilityOf(recovered), 'cooling');
  assert.equal(accountBalance(recovered, prev), 444);
}
const policy = {...online, disabled: true, disabled_reason: 'account restricted by upstream (policy restriction)'};
assert.equal(needsRelogin({...policy, needs_relogin: true}), false);
assert.equal(availabilityLabelKey(availabilityOf(policy), policy), 'accounts.badgeRestricted');
assert.equal(availabilityTitleKey(availabilityOf(policy), policy), 'logs.hintRestricted');
assert.equal(availabilityOf({...online, needs_relogin: true, manual_disabled: true}), 'manualDisabled');
const banned = {uid: 'ban', disabled: true, credits: 96066,
  disabled_reason: 'account banned by upstream (request illegal, code 11140, http 403), re-login required'};
assert.equal(isAccountBanned(banned), true);
assert.equal(availabilityLabelKey('disabled', banned), 'accounts.badgeBanned');
assert.equal(needsRelogin(banned), false);
for (const flags of [{manual_disabled: true}, {needs_relogin: true}, {manual_disabled: true, needs_relogin: true}]) {
  const restricted = {...banned, ...flags};
  assert.equal(availabilityOf(restricted), 'disabled');
  assert.equal(availabilityLabelKey(availabilityOf(restricted), restricted), 'accounts.badgeBanned');
  assert.equal(needsRelogin(restricted), false, 'A new login cannot lift an upstream restriction');
}
assert.equal(availabilityOf({...online, manual_disabled: true, disabled: true}), 'manualDisabled');
assert.equal(needsRelogin({...online, disabled_by_panel: true, needs_relogin: true}), false);
const stopped = {...online, disabled_by_panel: true, in_pool: false, disabled: true, auth_status: 'account_restricted'};
assert.equal(availabilityOf(stopped), 'disabledByPanel');
assert.equal(availabilityTitleKey('disabledByPanel', stopped), 'logs.hintRestricted');
assert.equal(canCheckin(stopped, 'single'), false);
assert.equal(sessionInvalid({...stopped, needs_relogin: true}), false);
assert.equal(accountBalance({...stopped, needs_relogin: true}, prev), null);
assert.equal(partitionCredits([{...banned, needs_relogin: true}], {ban: 96066}).unavailable, 0);
assert.equal(availabilityTitleKey('disabledByPanel', {...stopped, auth_status: 'token_revoked'}), 'logs.hintRevoked');
const creditFlag = {auth_status: 'account_restricted'};
for (const a of [withSnapshot({...online, ...creditFlag}, {disabled: false}), withCreditStatus(online, creditFlag)]) {
  assert.equal(availabilityOf(a), 'creditRestricted');
  assert.equal(canCheckin(a, 'single'), false);
  assert.equal(isAccountBanned(a), false);
  assert.equal(needsRelogin(a), false);
  assert.equal(accountBalance(a, prev), null);
  assert.equal(partitionCredits([a], prev).known, 0);
}
const stoppedCredit = {...online, ...creditFlag, disabled_by_panel: true, in_pool: false};
assert.equal(availabilityOf(stoppedCredit), 'disabledByPanel');
assert.equal(isAccountBanned(stoppedCredit), false);
assert.equal(availabilityTitleKey('disabledByPanel', stoppedCredit), 'accounts.creditRestrictedTitle');
assert.equal(availabilityOf(withCreditStatus(policy, creditFlag)), 'disabled');
assert.equal(availabilityOf(withCreditStatus(policy, {cached: false})), 'disabled');
const rejected = {...online, needs_relogin: true};
assert.equal(needsRelogin(rejected), true);
assert.equal(accountBalance(rejected, {ok: 950}), null);
assert.equal(accountBalance(rejected, {}), null);
assert.equal(accountBalance(online, {ok: 0}), 0);
const stale = partitionCredits([rejected], {ok: 950});
assert.deepEqual([stale.known, stale.unknown, stale.available, stale.unavailable], [0, 1, 0, 0]);
assert.equal(disabledReasonText(banned).includes('re-login'), false);
assert.equal(needsRelogin({...banned, disabled_reason: '12153 session dead'}), true);
assert.equal(isAccountBanned({...banned, disabled_reason: '11140 The model provider is rate-limiting requests'}), false);
assert.equal(isAccountBanned({...banned, disabled: false}), false);
assert.equal(isAccountBanned({...banned, disabled_reason: 'account banned by upstream (request illegal, code 11128, http 400), re-login required'}), false);

const cooling = {uid: 'cool', in_pool: true, healthy: false, cooling: true, credits: 10};
const accounts = [online, banned, cooling,
  {uid: 'paused', manual_disabled: true, credits: 20}, {uid: 'expired', is_expired: true, credits: 30},
  {uid: 'unknown', poolUnknown: true, credits: 40}, {uid: 'missing', in_pool: false, credits: 60},
  {uid: 'no-balance', healthy: true}, {uid: 'not-healthy', healthy: false, credits: 70},
  {uid: 'failed', err_total: 1, success_count: 0, credits: 80},
  {...online, uid: 'model-limited', credits: 5, rate_limited_models: [{model: 'x', until: '2099-01-01'}]}];
let result = partitionCredits(accounts, {ok: 100});
assert.deepEqual([result.available, result.unavailable, result.total, result.known, result.unknown],
  [115, 96366, 96481, 10, 1]);
assert.equal(result.usableAccounts.some(a => a.uid === 'ban'), false);
assert.equal(result.usableAccounts.some(a => a.uid === 'cool'), true);
assert.equal(availabilityOf(cooling), 'cooling', 'Credit accounting must not clear the cooldown status');
assert.deepEqual(collectScopedExpiries(result.usableAccounts, {
  cool: {expiries: [{at: 1800000000, amount: 10}]},
  ban: {expiries: [{at: 1800000001, amount: 96066}]},
}), [{at: 1800000000, amount: 10}], 'Available-credit expiry includes cooling accounts only');
for (const restriction of [
  {disabled: true}, {manual_disabled: true}, {disabled_by_panel: true},
  {is_expired: true}, {poolUnknown: true}, {in_pool: false},
  {refresh_risk: {until: Date.now() / 1000 + 300, needs_review: false}},
  {refresh_risk: {until: 0, needs_review: true}},
]) {
  const blocked = {...cooling, ...restriction};
  const totals = partitionCredits([blocked], {});
  assert.deepEqual([totals.available, totals.unavailable], [0, 10],
    `Cooling must not override ${JSON.stringify(restriction)}`);
}
for (const duplicates of [[{...cooling, disabled: true}, cooling], [cooling, {...cooling, disabled: true}]]) {
  const totals = partitionCredits(duplicates, {cool: 25});
  assert.deepEqual([totals.available, totals.unavailable, totals.known], [25, 0, 1],
    'A usable cooling copy in another group counts once, regardless of order');
}
result = partitionCredits([{...online, manual_disabled: true}, online, online], {});
assert.equal(result.available, 50);
assert.equal(result.unavailable, 0);
assert.equal(result.known, 1);
result = partitionCredits([online], {ok: 0});
assert.equal(result.available, 0);
result = partitionCredits([{uid: 'bad', credits: NaN}], {});
assert.equal(result.known, 0);
assert.equal(result.unknown, 1);
console.log('Banned-account classification, recovery queue, credit partition and deduplication passed');

import test from 'node:test';
import assert from 'node:assert/strict';
import {
  buildAccountTiers,
  canStepAccountPriority,
  clampAccountPriority,
  clampAccountWeight,
  collectAccountRoutingChanges,
  accountTierLabel,
  accountWeightPercentages,
  parseAccountPriorityInput,
  readAccountRoutingMode,
  stepAccountPriority,
  writeAccountRoutingMode,
  validateAccountRoutingDraft,
  validateAccountRoutingPolicy,
} from './account-routing.ts';

const member = (file, priority, weight = 1, enabled = true) => ({
  file, uid: file, nickname: file, credits: null, weight, priority, enabled, health: 'healthy',
});

test('buildAccountTiers orders descending and groups same priority', () => {
  const tiers = buildAccountTiers([
    member('a', 0), member('b', -20), member('c', 0), member('d', -30),
  ]);
  assert.deepEqual(tiers.map((t) => t.priority), [0, -20, -30]);
  assert.deepEqual(tiers[0].members.map((m) => m.file), ['a', 'c']);
  assert.deepEqual(accountTierLabel(0), {kind: 'primary', index: 0});
  assert.deepEqual(accountTierLabel(-20), {kind: 'backup', index: 1});
});

test('priority step up/down creates and crosses layers', () => {
  const members = [member('a', 0), member('b', -20), member('c', -30)];
  let draft = {a: 0, b: -20, c: -30};
  assert.equal(canStepAccountPriority(draft, 'c', 'up', members), true);
  draft = stepAccountPriority(draft, 'c', 'up', members);
  assert.equal(draft.c, -20);
  draft = stepAccountPriority(draft, 'c', 'up', members);
  assert.equal(draft.c, 0);
  draft = stepAccountPriority(draft, 'c', 'down', members);
  assert.equal(draft.c, -20);
  assert.equal(canStepAccountPriority(draft, 'a', 'up', members), false);
});

test('priority parsing and clamping bounds', () => {
  assert.equal(clampAccountPriority(9999), 1000);
  assert.equal(clampAccountPriority(-9999), -1000);
  assert.equal(clampAccountPriority('oops'), 0);
  assert.equal(parseAccountPriorityInput(' -20 '), -20);
  assert.equal(parseAccountPriorityInput('1001'), null);
  assert.equal(parseAccountPriorityInput('1.5'), null);
  assert.equal(clampAccountWeight(0), 1);
  assert.equal(clampAccountWeight(999), 100);
});

test('weight percentages are per layer and exclude disabled', () => {
  const tiers = buildAccountTiers([member('a', 0, 3), member('b', 0, 1), member('c', -20, 1)]);
  const shares = accountWeightPercentages(tiers, {a: 3, b: 1, c: 1});
  assert.equal(shares.a, 75);
  assert.equal(shares.b, 25);
  assert.equal(shares.c, 100);
});

test('draft changes validate and report', () => {
  const members = [member('a', 0, 1), member('b', -20, 2)];
  const saved = {priorities: {a: 0, b: -20}, weights: {a: 1, b: 2}, enabled: {a: true, b: true}};
  const draft = {priorities: {a: 0, b: 0}, weights: {a: 2, b: 2}, enabled: {a: true, b: false}};
  assert.equal(validateAccountRoutingDraft(draft, members), null);
  const changes = collectAccountRoutingChanges(saved, draft, members);
  assert.deepEqual(changes.map((c) => c.kind).sort(), ['enabled', 'priority', 'weight']);
  assert.equal(validateAccountRoutingPolicy({strategy: 'weighted_round_robin', affinity: true, affinity_ttl_seconds: 1800}), null);
  assert.equal(validateAccountRoutingPolicy({strategy: 'bogus'}), 'strategy 无效');
});


test('editor mode defaults to classic, persists and tolerates blocked storage', () => {
  const store = new Map();
  const previous = globalThis.window;
  globalThis.window = {localStorage: {
    getItem: (k) => store.has(k) ? store.get(k) : null,
    setItem: (k, v) => store.set(k, v),
  }};
  try {
    assert.equal(readAccountRoutingMode(), 'classic');
    writeAccountRoutingMode('routing');
    assert.equal(readAccountRoutingMode(), 'routing');
    writeAccountRoutingMode('classic');
    assert.equal(readAccountRoutingMode(), 'classic');
    globalThis.window = {get localStorage() { throw new Error('blocked'); }};
    assert.equal(readAccountRoutingMode(), 'classic');
    assert.doesNotThrow(() => writeAccountRoutingMode('routing'));
  } finally {
    globalThis.window = previous;
  }
});

test('priority stepping follows rendered fixed tiers 0/-20/-30', () => {
  const members = [member('a', 0), member('b', 0)];
  let draft = {a: 0, b: 0};
  draft = stepAccountPriority(draft, 'a', 'down', members);
  assert.equal(draft.a, -20, 'moving down from primary lands in visible Backup 1 (-20), not -10');
  draft = stepAccountPriority(draft, 'a', 'down', members);
  assert.equal(draft.a, -30, 'moving down from Backup 1 lands in visible Backup 2 (-30)');
  draft = stepAccountPriority(draft, 'a', 'down', members);
  assert.equal(draft.a, -40, 'below Backup 2 falls back to next custom tier');
  draft = stepAccountPriority(draft, 'a', 'up', members);
  assert.equal(draft.a, -30, 'moving up from custom -40 returns to Backup 2 (-30)');
  draft = stepAccountPriority(draft, 'a', 'up', members);
  assert.equal(draft.a, -20);
  draft = stepAccountPriority(draft, 'a', 'up', members);
  assert.equal(draft.a, 0);
  assert.equal(canStepAccountPriority(draft, 'a', 'up', members), false, 'top fixed tier cannot move further up');

  // 只有 0 与 -30 时，上移必须经过可见的 -20 备份层。
  const sparse = [member('top', 0), member('backup2', -30)];
  let sparseDraft = {top: 0, backup2: -30};
  sparseDraft = stepAccountPriority(sparseDraft, 'backup2', 'up', sparse);
  assert.equal(sparseDraft.backup2, -20);
  sparseDraft = stepAccountPriority(sparseDraft, 'backup2', 'up', sparse);
  assert.equal(sparseDraft.backup2, 0);

  // 正数自定义优先级仍可继续上移（到 1000 上限为止）；固定 0 本身不上移。
  let custom = {a: 50, b: 0};
  custom = stepAccountPriority(custom, 'a', 'up', [member('a', 50), member('b', 0)]);
  assert.equal(custom.a, 60);
  let maxed = {a: 1000};
  assert.equal(canStepAccountPriority(maxed, 'a', 'up', [member('a', 1000)]), false);
  assert.equal(stepAccountPriority(maxed, 'a', 'up', [member('a', 1000)]).a, 1000);
});

test('priority stepping honors custom visible tiers between fixed levels', () => {
  // 0 与 -10 同屏渲染时，0 下移/ -20 上移都必须先经过可见的 -10。
  const members = [member('a', 0), member('b', -10), member('c', -20)];
  let draft = {a: 0, b: -10, c: -20};
  draft = stepAccountPriority(draft, 'a', 'down', members);
  assert.equal(draft.a, -10, 'down from 0 lands on visible custom -10');
  draft = stepAccountPriority(draft, 'c', 'up', members);
  assert.equal(draft.c, -10, 'up from -20 lands on visible custom -10');
  draft = stepAccountPriority(draft, 'b', 'down', members);
  assert.equal(draft.b, -20);

  // 自定义正层级 50 可见时，固定 0 可以上移到 50，而不是被禁用。
  const top = [member('a', 0), member('vip', 50)];
  let t = {a: 0, vip: 50};
  assert.equal(canStepAccountPriority(t, 'a', 'up', top), true);
  t = stepAccountPriority(t, 'a', 'up', top);
  assert.equal(t.a, 50);
  t = stepAccountPriority(t, 'vip', 'up', top);
  assert.equal(t.vip, 60, 'above the visible top synthesizes +10 until 1000');
});


test('priority stepping ignores stale member tiers after draft moves the last member away', () => {
  const members = [member('a', 0), member('b', -10)];
  let draft = {a: 0, b: -10};
  draft = stepAccountPriority(draft, 'b', 'down', members);
  assert.equal(draft.b, -20);
  // -10 层已无成员，a 下移应落到 b 所在的 -20（或可见固定层），而不是复活 -10。
  const moved = stepAccountPriority(draft, 'a', 'down', members);
  assert.equal(moved.a, -20);
});

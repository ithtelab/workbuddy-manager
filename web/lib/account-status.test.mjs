/**
 * `mergePoolStatus` / `availabilityOf` 与跨分组聚合那几个纯函数
 * （`accountGroups` / `tagGroup` / `accountKey` / `interleave` / `poolTotals`）的
 * 行为测试（Node 直接跑 .ts 源码）。
 *
 * 跑法（Node ≥ 22.6）：
 *     node --experimental-strip-types web/lib/account-status.test.mjs
 * 或走 Python 包装：`python -m unittest server.tests.test_account_status`
 * （没有 node 时那条会 skip，不会阻塞后端测试套件）。
 *
 * 为什么值得单独测：这几个函数错起来**界面不报错**，只是数字变得不对——
 *   · 池状态取不到时（`connected: false`）判成「不在池里」→ 每个账号都显示
 *     「未加载 / 账号文件可能有问题」，而事实是连不上上游。这条误报曾经真实
 *     发生过，且有心跳的页面每 30 秒会自己「恢复」一次，用户会以为账号随机坏掉；
 *   · 合并时不打分组标记 → 两个分组的同名账号文件撞成同一个 React key，
 *     列表少一条、状态串到别的号上；
 *   · 跨组先拼账号、再拿某一组的 /status 去并 → 其余组的账号整批被标成「未加载」；
 *   · 把「没配账号目录的分组」也算进分母 → 「共 N 个分组」虚高，而那几组的
 *     账号接口必然 409；
 *   · 快照「一组接一组」平铺 → 前 9 格被默认分组占满，其余组一条都看不到，
 *     等于把这次要修的「只报 1/N 个池子」在快照上又演一遍。
 * 五条都不会报错，只会让用户看到一个**看起来很正常**的错数字——正是上游
 * issue #94 问题 2 的形态。
 */
import {
  AVAILABILITY_GROUPS,
  accountBalance,
  accountGroups,
  accountKey,
  availabilityGroup,
  availabilityGroupLabelKey,
  availabilityOf,
  canCheckin,
  creditMatchesAccount,
  degradedCount,
  interleave,
  isLongIdle,
  manualCoolingUntil,
  mergePoolStatus,
  modelLimitEnd,
  poolTotals,
  rateLimitedModels,
  tagGroup,
  upstreamStatusIssue,
  withCreditStatus,
} from './account-status.ts';

let failed = 0;

function check(name, got, want) {
  const g = JSON.stringify(got);
  const w = JSON.stringify(want);
  if (g === w) {
    console.log(`  ok  ${name}`);
  } else {
    console.log(`  FAIL ${name}\n       got  ${g}\n       want ${w}`);
    failed += 1;
  }
}

/** 造一个账号；只填这一批测试真正用到的字段 */
const acct = (file, uid, extra = {}) => ({file, uid, nickname: uid, realm: 'cn', ...extra});

/** 造一份 /status；poolUids 是池里的账号 */
const status = (poolUids, extra = {}) => ({
  connected: true,
  accounts: poolUids.map((uid) => ({uid, healthy: true})),
  ...extra,
});

/** 造一个上游分组条目（/api/upstreams 的一项） */
const group = (id, name, authDir) => ({
  id,
  name,
  auth_dir: authDir,
  is_default: id === null,
  enabled: true,
  base_url: 'http://127.0.0.1:7864',
  has_key: false,
  api_key_masked: '',
  note: '',
  container: '',
  bound_keys: 0,
});

console.log('mergePoolStatus / availabilityOf：上游状态取不到时**不能**判成「不在池里」');
for (const [code, label] of [
  ['unauthorized', 'upstreamUnauthorized'], ['not_found', 'upstreamNotFound'],
  ['unreachable', 'upstreamUnreachable'], ['timeout', 'upstreamTimeout'],
  ['unavailable', 'upstreamUnavailable'], ['invalid_response', 'upstreamInvalidResponse'],
  ['incomplete', 'upstreamIncomplete'], ['__proto__', 'upstreamStatusFailed'],
  ['untrusted text', 'upstreamStatusFailed'],
]) {
  check('上游错误只映射固定类别 ' + code,
    upstreamStatusIssue({connected: false, status_error: code, error: 'private-message'}, []),
    'accounts.' + label);
}
for (const partial of [
  status(['u1'], {status_error: 'incomplete', total: 2}),
  status(['u1'], {total: 2}),
  status(['u1'], {total: 0}),
  {connected: true, accounts: [{uid: 'u1'}, {}]},
]) {
  const rows = mergePoolStatus([acct('a.json', 'u1'), acct('b.json', 'u2')], partial);
  check('部分状态仍能识别现有账号，未列出账号保留未知',
    [upstreamStatusIssue(partial, rows), ...rows.map(availabilityOf)],
    ['accounts.upstreamIncomplete', 'online', 'unknown']);
}
check('明确空池不触发状态警告', upstreamStatusIssue(status([]), []), null);
for (const invalid of [
  null, {uid: ' u1 '}, {uid: null, UID: 'u1'}, {uid: 'u1', UID: 'u2'},
  {uid: 'u1', realm: ' cn '}, {uid: 'u1', realm: 'cn', Realm: 'global'},
  ...['90', null, true, 1.5, -1, 253402300800].map(refresh_succeeded_at => ({uid: 'u1', refresh_succeeded_at})),
]) {
  const partial = {connected: true, accounts: [invalid]};
  const rows = mergePoolStatus([acct('a.json', 'u1', {refresh_succeeded_at: 100})], partial);
  check('无法核对身份或刷新时间时保持未知 ' + JSON.stringify(invalid),
    [upstreamStatusIssue(partial, rows), availabilityOf(rows[0])], ['accounts.upstreamIncomplete', 'unknown']);
}
for (const stamp of [90, 110]) {
  const row = mergePoolStatus([acct('a.json', 'u1', {refresh_succeeded_at: 100})], {
    connected: true,
    accounts: [{uid: 'u1', refresh_succeeded_at: stamp, disabled: true, disabled_reason: '登录已失效'}],
  })[0];
  check('两端登录时间不一致时忽略旧状态 ' + stamp,
    [availabilityOf(row), row.poolUnknown, Boolean(row.disabled), Boolean(row.disabled_reason)],
    ['unknown', true, false, false]);
  const snapshot = acct('a.json', 'u1', {
    refresh_succeeded_at: 100, in_pool: true, credits: 12, account_revision: 'old',
  });
  const outOfSync = mergePoolStatus([snapshot], {
    connected: true, accounts: [{uid: 'u1', refresh_succeeded_at: stamp}],
  })[0];
  check('文件与网关会话不一致时不展示任何旧余额 ' + stamp,
    [accountBalance(outOfSync, {}), accountBalance(outOfSync, {u1: 95}),
      creditMatchesAccount(outOfSync, {account_revision: 'old'}), canCheckin(outOfSync, 'single')],
    [null, null, false, false]);
  const recovered = mergePoolStatus([outOfSync], {
    connected: true, accounts: [{uid: 'u1', refresh_succeeded_at: 100, healthy: true}],
  })[0];
  check('恢复后不残留错配标记 ' + stamp,
    [availabilityOf(recovered), Boolean(recovered.poolSessionMismatch), accountBalance(recovered, {u1: 95})],
    ['online', false, 95]);
}
check('网关暂不可达与已确认错配分开处理，独立的余额仍可查看',
  accountBalance(mergePoolStatus([acct('a.json', 'u1')], null)[0], {u1: 17}), 17);
check('相同登录时间可正常合并状态', mergePoolStatus(
  [acct('a.json', 'u1', {refresh_succeeded_at: 100})],
  {connected: true, accounts: [{uid: 'u1', refresh_succeeded_at: 100, healthy: true}]},
)[0].healthy, true);
check(
  '上游连不上（connected: false）→ 标 poolUnknown',
  mergePoolStatus([acct('a.json', 'u1')], {connected: false})[0].poolUnknown,
  true,
);
check(
  '上游连不上 → 分档是「未知」而不是「未加载」',
  availabilityOf(mergePoolStatus([acct('a.json', 'u1')], {connected: false})[0]),
  'unknown',
);
check(
  'upstream 整个为 null 也一样（不能因为「没有池」就说账号不在池里）',
  availabilityOf(mergePoolStatus([acct('a.json', 'u1')], null)[0]),
  'unknown',
);
check(
  '上游连上了但池里没这个号 → 才是真的「未加载」',
  availabilityOf(mergePoolStatus([acct('a.json', 'u1')], status([]))[0]),
  'notLoaded',
);
console.log('签到资格（#581）：手动单签可用，批量仍跳过停用和不参与任务的账号');
{
  const active = acct('active.json', 'u1', {refresh_succeeded_at: 99, account_revision: 'A'});
  const paused = acct('other.json.disabled', 'u1', {disabled_by_panel: true,
    refresh_succeeded_at: 82, auth_status: 'token_revoked', disabled: true});
  const rows = mergePoolStatus([active, paused], {connected: true,
    accounts: [{uid: 'u1', healthy: true, refresh_succeeded_at: 99, credits: 70}]});
  check('同 UID 的在池账号不能改变停用文件的状态或继承它的登录信息',
    rows.map(a => [a.in_pool, availabilityOf(a), Boolean(a.poolSessionMismatch), a.auth_status]),
    [[true, 'online', false, null], [false, 'disabledByPanel', false, 'token_revoked']]);
  for (const [fields, allowed] of [
    [{cooling: true, cool_reason: '6004'}, true],
    [{disabled: true, disabled_reason: '401 token revoked'}, false],
    [{cooling: true, cool_reason: '12153 session dead'}, false],
    [{refresh_risk: {needs_review: true}}, false],
    [{realm_unavailable: true}, false],
  ]) {
    const justDisabled = mergePoolStatus([{...active, disabled_by_panel: true, credits: 70}],
      {connected: true, accounts: [{uid: 'u1', refresh_succeeded_at: 99, ...fields}]})[0];
    check('刚改名的文件保留明确保护，忽略普通冷却 ' + JSON.stringify(fields),
      [justDisabled.in_pool, justDisabled.credits, Boolean(justDisabled.cooling), canCheckin(justDisabled, 'single')],
      [false, null, false, allowed]);
  }
  const second = {...active, file: 'other.json', account_revision: 'B'};
  const upstream = {connected: true, accounts: [{uid: 'u1', refresh_succeeded_at: 99}]};
  check('目录热加载时同一条记录不能让两份活动文件同时在线',
    mergePoolStatus([active, second], upstream).map(a => [a.invalid_reason_code, a.in_pool]),
    [['ambiguous_identity', false], ['ambiguous_identity', false]]);
  check('会话时间可以确认唯一来源时按文件区分',
    mergePoolStatus([active, {...second, refresh_succeeded_at: 80}], upstream).map(availabilityOf), ['online', 'unknown']);
  const pair = [active, acct('old.json.disabled', 'u1', {disabled_by_panel: true, account_revision: 'B'})];
  for (const order of [pair, [...pair].reverse()]) {
    const merged = mergePoolStatus(order, status(['u1'])).sort((a, b) => a.file.localeCompare(b.file));
    for (const [rev, expected] of [['A', [70, null]], ['B', [null, 70]], [undefined, [null, null]]]) {
      check('重复 UID 的实时余额按文件版本匹配 ' + rev,
        merged.map(a => accountBalance(withCreditStatus(a, {account_revision: rev}), {u1: 70}) ?? null), expected);
    }
  }
}
for (const [label, flags, single, batch] of [
  ['正常', {}, true, true],
  ['版本关闭', {realm_unavailable: true}, false, false],
  ['版本无法路由', {invalid_reason_code: 'realm_unavailable'}, false, false],
  ['积分冷却', {cooling: true}, true, true],
  ['上游手动停用', {manual_disabled: true}, true, false],
  ['面板改名停用', {disabled_by_panel: true, invalid_reason: '未入池', invalid_reason_code: 'panel_disabled'}, true, false],
  ['不参与定时任务', {skip_tasks: true}, true, false],
  ['同时停用和关闭自动任务', {skip_tasks: true, manual_disabled: true}, true, false],
  ['企业账号', {checkin_supported: false}, false, false],
  ['停用且被封禁', {manual_disabled: true, disabled: true}, false, false],
  ['停用且需重登', {disabled_by_panel: true, needs_relogin: true}, false, false],
  ['停用且凭证缺失', {disabled_by_panel: true, invalid_reason: '缺少 accessToken'}, false, false],
  ['停用且已过期', {manual_disabled: true, is_expired: true}, false, false],
  ['保护暂停', {refresh_risk: {until: Date.now() / 1000 + 600}}, false, false],
  ['等待人工复核', {refresh_risk: {needs_review: true}}, false, false],
]) {
  const a = acct('a.json', 'u1', flags);
  check(label, [canCheckin(a, 'single'), canCheckin(a, 'batch')], [single, batch]);
}

console.log('登录态失效标记（issue #490）：需重登优先于「在线」');
check(
  '带 needs_relogin → 分档是「需重登」而不是「在线」',
  availabilityOf({uid: 'u1', file: 'a.json', in_pool: true, needs_relogin: true}),
  'needsRelogin',
);
check(
  'needs_relogin 归入「需要注意」分组',
  availabilityGroup('needsRelogin'),
  'attention',
);
check(
  '在池里 → 在线',
  availabilityOf(mergePoolStatus([acct('a.json', 'u1')], status(['u1']))[0]),
  'online',
);
check(
  '面板主动停用要早于「不在池里」判定（否则会显示成故障）',
  availabilityOf(mergePoolStatus(
    [acct('a.json', 'u1', {disabled_by_panel: true})], status([]))[0],
  ),
  'disabledByPanel',
);
check(
  '上游手动停用位要早于「不在池里」判定',
  availabilityOf(mergePoolStatus(
    [acct('a.json', 'u1')],
    {connected: true, accounts: [{uid: 'u1', healthy: true, manual_disabled: true}]},
  )[0]),
  'manualDisabled',
);
check(
  '「看不到上游」要早于「冷却中」——否则会凭一份过时快照说账号在冷却',
  availabilityOf(mergePoolStatus(
    [acct('a.json', 'u1', {cooling: true})], {connected: false})[0],
  ),
  'unknown',
);

const hold = {
  uid: 'u1', realm: 'cn', manual_disabled: true, healthy: false,
  manual_reason: '手动冷却（到期 2099-12-31T23:59:59.123456+08:00）：临时休息',
};
for (const cooling of [true, false]) {
  const upstream = status([], {total: 1, accounts: [{...hold, cooling}], disabled: 1, cooling: 0});
  const [row] = mergePoolStatus([acct('a.json', 'u1')], upstream);
  check('手动冷却不被签到重置的 until 影响', availabilityOf(row), 'cooling');
  check('手动冷却仍可查看实时余额', accountBalance(row, {u1: 70.01}), 70.01);
  check('展示冷却不解除禁用位或批量任务保护', [row.manual_disabled, canCheckin(row, 'batch')], [true, false]);
  check('临时冷却归到冷却汇总且不增加健康数', poolTotals(upstream, 'cn'),
    {total: 1, healthy: 0, cooling: 1, disabled: 0, known: true, globalOnly: true});
  check('叠加真正禁用仍先显示禁用', availabilityOf({...row, disabled: true}), 'disabled');
  check('叠加登录保护仍先显示保护', availabilityOf({...row, refresh_risk: {needs_review: true}}), 'riskPaused');
}
for (const reason of ['手动冷却', '手动冷却（到期 2099-01-01）：缺时区', '按额度排队',
  '手动冷却（到期 2099-02-31T00:00:00Z）：无效', '手动冷却（到期 2020-01-01T00:00:00Z）：未清理']) {
  const row = {...hold, cooling: true, manual_reason: reason};
  check('非活动标记不覆盖停用意图', [manualCoolingUntil(row), availabilityOf(row)], [null, 'manualDisabled']);
}
check('标记未配合手动位时忽略', manualCoolingUntil({...hold, manual_disabled: false}), null);

console.log('\naccountGroups：只取「配了本地账号目录」的分组');
check(
  '默认分组 + 一个新分组（都配了目录）都留下',
  accountGroups([group(null, '默认上游', '/data/auths'), group(3, 'B 组', '/data/b')])
    .map((g) => g.name),
  ['默认上游', 'B 组'],
);
check(
  '没配目录的分组被剔除（它只做密钥转发，账号接口会 409）',
  accountGroups([group(null, '默认上游', '/data/auths'), group(3, '只转发', '')])
    .map((g) => g.name),
  ['默认上游'],
);
check('只有空白的目录也算没配', accountGroups([group(3, '只转发', '   ')]), []);

console.log('\ntagGroup：逐组合并池状态，并打上分组标记');
const g1 = tagGroup([acct('a.json', 'u1'), acct('b.json', 'u2')], status(['u1']), null, '默认上游');
check('每条都带上分组（id 与名字）', g1.map((a) => a.group), [
  {id: null, name: '默认上游'},
  {id: null, name: '默认上游'},
]);
check('在池里的账号标 in_pool: true', g1[0].in_pool, true);
check('不在池里的账号标 in_pool: false', g1[1].in_pool, false);
check(
  '池状态取不到时标 poolUnknown（而不是 in_pool: false）',
  tagGroup([acct('a.json', 'u1')], {connected: false}, 3, 'B 组')[0].poolUnknown,
  true,
);
check(
  '池状态取不到时**不**说它不在池里',
  tagGroup([acct('a.json', 'u1')], {connected: false}, 3, 'B 组')[0].in_pool,
  undefined,
);
check(
  'upstream 为 null 也走「未知」这一支',
  tagGroup([acct('a.json', 'u1')], null, 3, 'B 组')[0].poolUnknown,
  true,
);
check(
  '逐组合并：B 组的账号不会被 A 组的池快照判成「不在池里」',
  tagGroup([acct('x.json', 'u9')], status(['u9']), 3, 'B 组')[0].in_pool,
  true,
);

console.log('\naccountKey：同名账号文件在不同分组里必须是两个 key');
const a1 = tagGroup([acct('sub2api.json', 'u1')], status(['u1']), null, '默认上游')[0];
const a2 = tagGroup([acct('sub2api.json', 'u2')], status(['u2']), 3, 'B 组')[0];
check('默认分组用 default 前缀', accountKey(a1), 'default:sub2api.json');
check('非默认分组用 id 前缀', accountKey(a2), '3:sub2api.json');
check(
  '同一个文件名、不同分组 → key 不同（否则 React 会把两条当成一条）',
  accountKey(a1) === accountKey(a2),
  false,
);

console.log('\ninterleave：按分组交错，避免某一组把前 9 格占满');
const slice = (gid, files) => ({
  gid,
  name: `g${gid}`,
  accounts: files.map((f) => ({file: f, uid: f, group: {id: gid, name: `g${gid}`}})),
  upstream: null,
  error: null,
});
check(
  '两组等长 → 轮流取',
  interleave([slice(1, ['a1', 'a2']), slice(2, ['b1', 'b2'])]).map((a) => a.file),
  ['a1', 'b1', 'a2', 'b2'],
);
check(
  '两组不等长 → 短的取完后剩下的接着出',
  interleave([slice(1, ['a1', 'a2', 'a3']), slice(2, ['b1'])]).map((a) => a.file),
  ['a1', 'b1', 'a2', 'a3'],
);
check('空切片不影响', interleave([slice(1, []), slice(2, ['b1'])]).map((a) => a.file), ['b1']);
check('全空 → 空数组', interleave([slice(1, []), slice(2, [])]), []);

console.log('\ndegradedCount：只数当前版本里「窗口还没过」的连败降权');
const future = new Date(Date.now() + 3600_000).toISOString();
const past = new Date(Date.now() - 3600_000).toISOString();
const dslice = {
  gid: 3,
  name: 'B 组',
  upstream: null,
  error: null,
  accounts: [
    {file: 'a', uid: 'a', realm: 'cn', degrade_until: future, group: {id: 3, name: 'B 组'}},
    {file: 'b', uid: 'b', realm: 'global', degrade_until: future, group: {id: 3, name: 'B 组'}},
    {file: 'c', uid: 'c', realm: 'cn', degrade_until: past, group: {id: 3, name: 'B 组'}},
    {file: 'd', uid: 'd', realm: 'cn', group: {id: 3, name: 'B 组'}},
  ],
};
check('只数当前版本、且窗口还没过的', degradedCount(dslice, 'cn'), 1);
check('切到另一个版本时数的是另一条', degradedCount(dslice, 'global'), 1);

console.log('\npoolTotals：优先用按版本分好的计数，老上游退回顶层并如实标注');
const withRealm = {
  connected: true,
  total: 99,
  healthy: 99,
  cooling: 99,
  disabled: 99,
  realm_totals: {cn: {total: 3, healthy: 2, cooling: 1, disabled: 0, in_flight_full: 0}},
};
check(
  '有 realm_totals 时用它（不是顶层那份含两个版本的）',
  poolTotals(withRealm, 'cn'),
  {total: 3, healthy: 2, cooling: 1, disabled: 0, known: true, globalOnly: false},
);
check(
  '老上游没有 realm_totals → 退回顶层并标 globalOnly',
  poolTotals({connected: true, total: 7, healthy: 5, cooling: 1, disabled: 1}, 'cn'),
  {total: 7, healthy: 5, cooling: 1, disabled: 1, known: true, globalOnly: true},
);
check(
  'realm_totals 里没有这个版本 → 同样退回顶层（不能给 0）',
  poolTotals(
    {
      connected: true,
      total: 7,
      realm_totals: {global: {total: 4, healthy: 4, cooling: 0, disabled: 0, in_flight_full: 0}},
    },
    'cn',
  ).total,
  7,
);
check(
  'status 为 null → known 为假（界面据此显示「—」而不是 0）',
  poolTotals(null, 'cn'),
  {total: 0, healthy: 0, cooling: 0, disabled: 0, known: false, globalOnly: false},
);

/* ── 4 组展示语义（P1-3） ────────────────────────────────────────
 *
 * 收敛本身是「给人看的」：9 档的差别对排查单个账号有用，对「这一池子有没有问题」
 * 是噪音。但它有两个会静默出错的点，所以钉在这里：
 *   · 有一个档位没被归组 → 那个账号在**所有**筛选下都不出现（列表里少一条，
 *     而且不会报错）；
 *   · 有一个组没有任何档位映射过来 → 那个筛选按钮永远是 0，是个死按钮。
 * 另外「用户自己停用的号」必须与「需要处理的号」分开：前者不是故障，混进去会
 * 催着用户去修一个他故意关掉的东西。
 */
const ALL_TIERS = [
  'realmUnavailable',
  'needsRelogin',
  'creditRestricted',
  'riskPaused',
  'disabled',
  'disabledByPanel',
  'manualDisabled',
  'expired',
  'unknown',
  'cooling',
  'neverSucceeded',
  'notLoaded',
  'online',
];

check(
  '全部细分档归到 4 组里（没有漏掉的档位）',
  ALL_TIERS.filter((t) => !AVAILABILITY_GROUPS.includes(availabilityGroup(t))),
  [],
);
check(
  '4 组都至少有一个档位映射过来（没有永远是 0 的死按钮）',
  AVAILABILITY_GROUPS.filter(
    (g) => !ALL_TIERS.some((t) => availabilityGroup(t) === g),
  ),
  [],
);
check('在线 → 可用', availabilityGroup('online'), 'usable');
check('版本不可用 → 需处理', availabilityGroup('realmUnavailable'), 'attention');
for (const flags of [{realm_unavailable: true}, {invalid_reason_code: 'realm_unavailable'}]) {
  const a = acct('a.json', 'u1', {...flags, disabled: true, manual_disabled: true, needs_relogin: true});
  check('关闭版本优先显示设置提示，保留原停用状态', [availabilityOf(a), a.disabled, a.manual_disabled],
    ['realmUnavailable', true, true]);
  check('上游暂时不可达也保留版本结论', availabilityOf(mergePoolStatus([a], null)[0]), 'realmUnavailable');
}
check('冷却中 → 冷却中', availabilityGroup('cooling'), 'cooling');
check(
  '用户自己摘的号 → 已停用（不是「需处理」：那是他故意的，不是故障）',
  [availabilityGroup('disabledByPanel'), availabilityGroup('manualDisabled')],
  ['stopped', 'stopped'],
);
check(
  '上游硬禁用 / 过期 / 一直失败 / 不在池里 / 状态未知 → 需处理',
  [
    availabilityGroup('disabled'),
    availabilityGroup('expired'),
    availabilityGroup('neverSucceeded'),
    availabilityGroup('notLoaded'),
    availabilityGroup('unknown'),
  ],
  Array(5).fill('attention'),
);
check(
  '4 组的文案键是字面量（可检索），且与组名一一对应',
  AVAILABILITY_GROUPS.map(availabilityGroupLabelKey),
  [
    'accounts.groupUsable',
    'accounts.groupAttention',
    'accounts.groupCooling',
    'accounts.groupStopped',
  ],
);

// issue #409：上游 /status 的 reset_at 是真实重置时刻，until 只是被
// soft_rate_max 截断的本地冷却。过滤与展示都必须认 reset_at。
const iso = (ms) => new Date(ms).toISOString();
const now = Date.now();
check(
  '本地 until 已过但上游 reset_at 未到 → 仍算模型受限',
  rateLimitedModels({uid: 'u', rate_limited_models: [
    {model: 'm', until: iso(now - 60_000), reset_at: iso(now + 3_600_000), reason: '6004'},
  ]}).map((x) => x.model),
  ['m'],
);
check(
  '两个时间都过了 → 不再显示受限',
  rateLimitedModels({uid: 'u', rate_limited_models: [
    {model: 'm', until: iso(now - 60_000), reset_at: iso(now - 30_000), reason: '6004'},
  ]}),
  [],
);
check(
  '恢复时刻取二者较晚者',
  modelLimitEnd({until: iso(now + 1_000), reset_at: iso(now + 9_000)}),
  now + 9_000,
);
check('没有可解析时间时返回 null', modelLimitEnd({}), null);

// issue #523：长期未活动只做弱提示，不能把正常空闲/任务号/已明确故障的号再标一遍。
const idleAgo = new Date(now - 8 * 24 * 3600 * 1000).toISOString();
check('成功过且 8 天无成功对话 → 长期未活动', isLongIdle({
  uid: 'u', file: 'a.json', in_pool: true, success_count: 5, last_success: idleAgo,
}), true);
check('7 天内有过成功对话 → 不标', isLongIdle({
  uid: 'u', file: 'a.json', in_pool: true, success_count: 5,
  last_success: new Date(now - 2 * 24 * 3600 * 1000).toISOString(),
}), false);
check('从未成功过 → 不标（已有 neverSucceeded 分档）', isLongIdle({
  uid: 'u', file: 'a.json', in_pool: true, success_count: 0, last_success: idleAgo,
}), false);
check('已需重登/禁用/冷却 → 不重复标', isLongIdle({
  uid: 'u', file: 'a.json', in_pool: true, success_count: 5, last_success: idleAgo,
  needs_relogin: true,
}), false);

console.log(failed ? `\n${failed} failed` : '\nall passed');
process.exit(failed ? 1 : 0);

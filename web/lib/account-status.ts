/**
 * 账号可用性的**单一判定来源**（账号页与首页共用）。
 *
 * 为什么要有这个模块：同一个账号，首页说「在线」、账号列表说「未加载」——
 * 用户看到的是一张自相矛盾的面板。根因是两页各算各的：
 *
 *   · 首页的健康快照直接用了 `expiryVisual()` 的 `label`，而那个分档描述的是
 *     **Token 有效期**（绿=还有很久），并不是「账号可用」。于是只要 token 没过期
 *     就显示「在线」，账号在不在上游池里、有没有被禁用冷却，一概没看。
 *   · 账号列表走的是另一套：合并上游池状态后按 禁用→过期→状态未知→冷却→
 *     一直失败→未加载→在线 的顺序判定。
 *
 * 同一个事实被两处独立推导，迟早会不一致（这次就是）。所以把「合并上游状态」
 * 与「判定可用性分档」都收在这里，两页只负责**各自怎么画**，不再各自判断。
 *
 * 注意分档顺序**不可随意调整**，它编码了优先级：
 *   realmUnavailable → disabled → expired → unknown → cooling → neverSucceeded → notLoaded → online
 * 例如「上游状态取不到」必须早于「不在池里」——否则会把「看不到上游」
 * 误报成「账号文件坏了」（这个误报曾经真实发生过，见下）。
 *
 * 文件下半部分是**跨分组聚合**用的纯逻辑（`accountGroups` / `tagGroup` /
 * `accountKey` / `interleave` / `poolTotals`）：仪表盘要把每个分组各取一份的
 * 账号合成一份「全部」的视图（上游 issue #94 问题 2），而合成的每一步都要走
 * `mergePoolStatus`，所以放在同一个模块里。
 *
 * ⚠️ 本模块**不得引入任何运行时 import**（只有 `import type`，编译后被抹掉）。
 * 这是仓库给「可在 Node 里直接测的前端逻辑」定的规矩：`web/lib/*.test.mjs`
 * 用 `node --experimental-strip-types` 直接 import `.ts` 源码，Node 的 ESM
 * 解析要求带扩展名，而仓库的 app 代码一律不写扩展名——一旦这里 import 了别的
 * 模块的**值**，测试就会以「找不到模块」失败，或者逼着全仓库改成 `.ts` 后缀。
 * 要复用别的模块的函数，就把那个模块也做成零运行时依赖的。
 */
import type {Account, CreditsMeta, UpstreamEndpoint, UpstreamStatus} from './types';

/** 账号当前的可用性分档 */
export type AvailabilityTier =
  | 'realmUnavailable'
  | 'disabled'
  /** 本面板主动临时禁用（issue #21）：文件名带 .disabled，上游不加载它 */
  | 'disabledByPanel'
  /** 上游手动停用位（issue #45）：还在池里、任务照常，只是不被选中转发 */
  | 'manualDisabled'
  /** 积分查询或刷新令牌连续收到认证拒绝，积分快照不可信 */
  | 'needsRelogin'
  | 'creditRestricted'
  | 'riskPaused'
  | 'expired'
  /** 本次读不到上游状态，运行时字段全部未知（`upstream.connected !== true`） */
  | 'unknown'
  | 'cooling'
  /** 有累计错误且从未成功过——上游对这类 4xx「只换号不罚」，状态看着正常却一直失败 */
  | 'neverSucceeded'
  /** 上游明确没加载它（不在池里，永远选不中） */
  | 'notLoaded'
  | 'online';

function poolUid(row: Record<string, unknown>): string {
  if (!row || typeof row !== 'object') return '';
  const raw = 'uid' in row ? row.uid : row.UID;
  if (typeof raw !== 'string' && !Number.isSafeInteger(raw)) return '';
  const uid = String(raw);
  const realm = 'realm' in row ? row.realm : row.Realm;
  if (uid.trim() !== uid || ('UID' in row && String(row.UID) !== uid)
      || (realm != null && (typeof realm !== 'string' || realm.trim() !== realm))
      || ('Realm' in row && realm !== row.Realm)) return '';
  const stamp = row.refresh_succeeded_at;
  if ('refresh_succeeded_at' in row && (typeof stamp !== 'number' || !Number.isSafeInteger(stamp)
      || stamp < 0 || stamp > 253402300799)) return '';
  return uid;
}

function completeCount(upstream: UpstreamStatus, rows: unknown[]): boolean {
  return !('total' in upstream) || upstream.total === rows.length;
}

/** #623 状态接口即使返回 HTTP 200 也可能未连接。不要显示上游原始错误或凭据。 */
export function upstreamStatusIssue(upstream: UpstreamStatus | null, accounts: Account[]): string | null {
  switch (upstream?.status_error) {
    case 'unauthorized': return 'accounts.upstreamUnauthorized';
    case 'not_found': return 'accounts.upstreamNotFound';
    case 'unreachable': return 'accounts.upstreamUnreachable';
    case 'timeout': return 'accounts.upstreamTimeout';
    case 'unavailable': return 'accounts.upstreamUnavailable';
    case 'invalid_response': return 'accounts.upstreamInvalidResponse';
    case 'incomplete': return 'accounts.upstreamIncomplete';
  }
  if (upstream?.connected !== true) return 'accounts.upstreamStatusFailed';
  if (!Array.isArray(upstream.accounts) || !completeCount(upstream, upstream.accounts)
      || upstream.accounts.some(row => !poolUid(row))) {
    return 'accounts.upstreamIncomplete';
  }
  return accounts.some(a => a.poolUnknown && a.poolSessionMismatch) ? 'accounts.upstreamSessionMismatch' : null;
}

/**
 * 把上游 `/status` 的账号池状态合并进本地账号列表。
 *
 * `poolKnown` 这层判断是必须的：上游连接失败时 `/status` 仍返回 200，只是
 * `connected:false` 且没有账号列表。若不看这个标记，池就是空的，于是**每个账号
 * 都被判成「不在池里」**——界面把「连不上上游」误报成「账号文件坏了」，
 * 而账号页有 30 秒心跳，任何一次抖动都会命中、30 秒后又自己恢复，用户会以为
 * 账号随机坏掉。故此时如实标成「未知」，而不是「未加载」。
 */
export function mergePoolStatus(
  accounts: Account[],
  upstream: UpstreamStatus | null,
): Account[] {
  // 空数组表示确认没有账号。缺少列表、格式错误或残缺的条目无法证明账号未入池。
  const pool = new Map<string, Map<string, Record<string, unknown>>>();
  const rows = upstream?.connected === true && Array.isArray(upstream.accounts) ? upstream.accounts : null;
  const ambiguous = new Set(rows && Array.isArray(upstream?.ambiguous_uids) ? upstream.ambiguous_uids : []);
  let poolKnown = rows !== null && upstream !== null && upstream.status_error !== 'incomplete'
    && completeCount(upstream, rows);
  for (const item of rows ?? []) {
    const uid = poolUid(item);
    if (!uid) {
      poolKnown = false;
      continue;
    }
    const realm = String(item.realm ?? item.Realm ?? '').trim();
    const versions = pool.get(uid) ?? new Map<string, Record<string, unknown>>();
    if (versions.has(realm)) ambiguous.add(uid);
    versions.set(realm, item);
    pool.set(uid, versions);
  }
  const files = new Map<string, number>();
  const matches = new Map<Record<string, unknown>, number>();
  const candidates = accounts.map((a) => {
    files.set(a.uid, (files.get(a.uid) ?? 0) + 1);
    const versions = pool.get(a.uid);
    // 存量上游不带版本时只接受唯一的那一项。不同版本、重名文件或重复的
    // 上游记录都不能用来判断当前文件已失效，也不能作为重新登录的目标。
    const p = versions?.get(a.realm ?? 'cn') ?? (versions?.size === 1 ? versions.get('') : undefined);
    const conflict = isAccountAmbiguous(a) || ambiguous.has(a.uid) || (versions && !p)
      || (p && 'enterprise_id' in p && String(p.enterprise_id ?? '') !== (a.enterprise_id ?? ''));
    const mismatch = p && typeof p.refresh_succeeded_at === 'number' && typeof a.refresh_succeeded_at === 'number'
      && p.refresh_succeeded_at !== a.refresh_succeeded_at;
    if (p && !conflict && !mismatch && !a.disabled_by_panel) matches.set(p, (matches.get(p) ?? 0) + 1);
    return {account: a, p, conflict, mismatch};
  });
  return candidates.map(({account, p, conflict, mismatch}) => {
    // 重试只以本次的两个时间戳为准，同一条网关状态不能分给两份文件。
    const a = {...account, poolSessionMismatch: false, requireCreditRevision: (files.get(account.uid) ?? 0) > 1};
    if (conflict || (p && !mismatch && !a.disabled_by_panel && (matches.get(p) ?? 0) > 1)) {
      return {
        ...a, invalid_reason_code: 'ambiguous_identity', in_pool: false, poolUnknown: false,
        checkin_supported: false, credits: null, creditRestricted: false, needs_relogin: false,
        disabled: null, disabled_reason: '', auth_status: null, manual_disabled: null, manual_reason: '',
        cooling: null, cool_reason: '', cool_remaining_sec: null, rate_limited_models: [],
        healthy: null, refresh_risk: null, success_count: null, err_total: null, in_flight: null,
      } satisfies Account;
    }
    if (a.disabled_by_panel) {
      // 刚改名的文件不接单。仅在能确认同一来源时保留保护信号，不继承运行中的余额。
      const paused: Account = {...a, in_pool: false, poolUnknown: false, credits: null};
      if (!p || mismatch || a.requireCreditRevision) return paused;
      if (p.realm_unavailable === true) {
        paused.realm_unavailable = true;
        paused.checkin_supported = false;
      }
      const risk = p.refresh_risk as Account['refresh_risk'];
      if (risk && !a.refresh_risk?.needs_review &&
          (risk.needs_review || risk.until > (a.refresh_risk?.until ?? 0))) paused.refresh_risk = risk;
      if (!isAccountBanned(a) && (p.disabled === true || p.cooling === true)) {
        const signal = {...a, auth_status: null, disabled_by_panel: false,
          disabled: p.disabled === true, disabled_reason: typeof p.disabled_reason === 'string' ? p.disabled_reason : '',
          cooling: p.cooling === true, cool_reason: typeof p.cool_reason === 'string' ? p.cool_reason : ''};
        if (signal.disabled) {
          paused.disabled = true;
          paused.disabled_reason = signal.disabled_reason;
        }
        const auth = authStatus(signal);
        if (auth && (!a.auth_status || auth === 'account_restricted')) paused.auth_status = auth;
      }
      return paused;
    }
    if (mismatch) {
      return {...a, in_pool: undefined, poolUnknown: true, poolSessionMismatch: true};
    }
    if (!p && !poolKnown) return {...a, in_pool: undefined, poolUnknown: true};
    // in_pool 由**本次这份上游快照**判定，而不是沿用后端那个标记：
    // 本页其余状态字段都取自这一份数据，若单独用另一时刻的标记，两者可能
    // 互相矛盾（它们是两次 /status 调用的结果）。没进池的账号保留本地字段
    // （含 invalid_reason），交给徽章如实展示。
    if (!p) return {...a, in_pool: false, poolUnknown: false};
    const reason = typeof p.disabled_reason === 'string' ? p.disabled_reason : '';
    return {
      ...a,
      ...(p.realm_unavailable === true ? {realm_unavailable: true, checkin_supported: false, credits: null} : {}),
      in_pool: true,
      poolUnknown: false,
      healthy: typeof p.healthy === 'boolean' ? p.healthy : null,
      disabled: typeof p.disabled === 'boolean' ? p.disabled : null,
      disabled_reason: reason,
      // 账号列表有短时缓存。不能把上一轮的认证结论覆盖到刚恢复的账号上。
      creditRestricted: creditQueryRestricted(a),
      auth_status: p.disabled === true && a.disabled === true && reason === (a.disabled_reason ?? '')
        ? a.auth_status : null,
      cool_reason: p.cooling === true && typeof p.cool_reason === 'string' ? p.cool_reason : '',
      // Go 的 omitempty 会省略 0 和空数组，缺少字段也要清掉旧计数和旧限流。
      success_count: typeof p.success_count === 'number' ? p.success_count : null,
      err_total: typeof p.err_total === 'number' ? p.err_total : null,
      last_success: typeof p.last_success === 'string' ? p.last_success : null,
      cool_remaining_sec: typeof p.cool_remaining_sec === 'number' && p.cool_remaining_sec > 0
        ? p.cool_remaining_sec : null,
      rate_limited_models: Array.isArray(p.rate_limited_models)
        ? p.rate_limited_models.filter((m) => typeof m?.model === 'string') : [],
      // 上游的手动停用状态位（issue #45）。取的是**这份快照**的值——用户点了
      // 停用后状态位由上游持有，本页靠心跳拿到新值；不取的话徽章要等下次整页
      // 刷新才更新，点了按钮看着没反应。
      refresh_risk: (p.refresh_risk as Account['refresh_risk']) ?? null,
      manual_disabled: typeof p.manual_disabled === 'boolean' ? p.manual_disabled : null,
      manual_reason: typeof p.manual_reason === 'string' ? p.manual_reason : '',
      in_flight: typeof p.in_flight === 'number' ? p.in_flight : null,
      cooling: typeof p.cooling === 'boolean' ? p.cooling : null,
      degrade_until: typeof p.degrade_until === 'string' ? p.degrade_until : null,
      consecutive_fails:
        typeof p.consecutive_fails === 'number' ? p.consecutive_fails : null,
      last_used: typeof p.last_used === 'number' ? p.last_used : null,
    } satisfies Account;
  });
}

/**
 * 该账号是否正被**连败降权**（上游 issue #114）。
 *
 * 为什么必须单独判：上游把降权计入 `cooling`（其 `entry.healthy()` 把 until /
 * breakerUntil / degradeUntil 三个截止取或），所以只读 `cooling` 分不出两类原因
 * 完全不同的情况 —— 限流退避（等一会儿就好）与连败降权（说明这个号在**持续失败**，
 * 该去看它到底为什么失败）。用户看到「冷却中」无从判断是该等还是该处理。
 *
 * 判据是「截止时间在未来」而不是「字段存在」：上游落盘/恢复都按惰性过滤，但前端
 * 拿到的可能是几十秒前的快照，字段还在、窗口已过。
 */
export function isDegraded(a: Account): boolean {
  const until = a.degrade_until;
  if (typeof until !== 'string' || !until) return false;
  const at = Date.parse(until);
  return Number.isFinite(at) && at > Date.now();
}

/**
 * 该账号是否正被**模型级**限流（6004）——账号在线、但某个模型暂时用不了。
 *
 * 为什么需要单独判（issue #43 的现场）：腾讯对单个模型的频率限制是**按模型**
 * 生效的，账号本身仍然健康、仍能被选中转发。用户的实际观察是「换个模型就能
 * 继续用」，但面板上那个账号显示「在线」，完全看不出「这个模型被限流了」——
 * 于是只能自己去 docker 里翻 state.json 才知道。
 *
 * 上游为此单独给了一本台账（`rate_limited_models`，其注释写明用途就是让运维
 * 看到「账号 A 的模型 X 还在限额中，预计 Z 时间恢复」），到期即从台账消失。
 *
 * **不能用 `cooling` 判**：那是账号级状态，模型级限流不会置位它。所以这里读台账，
 * 并且与 `isDegraded` 同一口径——以「截止时间是否在未来」为准，而不是「字段是否
 * 存在」：前端拿到的快照可能已经过时，字段还在、窗口早过了。
 */
export function rateLimitedModels(a: Account): {model: string; reason: string}[] {
  const rows = Array.isArray(a.rate_limited_models) ? a.rate_limited_models : [];
  const now = Date.now();
  return rows
    .filter((m) => {
      if (typeof m?.model !== 'string') return false;
      // 上游 /status 同时给两个时间（issue #409）：
      //   · until    —— 网关本地冷却截止，会被 soft_rate_max 截断；
      //   · reset_at —— 上游真实额度重置（未截断，通常远晚于 until）。
      // 模型要真正可用，必须**两个都过去**，所以判活跃取较晚者；只看到期时间
      // 会在本地冷却一到期就把「模型受限」藏起来，而实际上游还要几小时。
      const at = modelLimitEnd(m);
      return at !== null && at > now;
    })
    .map((m) => ({model: m.model, reason: String(m.reason ?? '')}));
}

/** 该模型恢复可用的时刻（毫秒）：取 `until` 与 `reset_at` 的较晚者；都不可解析返回 null。 */
export function modelLimitEnd(m: {until?: string; reset_at?: string}): number | null {
  const parse = (v?: string) => {
    if (typeof v !== 'string' || !v) return -Infinity;
    const at = Date.parse(v);
    return Number.isFinite(at) ? at : -Infinity;
  };
  const at = Math.max(parse(m.until), parse(m.reset_at));
  return at === -Infinity ? null : at;
}

/**
 * 展示用的**4 组**语义（P1-3）：把上面 9 个细分档收敛成用户一眼能扫过的 4 类。
 *
 * 为什么需要收敛：9 档的差别（面板停用 vs 上游手动停用、限流退避 vs 连败降权……）
 * 对**排查单个账号**有用，对「这一池子有没有问题」却是噪音——用户要的是「哪些号
 * 得我去管」。而且分档文案原先只挂在徽章的 hover 提示里，移动端没有 hover，
 * 等于状态信息不可见；收敛成 4 组之后就能摆成**可点的筛选项**，不再依赖 hover。
 *
 * 归组判据（刻意不按「严重程度」排，而按**该谁动手**分）：
 *
 *  · `usable`  —— 正常在线。用户不用管。
 *  · `cooling` —— 冷却中（含连败降权）。**该等**，除非降权（那说明号在持续失败）。
 *  · `stopped` —— 两种停用机制。这是**用户自己摘的号**，不是故障；归进「需处理」
 *    会催着他去修一个他故意关掉的东西。
 *  · `attention` —— 其余：上游硬禁用 / 令牌过期 / 一直失败 / 不在池里 / **状态未知**。
 *    都**得有人去查**。`unknown`（这次没取到上游状态）放这里是有意的：没有任何
 *    依据说这些号有问题，但「看不到上游」这件事本身就需要人去查，把它塞进
 *    `usable` 才是真的说谎（那等于说「一切正常」，而我们根本没看到）。
 */
export type AvailabilityGroup = 'usable' | 'attention' | 'cooling' | 'stopped';

/** 4 组的固定顺序（筛选项按这个顺序排：先正常、再要处理的、最后是用户自己关的） */
export const AVAILABILITY_GROUPS: readonly AvailabilityGroup[] = [
  'usable',
  'attention',
  'cooling',
  'stopped',
];

/** 细分档 → 展示分组 */
export function availabilityGroup(tier: AvailabilityTier): AvailabilityGroup {
  switch (tier) {
    case 'online':
      return 'usable';
    case 'cooling':
      return 'cooling';
    case 'disabledByPanel':
    case 'manualDisabled':
      return 'stopped';
    case 'disabled':
    case 'realmUnavailable':
    case 'creditRestricted':
    case 'riskPaused':
    case 'expired':
    case 'neverSucceeded':
    case 'notLoaded':
    case 'needsRelogin':
    case 'unknown':
      return 'attention';
  }
}

/**
 * 4 组的文案键。
 *
 * 写成 switch + 字面量（而不是 `` `accounts.group${…}` `` 拼出来）是为了**可检索**：
 * 拼出来的键在代码里搜不到，改文案时只能靠猜。同文件下面那些函数也是这个写法。
 */
export function availabilityGroupLabelKey(group: AvailabilityGroup): string {
  switch (group) {
    case 'usable':
      return 'accounts.groupUsable';
    case 'attention':
      return 'accounts.groupAttention';
    case 'cooling':
      return 'accounts.groupCooling';
    case 'stopped':
      return 'accounts.groupStopped';
  }
}

/** 只认服务端的结构化结论。旧版未提供时沿用原有判定。 */
export function isRealmUnavailable(a: Account): boolean {
  return a.realm_unavailable === true || a.invalid_reason_code === 'realm_unavailable';
}

export function isAccountAmbiguous(a: Account): boolean {
  return a.invalid_reason_code === 'ambiguous_identity';
}

/** #581 单次签到与批量签到分开。停用转发或关闭自动任务不妨碍手动单签。 */
export function canCheckin(a: Account, mode: 'single' | 'batch'): boolean {
  if (a.poolSessionMismatch || isRealmUnavailable(a) || isAccountAmbiguous(a) || a.checkin_supported === false || a.disabled || isAccountBanned(a) || sessionInvalid(a)
      || authCooling(a) || creditQueryRestricted(a) || a.is_expired) return false;
  if (mode === 'single' && !String(a.uid ?? '').trim()) return false;
  if (a.refresh_risk?.needs_review || (a.refresh_risk?.until ?? 0) * 1000 > Date.now()) return false;
  if (a.invalid_reason && !(a.disabled_by_panel && a.invalid_reason_code === 'panel_disabled')) {
    return false;
  }
  return mode === 'single' || !(a.skip_tasks || a.disabled_by_panel || a.manual_disabled);
}

/** 手动冷却借用 manual_disabled 防止签到提前恢复接单。仅在展示层区分这两种状态。
 *  原因由面板写入，不能用 cooling / until 推断：签到后它们可能已提前清空。 */
export function manualCoolingUntil(a: {manual_disabled?: unknown; manual_reason?: unknown}): number | null {
  if (a.manual_disabled !== true || typeof a.manual_reason !== 'string') return null;
  const match = /^手动冷却（到期 (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,6}))?(Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)）：/.exec(a.manual_reason);
  if (!match) return null;
  // Date.parse 可能把 2 月 31 日归到 3 月，拒绝这种无效标记。
  const wallTime = Date.parse(match[1] + 'Z');
  if (!Number.isFinite(wallTime) || new Date(wallTime).toISOString().slice(0, 19) !== match[1]) return null;
  const until = Date.parse(match[1] + match[3]) + Number(('0.' + (match[2] ?? '0'))) * 1000;
  return Number.isFinite(until) && until > Date.now() ? until : null;
}

/** 该账号的可用性分档（顺序即优先级，见模块注释）。 */
export function availabilityOf(a: Account): AvailabilityTier {
  // 版本恢复后继续显示原有停用或认证状态，不改写账号的状态位。
  if (isRealmUnavailable(a)) return 'realmUnavailable';
  if (isAccountAmbiguous(a)) return 'notLoaded';
  // 面板主动停用要**先于**其它判定：这类账号必然不在池里（上游不加载它），
  // 若不先判就会落到 notLoaded，显示成「未加载 / 账号文件可能有问题」——
  // 而它其实是用户自己刚点的「停用」，看着像故障（实测会在界面上造成这种误导）。
  if (a.disabled_by_panel) return 'disabledByPanel';
  const timedHold = manualCoolingUntil(a);
  // 限制不能靠重登解除。人工停用也不能因为一次认证失败被拉进恢复队列。
  if (!isAccountBanned(a)) {
    if (a.manual_disabled === true && !timedHold) return 'manualDisabled';
    if (!a.disabled && creditQueryRestricted(a)) return 'creditRestricted';
    if (sessionInvalid(a)) return 'needsRelogin';
  }
  if (a.disabled === true) return 'disabled';
  // 「看不到上游」必须早于「不在池里」，以免误报账号文件损坏。
  if (a.poolUnknown) return 'unknown';
  if (a.refresh_risk?.needs_review || (a.refresh_risk?.until ?? 0) * 1000 > Date.now()) return 'riskPaused';
  if (a.is_expired) return 'expired';
  if (a.cooling || timedHold) return 'cooling';
  // 判据用 success_count 而不是 last_success：后者是 Go 的 time.Time 配
  // omitempty，而 omitempty 对结构体类型**不生效**——从未成功过的账号会序列化成
  // "0001-01-01T00:00:00Z"，在 JS 里是**真值**，判空永远不命中（实测确认）。
  // success_count 是 int64，omitempty 生效，0 时整个键都不出现。
  const errs = typeof a.err_total === 'number' ? a.err_total : 0;
  const oks = typeof a.success_count === 'number' ? a.success_count : 0;
  if (errs > 0 && oks === 0) return 'neverSucceeded';
  if (a.in_pool === false) return 'notLoaded';
  return 'online';
}

/** 余额查询单独受限时，/accounts 不会给上游设置 disabled 位。 */
export function creditQueryRestricted(a: Account) {
  return a.creditRestricted === true || (a.auth_status === 'account_restricted'
    && !a.disabled && !a.disabled_reason);
}

/** 两个请求可能跨过一次重登或凭证刷新。旧服务两边都没有版本，仍按原方式合并。 */
export function creditMatchesAccount(a: Account, meta?: CreditsMeta): boolean {
  if (a.poolSessionMismatch || isAccountAmbiguous(a)) return false;
  if (meta?.account_revision === undefined) return !a.requireCreditRevision;
  return !!meta.account_revision && meta.account_revision === a.account_revision;
}

/** 仪表盘的余额表独立于账号列表，旧的余额和受限标记必须一起作废。 */
export function withCreditStatus<T extends Account>(a: T, meta?: CreditsMeta): T & {creditRevisionMismatch?: boolean} {
  if (!creditMatchesAccount(a, meta)) return {...a, creditRevisionMismatch: true};
  return meta?.auth_status === 'account_restricted' ? {...a, creditRestricted: true} : a;
}

/** 旧上游只给已禁用账号固定短原因。单独的 401 / 11140 都不足以定性。 */
function authStatus(a?: Account): Account['auth_status'] {
  if (!a) return null;
  if (a.disabled_by_panel && a.auth_status && !creditQueryRestricted(a)) return a.auth_status;
  if (!a.disabled && !a.cooling) return null;
  // 独立分组在冷却期间给出固定认证原因，其他限流和网络错误不进入重登队列。
  const reason = String((a.disabled ? a.disabled_reason : a.cool_reason) || '').trim();
  if (/11128|11-128|channel check|渠道校验/i.test(reason)) return null;
  if ((a.disabled && a.auth_status === 'account_restricted') || a.auth_status === 'token_revoked'
      || a.auth_status === 'token_expired' || a.auth_status === 'session_dead'
      || a.auth_status === 'auth_rejected') return a.auth_status;
  if (a.disabled && (/账号存在异常行为|已被限制使用|账[号户]访问受限|安全策略限制.{0,32}无法访问|account restricted by upstream/i.test(reason)
      || (/\b11140\b/.test(reason) && /request illegal|account banned/i.test(reason)))) {
    return 'account_restricted';
  }
  if (/^401 token revoked\b/i.test(reason)) return 'token_revoked';
  if (/^401 token expired\b/i.test(reason)) return 'token_expired';
  if (/^12153 session dead\b/i.test(reason)) return 'session_dead';
  if (/^401 auth rejected\b/i.test(reason)) return 'auth_rejected';
  return null;
}

export function isAccountBanned(a?: Account): boolean {
  return authStatus(a) === 'account_restricted';
}

function policyRestricted(a?: Account): boolean {
  return isAccountBanned(a) && !/11140|账号存在异常行为|已被限制使用/.test(a?.disabled_reason || '');
}

/** 一次认证拒绝可触发临时暂停，不能据此断定凭证已失效。 */
function authCooling(a?: Account): boolean {
  return !!a?.cooling && !a.disabled && authStatus(a) === 'auth_rejected';
}

/** 令牌日期不能证明服务端会话仍有效。停用中的账号也不应展示已作废的余额。 */
export function sessionInvalid(a: Account): boolean {
  if (isRealmUnavailable(a) || isAccountAmbiguous(a)) return false;
  const status = authStatus(a);
  if (status === 'account_restricted' || (!a.disabled && creditQueryRestricted(a))) return false;
  return a.needs_relogin === true || (status != null && !authCooling(a));
}

/** 长期未活动阈值（#523）：只做弱提示，不参与可用性分档、不自动禁用。 */
const LONG_IDLE_MS = 7 * 24 * 60 * 60 * 1000;

/**
 * 是否「长期没有成功对话」。
 *
 * 为什么只做弱提示：`last_success` / `success_count` 只统计 chat，签到、旅行、
 * 活跃上报这些任务成功不会刷新它；一个只跑任务的账号看起来也会「长期未活动」。
 * 因此不能据此判失效，更不能自动禁用——只在账号行尾给一个可用「刷新积分」验证
 * 的提示。`needs_relogin` / 禁用 / 冷却 / 未加载等状态已经有更明确的徽章，这里不重复。
 */
export function isLongIdle(a: Account): boolean {
  if (isRealmUnavailable(a) || a.needs_relogin === true || a.disabled === true || a.manual_disabled === true
      || a.cooling === true || a.is_expired === true || a.in_pool === false) {
    return false;
  }
  const oks = typeof a.success_count === 'number' ? a.success_count : 0;
  if (oks <= 0) return false;
  const last = Date.parse(a.last_success || '');
  if (!Number.isFinite(last)) return false;
  return Date.now() - last > LONG_IDLE_MS;
}

export function needsRelogin(a: Account): boolean {
  return availabilityOf(a) === 'needsRelogin';
}

export function disabledReasonText(a: Account): string {
  const reason = String(a.disabled_reason || '');
  return isAccountBanned(a) ? reason.replace(/,?\s*re-login required\.?/gi, '') : reason;
}

/** 单号刷新返回 null 时丢弃旧的实时值，其他账号保持不变。 */
export function updateLiveCredits(
  received: Record<string, number | null>,
  previous: Record<string, number> = {},
): Record<string, number> {
  return Object.fromEntries(
    Object.entries({...previous, ...received}).filter(
      (entry): entry is [string, number] => typeof entry[1] === 'number' && Number.isFinite(entry[1]),
    ),
  );
}

/** 一个 uid 可在不同分组使用不同账单，先按来源读取，再按 uid 去重。 */
export function groupCreditKey(gid: number | null, uid: string) {
  return `${gid ?? 'default'}:${uid}`;
}

type CreditAccount = Account & {creditKey?: string; creditRevisionMismatch?: boolean};

// 即使限制状态优先显示、不能通过重登解除，已标为失效的旧会话余额仍须作废。
function staleBalance(a: Account) {
  return a.poolSessionMismatch === true || isAccountAmbiguous(a) || a.needs_relogin === true || sessionInvalid(a) || authCooling(a) || creditQueryRestricted(a)
    || (isRealmUnavailable(a) && authStatus(a) != null);
}

/** 认证失效后，之前成功查到的余额也必须作废。 */
export function accountBalance(a: CreditAccount, live: Record<string, number>) {
  if (staleBalance(a)) return null;
  // 版本已关闭时页面早先取得的实时结果不再适用，只保留该账号自身的快照。
  if (isRealmUnavailable(a) || a.creditRevisionMismatch) return a.credits;
  const value = live[a.creditKey ?? a.uid];
  return Number.isFinite(value) ? value : a.credits;
}

/** 同一 uid 跨组只算一次；优先用可用分组的实时值，再回退到该组的快照。 */
export function partitionCredits(accounts: readonly CreditAccount[], live: Record<string, number>) {
  const unique = new Map<string, CreditAccount>();
  const isUsable = (a: Account) => {
    const tier = availabilityOf(a);
    // 临时冷却不使余额失效；保护暂停、禁用等仍由分档优先排除。
    return (tier === 'online' && a.healthy !== false)
      || (tier === 'cooling' && a.in_pool !== false && !authCooling(a));
  };
  function balanceQuality(a: CreditAccount) {
    if (staleBalance(a)) return 0;
    if (!isRealmUnavailable(a) && !a.creditRevisionMismatch && Number.isFinite(live[a.creditKey ?? a.uid])) return 2;
    return Number.isFinite(a.credits) ? 1 : 0;
  }
  for (const a of accounts) {
    const prev = unique.get(a.uid);
    if (!prev || (isUsable(a) !== isUsable(prev) ? isUsable(a) : balanceQuality(a) > balanceQuality(prev))) {
      unique.set(a.uid, a);
    }
  }
  let available = 0, unavailable = 0, known = 0, unknown = 0;
  const usableAccounts: CreditAccount[] = [];
  for (const a of unique.values()) {
    const usable = isUsable(a);
    if (usable) usableAccounts.push(a);
    const balance = accountBalance(a, live);
    if (typeof balance !== 'number' || !Number.isFinite(balance)) { unknown += 1; continue; }
    known += 1;
    if (usable) available += balance;
    else unavailable += balance;
  }
  return {available, unavailable, total: available + unavailable, known, unknown, usableAccounts};
}

export function availabilityLabelKey(tier: AvailabilityTier, a?: Account): string {
  switch (tier) {
    case 'realmUnavailable':
      return 'accounts.badgeRealmUnavailable';
    case 'disabled':
      if (policyRestricted(a)) return 'accounts.badgeRestricted';
      return isAccountBanned(a) ? 'accounts.badgeBanned' : 'accounts.badgeDisabled';
    case 'disabledByPanel':
      return 'accounts.badgeDisabledByPanel';
    case 'manualDisabled':
      return 'accounts.badgeManualDisabled';
    case 'creditRestricted':
      return 'accounts.badgeCreditRestricted';
    case 'needsRelogin':
      switch (authStatus(a)) {
        case 'token_revoked': return 'accounts.badgeRevoked';
        case 'token_expired': return 'accounts.badgeTokenExpired';
        default: return 'accounts.badgeNeedsRelogin';
      }
    case 'riskPaused':
      return a?.refresh_risk?.needs_review ? 'risk.review' : 'risk.paused';
    case 'expired':
      return 'accounts.badgeExpired';
    case 'unknown':
      return 'accounts.badgeUnknown';
    case 'cooling':
      if (authCooling(a)) return 'accounts.badgeAuthCooling';
      // 降权与限流退避在上游同属 cooling（口径如此），但含义差很多：前者是
      // 「这个号连续失败已达阈值」，后者是「等一会儿就好」。分开说，用户才知道
      // 该干等还是该去查这个号为什么一直失败。传了账号才分得出来。
      return a && isDegraded(a) ? 'accounts.badgeDegraded' : 'accounts.badgeCooling';
    case 'neverSucceeded':
      return 'accounts.badgeNeverSucceeded';
    case 'notLoaded':
      return 'accounts.badgeNotLoaded';
    case 'online':
      return 'accounts.badgeOnline';
  }
}

/** 需要解释「为什么是这个状态」时对应的提示键；没有可解释的返回 null。 */
export function availabilityTitleKey(tier: AvailabilityTier, a?: Account): string | null {
  switch (tier) {
    case 'realmUnavailable':
      return 'accounts.realmUnavailableTitle';
    case 'creditRestricted':
      return 'accounts.creditRestrictedTitle';
    case 'cooling':
      return authCooling(a) ? 'accounts.badgeAuthCoolingTitle' : null;
    case 'unknown':
      return a?.poolSessionMismatch ? 'accounts.upstreamSessionMismatch' : 'accounts.badgeUnknownTitle';
    case 'neverSucceeded':
      return 'accounts.badgeNeverSucceededTitle';
    case 'notLoaded':
      return 'accounts.badgeNotLoadedTitle';
    // 两种停用机制的差别（任务停不停）用户看不出来，必须写清——否则他会以为
    // 点了「停用」签到也停了，或者反过来以为积分还在涨。
    case 'disabledByPanel':
    case 'manualDisabled':
      if (a && isAccountBanned(a)) return availabilityTitleKey('disabled', a);
      if (a && creditQueryRestricted(a)) return 'accounts.creditRestrictedTitle';
      if (a && sessionInvalid(a)) return availabilityTitleKey('needsRelogin', a);
      return tier === 'disabledByPanel' ? 'accounts.badgeDisabledByPanelTitle' : 'accounts.badgeManualDisabledTitle';
    case 'needsRelogin':
      switch (authStatus(a)) {
        case 'token_revoked': return 'logs.hintRevoked';
        case 'token_expired': return 'logs.hintExpired';
        case 'session_dead':
        case 'auth_rejected': return 'logs.hintSession';
        default: return 'accounts.badgeNeedsReloginTitle';
      }
    case 'riskPaused':
      return 'risk.recovery';
    case 'disabled':
      if (policyRestricted(a)) return 'logs.hintRestricted';
      return isAccountBanned(a) ? 'accounts.bannedHint' : 'accounts.badgeDisabledTitle';
    default:
      return null;
  }
}

/** 分档对应的文字颜色（给不用 Badge 的地方，如首页快照卡片）。 */
export function availabilityClass(tier: AvailabilityTier): string {
  switch (tier) {
    case 'disabled':
    case 'expired':
      return 'text-red-600 dark:text-red-400';
    // 主动停用是**用户自己的选择**，用中性灰而不是告警红——
    // 它不是故障，标红会让人以为出了问题。
    case 'disabledByPanel':
    case 'manualDisabled':
      return 'text-muted-foreground';
    case 'unknown':
      return 'text-muted-foreground';
    case 'cooling':
    case 'realmUnavailable':
    case 'creditRestricted':
    case 'riskPaused':
      return 'text-amber-600 dark:text-amber-400';
    case 'neverSucceeded':
    case 'notLoaded':
    case 'needsRelogin':
      return 'text-rose-600 dark:text-rose-400';
    case 'online':
      return 'text-emerald-600 dark:text-emerald-400';
  }
}

/* ──────────────────────────────────────────────────────────────
 * 跨分组聚合（仪表盘「全部」视图）
 *
 * 仪表盘原先只取默认分组（`accountApi.list()` 不传 upstreamId，后端
 * `routers/accounts.py::_group(None)` 就是默认分组），于是有多个分组时首页
 * 只报 1/N 个池子。而那个数**看起来完全正常**——数字合理、图表正常，用户
 * 不会怀疑，也永远不会自己变对（上游 issue #94 问题 2）。这比「加载中显示 0」
 * 严重：前者是延迟，后者是错误。
 *
 * 修法是逐组各取一份再合并。合并本身有几处容易写错，所以和 `mergePoolStatus`
 * 放在一起、由 `account-status.test.mjs` 直接测真实实现：
 *
 *  1. **`file` 只在分组内唯一**。两个分组可以有同名账号文件（`sub2api.json`
 *     这类是扫码登录的默认文件名）。合并后若还拿 `a.file` 当 React key，两条
 *     会撞成一个——列表少一条，或者状态串到别的号上，而两种都不会报错。
 *  2. **池状态必须逐组合并**（`tagGroup` 就是干这个的）。`mergePoolStatus` 是把
 *     「**这一份** /status 快照」并到「**这一份**账号列表」上的；若先跨组拼账号、
 *     再拿某一组的 /status 去并，其余组的账号会因为「不在这份池里」被整批判成
 *     `notLoaded`——那正是本模块开头记着的那个 P0 级误报。
 *  3. **没有账号目录的分组不该被取数**。后端对这类分组的账号接口直接 409
 *     （`routers/accounts.py::_require_dir`），列表接口给空数组。它们本来就没有
 *     账号，纳进来只会多出几个必然失败的请求，还会让「共 N 个分组」这个数虚高。
 * ────────────────────────────────────────────────────────────── */

/** 账号 + 它属于哪个分组 */
export interface GroupedAccount extends Account {
  group: {id: number | null; name: string};
  creditKey: string;
}

/** 一个分组的取数结果（成功与失败都在这里；失败时 accounts 为空、error 有值） */
export interface GroupSlice {
  /** 分组 id；null = 默认分组（与后端 `upstreamsvc.DEFAULT_ID` 一致） */
  gid: number | null;
  /** 分组名。多于一个分组时，界面靠它标注「这条账号属于哪个池」 */
  name: string;
  /** 该组的账号：已合并**该组**的池状态、已打上分组标记 */
  accounts: GroupedAccount[];
  /** 与默认组同址、使用独立目录时，面板保存的本组开关。 */
  localSingle?: boolean;
  /** 该组的池状态；没取到为 null */
  upstream: UpstreamStatus | null;
  /** 该组取数失败的原因；成功为 null */
  error: unknown;
}

/**
 * 该在哪些分组上取账号数：只取**配了本地账号目录**的。
 *
 * 默认分组永远有目录（部署时的 `WB_AUTH_DIR`，见 `upstreamsvc.default_upstream`）；
 * 其余分组没配目录 = 只做密钥转发，一个账号都没有，而且它的账号接口会 409。
 */
export function accountGroups(groups: readonly UpstreamEndpoint[]): UpstreamEndpoint[] {
  return groups.filter((g) => String(g.auth_dir ?? '').trim() !== '');
}

/**
 * 把**一组**的账号与**它自己的**池状态合并，并打上分组标记。
 *
 * 参数刻意是「一组的账号 + 一组的 /status」：跨组混用会把别的组的账号判成
 * 「不在池里」（见上方第 2 条）。
 */
export function tagGroup(
  accounts: readonly Account[],
  upstream: UpstreamStatus | null,
  gid: number | null,
  name: string,
): GroupedAccount[] {
  return mergePoolStatus(accounts as Account[], upstream)
    .map((a) => ({...a, group: {id: gid, name}, creditKey: groupCreditKey(gid, a.uid)}));
}

/**
 * React key。**必须带分组**。
 *
 * `file` 只在分组内唯一：两个分组里的 `sub2api.json` 是两个不同的账号。
 * 只用文件名当 key，React 会把它们当成同一条——表现是列表少一条、或者某条的
 * 状态串到另一条上，而两种都不会报错。
 */
export function accountKey(a: GroupedAccount): string {
  return `${a.group.id ?? 'default'}:${a.file}`;
}

/**
 * 交错取各组的下一个账号（第 1 组第 1 条 → 第 2 组第 1 条 → … → 第 1 组第 2 条）。
 *
 * 首页快照只画前 9 条（P1-7 记录了这个硬截断）。若按「一组接一组」平铺，默认
 * 分组的 9 个账号会把格子占满，其余分组的问题一条都看不到——而「覆盖所有分组」
 * 正是这次要修的东西。交错之后每个分组都有代表，截断也不会把某一组整个吞掉。
 */
export function interleave(slices: readonly GroupSlice[]): GroupedAccount[] {
  const out: GroupedAccount[] = [];
  const longest = slices.reduce((m, s) => Math.max(m, s.accounts.length), 0);
  for (let i = 0; i < longest; i += 1) {
    for (const s of slices) {
      const a = s.accounts[i];
      if (a) out.push(a);
    }
  }
  return out;
}

/**
 * 该组里「连败降权」的账号数（只数当前版本，与卡片、快照同口径）。
 *
 * 为什么要单独数（上游 issue #114）：**上游把降权并进 `cooling`**，所以
 * `realm_totals` 里的「冷却中」是个混数——既有等一会儿就好的限流退避，也有
 * 「这个号在持续失败」的降权。面板只显示混数时用户看不出降权的存在（反馈原话：
 * 「降权统计这里根本不统计」）。从账号明细单独数一份，与上游口径不冲突：
 * 它只是把 `cooling` 里降权的那一部分显式化。
 *
 * 参数是**一个分组的切片**而不是全量账号：面板改成「每个分组一块」之后，这一格
 * 必须只数本组，否则每块都会显示全池的降权数（看起来像「四个分组各自都降权了
 * 同样多个号」）。
 */
export function degradedCount(slice: GroupSlice, realm: string): number {
  return slice.accounts.filter((a) => (a.realm ?? 'cn') === realm && isDegraded(a)).length;
}

/** 「反代上游」面板里一个分组那一块的池计数 */
export interface PoolTotals {
  total: number;
  healthy: number;
  cooling: number;
  disabled: number;
  /** 拿到了可用的计数（无论来自 realm_totals 还是顶层汇总） */
  known: boolean;
  /** 只能拿到顶层汇总（含两个版本），界面需标注 */
  globalOnly: boolean;
}

/**
 * 一个分组的池计数。
 *
 * 优先用上游按版本分好的 `realm_totals[realm]`——口径与上游状态机完全一致，
 * 也不用我们去猜 `healthy` 该怎么算（曾经从账号明细里自己数，而明细里根本
 * 没有这个字段，布尔转换恒为 false，面板因此全显示 0）。
 *
 * 老版本上游没给 realm_totals 时退回顶层汇总，并标 `globalOnly`：那时它是
 * 两个版本的**合计**，界面必须说明，否则切到国际版会看到两个版本加起来的数。
 *
 * ⚠️ 这里是**一个分组**的口径，刻意不做跨组求和：两个分组可以指向同一套上游
 * 实例（新建分组时地址默认沿用默认分组的），求和会把同一套实例数两遍。
 */
export function poolTotals(upstream: UpstreamStatus | null, realm: string): PoolTotals {
  const perRealm = upstream?.realm_totals?.[realm];
  // 配套网关在汇总中先计 manual_disabled。仅移动已确认的对应行，保持总数与健康数不变。
  const rows = upstream?.accounts;
  const holds = upstream?.connected && Array.isArray(rows) && completeCount(upstream, rows)
    ? rows.filter(row => poolUid(row) && (!perRealm || (row.realm ?? row.Realm) === realm)
      && !row.disabled && !row.realm_unavailable && manualCoolingUntil(row)).length : 0;
  const timed = Math.min(holds, perRealm?.disabled ?? upstream?.disabled ?? 0);
  if (perRealm) {
    return {
      total: perRealm.total,
      healthy: perRealm.healthy,
      cooling: perRealm.cooling + timed,
      disabled: perRealm.disabled - timed,
      known: true,
      globalOnly: false,
    };
  }
  const hasTop = typeof upstream?.total === 'number';
  return {
    total: upstream?.total ?? 0,
    healthy: upstream?.healthy ?? 0,
    cooling: (upstream?.cooling ?? 0) + timed,
    disabled: (upstream?.disabled ?? 0) - timed,
    known: hasTop,
    globalOnly: hasTop,
  };
}


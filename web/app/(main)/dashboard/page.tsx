'use client';

import {useEffect, useMemo, useState} from 'react';
import type {ReactNode} from 'react';
import Link from 'next/link';
import {Users, CircleCheck, TriangleAlert, Activity, Server, Coins, ChevronRight} from 'lucide-react';
import {
  Area,
  AreaChart,
  Bar,
  CartesianGrid,
  ComposedChart,
  Legend,
  Line,
  LineChart,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import {useHeartbeat} from '@/lib/use-heartbeat';
import {useAsyncAll} from '@/lib/use-async-data';
import {collectScopedExpiries, upcomingExpiries} from '@/lib/dashboard-credits';
import {flowSeries, flowAxis, flowTop as niceFlowTop, flowBars as toFlowBars} from '@/lib/credits-flow-chart';
import {
  getCreditsChartType,
  watchExpiryDailyGroup,
  groupExpiriesByDay,
  setCreditsChartType,
  type CreditsChartType,
} from '@/lib/display-prefs';
import {accountApi, statsApi, upstreamApi, upstreamsApi} from '@/lib/api';
import {useRealm} from '@/lib/realm-context';
import type {
  CreditsFlow,
  CreditsMeta,
  StatsSummary,
  UsagePoint,
} from '@/lib/types';
import {
  expiryBarPercent,
  expiryVisual,
  fmtCompact,
  fmtCreditAmount,
  fmtCreditDetail,
  fmtDate,
  fmtDateTime,
  fmtNumber,
  fmtRemain,
} from '@/lib/format';
import {
  accountBalance,
  accountGroups,
  accountKey,
  availabilityLabelKey,
  availabilityTitleKey,
  availabilityClass,
  availabilityOf,
  degradedCount,
  groupCreditKey,
  interleave,
  isRealmUnavailable,
  poolTotals,
  partitionCredits,
  sessionInvalid,
  tagGroup,
  updateLiveCredits,
  upstreamStatusIssue,
  withCreditStatus,
  type AvailabilityTier,
  type GroupedAccount,
  type GroupSlice,
} from '@/lib/account-status';
import {cn} from '@/lib/utils';
import {PageHeader} from '@/components/common/layout/PageHeader';
import {StatCard, type StatTone} from '@/components/common/layout/StatCard';
import {CreditCountdown} from '@/components/common/accounts/CreditCountdown';
import {SingleAccountSummary} from '@/components/common/settings/SingleAccountField';
import {EmptyState} from '@/components/common/layout/EmptyState';
import {LoadError} from '@/components/common/states/LoadError';
import {SkeletonBar} from '@/components/common/states/SkeletonBar';
import {Badge} from '@/components/ui/badge';
import {Button} from '@/components/ui/button';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {useT} from '@/lib/i18n/provider';

/**
 * 取数完成前的空值。
 *
 * 必须是模块级的同一份：写成 `values.daily ?? []` 的话，每次渲染都会新建一个
 * 数组，而它们要进下游 useMemo 的依赖——依赖每帧都变，那几个 memo 就等于没写。
 * 共享只读常量才稳定。
 */
const EMPTY_POINTS: UsagePoint[] = [];
const EMPTY_CREDITS: Record<string, CreditsMeta> = {};
const EMPTY_LIVE_CREDITS: Record<string, number> = {};
const EMPTY_SLICES: GroupSlice[] = [];

/** 积分收支的取数前空值（理由同 EMPTY_POINTS：必须是稳定引用） */
const EMPTY_FLOW: CreditsFlow = {
  days: 0,
  from: '',
  to: '',
  today: {income: 0, expense: 0, net: 0},
  week: {income: 0, expense: 0, net: 0},
  total: {income: 0, expense: 0, net: 0},
  daily: [],
};

/**
 * 取回**全部分组**的账号与池状态。
 *
 * 为什么是「全部」：`accountApi.list()` / `upstreamApi.status()` 不传分组时，
 * 后端 `routers/accounts.py::_group(None)` 给的就是**默认分组**。首页原先正是
 * 这么调的，于是有多个分组时它只报 1/N 个池子——而那个数看起来完全正常，
 * 用户不会怀疑，也永远不会自己变对（上游 issue #94 问题 2）。
 * 「加载中显示 0」是延迟，「加载完了显示错的数」是错误。
 *
 * 三条容易写错的地方：
 *
 *  1. **分组清单必须在这一份里一起取**，不能放在另一个 hook 里再从这里读。
 *     两个 hook 之间没有先后关系：本函数先跑完时清单还是空的，而它**不会**
 *     因为清单后到而重跑——那就静默退化成「只报默认分组」，正是要修的毛病。
 *  2. **逐组独立成败**。某个分组的上游没单独部署（issue #94 的现场就是这样）
 *     不该让整页变成错误态——那样用户连另外几组都看不到，反而更糟。失败的那几组
 *     连同原因一起带回界面，由界面如实说明「这几个分组没算进来」。
 *  3. **全部失败才抛**。一个分组都没取到 = 这份数据不存在，必须让 useAsyncAll
 *     记一笔失败；若把失败吞成空数组，「取不到」会被渲染成「暂无账号」——
 *     同一类坑在统计页已经踩过一次（见 `test_stats_keeps_upstream_out_of_the_main_group`）。
 */
async function loadPoolSnapshot(): Promise<GroupSlice[]> {
  const {items} = await upstreamsApi.list();
  const targets = accountGroups(items ?? []);
  const settled = await Promise.allSettled(
    targets.map(async (g): Promise<GroupSlice> => {
      const gid = g.id ?? null;
      const localSingle = g.local_group_pool ? g.local_single_account === true : undefined;
      // 账号与池状态一起取：两者必须来自**同一个分组**，否则会把别的组的账号
      // 标成在线 / 未加载（见 account-status 的模块注释）。
      const [acc, up] = await Promise.allSettled([
        accountApi.list(gid),
        upstreamApi.status(gid),
      ]);
      // 池状态取不到只让这一组的**状态**变成「未知」，账号数仍然算数——
      // 所以只有账号取不到才算「这一组没取到」。
      const upstream = up.status === 'fulfilled' ? up.value : null;
      if (acc.status === 'rejected') {
        // 账号没取到 → 这一组不参与统计。但池状态**若取到了就留着**：面板照常
        // 显示这一组的连接状态与池计数，比笼统的「未获取到上游状态」有用得多
        // ——上游其实是好的，坏的是账号列表这一路。丢掉它会让用户跑去查上游
        // 连接，方向是错的。（实测确认过：丢了之后面板会把「上游正常、账号接口
        // 失败」说成「未获取到上游状态」。）
        return {gid, name: g.name, accounts: [], upstream, localSingle, error: acc.reason};
      }
      return {
        gid,
        name: g.name,
        accounts: tagGroup(acc.value.accounts ?? [], upstream, gid, g.name),
        localSingle,
        upstream,
        error: null,
      };
    }),
  );
  const slices: GroupSlice[] = settled.map((r, i) => (
    r.status === 'fulfilled' ? r.value : {
      gid: targets[i].id ?? null,
      name: targets[i].name,
      accounts: [],
      upstream: null,
      error: r.reason,
    }
  ));
  if (slices.length && slices.every((s) => s.error)) throw slices[0].error;
  return slices;
}

/**
 * 取回**全部分组**的实时积分。
 *
 * 与 `loadPoolSnapshot` 同因按分组扇出：`refresh-credits` 是**分组接口**，
 * 后端按该分组的账号目录逐个查腾讯，只调一次就只能刷到默认分组。
 *
 * 同一 uid 在不同分组可能对应不同账单。余额与到期明细要随分组读取，汇总时再去重。
 *
 * 分组清单在这里再取一次（与上面各取一次）。多一次请求是有意的：两个取数函数
 * 的失败域必须独立（useAsyncAll 逐项独立成败），共用一份清单会让「清单取不到」
 * 同时打掉账号与积分两块，而它们本来可以各自承担。代价是一次本地读库。
 */
async function loadGroupCredits() {
  const {items} = await upstreamsApi.list();
  const targets = accountGroups(items ?? []);
  const settled = await Promise.allSettled(
    targets.map((g) => accountApi.refreshCredits(false, g.id ?? null)),
  );
  const credits: Record<string, number> = {};
  const meta: Record<string, CreditsMeta> = {};
  let failedGroups = 0;
  let failedAccounts = 0;
  for (const [i, result] of settled.entries()) {
    if (result.status === 'rejected') {
      if (++failedGroups === targets.length) throw result.reason;
      continue;
    }
    const gid = targets[i].id ?? null;
    failedAccounts += result.value.failed?.length ?? 0;
    const balances = updateLiveCredits(result.value.credits);
    for (const [uid, amount] of Object.entries(balances)) {
      const key = groupCreditKey(gid, uid);
      credits[key] = amount;
    }
    for (const [uid, detail] of Object.entries(result.value.meta ?? {})) {
      if (Object.hasOwn(balances, uid) || detail?.auth_status === 'account_restricted') {
        meta[groupCreditKey(gid, uid)] = detail;
      }
    }
  }
  return {credits, meta, partialFailure: failedGroups > 0 || failedAccounts > 0};
}

export default function DashboardPage() {
  const {realm, label: realmName} = useRealm();
  const t = useT();

  /**
   * 首屏的 3 份数据一次并发取回，成败逐项独立。
   *
   * 依赖是 realm：切换版本后**必须重取**——两个版本的账号池不同，credits 也
   * 不能混。useAsyncAll 在依赖变化时会连同旧数据一起清掉，否则会出现
   * 「标题已经写着国际版、卡片上还是国内版的数字」。
   *
   * 账号与池状态合成一份（`pool`）而不是分成两个字段：它们**逐组配对**才有
   * 意义（拿 A 组的账号配 B 组的池状态会把整组标错），合成一份就不可能配错。
   *
   * 加载态 / 失败态 / 是否正在刷新也由它给出，本页不再自己维护这几个 useState。
   */
  const {values, errors, isInitialLoading, isInitialFailed, isRefreshing, reload} = useAsyncAll({
    pool: () => loadPoolSnapshot(),
    summary: () => statsApi.summary(realm),
    daily: () => statsApi.daily(14, realm),
  }, [realm]);

  /**
   * 实时积分单独一条取数线（issue #444）。
   *
   * 为什么**不**并进上面那份：`refresh-credits` 会按账号逐个问腾讯，196 个账号
   * 时单这一项就要好几秒，而它只是首页 5 张卡片里 1 张的补充数据。并进去的话
   * `isInitialLoading` 会一直等到积分回来，整页（账号数、在线数、趋势图、健康
   * 快照）都被这一项拖住——这正是「打开仪表板要等好几秒」的来源。
   *
   * 拆开之后：账号总数 / 在线数 / 趋势图以 `pool` 到达为准立刻渲染，积分卡片
   * 先显示骨架，实时值到了再补（`creditsPending`）。口径不变：卡片最终用的仍
   * 优先是实时查询值，取不到才回退 `/status` 的快照值（与拆开前逐字一致）。
   */
  const creditsState = useAsyncAll({
    credits: () => loadGroupCredits(),
  }, [realm]);

  /**
   * 积分收支的时段（当天 / 3 / 7 / 15 / 30 天）。
   *
   * **单独一个 hook**，不并进上面那个：上面那份的依赖是 `[realm]`，把时段塞进去
   * 会让切时段时把账号池、用量趋势也一起清空重取（骨架闪一下）——那是「换了数据
   * 上下文」的代价，而时段只是这一张图的查询范围。分开后只有本卡片重取。
   */
  const [flowDays, setFlowDays] = useState('7');
  /**
   * 图表类型（issue #263）：默认柱状，选择记在浏览器本地。
   * 首帧固定按默认值渲染，挂载后再读偏好——服务端预渲染读不到 localStorage。
   */
  const [flowChart, setFlowChart] = useState<CreditsChartType>('bar');
  useEffect(() => {
    setFlowChart(getCreditsChartType());
  }, []);
  const chooseFlowChart = (v: CreditsChartType) => {
    setFlowChart(v);
    setCreditsChartType(v);
  };
  const flowState = useAsyncAll({
    flow: () => statsApi.creditsFlow(Number(flowDays) || 7, realm),
  }, [realm, flowDays]);
  /**
   * 只认**形状完整**的响应：网关错误体 / 空对象这类残缺数据会让 `total` 变
   * undefined，直接读 `flow.total.income` 会把整个仪表盘打崩（真机渲染复现过：
   * `TypeError: Cannot read properties of undefined (reading 'income')`）。
   * 宁可退回空态，也不要整页白屏。
   */
  const rawFlow = flowState.values.flow;
  const flow: CreditsFlow =
    rawFlow && rawFlow.total && Array.isArray(rawFlow.daily) ? rawFlow : EMPTY_FLOW;
  const flowFailed = 'flow' in flowState.errors;
  /** 区间内是否有任何收支——全 0 时画图没意义，给空态 */
  const hasFlow = flow.total.income > 0 || flow.total.expense > 0;

  /**
   * 单日范围下探到小时（issue #285）：序列选择、X 轴参数与发散柱上限的
   * 规则收在 `@/lib/credits-flow-chart`（纯函数，Node 直测）。旧后端不返回
   * hourly 时那里自然退回天序列，维持单点渲染。
   */
  const {points: flowPoints, byHour: flowByHour} = flowSeries(flow);
  const flowXAxis = flowAxis(flowByHour);
  /** 发散柱：支出取负让柱子向下生长；net 用折线叠在同一根轴上。 */
  const flowBars = useMemo(() => toFlowBars(flowPoints), [flowPoints]);
  /**
   * 单轴上限：收入与支出共用一根轴，取两者峰值的整齐上限（1/2/2.5/5/10 档）。
   * 没有这一步，Recharts 会把上下限取成数据极值，柱子贴边且 0 线不在中间。
   */
  const flowTop = useMemo(() => niceFlowTop(flowPoints), [flowPoints]);

  const slices: GroupSlice[] = values.pool ?? EMPTY_SLICES;
  const summary: StatsSummary | null = values.summary ?? null;
  const daily: UsagePoint[] = values.daily ?? EMPTY_POINTS;

  /**
   * 账号那一块没取到。
   *
   * 此时**不能**渲染 `scoped.length` 推出来的数字：它会是 0，而 0 是在**断言**
   * 「一个账号都没有」——事实是没取到。同理不能渲染「暂无账号」。两者都是本页
   * 一直在修的那句谎话，只是换了个触发路径（首页四份数据里只有这一份挂掉时，
   * 整页错误态不会出现，因为其余三份有值）。
   */
  const poolFailed = 'pool' in errors;
  /** 有分组没取到：下面的账号与积分**不含**它们，必须说明，否则又是「报 1/N 个池子」 */
  const failedGroups = slices.filter((s) => s.error);
  /** 多于一个分组时才需要标注统计范围与归属——单分组时界面保持原样 */
  const multiGroup = slices.length > 1;

  // 刷新失败时，保留上游快照，但不再把上次请求的余额和到期时间当作实时数据。
  const currentCredits = 'credits' in creditsState.errors ? null : creditsState.values.credits;
  const liveCredits = currentCredits?.credits ?? EMPTY_LIVE_CREDITS;
  const creditsMeta = currentCredits?.meta ?? EMPTY_CREDITS;
  /**
   * 实时积分还在首轮取数（issue #444）。
   *
   * 判据用 `isInitialLoading`（没有数据 + 请求在飞）而不是「请求在飞」：
   * 心跳刷新时不能把已经显示出来的积分换成骨架，否则每 30 秒闪一次。
   * 取不到时它为 false，卡片会照旧回退到 `/status` 的快照值 —— 与拆分前一致。
   */
  const creditsPending = creditsState.isInitialLoading;

  // 账号健康度与用量会持续变化，用心跳刷新避免展示陈旧数据。
  // 走 reload（刷新模式）：只把新数据换上去，**不**重走首屏流程——
  // 否则骨架会每 30 秒闪一次，用户以为页面在抽风。
  useHeartbeat(() => {
    reload();
    creditsState.reload();
    flowState.reload();
  }, 30000);

  /** 有字段没刷新成功。此时至少还有一份数据在，用顶部提示如实说明，不清空内容 */
  const partialFailed = Object.keys(errors).length > 0
    || Object.keys(creditsState.errors).length > 0 || Boolean(currentCredits?.partialFailure);
  /** 已有数据、后台还在刷新（积分那条线单独算，用于 aria-busy） */
  const refreshing = isRefreshing || creditsState.isRefreshing;

  /**
   * 各分组的账号，按当前版本过滤。
   *
   * 只保留**一份**来源（`scopedSlices`）：计数与快照都从它推出来，不存在
   * 「卡片说的和快照说的不一样」这种可能。
   *
   * 版本过滤：账号池里两种版本的账号都有，不过滤的话切到国际版仍会看到国内版的
   * 账号数、积分与健康快照。realm 为空的存量账号视为国内版，与后端判定一致。
   */
  const scopedSlices = useMemo(
    () => slices.map((s) => ({
      ...s,
      accounts: s.accounts.filter((a) => (a.realm ?? 'cn') === realm)
        .map((a) => withCreditStatus(a, creditsMeta[a.creditKey])),
    })),
    [slices, realm, creditsMeta],
  );

  /** 当前版本的全部账号（含分组标记）。所有计数都走这一份 */
  const scoped: GroupedAccount[] = useMemo(
    () => scopedSlices.flatMap((s) => s.accounts),
    [scopedSlices],
  );

  /**
   * 快照格子。按分组**交错**取（见 `interleave` 的注释）：快照只画前 9 条，
   * 按分组顺序平铺的话默认分组的账号会把格子占满，其余分组的问题一条都看不到
   * ——而「覆盖所有分组」正是这次要修的东西。
   */
  const snapshot = useMemo(() => interleave(scopedSlices).slice(0, 9), [scopedSlices]);

  /** 同档可能有不同处理办法，例如「账号被封禁」和「已禁用」不能共用一条提示。 */
  const {availability, statusBadges} = useMemo(() => {
    const counts: Record<AvailabilityTier, number> = {
      disabled: 0, disabledByPanel: 0, manualDisabled: 0, needsRelogin: 0, riskPaused: 0,
      realmUnavailable: 0, creditRestricted: 0, expired: 0, unknown: 0, cooling: 0,
      neverSucceeded: 0, notLoaded: 0, online: 0,
    };
    const order: AvailabilityTier[] = [
      'online', 'realmUnavailable', 'notLoaded', 'cooling', 'neverSucceeded', 'needsRelogin', 'disabled',
      'creditRestricted', 'riskPaused', 'expired', 'unknown', 'manualDisabled', 'disabledByPanel',
    ];
    const badges = new Map<string, {tier: AvailabilityTier; label: string; title: string | null; count: number}>();
    for (const a of scoped) {
      const tier = availabilityOf(a);
      counts[tier] += 1;
      const label = availabilityLabelKey(tier, a);
      const badge = badges.get(label);
      if (badge) badge.count += 1;
      else badges.set(label, {
        tier, label, count: 1,
        // 从未成功的解释需要单个账号的失败次数，只在下方该账号的卡片上显示。
        title: tier === 'neverSucceeded' ? null : availabilityTitleKey(tier, a),
      });
    }
    const statusBadges = Array.from(badges.values()).sort(
      (a, b) => order.indexOf(a.tier) - order.indexOf(b.tier),
    );
    return {availability: counts, statusBadges};
  }, [scoped]);

  /**
   * 「不可用」的账号数：未加载 / 已禁用 / 一直失败 / 冷却中——这些是**用户需要
   * 处理**的（去上游重载、重新登录、换模型等），而不是单纯「令牌快过期」。
   * 与快照卡片的分档同源，所以卡片提示与快照不会互相打架。
   *
   * 两类**刻意不计入**：
   *   · unknown（读不到上游）——那是我们看不到，不是账号有问题；
   *   · disabledByPanel / manualDisabled（主动停用）——那是用户自己的决定，
   *     不需要「处理」，计进去会让卡片一直提示「N 个不可用」而用户其实已经
   *     处理完了（两种机制同属这一类，只是实现不同）。
   */
  const unusable = availability.realmUnavailable + availability.notLoaded + availability.disabled
    + availability.neverSucceeded + availability.cooling
    + availability.needsRelogin + availability.riskPaused + availability.creditRestricted;

  // 「需重登」的 JWT 往往还没过期，但账号实际已不可用：不能算进有效账号，
  // 否则卡片会显示「全部正常」而同一页快照标着「需重登」。
  const routable = scoped.filter((a) => !isRealmUnavailable(a));
  const valid = routable.filter(
    (a) => a.expires_at > 0 && !a.is_expired && !sessionInvalid(a),
  ).length;
  const unknownExpiry = routable.filter((a) => !(a.expires_at > 0) && !sessionInvalid(a)).length;
  const abnormal = scoped.length - valid - unknownExpiry;
  const validTone = unusable || abnormal ? 'warning' : unknownExpiry || availability.unknown ? 'neutral' : 'success';
  const expiring = routable.filter((a) =>
    !sessionInvalid(a) && a.remain_seconds > 0 && a.remain_seconds < 3600).length;
  // 积分余额合计（仅统计已同步到的账号）
  const creditTotals = useMemo(() => partitionCredits(scoped, liveCredits), [scoped, liveCredits]);
  const creditsLow = creditTotals.usableAccounts.filter((a) => {
    const balance = accountBalance(a, liveCredits);
    return typeof balance === 'number' && balance < 200;
  }).length;
  /**
   * 当前版本账号的到期明细（按时刻升序）。
   *
   * 为什么值得占首页一行：积分过期即作废且不可恢复，用户能采取的行动
   * （多跑点任务把它用掉）只在到期**之前**有效。汇总卡片此前只报总量，
   * 看不出「总量虽多但大部分下周就没了」这种情况。
   *
   * 必须用 `scoped`，不能扫 `creditsMeta` 的全部条目：那份 map 是所有分组、
   * 所有版本一起取回来的。余额已经按当前版本算，到期若用全表，切到国际版
   * 仍会显示国内版更早的那一笔。名单或元数据变了都要重算——切版本时名单变、
   * 刷新时元数据变，两边都可能单独发生。
   */
  const collectedExpiries = useMemo(
    () => collectScopedExpiries(creditTotals.usableAccounts, creditsMeta),
    [creditTotals, creditsMeta],
  );
  const [expiryTick, setExpiryTick] = useState<{items: typeof collectedExpiries; at: number} | null>(null);
  const scopedExpiries = useMemo(() => {
    const now = expiryTick?.items === collectedExpiries ? expiryTick.at : Date.now();
    return upcomingExpiries(collectedExpiries, now / 1000);
  }, [collectedExpiries, expiryTick]);
  /** 最近一笔：升序后的第一条。按天归并关着时卡片就显示它。 */
  const nextExpiry = scopedExpiries[0] ?? null;
  // 只在下一笔到期时重算整张卡片，不让倒计时每秒重绘仪表盘的图表。
  // 最长一天后重新排程，避免很远的日期溢出浏览器的定时器上限。
  useEffect(() => {
    if (!nextExpiry) return;
    const wait = Math.max(0, nextExpiry.at * 1000 - Date.now());
    const update = () => setExpiryTick({items: collectedExpiries, at: Date.now()});
    const resume = () => { if (!document.hidden) update(); };
    const timer = window.setTimeout(update, Math.min(wait, 86_400_000));
    document.addEventListener('visibilitychange', resume);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', resume);
    };
  }, [collectedExpiries, nextExpiry, expiryTick]);
  // 7 天内的到期算紧急（与倒计时胶囊的琥珀/红分档同一条线）。取渲染时刻即可：
  // 阈值是 7 天，而本页每 30 秒重渲染一次，几秒的偏差不影响分档。
  const expiryUrgent = !!nextExpiry && nextExpiry.at - Date.now() / 1000 < 7 * 86400;

  /** 「到期积分按天模糊统计」开关（界面偏好，存在浏览器本地）。
   *  首屏后读：直接读会让服务端渲染与客户端不一致（与 realm-context 同理）。 */
  const [dailyGroup, setDailyGroup] = useState(false);
  useEffect(() => watchExpiryDailyGroup(setDailyGroup), []);

  /**
   * 卡片上实际要显示的到期条目。
   *
   * 关闭（默认）= 最近一笔；开启 = 按本地日历日归并后的第一条（最近那一天，
   * 金额是那天到期的**总和**）。两者数量级不同（一笔 vs 一天），所以开关默认
   * 关闭——升级后看到的还是原来那个数，想按天看的自己打开。
   *
   * 两条路用的是同一份 `scopedExpiries`：按天归并要能把同一天的多笔相加，
   * 只看每个账号的第一笔永远算不出那一天的总和；最近一笔则是这份升序列表的第一条。
   */
  const expiryShown = useMemo(
    () => (dailyGroup
      ? groupExpiriesByDay(scopedExpiries)
      : (nextExpiry ? [nextExpiry] : [])),
    [dailyGroup, scopedExpiries, nextExpiry],
  );

  const chartData = daily.map((d) => ({
    day: d.day.slice(5),
    requests: d.requests,
    tokens: d.prompt_tokens + d.completion_tokens,
    // 失败数与请求数是**两条独立的数据来源**（前者取自请求日志，后者取自用量
    // 汇总），所以曲线不会互相覆盖：某天「requests=0 但 failed=31」是完全
    // 可能的形态（全池中断），图上看得出「那天出过事」而不是「没有请求」。
    failed: d.failed ?? 0,
  }));

  /** 今日失败总数（4xx + 5xx）。用于今天那张卡片的提示与色调。 */
  const todayFailed =
    (summary?.failures?.today_4xx ?? 0) + (summary?.failures?.today_5xx ?? 0);
  const weekFailed =
    (summary?.failures?.week_4xx ?? 0) + (summary?.failures?.week_5xx ?? 0);

  /**
   * 账号类卡片的取值。
   *
   * 账号那一块没取到时统一给「—」、中性色、**不带提示**：0 是在断言「一个账号
   * 都没有」，而「全部正常」「N 个不可用」这类提示同样是凭一份不存在的名单下的
   * 结论。发生了什么由顶部那条说明负责，四张卡片各说一遍只是噪音。
   */
  const acctCard = (
    value: ReactNode, hint: string | undefined, tone: StatTone, hintTone?: StatTone,
  ) => (poolFailed
    ? {value: '—' as ReactNode, hint: undefined, tone: 'neutral' as StatTone, hintTone: undefined}
    : {value, hint, tone, hintTone});

  /**
   * 页头。两条渲染路径（首屏 / 已就绪）都要用，抽出来免得改一处漏一处。
   * 本页 30 秒自动刷新，且没有任何会改变数据的操作，因此不放手动刷新按钮
   * （移动端还省下一行）。
   */
  const header = (
    <PageHeader
      title={t('dashboard.title')}
      description={t('dashboard.description', {realm: realmName})}
    />
  );

  // 首屏：还没拿到任何数据。此时**不能**渲染下面的卡片——它们会把「还没取到」
  // 显示成「暂无账号」「暂无调用数据」，那是在撒谎。一次都没取到（失败）同理：
  // 页面上没有任何可信数字，直接给错误态与「重试」，而不是一直转圈。
  if (isInitialFailed || isInitialLoading) {
    return (
      <div className="flex flex-col gap-4 md:gap-6">
        {header}
        {isInitialFailed ? <LoadError variant="page" onRetry={reload} /> : <DashboardSkeleton />}
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-4 md:gap-6" aria-busy={refreshing}>
      {header}

      {/* 统计范围。**只在多于一个分组时才出现**：单分组时它只是句废话，
          而绝大多数部署就是单分组。有了它，用户才知道上面那些数是全池的，
          而不是又一个「看起来正常」的默认分组数。 */}
      {multiGroup && (
        <p className="px-1 text-[11px] leading-4 text-muted-foreground">
          {t('dashboard.scopeAllGroups', {n: slices.length})}
        </p>
      )}

      {/* 有东西没刷新成功：常驻提示，**不**顶掉已经显示出来的内容——那些数据
          仍然是对的，只是可能不是最新的。原先这里只弹一个 toast，几秒后自己
          消失，用户切回来看到的是一片「正常」的数字。

          三种失败共用一个位置、按「具体程度」从高到低取文案：整块账号没取到
          （卡片会是「—」）→ 有分组没取到（数字不含它们）→ 其余字段没刷新上。 */}
      {(poolFailed || failedGroups.length > 0 || partialFailed) && (
        <LoadError
          message={
            poolFailed
              ? t('dashboard.accountsLoadFailed')
              : failedGroups.length > 0
                ? t('dashboard.groupsPartial', {n: failedGroups.length})
                : t('state.partialFailed')
          }
          onRetry={() => {
            // 积分是独立取数线：只 reload 主 hook 不会清掉 creditsState.errors，
            // 横幅会一直挂着（直到下一次 30 秒心跳）而用户以为重试没生效。
            reload();
            creditsState.reload();
          }}
        />
      )}

      <section className="grid grid-cols-2 gap-3 lg:grid-cols-5 md:gap-4">
        <StatCard
          label={t('dashboard.totalAccounts')}
          {...acctCard(
            fmtNumber(scoped.length),
            t('dashboard.totalAccountsHint', {realm: realmName}),
            'neutral',
          )}
          icon={Users}
          delay={0}
        />
        <StatCard
          label={t('dashboard.valid')}
          {...acctCard(
            fmtNumber(valid),
            // 优先提示已知故障。缺少过期时间或上游状态时保留未知，避免误报正常。
            unusable > 0
              ? t('dashboard.unusable', {count: unusable, n: unusable})
              : abnormal > 0
                ? t('dashboard.abnormal', {count: abnormal, n: abnormal})
                : unknownExpiry > 0
                  ? t('dashboard.expiryUnknown', {count: unknownExpiry, n: unknownExpiry})
                  : availability.unknown ? t('dashboard.waitingUpstream') : t('dashboard.allOk'),
            validTone,
            validTone,
          )}
          icon={CircleCheck}
          delay={0.05}
        />
        <StatCard
          label={t('expiry.urgent')}
          {...acctCard(
            fmtNumber(expiring),
            expiring > 0 ? t('dashboard.needRefresh') : t('dashboard.noRisk'),
            expiring > 0 ? 'warning' : 'success',
            expiring > 0 ? 'warning' : 'neutral',
          )}
          icon={TriangleAlert}
          delay={0.1}
        />
        <StatCard
          label={t('dashboard.availableCredits')}
          {...acctCard(
            // 值里带上最近一笔到期：额度高但下周作废，比额度低更值得注意。
            // 首轮实时积分还没回来时给骨架（issue #444）：此时用 /status 的旧快照
            // 顶上会让数字「先出现再跳」，而骨架与最终值同高，到位时不跳版。
            <span className="flex flex-col gap-1.5" title={t('dashboard.creditAvailabilityHint')}>
              {creditsPending ? (
                <>
                  <SkeletonBar className="h-6 w-28" />
                  <SkeletonBar className="h-2.5 w-36" />
                </>
              ) : (
                <>
                  <span className="inline-flex min-w-0 flex-wrap items-baseline gap-1.5">
                    <span className="min-w-0 [overflow-wrap:anywhere]"
                      title={creditTotals.known
                        ? `${t('dashboard.creditAvailabilityHint')}\n${fmtCreditDetail(creditTotals.available)}`
                        : undefined}>
                      {creditTotals.known ? fmtCreditAmount(creditTotals.available) : '—'}
                    </span>
                    <CreditCountdown expiries={scopedExpiries} dailyGroup={dailyGroup} badgeByDay={dailyGroup} />
                  </span>
                  <span className="text-xs font-medium tracking-normal text-muted-foreground [overflow-wrap:anywhere]"
                    title={creditTotals.known
                      ? `${t('dashboard.creditAvailabilityHint')}\n${fmtCreditDetail(creditTotals.unavailable)}`
                      : undefined}>
                    {t('dashboard.unavailableCredits')}: {creditTotals.known ? fmtCreditAmount(creditTotals.unavailable) : '—'}
                  </span>
                  {creditTotals.unknown > 0 && (
                    <span className="text-[11px] font-normal tracking-normal text-muted-foreground">
                      {t('dashboard.creditsUnknown', {n: creditTotals.unknown})}
                    </span>
                  )}
                </>
              )}
            </span>,
            // 优先级：先报「余额快见底」（这是原有的告警，不能被新信息顶掉），
            // 其次报最近一笔到期（具体日期与金额，只有这里能看到），
            // 最后才是「N 个账号余额已知」这种平淡的状态说明。
            creditsPending
              ? t('dashboard.creditsLoading')
              : !creditTotals.known
                ? t('dashboard.waitingUpstream')
                : creditsLow > 0
                  ? t('dashboard.creditsLow', {count: creditsLow, n: creditsLow})
                  : expiryShown.length
                    ? t(dailyGroup ? 'dashboard.creditsExpiryDaily' : 'dashboard.creditsExpiry', {
                        time: dailyGroup ? fmtDate(expiryShown[0].at) : fmtDateTime(expiryShown[0].at),
                        amount: fmtCreditAmount(expiryShown[0].amount),
                      })
                    : t('dashboard.creditsCovered', {count: creditTotals.known, n: creditTotals.known}),
            creditsPending
              ? 'neutral'
              : !creditTotals.known ? 'neutral' : creditsLow > 0 || expiryUrgent ? 'warning' : 'accent',
            creditsPending ? undefined : creditsLow > 0 || expiryUrgent ? 'warning' : undefined,
          )}
          icon={Coins}
          delay={0.15}
        />
        <StatCard
          label={t('dashboard.todayTokens')}
          value={fmtCompact(summary?.today_tokens)}
          hint={
            // 有失败时**优先说失败**：这个数字是用户排查问题的入口，而
            // 「今天 N 次请求」是背景信息。没失败才显示请求数。
            todayFailed > 0
              ? t('dashboard.todayFailed', {n: fmtNumber(todayFailed)})
              : t('dashboard.todayRequests', {
                  n: fmtNumber(summary?.today_requests),
                  realm: realmName,
                })
          }
          icon={Activity}
          tone={todayFailed > 0 ? 'warning' : 'info'}
          hintTone={todayFailed > 0 ? 'warning' : undefined}
          delay={0.2}
        />
      </section>

      <section className="grid grid-cols-1 gap-4 lg:grid-cols-3">
        <div className="rounded-[20px] bg-muted p-4 lg:col-span-2">
          <div className="mb-3 flex items-center justify-between">
            <div className="text-sm font-medium">{t('dashboard.trend14')}</div>
            {/* 按当前版本过滤（与统计页同一口径），不再混两个版本。
                近 7 天有失败时在这里点出总数——用户看曲线只能看出"某天有虚线"，
                具体多少次要悬停；给个总数省这一步。

                ⚠️ 用量**不按分组**：上游那份 `usage_daily` 表里没有分组列，
                所以这几张卡片本来就是「全部分组」的口径。与上面的账号数正好
                一致（那里也是全部聚合），因此不需要额外标注口径差异。 */}
            <div className="text-[11px] text-muted-foreground">
              {weekFailed > 0
                ? t('dashboard.weekFailed', {n: fmtNumber(weekFailed), realm: realmName})
                : t('dashboard.requestsByRealm', {realm: realmName})}
            </div>
          </div>
          <div className="h-[220px] w-full">
            {chartData.length ? (
              <ResponsiveContainer width="100%" height="100%">
                <AreaChart data={chartData} margin={{top: 4, right: 8, bottom: 0, left: 0}}>
                  <defs>
                    <linearGradient id="gReq" x1="0" y1="0" x2="0" y2="1">
                      <stop offset="0%" stopColor="var(--chart-1)" stopOpacity={0.35} />
                      <stop offset="100%" stopColor="var(--chart-1)" stopOpacity={0} />
                    </linearGradient>
                  </defs>
                  <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" vertical={false} />
                  <XAxis dataKey="day" tickLine={false} axisLine={false} fontSize={11} stroke="var(--muted-foreground)" />
                  <YAxis tickLine={false} axisLine={false} fontSize={11} stroke="var(--muted-foreground)" />
                  <Tooltip
                    contentStyle={{
                      background: 'var(--popover)',
                      border: '1px solid var(--border)',
                      borderRadius: 12,
                      fontSize: 12,
                    }}
                  />
                  <Area
                    type="monotone"
                    dataKey="requests"
                    name={t('metric.requests')}
                    stroke="var(--chart-1)"
                    fill="url(#gReq)"
                    strokeWidth={2}
                  />
                  {/* 失败曲线单独画（虚线、不发散填充）：它来自另一份数据源，
                      与请求数不是「同一条曲线的两个部分」，不该堆叠。
                      没有失败时这条线贴着 0，不干扰读数。 */}
                  <Area
                    type="monotone"
                    dataKey="failed"
                    name={t('dashboard.failedRequests')}
                    stroke="var(--destructive)"
                    fill="none"
                    strokeWidth={1.5}
                    strokeDasharray="4 3"
                  />
                </AreaChart>
              </ResponsiveContainer>
            ) : 'daily' in errors ? null : (
              // 用量取不到时**不说**「暂无调用数据」：那是在断言「你没有调用过」，
              // 而事实是这份数据没拿到（`daily` 单独失败时整页错误态不会出现）。
              <div className="grid h-full place-items-center text-xs text-muted-foreground">{t('dashboard.noCallData')}</div>
            )}
          </div>
        </div>

        <div className="rounded-[20px] bg-muted p-4">
          <div className="mb-3 flex items-center gap-2 text-sm font-medium">
            <Server className="h-4 w-4" />
            {t('dashboard.upstreamPanel')}
          </div>
          {slices.length ? (
            // **一个分组一块**，而不是把各组的数加起来：两个分组可以指向同一套
            // 上游实例（新建分组时地址默认沿用默认分组的），求和会把同一套实例
            // 数两遍——那比原来的「只报默认分组」更糟，因为它是错的而不是缺的。
            // 每组一块、各显示各自的数，两块一样就说明它们指着同一个地方。
            <div className="space-y-3">
              {slices.map((s, i) => (
                <div
                  key={s.gid ?? 'default'}
                  className={cn('space-y-3', i > 0 && multiGroup && 'border-t border-border pt-3')}
                >
                  <UpstreamBlock slice={s} realm={realm} showName={multiGroup} />
                </div>
              ))}
            </div>
          ) : (
            <div className="grid h-[160px] place-items-center text-xs text-muted-foreground">{t('dashboard.noUpstreamStatus')}</div>
          )}
        </div>
      </section>

      {/* 积分收支（收入 / 支出）：用户反馈「只看得到余额，看不到收入多少、支出
          多少」。时段由右上角下拉控制（当天 / 3 / 7 / 15 / 30 天），数字与折线
          都跟着它走，不把「今日」「近 7 天」固定写死在上面。
          ⚠️ 收入与支出是**两套口径**（见后端 credits_flow）：收入是「余额比上次
          查询增加的部分」，按查询时刻归日，是近似值；支出是每次调用的真实扣费。
          所以两者分列、不合并成单一「净额」下结论，并在悬停里如实说明口径。 */}
      <section className="rounded-[20px] bg-muted p-4" aria-busy={flowState.isRefreshing}>
        <div className="mb-3 flex flex-wrap items-center justify-between gap-x-3 gap-y-2">
          <div className="flex items-center gap-2 text-sm font-medium">
            <Coins className="h-4 w-4" />
            {t('dashboard.creditsFlowTitle')}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {/* 图形切换（issue #263）：折线看趋势走势，发散柱看收支量级差与
                净增正负——双轴折线里两条线各自缩放，「哪根更高」不代表数值高低。 */}
            <div
              className="flex items-center gap-0.5 rounded-full bg-background p-0.5"
              role="group"
              aria-label={t('dashboard.creditsFlowTitle')}
            >
              <Button
                type="button"
                size="sm"
                variant={flowChart === 'bar' ? 'secondary' : 'ghost'}
                className="h-7 rounded-full px-3 text-xs"
                aria-pressed={flowChart === 'bar'}
                onClick={() => chooseFlowChart('bar')}
              >
                {t('dashboard.chartBar')}
              </Button>
              <Button
                type="button"
                size="sm"
                variant={flowChart === 'line' ? 'secondary' : 'ghost'}
                className="h-7 rounded-full px-3 text-xs"
                aria-pressed={flowChart === 'line'}
                onClick={() => chooseFlowChart('line')}
              >
                {t('dashboard.chartLine')}
              </Button>
            </div>
            <Select value={flowDays} onValueChange={setFlowDays}>
              <SelectTrigger
                className="h-8 w-[130px] rounded-full"
                aria-label={t('dashboard.creditsFlowTitle')}
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="1">{t('stats.today')}</SelectItem>
                <SelectItem value="3">{t('stats.last3')}</SelectItem>
                <SelectItem value="7">{t('stats.last7')}</SelectItem>
                <SelectItem value="15">{t('stats.last15')}</SelectItem>
                <SelectItem value="30">{t('stats.last30')}</SelectItem>
              </SelectContent>
            </Select>
          </div>
        </div>

        {flowFailed && !flowState.values.flow ? (
          // 取不到不能说「暂无收支」——那是在断言「你没有收支」，而事实是没拿到。
          <div className="grid h-[120px] place-items-center text-xs text-muted-foreground">
            {t('dashboard.creditsFlowFailed')}
          </div>
        ) : (
          <>
            {/* 三个数字都跟着上面的时段走（收入 / 支出 / 净增），不再固定写死
                「今日」「近 7 天」。 */}
            <div className="grid grid-cols-3 gap-3">
              <CreditFlowTile
                label={t('dashboard.income')}
                value={flow.total.income}
                tone="income"
                title={t('dashboard.creditsIncomeTip')}
              />
              <CreditFlowTile
                label={t('dashboard.expense')}
                value={flow.total.expense}
                tone="expense"
                title={t('dashboard.creditsExpenseTip')}
              />
              <CreditFlowTile
                label={t('dashboard.creditsNet')}
                value={flow.total.net}
                tone="net"
                title={t('dashboard.creditsNetTip')}
              />
            </div>

            {/* 图表的左边距不能给负数：轴宽 52 减去它才是刻度的可用宽度，
                4 位数的刻度会越出图表左边缘被裁掉（issue #184 的遮挡就是这么来的）。 */}
            <div className="mt-4 h-[220px] w-full">
              {hasFlow ? (
                <ResponsiveContainer width="100%" height="100%">
                  {flowChart === 'bar' ? (
                    /* 单轴发散柱（issue #263）：收入向上、支出向下（取负）、净增
                       折线叠在中间。同一根轴，任何高度差都是真实数值差；双轴折线
                       里两轴各自缩放，「哪根线更高」不代表数值高低。 */
                    <ComposedChart data={flowBars} margin={{top: 4, right: 4, bottom: 0, left: 0}}>
                      <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" vertical={false} />
                      <XAxis
                        dataKey={flowXAxis.dataKey}
                        tickLine={false} axisLine={false} fontSize={11}
                        stroke="var(--muted-foreground)"
                        interval={flowXAxis.interval}
                        tickFormatter={(v) => flowXAxis.format(v)}
                      />
                      {/* 刻度取绝对值：支出柱是负值，但读数不该显示成「-600」。 */}
                      <YAxis
                        tickLine={false} axisLine={false} fontSize={11}
                        stroke="var(--muted-foreground)" width={52}
                        allowDecimals={false} domain={[-flowTop, flowTop]}
                        tickFormatter={(v) => fmtCompact(Math.abs(Number(v)))}
                      />
                      <ReferenceLine y={0} stroke="var(--muted-foreground)" strokeWidth={1} />
                      <Tooltip
                        contentStyle={{
                          background: 'var(--popover)',
                          border: '1px solid var(--border)',
                          borderRadius: 12,
                          fontSize: 12,
                        }}
                        formatter={(value, name) => {
                          const n = Number(value);
                          const shown = name === t('dashboard.expense') ? Math.abs(n) : n;
                          return [fmtNumber(shown), String(name)] as [string, string];
                        }}
                      />
                      <Legend wrapperStyle={{fontSize: 11}} />
                      <Bar dataKey="income" name={t('dashboard.income')} fill="var(--chart-2)"
                           radius={[3, 3, 0, 0]} maxBarSize={22} minPointSize={2} />
                      <Bar dataKey="expenseDown" name={t('dashboard.expense')}
                           fill="var(--destructive)" radius={[0, 0, 3, 3]}
                           maxBarSize={22} minPointSize={2} />
                      <Line dataKey="net" name={t('dashboard.creditsNet')}
                            stroke="var(--chart-3)" strokeWidth={2} dot={false} />
                    </ComposedChart>
                  ) : (
                    /* 折线（现状，保留）：看趋势走势更连续省空间。单日时段下
                       X 轴换成小时（issue #285），否则只会剩一个孤点。 */
                    <LineChart data={flowPoints} margin={{top: 4, right: 4, bottom: 0, left: 0}}>
                      <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" vertical={false} />
                      <XAxis
                        dataKey={flowXAxis.dataKey}
                        tickLine={false} axisLine={false} fontSize={11}
                        stroke="var(--muted-foreground)"
                        interval={flowXAxis.interval}
                        tickFormatter={(v) => flowXAxis.format(v)}
                      />
                      {/* 单 Y 轴（issue #500）：收入与支出同单位（积分），必须共用一根
                          刻度。以前的双轴各自缩放，33 倍的量级差在图上只剩「差不多高」，
                          读者会得出相反的结论；支出小时贴着 0 是真实比例，比较量级本来
                          就该看这一点（要同时看清两条趋势可用柱状/缩短时段）。 */}
                      <YAxis tickLine={false} axisLine={false} fontSize={11}
                             stroke="var(--muted-foreground)" width={52} />
                      <Tooltip
                        contentStyle={{
                          background: 'var(--popover)',
                          border: '1px solid var(--border)',
                          borderRadius: 12,
                          fontSize: 12,
                        }}
                        /* 与柱状图同一口径：Recharts 默认把原始浮点数直接塞进提示框，
                           支出是 usage.credit 的累加，会显示成 10 位小数（issue #365）。 */
                        formatter={(value, name) => {
                          const n = Number(value);
                          return [fmtNumber(n), String(name)] as [string, string];
                        }}
                      />
                      <Legend wrapperStyle={{fontSize: 11}} />
                      <Line type="monotone" dataKey="income"
                            name={t('dashboard.income')} stroke="var(--chart-2)"
                            strokeWidth={2} dot={false} />
                      <Line type="monotone" dataKey="expense"
                            name={t('dashboard.expense')} stroke="var(--destructive)"
                            strokeWidth={2} dot={false} />
                    </LineChart>
                  )}
                </ResponsiveContainer>
              ) : (
                <div className="grid h-full place-items-center text-xs text-muted-foreground">
                  {t('dashboard.creditsFlowEmpty')}
                </div>
              )}
            </div>
          </>
        )}
      </section>

      <section className="rounded-[20px] bg-muted p-4">
        <div className="mb-3 flex flex-wrap items-center gap-x-3 gap-y-1">
          <span className="text-sm font-medium">{t('dashboard.healthSnapshot')}</span>
          {/* 各档汇总：一眼看清「有几个能真用」。文案与账号页共用同一套键，
              两页不会出现「一个叫在线、一个叫正常」这种漂移。 */}
          {statusBadges.map(({tier, label, title, count}) => (
            <span
              key={label}
              className={`text-[11px] tabular-nums ${availabilityClass(tier)}`}
              title={title ? t(title) : undefined}
            >
              {t(label)} {count}
            </span>
          ))}
          {scoped.length > 9 && (
            <Button asChild variant="ghost" size="sm" className="ml-auto rounded-full">
              <Link href="/accounts">
                {t('dashboard.viewAllAccounts')}
                <ChevronRight />
              </Link>
            </Button>
          )}
        </div>
        {snapshot.length ? (
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-3">
            {snapshot.map((a) => {
              const invalid = sessionInvalid(a);
              const vis = !invalid && a.expires_at > 0 ? expiryVisual(a.remain_seconds) : null;
              const balance = accountBalance(a, liveCredits);
              // 状态标签用**可用性**分档，而不是 Token 有效期分档：
              // 后者只有「有效期内」这一个概念，会把不在池里/被禁用的账号
              // 也写成「在线」（与账号页冲突）。有效期信息仍由下面的进度条
              // 与剩余天数如实呈现，两者不再混在一起说。
              const tier = availabilityOf(a);
              const statusLabel = t(availabilityLabelKey(tier, a));
              const titleKey = availabilityTitleKey(tier, a);
              return (
                // key **必须带分组**：两个分组可以有同名账号文件，只用 a.file
                // 会让两条撞成一条（见 accountKey 的注释）。
                <div key={accountKey(a)} className="min-w-0 rounded-2xl bg-background/60 p-3">
                  <div className="flex flex-wrap items-center justify-between gap-x-2 gap-y-1">
                    <span
                      className={
                        'min-w-0 flex-[1_1_5rem] truncate text-sm font-medium ' +
                        (tier === 'expired' ? 'text-muted-foreground' : '')
                      }
                    >
                      {a.nickname || a.uid}
                    </span>
                    {/* 多于一个分组时才标归属：交错排列之后，光看昵称分不出
                        这条属于哪个池。单分组时它只是句废话。 */}
                    {multiGroup && (
                      <span className="max-w-[42%] truncate text-xs text-muted-foreground" title={a.group.name}>
                        {a.group.name}
                      </span>
                    )}
                    <span
                      className={'max-w-full text-xs font-medium ' + availabilityClass(tier)}
                      title={titleKey ? t(titleKey, {errs: a.err_total ?? 0}) : undefined}
                    >
                      {statusLabel}
                    </span>
                  </div>
                  {tier === 'realmUnavailable' && (
                    <p className="mt-1 text-xs text-muted-foreground">{t('accounts.realmUnavailableTitle')}</p>
                  )}
                  {/* 备注单独一行（#528）：第一行已经挤了昵称 + 分组 + 状态，
                      再塞会把昵称压没；无备注也显式写出来，避免看起来像渲染失败。 */}
                  <div
                    className="mt-0.5 truncate text-xs text-muted-foreground"
                    title={a.note || undefined}
                  >
                    ({a.note || t('accounts.noNote')})
                  </div>
                  <div className={cn('mt-2 h-1.5 overflow-hidden rounded-full bg-border', !vis && 'invisible')}>
                    {vis && (
                      <div
                        className="h-full rounded-full motion-safe:transition-[width,background-color]"
                        style={{width: `${expiryBarPercent(a.remain_seconds, a.ttl_seconds)}%`, background: vis.barColor}}
                      />
                    )}
                  </div>
                  <div className="mt-1.5 flex flex-wrap items-center justify-between gap-2">
                    <span className={cn('text-xs tabular-nums', vis?.textClass ?? 'text-muted-foreground')} title={t('accounts.colExpiry')}>
                      {vis ? fmtRemain(a.remain_seconds) : t(invalid ? 'accounts.sessionInvalid' : 'metric.unknown')}
                    </span>
                    <span
                      className={
                        'min-w-0 text-xs font-medium tabular-nums [overflow-wrap:anywhere] ' +
                        (typeof balance !== 'number'
                          ? 'text-muted-foreground'
                          : balance <= 0
                            ? 'text-red-600 dark:text-red-400'
                            : balance < 200
                              ? 'text-amber-600 dark:text-amber-400'
                              : 'text-foreground')
                      }
                      title={typeof balance === 'number' ? `${t('metric.credits')}\n${fmtCreditDetail(balance)}` : t('metric.credits')}
                    >
                      {typeof balance === 'number'
                        ? t('metric.creditAmount',
                            {n: fmtCreditAmount(balance), count: Math.round(balance)})
                        : ''}
                    </span>
                  </div>
                </div>
              );
            })}
          </div>
        ) : poolFailed ? null : (
          // 账号那一块没取到时**什么都不说**：「暂无账号」等于告诉用户
          // 「你一个账号都没有」，而事实是没取到（顶部那条说明已经讲了）。
          <EmptyState
            icon={Users}
            title={t('dashboard.noAccounts')}
            description={t('dashboard.noAccountsHint')}
            className="flex flex-col items-center justify-center py-12 text-center"
          />
        )}
      </section>
    </div>
  );
}

/**
 * 「反代上游」面板里**一个分组**那一块。
 *
 * 单分组时 `showName` 为假，渲染出来与改造前**逐字相同**（连接状态那一行的
 * 标签仍是「连接状态」）；多分组时才把标签换成分组名，让每一块都说得清自己
 * 是哪个池。
 */
function UpstreamBlock({
  slice, realm, showName,
}: {slice: GroupSlice; realm: string; showName: boolean}) {
  const t = useT();
  const up = slice.upstream;
  if (!up) {
    return (
      <>
        <div className="flex items-center justify-between text-xs">
          <span className="text-muted-foreground">
            {showName ? slice.name : t('dashboard.connStatus')}
          </span>
        </div>
        <p className="text-[11px] text-muted-foreground">{t('dashboard.noUpstreamStatus')}</p>
      </>
    );
  }
  const pool = poolTotals(up, realm);
  const editionAccounts = slice.accounts.filter((a) => (a.realm ?? 'cn') === realm);
  const statusIssue = upstreamStatusIssue(up, editionAccounts);
  const unavailable = editionAccounts.length > 0 && editionAccounts.every(isRealmUnavailable);
  const rows: [string, string | number][] = [
    // 账号类计数按当前版本（上游 realm_totals）；粘性会话与 Redis
    // 无版本之分，保持全局
    [t('dashboard.healthyAccounts'), unavailable ? 0 : pool.known ? pool.healthy : '—'],
    [t('dashboard.cooling'), pool.known ? pool.cooling : '—'],
    [t('dashboard.degraded'), pool.known ? degradedCount(slice, realm) : '—'],
    [t('dashboard.disabled'), pool.known ? pool.disabled : '—'],
    [t('dashboard.stickySessions'), up.connected ? up.sticky_sessions ?? 0 : '—'],
    [t('dashboard.redisMode'), up.redis_mode ?? '—'],
  ];
  return (
    <>
      <div className="flex items-center justify-between text-xs">
        <span className={showName ? 'truncate font-medium' : 'text-muted-foreground'}>
          {showName ? slice.name : t('dashboard.connStatus')}
        </span>
        {up.connected ? (
          <Badge variant="secondary" className="rounded-full text-emerald-600 dark:text-emerald-400">
            {t('dashboard.connected')}
          </Badge>
        ) : (
          <Badge variant="destructive" className="rounded-full">
            {t('dashboard.unavailable')}
          </Badge>
        )}
      </div>
      {!unavailable && <SingleAccountSummary upstream={up} realm={realm} expected={slice.localSingle} />}
      {rows.map(([k, v]) => (
        <div key={k} className="flex items-center justify-between text-xs">
          <span className="text-muted-foreground">{k}</span>
          <span className="font-medium tabular-nums">{String(v)}</span>
        </div>
      ))}
      {pool.globalOnly && !statusIssue && (
        <p className="text-xs text-muted-foreground">
          {t('dashboard.globalTotalsNote')}
        </p>
      )}
      {statusIssue && <p className="text-xs break-words text-destructive">{t(statusIssue)}</p>}
    </>
  );
}

/** 统计卡片的骨架。外壳与 StatCard 逐项对齐（同高、同圆角、同底色），到位时不跳 */
function StatCardSkeleton() {
  return (
    <div className="min-h-[88px] rounded-[20px] bg-muted px-3.5 py-3 sm:min-h-[96px] sm:px-4">
      <div className="flex items-start justify-between gap-2">
        <SkeletonBar className="h-2.5 w-16" />
        <SkeletonBar className="h-6 w-6 rounded-full" />
      </div>
      <SkeletonBar className="mt-3 h-6 w-20" />
      <SkeletonBar className="mt-2 h-2.5 w-24" />
    </div>
  );
}

/**
 * 首屏骨架。
 *
 * 结构与真实内容**逐块对应**（五张卡片 / 趋势图 + 上游面板 / 健康快照），而不是
 * 一坨居中的转圈：数据到位时版面不会整体跳一下，加载期间也不会看起来像空白页。
 * 页面每 30 秒心跳刷新一次，但只有「一次都没取到」才会走到这里（见
 * use-async-data 的 isInitialLoading），所以不会一闪一闪。
 */
function DashboardSkeleton() {
  return (
    <>
      <section className="grid grid-cols-2 gap-3 lg:grid-cols-5 md:gap-4">
        {Array.from({length: 5}, (_, i) => <StatCardSkeleton key={i} />)}
      </section>

      <section className="grid grid-cols-1 gap-4 lg:grid-cols-3">
        <div className="rounded-[20px] bg-muted p-4 lg:col-span-2">
          <div className="mb-3 flex items-center justify-between">
            <SkeletonBar className="h-3.5 w-28" />
            <SkeletonBar className="h-3 w-20" />
          </div>
          <SkeletonBar className="h-[220px] w-full rounded-2xl" />
        </div>
        <div className="rounded-[20px] bg-muted p-4">
          <SkeletonBar className="mb-3 h-3.5 w-20" />
          <div className="space-y-3">
            {Array.from({length: 6}, (_, i) => (
              <div key={i} className="flex items-center justify-between">
                <SkeletonBar className="h-2.5 w-16" />
                <SkeletonBar className="h-2.5 w-8" />
              </div>
            ))}
          </div>
        </div>
      </section>

      <section className="rounded-[20px] bg-muted p-4">
        <SkeletonBar className="mb-3 h-3.5 w-24" />
        <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-3">
          {Array.from({length: 6}, (_, i) => (
            <div key={i} className="rounded-2xl bg-background/60 p-3">
              <div className="flex items-center justify-between gap-2">
                <SkeletonBar className="h-3.5 w-20" />
                <SkeletonBar className="h-2.5 w-10" />
              </div>
              <SkeletonBar className="mt-2 h-1.5 w-full rounded-full" />
              <div className="mt-1.5 flex items-center justify-between gap-2">
                <SkeletonBar className="h-2.5 w-12" />
                <SkeletonBar className="h-2.5 w-10" />
              </div>
            </div>
          ))}
        </div>
      </section>
    </>
  );
}

/**
 * 积分收支小卡片：收入（正）绿、支出红，悬停给出统计口径。
 *
 * 为什么不用顶部那个 StatCard：本块在 `bg-muted` 的 section 内部，再嵌一层
 * 同色的 bg-muted 会看不出卡片边界；这里用 `bg-background/60` 区分层次。
 */
function CreditFlowTile({label, value, tone, title}: {
  label: string;
  value: number;
  tone: 'income' | 'expense' | 'net';
  title: string;
}) {
  // 收入绿、支出红；净增按正负取色（正绿负红、零中性）。
  const color =
    tone === 'income'
      ? 'text-emerald-600 dark:text-emerald-400'
      : tone === 'expense'
        ? 'text-red-600 dark:text-red-400'
        : value > 0
          ? 'text-emerald-600 dark:text-emerald-400'
          : value < 0
            ? 'text-red-600 dark:text-red-400'
            : 'text-gray-900 dark:text-gray-100';
  // 符号把「进 / 出」直接写在数字上：收入 +、支出 −、净增按正负。
  // 金额一律取绝对值再拼符号，避免出现「−-120」这种双重负号。
  const sign = tone === 'expense' || (tone === 'net' && value < 0) ? '−' : '+';
  return (
    <div className="rounded-2xl bg-background/60 px-3 py-2.5" title={title}>
      <div className="text-[11px] text-muted-foreground">{label}</div>
      <div className={'mt-1 text-lg font-semibold tabular-nums ' + color}>
        {sign}
        {fmtNumber(Math.abs(value))}
      </div>
    </div>
  );
}

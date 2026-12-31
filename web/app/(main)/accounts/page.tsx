'use client';

import Link from 'next/link';
import {useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState} from 'react';
import {
  Gift,
  Zap,
  KeyRound,
  QrCode,
  Pause,
  Play,
  Trash2,
  Plus,
  Users,
  Power,
  CalendarCheck,
  Check,
  Coins,
  Shield,
  Clock3,
  ShieldCheck,
  RefreshCw,
  ChevronLeft,
  ChevronRight,
  Search,
  ArrowUpDown,
  ArrowUp,
  ArrowDown,
  RotateCcw,
  Snowflake,
  Sparkles,
  StickyNote,
  Scale,
  ListX,
  ListOrdered,
   FolderInput,
   TriangleAlert,
   ScanSearch,
   MonitorSmartphone,
   Undo2,
 } from 'lucide-react';
import {useHeartbeat} from '@/lib/use-heartbeat';
import {useAsyncAll} from '@/lib/use-async-data';
import {notify} from '@/lib/toast';
import {accountApi, upstreamApi, upstreamsApi, errText} from '@/lib/api';
import {checkinNotice} from '@/lib/checkin-notice';
import {desktopSwitchState} from '@/lib/desktop-switch';
import type {
  Account,
  CreditExpiry,
  CreditsMeta,
  UpstreamEndpoint,
  UpstreamStatus,
} from '@/lib/types';
import {
  expiryBarPercent, expiryVisual, fmtAgo, fmtCreditAmount, fmtCreditDetail, fmtDateTime, fmtNumber, fmtRemain,
} from '@/lib/format';
import {
  AVAILABILITY_GROUPS,
  accountBalance,
  availabilityGroup,
  availabilityGroupLabelKey,
  availabilityLabelKey,
  availabilityOf,
  availabilityTitleKey,
  canCheckin,
  creditMatchesAccount,
  creditQueryRestricted,
  withCreditStatus,
  isAccountAmbiguous,
  isAccountBanned,
  isLongIdle,
  isRealmUnavailable,
  needsRelogin,
  disabledReasonText,
  isDegraded,
  mergePoolStatus,
  manualCoolingUntil,
  rateLimitedModels,
  sessionInvalid,
  upstreamStatusIssue,
  updateLiveCredits,
} from '@/lib/account-status';
import {
  groupCounts,
  matchesQuery,
  paginate,
  selectAccounts,
  type GroupFilter,
  type SortKey,
  type SortDirection,
} from '@/lib/account-list';
import {
  getAccountsSort,
  getAccountsSortDirection,
  watchExpiryDailyGroup,
  setAccountsSort,
  setAccountsSortDirection,
} from '@/lib/display-prefs';
import {PageHeader} from '@/components/common/layout/PageHeader';
import {PageSectionTabs} from '@/components/common/layout/PageSectionTabs';
import {EmptyState} from '@/components/common/layout/EmptyState';
import {ConfirmDialog} from '@/components/common/layout/ConfirmDialog';
import {AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle} from '@/components/ui/alert-dialog';
import {LoadError} from '@/components/common/states/LoadError';
import {SkeletonBar} from '@/components/common/states/SkeletonBar';
import {AddAccountDialog, type ReloginTarget} from '@/components/common/accounts/AddAccountDialog';
import {AccountProxyOptions} from '@/components/common/accounts/AccountProxyOptions';
import {groupAccountProxies} from '@/lib/account-proxy-groups';
import {UploadAccountsButton} from '@/components/common/accounts/UploadAccountsButton';
import {CreditCountdown} from '@/components/common/accounts/CreditCountdown';
import {CreditBalanceDetails} from '@/components/common/accounts/CreditBalanceDetails';
import {AccountInviteButton} from '@/components/common/accounts/AccountInviteButton';
import {CheckinStatusButton} from '@/components/common/accounts/CheckinStatusButton';
import {OfficialUsageButton} from '@/components/common/accounts/OfficialUsageButton';
import {AccountNoteDialog} from '@/components/common/accounts/AccountNoteDialog';
import {AccountWeightDialog} from '@/components/common/accounts/AccountWeightDialog';
import {AccountRoutingBoard} from '@/components/common/accounts/AccountRoutingBoard';
import {readAccountRoutingMode, writeAccountRoutingMode, type AccountRoutingEditorMode} from '@/lib/account-routing';
import {AccountCreditReserveDialog} from '@/components/common/accounts/AccountCreditReserveDialog';
import {AccountCreditFlowDialog} from '@/components/common/accounts/AccountCreditFlowDialog';
import {MoveAccountDialog} from '@/components/common/accounts/MoveAccountDialog';
import {UpstreamFormDialog} from '@/components/common/upstreams/UpstreamFormDialog';
import {AccountCoolingDialog} from '@/components/common/accounts/AccountCoolingDialog';
import {AccountModelLimitsDialog} from '@/components/common/accounts/AccountModelLimitsDialog';
import {AccountTaskDialog} from '@/components/common/accounts/AccountTaskDialog';
import {ReloginQueueDialog} from '@/components/common/accounts/ReloginQueue';
import {ModelProbeDialog} from '@/components/common/accounts/ModelProbeDialog';
import {SingleAccountSummary} from '@/components/common/settings/SingleAccountField';
import {useAuth} from '@/lib/auth-context';
import {useRealm} from '@/lib/realm-context';
import {useI18n} from '@/lib/i18n/provider';
import {Button} from '@/components/ui/button';
import {Badge} from '@/components/ui/badge';
import {Input} from '@/components/ui/input';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import {Tooltip, TooltipContent, TooltipTrigger} from '@/components/ui/tooltip';

/**
 * 一页显示多少个账号。
 *
 * 账号一多（几十个）整张表会把页面撑得很长，翻页比无限滚动更适合「我要找某一个号」的
 * 场景；页码条同时给出「共 N 个」，不会让人以为剩下的号不见了。
 * **只有超过一页时才渲染页码条**，小池子看不到多余的控件。
 *
 * 20 是历史默认值，保留成「页面刚打开时的样子」——老部署升级后列表长度不变。
 * 更大的值给「一眼扫完整个池子」的场景（50 个号时 20/页要翻三页）。
 * 选中的值写 localStorage：它是**阅读偏好**而不是查询条件，刷新后不该复位。
 */
const PAGE_SIZE_OPTIONS = [20, 25, 50, 100] as const;
type PageSize = (typeof PAGE_SIZE_OPTIONS)[number];
const DEFAULT_PAGE_SIZE: PageSize = PAGE_SIZE_OPTIONS[0];
const EMPTY_GROUPS: UpstreamEndpoint[] = [];
const PAGE_SIZE_STORAGE_KEY = 'wb.accounts.page-size';
type BalanceMeta = CreditsMeta & {restrictedUntil?: number; lastConfirmed?: number};
// 与服务端 credits.TTL_SECONDS 一致。在已有的账号列表刷新上清理临时限制。
const CREDIT_RESTRICTION_MS = 60_000;

function accountSessionKey(a: Account) {
  return JSON.stringify([a.file, a.uid, a.realm ?? 'cn', a.enterprise_id, a.account_revision,
    a.issued_at, a.refresh_succeeded_at, a.expires_at]);
}

/**
 * localStorage 里可能是任意脏数据（手改过、旧版本写的），必须过白名单才敢用：
 * 直接 `Number()` 一个 `"abc"` 会得到 NaN，`paginate` 拿 NaN 算页数会整页空掉。
 */
const isPageSize = (v: unknown): v is PageSize =>
  PAGE_SIZE_OPTIONS.includes(v as PageSize);

/**
 * 账号 → 4 组展示语义。
 *
 * 定义在模块级是为了**引用稳定**：它会进 `useMemo` 的依赖（`groupCounts` /
 * `selectAccounts`），每次渲染现写一个箭头函数会让那些 memo 每帧重算。
 * 映射表本身只有一份，在 lib/account-status.ts 里。
 */
const groupOf = (a: Account) => availabilityGroup(availabilityOf(a));

/**
 * 把 `dragged` 挪到 `target` 的前面或后面，返回新数组。
 *
 * 用 `filter` 先摘掉被拖的那个，再按目标位置插回去 —— 不能靠 `indexOf` 摘除：
 * 被拖的账号可能还不在顺序里（刚加的号、从没排过序的分组），`indexOf` 返回 -1
 * 而 `splice(-1, 1)` 会删掉最后一项，用户会看到"拖一下少了一个号"。
 */
function moveWithin(
  order: readonly string[], dragged: string, target: string, after: boolean,
): string[] {
  const rest = order.filter((uid) => uid !== dragged);
  const at = rest.indexOf(target);
  if (at < 0) return [...order];
  rest.splice(after ? at + 1 : at, 0, dragged);
  return rest;
}

export default function AccountsPage() {
  const {realm, label: realmName, setRealmGuard} = useRealm();
  const {t, tp} = useI18n();
  const {isAdmin} = useAuth();
  const [login, setLogin] = useState<{target?: ReloginTarget} | null>(null);
  // null 表示登录后读取账号列表失败。下一次成功读到列表前不能再显示旧的失效结论。
  const [confirmingLogins, setConfirmingLogins] = useState(new Map<string, symbol | null>());
  const [queueOpen, setQueueOpen] = useState(false);
  const [proxyRoutes, setProxyRoutes] = useState<string[] | null>(null);
  const [proxyRegions, setProxyRegions] = useState<Record<string, string>>();
  const proxyGroups = useMemo(() => groupAccountProxies(proxyRoutes ?? [], proxyRegions), [proxyRoutes, proxyRegions]);
  // 备注编辑（issue #67）：记的是**哪个账号**而不是布尔——弹窗要以该账号当前的
  // 备注为初值，否则会拿上一个账号的内容去保存。
  const [noteTarget, setNoteTarget] = useState<Account | null>(null);
  // 权重弹窗的目标账号（issue #187）：与备注分开两个弹窗 —— 备注存本端库，
  // 权重写上游账号文件，混在一起容易让人以为「改了不用重启」。
  const [weightTarget, setWeightTarget] = useState<Account | null>(null);
  const [routingMode, setRoutingMode] = useState<AccountRoutingEditorMode>('classic');
  const [routingDirty, setRoutingDirty] = useState(false);
  const [routingLoaded, setRoutingLoaded] = useState(false);
  const [pendingRoutingMode, setPendingRoutingMode] = useState<AccountRoutingEditorMode | null>(null);
  // 切分组/切版本前若有未保存的路由编排草稿，先弹确认，避免面板 key 变化
  // 直接卸载丢稿；pendingContextChange 保存待确认的切换动作。
  const [pendingContextChange, setPendingContextChange] = useState<(() => void) | null>(null);
  const [pendingDeleteGroup, setPendingDeleteGroup] = useState(false);
  const [coolingTarget, setCoolingTarget] = useState<Account | null>(null);
  const [modelLimitTarget, setModelLimitTarget] = useState<Account | null>(null);
  // 活动任务（单账号执行成长任务）的目标账号；null = 对话框关闭
  const [taskTarget, setTaskTarget] = useState<Account | null>(null);
  /** 账号 × 模型主动探测（issue #270） */
  const [probeOpen, setProbeOpen] = useState(false);
  const [busyFile, setBusyFile] = useState<string | null>(null);
  /**
   * 批量选择（issue #553）：按 uid 记选中项——停用走改名回退时文件名会加
   * `.disabled`，按文件名记会立刻失配；uid 在账号生命周期内稳定。
   */
  const [selectedUids, setSelectedUids] = useState<Set<string>>(new Set());
  const [batchBusy, setBatchBusy] = useState(false);
  /**
   * 列表的检索 / 状态筛选 / 排序 / 页码（P1-3）。
   *
   * 这四件事**全在客户端做**：一次请求就把整个分组的账号都拿回来了（`accountApi.list`
   * 不分页），所以改条件既不重新取数、也不会边打字边发请求——不需要防抖。
   * 日志页那边是**服务端**筛选（每个条件都是查询参数），所以那边的文本框必须防抖，
   * 两页的差别来自数据在哪一侧，不是风格不一致。
   */
  const [q, setQ] = useState('');
  const [statusGroup, setStatusGroup] = useState<GroupFilter>('all');
  const [dailyGroup, setDailyGroup] = useState(false);
  useEffect(() => watchExpiryDailyGroup(setDailyGroup), []);
  const [sort, setSort] = useState<SortKey>('default');
  const [sortDirection, setSortDirection] = useState<SortDirection>('asc');
  /**
   * 排序档位与升降序记在浏览器本地：刷新 / 重开浏览器保持最后的选择。
   *
   * 首帧固定按默认值渲染，挂载后再读偏好回填——服务端预渲染读不到
   * localStorage，首帧就读会产生 hydration 不一致（仪表盘图表类型同款处理，
   * 偏好本体见 lib/display-prefs.ts）。
   */
  useEffect(() => {
    setSort(getAccountsSort());
    setSortDirection(getAccountsSortDirection());
  }, []);
  useEffect(() => {
    setRoutingMode(readAccountRoutingMode());
    setRoutingLoaded(true);
  }, []);
  /**
   * 自定义顺序（拖拽排序）：uid 数组，存在**服务端**（server/services/accountorder.py）。
   *
   * 为什么不做浏览器本地存储：顺序是这份部署的共享视图 —— 同一个面板可能有多人
   * 使用、也可能换设备打开，本地存会让每个人看到不同的顺序。它只影响展示顺序，
   * 不影响上游选号。
   */
  const [manualOrder, setManualOrder] = useState<string[]>([]);
  /** 正在被拖动的账号 uid；null = 没在拖（行上据此出高亮） */
  const [draggingUid, setDraggingUid] = useState<string | null>(null);
  const [page, setPage] = useState(1);
  /**
   * 每页显示多少个账号。
   *
   * 首帧用默认值、挂载后再读偏好：服务端预渲染读不到 localStorage，直接读会让
   * SSR 与客户端首帧不一致（同 layout 里那几处偏好的处理）。
   */
  const [pageSize, setPageSize] = useState<PageSize>(DEFAULT_PAGE_SIZE);
  /**
   * 账号分组（多账号池）：一个分组 = 一套上游实例（账号池）。
   * null = 默认分组（升级前那套，行为逐字不变）；其余 = 上游记录的 id。
   */
  const [groupId, selectGroup] = useState<number | null>(null);
  const [flowTarget, setFlowTarget] = useState<{key: string; trigger: HTMLButtonElement} | null>(null);
  const [reserveTarget, setReserveTarget] = useState<{
    account: Account;
    upstreamId: number | null;
  } | null>(null);
  function setGroupId(id: number | null) {
    if (id === groupId) return;
    creditsGeneration.current += 1;
    setReserveTarget(null);
    setFlowTarget(null);
    setLogin(null);
    setConfirmingLogins(new Map());
    setProbeOpen(false);
    setTaskTarget(null);
    selectGroup(id);
  }
  const [groupDialogOpen, setGroupDialogOpen] = useState(false);
  const [moveTarget, setMoveTarget] = useState<Account | null>(null);
  const [checkinAllBusy, setCheckinAllBusy] = useState(false);
  /** 每个账号积分是实时查询还是命中缓存（含缓存已存在秒数） */
  const [creditsMeta, setCreditsMeta] = useState<Record<string, BalanceMeta>>({});
  /**
   * 查到的积分按 uid 单独存一份，渲染时再叠加到账号上。
   * 不能直接改写账号列表：积分请求与账号列表是并发的，
   * 积分常常先返回，那时列表还是空的，就地改写会落空。
   */
  const [liveCredits, setLiveCredits] = useState<Record<string, number>>({});
  /**
   * 进页面时那次「自动拉实时积分」失败了。
   *
   * 这一次失败**不是致命的**：上游 `/status` 里带着一份快照积分，界面会照常显示，
   * 并打上「上游快照」标签、用弱化的颜色。问题在于**用户看不出「为什么是快照」**
   * ——快照可能滞后数小时（上游按小时刷新），而用户会以为这就是当前余额。
   * 所以这里如实记下，并在积分列旁给一句说明（原实现是裸 `catch {}` 吞掉）。
   */
  const [creditsFailed, setCreditsFailed] = useState(false);
  const [creditsBusy, setCreditsBusy] = useState(false);
  // 即时锁用于拦截同一轮双击。切分组后，旧响应和 finally 都不能改新组状态。
  const creditsGeneration = useRef(0);
  const creditsRequest = useRef<Set<string> | null>(null);

  // 余额和来源同时替换。查询期间改了凭证或刚完成签到的账号，跳过更早发出的结果。
  const applyCredits = useCallback((
    data: {credits: Record<string, number | null>; meta?: Record<string, CreditsMeta>},
    replace: boolean, pending?: Set<string>,
  ) => {
    const balances = updateLiveCredits(data.credits);
    const restrictedUntil = Date.now() + CREDIT_RESTRICTION_MS;
    const meta = Object.fromEntries(Object.entries(data.meta ?? {})
      .filter(([uid, item]) => Object.hasOwn(balances, uid) || item?.auth_status === 'account_restricted')
      .map(([uid, item]) => [uid, item.auth_status === 'account_restricted' ? {...item, restrictedUntil} : item]));
    function merge<T>(prev: Record<string, T>, incoming: Record<string, T>) {
      const next = replace ? {...incoming} : {...prev, ...incoming};
      for (const uid of Object.keys(data.credits)) {
        if (!Object.hasOwn(incoming, uid)) delete next[uid];
      }
      for (const uid of pending ?? []) {
        if (Object.hasOwn(prev, uid)) next[uid] = prev[uid];
        else delete next[uid];
      }
      return next;
    }
    setLiveCredits((prev) => merge(prev, balances));
    setCreditsMeta((prev) => {
      const next: Record<string, BalanceMeta> = merge(prev, meta);
      for (const [uid, item] of Object.entries(data.meta ?? {})) {
        if (pending?.has(uid) || !item?.account_revision || item.auth_status) continue;
        const old = prev[uid];
        if (Object.hasOwn(balances, uid) && item.credit_checked_at) {
          next[uid] = {...item, lastConfirmed: balances[uid]};
        } else if (item.credit_query_failed && old?.account_revision === item.account_revision &&
            old.credit_checked_at && old.lastConfirmed !== undefined) {
          // 只保留同一会话的展示值。续期、重登、受限、主动清空及无限额都不沿用。
          next[uid] = {...item, credit_checked_at: old.credit_checked_at,
            credit_breakdown: old.credit_breakdown, lastConfirmed: old.lastConfirmed, expiries: []};
        }
      }
      return next;
    });
  }, []);

  const resetBalances = useCallback((uids: string[]) => {
    if (!uids.length) return;
    for (const uid of uids) creditsRequest.current?.add(uid);
    applyCredits({credits: Object.fromEntries(uids.map((uid) => [uid, null]))}, false);
  }, [applyCredits]);

  /**
   * 账号池 = 这一页的**主数据**，单独一个 hook。
   *
   * 为什么不让它和上游状态同 hook：`isInitialLoading` / `isInitialFailed` 的判据是
   * 「**这一组**里有没有任何一个字段成功」。掺进上游状态之后，上游恰好返回 200 就能
   * 把「账号池还没到」判成「已就绪」——界面于是渲染出一个空列表，而账号其实还在路上。
   * 单独一个字段，这两个标记才精确等于「账号池取到了没有」。
   *
   * `groupId` 进 `deps` 而不是 `refreshDeps`：切分组换的是**数据集**，不是查询范围。
   * 留着上一组的账号渲染，分组按钮已经写着新分组了、列表却还是旧分组的人——那正是
   * 这个 hook 要消灭的谎话（同 `tasks` 的 `realm`）。
   */
  const {values, errors, isInitialLoading, isInitialFailed, isRefreshing, reload} =
    useAsyncAll({pool: () => accountApi.list(groupId)}, [groupId]);

  /**
   * 当前分组的**上游状态**（冷却 / 成功计数 / 池内成员）。
   *
   * 单独一个 hook：它失败时账号列表仍然是好的，只是每个号的状态只能标成「未知」
   * （`mergePoolStatus` 的既定行为，见 lib/account-status 的注释——刻意不标「未加载」，
   * 那会把「连不上上游」误报成「账号文件坏了」）。所以它**不该**把整页判成失败，
   * 请求失败、状态接口明确未连接和账号文件尚未同步都需要单独说明。
   */
  const poolStatus = useAsyncAll({upstream: () => upstreamApi.status(groupId)}, [groupId]);

  /**
   * 分组清单**单独一个 hook**：它不随 `groupId` 变化（列的是所有分组）。
   *
   * 若与账号池同 hook，切分组时 `deps` 变化会把 `groups` 一并清空 —— 分组切换条
   * 会消失，而**如果这次请求恰好失败，切换条就再也回不来了**，用户被困在一个
   * 打不开的分组里。同理它也单独承担自己的失败，不把账号列表拖成错误态。
   */
  const groupList = useAsyncAll({groups: () => upstreamsApi.list()}, []);
  const {reload: reloadStatus} = poolStatus;
  const {reload: reloadGroups} = groupList;

  /** 账号池；`undefined` = 还没取到（首屏加载中，或它自己失败了） */
  const accounts: Account[] | undefined = values.pool?.accounts;
  useEffect(() => {
    if (!('pool' in errors) && [...confirmingLogins.values()].includes(null)) {
      setConfirmingLogins(prev => new Map([...prev].filter(([, request]) => request !== null)));
    }
  }, [errors, confirmingLogins]);
  // 导入、其他管理员重登和上游自动续期都可能在不换 UID 的情况下替换文件。
  // 兼容未返回 revision 的旧服务。丢弃旧值，同时让旧的在途请求不再覆盖新列表。
  const previousSessions = useRef<{groupId: number | null; keys: Map<string, string>} | null>(null);
  useLayoutEffect(() => {
    if (!accounts) return;
    const keys = new Map(accounts.map(a => [a.uid, accountSessionKey(a)]));
    const previous = previousSessions.current;
    previousSessions.current = {groupId, keys};
    const stale = new Set<string>();
    const now = Date.now();
    if (previous?.groupId === groupId) {
      for (const uid of previous.keys.keys()) {
        if (!keys.has(uid)) stale.add(uid);
      }
    }
    for (const a of accounts) {
      const meta = creditsMeta[a.uid];
      if (meta?.restrictedUntil && meta.restrictedUntil <= now) stale.add(a.uid);
      const old = previous?.groupId === groupId ? previous.keys.get(a.uid) : undefined;
      if (old && old !== keys.get(a.uid) && !(meta?.account_revision && creditMatchesAccount(a, meta))) {
        stale.add(a.uid);
      }
    }
    if (stale.size) resetBalances([...stale]);
  }, [accounts, creditsMeta, groupId, resetBalances]);
  // useAsyncAll 在刷新失败时保留上一次的值，旧的“在线”不能覆盖最新的禁用或失效信息。
  const upstreamFailed = 'upstream' in poolStatus.errors;
  const upstream: UpstreamStatus | null = upstreamFailed ? null : poolStatus.values.upstream ?? null;
  const groups = groupList.values.groups?.items ?? EMPTY_GROUPS;
  /**
   * 当前分组的元信息：manageable = 该分组配了本地账号目录（可加 / 移 / 删账号）。
   * 与账号池同一次响应，所以直接从它派生，不再单独存一份（少一处会不同步的状态）。
   */
  const groupInfo = values.pool
    ? {name: values.pool.upstream?.name || '', manageable: values.pool.manageable !== false}
    : null;

  /** 分组清单没取到 → 切换条上只剩「默认分组」，看着像没有别的分组 */
  const groupsFailed = 'groups' in groupList.errors;
  const canViewGroupUsage = isAdmin && groupInfo?.manageable === true &&
    (groupId === null || (!groupsFailed && groups.some(group => group.id === groupId && group.enabled)));

  /**
   * 刷新：三份数据各刷各的。
   *
   * 返回值合并成「是否全部成功」——本页有若干「先写再刷新」的动作（签到、删账号、
   * 移分组…），它们要能区分「写失败」与「写成功但列表没刷上」，后者绝不能报成前者。
   */
  const reloadAll = useCallback(async () => {
    const [a, b, c] = await Promise.all([reload(), reloadStatus(), reloadGroups()]);
    return a && b && c;
  }, [reload, reloadStatus, reloadGroups]);

  // 保存后立即读文件，再等过上游 5 秒重载和面板 4 秒列表缓存，核对运行值。
  const reserveCheck = useRef<number | undefined>(undefined);
  useEffect(() => () => window.clearTimeout(reserveCheck.current), [groupId]);
  function afterReserveSaved() {
    void reloadAll();
    window.clearTimeout(reserveCheck.current);
    reserveCheck.current = window.setTimeout(() => { void reload(); }, 6500);
  }

  // 只有会话管理员可以查看桌面状态。未配置时不显示操作或警告。
  const [desktopStatus, setDesktopStatus] =
    useState<Awaited<ReturnType<typeof accountApi.desktopStatus>> | null>(null);
  const desktop = desktopSwitchState(isAdmin, desktopStatus);
  const loadDesktopStatus = useCallback(async () => {
    if (!isAdmin) {
      setDesktopStatus(null);
      return;
    }
    try {
      const r = await accountApi.desktopStatus();
      setDesktopStatus(r.ok ? r : null);
    } catch {
      setDesktopStatus(null);
    }
  }, [isAdmin]);
  useEffect(() => { void loadDesktopStatus(); }, [loadDesktopStatus]);

  // 打开页面时自动拉一次实时积分：上游 /status 的 credits 可能滞后数小时，
  // 首次进入应展示真实余额。服务端有 TTL 缓存，重复进入不会频繁请求。
  useEffect(() => {
    const generation = ++creditsGeneration.current;
    const pending = creditsRequest.current = new Set<string>();
    setCreditsBusy(true);
    // 换分组就换了一套账号，上一组的实时积分/缓存元信息不再适用，先清掉；
    // 否则同一个 uid 在两组的账目会串味。
    setLiveCredits({});
    setCreditsMeta({});
    setCreditsFailed(false);
    (async () => {
      try {
        // 开发模式会连续挂载两次，先让已卸载的这一轮退出。
        await Promise.resolve();
        if (generation !== creditsGeneration.current) return;
        const r = await accountApi.refreshCredits(false, groupId);
        if (generation !== creditsGeneration.current) return;
        applyCredits(r, true, pending);
        if (r.failed?.length) void reload();
      } catch {
        // 这次没取到**不是**致命的：上游 /status 自带快照值，界面会照常显示并标注
        // 「上游快照」。但不能像原来那样裸吞——用户会以为快照就是当前余额。
        // 记下来，由积分列旁的一句说明如实交代（见 creditsFailed）。
        if (generation === creditsGeneration.current) setCreditsFailed(true);
      } finally {
        if (generation === creditsGeneration.current) {
          creditsRequest.current = null;
          setCreditsBusy(false);
        }
      }
    })();
    return () => {
      creditsGeneration.current += 1;
    };
  }, [applyCredits, groupId, reload]);

  // 上游状态（冷却 / 成功计数等）会随时间变化，页面停留时定时刷新，
  // 否则会一直显示打开页面那一刻的旧数据。
  //
  // 走 reload（刷新模式）：只把新数据换上去，**不**重走首屏流程——否则骨架会每
  // 30 秒闪一次。分组清单不随心跳刷新（它变的是「有哪些分组」，不是运行时状态）。
  //
  // 心跳同时刷**上游状态**（poolStatus）：只刷账号池的话，页头那组「可用 / 冷却」
  // 会停在进页面那一刻；账号行内的冷却来自 pool 的合并结果，本来就会刷。
  const heartbeatReload = useCallback(
    () => { void reload(); void reloadStatus(); },
    [reload, reloadStatus]);
  useHeartbeat(heartbeatReload, 30000);

  /** 单号与整组共享刷新逻辑。只读用户重试时仍使用缓存策略。 */
  const refreshCredits = useCallback(async (force: boolean, file?: string) => {
    const generation = creditsGeneration.current;
    if (creditsRequest.current) return;
    const pending = creditsRequest.current = new Set<string>();
    setCreditsBusy(true);
    try {
      const r = await accountApi.refreshCredits(force, groupId, file);
      if (generation !== creditsGeneration.current) return;
      if (!file) setCreditsFailed(false);
      applyCredits(r, !file, pending);
      if (!r.failed?.length) {
        notify.ok(t('accounts.creditsRefreshed'), t('accounts.creditsRefreshedDetail', {ok: r.succeeded, total: r.total}));
      } else {
        notify.warn(t('accounts.creditsPartial'), t('accounts.creditsPartialDetail', {ok: r.succeeded, total: r.total}));
      }
      // 积分查询可能置位或清除登录告警。只读账号列表，不再发起第二轮余额查询。
      void reload();
    } catch (e) {
      if (generation !== creditsGeneration.current) return;
      // 请求整体失败同样不能让上次的“实时”标签残留。按本次查询范围回退到快照。
      const uid = file && accounts?.find((a) => a.file === file)?.uid;
      if (!file) {
        applyCredits({credits: {}}, true, pending);
        setCreditsFailed(true);
      } else if (uid) {
        applyCredits({credits: {[uid]: null}}, false, pending);
      }
      notify.err(errText(e));
    } finally {
      if (generation === creditsGeneration.current) {
        creditsRequest.current = null;
        setCreditsBusy(false);
      }
    }
  }, [accounts, applyCredits, groupId, reload, t]);

  /** 一键刷新所有账号的 accessToken（真的续期，末尾只重载一次上游） */
  const [refreshTokensBusy, setRefreshTokensBusy] = useState(false);
  const refreshAllTokens = useCallback(async () => {
    const generation = creditsGeneration.current;
    setRefreshTokensBusy(true);
    try {
      const r = await accountApi.refreshAllTokens(groupId);
      if (generation !== creditsGeneration.current) return;
      resetBalances((r.results ?? []).filter((a) => a.ok).map((a) => a.uid));
      const counts = {ok: r.succeeded, total: r.total};
      const pending = r.succeeded > 0 && r.reload_required !== false && !r.reload_triggered;
      if (!r.total) {
        notify.info(t('dashboard.noAccounts'));
      } else if (r.succeeded === r.total && !pending) {
        notify.ok(
          t('accounts.refreshTokensDone'),
          r.reload_triggered ? t('accounts.refreshTokensDoneDetail', counts)
            : t('accounts.refreshTokensPartialDetail', counts),
        );
      } else {
        // 写入新凭证与上游重载是两步。网络或限流也会造成部分失败，
        // 不能一律提示重新登录。这里只展示首条失败原因，不展开整个账号清单。
        const failed = r.total - r.succeeded;
        notify.warn(
          failed ? t('accounts.refreshTokensPartial', {failed}) : t('accounts.refreshTokensDone'),
          [
            t('accounts.refreshTokensPartialDetail', counts),
            pending && t('accounts.refreshTokensReloadPending'),
            r.results?.find((result) => !result.ok)?.message,
          ].filter(Boolean).join(' '),
        );
      }
      await reloadAll();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setRefreshTokensBusy(false);
    }
  }, [reloadAll, resetBalances, groupId, t]);

  /** 批量签到：逐账号记录结果 */
  const checkinAll = useCallback(async () => {
    setCheckinAllBusy(true);
    try {
      const r = await accountApi.checkinAll(groupId);
      const notice = checkinNotice(r, t);
      notify[notice.level](notice.title, notice.detail);
      await reloadAll();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setCheckinAllBusy(false);
    }
  }, [reloadAll, groupId, t]);

  /**
   * 将本地 auths 文件与上游账号池状态按 uid 合并。
   *
   * 合并与分档规则都在 `lib/account-status` 里——首页的健康快照要用**同一套**
   * 规则（此前它只看 Token 有效期，于是同一个账号首页说「在线」、这里说
   * 「未加载」，用户看到自相矛盾的面板）。
   */
  const merged = useMemo(() => mergePoolStatus(accounts ?? [], upstream).map((a) => {
    // 授权已落盘，但 /accounts 和 /status 会先后返回。不能把旧会话的认证失败
    // 叠到新凭证上，也不能在核对结束之前宣称账号已恢复。保留手动停用和政策限制。
    if (confirmingLogins.has(a.uid) && !isAccountBanned(a) && !isAccountAmbiguous(a) && !isRealmUnavailable(a)) {
      return {
        ...a, poolUnknown: true, in_pool: undefined, needs_relogin: false, auth_status: null,
        creditRestricted: false, credits: null, checkin_supported: false, expires_at: 0,
        disabled: null, disabled_reason: '', cooling: null, cool_reason: '',
      } satisfies Account;
    }
    return withCreditStatus(a, creditsMeta[a.uid]);
  }), [accounts, upstream, creditsMeta, confirmingLogins]);

  // 以实际执行选号的后端为准，包括 localhost 与回环地址、目录别名。
  // 旧版本未返回该字段时，仅在同址且目录明确独立时说明本地组的启停规则。
  const sharedInstance = useMemo(() => {
    if (groupId == null) return false;             // 默认分组自己不算
    if (typeof values.pool?.local_group_pool === 'boolean') return values.pool.local_group_pool;
    const cur = groups.find((g) => g.id === groupId);
    if (typeof cur?.local_group_pool === 'boolean') return cur.local_group_pool;
    const def = groups.find((g) => g.is_default);
    if (!cur?.auth_dir || !def || cur.auth_dir === def.auth_dir) return false;
    const addr = String(cur.base_url || '').trim();
    return addr !== '' && addr === String(def.base_url || '').trim();
  }, [groupId, groups, values.pool?.local_group_pool]);
  const localSingle = sharedInstance ? groups.find((g) => g.id === groupId)?.local_single_account === true : undefined;

  /**
   * 按当前版本过滤。
   *
   * 上游是单实例双版本共存，账号池里两种账号都有；不区分的话切到国际版
   * 仍会看到国内版账号（反之亦然），「切换」就没有意义了。
   * 存量账号没有 realm 字段，后端按域名回退（多为 cn），与升级前一致。
   */
  const visible = useMemo(
    () => merged.filter((a) => (a.realm ?? 'cn') === realm),
    [merged, realm],
  );
  const routable = useMemo(() => visible.filter((a) =>
    !isRealmUnavailable(a) && !isAccountAmbiguous(a) && !confirmingLogins.has(a.uid)), [visible, confirmingLogins]);
  const statusIssue = useMemo(() => poolStatus.isInitialLoading ? null : upstreamStatusIssue(upstream, routable),
    [poolStatus.isInitialLoading, upstream, routable]);
  useEffect(() => {
    if (taskTarget && !routable.some((a) => accountSessionKey(a) === accountSessionKey(taskTarget))) {
      setTaskTarget(null);
    }
  }, [routable, taskTarget]);
  // 只用当前名单中的账号打开。换组、换版、换证或账号消失时同步卸载，丢弃旧响应。
  const flowAccount = flowTarget && groupInfo?.manageable
    ? visible.find(a => accountSessionKey(a) === flowTarget.key && !isAccountAmbiguous(a))
    : null;
  useEffect(() => {
    if (flowTarget && !flowAccount) setFlowTarget(null);
  }, [flowTarget, flowAccount]);

  /**
   * 各状态组（外加「全部」）的条数，给筛选按钮上的数字。
   *
   * 只受**搜索**影响，**不**受状态筛选影响：否则选中「需处理」之后其余按钮全变成 0，
   * 看不出池子本来的分布，也就失去了「一眼扫过」的意义。
   */
  const counts = useMemo(
    () => groupCounts(visible.filter((a) => matchesQuery(a, q)), groupOf),
    [visible, q],
  );

  /**
   * 搜索 + 状态筛选 + 排序之后的结果（还没分页）。
   *
   * `creditOf` 必须带上刚查到的**实时**积分：排序用的得是用户看到的那份数字，
   * 否则会出现「按积分排序、显示出来的数值顺序却是乱的」——而且不报错。
   */
  const filtered = useMemo(
    () =>
      selectAccounts(visible, {q, group: statusGroup, sort, direction: sortDirection}, {
        groupOf,
        creditOf: (a) => accountBalance(a, liveCredits) ?? null,
        orderRank: (a) => {
          const i = manualOrder.indexOf(a.uid);
          return i < 0 ? null : i;
        },
      }),
    [visible, q, statusGroup, sort, sortDirection, liveCredits, manualOrder],
  );

  /**
   * 读回「每页多少个」偏好。读不到 / 值不合法就保持默认。
   * 依赖为空：这是**挂载时读一次**的阅读偏好，不随筛选或分页变化。
   */
  useEffect(() => {
    try {
      const raw = Number(window.localStorage.getItem(PAGE_SIZE_STORAGE_KEY));
      if (isPageSize(raw)) setPageSize(raw);
    } catch { /* 隐私模式 / 被禁用：按默认走，不影响其它功能 */ }
  }, []);

  /** 切换每页条数：页码归位到第 1 页 —— 第 N 页在新页大小下已不是同一批账号了。 */
  const changePageSize = useCallback((next: PageSize) => {
    setPageSize(next);
    setPage(1);
    try {
      window.localStorage.setItem(PAGE_SIZE_STORAGE_KEY, String(next));
    } catch { /* 写不进去只影响下次打开时的默认值 */ }
  }, []);

  const paged = useMemo(
    () => paginate(filtered, page, pageSize),
    [filtered, page, pageSize],
  );

  const pageUids = useMemo(() => Array.from(paged.rows, (a) => a.uid), [paged.rows]);
  /** 当前选中且在列表里可见的账号（被删 / 被过滤掉的不计入）。 */
  const selectedAccounts = useMemo(
    () => visible.filter((a) => selectedUids.has(a.uid)),
    [visible, selectedUids],
  );
  const batchEnableBlocked = selectedAccounts.some(isAccountAmbiguous)
    ? 'creditQueue.reason.ambiguous'
    : selectedAccounts.some((a) => isRealmUnavailable(a))
      ? 'accounts.realmUnavailableTitle'
      : selectedAccounts.some((a) => isAccountBanned(a) || sessionInvalid(a)) ? 'accounts.batchEnableBlocked' : null;
  /** 当前筛选结果里已选中的数量——决定「选择全部筛选结果」按钮是否还需要出现。 */
  const selectedFilteredCount = useMemo(
    () => filtered.filter((a) => selectedUids.has(a.uid)).length,
    [filtered, selectedUids],
  );
  const allPageSelected = pageUids.length > 0 && pageUids.every((uid) => selectedUids.has(uid));
  const somePageSelected = !allPageSelected && pageUids.some((uid) => selectedUids.has(uid));

  const toggleSelected = useCallback((uid: string) => {
    setSelectedUids((prev) => {
      const next = new Set(prev);
      if (next.has(uid)) next.delete(uid);
      else next.add(uid);
      return next;
    });
  }, []);

  /** 表头全选：只作用于当前页（与表头复选框的视觉范围一致）。 */
  const togglePageSelected = useCallback(() => {
    setSelectedUids((prev) => {
      const next = new Set(prev);
      const all = pageUids.length > 0 && pageUids.every((uid) => prev.has(uid));
      for (const uid of pageUids) {
        if (all) next.delete(uid);
        else next.add(uid);
      }
      return next;
    });
  }, [pageUids]);

  /** 选中当前筛选结果里的全部账号（跨页批量操作时不用一页页勾）。 */
  const selectAllFiltered = useCallback(() => {
    setSelectedUids((prev) => {
      const next = new Set(prev);
      filtered.forEach((a) => next.add(a.uid));
      return next;
    });
  }, [filtered]);

  const clearSelection = useCallback(() => setSelectedUids(new Set()), []);

  /**
   * 页码越界时在**渲染期**夹回来（删掉一个账号、或改筛选让条数变少就会越界）。
   *
   * 用渲染期纠正而不是 `useEffect`：后者会先用旧页码提交一帧空表，用户看到表格
   * 闪一下「没有数据」再恢复。同日志页切版本的处理方式。
   */
  if (paged.page !== page) setPage(paged.page);

  /* ── 拖拽排序 ────────────────────────────────────────────────
   * 长按「头像 / 昵称」320ms 进入拖动，移动时实时改顺序，松手落库。
   * 用长按而不是直接拖，是因为这一格同时是文本：直接拖会让每次想选中昵称
   * 都变成挪行。拖动阈值 8px，超过就当"用户在选字/滚动"直接取消。
   */
  const dragPressRef = useRef<{uid: string; x: number; y: number; timer: number | null} | null>(null);
  const draggingRef = useRef<string | null>(null);
  const manualOrderRef = useRef<string[]>([]);
  const visibleRef = useRef<Account[]>([]);
  const dragStartOrderRef = useRef<string[]>([]);

  useEffect(() => { draggingRef.current = draggingUid; }, [draggingUid]);
  useEffect(() => { manualOrderRef.current = manualOrder; }, [manualOrder]);
  useEffect(() => { visibleRef.current = visible; }, [visible]);

  useEffect(() => {
    let alive = true;
    accountApi.order(groupId)
      .then((res) => { if (alive) setManualOrder(res.order ?? []); })
      // 取不到顺序不该让整页报错：退化成空顺序 = 后端顺序，用户仍能正常操作。
      .catch(() => { if (alive) setManualOrder([]); });
    return () => { alive = false; };
  }, [groupId]);

  /* 切换分组 / 版本就是换了一批账号：上一批的选中项不再有意义，直接清空。 */
  useEffect(() => { setSelectedUids(new Set()); }, [groupId, realm]);

  const persistOrder = useCallback(async (order: string[]) => {
    try {
      const res = await accountApi.saveOrder(order, groupId);
      setManualOrder(res.order ?? order);
      notify.ok(t('accounts.orderSaved'));
    } catch (exc) {
      notify.err(t('accounts.orderSaveFailed'), errText(exc));
    }
  }, [groupId, t]);

  useEffect(() => {
    function clearPress() {
      const press = dragPressRef.current;
      if (press?.timer) clearTimeout(press.timer);
      dragPressRef.current = null;
    }

    function onMove(e: PointerEvent) {
      const press = dragPressRef.current;
      if (press) {
        if (Math.abs(e.clientX - press.x) > 8 || Math.abs(e.clientY - press.y) > 8) clearPress();
        return;
      }
      const dragged = draggingRef.current;
      if (!dragged) return;
      e.preventDefault();

      const el = document.elementFromPoint(e.clientX, e.clientY) as HTMLElement | null;
      const target = el?.closest?.('tr[data-uid]') as HTMLElement | null;
      const overUid = target?.dataset.uid;
      if (!target || !overUid || overUid === dragged) return;

      const rect = target.getBoundingClientRect();
      const after = e.clientY > rect.top + rect.height / 2;
      setManualOrder((prev) => moveWithin(
        // 第一次拖动时顺序还是空的：以当前可见顺序为底稿，否则没有可插入的位置
        prev.length ? prev : visibleRef.current.map((a) => a.uid), dragged, overUid, after,
      ));
    }

    function onUp() {
      clearPress();
      if (!draggingRef.current) return;
      setDraggingUid(null);
      void persistOrder(manualOrderRef.current);
    }

    function onKey(e: KeyboardEvent) {
      if (e.key !== 'Escape' || !draggingRef.current) return;
      setManualOrder(dragStartOrderRef.current);
      setDraggingUid(null);
      dragPressRef.current = null;
    }

    document.addEventListener('pointermove', onMove, true);
    document.addEventListener('pointerup', onUp, true);
    document.addEventListener('pointercancel', onUp, true);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('pointermove', onMove, true);
      document.removeEventListener('pointerup', onUp, true);
      document.removeEventListener('pointercancel', onUp, true);
      document.removeEventListener('keydown', onKey);
    };
  }, [persistOrder]);

  function handleDragPointerDown(e: React.PointerEvent, a: Account) {
    // 顺序是**所有人**看到的，所以只有管理员能改（后端同样设了管理员门槛）
    if (!isAdmin || e.button !== 0) return;
    dragPressRef.current = {
      uid: a.uid,
      x: e.clientX,
      y: e.clientY,
      timer: window.setTimeout(() => {
        dragPressRef.current = null;
        dragStartOrderRef.current = manualOrderRef.current;
        // 别的排序档位下松手会被立刻覆盖回去，所以拖动前先切到自定义顺序。
        // 这是系统替用户做的临时切换，不写本地偏好——拖一下不该改掉用户
        // 自己选的默认视图（见 display-prefs.ts 的说明，测试有断言钉住）。
        setSort('manual');
        setDraggingUid(a.uid);
      }, 320),
    };
  }

  /** 三种「看不到账号」的原因，必须分开说——它们要用户做的事完全不同 */
  const noAccountsAtAll = merged.length === 0;
  const noAccountsInRealm = !noAccountsAtAll && visible.length === 0;
  const noMatch = visible.length > 0 && filtered.length === 0;

  /**
   * 换排序档位：状态与本地偏好一起写，刷新后保持。
   * `added` 档默认降序（新加的在前），换档时一并复位方向。
   */
  function chooseSort(v: SortKey) {
    const dir: SortDirection = v === 'added' ? 'desc' : 'asc';
    setSort(v);
    setSortDirection(dir);
    setPage(1);
    setAccountsSort(v);
    setAccountsSortDirection(dir);
  }

  /** 翻转升降序：同样写回本地偏好。 */
  function toggleSortDirection() {
    const next: SortDirection = sortDirection === 'asc' ? 'desc' : 'asc';
    setSortDirection(next);
    setAccountsSortDirection(next);
    setPage(1);
  }

  /** 清掉列表自己的筛选（不动分组，也不动版本）；排序档位一并复位回默认（偏好同步落盘） */
  function clearListFilters() {
    setQ('');
    setStatusGroup('all');
    setSort('default');
    setSortDirection('asc');
    setAccountsSort('default');
    setAccountsSortDirection('asc');
    setPage(1);
  }

  // 「全部签到」覆盖当前分组的两个版本，不受页面筛选影响。手动停用和
  // 不参与定时任务的账号可逐个签，但批量会跳过，不计入按钮上的待签数。
  const pendingCheckin = useMemo(
    () => merged.filter((a) => canCheckin(a, 'batch') && a.checkin_today == null).length,
    [merged],
  );

  /** 可尝试重登修复的账号数，不含上游封禁。 */
  const blockedCount = useMemo(
    () => visible.filter(needsRelogin).length,
    [visible],
  );

  /**
   * 上游「账号管理接口」（admin.enabled）开关。null = 未知/读取中/读取失败。
   *
   * 解封的最后一步要调上游的 revive 接口，而这组接口默认关闭（admin.enabled
   * 默认 false）。开关没开时，重登只换令牌、清不掉禁用位——因此「是否可解封」
   * 的提示必须区分两种情况，不能一概说「可通过解禁队列解封」误导用户。
   */
  const [adminApiEnabled, setAdminApiEnabled] = useState<boolean | null>(null);
  useEffect(() => {
    if (!isAdmin) return;
    let alive = true;
    // 切分组先回到「未知」：否则会拿上一个分组的开关状态去提示当前分组。
    // 非默认分组的面板读不到那套实例的 config.json，接口会回 null。
    setAdminApiEnabled(null);
    accountApi.adminApiStatus(groupId)
      .then((d) => { if (alive) setAdminApiEnabled(d.enabled); })
      .catch(() => { if (alive) setAdminApiEnabled(null); });
    return () => { alive = false; };
  }, [isAdmin, groupId]);

  function disabledHint(a: Account) {
    return t(availabilityTitleKey('disabled', a) ?? 'accounts.badgeDisabledTitle');
  }

  /** 执行单账号操作（签到 / 测活 / 刷新 / 删除），成功后同步底栏计数 */
  async function run(
    file: string,
    fn: () => Promise<unknown>,
    okMsg: string,
    options: {preferOkMsg?: boolean; resetBalance?: boolean} = {},
  ) {
    const generation = creditsGeneration.current;
    setBusyFile(file);
    try {
      const res = (await fn()) as {
        message?: string;
        status?: string;
        ok?: boolean;
        unconfirmed?: boolean;
        credits?: number | null;
        expiries?: CreditExpiry[];
        credit_breakdown?: CreditsMeta['credit_breakdown'];
        credit_checked_at?: number;
      };
      if (res.status === 'credit_reserve') {
        notify.info(t('accounts.probeStatusCreditReserve'), t('accounts.probeCreditReserveHint'));
        return;
      }
      const ok = res.ok !== false;
      const account = generation === creditsGeneration.current
        ? accounts?.find((a) => a.file === file) : undefined;
      const uid = account?.uid;
      if (uid && (res.credits !== undefined || (ok && options.resetBalance))) {
        // “今日已签”也可能返回空的 expiries。没有数值就不能把旧缓存标成实时。
        if (typeof res.credits === 'number' && Number.isFinite(res.credits)) {
          creditsRequest.current?.add(uid);
          applyCredits({
            credits: {[uid]: res.credits},
            meta: {[uid]: {account_revision: account.account_revision, cached: false,
              cache_age: null, expiries: res.expiries ?? [], credit_breakdown: res.credit_breakdown,
              credit_checked_at: res.credit_checked_at}},
          }, false);
        } else {
          resetBalances([uid]);
        }
      }
      const message = res.message && !(ok && options.preferOkMsg) ? tp(res.message) : okMsg;
      if (res.unconfirmed === true) notify.info(tp('未能确认签到活动，已跳过签到'));
      else (ok ? notify.ok : notify.err)(message);
      await reloadAll();
      window.dispatchEvent(new Event('workbuddy-manager:accounts-changed'));
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusyFile(null);
    }
  }

  /** 批量停用 / 启用（issue #553）：后端逐账号执行，末尾只重载一次上游。 */
  async function runBatchDisabled(disabled: boolean) {
    const targets = [...selectedAccounts];
    if (!targets.length || batchBusy || (!disabled && batchEnableBlocked)) return;
    setBatchBusy(true);
    try {
      const r = await accountApi.batchSetDisabled(
        targets.map((a) => a.file), disabled, groupId);
      if (r.failed === 0) {
        notify.ok(disabled
          ? t('accounts.batchDisabledDone', {n: r.succeeded})
          : t('accounts.batchEnabledDone', {n: r.succeeded}));
        setSelectedUids(new Set());
      } else {
        const firstIdx = r.results.findIndex((x) => x.ok === false);
        const first = firstIdx >= 0 ? r.results[firstIdx] : undefined;
        notify.warn(
          t('accounts.batchPartial'),
          t('accounts.batchPartialDetail', {
            ok: r.succeeded, failed: r.failed,
            file: targets[firstIdx]?.file ?? first?.file ?? '',
            message: first?.message ?? '',
          }),
        );
        // 成功的已经处理完，只保留失败项，方便原地重试。
        const failedUids = targets
          .filter((_, i) => r.results[i]?.ok === false)
          .map((a) => a.uid);
        setSelectedUids(new Set(failedUids));
      }
      await reloadAll();
      window.dispatchEvent(new Event('workbuddy-manager:accounts-changed'));
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBatchBusy(false);
    }
  }

  /** 批量删除（issue #553）：不可逆，删除凭证文件；整批只重载一次上游。 */
  async function runBatchDelete() {
    const targets = [...selectedAccounts];
    if (!targets.length || batchBusy) return;
    setBatchBusy(true);
    try {
      const r = await accountApi.batchRemove(targets.map((a) => a.file), groupId);
      if (r.failed === 0) {
        notify.ok(t('accounts.batchDeletedDone', {n: r.succeeded}));
        setSelectedUids(new Set());
      } else {
        const firstIdx = r.results.findIndex((x) => x.ok === false);
        const first = firstIdx >= 0 ? r.results[firstIdx] : undefined;
        notify.warn(
          t('accounts.batchPartial'),
          t('accounts.batchPartialDetail', {
            ok: r.succeeded, failed: r.failed,
            file: targets[firstIdx]?.file ?? first?.file ?? '',
            message: first?.message ?? '',
          }),
        );
        const failedUids = targets
          .filter((_, i) => r.results[i]?.ok === false)
          .map((a) => a.uid);
        setSelectedUids(new Set(failedUids));
      }
      await reloadAll();
      window.dispatchEvent(new Event('workbuddy-manager:accounts-changed'));
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBatchBusy(false);
    }
  }

  /**
   * 删除当前分组（只删面板记录，账号目录与文件不动）。
   *
   * 两道闸在后端：分组里还有账号、或有密钥绑着它 → 409 且说明数量，这里原样弹出。
   */
  async function deleteGroup(): Promise<boolean> {
    if (groupId == null) return false;
    try {
      await upstreamsApi.remove(groupId);
    } catch (e) {
      notify.err(errText(e));
      return false;
    }
    notify.ok(t('accounts.groupDeleted'));
    // 切回默认分组：`groupId` 进的是主数据的 `deps`，这一改就会自动清空重取，
    // 不需要再手工调一次（手工调反而会用**旧的** groupId 打一次废请求）。
    setGroupId(null);
    // 被删掉的那个分组得从切换条上消失——分组清单是另一个 hook，单独刷。
    try {
      await reloadGroups();
    } catch (e) {
      notify.err(errText(e));
    }
    return true;
  }

  function chooseRoutingMode(next: AccountRoutingEditorMode) {
    if (next === routingMode) return;
    if (routingMode === 'routing' && routingDirty) {
      setPendingRoutingMode(next);
      return;
    }
    setRoutingMode(next);
    writeAccountRoutingMode(next);
  }

  function confirmRoutingModeSwitch() {
    if (pendingRoutingMode) {
      setRoutingMode(pendingRoutingMode);
      writeAccountRoutingMode(pendingRoutingMode);
      setRoutingDirty(false);
      setPendingRoutingMode(null);
    }
  }

  /** 路由新版有未保存草稿时保护上下文切换（分组/版本）；否则立即执行。
   *  目标与当前上下文相同时不做任何切换/不弹确认（否则确认后 setRoutingDirty(false)
   *  会让面板仍脏但父级误以为已清空，后续切换绕过守卫）。 */
  function guardRoutingContextChange(
    apply: () => void,
    target?: {groupId?: number | null; realm?: 'cn' | 'global'},
  ): boolean {
    if (target && 'groupId' in target && target.groupId === groupId) return false;
    if (target && 'realm' in target && target.realm === realm) return false;
    if (isAdmin && routingMode === 'routing' && routingDirty) {
      setPendingContextChange(() => apply);
      return true;
    }
    return false;
  }

  function confirmContextChange() {
    const apply = pendingContextChange;
    setPendingContextChange(null);
    setRoutingDirty(false);
    apply?.();
  }

  async function confirmDeleteGroup() {
    setPendingDeleteGroup(false);
    // 删除失败（如分组非空/密钥绑定返回 409）时保留父级脏标记：路由编排面板仍挂载
    // 且仍持有未保存草稿，后续上下文切换守卫必须继续拦截。
    if (await deleteGroup()) setRoutingDirty(false);
  }

  // 顶层 CN/Global 切换在布局的 RealmToggle 中：编排脏稿时先拦截并确认。
  useEffect(() => {
    setRealmGuard((next, proceed) => {
      if (next === realm) return false;
      if (isAdmin && routingMode === 'routing' && routingDirty) {
        setPendingContextChange(() => () => {
          setRoutingDirty(false);
          proceed();
        });
        return true;
      }
      return false;
    });
    return () => setRealmGuard(null);
  }, [realm, isAdmin, routingMode, routingDirty, setRealmGuard]);

  /** 仅重启上游容器，不涉及单个账号，因此单独处理 */
  const [restarting, setRestarting] = useState(false);
  async function restartUpstream() {
    setRestarting(true);
    try {
      const res = await accountApi.restart(groupId);
      (res.ok ? notify.ok : notify.err)(res.message || t('accounts.restarted'));
      await reloadAll();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setRestarting(false);
    }
  }

  /** 添加账号和重登成功后都要等上游读取新凭证。 */
  const loginCheck = useRef<number | undefined>(undefined);
  useEffect(() => () => window.clearTimeout(loginCheck.current), [groupId]);
  function handleLoginSuccess(uid?: string) {
    if (uid) {
      resetBalances([uid]);
      const check = Symbol();
      setConfirmingLogins(prev => new Map(prev).set(uid, check));
      void reloadGroups();
      void Promise.all([reload(), reloadStatus()]).then(([loaded]) => {
        setConfirmingLogins(prev => {
          if (prev.get(uid) !== check) return prev;
          const next = new Map(prev);
          if (loaded) next.delete(uid);
          else next.set(uid, null);
          return next;
        });
      });
    } else {
      void reloadAll();
    }
    // 合并短时间内多次重登。等待文件重载和列表缓存到期后仅核对一次。
    window.clearTimeout(loginCheck.current);
    loginCheck.current = window.setTimeout(heartbeatReload, 6500);
  }

  /** 账号状态徽章（表格与移动端卡片共用）。
   *
   *  分档顺序与文案都取自 `lib/account-status`——首页的健康快照用**同一套**
   *  判定，两页因此不会对同一个账号给出不同说法（此前首页只看 Token 有效期，
   *  于是同一个账号首页说「在线」、这里说「未加载」）。
   *  这里只负责「怎么画」，不再自行判断。 */
  function renderStatus(a: Account) {
    if (confirmingLogins.get(a.uid) && !isAccountBanned(a) && !isAccountAmbiguous(a) && !isRealmUnavailable(a)) {
      return <Badge variant="secondary" className="rounded-full" role="status">{t('addAccount.checking')}</Badge>;
    }
    const tier = availabilityOf(a);
    const label = t(availabilityLabelKey(tier, a));

    if (tier === 'disabled') {
      const reason = disabledReasonText(a);
      // 悬停提示两行：封禁原因 + （管理员）解禁出路。
      // 为什么用 Tooltip 而不是原生 title：原生提示有 1~2 秒延迟且部分环境
      // 根本不弹（用户实测「移上去没效果」）；Radix Tooltip 悬停即显。
      // 移动端没有 hover，原因在下方卡片里直接铺一行小字（见移动端卡片区）。
      const tipLines = [
        reason ? t('accounts.disabledReason', {reason}) : null,
        disabledHint(a),
      ].filter(Boolean) as string[];
      return (
        <Tooltip>
          <TooltipTrigger asChild>
            <Badge variant="destructive" className="cursor-help rounded-full">
              {label}
            </Badge>
          </TooltipTrigger>
          {tipLines.length > 0 && (
            <TooltipContent className="max-w-[280px] py-2">
              <div className="space-y-1 text-left leading-4">
                {tipLines.map((line, i) => (
                  <p key={i}>{line}</p>
                ))}
              </div>
            </TooltipContent>
          )}
        </Tooltip>
      );
    }
    if (tier === 'disabledByPanel') {
      // 面板主动停用（改名）：中性灰而不是告警红——这是用户自己的选择，不是故障。
      return (
        <Badge
          variant="secondary"
          className="rounded-full text-muted-foreground"
          title={t(availabilityTitleKey(tier, a) ?? 'accounts.badgeDisabledByPanelTitle')}
        >
          {label}
        </Badge>
      );
    }
    if (tier === 'needsRelogin') {
      const title = availabilityTitleKey(tier, a);
      return (
        <Badge
          variant="secondary"
          className="rounded-full text-rose-600 dark:text-rose-400"
          title={title ? t(title) : undefined}
        >
          {label}
        </Badge>
      );
    }
    if (tier === 'creditRestricted' || tier === 'realmUnavailable') {
      const title = availabilityTitleKey(tier, a);
      return (
        <Badge variant="outline" className="max-w-full whitespace-normal rounded-full text-amber-600 dark:text-amber-400"
          title={title ? t(title) : undefined}>
          {label}
        </Badge>
      );
    }
    if (tier === 'riskPaused') {
      return <Badge variant="outline" className="rounded-full text-amber-600" title={t('risk.recovery')}>{label}</Badge>;
    }
    if (tier === 'manualDisabled') {
      // 上游状态位停用（issue #45）：同样中性灰，但提示文案不同——这条是
      // 状态位停用与改名退池对上游自动任务的影响不同，
      // 用户看不出机制差别，必须写清楚。停用原因也一并带上。
      const reason = String(a.manual_reason || '');
      const nl = String.fromCharCode(10);
      return (
        <Badge
          variant="secondary"
          className="rounded-full text-muted-foreground"
          title={t(availabilityTitleKey(tier, a) ?? 'accounts.badgeManualDisabledTitle') + (reason ? nl + reason : '')}
        >
          {label}
        </Badge>
      );
    }
    if (tier === 'expired') {
      return <Badge variant="destructive" className="rounded-full">{label}</Badge>;
    }
    // 上游状态这次没取到 —— 冷却 / 禁用 / 在不在池里**全都无从判断**。
    // 本地能确定的（令牌是否过期）已在分档里先判过，不受影响。
    if (tier === 'unknown') {
      return (
        <Badge
          variant="secondary"
          className="rounded-full text-muted-foreground"
          title={t(availabilityTitleKey(tier, a) ?? 'accounts.badgeUnknownTitle')}
        >
          {label}
        </Badge>
      );
    }
    if (tier === 'cooling') {
      // 带上「还要等多久」：只写「冷却中」的话用户不知道是几秒还是几小时，
      // 只能反复刷新碰运气。剩余时间是上游状态机给的权威值。
      const until = manualCoolingUntil(a);
      const secs = Math.max(a.cool_remaining_sec ?? 0, until ? Math.ceil((until - Date.now()) / 1000) : 0);
      const left = typeof secs === 'number' && secs > 0 ? fmtRemain(secs) : '';
      // 按**原因**分组展示：上游两类条目的含义完全不同，混在一起会误导——
      //   6004  → 这个模型被限流了（等一会儿就好）
      //   11102 → 这个账号根本没有这个模型（等多久都不会好，该换模型）
      // 上游的 reason 前缀就是判据（"6004 model rate limit" / "11102 model not available"）。
      const limited: string[] = [];
      const missing: string[] = [];
      // 枚举分隔符跟随语言：中文用「、」，拉丁语系用「, 」
      const sep = t('common.listSeparator');
      for (const m of rateLimitedModels(a)) {
        (m.reason.startsWith('11102') ? missing : limited).push(m.model);
      }
      const reasonKey = availabilityTitleKey(tier, a);
      const tip = [
        until ? t('accounts.coolingDeadline', {time: fmtDateTime(until)}) : '',
        reasonKey ? t(reasonKey) : '',
        // 降权要**排在剩余时间前面**：它是「为什么在冷却」的答案，而剩余时间
        // 只是「还要等多久」。先给原因，用户才知道该等还是该去查这个号。
        isDegraded(a)
          ? t('accounts.degradedReason', {n: a.consecutive_fails ?? 0})
          : '',
        left ? t('accounts.etaRecovery', {left}) : '',
        limited.length ? t('accounts.limitedModels', {models: limited.join(sep)}) : '',
        missing.length
          ? t('accounts.missingModels', {models: missing.join(sep)})
          : '',
      ]
        .filter(Boolean)
        .join('\n');
      const total = limited.length + missing.length;
      return (
        <Badge
          variant="secondary"
          className="max-w-full flex-wrap justify-start whitespace-normal rounded-full text-left text-amber-600 dark:text-amber-400"
          title={tip || undefined}
        >
          <span>{label}{left ? ` · ${left}` : ''}</span>
          {total > 0 && <span className="ml-1 opacity-70">{t('accounts.modelsCount', {count: total, n: total})}</span>}
        </Badge>
      );
    }
    // 「一直在失败，但状态看着正常」——上游对**未命中它那几条规则**的 4xx
    // （例如被 WAF 拦下的 403）只「换号不罚」：不冷却、不熔断、不禁用
    // （其 applyErrorPolicy 的 default 分支，为防雪崩而刻意如此）。于是这种
    // 账号在面板上一直显示「正常」，实际每次请求都失败，可持续几小时
    // （issue #14 报告的第二点）。我们能做的是**把它标出来** —— 否则用户
    // 只看到「状态正常」却一直在报错，完全无从下手。
    if (tier === 'neverSucceeded') {
      const errs = typeof a.err_total === 'number' ? a.err_total : 0;
      return (
        <Badge
          variant="secondary"
          className="rounded-full text-rose-600 dark:text-rose-400"
          title={t('accounts.badgeNeverSucceededTitle', {errs})}
        >
          {label}
        </Badge>
      );
    }
    // 上游没有加载这个账号 —— 它**不在账号池里，永远选不中**。
    //
    // 为什么必须单独标：面板读的是 auths/ 目录下的文件，上游读的才是池。
    // 上游 `LoadDir` 对解析失败的 auth 文件静默跳过（如 accessToken 为空），
    // 那种文件永远进不了池。此前我们会兜底显示「● 在线」——于是出现
    // 「面板全绿、调用却报没有健康账号」的矛盾，用户完全无从下手（实测反馈）。
    //
    // 也可能只是「刚添加、上游还没重载」，所以文案不写成故障，
    // 而是说明它尚未进入账号池、并给出可做的动作。
    if (tier === 'notLoaded') {
      const why = isAccountAmbiguous(a) ? t('creditQueue.reason.ambiguous') : String(a.invalid_reason || '');
      return (
        <Badge
          variant="secondary"
          className="rounded-full text-rose-600 dark:text-rose-400"
          title={why ? t('accounts.badgeNotLoadedWhy', {why}) : t('accounts.badgeNotLoadedTitle')}
        >
          {label}
        </Badge>
      );
    }
    return (
      <Badge variant="secondary" className="rounded-full text-emerald-600 dark:text-emerald-400">
        {label}
      </Badge>
    );
  }

  /** 账号级「不参与定时任务」（issue #437）徽章。
   *
   *  语义容易被误解成「停用」，所以文案必须写明**转发不受影响**：它只让签到 /
   *  保活 / 旅行 / 活跃 / 开学季 / 夜猫等任务跳过这个号，账号仍在号池里照常
   *  被选号。企业账号不支持签到（上游恒 400/10001），这是不退池的静音开关。 */
  function renderSkipTasksBadge(a: Account) {
    if (a.skip_tasks !== true) return null;
    return (
      <Badge
        variant="outline"
        className="shrink-0 rounded-full border-muted-foreground/30 px-1.5 py-0 text-[10px] font-normal text-muted-foreground"
        title={t('accounts.skipTasksBadgeTitle')}
      >
        <ListX className="mr-0.5 h-3 w-3" />
        {t('accounts.skipTasksBadge')}
      </Badge>
    );
  }

  /** 模型详情按需展开，避免长模型名或大量受限模型撑高账号行。 */
  function renderModelLimit(a: Account) {
    const limited = rateLimitedModels(a);
    if (!limited.length) return null;
    return (
      <Button
        variant="outline" size="sm"
        className="h-auto max-w-full cursor-pointer whitespace-normal rounded-lg px-2 py-1 text-left text-[11px] text-amber-600 dark:text-amber-400"
        aria-haspopup="dialog"
        onClick={() => setModelLimitTarget(a)}
      >
        {t('accounts.modelLimitBadge', {extra: limited.length > 1 ? ` +${limited.length - 1}` : ''})}
      </Button>
    );
  }

  /** 积分余额 + 数据来源标注。
   *  明确区分「实时」「缓存 x 秒前」与「上游快照」三种来源，避免把滞后的数字
   *  当成刚查到的。
   *
   *  为什么要单独标出「上游快照」（issue #56）：实时值取不到时（查询失败，或
   *  只读账号早先根本调不到该接口），界面会回退到上游 `/status` 的快照值 ——
   *  那是**上游上次调度这个账号时记下的**，可能滞后数小时，也可能仍是 0。
   *  实测只读账号看到两个账号显示 0（管理员视角是 6420 / 9353），而 0 会被当成
   *  「余额耗尽」用红色渲染，看起来像账号出了故障。
   *
   *  所以快照值：① 打「上游快照」标签；② **不用红色** ——「快照说 0」不等于
   *  「确实没积分」，不该报警。
   */
  function renderBalance(a: Account) {
    // 认证失效后旧快照与实时余额都不可信，具体原因已由状态徽章说明。
    if (sessionInvalid(a) || isAccountAmbiguous(a) || confirmingLogins.has(a.uid)) {
      return <span className="text-xs text-muted-foreground">—</span>;
    }
    const matches = creditMatchesAccount(a, creditsMeta[a.uid]);
    const meta = matches ? creditsMeta[a.uid] : undefined;
    const live = matches ? liveCredits[a.uid] : undefined;
    const last = live === undefined && !isRealmUnavailable(a) && meta?.credit_query_failed &&
      (meta.credit_checked_at ?? 0) >= (a.credit_checked_at ?? 0) ? meta.lastConfirmed : undefined;
    const history = last !== undefined;
    const value = accountBalance(a, history ? {[a.uid]: last} : liveCredits);
    const usage = canViewGroupUsage && !isRealmUnavailable(a) && a.file && (
      <OfficialUsageButton
        key={JSON.stringify([groupId, accountSessionKey(a)])}
        account={a}
        upstreamId={groupId}
        disabled={busyFile === a.file}
      />
    );
    if (value === null || value === undefined) {
      return (
        <span className="inline-flex items-center gap-1.5 text-xs text-muted-foreground">
          <span title={t('accounts.creditsNoneTitle')}>—</span>
          {usage}
        </span>
      );
    }
    const fromSnapshot = isRealmUnavailable(a) || live === undefined;
    // 列表缓存仅在当前账号文件仍匹配时带有核对时间。不能给网关快照套上实时明细。
    const previous = history || (fromSnapshot && !isRealmUnavailable(a) && !!a.account_revision &&
      !!a.credit_checked_at && a.credits === value);
    const details = history || !fromSnapshot ? meta : previous ? a : undefined;
    const tone = fromSnapshot
      ? 'text-muted-foreground'
      : value <= 0
        ? 'text-red-600 dark:text-red-400'
        : value < 200
          ? 'text-amber-600 dark:text-amber-400'
          : 'text-foreground';
    return (
      // 余额与来源放在首行，到期提示固定放在下方并左对齐。
      <span className="inline-flex min-w-0 max-w-full flex-col items-start gap-1.5">
        <span className="inline-flex min-w-0 max-w-full flex-wrap items-center gap-1.5">
          <CreditBalanceDetails key={JSON.stringify(['balance', groupId, accountSessionKey(a), fromSnapshot])}
            value={value} meta={details} history={previous}>
            <span className={`min-w-0 text-xs font-medium tabular-nums whitespace-normal [overflow-wrap:anywhere] ${tone}`}
              title={`${t('accounts.creditsTitle')}\n${fmtCreditDetail(value)}`}>
              {fmtCreditAmount(value)}
            </span>
          </CreditBalanceDetails>
          {fromSnapshot ? (
            <span
              className="rounded-full bg-muted px-1.5 py-0.5 text-[11px] leading-3 text-muted-foreground"
              title={previous ? fmtDateTime(details?.credit_checked_at) : t('accounts.snapshotTitle')}
            >
              {previous ? t('accounts.creditDetails.previous') : t('accounts.snapshot')}
            </span>
          ) : (
            meta &&
            (meta.cached ? (
              <span
                className="rounded-full bg-amber-500/15 px-1.5 py-0.5 text-[10px] leading-3 text-amber-600 dark:text-amber-400"
                title={t('accounts.cacheTitle')}
              >
                {meta.cache_age != null ? t('accounts.cacheAge', {n: meta.cache_age}) : t('accounts.cache')}
              </span>
            ) : (
              <span
                className="rounded-full bg-emerald-500/15 px-1.5 py-0.5 text-[10px] leading-3 text-emerald-600 dark:text-emerald-400"
                title={t('accounts.liveTitle')}
              >
                {t('accounts.live')}
              </span>
            ))
          )}
          {usage}
        </span>
        <CreditCountdown expiries={fromSnapshot ? undefined : meta?.expiries} dailyGroup={dailyGroup} />
      </span>
    );
  }

  function renderCredits(a: Account) {
    const balance = renderBalance(a);
    if (!a.file || groupInfo?.manageable === false) return balance;
    const canRead = groupInfo?.manageable && !!a.account_revision && !!a.uid &&
      !isAccountAmbiguous(a) && !confirmingLogins.has(a.uid);
    if (!canRead && !isAdmin) return balance;
    const points = a.credit_reserve ?? 0;
    const label = t('accounts.creditReserveTitle');
    const enabled = points > 0 || (a.active_credit_reserve ?? 0) > 0;
    const pending = enabled && points !== a.active_credit_reserve;
    const Icon = pending ? Clock3 : enabled ? ShieldCheck : Shield;
    const hint = pending ? t('accounts.creditReservePending')
      : enabled ? t('accounts.creditReserveActive') : label;
    return (
      <div className="flex min-w-0 max-w-full flex-col items-start gap-0.5">
        {balance}
        <div className="flex max-w-full flex-wrap items-center gap-x-2">
          {canRead && (
            <button type="button" aria-haspopup="dialog"
              className="inline-flex min-h-7 max-w-full items-center gap-1 rounded-sm text-start text-xs whitespace-normal text-muted-foreground hover:text-primary hover:underline focus-visible:outline-2 focus-visible:outline-ring"
              title={t('creditFlow.title')}
              onClick={event => setFlowTarget({key: accountSessionKey(a), trigger: event.currentTarget})}>
              <ListOrdered aria-hidden className="size-3.5 shrink-0" />
              {t('creditFlow.trigger')}
            </button>
          )}
          {isAdmin && (
            <button
              type="button"
              aria-haspopup="dialog"
              title={hint}
              disabled={busyFile === a.file}
              onClick={() => setReserveTarget({account: a, upstreamId: groupId})}
              className={
                'inline-flex min-h-7 max-w-full items-center gap-1 rounded-sm text-left text-xs tabular-nums ' +
                'whitespace-normal hover:text-primary hover:underline focus-visible:outline-2 focus-visible:outline-ring ' +
                (points > 0 ? 'font-medium text-foreground' : 'text-muted-foreground')
              }
            >
              <Icon aria-hidden="true" className="size-3.5 shrink-0" />
              <span className="min-w-0 break-words">
                {label}{points > 0 && <> <span className="inline-block">{fmtNumber(points)}</span></>}
                {enabled && <span className="sr-only"> {hint}</span>}
              </span>
            </button>
          )}
        </div>
      </div>
    );
  }

  useEffect(() => {
    let active = true;
    accountApi.proxies().then((data) => {
      if (!active) return;
      setProxyRoutes(data.routes);
      setProxyRegions(data.regions);
    }).catch((error) => { if (active) notify.err(errText(error)); });
    return () => { active = false; };
  }, []);

  /**
   * 要不要显示「线路」这一列。
   *
   * 线路表读自**上游配置**的 `proxies`：没配过时那个下拉里只有「直连」一项 —— 对绝大
   * 多数部署那只是一列噪声，还会让人以为能选却选不动（维护者复核补）。所以两种情况
   * 才显示：有线路可选，或者确实有账号绑着线路（配置被移除后仍要看得见、改得回来）。
   */
  const hasProxyUi = (proxyRoutes ?? []).length > 0
    || (accounts ?? []).some((a) => a.proxy);   // accounts 可能还没取到

  function renderProxy(a: Account) {
    const direct = a.proxy === '__direct__';
    if (!isAdmin) {
      return <span className="text-xs">{direct ? t('accounts.proxyDirectOnly') : (a.proxy || t('accounts.proxyDirect'))}</span>;
    }
    return (
      <Select value={direct ? '__direct__' : (a.proxy ? `route:${a.proxy}` : 'default')}
              disabled={proxyRoutes === null || busyFile === a.file}
              onValueChange={async (value) => {
                setBusyFile(a.file);
                try {
                  const next = value === 'default' ? ''
                    : value === '__direct__' ? '__direct__' : value.slice(6);
                  await accountApi.setProxy(a.file, next, groupId);
                  notify.ok(t('accounts.proxySaved'));
                  await reloadAll();
                } catch (error) { notify.err(errText(error)); }
                finally { setBusyFile(null); }
              }}>
        <SelectTrigger className="h-8 min-w-[100px] max-w-[155px] text-xs" aria-label={t('accounts.proxyLine')}>
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          <SelectItem value="default">{t('accounts.proxyDirect')}</SelectItem>
          <SelectItem value="__direct__">{t('accounts.proxyDirectOnly')}</SelectItem>
          {!direct && a.proxy && !(proxyRoutes ?? []).includes(a.proxy) &&
            <SelectItem value={`route:${a.proxy}`}>{a.proxy} ({t('accounts.proxyMissing')})</SelectItem>}
          <AccountProxyOptions groups={proxyGroups} />
        </SelectContent>
      </Select>
    );
  }

  function renderExpiry(a: Account) {
    if (sessionInvalid(a)) {
      return <span className="text-xs text-muted-foreground">{t('accounts.sessionInvalid')}</span>;
    }
    if (a.expires_at <= 0) {
      return <div className="w-[150px] max-w-full text-[11px] whitespace-normal text-muted-foreground">{t('metric.unknown')}</div>;
    }
    const pct = expiryBarPercent(a.remain_seconds, a.ttl_seconds);
    const vis = expiryVisual(a.remain_seconds);
    // 「有效期」是剩余时间，刷新会把它重新拉满，所以单看天数分不清
    // 「刚被保活续期」和「从没刷新过、还用着当初扫码的长令牌」。
    // 补一行签发时间（≈ 最近一次刷新）才能区分——后者是保活没覆盖到的隐患账号。
    const issued = a.issued_at ?? null;
    return (
      <div className="w-[150px] max-w-full whitespace-normal">
        <div className={`mb-1 text-[11px] font-medium tabular-nums ${vis.textClass}`}>
          {fmtRemain(a.remain_seconds)}
        </div>
        <div className="h-1.5 overflow-hidden rounded-full bg-border">
          <div className="h-full rounded-full motion-safe:transition-[width,background-color]" style={{width: `${pct}%`, background: vis.barColor}} />
        </div>
        {issued != null && (
          <div
            className="mt-1 text-[11px] text-muted-foreground"
            title={t('accounts.issuedAt', {at: fmtDateTime(issued)})}
          >
            {t('accounts.lastRenewed', {ago: fmtAgo(issued)})}
          </div>
        )}
      </div>
    );
  }

  /** 单账号操作按钮组 */
  function renderActions(a: Account) {
    if (confirmingLogins.has(a.uid)) {
      return <span className="text-xs text-muted-foreground">
        {t(confirmingLogins.get(a.uid) ? 'common.loading' : 'accounts.badgeUnknown')}
      </span>;
    }
    const busy = busyFile === a.file;
    // 单签不要求重新启用转发，仍检查系统禁用、会话失效与保护暂停。
    const unavailable = isRealmUnavailable(a) || isAccountAmbiguous(a);
    const checkinAllowed = canCheckin(a, 'single');
    // 活动任务仍是国内版专属；不能跟着签到一起对国际版放开。
    const canRunTasks = !unavailable && (a.realm ?? 'cn') === 'cn';
    // 今天已经签过：按钮转为「已签到」并禁用。
    // 为什么要在界面上拦：腾讯对重复签到回 10001（幂等成功），所以点下去「看着
    // 也能成功」——但每次都真打一次 RPC，还会在签到记录里堆一串「今日已签到」，
    // 把真正的失败记录挤下去。后端另有一道拦截（不发请求），这里是让用户
    // 一眼看出「不用再点了」，而不是点了之后才知道。
    const checkinDone = a.checkin_today != null;
    const checkinTitle = checkinDone
      ? t('accounts.checkinDoneTitle', {at: fmtDateTime(a.checkin_today as number)})
      : checkinAllowed ? t('accounts.checkin') : t('accounts.checkinUnavailable');
    // 本面板改名停用（issue #21）：账号退出上游账号池，仍可由面板手动单签。
    const paused = a.disabled_by_panel === true;
    // 上游状态位停用（issue #45）：**任务照常执行**是这条路的重点，所以签到 /
    // 测试 / 刷新 Token 这些操作仍然可用、也必须仍然可见——否则用户会以为
    // 「停用把签到也停了」，正好把这条路与改名那条的区别抹掉了。
    const viaBit = a.manual_disabled === true;
    const timedHold = manualCoolingUntil(a) !== null;
    // 上游**系统自动禁用**（12153 连败 / 11140 被封）：也不在选号池里
    // （`healthy()` 直接 false），但 `manual_disabled` 是 false。
    const autoDisabled = a.disabled === true;
    // 改名停用仍隐藏测试 / 刷新等操作。
    // 注意自动禁用**不算**——它的账号文件仍被上游加载、凭证仍然有效，测试/刷新
    // 恰恰是排查它为什么坏的手段（用户就是靠「连通性测试通过」确认凭证没问题的）。
    const off = paused || viaBit;
    // 上游限制或凭证失效时，“启用”无法恢复接单。保留手动停用入口，
    // 让用户可明确撤下固定账号，登录和启停仍是两个独立动作。
    const restricted = isAccountBanned(a);
    const invalid = sessionInvalid(a);
    const protectedHold = restricted || invalid;
    const stopped = off || (autoDisabled && !protectedHold);
    const blockedEnable = stopped && (protectedHold || unavailable);
    const toggleHint = blockedEnable
      ? isAccountAmbiguous(a) ? t('creditQueue.reason.ambiguous')
        : unavailable ? t('accounts.realmUnavailableTitle')
        : restricted ? disabledHint(a) : t(availabilityTitleKey('needsRelogin', a) ?? 'accounts.badgeNeedsReloginTitle')
      : stopped ? t('accounts.enableTitle') : t(protectedHold ? 'accounts.manualStopTitle' : 'accounts.disableTitle');
    const hasClearableState =
      a.cooling === true ||
      rateLimitedModels(a).length > 0 ||
      timedHold;
    // 手机卡片宽度只有 260–300px，必须换行（否则最右侧的停用/删除被裁掉）。
    // 桌面操作列 330px 定宽本按 10 个图标单行设计；新增「桌面端切换/切回」后
    // 最多 11 个，单行放不下会挤压前面图标 —— 统一允许 flex-wrap：屏幕放不下
    // 自动折到第二行（右对齐），不再强求 md 以上单行。
    return (
      <div className="flex flex-wrap justify-end gap-1">
        {/* 备注（issue #67）：只动本端库里的一行文本，不碰上游、不重启容器，
            所以放在最前——它是最轻的动作。任何状态下的账号都能写备注：
            停用的号恰恰更容易忘了它是谁。 */}
        <Button
          variant="ghost"
          size="icon"
          className="h-7 w-7 rounded-md"
          title={a.note ? t('accounts.noteEditTitle') : t('accounts.noteAdd')}
          disabled={busy}
          onClick={() => setNoteTarget(a)}
        >
          <StickyNote className={'h-3.5 w-3.5 ' + (a.note ? 'text-amber-600 dark:text-amber-400' : '')} />
        </Button>
        <AccountInviteButton account={a} />
        {/* 手写权重（issue #187）：上游选号的乘数，默认 1。
            与备注同一类「账号元数据」，所以挨着放；但它是**写上游账号文件**的，
            改完要重载上游才生效——弹窗里写清了这一点。设过权重（≠1）时图标染成
            主题色，否则一眼看不出这个号被特殊对待过。 */}
        <Button
          variant="ghost"
          size="icon"
          className="h-7 w-7 rounded-md"
          title={`${t('accounts.weight')}${a.weight ? ' ×' + a.weight : ''}`}
          disabled={busy}
          onClick={() => setWeightTarget(a)}
        >
          <Scale
            className={
              'h-3.5 w-3.5 ' + (a.weight ? 'text-primary' : '')
            }
          />
        </Button>
        {/* 不参与定时任务（issue #437）：只停任务、不退池。企业账号不支持签到
            （上游恒 400/10001），「临时停用」会把转发一起停掉，这个开关才是
            「保留转发、静音任务」的那一档。写的是上游 auth 文件，改完重载生效。 */}
        <Button
          variant="ghost"
          size="icon"
          className="h-7 w-7 rounded-md"
          title={a.skip_tasks ? t('accounts.skipTasksDisable') : t('accounts.skipTasksEnable')}
          disabled={busy}
          onClick={() => run(
            a.file,
            () => accountApi.setSkipTasks(a.file, a.skip_tasks !== true, groupId),
            a.skip_tasks ? t('accounts.skipTasksSavedOff') : t('accounts.skipTasksSavedOn'),
          )}
        >
          <ListX
            className={
              'h-3.5 w-3.5 ' + (a.skip_tasks ? 'text-primary' : '')
            }
          />
        </Button>
        {!unavailable && a.checkin_supported !== false && (
          <Button
            variant="ghost"
            size="icon"
            className={
              'h-7 w-7 rounded-md ' +
              (checkinDone
                ? 'text-emerald-600 hover:text-emerald-600 disabled:opacity-100 dark:text-emerald-400'
                : '')
            }
            title={checkinTitle}
            aria-label={checkinTitle}
            disabled={busy || checkinDone || !checkinAllowed}
            onClick={() => run(a.file, () => accountApi.checkin(a.file, groupId),
                               t('accounts.opDone'))}
          >
            {checkinDone ? <Check className="h-3.5 w-3.5" /> : <Gift className="h-3.5 w-3.5" />}
          </Button>
        )}
        {!unavailable && a.checkin_supported !== false && a.file && (
          <CheckinStatusButton
            key={JSON.stringify([groupId, accountSessionKey(a)])}
            account={a}
            upstreamId={groupId}
            disabled={busy || checkinAllBusy}
          />
        )}
        {/* 活动任务（单账号）：与「任务」页的一键执行是同一套（调用上游
            task_runner.py），区别是只对这一个账号跑 —— 池子里某个号想单独
            补一轮任务时，不必把全部账号再跑一遍。国际版不适用 CN 任务中心
            （脚本自己会 skip），所以仍按国内版显示，不能跟着签到一起放开。
            分组账号同样可用（issue #274）：脚本通过 WB2A_AUTHS 读该分组的目录。 */}
        {(!off || viaBit) && canRunTasks && (
          <Button
            variant="ghost"
            size="icon"
            className="h-7 w-7 rounded-md"
            title={t('accounts.taskRun')}
            disabled={busy}
            onClick={() => setTaskTarget(a)}
          >
            <Sparkles className="h-3.5 w-3.5" />
          </Button>
        )}
        {!unavailable && (!off || viaBit) && (
          <>
            <Button variant="ghost" size="icon" className="h-7 w-7 rounded-md" title={t('accounts.test')} disabled={busy}
              onClick={() => run(a.file, () => accountApi.test(a.file, groupId),
                                 t('accounts.testDone'))}>
              <Zap className="h-3.5 w-3.5" />
            </Button>
            <Button variant="ghost" size="icon" className="h-7 w-7 rounded-md" title={t('accounts.refreshToken')} disabled={busy}
              onClick={() => run(a.file, () => accountApi.refresh(a.file, groupId),
                                 t('accounts.refreshDone'), {resetBalance: true})}>
              <KeyRound className="h-3.5 w-3.5" />
            </Button>
            {/* 单号刷新积分（issue #432）：账号多时只想更新这一个号的余额，
                不必为它把整池都打一遍上游。 */}
            <Button variant="ghost" size="icon" className="h-7 w-7 rounded-md"
              title={t('accounts.refreshOneCredits')} disabled={busy || creditsBusy}
              onClick={() => void refreshCredits(true, a.file)}>
              <Coins className="h-3.5 w-3.5" />
            </Button>
          </>
        )}
        {!unavailable && !paused && !protectedHold && hasClearableState && (
          <ConfirmDialog
            title={t('accounts.forceClearCoolingTitle')}
            description={t('accounts.forceClearCoolingDesc')}
            confirmText={t('accounts.forceClearCoolingConfirm')}
            destructive
            onConfirm={() => run(
              a.file,
              () => accountApi.clearCooling(a.file, groupId),
              t('accounts.forceClearCoolingDone'),
              {preferOkMsg: true},
            )}
            trigger={
              <Button
                variant="ghost"
                size="icon"
                className="h-7 w-7 rounded-md text-rose-600 hover:text-rose-700 dark:text-rose-400"
                title={t('accounts.forceClearCooling')}
                disabled={busy}
              >
                <RotateCcw className="h-3.5 w-3.5" />
              </Button>
            }
          />
        )}
        {!unavailable && !paused && (
          <Button
            variant="ghost"
            size="icon"
            className={
              'h-7 w-7 rounded-md ' +
              (a.cooling || timedHold ? 'text-sky-600 hover:text-sky-700 dark:text-sky-400' : 'text-sky-500 hover:text-sky-600')
            }
            title={a.cooling || timedHold ? t('accounts.adjustCooling') : t('accounts.forceCooling')}
            disabled={busy}
            onClick={() => setCoolingTarget(a)}
          >
            <Snowflake className="h-3.5 w-3.5" />
          </Button>
        )}
        {/* 移动到分组（多账号池）：把账号文件转移到另一个分组——凭证一个
            字节不改。只有存在「别的分组」时才显示；能不能收由后端判（目标
            没有本地账号目录会 409，弹窗里直接禁掉那些选项）。 */}
        {isAdmin && groups.filter((g) => !g.is_default).length > 0 && (
          <Button
            variant="ghost"
            size="icon"
            className="h-7 w-7 rounded-md"
            title={t('accounts.move')}
            disabled={busy}
            onClick={() => setMoveTarget(a)}
          >
            <FolderInput className="h-3.5 w-3.5" />
          </Button>
        )}
        {!unavailable && off && a.uid && !restricted && !creditQueryRestricted(a) && (invalid || paused || a.is_expired) && (
          <Button
            variant="ghost"
            size="icon"
            className="h-7 w-7 rounded-md"
            title={t('accounts.reloginQueueRelogin')}
            aria-label={t('addAccount.reloginTitle', {name: a.nickname || a.uid})}
            disabled={busy}
            onClick={() => setLogin({target: {
              uid: a.uid, nickname: a.nickname, file: a.file, realm: a.realm ?? 'cn',
              proxy: a.proxy ?? '', panel_disabled: paused,
            }})}
          >
            <QrCode className="h-3.5 w-3.5" />
          </Button>
        )}
        {/* 手动冷却由专用的调整、解除操作管理，普通启用会同时操作独立的系统停用位。 */}
        {!timedHold && <Button
          variant="ghost"
          size="icon"
          className={
            'h-7 w-7 rounded-md ' +
            (stopped ? 'text-emerald-600 hover:text-emerald-600' : 'text-amber-600 hover:text-amber-600')
          }
          title={toggleHint}
          aria-label={toggleHint}
          disabled={busy || blockedEnable}
          onClick={() => run(
            a.file,
            async () => {
              const result = await accountApi.setDisabled(a.file, !stopped, groupId);
              return result.ok && result.disabled && result.via === 'manual_disabled'
                ? {...result, message: t('accounts.manualDisabled')} : result;
            },
            stopped ? t('accounts.enabled') : t('accounts.disabled'),
          )}
        >
          {stopped ? <Play className="h-3.5 w-3.5" /> : <Pause className="h-3.5 w-3.5" />}
        </Button>}
        {/* 切换到 WorkBuddy 桌面端登录态（fork 新增）：把本账号的 token 写进桌面端
            .info 会话，顶掉桌面端当前登录的号。只改桌面登录态，不动本号池文件。
            · 当前登录账号 + 有备份 → 青色 Undo2（切回）；其它账号 → 紫色 MonitorSmartphone（切换）
            · 未挂载 / 不可写 → 图标置灰、不可点击，悬停用 Tooltip 显示原因与引导。
              用 Tooltip 而非原生 title：disabled 按钮上原生 title 在部分浏览器不弹
              （本页 renderStatus 已有同款结论），Radix Tooltip 悬停即显。 */}
        {desktop && (() => {
          const product: 'cn' | 'global' = (a.realm ?? 'cn') === 'cn' ? 'cn' : 'global';
          const action = desktopSwitchState(isAdmin, desktopStatus, product);
          if (!action) return null;
          const dsProduct = desktopStatus?.products?.[product];
          const isCurrent = Boolean(dsProduct?.current_uid && dsProduct.current_uid === a.uid);
          const canRestore = isCurrent && Boolean(dsProduct?.can_restore);
          const icon = canRestore
            ? <Undo2 className="h-3.5 w-3.5" />
            : <MonitorSmartphone className="h-3.5 w-3.5" />;
          const actionTitle = canRestore
            ? t('accounts.restoreDesktopTitle', {name: dsProduct?.restore_nickname || dsProduct?.restore_uid || ''})
            : t('accounts.switchDesktop');

          // 不可用：置灰 + Tooltip 引导，点击不发生。
          if (!action.ready) {
            const hint = action.setup ? `${t(action.reason)} ${t(action.setup)}` : t(action.reason);
            return (
              <Tooltip>
                {/* disabled 按钮不派发 pointer 事件，用 span 包一层作 trigger，
                    并给 tabIndex 让键盘用户也能聚焦看到引导。 */}
                <TooltipTrigger asChild>
                  <span className="inline-flex cursor-not-allowed" tabIndex={0} aria-label={hint}>
                    <Button
                      variant="ghost"
                      size="icon"
                      className="h-7 w-7 rounded-md text-muted-foreground opacity-50"
                      disabled
                    >
                      {icon}
                    </Button>
                  </span>
                </TooltipTrigger>
                <TooltipContent className="max-w-64 py-2 [overflow-wrap:anywhere]">
                  <div className="space-y-1 text-left leading-4">
                    <p className="font-semibold">{t('accounts.desktopNotReadyTitle')}</p>
                    <p>{hint}</p>
                  </div>
                </TooltipContent>
              </Tooltip>
            );
          }

          // 可用：确认弹窗照旧，原生 title 直接显示动作。
          return (
            <ConfirmDialog
              title={canRestore ? actionTitle : t('accounts.switchDesktopTitle')}
              description={canRestore
                ? t('accounts.restoreDesktopDesc', {name: dsProduct?.restore_nickname || dsProduct?.restore_uid || ''})
                : t('accounts.switchDesktopDesc', {name: a.nickname || a.uid})}
              confirmText={canRestore ? t('accounts.restoreDesktopConfirm') : t('accounts.switchDesktopConfirm')}
              onConfirm={async () => {
                if (canRestore) {
                  await run(a.file, () => accountApi.restoreDesktop(a.file, product, groupId, dsProduct?.current_uid),
                            t('accounts.restoreDesktopDone'));
                } else {
                  await run(a.file, () => accountApi.switchDesktop(a.file, groupId, product),
                            t('accounts.switchDesktopDone'));
                }
                await loadDesktopStatus();
              }}
              trigger={
                <Button
                  variant="ghost"
                  size="icon"
                  className={'h-7 w-7 rounded-md ' + (canRestore
                    ? 'text-cyan-600 hover:text-cyan-700 dark:text-cyan-400'
                    : 'text-violet-600 hover:text-violet-700 dark:text-violet-400')}
                  title={actionTitle}
                  aria-label={actionTitle}
                  disabled={busy}
                >
                  {icon}
                </Button>
              }
            />
          );
        })()}
        {/* 账号名放说明里而不是标题：名称可能很长，18px 标题在 380px 弹窗里一折行就挤乱。
             窄屏用 min() 保住两侧 1rem 留白，单写 380px 会在 <412px 的手机上贴满屏幕边缘。 */}
        <ConfirmDialog
          title={t('accounts.deleteTitle')}
          description={t('accounts.deleteDesc', {name: a.nickname || a.uid})}
          contentClassName="max-w-[min(380px,calc(100%-2rem))] sm:max-w-[380px]"
          confirmText={t('accounts.delete')}
          destructive
          onConfirm={() => run(a.file, () => accountApi.remove(a.file, groupId),
                               t('accounts.deleted'), {resetBalance: true})}
          trigger={
            <Button variant="ghost" size="icon" className="h-7 w-7 rounded-md text-red-500 hover:text-red-600" title={t('accounts.delete')}>
              <Trash2 className="h-3.5 w-3.5" />
            </Button>
          }
        />
      </div>
    );
  }

  /** 头像（首字母） */
  function renderAvatar(a: Account) {
    return (
      <div
        className={
          'grid h-7 w-7 shrink-0 place-items-center rounded-full text-[11px] font-semibold ' +
          (a.is_expired ? 'bg-muted-foreground/20 text-muted-foreground' : 'bg-primary text-primary-foreground')
        }
      >
        {(a.nickname || '?').charAt(0)}
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-4 md:gap-6" aria-busy={isRefreshing}>
      <PageHeader
        stacked
        title={t('accounts.title')}
        description={
          realm === 'global'
            ? t('accounts.descGlobal')
            : t('accounts.descCn')
        }
        actions={
          <>
            {/* 「强制重启」= 重启上游容器（确认后执行）。 */}
            {isAdmin && (
              <ConfirmDialog
                title={t('accounts.restartTitle')}
                description={t('accounts.restartDesc')}
                confirmText={t('accounts.restartConfirm')}
                onConfirm={restartUpstream}
                trigger={
                  <Button variant="outline" size="sm" className="rounded-full" disabled={restarting}>
                    <Power className={restarting ? 'animate-spin' : ''} />
                    <span className="hidden sm:inline">{t('accounts.forceRestart')}</span>
                    <span className="sm:hidden">{t('accounts.restartShort')}</span>
                  </Button>
                }
              />
            )}
            {/* 「刷新积分」= 强制查询（绕过 60 秒缓存），只有管理员能调。
                只读账号页面加载时本来就会走缓存路径拿到实时值，所以这个按钮
                对它们没有意义 —— 显示出来只会点了报 403（issue #56 之后权限
                是明确的：force 仍限管理员）。与上面几个管理员操作同一个口径。 */}
            {isAdmin && (
              <Button
                size="sm"
                variant="outline"
                className="rounded-full"
                onClick={() => void refreshCredits(true)}
                disabled={creditsBusy || !routable.length}
                title={t('accounts.refreshCreditsTitle')}
              >
                <Coins className={creditsBusy ? 'animate-pulse' : ''} />
                <span className="hidden sm:inline">{t('accounts.refreshCredits')}</span>
                <span className="sm:hidden">{t('accounts.creditsShort')}</span>
              </Button>
            )}
            {/* 「一键刷新令牌」= 对所有账号真实续期 accessToken（逐个用 refreshToken
                换新令牌），末尾只重载一次上游。与逐行那个 KeyRound 按钮同一套实现，
                只是批量跑——账号多了不用挨个点。只有管理员能调（改的是凭证）。 */}
            {isAdmin && (
              <Button
                size="sm"
                variant="outline"
                className="rounded-full"
                onClick={refreshAllTokens}
                disabled={refreshTokensBusy || !routable.length}
                title={t('accounts.refreshTokensTitle')}
              >
                <RefreshCw className={refreshTokensBusy ? 'animate-spin' : ''} />
                <span className="hidden sm:inline">{t('accounts.refreshTokens')}</span>
                <span className="sm:hidden">{t('accounts.refreshTokensShort')}</span>
              </Button>
            )}
            {isAdmin && (
              <Button
                size="sm"
                variant="outline"
                className="rounded-full"
                onClick={() => setProbeOpen(true)}
                disabled={!routable.length}
                title={t('accounts.probeTitle')}
              >
                <ScanSearch />
                <span className="hidden sm:inline">{t('accounts.probeShort')}</span>
                <span className="sm:hidden">{t('accounts.probeShort')}</span>
              </Button>
            )}
            {isAdmin && (
              <Button
                size="sm"
                variant="outline"
                className="rounded-full"
                onClick={checkinAll}
                disabled={checkinAllBusy || pendingCheckin === 0}
                title={
                  pendingCheckin === 0
                    ? t('accounts.checkinAllNoneTitle')
                    : t('accounts.checkinAllTitle', {n: pendingCheckin})
                }
              >
                <CalendarCheck className={checkinAllBusy ? 'animate-pulse' : ''} />
                {pendingCheckin === 0 ? t('accounts.checkinAllNone') : t('accounts.checkinAll')}
                {pendingCheckin > 0 && (
                  <span className="tabular-nums opacity-70">{pendingCheckin}</span>
                )}
              </Button>
            )}
            {isAdmin && (
              <span className="relative inline-flex">
                <Button
                  size="sm"
                  variant="outline"
                  className="rounded-full"
                  onClick={() => setQueueOpen(true)}
                  title={t('accounts.reloginQueueTitleTip')}
                >
                  <Users className="h-3.5 w-3.5" />
                  <span>{t('accounts.reloginQueueTitle')}</span>
                  {blockedCount > 0 && (
                    <span className="tabular-nums font-semibold opacity-80">{blockedCount}</span>
                  )}
                </Button>
                {/* 新功能角标（issue 约定：为新 UI 功能加红色 NEW 角标，稳定后移除）。
                    只在存在封禁账号、队列真正有内容时显示——没有待解封账号时
                    光秃秃的 NEW 没有引导意义。 */}
                {blockedCount > 0 && (
                  <span className="pointer-events-none absolute -right-1.5 -top-1.5 z-10 rounded-full bg-red-500 px-1.5 py-0.5 text-[10px] font-bold leading-none text-white">
                    NEW
                  </span>
                )}
              </span>
            )}
            {isAdmin && (
              <UploadAccountsButton upstreamId={groupId} groups={groups} onSuccess={reloadAll} />
            )}
            {isAdmin && (
              <Button size="sm" className="rounded-full" onClick={() => setLogin({})}>
                <Plus />
                {t('accounts.addAccount')}
              </Button>
            )}
          </>
        }
      />

      {/* 账号分组（多账号池）：默认分组 = 升级前那套（环境变量 / 上游
          config.json）；「添加分组」只填名称即可（地址默认沿用默认分组的、
          账号目录自动带出建议路径，其余字段到「设置 → 上游」再调）。
          密钥绑定哪个分组，请求就走那一组的接入点。
          */}
      {/* 二级导航（批次 4 ②：本页吸收了「任务记录」——账号是「主体」，
          任务记录是「这个主体干了什么」，用户在两分钟内必然要一起看）。
          位置与 /tasks 页保持一致：都紧跟 PageHeader 靠左单独一行 —— 若在
          本页塞进分组条右侧（justify-between），切到任务页时同一个控件会
          从右边跳到左边，看起来像按钮错位（issue #337）。
          本页没有早返回的整页守卫（取不到账号时只在下面给错误态）。 */}
      <PageSectionTabs />

      {isAdmin && <div className="flex flex-wrap items-center gap-2 rounded-[20px] bg-muted/70 px-3 py-2">
        <span className="text-xs font-medium text-muted-foreground">{t('accountRouting.editorMode')}</span>
        <div role="group" aria-label={t('accountRouting.editorMode')}
             className="inline-flex rounded-full border border-border bg-background p-0.5">
          {(['classic', 'routing'] as const).map((value) => (
            <button key={value} type="button"
                    aria-pressed={routingMode === value}
                    onClick={() => chooseRoutingMode(value)}
                    className={`rounded-full px-3 py-1 text-xs transition-colors ${
                      routingMode === value
                        ? 'bg-primary text-primary-foreground shadow-sm'
                        : 'text-muted-foreground hover:text-foreground'
                    }`}>
              {t(value === 'classic' ? 'accountRouting.editorClassic' : 'accountRouting.editorRouting')}
            </button>
          ))}
        </div>
        <span className="text-[11px] text-muted-foreground">{t('accountRouting.editorSwitchHint')}</span>
      </div>}

      {desktop && !desktop.ready && (
        <div role="status" className="min-w-0 rounded-xl border border-amber-500/25 bg-amber-500/10 px-4 py-3 text-sm text-amber-900 dark:text-amber-200">
          <div className="font-medium">{t('accounts.desktopNotReadyTitle')}</div>
          <p className="mt-1 text-xs leading-5 [overflow-wrap:anywhere]">
            {t(desktop.reason)} {desktop.setup && t(desktop.setup)}
          </p>
        </div>
      )}

      <div className="flex flex-wrap items-center gap-2">
          <Button
            variant={groupId == null ? 'default' : 'outline'}
            size="sm"
            className="rounded-full"
            onClick={() => { if (!guardRoutingContextChange(() => setGroupId(null), {groupId: null})) setGroupId(null); }}
          >
            {t('accounts.groupDefault')}
          </Button>
          {groups
            .filter((g) => !g.is_default && g.id != null)
            .map((g) => (
              <Button
                key={g.id}
                variant={groupId === g.id ? 'default' : 'outline'}
                size="sm"
                className="max-w-full rounded-full"
                title={g.name}
                onClick={() => {
                  const nextId = g.id as number;
                  if (!guardRoutingContextChange(() => setGroupId(nextId), {groupId: nextId})) setGroupId(nextId);
                }}
              >
                <span className="truncate">{g.name}</span>
                {!g.enabled ? t('accounts.groupDisabledSuffix') : ''}
              </Button>
            ))}
          {isAdmin && (
            <Button
              variant="ghost"
              size="sm"
              className="rounded-full"
              onClick={() => setGroupDialogOpen(true)}
            >
              <Plus className="h-3.5 w-3.5" />
              {t('accounts.groupAdd')}
            </Button>
          )}
          {isAdmin && groupId != null && (
            <ConfirmDialog
              title={t('accounts.groupDeleteTitle', {name: groupInfo?.name || ''})}
              description={t('accounts.groupDeleteDesc')}
              confirmText={t('accounts.groupDelete')}
              destructive
              onConfirm={async () => {
                if (isAdmin && routingMode === 'routing' && routingDirty) {
                  setPendingDeleteGroup(true);
                  return;
                }
                if (await deleteGroup()) setRoutingDirty(false);
              }}
              trigger={
                <Button variant="ghost" size="sm" className="rounded-full text-destructive">
                  <Trash2 className="h-3.5 w-3.5" />
                  {t('accounts.groupDelete')}
                </Button>
              }
            />
          )}
      </div>
      {groupInfo && !groupInfo.manageable && groupId != null && (
        <p className="px-1 text-xs leading-5 text-muted-foreground">
          {t('accounts.groupNoDir', {name: groupInfo.name})}
        </p>
      )}

      {/* 同址独立目录的停用方式与上游管理接口不同。 */}
      {sharedInstance && (
        <div className="flex items-start gap-2.5 rounded-2xl bg-amber-500/10 px-3.5 py-3 ring-1 ring-amber-500/20">
          <TriangleAlert className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
          <div className="min-w-0 space-y-1">
            <div className="text-xs font-medium">{t('accounts.sharedInstanceTitle')}</div>
            <p className="text-xs leading-5 text-muted-foreground">
              {t('accounts.sharedInstanceHint')}
            </p>
            <Link href="/settings/upstream" className="inline-block text-xs text-foreground underline underline-offset-4">
              {t('accounts.sharedInstanceAction')}
            </Link>
          </div>
        </div>
      )}

      {/* 部分取数失败：**不能**升级成整页错误——账号列表本身可能是好的，
          把它顶掉等于因为一个配件坏掉就说「什么都看不到」。逐条说清是哪一份、
          以及它会让界面上的哪个地方失真。 */}
      {/* 首屏成功之后**刷新失败**：以前完全无声，界面继续显示旧列表，用户以为
          看到的是最新的。首屏失败另有整页/骨架分支，这里只报「刷新没成功」。 */}
      {!isInitialLoading && !isInitialFailed && 'pool' in errors && (
        <LoadError message={t('accounts.refreshFailed')} onRetry={reload} />
      )}
      {statusIssue && (
        <LoadError message={t(statusIssue)}
          onRetry={isRefreshing || poolStatus.isRefreshing ? undefined : heartbeatReload} />
      )}
      {groupsFailed && (
        <LoadError message={t('accounts.groupsFailed')} onRetry={reloadGroups} />
      )}
      {creditsFailed && (
        <LoadError
          message={t('accounts.creditsAutoFailed')}
          onRetry={creditsBusy || !routable.length ? undefined : () => void refreshCredits(false)}
        />
      )}

      {(!visible.length || routable.length > 0) && (
        <SingleAccountSummary upstream={upstream} realm={realm} expected={localSingle} />
      )}

      {/* 账号池：首屏还没取到就渲染骨架，取不到就给错误态 + 重试。
          ⚠️ 判据是「有没有数据」而不是「请求在不在飞」（见 lib/async-state 的
          asyncFlags）：后者会让 30 秒一次的心跳把骨架闪一遍。切换分组会清空重取
          （换的是数据集），那时确实该显示骨架。
          这一块**不**早返回整页：分组切换条必须一直可用，否则某一组的账号取不到时
          用户连切回默认分组自救都做不到。 */}
      {(isInitialFailed || isInitialLoading) && (
        isInitialFailed
          ? <LoadError variant="page" onRetry={reload} />
          : <AccountsSkeleton />
      )}

      {/* 检索与状态筛选（P1-3）。账号还没取到时不渲染：那会儿计数全是 0，
          摆出来等于说「一个账号都没有」。
          这一排按钮是**状态信息不再依赖 hover** 的关键——移动端没有 hover，
          原先 9 档状态只能靠徽章的悬浮提示解释，等于状态信息不可见。 */}
      {accounts && (!isAdmin || routingMode === 'classic') && (
        <section className="rounded-[20px] bg-muted p-3.5">
          <div className="flex flex-col gap-3 lg:flex-row lg:items-center">
            <div className="relative flex-1">
              <Search className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
              <Input
                value={q}
                onChange={(e) => { setQ(e.target.value); setPage(1); }}
                placeholder={t('accounts.searchPlaceholder')}
                className="h-9 bg-background pl-8"
              />
            </div>
            <div className="-mx-0.5 flex flex-wrap items-center gap-1.5 overflow-x-auto px-0.5 pb-0.5">
              <span className="flex shrink-0 items-center gap-1 text-[11px] text-muted-foreground">
                <Coins className="h-3.5 w-3.5" />
                {t('accounts.colStatus')}
              </span>
              {(['all', ...AVAILABILITY_GROUPS] as const).map((g) => (
                <Button
                  key={g}
                  variant={statusGroup === g ? 'default' : 'outline'}
                  size="sm"
                  className="h-7 shrink-0 rounded-full px-2.5 text-[11px]"
                  onClick={() => { setStatusGroup(g); setPage(1); }}
                >
                  {g === 'all' ? t('common.all') : t(availabilityGroupLabelKey(g))}
                  <span className="ml-1 tabular-nums opacity-70">{counts[g]}</span>
                </Button>
              ))}
            </div>
            <div className="flex shrink-0 flex-wrap items-center gap-1.5">
              <ArrowUpDown className="h-3.5 w-3.5 text-muted-foreground" />
              <Select value={sort} onValueChange={(v) => chooseSort(v as SortKey)}>
                <SelectTrigger className="h-9 w-[150px] bg-background" aria-label={t('accounts.sortLabel')}><SelectValue /></SelectTrigger>
                <SelectContent>
                  <SelectItem value="default">{t('accounts.sortDefault')}</SelectItem>
                  <SelectItem value="manual">{t('accounts.sortManual')}</SelectItem>
                  <SelectItem value="remain">{t('accounts.sortRemain')}</SelectItem>
                  <SelectItem value="credits">{t('accounts.sortCredits')}</SelectItem>
                  <SelectItem value="added">{t('accounts.sortAdded')}</SelectItem>
                </SelectContent>
              </Select>
              {sort !== 'default' && sort !== 'manual' && (
                <Button variant="outline" size="sm" className="h-9 gap-1.5"
                  aria-label={t('accounts.sortDirectionToggle', {direction: t(sortDirection === 'asc' ? 'accounts.sortAscending' : 'accounts.sortDescending')})}
                  onClick={toggleSortDirection}>
                  {sortDirection === 'asc' ? <ArrowUp className="h-3.5 w-3.5" /> : <ArrowDown className="h-3.5 w-3.5" />}
                  {t(sortDirection === 'asc' ? 'accounts.sortAscending' : 'accounts.sortDescending')}
                </Button>
              )}
              {/* 每页条数：常驻在选择器里（不是只在多页时出现）——
                  账号少于一页时同样要能改，否则「改成 100」之后就没法改回来了。 */}
              <span className="flex shrink-0 items-center gap-1 pl-0.5 text-[11px] text-muted-foreground">
                {t('accounts.pageSize')}
              </span>
              <Select value={String(pageSize)}
                onValueChange={(v) => changePageSize(Number(v) as PageSize)}>
                <SelectTrigger className="h-9 w-[92px] bg-background" aria-label={t('accounts.pageSizeAria')}>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {PAGE_SIZE_OPTIONS.map((n) => (
                    <SelectItem key={n} value={String(n)}>{n}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          </div>
          {sort === 'added' && <p className="mt-2 text-xs text-muted-foreground">{t('accounts.sortAddedHint')}</p>}
          {sort === 'manual' && <p className="mt-2 text-xs text-muted-foreground">{t('accounts.sortManualHint')}</p>}
        </section>
      )}

      {/* 批量操作栏（issue #553）：管理员勾选账号后出现。放在筛选区与列表之间，
          位置固定，不随滚动跑掉；未选中时不占地方。 */}
      {isAdmin && accounts && routingMode === 'classic' && selectedAccounts.length > 0 && (
        <section className="flex flex-wrap items-center gap-2 rounded-[20px] bg-primary/5 px-3.5 py-2.5 ring-1 ring-primary/20">
          <span className="mr-auto text-xs font-medium">
            {t('accounts.batchSelected', {n: selectedAccounts.length})}
          </span>
          {selectedFilteredCount < filtered.length && (
            <Button
              variant="ghost"
              size="sm"
              className="h-7 rounded-full text-xs"
              onClick={selectAllFiltered}
              disabled={batchBusy}
            >
              {t('accounts.batchSelectAll', {n: filtered.length})}
            </Button>
          )}
          <Button
            variant="outline"
            size="sm"
            className="h-7 rounded-full text-xs"
            onClick={() => void runBatchDisabled(true)}
            disabled={batchBusy}
            title={t('accounts.batchDisableTitle')}
          >
            <Pause className="h-3.5 w-3.5" />
            {t('accounts.batchDisable')}
          </Button>
          <Button
            variant="outline"
            size="sm"
            className="h-7 rounded-full text-xs"
            onClick={() => void runBatchDisabled(false)}
            disabled={batchBusy || !!batchEnableBlocked}
            title={t(batchEnableBlocked ?? 'accounts.batchEnableTitle')}
          >
            <Play className="h-3.5 w-3.5" />
            {t('accounts.batchEnable')}
          </Button>
          <ConfirmDialog
            title={t('accounts.batchDeleteTitle')}
            description={t('accounts.batchDeleteDesc', {n: selectedAccounts.length})}
            confirmText={t('accounts.batchDeleteConfirm', {n: selectedAccounts.length})}
            destructive
            onConfirm={runBatchDelete}
            trigger={
              <Button
                variant="outline"
                size="sm"
                className="h-7 rounded-full text-xs text-red-500 hover:text-red-600"
                disabled={batchBusy}
              >
                <Trash2 className="h-3.5 w-3.5" />
                {t('accounts.batchDelete')}
              </Button>
            }
          />
          <Button
            variant="ghost"
            size="sm"
            className="h-7 rounded-full text-xs"
            onClick={clearSelection}
            disabled={batchBusy}
          >
            {t('accounts.batchClear')}
          </Button>
          {batchEnableBlocked && (
            <span className="text-xs text-muted-foreground">{t(batchEnableBlocked)}</span>
          )}
        </section>
      )}

      {isAdmin && routingLoaded && routingMode === 'routing' && (
        <AccountRoutingBoard
          key={`${groupId ?? 'default'}:${realm}`}
          upstreamId={groupId}
          realm={realm}
          onDirtyChange={setRoutingDirty}
          onSaved={() => void reloadAll()}
        />
      )}
      {accounts && (!isAdmin || routingMode === 'classic') && (
      <section className="overflow-hidden rounded-[20px] bg-muted">
        {/* 手机端：卡片列表。表格 6 列在窄屏需要横向滚动，读一行要来回拖，
            改为纵向卡片后信息一眼可见 */}
        <div className="divide-y divide-border/40 md:hidden">
          {paged.rows.map((a) => (
            <div key={a.file} className="space-y-2.5 px-3.5 py-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex min-w-0 flex-[1_1_9rem] items-center gap-2.5">
                  {isAdmin && (
                    <input
                      type="checkbox"
                      className="h-4 w-4 shrink-0 accent-primary"
                      aria-label={t('accounts.selectAccountAria')}
                      checked={selectedUids.has(a.uid)}
                      onChange={() => toggleSelected(a.uid)}
                    />
                  )}
                  {renderAvatar(a)}
                  <div className="min-w-0">
                    <div
                      className={
                        'truncate text-sm font-medium ' + (a.is_expired ? 'text-muted-foreground' : '')
                      }
                    >
                      {a.nickname || t('accounts.unnamed')}
                    </div>
                    <div className="truncate font-mono text-[11px] text-muted-foreground">{a.uid}</div>
                    {a.note ? (
                      <div className="truncate text-[11px] text-muted-foreground" title={a.note}>
                        {t('accounts.noteLabel')}{a.note}
                      </div>
                    ) : null}
                    {isLongIdle(a) && (
                      <div
                        className="truncate text-[11px] text-amber-600 dark:text-amber-400"
                        title={t('accounts.longIdleTitle')}
                      >
                        {t('accounts.longIdleBadge')}
                      </div>
                    )}
                  </div>
                </div>
                <div className="flex min-w-0 max-w-full flex-wrap items-center gap-1.5">
                  {renderSkipTasksBadge(a)}
                  {renderStatus(a)}
                  {renderModelLimit(a)}
                </div>
              </div>

              {/* 移动端没有悬停提示，直接显示恢复办法。 */}
              {isRealmUnavailable(a) && (
                <p className="text-xs leading-5 text-muted-foreground">{t('accounts.realmUnavailableTitle')}</p>
              )}
              {isAccountAmbiguous(a) && (
                <p className="text-xs leading-5 text-muted-foreground">{t('creditQueue.reason.ambiguous')}</p>
              )}
              {!isRealmUnavailable(a) && (availabilityOf(a) === 'disabled' || isAccountBanned(a)) && (
                <div className="break-words text-xs leading-5 text-destructive">
                  {a.disabled_reason && <span>{t('accounts.disabledReason', {reason: disabledReasonText(a)})} </span>}
                  <span className="text-muted-foreground">{disabledHint(a)}</span>
                </div>
              )}
              {!isRealmUnavailable(a) && creditQueryRestricted(a) && !isAccountBanned(a) && (
                <p className="text-xs leading-5 text-muted-foreground">{t('accounts.creditRestrictedTitle')}</p>
              )}
              {sessionInvalid(a) && (
                <p className="text-xs leading-5 text-muted-foreground">
                  {t(availabilityTitleKey('needsRelogin', a) ?? 'accounts.badgeNeedsReloginTitle')}
                </p>
              )}

              <div className="flex flex-wrap items-center justify-between gap-3">
                <div className="flex min-w-0 max-w-full items-start gap-1.5">
                  <Coins className="h-3.5 w-3.5 text-muted-foreground" />
                  {renderCredits(a)}
                </div>
                {renderExpiry(a)}
              </div>

              {hasProxyUi && (
                <div className="flex items-center gap-2 text-xs"><span className="text-muted-foreground">{t('accounts.proxyLine')}</span>{renderProxy(a)}</div>
              )}
              {isAdmin && renderActions(a)}
            </div>
          ))}
        </div>

        {/* 桌面端：表格 */}
        {/* 桌面端表格：固定列宽（table-fixed）+ UID 单行省略。
            此前这里是 auto 布局，列宽由内容撑开 —— UID 是 36 字符的 UUID、
            操作列最多有 10 个图标按钮，两者加起来必然把表格推宽，于是容器
            （Table 组件自带的 overflow-x-auto）出现横向滚动条，用户每次都要
            拖动才能看到最右侧的操作按钮（issue #151 的后续反馈）。
            固定布局把「列宽」从内容手里拿走：内容超宽就在本列内省略 / 换行，
            表格永远等于容器宽度，不再需要横向拖动。 */}
        <div className="hidden md:block">
        <Table className="table-fixed wb-first-left [&_td]:overflow-hidden">
          <TableHeader>
            <TableRow className="border-b border-border/60 hover:bg-transparent">
              {isAdmin && (
                <TableHead className="w-[32px] pl-3 pr-0">
                  <input
                    type="checkbox"
                    className="h-3.5 w-3.5 accent-primary align-middle"
                    aria-label={t('accounts.selectPageAria')}
                    checked={allPageSelected}
                    ref={(el) => { if (el) el.indeterminate = somePageSelected; }}
                    onChange={togglePageSelected}
                  />
                </TableHead>
              )}
              <TableHead className={(isAdmin ? 'pl-1.5' : 'pl-4') + ' w-[15%] text-[11px] text-muted-foreground'}>{t('accounts.colNickname')}</TableHead>
              <TableHead className="w-[13%] text-[11px] text-muted-foreground">UID</TableHead>
              <TableHead className="w-[13%] text-[11px] text-muted-foreground">{t('accounts.colStatus')}</TableHead>
              {/* 小屏表格让操作按钮分行，给积分数字和到期提示留出完整的列宽。 */}
              <TableHead className="w-[16%] text-[11px] text-muted-foreground xl:w-[13%]">{t('metric.credits')}</TableHead>
              <TableHead className="w-[12%] text-[11px] text-muted-foreground">{t('accounts.colExpiry')}</TableHead>
              {hasProxyUi && <TableHead className="w-[10%] text-[11px] text-muted-foreground">{t('accounts.proxyLine')}</TableHead>}
              {isAdmin && <TableHead className="w-[25%] whitespace-nowrap pr-4 text-right text-[11px] text-muted-foreground xl:w-[330px]">{t('accounts.colActions')}</TableHead>}
            </TableRow>
          </TableHeader>
          <TableBody>
            {paged.rows.map((a) => (
              <TableRow
                key={a.file}
                data-uid={a.uid}
                className={'border-b border-border/40' + (draggingUid === a.uid
                  ? ' bg-primary/10 outline-2 -outline-offset-2 outline-primary/50' : '')}
              >
                {isAdmin && (
                  <TableCell className="pl-3 pr-0">
                    <input
                      type="checkbox"
                      className="h-3.5 w-3.5 accent-primary align-middle"
                      aria-label={t('accounts.selectAccountAria')}
                      checked={selectedUids.has(a.uid)}
                      onChange={() => toggleSelected(a.uid)}
                    />
                  </TableCell>
                )}
                <TableCell
                  className={(isAdmin ? 'pl-1.5' : 'pl-4') + (isAdmin && sort === 'manual' ? ' cursor-grab' : '')}
                  onPointerDown={(e) => handleDragPointerDown(e, a)}
                >
                  <div className="flex items-center gap-2.5">
                    {renderAvatar(a)}
                    <div className="min-w-0">
                      <div className={'truncate text-sm font-medium ' + (a.is_expired ? 'text-muted-foreground' : '')}>
                        {a.nickname || t('accounts.unnamed')}
                      </div>
                      {a.note ? (
                        <div className="truncate text-[11px] text-muted-foreground" title={a.note}>
                          {t('accounts.noteLabel')}{a.note}
                        </div>
                      ) : null}
                      {isLongIdle(a) && (
                        <div
                          className="truncate text-[11px] text-amber-600 dark:text-amber-400"
                          title={t('accounts.longIdleTitle')}
                        >
                          {t('accounts.longIdleBadge')}
                        </div>
                      )}
                    </div>
                    {/* 版本徽章不再逐行重复：账号表本来就按当前版本过滤，每行都是
                        同一版本，右上角的切换按钮已经说明了这件事（issue #313）。 */}
                  </div>
                </TableCell>
                <TableCell className="font-mono text-xs text-muted-foreground">
                  {/* 固定列宽下 UID（36 字符 UUID）装不满整行，省略号收尾 +
                      title 保留全文，鼠标悬停可看完整值（复制按钮在详情里）。 */}
                  <div className="truncate" title={a.uid}>{a.uid}</div>
                </TableCell>
                <TableCell>
                  <div className="flex flex-wrap items-center gap-1.5">
                    {renderSkipTasksBadge(a)}
                    {renderStatus(a)}
                  </div>
                  {/* 状态与模型受限入口分行显示，详情点击展开。 */}
                  <div className="mt-1 max-w-full empty:hidden">{renderModelLimit(a)}</div>
                </TableCell>
                <TableCell>{renderCredits(a)}</TableCell>
                <TableCell>{renderExpiry(a)}</TableCell>
                {hasProxyUi && <TableCell>{renderProxy(a)}</TableCell>}
                {isAdmin && <TableCell className="whitespace-nowrap pr-4">{renderActions(a)}</TableCell>}
              </TableRow>
            ))}
          </TableBody>
        </Table>
        </div>

        {/*
          「看不到账号」有三种原因，**必须分开说**——它们要用户做的事完全不同：
            ① 一个账号都没有 → 去添加（原来只有这一种说法）
            ② 有账号，但都不是当前版本的 → 去切版本。原来说的是「暂无账号」，
               而这正是本次要修的谎话：切到国际版而池子里只有国内版账号时，
               页面说「暂无账号」，读起来像号池是空的。
            ③ 有账号，被搜索/状态筛选滤掉了 → 去清筛选。说「暂无账号」更糟：
               账号明明在，只是被他自己刚才的筛选挡住了。
        */}
        {noAccountsAtAll ? (
          <EmptyState
            icon={Users}
            title={t('accounts.emptyTitle')}
            description={isAdmin ? t('accounts.emptyDescAdmin') : t('accounts.emptyDescViewer')}
            className="flex flex-col items-center justify-center py-16 text-center"
          >
            {isAdmin && (
              <Button className="mt-4 rounded-full" onClick={() => setLogin({})}>
                <Plus />
                {t('accounts.addAccount')}
              </Button>
            )}
          </EmptyState>
        ) : noAccountsInRealm ? (
          <EmptyState
            icon={Users}
            title={t('accounts.emptyRealmTitle', {realm: realmName})}
            description={t('accounts.emptyRealmDesc')}
            className="flex flex-col items-center justify-center py-16 text-center"
          />
        ) : noMatch ? (
          <EmptyState
            icon={Search}
            title={t('accounts.noMatchTitle')}
            description={t('accounts.noMatchDesc')}
            className="flex flex-col items-center justify-center py-16 text-center"
          >
            <Button variant="outline" className="mt-4 rounded-full" onClick={clearListFilters}>
              {t('accounts.clearFilters')}
            </Button>
          </EmptyState>
        ) : null}

        {/* 页码条只在不止一页时出现——小池子（绝大多数部署）看不到多余控件 */}
        {paged.pages > 1 && (
          <div className="flex items-center justify-between border-t border-border/40 px-4 py-3">
            <div className="text-[11px] text-muted-foreground">
              {t('accounts.pageInfo', {total: paged.total, page: paged.page, pages: paged.pages})}
            </div>
            <div className="flex gap-1">
              <Button
                variant="outline"
                size="icon"
                className="h-7 w-7 rounded-md"
                aria-label={t('common.previousPage')}
                disabled={paged.page <= 1}
                onClick={() => setPage(paged.page - 1)}
              >
                <ChevronLeft className="h-3.5 w-3.5" />
              </Button>
              <Button
                variant="outline"
                size="icon"
                className="h-7 w-7 rounded-md"
                aria-label={t('common.nextPage')}
                disabled={paged.page >= paged.pages}
                onClick={() => setPage(paged.page + 1)}
              >
                <ChevronRight className="h-3.5 w-3.5" />
              </Button>
            </div>
          </div>
        )}
      </section>
      )}

      {/* 签到与任务记录已独立成页（账号一多，堆在本页会越滑越长） */}
      <div className="flex flex-wrap items-center gap-2 px-1 text-[11px] text-muted-foreground">
        <span>{t('accounts.movedTo')}</span>
        <Link href="/tasks" className="inline-flex items-center gap-1 rounded-full bg-muted px-2.5 py-1 font-medium text-foreground transition-colors hover:bg-muted/70">
          {t('nav.tasks')}
          <ChevronRight className="h-3 w-3" />
        </Link>
      </div>

      <AddAccountDialog
        open={login !== null}
        onOpenChange={(open) => { if (!open) setLogin(null); }}
        target={login?.target ?? null}
        onSuccess={handleLoginSuccess}
        upstreamId={groupId}
      />
      <ReloginQueueDialog
        open={queueOpen}
        onOpenChange={setQueueOpen}
        accounts={visible}
        upstreamId={groupId}
        onSuccess={handleLoginSuccess}
        adminApiEnabled={adminApiEnabled}
      />
      <MoveAccountDialog
        account={moveTarget}
        open={moveTarget !== null}
        onOpenChange={(open) => { if (!open) setMoveTarget(null); }}
        groups={groups}
        fromGroupId={groupId}
        onMoved={reloadAll}
      />
      <UpstreamFormDialog
        open={groupDialogOpen}
        onOpenChange={setGroupDialogOpen}
        editing={null}
        defaultUpstream={groups.find((g) => g.is_default) ?? null}
        simple
        onSaved={(item) => {
          // 新分组建好就切过去看它（`groupId` 进主数据的 deps，一改自动重取）；
          // 分组清单要单独刷，否则新建的分组不会出现在切换条上。
          if (item && item.id != null) {
            const nextId = item.id;
            if (!guardRoutingContextChange(() => setGroupId(nextId), {groupId: nextId})) setGroupId(nextId);
          }
          void reloadGroups();
        }}
      />
      <AlertDialog open={pendingRoutingMode !== null} onOpenChange={(open) => { if (!open) setPendingRoutingMode(null); }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t('accountRouting.unsavedSwitchTitle')}</AlertDialogTitle>
            <AlertDialogDescription>{t('accountRouting.unsavedSwitchDesc')}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t('common.cancel')}</AlertDialogCancel>
            <AlertDialogAction className="bg-destructive text-white hover:bg-destructive/90"
                               onClick={(event) => { event.preventDefault(); confirmRoutingModeSwitch(); }}>
              {t('accountRouting.unsavedSwitchConfirm')}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
      <AlertDialog open={pendingContextChange !== null} onOpenChange={(open) => { if (!open) setPendingContextChange(null); }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t('accountRouting.unsavedSwitchTitle')}</AlertDialogTitle>
            <AlertDialogDescription>{t('accountRouting.unsavedSwitchDesc')}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t('common.cancel')}</AlertDialogCancel>
            <AlertDialogAction className="bg-destructive text-white hover:bg-destructive/90"
                               onClick={(event) => { event.preventDefault(); confirmContextChange(); }}>
              {t('accountRouting.unsavedSwitchConfirm')}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
      <AlertDialog open={pendingDeleteGroup} onOpenChange={setPendingDeleteGroup}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t('accountRouting.unsavedSwitchTitle')}</AlertDialogTitle>
            <AlertDialogDescription>{t('accountRouting.unsavedSwitchDesc')}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t('common.cancel')}</AlertDialogCancel>
            <AlertDialogAction className="bg-destructive text-white hover:bg-destructive/90"
                               onClick={(event) => { event.preventDefault(); void confirmDeleteGroup(); }}>
              {t('accountRouting.unsavedSwitchConfirm')}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
      <AccountNoteDialog
        account={noteTarget}
        open={noteTarget !== null}
        onOpenChange={(open) => { if (!open) setNoteTarget(null); }}
        onSaved={reloadAll}
        upstreamId={groupId}
      />
      <AccountWeightDialog
        account={weightTarget}
        open={weightTarget !== null}
        onOpenChange={(open) => { if (!open) setWeightTarget(null); }}
        onSaved={reloadAll}
        upstreamId={groupId}
      />
      {flowTarget && flowAccount?.account_revision && (
        <AccountCreditFlowDialog
          key={flowTarget.key}
          account={flowAccount}
          revision={flowAccount.account_revision}
          upstreamId={groupId}
          trigger={flowTarget.trigger}
          onClose={() => setFlowTarget(null)}
        />
      )}
      {isAdmin && reserveTarget && reserveTarget.upstreamId === groupId && (
        <AccountCreditReserveDialog
          account={reserveTarget.account}
          open
          onOpenChange={(open) => { if (!open) setReserveTarget(null); }}
          onSaved={afterReserveSaved}
          upstreamId={reserveTarget.upstreamId}
        />
      )}
      <AccountCoolingDialog
        account={coolingTarget}
        open={coolingTarget !== null}
        onOpenChange={(open) => { if (!open) setCoolingTarget(null); }}
        onSuccess={reloadAll}
        upstreamId={groupId}
      />
      <AccountModelLimitsDialog
        account={modelLimitTarget}
        open={modelLimitTarget !== null}
        onOpenChange={(open) => { if (!open) setModelLimitTarget(null); }}
      />
      <AccountTaskDialog
        account={taskTarget}
        upstreamId={groupId}
        groupName={groups.find((g) => g.id === groupId)?.name ?? ''}
        open={taskTarget !== null}
        onOpenChange={(open) => { if (!open) setTaskTarget(null); }}
        onFinished={reloadAll}
      />
      {probeOpen && (
        <ModelProbeDialog
          open={probeOpen}
          onOpenChange={setProbeOpen}
          accounts={routable}
          upstreamId={groupId}
          realm={realm}
          onFinished={reloadAll}
        />
      )}
    </div>
  );
}

/**
 * 首屏骨架：与真实版面**逐块对应**——一张 `bg-muted` 卡片，每行是
 * 「头像 + 两行文字（昵称 / 备注）+ 几个状态块」，宽屏下再多两列（状态徽章、积分）。
 *
 * 为什么不沿用原来的纯文本「加载中…」：它和空态长得太像（都是一行灰字），
 * 用户分不清「正在取」与「取到了、只是没有号」。骨架把版面形状先摆出来，
 * 两种状态一眼可辨。
 *
 * 行数固定 4：真实行数此时还不知道，固定值只为给出「这是一张列表」的形状；
 * 给多了反而像「已经取到很多账号」。
 */
function AccountsSkeleton() {
  return (
    <section className="overflow-hidden rounded-[20px] bg-muted">
      <div className="divide-y divide-border/40">
        {Array.from({length: 4}, (_, i) => (
          <div key={i} className="flex items-center gap-3 px-3.5 py-3 md:px-4">
            <SkeletonBar className="h-8 w-8 shrink-0 rounded-full" />
            <div className="min-w-0 flex-1 space-y-2">
              <SkeletonBar className="h-3.5 w-28 max-w-[40%]" />
              <SkeletonBar className="h-2.5 w-40 max-w-[60%]" />
            </div>
            <SkeletonBar className="hidden h-5 w-16 shrink-0 rounded-full sm:block" />
            <SkeletonBar className="hidden h-3.5 w-14 shrink-0 md:block" />
            <SkeletonBar className="h-3.5 w-12 shrink-0" />
          </div>
        ))}
      </div>
    </section>
  );
}

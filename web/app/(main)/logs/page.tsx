'use client';

import {useCallback, useRef, useState} from 'react';
import {ScrollText, RotateCcw, Trash2, ChevronLeft, ChevronRight, TriangleAlert} from 'lucide-react';
import {useHeartbeat} from '@/lib/use-heartbeat';
import {requestLogDiagnosis} from '@/lib/request-log-hint';
import {notify} from '@/lib/toast';
import {keyApi, logApi, accountApi} from '@/lib/api';
import {useAsyncAll} from '@/lib/use-async-data';
import {useDebounced} from '@/lib/use-debounce';
import type {Account, ApiKey, RequestLog} from '@/lib/types';
import {fmtCredit, fmtDateTime, fmtDateTimeMarked, fmtLatency, fmtMoney, fmtNumber} from '@/lib/format';
import {PageHeader} from '@/components/common/layout/PageHeader';
import {EmptyState} from '@/components/common/layout/EmptyState';
import {ConfirmDialog} from '@/components/common/layout/ConfirmDialog';
import {LoadError} from '@/components/common/states/LoadError';
import {SkeletonBar} from '@/components/common/states/SkeletonBar';
import {useAuth} from '@/lib/auth-context';
import {useRealm} from '@/lib/realm-context';
import {Button} from '@/components/ui/button';
import {CopyButton} from '@/components/ui/copy-button';
import {useT} from '@/lib/i18n/provider';
import {Badge} from '@/components/ui/badge';
import {Input} from '@/components/ui/input';
import {Label} from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  Drawer,
  DrawerContent,
  DrawerDescription,
  DrawerHeader,
  DrawerTitle,
} from '@/components/ui/drawer';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';

const PAGE_SIZE = 20;

/**
 * 默认时间范围（天）。
 *
 * 提成常量是因为有两个地方要用同一个值：「重置筛选」要把天数改回来，还要判断
 * 「用户有没有改过筛选」（决定那个按钮能不能点）。两处各写一个 `'7'` 迟早会不一致。
 */
const DEFAULT_DAYS = '7';

/**
 * 「账号」筛选里「未采集」那一项的值；「全部账号」沿用 `all`。
 *
 * 不能用空串：下拉控件（Radix Select）把空串当作「没有选中任何项」——选了它触发器
 * 会回到占位态、看不出选过东西，而后端收到空串又等于不过滤。后端认的也是这两个
 * 字面量，改这里要同步改后端。
 */
const ACCOUNT_NONE = 'none';

/**
 * uid8 的形状：字符集与长度范围必须与后端 `account_filter_clause` 的白名单**一致**
 * （两端各写一份，由 test_logs_account_filter 的常量守卫钉住同步）。
 *
 * 结尾的 `$` 与后端的 `\Z` 写法不同是有意的：JS 的 `$` 不带 m 标志时只匹配字符串
 * 末尾，没有 Python `$`「末尾换行符之前也算」的那个行为，所以这里不需要等价写法。
 *
 * 不满足的账号不进下拉：缺 uid 的账号文件 uid 是空串，`''.slice(0, 8)` 还是空串，
 * 那会造出一个 value 为空串的选项（见上）；不足 4 位的 uid 点了会被后端拦成 400。
 * 与其让用户点进去才发现，不如一开始就不列。
 *
 * 注意 4–7 位的 uid **能**过这个白名单（范围沿用解析侧的 4–16，不是恰好 8 位），
 * 所以这类账号会进下拉；选它不会 400，而是得到一张空列表——因为真实标签括号里
 * 固定是 8 位，短值对不上。这是已知且无害的：正常登录的 uid 是 uuid，前 8 位恒为 8 位。
 */
const UID8_RE = /^[A-Za-z0-9_-]{4,16}$/;

/**
 * 空数组的稳定引用。
 *
 * 必须是模块级常量，不能每次渲染现写一个 `[]`：它们是「还没取到」时的兜底值，
 * 每帧新建的数组会让下游任何依赖它的 `useMemo` / `useEffect` 每帧重算。
 */
const EMPTY_LOGS: RequestLog[] = [];
const EMPTY_KEYS: ApiKey[] = [];
const EMPTY_ACCOUNTS: Account[] = [];

/**
 * 账号筛选下拉的选项：取账号列表的 uid 前 8 位作为值，与日志「账号」列里括号内的
 * 那一段对得上（日志存的是 `昵称(uid8)`，见后端 account_filter_clause）。
 *
 * 值用 uid8 而不是昵称：昵称会改、也可能重复，uid8 才是稳定且能精确筛选的那个。
 * 昵称相同的账号追加显示 uid8 加以区分，否则下拉里出现两个一模一样的「闲鱼7021」，
 * 用户没法判断选的是哪个号；不重名时只显示昵称，不多占地方。
 *
 * **uid8 碰撞**（两个账号 uid 的前 8 位相同）：日志里只存前 8 位，后端也只按它筛，
 * 所以这两个号的日志本来就没法分开。这里把它们合成**一个**选项、把几个昵称都列出来
 * ——而不是各出一项。各出一项的后果是两个选项 value/key 相同：React 报重复 key，
 * 两项同时显示为选中，而用户看不出「选中的其实是两个号」。speedhealth 遇到同样的
 * 碰撞是把两个都踢出索引，这里选择保留，因为筛出「这两个号」仍有用。
 *
 * 碰撞项的标签只能说清「这一项对应几个号」，说不清「哪个昵称是哪个号」——两个号
 * 的 uid8 是同一个值，模板里 `{uid8}` 只填一次，无论怎么排版都区分不开（日志行本身
 * 带完整昵称，筛出来之后仍能按昵称分辨）。所以碰撞时一律带上「共 N 个账号」，
 * 昵称相同的两个号也看得出这是一项合并项，而不是一个普通账号。
 *
 * 只取默认分组里**当前版本**的账号，且**不带 upstream_id**——与同页「密钥」下拉取
 * 密钥列表的做法一致：筛选器的选项应当来自它所筛选的那个字段的权威来源。日志的
 * 账号列本来就只有默认分组的账号（回填只读默认分组的容器日志），两边正好自洽；
 * 所以多分组部署下，绑定到其它分组的账号不会出现在这里。按版本过滤是因为日志本身
 * 按版本筛（见下方 realm）：切到国际版还列着国内版的账号，选哪个都是一张空表。
 *
 * `format` 是「昵称 · uid8」的文案模板（带占位符，走多语言）。
 * `formatCollision` 是碰撞项的模板，参数 `names` 已用「 / 」拼好、`count` 是合并的账号数。
 */
function accountFilterOptions(
  accounts: Account[],
  realm: 'cn' | 'global',
  format: (name: string, uid8: string) => string,
  formatCollision: (names: string, count: number, uid8: string) => string,
  noteOf: (uid8: string) => string,
  noNote: string,
): {value: string; label: string}[] {
  // 按 uid8 归组，保留账号列表里的先后顺序
  const byUid8 = new Map<string, string[]>();
  for (const a of accounts) {
    // 存量账号可能没有 realm 字段，按 cn 归类——与 accounts / dashboard 页同一写法
    if ((a.realm ?? 'cn') !== realm) continue;
    const uid8 = a.uid.slice(0, 8).toLowerCase();
    if (!UID8_RE.test(uid8) || uid8 === ACCOUNT_NONE) continue;
    const bucket = byUid8.get(uid8);
    if (bucket) bucket.push(a.nickname || a.uid);
    else byUid8.set(uid8, [a.nickname || a.uid]);
  }
  // 昵称重名计数：决定不碰撞的账号要不要带 uid8 后缀
  const nameCount = new Map<string, number>();
  for (const names of byUid8.values()) {
    for (const name of names) nameCount.set(name, (nameCount.get(name) ?? 0) + 1);
  }
  const out: {value: string; label: string}[] = [];
  for (const [uid8, names] of byUid8) {
    const distinct = Array.from(new Set(names));
    let label: string;
    if (names.length > 1) {
      // 碰撞：几个号共用这一个值，标签必须让人看出这是合并项
      label = formatCollision(distinct.join(' / '), names.length, uid8);
    } else {
      label = (nameCount.get(names[0]) ?? 0) > 1 ? format(names[0], uid8) : names[0];
    }
    // 备注拼在最后（#528）：重名补 uid8 的现有格式不动，只在末尾追加
    // 「(备注)」；无备注显式写出来，避免下拉里看不出这个号是谁。
    label += ` (${noteOf(uid8) || noNote})`;
    out.push({value: uid8, label});
  }
  return out;
}

/**
 * 本次请求的缓存命中率（issue #69）。
 *
 * 口径取 **hit / (hit + miss)** —— 与上游自己 `/v1/stats` 的 cache_hit_rate 一致
 * （两者同源：腾讯在末帧 usage 里给的三个字段）。不拿 `prompt_tokens` 当分母：
 * 它含工具定义等不一定参与缓存的部分，算出来的比例会比实际低，用户会以为缓存没生效。
 *
 * 分母为 0（只有 hit 没有 miss，或两者都 0）时返回 100% —— 命中数大于 0 才调这里。
 */
function cachePct(l: RequestLog): string {
  const hit = l.cache_hit_tokens ?? 0;
  const miss = l.cache_miss_tokens ?? 0;
  if (hit + miss <= 0) return '100';
  return String(Math.round((hit / (hit + miss)) * 100));
}

/**
 * 账号列（issue #69）：上游日志里的形状是 `昵称(uid8)`。
 *
 * 拆开显示是为了两件事都好办：昵称给人看（「这几次都落在张叔叔那个号上」），
 * uid 用于和账号页/上游日志对齐（重名的账号靠它区分）。
 * 对不上这个形状时原样显示——上游改格式我们也不该丢信息。
 */
function AccountCell({account, notes, noNote}: {
  account: string | null;
  notes: Map<string, string>;
  noNote: string;
}) {
  if (!account) {
    return <span className="text-muted-foreground/50">—</span>;
  }
  const m = account.match(/^(.*?)\(([^()]*)\)$/);
  const uid8 = m && m[2] ? m[2].toLowerCase() : '';
  const note = uid8 ? notes.get(uid8) : '';
  return (
    <>
      <span>{m ? m[1] : account}</span>
      {m && m[2] && (
        <span className="ml-1 font-mono text-[11px] text-muted-foreground">{m[2]}</span>
      )}
      {/* 备注来自账号页（#528）：日志本身只存 `昵称(uid8)`，按 uid8 反查。 */}
      <span className="ml-1 text-[11px] text-muted-foreground">
        ({note || noNote})
      </span>
    </>
  );
}

export default function LogsPage() {
  const t = useT();
  const {isAdmin} = useAuth();
  // 日志随顶部版本切换：两个版本走不同账号池，混看会把两个池子的调用搅在一起
  const {realm} = useRealm();
  const [page, setPage] = useState(1);
  const [detail, setDetail] = useState<RequestLog | null>(null);
  const diagnosis = detail && detail.status >= 400 ? requestLogDiagnosis(detail) : null;

  const [keyId, setKeyId] = useState('all');
  const [status, setStatus] = useState('all');
  const [days, setDays] = useState(DEFAULT_DAYS);
  /** 账号筛选：`all` / `none`（未采集）/ 某个账号的 uid8 */
  const [account, setAccount] = useState('all');
  /** 文本筛选的**输入值**：绑在输入框上，逐字符更新（打字本身不能卡） */
  const [model, setModel] = useState('');
  const [ip, setIp] = useState('');

  /** 筛选一变就回第 1 页：停在第 5 页上看新筛选的结果，多半是一张空表 */
  const backToFirstPage = useCallback(() => setPage(1), []);

  /**
   * 文本筛选的**落定值**（防抖 400ms）。取数与依赖数组都用它，**不用输入值**——
   * 否则输入 `kimi` 会连发 4 次请求（`k` / `ki` / `kim` / `kimi`）。
   *
   * 页码复位挂在 `onSettle` 上，而不是另写一个 `useEffect(() => setPage(1), [modelQ])`：
   * 落定值与页码必须落在**同一次更新**里，否则会先按「新筛选 + 旧页码」查一次、
   * 再回第 1 页查第二次。理由见 lib/use-debounce.ts 的注释。
   */
  const [modelQ, applyModel] = useDebounced(model, 400, backToFirstPage);
  const [ipQ, applyIp] = useDebounced(ip, 400, backToFirstPage);

  /**
   * 切版本时回到第 1 页，并把账号筛选复位成「全部账号」。
   *
   * 为什么必须重置：两个版本的日志条数不同，停在「第 5 页」再切版本会去查另一个
   * 版本的第 5 页——那边可能只有 1 页，于是看到空白表格和「第 5 页 / 共 1 页」
   * 这种自相矛盾的页码。其余筛选项（天数 / 密钥 / 状态）都是这么做的，版本不该例外。
   *
   * 账号筛选同理：下拉只列**当前版本**的账号，两个版本走不同账号池。在国内版选了
   * 某个账号再切到国际版，那个账号的日志在国际版里一条都没有——带着它查只会得到
   * 一张空表，而下拉里根本找不到这个值。
   *
   * 写法说明：用「渲染期纠正 state」而不是 `useEffect` + `setPage`。
   * 后者会先用旧页码发一次请求、再重置页码发第二次（白白多查一次，且第一份
   * 结果可能短暂显示出来）。在渲染期直接 setState，React 会在本次渲染结束前
   * 立刻用新 state 重渲染，下面的取数只跑一次、拿到的就是第 1 页。
   */
  const lastRealm = useRef(realm);
  if (lastRealm.current !== realm) {
    lastRealm.current = realm;
    if (page !== 1) setPage(1);
    setAccount('all');
  }

  /**
   * 日志列表。依赖分两组，因为**翻页和切版本的要求正好相反**
   * （判据与理由都在 lib/async-state.ts 的 `depMode` 里）：
   *
   *  · `realm` 变了 = 换了一个数据上下文 → **清空重取**。旧版本的日志留在屏幕上、
   *    而标题已经写着另一个版本，比空着更误导。切版本也必须**立即**重取，
   *    不能只等 60 秒心跳——用户点一下没反应会以为功能坏了（实测反馈）。
   *  · 其余（页码 / 天数 / 密钥 / 状态 / 模型 / IP）= 只是换了个查询范围 → **保留现有
   *    内容静默重取**。翻页是高频操作，若也清空，每翻一页都会闪一次骨架，
   *    看起来像页面在抽搐。
   *
   * **七个筛选项全部进 `refreshDeps`**（这是本次修掉的自相矛盾）：原先只有
   * `page` / `days` 在依赖里，另外四个只在点「查询」时生效，于是同一排控件有两种
   * 脾气——天数改完立刻变，密钥改完要再点一下。而「在第 1 页点筛选没反应」那个
   * 更早的坑（`setPage(1)` 在页码本来就是 1 时是空操作）当时是靠显式补一次
   * `reloadLogs()` 绕过去的；现在筛选项本身就是依赖，改哪个都会重取，绕法连同
   * 那个「查询」按钮一起不需要了。
   *
   * 文本类（模型 / IP）进依赖的是**防抖落定值**，不是输入值——见上方 `useDebounced`。
   */
  const {
    values,
    errors: logErrors,
    isInitialLoading,
    isInitialFailed,
    isRefreshing,
    reload: reloadLogs,
  } = useAsyncAll(
    {
      logs: () =>
        logApi.list({
          page,
          size: PAGE_SIZE,
          key_id: keyId === 'all' ? undefined : keyId,
          model: modelQ || undefined,
          status: status === 'all' ? undefined : status,
          ip: ipQ || undefined,
          days: Number(days) || undefined,
          realm,
          // `all` 不传 = 不过滤；`none` 是后端认的「未采集」字面量
          account: account === 'all' ? undefined : account,
        }),
    },
    [realm],
    [page, days, keyId, status, modelQ, ipQ, account],
  );

  /**
   * 筛选下拉用的密钥列表，**单独一个 hook**。
   *
   * 它只喂那个下拉，既不随翻页也不随天数变化；若并进上面那组，每次翻页都会
   * 白打一个请求。它的失败按「部分失败」处理——下拉取不到，不该把整页日志顶掉。
   */
  const {
    values: keyValues,
    errors: keyErrors,
    reload: reloadKeys,
  } = useAsyncAll({keys: () => keyApi.list()}, []);

  /**
   * 账号筛选下拉用的账号列表，理由同上面的密钥列表：只喂下拉、不随翻页变化、
   * 失败按「部分失败」处理。取默认分组（不带 upstream_id），见 accountFilterOptions。
   */
  const {
    values: accountValues,
    errors: accountErrors,
    reload: reloadAccounts,
  } = useAsyncAll({accounts: () => accountApi.list()}, []);

  /**
   * 账号回填自诊断（issue #232）。
   *
   * 这一列空的时候，用户只看到「未采集（稍后自动回填）」，而真实原因有四种：
   * 装成了 docker 模式但没有 socket、日志路径写错、上游改了行格式、时钟对不上。
   * 后端把事实（模式 / 路径 / 读到几行 / 解析出几条）与结论一起返回，这里只在
   * **确实有话说**时显示一行，不占常驻版面。
   */
  // 非管理员没有这个接口的权限：不给 fetcher 就不会打请求（返回 undefined 即跳过）。
  const {
    values: backfillValues,
    errors: backfillErrors,
    isRefreshing: checkingBackfill,
    reload: reloadBackfill,
  } = useAsyncAll(
    {backfill: isAdmin ? () => logApi.accountBackfill() : () => Promise.resolve(undefined)},
    [isAdmin],
  );
  const backfill = isAdmin ? backfillValues.backfill : undefined;
  const backfillReason = backfill?.reason;
  const failureCount = backfill?.consecutive_failures ?? 0;
  const lastFilled = backfill?.last_filled_at ?? 0;
  const backfillHint = backfillReason && [
    'starting', 'collector_error', 'collector_stalled', 'native_empty', 'native_missing',
    'native_unreadable', 'native_unwritten', 'docker_empty', 'docker_unavailable', 'journal_empty',
    'format_missing', 'unmatched',
  ].includes(backfillReason) ? t(`logs.backfill.${backfillReason}`) : backfill?.hint;

  const logs: RequestLog[] = values.logs?.items ?? EMPTY_LOGS;
  const total = values.logs?.total ?? 0;
  const keys: ApiKey[] = keyValues.keys ?? EMPTY_KEYS;
  const accounts: Account[] = accountValues.accounts?.accounts ?? EMPTY_ACCOUNTS;
  /** uid8 → 备注（#528）：日志里只有 `昵称(uid8)`，靠账号列表反查备注。 */
  const notesByUid8 = new Map<string, string>();
  for (const a of accounts) {
    const uid8 = (a.uid || '').slice(0, 8).toLowerCase();
    if (uid8 && a.note) notesByUid8.set(uid8, a.note);
  }

  /** 下拉选项：只列当前版本的账号；昵称重名 / uid8 碰撞时追加 uid8（见 accountFilterOptions） */
  const accountOptions = accountFilterOptions(
    accounts,
    realm,
    (name, uid8) => t('logs.accountNameWithUid', {name, uid8}),
    (names, count, uid8) => t('logs.accountCollisionLabel', {names, count, uid8}),
    (uid8) => notesByUid8.get(uid8) ?? '',
    t('accounts.noNote'),
  );

  /**
   * 选中的账号不在下拉里了 → 复位成「全部账号」。
   *
   * 什么时候会发生：账号列表重取成功、但选中的那个号已被删除 / 移出默认分组
   * （例如点了「重试」之后）。此时 Radix Select 的触发器**既不显示文字也不显示
   * 占位符**——它的文字来自「被选中那一项」，那一项不存在就没有内容可注入——
   * 于是用户看到一块空白的下拉和一张**仍被这个账号筛过**的表，完全无从判断当前
   * 按什么在筛。复位比留着一个看不见的筛选更诚实。
   *
   * 同样用渲染期纠正 state（理由见上）：不加这层的话，得先用旧值查一次、再复位
   * 重查一次。
   *
   * 加「账号列表已取到」这个前提，是为了只在**真的丢了选项**时复位：
   *   · 账号列表还没取到时（首屏、或整页失败重试中）选项必然为空，这时复位会把
   *     一个用户刚选的值悄悄抹掉——那不该发生，也不需要发生；
   *   · 切版本的情况已由上面 `lastRealm` 那段先复位成 `'all'`，不会走到这里。
   * 实际上「能选中某个账号」本身就意味着列表已经取到过（选项来自列表），且刷新
   * 是**合并**旧值而不是清空（见 useAsyncAll），所以这个前提几乎总是成立；加上它
   * 是为了不依赖那条推理。
   */
  const hasAccounts = accountValues.accounts !== undefined;
  if (
    hasAccounts && account !== 'all' && account !== ACCOUNT_NONE
    && !accountOptions.some((o) => o.value === account)
  ) {
    setAccount('all');
  }

  const failedCount = Object.keys(logErrors).length + Object.keys(keyErrors).length
    + Object.keys(accountErrors).length + Object.keys(backfillErrors).length;

  /** 重试时也更新账号诊断，不能让过期告警一直留在页面上。 */
  const retry = useCallback(() => {
    void reloadLogs();
    void reloadKeys();
    void reloadAccounts();
    if (isAdmin) void reloadBackfill();
  }, [reloadLogs, reloadKeys, reloadAccounts, reloadBackfill, isAdmin]);

  // 列表和账号诊断一起更新；后台回填恢复后横幅会自动消失。
  // useHeartbeat 在标签页隐藏时暂停，重新可见时立即刷新，不重置筛选条件。
  useHeartbeat(() => {
    void reloadLogs();
    void reloadAccounts();
    if (isAdmin) void reloadBackfill();
  }, 60000);

  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));

  /**
   * 回到第 1 页并重取。
   *
   * 给「清空日志」用：清完之后要看的是**第 1 页**，而不是刚才停留的那一页。
   * 页码本来就在第 1 页时 `setPage(1)` 是空操作、依赖没变、不会触发重取，
   * 所以得显式补一次 `reloadLogs()`；页码真的变了就交给依赖去重取，否则会连打两次。
   */
  function refetchFromFirstPage() {
    if (page === 1) reloadLogs();
    else setPage(1);
  }

  /** 有没有筛选项不是默认值（决定「重置」按钮能不能点） */
  const isFiltered =
    keyId !== 'all' || status !== 'all' || days !== DEFAULT_DAYS || model !== '' || ip !== ''
    || account !== 'all';

  /**
   * 一键重置全部筛选。
   *
   * 文本类必须走 `applyXxx('')`（立即落定）而不是只 `setModel('')`：后者要等 400ms
   * 防抖走完才真正生效，中间会先按「旧的文本筛选 + 新的下拉筛选」查一次，列表闪两下。
   * 这里所有 setState 都在同一个事件处理器里，React 合批成一次渲染 → 只重取一次。
   */
  function resetFilters() {
    setKeyId('all');
    setStatus('all');
    setDays(DEFAULT_DAYS);
    setModel('');
    setIp('');
    setAccount('all');
    applyModel('');
    applyIp('');
    setPage(1);
  }

  const header = (
    <PageHeader
      title={t('logs.title')}
      description={t('logs.description')}
      actions={
        <>
          {isAdmin && (
            <ConfirmDialog
              title={t('logs.clearTitle')}
              description={t('logs.clearDesc')}
              confirmText={t('common.clear')}
              destructive
              onConfirm={async () => {
                await logApi.clear();
                notify.ok(t('logs.cleared'));
                refetchFromFirstPage();
              }}
              trigger={
                <Button variant="outline" size="sm" className="rounded-full text-red-500">
                  <Trash2 />
                  {t('common.clear')}
                </Button>
              }
            />
          )}
        </>
      }
    />
  );

  /**
   * 首屏还没拿到日志：先给骨架，别先渲染「第 1 页 / 共 1 页」和「暂无日志」——
   * 那两句话在数据还在路上时都是错的。整页错误态同理：一份都没取到时，
   * 让用户看到「数据加载失败 + 重试」，而不是一张空表和一句「暂无日志」。
   */
  if (isInitialFailed || isInitialLoading) {
    return (
      <div className="flex flex-col gap-4 md:gap-6">
        {header}
        {isInitialFailed ? (
          <LoadError variant="page" onRetry={retry} />
        ) : (
          <LogsSkeleton />
        )}
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-4 md:gap-6" aria-busy={isRefreshing}>
      {header}

      {/* 部分失败：已经显示出来的日志仍然是对的，只是可能不是最新的。
          用一条常驻提示说明，**不把表格顶掉**；下一次刷新成功后自动消失。 */}
      {failedCount > 0 && <LoadError message={t('state.partialFailed')} onRetry={retry} />}

      {/* 账号列一直是「未采集」时说明为什么 —— 否则用户只能看到一句
          「稍后自动回填」等下去，而它可能永远不会填上。 */}
      {backfill && backfillHint && (
        <div role="status" className="grid grid-cols-[auto_minmax(0,1fr)] items-start gap-x-3 gap-y-2 rounded-2xl border border-amber-500/30 bg-amber-500/5 p-4 sm:grid-cols-[auto_minmax(0,1fr)_auto]">
          <TriangleAlert aria-hidden="true" className="mt-0.5 size-4 text-amber-700 dark:text-amber-400" />
          <div className="space-y-1 [overflow-wrap:anywhere]">
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm font-medium">
              <span>{t('logs.backfill.title')}</span>
              {failureCount > 0 && (
                <span className="text-xs text-amber-800 tabular-nums dark:text-amber-300">
                  {t('logs.backfill.failures', {count: failureCount})}
                </span>
              )}
            </div>
            <p className="text-sm leading-relaxed">{backfillHint}</p>
            <div className="flex flex-wrap gap-x-3 gap-y-1 text-xs leading-5 text-muted-foreground">
              <span>{t('logs.accountBackfillHint', {mode: backfill.mode, source: backfill.source})}</span>
              {backfill.reason === 'collector_error' && /^[A-Za-z][A-Za-z0-9_]{0,63}$/.test(backfill.error) && (
                <code>{backfill.error}</code>
              )}
              {lastFilled > 0 && <span>{t('logs.backfill.lastFilled', {time: fmtDateTime(lastFilled)})}</span>}
            </div>
          </div>
          <Button type="button" size="sm" variant="outline" disabled={checkingBackfill}
                  className="col-start-2 min-h-9 max-w-full justify-self-start rounded-full sm:col-start-3"
                  onClick={() => void reloadBackfill()}>
            <RotateCcw aria-hidden="true" className={checkingBackfill ? 'size-3.5 motion-safe:animate-spin' : 'size-3.5'} />
            {t('logs.accountBackfillRecheck')}
          </Button>
        </div>
      )}

      <section className="rounded-[20px] bg-muted p-4">
        <div className="grid grid-cols-2 items-end gap-3 md:grid-cols-7">
          <div className="space-y-1.5">
            <Label className="text-[11px] text-muted-foreground">{t('logs.filterRange')}</Label>
            <Select value={days} onValueChange={(v) => { setDays(v); setPage(1); }}>
              <SelectTrigger className="bg-background" aria-label={t('logs.filterRange')}><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="1">{t('logs.last24h')}</SelectItem>
                <SelectItem value="7">{t('stats.last7')}</SelectItem>
                <SelectItem value="30">{t('stats.last30')}</SelectItem>
                <SelectItem value="90">{t('stats.last90')}</SelectItem>
              </SelectContent>
            </Select>
          </div>
          <div className="space-y-1.5">
            <Label className="text-[11px] text-muted-foreground">{t('logs.filterKey')}</Label>
            <Select value={keyId} onValueChange={(v) => { setKeyId(v); setPage(1); }}>
              <SelectTrigger className="bg-background" aria-label={t('logs.filterKey')}><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="all">{t('logs.allKeys')}</SelectItem>
                {keys.map((k) => (
                  <SelectItem key={k.id} value={String(k.id)}>{k.name}</SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          {/* 按账号筛选（绑了多个号时排查限流用）。选项来自账号列表而不是从日志去重：
              日志里只有近期出现过的号，且改名后会对不上。只列**当前版本**的账号——
              日志按版本筛，列另一个版本的账号选哪个都是空表。「未采集」只含本该有
              账号却没有的行（与顶部「账号回填」提示在 account_expected 上一致，但
              **不限时间窗**——提示只看最近几分钟，这里能翻出更早的积压），被 IP 拦截
              这类本来就没账号的不在其中。 */}
          <div className="space-y-1.5">
            <Label className="text-[11px] text-muted-foreground">{t('logs.filterAccount')}</Label>
            <Select value={account} onValueChange={(v) => { setAccount(v); setPage(1); }}>
              <SelectTrigger className="bg-background" aria-label={t('logs.filterAccount')}><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="all">{t('logs.allAccounts')}</SelectItem>
                <SelectItem value={ACCOUNT_NONE}>{t('logs.accountNone')}</SelectItem>
                {/* value 就是 uid8，accountFilterOptions 已保证它逐项唯一（碰撞的账号合成了一项） */}
                {accountOptions.map((opt) => (
                  <SelectItem key={opt.value} value={opt.value}>{opt.label}</SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          <div className="space-y-1.5">
            <Label className="text-[11px] text-muted-foreground">{t('accounts.colStatus')}</Label>
            <Select value={status} onValueChange={(v) => { setStatus(v); setPage(1); }}>
              <SelectTrigger className="bg-background" aria-label={t('accounts.colStatus')}><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="all">{t('common.all')}</SelectItem>
                <SelectItem value="ok">{t('common.success')}</SelectItem>
                <SelectItem value="error">{t('common.failure')}</SelectItem>
              </SelectContent>
            </Select>
          </div>
          <div className="space-y-1.5">
            <Label className="text-[11px] text-muted-foreground">{t('nav.models')}</Label>
            {/* 文本类防抖 400ms 后自动生效，没有「查询」按钮要按 */}
            <Input value={model} onChange={(e) => setModel(e.target.value)} placeholder={t('common.all')} className="bg-background" />
          </div>
          <div className="space-y-1.5">
            <Label className="text-[11px] text-muted-foreground">{t('logs.filterIp')}</Label>
            <Input value={ip} onChange={(e) => setIp(e.target.value)} placeholder={t('common.all')} className="bg-background" />
          </div>
          {/* 原来这里是「查询」按钮。七个筛选项现在都是改完即生效，那个按钮点了
              只会把同一份查询再打一次，所以换成「重置」——它才是有用的那个动作。
              没有筛选时置灰而不是隐藏：隐藏会让这一格塌掉、整排控件左右跳。 */}
          <Button
            variant="outline"
            className="rounded-full"
            disabled={!isFiltered}
            onClick={resetFilters}
          >
            <RotateCcw />
            {t('logs.reset')}
          </Button>
        </div>
      </section>

      <section className="overflow-hidden rounded-[20px] bg-muted">
        <Table>
          <TableHeader>
            <TableRow className="border-b border-border/60 hover:bg-transparent">
              <TableHead className="pl-4 text-[11px] text-muted-foreground">{t('logs.colTime')}</TableHead>
              <TableHead className="text-[11px] text-muted-foreground">{t('nav.keys')}</TableHead>
              <TableHead className="text-[11px] text-muted-foreground">IP</TableHead>
              <TableHead className="text-[11px] text-muted-foreground">{t('logs.colAccount')}</TableHead>
              <TableHead className="text-[11px] text-muted-foreground">{t('logs.colChannel')}</TableHead>
              <TableHead className="text-[11px] text-muted-foreground">{t('nav.models')}</TableHead>
              <TableHead className="text-[11px] text-muted-foreground">{t('logs.colEffort')}</TableHead>
              <TableHead className="text-[11px] text-muted-foreground">{t('accounts.colStatus')}</TableHead>
              <TableHead className="text-[11px] text-muted-foreground">{t('logs.colFirstFrame')}</TableHead>
              <TableHead className="text-[11px] text-muted-foreground">{t('logs.colFirstToken')}</TableHead>
              <TableHead className="text-[11px] text-muted-foreground">{t('logs.colLatency')}</TableHead>
              <TableHead className="text-[11px] text-muted-foreground">Token</TableHead>
              {/* 按 DeepSeek 官方价估算的费用（issue #380）。与右边「积分」是两回事：
                  积分是上游真实扣的，费用是「这些 token 按官方价买要多少钱」。 */}
              <TableHead className="whitespace-nowrap text-[11px] text-muted-foreground">
                {t('logs.colCost')}
              </TableHead>
              <TableHead className="pr-4 text-[11px] text-muted-foreground">{t('metric.paid')}</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {logs.map((l) => (
              <TableRow
                key={l.id}
                className="cursor-pointer border-b border-border/40"
                onClick={() => setDetail(l)}
              >
                <TableCell className="pl-4 text-xs text-muted-foreground">{fmtDateTimeMarked(l.ts)}</TableCell>
                <TableCell className="text-xs">{l.key_name || '—'}</TableCell>
                <TableCell className="font-mono text-xs text-muted-foreground">{l.ip}</TableCell>
                {/* 本次用的上游账号（issue #69）。账号由上游选、不在响应里回传，
                    这一列是采集它的容器日志后按时间对回来的——比请求晚几秒，
                    所以刚打完的请求可能还是「—」，稍后刷新就有。 */}
                <TableCell className="text-xs">
                  <AccountCell account={l.account} notes={notesByUid8} noNote={t('accounts.noNote')} />
                </TableCell>
                {/* 客户端渠道（issue #233）：按 UA 归类，用来定位「哪类客户端在把
                    账号打进 429」。旧记录没有这一列，显示「—」而不是猜一个。 */}
                <TableCell className="font-mono text-[11px] text-muted-foreground"
                           title={l.channel ? `User-Agent: ${l.ua || ''}` : undefined}>
                  {l.channel || '—'}
                </TableCell>
                <TableCell className="text-xs">
                  {l.model || '—'}
                  {l.mapped_model && l.mapped_model !== l.model && (
                    <span className="ml-1 text-[11px] text-muted-foreground">→{l.mapped_model}</span>
                  )}
                </TableCell>
                {/*
                  思考强度：客户端显式传的 reasoning_effort（low/medium/high/max…）。
                  没传就显示「—」而不是猜默认档——同一模型不同版本的默认档可能不同，
                  写死会把「客户端没传」误读成「客户端要了某个档位」。
                */}
                <TableCell className="text-xs">
                  {l.effort ? (
                    <Badge variant="secondary" className="rounded-full font-mono text-[10px]">
                      {l.effort}
                    </Badge>
                  ) : (
                    <span className="text-muted-foreground/50">—</span>
                  )}
                </TableCell>
                <TableCell>
                  {l.status >= 200 && l.status < 300 ? (
                    <Badge variant="secondary" className="rounded-full text-emerald-600 dark:text-emerald-400">{l.status}</Badge>
                  ) : l.status >= 400 && l.status < 500 ? (
                    <Badge variant="secondary" className="rounded-full bg-amber-500/12 text-amber-600 dark:text-amber-400">
                      {l.status || 'ERR'}
                    </Badge>
                  ) : (
                    <Badge variant="destructive" className="rounded-full">{l.status || 'ERR'}</Badge>
                  )}
                </TableCell>
                {/* 首帧延迟（issue #493）：上游第一个带负载的 `data:` 帧到达时刻，
                    不区分 role/推理/正文，与上游 TTFB 同口径。它比首字早得多，
                    判断「建连/排队快慢」看这一列；非流式与空流没有帧，显示 —。
                    注意用 != null 判断：0 是合法值（同一秒内就回帧）。 */}
                <TableCell className="text-xs tabular-nums text-muted-foreground">
                  {l.first_frame_ms != null ? (
                    fmtLatency(l.first_frame_ms)
                  ) : (
                    <span className="text-muted-foreground/50">—</span>
                  )}
                </TableCell>
                {/* 首字延迟：反映「上游多久开始回话」。回答越长总耗时越大，
                    所以判断上游快慢只看这一列。非流式请求没有中间过程，显示 —。 */}
                <TableCell
                  className={
                    'text-xs tabular-nums ' +
                    (l.first_token_ms != null && l.first_token_ms >= 3000
                      ? 'font-medium text-amber-600 dark:text-amber-400'
                      : 'text-muted-foreground')
                  }
                >
                  {l.first_token_ms != null ? (
                    fmtLatency(l.first_token_ms)
                  ) : (
                    <span className="text-muted-foreground/50">—</span>
                  )}
                </TableCell>
                <TableCell className="text-xs tabular-nums text-muted-foreground">
                  {fmtLatency(l.latency_ms)}
                </TableCell>
                <TableCell className="text-xs tabular-nums">
                  {l.prompt_tokens + l.completion_tokens > 0 ? (
                    fmtNumber(l.prompt_tokens + l.completion_tokens)
                  ) : (
                    <span className="text-muted-foreground/70">—</span>
                  )}
                  {l.stream && <span className="ml-1 text-[11px] text-muted-foreground">{t('logs.streamShort')}</span>}
                  {/* 提示词缓存（issue #69）：用户靠这条判断「缓存到底有没有起作用」。
                      上游没返回这三个字段时整块不显示（而不是显示 0%）——
                      与「确实没命中」不是一回事。 */}
                  {typeof l.cache_hit_tokens === 'number' ? (
                    <span
                      className={
                        'ml-1 text-[10px] ' +
                        (l.cache_hit_tokens > 0
                          ? 'text-emerald-600 dark:text-emerald-400'
                          : 'text-amber-600 dark:text-amber-400')
                      }
                      title={t('logs.cacheTitle', {
                        hit: fmtNumber(l.cache_hit_tokens),
                        miss: fmtNumber(l.cache_miss_tokens ?? 0),
                      })}
                    >
                      {l.cache_hit_tokens > 0
                        ? t('logs.cacheShort', {pct: cachePct(l)})
                        : t('logs.cacheMissShort')}
                    </span>
                  ) : null}
                </TableCell>
                {/* 费用：null = 这个模型没收录价目（glm / kimi …）或该行在功能上线前
                    写入，显示「—」。绝不兜底成 ¥0——那会被读成「这次调用免费」。 */}
                <TableCell className="whitespace-nowrap text-xs tabular-nums">
                  {l.cost != null ? (
                    fmtMoney(l.cost)
                  ) : (
                    <span className="text-muted-foreground/50">—</span>
                  )}
                </TableCell>
                <TableCell className="pr-4 text-xs tabular-nums">
                  {typeof l.credit === 'number' ? (
                    <span className={l.credit > 0 ? 'text-amber-600 dark:text-amber-400' : ''}>
                      {fmtCredit(l.credit)}
                    </span>
                  ) : (
                    <span className="text-muted-foreground/70" title={t('logs.noCreditTitle')}>—</span>
                  )}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>

        {/* 走到这里说明首屏已经就绪——还在取数时上面已经整块返回骨架了。
            所以「没有日志」是真的没有，不需要再拿「请求在不在飞」去兜一层
            （原先那个 `!loading` 判据正是这个意思，现在由骨架分支统一承担）。 */}
        {!logs.length && (
          <EmptyState
            icon={ScrollText}
            title={t('logs.emptyTitle')}
            description={t('logs.emptyDesc')}
            className="flex flex-col items-center justify-center py-16 text-center"
          />
        )}

        <div className="flex items-center justify-between px-4 py-3">
          <div className="text-[11px] text-muted-foreground">
            {t('logs.pageInfo', {total: fmtNumber(total), page, pages})}
          </div>
          <div className="flex gap-1">
            <Button
              variant="outline"
              size="icon"
              className="h-7 w-7 rounded-md"
              aria-label={t('common.previousPage')}
              disabled={page <= 1}
              onClick={() => setPage((p) => Math.max(1, p - 1))}
            >
              <ChevronLeft className="h-3.5 w-3.5" />
            </Button>
            <Button
              variant="outline"
              size="icon"
              className="h-7 w-7 rounded-md"
              aria-label={t('common.nextPage')}
              disabled={page >= pages}
              onClick={() => setPage((p) => Math.min(pages, p + 1))}
            >
              <ChevronRight className="h-3.5 w-3.5" />
            </Button>
          </div>
        </div>
      </section>

      <Drawer open={!!detail} onOpenChange={(v) => !v && setDetail(null)}>
        <DrawerContent>
          <DrawerHeader>
            <DrawerTitle>{t('logs.detailTitle', {id: detail?.id ?? ''})}</DrawerTitle>
            <DrawerDescription>{detail ? fmtDateTime(detail.ts) : ''}</DrawerDescription>
          </DrawerHeader>
          {detail && (
            <div className="min-h-0 flex-1 space-y-3 overflow-y-auto px-4 pb-8 text-xs">
              {diagnosis && (
                <aside className="flex flex-wrap items-center gap-3 rounded-xl border border-amber-500/30 bg-amber-500/10 p-3 leading-relaxed text-amber-900 dark:text-amber-100">
                  <div className="min-w-0 flex-1 basis-56 [overflow-wrap:anywhere]">
                    <h3 className="flex flex-wrap items-center gap-1.5 font-medium">
                      <TriangleAlert aria-hidden="true" className="size-4 shrink-0" />
                      {diagnosis.openingStatus
                        ? t('logs.streamFailure', {http: diagnosis.openingStatus, status: detail.status})
                        : `HTTP ${detail.status}`}
                      {diagnosis.hint && <span>{t('logs.troubleshooting')}</span>}
                    </h3>
                    {diagnosis.reserveSource ? (
                      <div className="mt-1.5 space-y-0.5">
                        <p className="font-medium">{t(`logs.reserveSource.${diagnosis.reserveSource}`)}</p>
                        <p className="text-pretty text-foreground">
                          {t(diagnosis.reserveReason ? `logs.reserveReason.${diagnosis.reserveReason}` : 'logs.hintReserve')}
                        </p>
                      </div>
                    ) : diagnosis.hint && <p className="mt-1 text-pretty text-foreground">{t(diagnosis.hint)}</p>}
                    {diagnosis.retryAfter && (
                      <p className="mt-1 font-medium tabular-nums">
                        {t('logs.retryAfter', {seconds: diagnosis.retryAfter})}
                      </p>
                    )}
                  </div>
                  <CopyButton
                    value={diagnosis.summary}
                    label={t('logs.copyDiagnosis')}
                    variant="outline"
                    size="sm"
                    showLabel
                    className="h-auto min-h-9 max-w-full whitespace-normal rounded-full py-1.5 text-xs text-foreground"
                  />
                  {/* 剪贴板被浏览器拒绝时也能手动选择脱敏信息，不必复制下面的错误原文。 */}
                  <details className="min-w-0 basis-full">
                    <summary className="cursor-pointer">{t('logs.viewDiagnosis')}</summary>
                    <textarea
                      aria-label={t('logs.viewDiagnosis')}
                      data-vaul-no-drag
                      readOnly
                      rows={8}
                      value={diagnosis.summary}
                      className="mt-2 w-full resize-y select-text rounded-md border bg-background p-2 font-mono text-xs text-foreground"
                    />
                  </details>
                </aside>
              )}
              {([
                ['ip', t('logs.rowIp'), detail.ip],
                ['key', t('logs.rowKey'), detail.key_name || '—'],
                [
                  'account',
                  t('logs.rowAccount'),
                  detail.account || (detail.account_expected === false
                    ? t('logs.accountNotAssigned')
                    : t('logs.accountPending')),
                ],
                ['model', t('logs.rowModel'), detail.model || '—'],
                ['mapped', t('logs.rowMappedModel'), detail.mapped_model || '—'],
                ['status', t('logs.rowStatus'), String(detail.status)],
                [
                  'firstFrame',
                  t('logs.rowFirstFrame'),
                  detail.first_frame_ms != null
                    ? fmtLatency(detail.first_frame_ms)
                    : t('logs.notCollected'),
                ],
                [
                  'firstToken',
                  t('logs.rowFirstToken'),
                  detail.first_token_ms != null
                    ? fmtLatency(detail.first_token_ms)
                    : t('logs.notCollected'),
                ],
                ['latency', t('logs.rowLatency'), fmtLatency(detail.latency_ms)],
                [
                  'cost',
                  t('logs.rowCost'),
                  detail.cost != null ? fmtMoney(detail.cost) : t('logs.costUnavailable'),
                ],
                ['promptTokens', 'Prompt Token', fmtNumber(detail.prompt_tokens)],
                ['completionTokens', 'Completion Token', fmtNumber(detail.completion_tokens)],
                // 提示词缓存三段（issue #69）。null 显示「未采集」而不是 0：
                // 老上游不返回这三个字段，显示 0 会让人以为缓存从未生效。
                [
                  'cacheHit',
                  t('logs.rowCacheHit'),
                  detail.cache_hit_tokens != null
                    ? fmtNumber(detail.cache_hit_tokens)
                    : t('logs.notCollected'),
                ],
                [
                  'cacheMiss',
                  t('logs.rowCacheMiss'),
                  detail.cache_miss_tokens != null
                    ? fmtNumber(detail.cache_miss_tokens)
                    : t('logs.notCollected'),
                ],
                [
                  'cacheWrite',
                  t('logs.rowCacheWrite'),
                  detail.cache_write_tokens != null
                    ? fmtNumber(detail.cache_write_tokens)
                    : t('logs.notCollected'),
                ],
                [
                  'credit',
                  t('logs.rowCredit'),
                  typeof detail.credit === 'number'
                    ? fmtCredit(detail.credit) + (detail.credit > 0 ? '' : t('logs.unbilled'))
                    : t('logs.noCredit'),
                ],
                ['stream', t('logs.rowStream'), detail.stream ? t('common.yes') : t('common.no')],
                ['ua', 'User-Agent', detail.ua || '—'],
                ['error', t('logs.rowError'), detail.error || '—'],
              ] as [string, string, string][]).map(([id, k, v]) => {
                // 这些字段内容较长且常需要贴出来（排查 / 反馈），给出复制入口
                const copyable = ['ip', 'ua', 'error'].includes(id) && v !== '—';
                return (
                  <div key={id} className="flex items-start gap-3">
                    <div className="w-32 shrink-0 text-muted-foreground">{k}</div>
                    <div className="min-w-0 flex-1 break-all font-mono">{v}</div>
                    {copyable && <CopyButton value={v} title={t('logs.copyField', {field: k})} className="-mt-1" />}
                  </div>
                );
              })}
            </div>
          )}
        </DrawerContent>
      </Drawer>
    </div>
  );
}

/**
 * 首屏骨架。
 *
 * 分两块对着真实版面：筛选区（一行七个控件）与表格区（表头 + 8 行 + 页码条）。
 * 尺寸都照着真实控件给（输入框 36px、行高约 37px），数据到位时版面不跳——
 * 骨架比真实内容矮一截的话，加载完会整页往下窜一下，比没有骨架更难受。
 */
function LogsSkeleton() {
  return (
    <>
      <FilterSkeleton />
      <LogsTableSkeleton />
    </>
  );
}

/** 筛选区骨架：六个「标签 + 控件」加一个「重置」按钮，正好填满七列网格 */
function FilterSkeleton() {
  return (
    <section className="rounded-[20px] bg-muted p-4">
      <div className="grid grid-cols-2 items-end gap-3 md:grid-cols-7">
        {Array.from({length: 6}, (_, i) => (
          <div key={i} className="space-y-1.5">
            <SkeletonBar className="h-2.5 w-12" />
            <SkeletonBar className="h-9 w-full rounded-md" />
          </div>
        ))}
        <SkeletonBar className="h-9 w-full rounded-full" />
      </div>
    </section>
  );
}

/** 表格骨架：表头一行 + 8 行数据 + 底部页码条，列宽大致对着真实各列 */
function LogsTableSkeleton() {
  const headWidths = ['w-20', 'w-12', 'w-16', 'w-16', 'w-14', 'w-10', 'w-12', 'w-12', 'w-14', 'w-10'];
  const cellWidths = ['w-24', 'w-14', 'w-20', 'w-20', 'w-16', 'w-10', 'w-12', 'w-12', 'w-16', 'w-12'];
  return (
    <section className="overflow-hidden rounded-[20px] bg-muted">
      <div className="flex items-center gap-4 border-b border-border/60 px-4 py-2.5">
        {headWidths.map((w, i) => (
          <SkeletonBar key={i} className={`h-2.5 ${w}`} />
        ))}
      </div>
      {Array.from({length: 8}, (_, r) => (
        <div key={r} className="flex items-center gap-4 border-b border-border/40 px-4 py-2.5">
          {cellWidths.map((w, i) => (
            <SkeletonBar key={i} className={`h-3 ${w}`} />
          ))}
        </div>
      ))}
      <div className="flex items-center justify-between px-4 py-3">
        <SkeletonBar className="h-3 w-28" />
        <div className="flex gap-1">
          <SkeletonBar className="h-7 w-7 rounded-md" />
          <SkeletonBar className="h-7 w-7 rounded-md" />
        </div>
      </div>
    </section>
  );
}

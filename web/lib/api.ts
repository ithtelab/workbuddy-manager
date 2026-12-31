import axios, {AxiosError, type AxiosRequestConfig} from 'axios';
import {BASE_PATH} from './base-path';
import {t, tp} from './i18n';
import type {Realm} from './realm-context';
import type {
  Account,
  AccountsResponse,
  RefreshPlan,
  DailyPlan,
  CreditQueuePlan,
  CreditQueueStatus,
  TaskSchedulerStatus,
  TaskSchedulerApply,
  DailyTask,
  CreditsFlow,
  AccountUsageResponse,
  AccountModelUsageResponse,
  ApiKey,
  ApiToken,
  AuditLogPage,
  Changelog,
  CheckinLogPage,
  ClaimInfo,
  ProxyProbe,
  ProxyPool,
  RouteBindingsResponse,
  ProxyRoute,
  ProxyRouteReload,
  ProxyRouteList,
  ProxySettings,
  CreatedApiToken,
  CreatedRedPacket,
  CreditExpiry,
  CreditsMeta,
  DatabaseCompactResult,
  DatabaseStatus,
  DrawResult,
  AccountBackfillInfo,
  AutoUpdateConfig,
  AutoUpdateInfo,
  GithubMirror,
  GatewayCors,
  ImageBudget,
  IpAccessLog,
  IpRule,
  KeyExportResult,
  KeyImportDetectResult,
  KeyImportResult,
  KeyImportStatus,
  Me,
  ModelCatalog,
  PricingInfo,
  ModelListResponse,
  Page,
  PgSyncConfig,
  PgSyncConfigResponse,
  PgSyncStatus,
  PgSyncTestResult,
  PlaygroundModels,
  ProbeModelsResponse,
  RedPacket,
  RedPacketDetail,
  RedPacketKind,
  RedPacketMode,
  ReloadState,
  RequestLog,
  SecurityConfig,
  SecurityUpdate,
  StatsSummary,
  StatsRealtime,
  TapConfigResponse,
  TapDiff,
  TapSession,
  TapSessionDetail,
  TapTurn,
  TaskLogResponse,
  TaskRunStatus,
  UpdateCheck,
  UpdatePackageMeta,
  UpdateStatus,
  UpstreamConfig,
  UpstreamEndpoint,
  UpstreamStats,
  UpstreamStatus,
  UsageBreakdown,
  UsageHourPoint,
  UsagePoint,
  UserItem,
  Versions,
  WatchdogConfigResponse,
  WatchdogEgress,
  WatchdogLlmConfig,
  WatchdogMailConfig,
  WatchdogMailTest,
  WatchdogQqBotsResult,
  WatchdogQqConfig,
  WatchdogQqTest,
  WatchdogRunResult,
  WatchdogSaveResult,
  WatchdogStatus,
  WatchdogVerdict,
  WeComConfig,
  StudioImageResult,
  StudioOptimizeResult,
  StudioVideoTask,
} from './types';

export const ME_CACHE_KEY = BASE_PATH ? `wb-me:${BASE_PATH}` : 'wb-me';

export const http = axios.create({
  // 子路径部署时接口也挂在前缀下（反向代理剥掉前缀再转发给本服务）。
  // 这里必须用 basePath，否则所有请求都会打到域名根路径的 /api 上。
  baseURL: BASE_PATH,
  withCredentials: true,
  timeout: 60000,
});

// FastAPI 校验失败时 detail 是数组，网关的 error 也可能是对象。
// 只向 UI 交付文案，避免把对象当成 React 子元素或将原始 input（可能是密码）拼进提示。
function errorMessage(value: unknown): string {
  if (typeof value === 'string') return value;
  const item = Array.isArray(value) ? value[0] : value;
  if (!item || typeof item !== 'object') return '';
  if ('msg' in item && typeof item.msg === 'string') return item.msg;
  if ('message' in item && typeof item.message === 'string') return item.message;
  return '';
}

/**
 * 统一抽取后端错误信息。
 *
 * 后端的报错是中文（服务端不做多语言，见 README 的多语言说明），这里过一遍
 * 短语表：命中已收录的后端文案就换成当前语言，没收录的原样展示——既不需要
 * 后端改造，也不会因为漏收录而显示成键名或空白。
 *
 * 403 **不做统一改写**。这个状态码在本项目里有四种互不相干的含义：角色不够
 * （`require_admin`）、接口只收会话不收 API Token（`require_session_admin`）、
 * 本机导入的开关没开、以及调用方不是面板所在的机器。后两种的原文是**可照做的
 * 操作说明**（去哪儿开开关、改用「导出配置」），一律改写成「权限不足」会把
 * 用户唯一能照着做的那句话抹掉。所以只要后端给了文案，就永远优先用它。
 *
 * 兜底只在后端**没给**文案时生效。那种情况下原本会露出 axios 自己的英文
 * message（"Request failed with status code 403"）——界面明明是多语言的，
 * 偏偏在这条路径上漏出英文，而且对用户没有任何指导意义。
 */
export function errText(e: unknown): string {
  const ax = e as AxiosError<string | {detail?: unknown; error?: unknown}>;
  const d = ax?.response?.data;
  const raw = typeof d === 'string' ? d : errorMessage(d?.detail) || errorMessage(d?.error);
  if (raw) return tp(raw);
  if (ax?.response?.status === 403) return t('error.forbidden');
  const fallback = errorMessage(ax?.message);
  return fallback ? tp(fallback) : tp('请求失败');
}

// 重新登录或在其他标签页切换用户后，之前发出的请求可能才返回 401。
// 这个编号只用于丢弃过时的跳转，不读取 Cookie，也不发起额外的会话校验。
let sessionRevision = 0;
const requestSessions = new WeakMap<AxiosRequestConfig, number>();
http.interceptors.request?.use((config) => {
  requestSessions.set(config, sessionRevision);
  return config;
}, undefined, {synchronous: true});

function panelSessionExpired(error: AxiosError): boolean {
  const response = error.response;
  if (response?.status !== 401) return false;
  const config = error.config ?? response.config;
  const sentAt = config && requestSessions.get(config);
  if (config?.signal?.aborted || (sentAt !== undefined && sentAt !== sessionRevision)) return false;
  // 业务接口也可能透传上游的 401。只有面板鉴权层的标记能让它触发登出。
  const headers = response.headers;
  const marker = typeof headers?.get === 'function' ? headers.get('X-WorkBuddy-Session')
    : headers?.['x-workbuddy-session'] ?? headers?.['X-WorkBuddy-Session'];
  if (marker === 'invalid') return true;
  // 旧服务没有标记，只有专用于校验登录态的 /me 可以兼容判断。
  const detail = (response.data as {detail?: unknown})?.detail;
  return config?.url === '/api/me' && typeof detail === 'string'
    && ['未登录', '登录状态已失效，请重新登录', '登录已超时（长时间未操作），请重新登录'].includes(detail);
}

http.interceptors.response.use(
  (r) => {
    if (['/api/me', '/api/login', '/api/logout', '/api/sessions/revoke'].includes(r.config.url ?? '')) {
      sessionRevision += 1;
    }
    return r;
  },
  (error: AxiosError) => {
    const expired = panelSessionExpired(error);
    if (!expired && error.response?.status === 401 && (error.config ?? error.response.config)?.url === '/api/me') {
      // AuthProvider 也会单独处理 /me 的 401。网关挑战或旧会话的迟到响应
      // 只能算校验未完成，交给它现有的网络失败处理，保留已确认的身份。
      return Promise.reject(new Error(tp('请求失败'), {cause: error}));
    }
    if (typeof window !== 'undefined' && expired) {
      sessionRevision += 1;
      // 会话失效：清掉缓存的登录态，避免仍显示管理员入口。
      // `hadSession` 决定要不要说「会话已过期」：首次访问本来就没有会话，
      // 那是「请登录」而不是「过期了」（用户会以为面板坏了）。
      let hadSession = false;
      try {
        hadSession = !!window.sessionStorage.getItem(ME_CACHE_KEY);
        window.sessionStorage.removeItem(ME_CACHE_KEY);
      } catch {
        // 禁用存储时仍要处理 401，并将原始错误交还登录页或公开页。
      }
      const path = window.location.pathname;
      // **公开页不跳登录页**：红包抽奖页就是给没账号的人看的（同事朋友收到链接
      // 直接打开），而它自己也会加载 /api/me（根 layout 的 AuthProvider 一挂载
      // 就校验一次会话）—— 未登录必然 401，于是被这个拦截器立刻踢去登录页，
      // 用户根本没机会点「开启」。那正是「不注册也能领」的反面。
      // 这不改变服务端的鉴权（那些端点本来就是公开的），只是别在前端自己拦自己。
      // 将来再加公开页，往这个清单里加一条即可。
      // 路径必须带 basePath：basePath 只自动作用于 next/router 的跳转，裸的
      // window.location.href 会跳到域名根（通常 404）—— 登录页与公开页都一样。
      const loginPath = `${BASE_PATH}/login`;
      const publicPaths = [loginPath, `${BASE_PATH}/claim`];
      // 根路径只是「跳到 /dashboard」的中转页，不在这里拦（否则首次访问者
      // 会先被重定向到登录页并显示「会话已过期」）。
      const isRoot = path === BASE_PATH || path === `${BASE_PATH}/`;
      if (!isRoot && !publicPaths.some((p) => path.startsWith(p))) {
        // 带上 `?expired=1`：登录页据此显示「会话已过期，请重新登录」，而不是毫无
        // 解释地把人丢回登录页 —— 实测用户会以为自己点了退出、或面板坏了（明明刚才
        // 还在用）。服务端鉴权不受影响，这只是给跳转补一个原因。
        window.location.href = `${loginPath}${hadSession ? '?expired=1' : ''}`;
      }
    }
    return Promise.reject(error);
  },
);

const get = async <T>(url: string, params?: Record<string, unknown>): Promise<T> =>
  (await http.get<T>(url, {params})).data;
const post = async <T>(url: string, body?: unknown, config?: AxiosRequestConfig): Promise<T> =>
  (await http.post<T>(url, body, config)).data;
const patch = async <T>(url: string, body?: unknown): Promise<T> =>
  (await http.patch<T>(url, body)).data;
const put = async <T>(url: string, body?: unknown): Promise<T> =>
  (await http.put<T>(url, body)).data;
const del = async <T>(url: string): Promise<T> => (await http.delete<T>(url)).data;

/* ── 鉴权 ───────────────────────────────────────────── */
export const authApi = {
  // 跨标签页切换或从页面快照恢复后，上一会话的响应不能再主导跳转。
  sessionChanged: () => { sessionRevision += 1; },
  me: async (signal?: AbortSignal) => (await http.get<Me>('/api/me', {signal, timeout: 12000})).data,
  login: async (username: string, password: string) => {
    const result = await post<{ok: boolean; username: string; role: string}>('/api/login', {username, password});
    if (result?.ok !== true) throw new Error(t('login.verifyFailed'));
    return result;
  },
  logout: async () => {
    const result = await post<{ok: boolean}>('/api/logout');
    if (result?.ok !== true) throw new Error(t('login.unconfirmedLogout'));
    return result;
  },
  /** 吊销当前用户的**全部**会话（含本机）——服务端递增会话版本，所有 cookie 立即失效。 */
  revokeSessions: async () => {
    const result = await post<{ok: boolean; relogin_required: boolean}>('/api/sessions/revoke');
    if (result?.ok !== true || result.relogin_required !== true) {
      throw new Error(t('login.unconfirmedRevoke'));
    }
    return result;
  },
};

/* ── 账号 ───────────────────────────────────────────── */
/**
 * 账号接口的分组参数（`?upstream_id=`）。默认分组（null / undefined）= 不带
 * 参数，与升级前的请求逐字一致——「默认分组的定义」只有后端一份（upstreamsvc）。
 */
const groupQs = (upstreamId?: number | null): string =>
  upstreamId == null ? '' : `?upstream_id=${encodeURIComponent(String(upstreamId))}`;

export interface AccountRiskEvent {
  id: string; uid: string; nickname: string; note?: string; group: string; realm: string;
  operation: string; http_status: number; ts: number; historical: boolean;
  acknowledged: boolean; paused: boolean | null; action_error: string;
  pause_until: number; needs_review: boolean; failures: number;
  detail?: string; detail_cn?: string;
  /** `info` = 一键执行等低频任务 5xx，仪表盘默认不展示；账号页仍保留。 */
  severity?: 'critical' | 'warning' | 'info';
}

export const accountRiskApi = {
  list: (realm: string, upstreamId: number | null = null, allGroups = false, includeAcknowledged = false,
         activeOnly = false) =>
    get<{items: AccountRiskEvent[]; failed_groups: string[]; total: number}>('/api/account-risk',
      {realm, upstream_id: upstreamId ?? undefined, all_groups: allGroups,
       include_acknowledged: includeAcknowledged, active_only: activeOnly}),
  resume: (id: string) => post<{ok: boolean}>(`/api/account-risk/${encodeURIComponent(id)}/resume`),
  acknowledge: (id: string) => post<{ok: boolean}>(`/api/account-risk/${encodeURIComponent(id)}/acknowledge`),
};

/**
 * `POST /api/auth/start` 的响应。
 *
 * `target` 只有**重登**（请求里带了 `uid`）时才有：后端据此回显「这次到底在给
 * 哪个账号换凭证」，界面拿它显示标题与版本，并在扫错号时继续显示目标是谁。
 */
export interface AuthStartResult {
  state: string;
  authUrl: string;
  realm: Realm;
  target?: {
    uid: string;
    nickname: string;
    realm: Realm;
    file: string;
    /** 面板里被「临时停用」：重登只刷凭证，不会自动启用它 */
    panel_disabled: boolean;
  };
}

/** 面板本地记录的单号流水。日期和明细时间都以面板服务器为准。 */
export interface AccountCreditFlow {
  day: string;
  today: string;
  income: number;
  expense: number;
  net: number;
  missing_credit: number;
  ambiguous: boolean;
  total: number;
  page: number;
  page_size: number;
  items: {
    ts: number;
    time: string;
    kind: 'income' | 'expense';
    credits: number | null;
    model: string | null;
  }[];
}

export type OfficialUsagePeriod = 'today' | '7d' | 'month';

/** 仅含官方用量汇总。day 是服务器截止日，未取全时 credits 是 sampled 条记录的小计。 */
export interface OfficialUsage {
  ok: boolean;
  code: number;
  day: string;
  period?: OfficialUsagePeriod;
  start_day?: string;
  total: number | null;
  sampled: number;
  credits: number | null;
  complete: boolean;
  cached: boolean;
}

export interface CheckinStatus {
  ok: boolean;
  code: number;
  message: string;
  active: boolean | null;
  today_checked_in: boolean | null;
}

export const accountApi = {
  proxies: () => get<{routes: string[]; default: string; regions?: Record<string, string>}>('/api/proxies?regions=true'),
  /** 上游「账号管理接口」（admin.enabled）开关状态；供解禁队列判断能否真的解封。
   *  非默认分组返回 null（面板读不到那套实例的 config.json）。 */
  adminApiStatus: (upstreamId?: number | null) =>
    get<{enabled: boolean | null}>('/api/accounts/admin-api-status' + groupQs(upstreamId)),
  setProxy: (filename: string, proxy: string, upstreamId?: number | null) =>
    put<{ok: boolean; proxy: string; reload_triggered: boolean}>(
      `/api/accounts/${encodeURIComponent(filename)}/proxy` + groupQs(upstreamId), {proxy}),
  /**
   * 设置 / 清除账号手写权重（issue #187）。`weight = 0` 表示恢复默认（1.0）。
   *
   * 写的是上游 auth 文件顶层 `weight`（不是本端库）：选号发生在上游，它必须能读到。
   * 后端会顺带请求重载上游 —— 权重和线路一样是**加载时**解析进内存的。
   */
  setWeight: (filename: string, weight: number, upstreamId?: number | null) =>
    put<{ok: boolean; weight: number; reload_triggered: boolean}>(
      `/api/accounts/${encodeURIComponent(filename)}/weight` + groupQs(upstreamId), {weight}),
  setPriority: (filename: string, priority: number, upstreamId?: number | null) =>
    put<{ok: boolean; file: string; priority: number; reload_triggered: boolean}>(
      `/api/accounts/${encodeURIComponent(filename)}/priority` + groupQs(upstreamId), {priority}),
  savePriorities: (
    items: {file: string; priority: number}[],
    upstreamId?: number | null,
  ) => put<{
    ok: boolean; saved: number; reload_triggered: boolean;
    results: {ok: boolean; file: string; uid?: string; priority?: number; error?: string}[];
  }>('/api/accounts/priorities', {items, upstream_id: upstreamId ?? undefined}),
  routingConfig: () => get<import('./types').AccountRoutingConfig>('/api/accounts/routing'),
  saveRoutingConfig: (body: Partial<import('./types').AccountRoutingConfig>) =>
    put<import('./types').AccountRoutingConfig>('/api/accounts/routing', body),
  setCreditReserve: (file: string, points: number, upstreamId?: number | null, expectedUid?: string) =>
    put<{ok: boolean; file: string; credit_reserve: number; changed?: boolean; reload_triggered?: boolean}>(
      `/api/accounts/${encodeURIComponent(file)}/credit-reserve` + groupQs(upstreamId),
      {credit_reserve: points, expected_uid: expectedUid}),
  /**
   * 设置 / 清除账号级「不参与定时任务」（issue #437）。
   *
   * 写的是上游 auth 文件顶层 `skip_tasks`（不是本端库）：任务挑选发生在上游，
   * 它必须能读到。`true` 只是让定时任务跳过该账号，**转发不受影响**——
   * 与「临时停用」把账号摘出池子是两回事。
   *
   * 走 POST body 而不是 query：`enabled` 是布尔值，放 query 容易出现字符串
   * "false" 被当成真值的静默错绑（见 server/tests/test_request_binding.py）。
   */
  setSkipTasks: (file: string, enabled: boolean, upstreamId?: number | null) =>
    post<{ok: boolean; file: string; uid: string; skip_tasks: boolean;
          changed: boolean; reload_triggered: boolean}>(
      '/api/accounts/skip-tasks', {file, enabled, upstream_id: upstreamId ?? undefined}),
  /**
   * 某分组的账号列表。upstreamId 省略 / null = 默认分组。
   *
   * 「分组」= 一套上游实例（账号池）：账号文件读该分组的目录、运行状态问该
   * 分组的上游。两者必须成对——只换其中一个会把别的组的账号标错状态。
   */
  list: (upstreamId?: number | null) =>
    get<AccountsResponse>('/api/accounts',
                          upstreamId == null ? undefined : {upstream_id: upstreamId}),
  /**
   * 本分组的自定义顺序（拖拽排序）。
   *
   * 顺序存在服务端而不是浏览器里：它是这份部署的**共享视图**，换设备 / 换浏览器
   * 打开要看到同一份顺序。它只是展示顺序，不影响上游选号或任何一次调用的结果。
   */
  order: (upstreamId?: number | null) =>
    get<{order: string[]}>('/api/accounts/order' + groupQs(upstreamId)),
  saveOrder: (order: string[], upstreamId?: number | null) =>
    put<{order: string[]}>('/api/accounts/order' + groupQs(upstreamId), {order}),
  exportZip: async (upstreamId?: number | null) => {
    const response = await http.get<Blob>('/api/accounts/export' + groupQs(upstreamId), {
      responseType: 'blob',
    });
    return response.data;
  },
  upload: (files: File[], upstreamId?: number | null, overwrite = false) => {
    const body = new FormData();
    files.forEach((file) => body.append('files', file, file.name));
    const group = groupQs(upstreamId);
    const separator = group ? '&' : '?';
    return http.post<{
      ok: boolean;
      uploaded: Array<{file: string; uid: string; updated: boolean}>;
      added: Array<{file: string; uid: string; updated: boolean}>;
      overwritten: Array<{file: string; uid: string; updated: boolean}>;
      rejected: Array<{file: string; uid?: string; message: string}>;
      failed: Array<{file: string; message: string}>;
    }>('/api/accounts/upload' + group + separator + `overwrite=${overwrite ? 'true' : 'false'}`, body)
      .then((r) => r.data);
  },
  /**
   * 发起扫码登录；realm 决定国内版 / 国际版端点。
   *
   * region 也一并带上：服务端会替我们盯着这张码（前端被节流也不影响），
   * 而地区登记必须在落盘**前**完成 —— 后台那条路径拿不到 region 就会漏掉它
   * （国际版新号聊天报 14017）。用户在弹窗里改地区会重新发码，所以这里带的
   * 总是当前这张码对应的地区。
   */
  /**
   * 发起扫码登录。
   *
   * `uid` 非空 = **重登这个账号**（见后端 `auth_start` 的说明）：版本会跟随该
   * 账号、扫到的账号必须就是它、落盘就地写它已有的那份文件。不传 = 添加新账号。
   */
  start: (realm: Realm = 'cn', upstreamId?: number | null, region?: string,
          proxy?: string, uid?: string) =>
    post<AuthStartResult>(
      '/api/auth/start' + groupQs(upstreamId), {realm, region, proxy, uid}),
  /** 轮询扫码结果。region 仅国际版需要（新号必须先做地区注册） */
  poll: (state: string, realm?: Realm, region?: string, upstreamId?: number | null) =>
    get<{
      status: 'waiting' | 'success' | 'expired' | 'invalid' | 'realm_mismatch'
        | 'account_mismatch';
      uid?: string;
      nickname?: string;
      updated?: boolean;
      realm?: Realm;
      region_note?: string;
      expected?: Realm;
      got?: Realm;
      /** account_mismatch：要重登的是谁、扫到的又是谁 */
      expected_uid?: string;
      expected_name?: string;
      /**
       * 重登成功后**当场**解除上游系统禁用的结果。没有这个字段 = 不是重登。
       * `ok=false` 时 `message` 就是要给用户看的原因（管理接口没开 / api_key
       * 不对 / 账号被封禁）；`pending=true` = 还在后台尝试。
       */
      revive?: {
        attempted: boolean;
        ok: boolean;
        still_disabled?: boolean | null;
        pending?: boolean;
        message?: string;
      };
    }>('/api/auth/poll', {state, realm, region, upstream_id: upstreamId ?? undefined}),
  remove: (file: string, upstreamId?: number | null) =>
    del<{success: boolean}>(`/api/accounts/${encodeURIComponent(file)}${groupQs(upstreamId)}`),
  /**
   * 把账号**移动**到另一个分组（账号页「移动到分组…」）。
   *
   * 后端移动的是账号文件本身（凭证不改一个字节）；`toUpstreamId = 0` 表示
   * 移回默认分组（见 routers/accounts.py 的 move 端点）。upstreamId = 源分组。
   */
  move: (file: string, toUpstreamId: number, upstreamId?: number | null) =>
    post<{ok: boolean; file: string; uid: string;
          from: {id: number | null; name: string};
          to: {id: number | null; name: string}}>(
      `/api/accounts/${encodeURIComponent(file)}/move${groupQs(upstreamId)}`,
      {to_upstream_id: toUpstreamId}),
  /** 上游状态位和改名停用对自动任务的影响不同，以服务端的实际操作为准。 */
  setDisabled: (file: string, disabled: boolean, upstreamId?: number | null) =>
    post<{ok: boolean; file: string; disabled: boolean; changed: boolean; via?: 'manual_disabled' | 'rename';
          reload_triggered: boolean; message: string}>(
      `/api/accounts/${encodeURIComponent(file)}/disabled${groupQs(upstreamId)}`, {disabled}),
  /**
   * 批量临时停用 / 启用账号（issue #553）。
   *
   * 逐账号复用单账号路径（优先上游状态位，不行回退改名）；单个失败不中断整批，
   * 结果逐条返回。改名回退所需的上游重载由后端在整批结束后统一触发一次。
   */
  batchSetDisabled: (files: string[], disabled: boolean, upstreamId?: number | null,
                     reason?: string) =>
    post<{
      ok: boolean;
      total: number;
      succeeded: number;
      failed: number;
      disabled: boolean;
      results: {
        ok: boolean;
        file: string;
        changed?: boolean;
        disabled?: boolean;
        via?: string;
        bit_code?: string;
        reload_triggered?: boolean;
        message?: string;
      }[];
      reload_triggered: boolean;
    }>('/api/accounts/batch-disabled', {
      files, disabled, reason, upstream_id: upstreamId ?? undefined,
    }),
  /** 批量删除账号（issue #553）：不可逆，删除凭证文件；单条失败不中断整批。 */
  batchRemove: (files: string[], upstreamId?: number | null) =>
    post<{
      ok: boolean;
      total: number;
      succeeded: number;
      failed: number;
      results: {ok: boolean; file: string; uid?: string; message?: string}[];
      reload_triggered: boolean;
    }>('/api/accounts/batch-delete', {files, upstream_id: upstreamId ?? undefined}),
  creditFlow: async (
    file: string, upstreamId: number | null, revision: string,
    day: string | undefined, page: number, signal: AbortSignal,
  ) => {
    const params = new URLSearchParams(groupQs(upstreamId));
    params.set('account_revision', revision);
    if (day) params.set('day', day);
    params.set('page', String(page));
    return (await http.get<AccountCreditFlow>(
      `/api/accounts/${encodeURIComponent(file)}/credit-flow?${params}`, {signal},
    )).data;
  },
  officialUsage: async (
    file: string, upstreamId: number | null, signal: AbortSignal, period: OfficialUsagePeriod = 'today', revision?: string,
  ) => {
    const params = new URLSearchParams(groupQs(upstreamId));
    if (period !== 'today') params.set('period', period);
    if (revision) params.set('account_revision', revision);
    const qs = params.toString();
    return (await http.get<OfficialUsage>(
      `/api/accounts/${encodeURIComponent(file)}/official-usage${qs ? '?' + qs : ''}`, {signal},
    )).data;
  },
  /** 管理员按需查询。关闭浮层、切换账号或分组时取消旧请求。 */
  checkinStatus: async (file: string, upstreamId?: number | null, signal?: AbortSignal) =>
    (await http.get<CheckinStatus>(
      `/api/accounts/${encodeURIComponent(file)}/checkin-status${groupQs(upstreamId)}`, {signal},
    )).data,
  checkin: (file: string, upstreamId?: number | null) =>
    post<{
      ok: boolean;
      code: number;
      skipped?: boolean;
      inactive?: boolean;
      /** 签到活动未确认，未提交签到。 */
      unconfirmed?: boolean;
      message: string;
      /** 今天已经签过：后端没打上游请求，直接就地返回。提示语要与「刚签上」分开 */
      already?: boolean;
      credits?: number | null;
    }>(`/api/accounts/${encodeURIComponent(file)}/checkin${groupQs(upstreamId)}`),
  /** 单个账号的实时积分（直接向腾讯查询） */
  credits: (file: string, upstreamId?: number | null) =>
    get<{
      ok: boolean;
      credits: number | null;
      message: string;
      cached: boolean;
      cache_age: number | null;
      expiries?: CreditExpiry[];
    }>(`/api/accounts/${encodeURIComponent(file)}/credits`,
       upstreamId == null ? undefined : {upstream_id: upstreamId}),
  /** 并发刷新所有账号的实时积分 */
  /** 查询全部账号积分；force=false 时 60 秒内命中服务端缓存 */
  refreshCredits: (force = true, upstreamId?: number | null, file?: string) =>
    post<{
      total: number;
      succeeded: number;
      credits: Record<string, number | null>;
      meta: Record<string, CreditsMeta>;
      failed: string[];
    }>('/api/accounts/refresh-credits?force=' + (force ? 'true' : 'false')
       + (upstreamId == null ? '' : `&upstream_id=${encodeURIComponent(String(upstreamId))}`)
       // 单账号刷新（issue #432）：给了文件名就只刷这一个号
       + (file ? `&file=${encodeURIComponent(file)}` : '')),
  checkinAll: (upstreamId?: number | null) =>
    post<{
      /**
       * 只统计本次真正发起签到的账号。未确认活动、已经签到和其他跳过项单列。
       */
      total: number;
      succeeded: number;
      /** 今天已签到、本次被跳过的账号数（没打上游请求） */
      already: number;
      /** 不适用/不支持签到的账号数（如企业账号）。它既不算成功也不算失败 */
      skipped: number;
      /** 已设置「不参与定时任务」而跳过的账号数（issue #437，单列） */
      skip_tasks: number;
      /** 已禁用、登录态失效或令牌过期而跳过（不发请求）的账号数 */
      inactive: number;
      /** 预查未确认的账号数，未提交签到，不计入 total。 */
      unconfirmed?: number;
      results: {
        nickname: string; ok: boolean; message: string;
        code?: number; skipped?: boolean; inactive?: boolean; already?: boolean; unconfirmed?: boolean;
      }[];
    }>('/api/accounts/checkin-all' + groupQs(upstreamId), undefined,
       // 批量已改为逐号随机错峰（默认 5–15 秒/号），几十上百个号会超过全局 60 秒。
       {timeout: 30 * 60 * 1000}),
  /** 签到记录（分页）。days 用于时间范围筛选 */
  checkinLogs: (limit = 20, offset = 0, uid?: string, days?: number, realm?: Realm) =>
    get<CheckinLogPage>('/api/checkin-logs', {limit, offset, uid, days, realm}),
  clearCheckinLogs: () => post<{ok: boolean}>('/api/checkin-logs/clear'),
  /** 自动任务记录（分页）。kind / days 为筛选条件 */
  taskLogs: (limit = 20, offset = 0, kind?: string, uid?: string, days?: number, realm?: Realm) =>
    get<TaskLogResponse>('/api/task-logs', {limit, offset, kind, uid, days, realm}),
  collectTaskLogs: () => post<{ok: boolean; parsed: number; added: number}>('/api/task-logs/collect'),
  clearTaskLogs: () => post<{ok: boolean}>('/api/task-logs/clear'),
  upstreamLogs: (limit = 200) =>
    get<{available: boolean; lines: string[]; total: number}>('/api/upstream/logs', {limit}),
  test: (file: string, upstreamId?: number | null) =>
    post<{ok: boolean; message: string; status?: 'credit_reserve'}>(
      `/api/accounts/${encodeURIComponent(file)}/test${groupQs(upstreamId)}`),
  refresh: (file: string, upstreamId?: number | null) =>
    post<{ok: boolean; message: string}>(
      `/api/accounts/${encodeURIComponent(file)}/refresh${groupQs(upstreamId)}`),
  /**
   * 把该账号切换到 WorkBuddy 桌面端登录态。
   * 这是高危操作：会顶掉桌面端当前登录的账号（需要会话管理员）。
   * product 省略时按账号的 realm/domain 自动推断 cn / global。
   */
  switchDesktop: (file: string, upstreamId?: number | null,
                  product?: 'cn' | 'global') =>
    post<{ok: boolean; message: string; uid: string; product: string;
          auth_file: string; reload_triggered: boolean}>(
      `/api/accounts/${encodeURIComponent(file)}/switch-desktop${groupQs(upstreamId)}`,
      product ? {product} : {}),
  /** 桌面端登录态状态：是否挂载/可写、当前登录 uid、是否可切回。 */
  desktopStatus: () =>
    get<{ok: boolean; mounted: boolean; writable: boolean; auth_dir: string;
         configured?: boolean; deployment?: 'docker' | 'native' | 'windows';
         hint: string; products: Record<'cn' | 'global', {
           mounted?: boolean; writable?: boolean; invalid?: boolean;
           current_uid: string; current_nickname: string;
           can_restore: boolean; restore_uid: string; restore_nickname: string;
         }>}>('/api/desktop-status'),
  /** 把桌面端切回切换前的原账号。 */
  restoreDesktop: (file: string, product: 'cn' | 'global',
                   upstreamId?: number | null, currentUid?: string) =>
    post<{ok: boolean; message: string; uid: string; product: string;
          reload_triggered: boolean}>(
      `/api/accounts/${encodeURIComponent(file)}/switch-desktop/restore${groupQs(upstreamId)}`,
      {product, current_uid: currentUid}),
  /** 账号 × 模型主动探测（issue #270）：files 为账号文件名，models 为模型 id。 */
  probeModels: (files: string[], models: string[], upstreamId?: number | null) =>
    post<ProbeModelsResponse>(`/api/accounts/probe-models${groupQs(upstreamId)}`,
                              {accounts: files, models}),
  /** 一键刷新所有账号的 accessToken（真实续期，末尾只重载一次上游） */
  refreshAllTokens: (upstreamId?: number | null) =>
    post<{
      total: number;
      succeeded: number;
      failed: string[];
      results: {file: string; nickname: string; uid: string; ok: boolean; message: string}[];
      reload_required?: boolean;
      reload_triggered: boolean;
    }>(`/api/accounts/refresh-tokens${groupQs(upstreamId)}`),
  /** 令牌刷新计划（计划任务：每 N 天自动全量刷新一次） */
  refreshPlan: () => get<RefreshPlan>('/api/accounts/refresh-plan'),
  saveRefreshPlan: (enabled: boolean, intervalDays: number, hour: number) =>
    put<RefreshPlan>('/api/accounts/refresh-plan',
                     {enabled, interval_days: intervalDays, hour}),
  /** 立即执行一次计划（全量刷新；串行，不重载上游） */
  runRefreshPlan: () => post<{
    checked: number; renewed: number; failed: number; skipped: number;
    last_run: number; next_run: number | null;
  }>('/api/accounts/refresh-plan/run'),
  /** 额度排队。手动执行和恢复均提交后台处理，完成情况看下次状态。 */
  creditQueue: () => get<CreditQueueStatus>('/api/accounts/credit-queue'),
  saveCreditQueue: (plan: CreditQueuePlan) =>
    put<CreditQueueStatus>('/api/accounts/credit-queue', plan),
  runCreditQueue: () => post<CreditQueueStatus>('/api/accounts/credit-queue/run'),
  restoreCreditQueue: () => post<CreditQueueStatus>('/api/accounts/credit-queue/restore'),
  /** 每日任务计划（签到 / 领奖 / 做任务，到点自动跑） */
  dailyPlan: () => get<DailyPlan>('/api/accounts/daily-plan'),
  saveDailyPlan: (plan: DailyPlan) =>
    put<DailyPlan>('/api/accounts/daily-plan', plan),
  /** 上游与面板两套调度的重叠状态（issue #375） */
  taskScheduler: () => get<TaskSchedulerStatus>('/api/accounts/task-scheduler'),
  /** 只保留一套调度；panel 会写上游 config 并触发重载 */
  keepTaskScheduler: (keep: 'upstream' | 'panel') =>
    put<TaskSchedulerApply>('/api/accounts/task-scheduler', {keep}),
  /** 立即执行一次某个每日任务（不等定时） */
  runDailyTask: async (...args: [task: Exclude<DailyTask, 'full'>] | [task: 'full', confirm: true]) => {
    const [task, confirm] = args;
    if (task === 'full' && confirm !== true) throw new Error(t('accounts.dailyFullWarn'));
    return post<{ok: boolean; message: string; task: string; plan: DailyPlan}>(
      '/api/accounts/daily-plan/run', task === 'full' ? {task, confirm} : {task});
  },
  /** 强制清除账号级冷却、熔断/降权与模型级限流（会重启一次上游）。 */
  clearCooling: (file: string, upstreamId?: number | null) =>
    post<{ok: boolean; message: string; uid?: string; backup?: string}>(
      `/api/accounts/${encodeURIComponent(file)}/clear-cooling${groupQs(upstreamId)}`,
    ),
  /** 强制设定账号级冷却（会重启一次上游）。 */
  forceCooling: (
    file: string,
    body: {duration_seconds?: number; until?: string; permanent?: boolean; reason?: string},
    upstreamId?: number | null,
  ) =>
    post<{ok: boolean; message: string; uid?: string; until?: string; backup?: string}>(
      `/api/accounts/${encodeURIComponent(file)}/force-cooling${groupQs(upstreamId)}`,
      body,
    ),
  /**
   * 给账号写备注（issue #67）。传空串 = 清除备注。
   * 存的是本端库、按 uid 关联——临时停用（改文件名）不会丢。
   */
  setNote: (file: string, note: string, upstreamId?: number | null) =>
    put<{ok: boolean; uid: string; note: string}>(
      `/api/accounts/${encodeURIComponent(file)}/note${groupQs(upstreamId)}`,
      {note},
    ),
  restart: (upstreamId?: number | null) =>
    post<{ok: boolean; message: string}>('/api/restart' + groupQs(upstreamId)),

  /* ── 成长任务一键执行（issue #19）─────────────────────
   * 调用上游自带的 scripts/task_runner.py。full（点亮）会伪造活跃上报，
   * 因此单独要求 confirm，与幂等的 claim 区分开。 */
  taskRunStatus: () => get<TaskRunStatus>('/api/task-run'),
  /** upstreamId 选分组（issue #274）：null/省略 = 默认分组的账号目录。 */
  taskRunStart: (mode: 'preview' | 'claim' | 'full', target = 'ALL', confirm = false,
                 upstreamId: number | null = null) =>
    post<{ok: boolean; message: string}>('/api/task-run',
      {mode, target, confirm, upstream_id: upstreamId}),
  taskRunStop: () => post<{ok: boolean; message: string}>('/api/task-run/stop'),

  /* ── 定时领奖配置：**后端有、前端有意不做 UI** ───────────────
   * 这两个封装是**故意留着但没人调**的，不要当成「漏接线的死代码」删掉，
   * 也不要顺手补一个入口——这是一次明确的决策，不是疏忽：
   *
   *   1. 定时领奖本身只跑幂等认领（不伪造行为），但它是**无人值守**的写操作：
   *      用户设完就忘了，出了问题（上游限流、账号失效）没有任何人在场看到。
   *   2. 设置页的「定时任务」区块走的是**上游配置**（`SCHEDULE_FIELDS`），
   *      而这里走的是**管理端自己的调度器**——两套独立机制。界面只暴露前者时，
   *      这层困惑不会被放大；**一旦补了入口，用户会看到两个都叫「定时」的东西**。
   *      所以补入口之前必须先决定这两套是合并还是分层展示。
   *
   * 也就是说：入口的问题不是「没做」，是「还差一个前置决策」。详见
   * `server/services/taskrun.py` 的 `get_schedule()` 与 UI-UX-ROADMAP 的 P1-8 / P1-9。 */
  taskClaimSchedule: () => get<{enabled: boolean; hours: number[]}>('/api/task-claim-schedule'),
  saveTaskClaimSchedule: (enabled: boolean, hours: number[]) =>
    put<{enabled: boolean; hours: number[]}>('/api/task-claim-schedule', {enabled, hours}),
};

/* ── 上游状态 ───────────────────────────────────────── */
export const upstreamApi = {
  /** 上游运行状态。upstreamId 非空时查**该分组**的实例（多账号池）。 */
  status: (upstreamId?: number | null) =>
    get<UpstreamStatus>('/api/upstream/status',
                        upstreamId == null ? undefined : {upstream_id: upstreamId}),
  /** 上游模型简表；realm 非空时只返回该版本的条目 */
  models: (realm?: Realm) => get<ModelListResponse>('/api/models', {realm}),
};

/* ── 模型中心 ───────────────────────────────────────── */
export const modelApi = {
  /** 指定版本的模型目录；force=true 绕过 5 分钟缓存 */
  catalog: (realm: Realm = 'cn', force = false) =>
    get<ModelCatalog>('/api/model-catalog', {realm, force}),
};

/* ── 聊天测试台 ─────────────────────────────────────── */
export const playgroundApi = {
  /** 指定版本的可选模型 + 各自支持的推理档位（与模型中心同源） */
  models: (realm: Realm = 'cn') =>
    get<PlaygroundModels>('/api/playground/models', {realm}),
};

/* ── 生图台 / 生视频台 ─────────────────────────────── */
//
// 这两个台用的是**管理员登录态**通道（`/api/studio/*`），不需要 API Key —— 与
// 聊天测试台同一形态。调用会真实消耗积分，因此全部端点都是管理员专属。
//
// 超时单独放大：默认 60 秒是给普通管理接口的，而一次生图实测要几十秒到一分多钟，
// 走默认超时会「图还没出来就报网络错误」。
const STUDIO_TIMEOUT = 300000;

export const studioApi = {
  /** 用聊天模型把原始描述改写成更出片的提示词（可选的一步） */
  optimizePrompt: async (body: {
    prompt: string;
    kind: 'image' | 'video';
    model: string;
    realm: Realm;
  }) =>
    (await http.post<StudioOptimizeResult>('/api/studio/optimize-prompt', body,
      {timeout: STUDIO_TIMEOUT})).data,
  /** 文生图：同步返回 */
  generateImage: async (body: Record<string, unknown>) =>
    (await http.post<StudioImageResult>('/api/studio/images', body,
      {timeout: STUDIO_TIMEOUT})).data,
  /** 图生图：同步返回（`image` 传 data URL） */
  editImage: async (body: Record<string, unknown>) =>
    (await http.post<StudioImageResult>('/api/studio/images/edits', body,
      {timeout: STUDIO_TIMEOUT})).data,
  /** 提交视频任务：立刻拿 task_id，由界面轮询进度 */
  submitVideo: async (body: Record<string, unknown>) =>
    (await http.post<StudioVideoTask>('/api/studio/videos', body,
      {timeout: STUDIO_TIMEOUT})).data,
  /** 查询视频任务进度 */
  videoTask: async (taskId: string, signal?: AbortSignal) =>
    (await http.get<StudioVideoTask>(`/api/studio/videos/${encodeURIComponent(taskId)}`, {signal})).data,
  /**
   * 由面板转发成品字节的地址。生视频台**不再用它**：播放与下载走任务回执里的签名
   * 直链，由浏览器直连成品所在的存储；这里保留给确实需要经过面板的场景。
   */
  videoContentUrl: (taskId: string) =>
    `${BASE_PATH}/api/studio/videos/${encodeURIComponent(taskId)}/content`,
};

/* ── API 密钥 ───────────────────────────────────────── */
/* ── 多上游（账号池分组，见 server/upstreamsvc.py）────
 * 密钥绑定上游后，它的请求只走那个上游的账号池；未绑定 = 默认上游。
 * 写接口是**会话管理员**专属（带着上游 api_key，属配置级凭据）。
 *
 * 注意 `UpstreamWrite` 与 `UpstreamEndpoint` 是**两套形状**：`api_key` 只在请求里
 * 出现（响应只回脱敏值与 has_key，见 routers/upstreams.py 的 _serialize）。 */
export type UpstreamWrite = {
  name: string;
  base_url: string;
  api_key?: string;
  note?: string;
  enabled?: boolean;
  /**
   * 该分组的本地账号目录（绝对路径）。账号页的「分组」视图按它列账号 /
   * 添号 / 移动账号；空串 = 该分组只用于密钥转发。
   */
  auth_dir?: string;
  local_single_account?: boolean;
  local_expiring_first?: boolean;
  /** 该分组上游实例的容器名（可选）：「重启该分组」按它 docker restart。 */
  container?: string;
};

export const upstreamsApi = {
  list: () => get<{items: UpstreamEndpoint[]}>('/api/upstreams'),
  create: (body: UpstreamWrite) => post<UpstreamEndpoint>('/api/upstreams', body),
  update: (id: number, body: Partial<UpstreamWrite>) =>
    patch<UpstreamEndpoint>(`/api/upstreams/${id}`, body),
  remove: (id: number) => del<{ok: boolean}>(`/api/upstreams/${id}`),
  /** 探测该上游是否可达（走它的 /healthz）；失败原因原样返回给界面。 */
  probe: (id: number) => post<{ok: boolean; message: string}>(`/api/upstreams/${id}/probe`),
};

export const keyApi = {
  list: () => get<ApiKey[]>('/api/keys'),
  create: (body: Partial<ApiKey>) => post<ApiKey>('/api/keys', body),
  update: (id: number, body: Partial<ApiKey>) => patch<ApiKey>(`/api/keys/${id}`, body),
  remove: (id: number) => del<{ok: boolean}>(`/api/keys/${id}`),
  resetUsage: (id: number) => post<{ok: boolean}>(`/api/keys/${id}/reset-usage`),
  /**
   * 取回一把已创建密钥的明文（「再复制一次」）。
   *
   * 面板现在把明文也存了一份（只为这一下；网关校验仍走哈希）。这条接口要求
   * **会话管理员**，且每次调用都写一条审计日志——列表只回前缀，只能在这里拿。
   * 存量密钥（保存明文之前的版本）回 409，界面据此提示「需要重新建一把」。
   */
  reveal: (id: number) => post<{id: number; name: string; prefix: string; key: string}>(
    `/api/keys/${id}/reveal`),
  /**
   * 检查模型白名单里哪些名字匹配不到已知模型（issue #46）。
   *
   * 判据在后端（与调用侧同一份），前端只负责显示——不然就是第二份事实来源。
   * `checked: false` 表示拿不到模型清单（缓存未就绪），此时**不能**把空
   * `unknown` 当成「全部正确」展示。
   */
  checkModels: (models: string[], realm: string) =>
    post<{checked: boolean; unknown: string[]; reason?: string}>(
      '/api/keys/check-models', {models, realm}),
  /**
   * 用新建弹窗里的密钥导出配置。明文只放在 POST 正文，不自动调用 reveal。
   * OpenCode 和 Claude Code 仅返回 JSON，cc-switch / ZCode 另有本机导入操作。
   * 服务端 ExportIn / ImportIn 按 snake_case 取值，未识别的字段会被忽略。
   */
  exportConfig: ({baseUrl, providerName, defaultModel, ...body}: {
    client: KeyExportResult['client'];
    realm?: 'cn' | 'global';
    token: string;
    app?: 'claude' | 'codex';
    baseUrl?: string;
    providerName?: string;
    models?: string[];
    defaultModel?: string;
  }) => post<KeyExportResult>('/api/keys/export', {
    ...body, base_url: baseUrl, provider_name: providerName, default_model: defaultModel,
  }),
  /**
   * 本机导入的可用状态（**只读探测**，不写任何东西）。
   *
   * 要看三件事：面板侧开关是否打开、这次请求是否来自面板所在机器、目标
   * 客户端是否已安装且未在运行。三者齐了才谈得上「一键导入」——界面据此
   * 提前把不能用的原因说清楚，用户就不会点完才知道不行。
   *
   * 开关关着时返回 200 + `enabled: false`（报错会被当成故障，而这里只是
   * 一个默认关闭的可选特性）。
   */
  importLocalStatus: () => get<KeyImportStatus>('/api/keys/import-local/status'),
  /**
   * 把刚创建的密钥**直接写进本机**的 cc-switch / ZCode 配置（真一键）。
   *
   * 与 `exportConfig` 同一份参数、同一份配置生成逻辑，区别只在去向：导出把
   * 片段交给用户，导入替用户落盘。返回体里**没有密钥**。
   *
   * 可预期的失败都有明确状态码，`errText` 能直接取到可照做的说明：
   * 403 = 开关没开或不是本机访问；404 = 本机没装该客户端；
   * 409 = 客户端正在运行（或探测不到），退出客户端后可重试。
   */
  importLocal: ({baseUrl, providerName, defaultModel, setCurrent, closeRunning, ...body}: {
    client: 'ccswitch' | 'zcode';
    token: string;
    app?: 'claude' | 'codex';
    baseUrl?: string;
    providerName?: string;
    models?: string[];
    defaultModel?: string;
    /** 是否把导入的供应商设为当前（cc-switch 置 is_current；ZCode 移到最前） */
    setCurrent?: boolean;
    /**
     * 导入方式。`auto`（默认）= 能走客户端官方深链就走深链；
     * `deeplink` / `direct` 是给它兜底和排障用的强制值。
     */
    mode?: 'auto' | 'deeplink' | 'direct';
    /**
     * 直写方式下，客户端正在运行就替用户关掉、写完再拉起来。
     * 关掉前会先确认定位得到它的可执行文件——关掉却拉不起来比不改更糟。
     */
    closeRunning?: boolean;
  }) => post<KeyImportResult>('/api/keys/import-local', {
    ...body, base_url: baseUrl, provider_name: providerName, default_model: defaultModel,
    set_current: setCurrent, close_running: closeRunning,
  }),
  /**
   * 自动检测客户端装在哪（「自动检测」按钮）。
   *
   * 为什么需要：安装路径因机器而异——绿色版可能解压在 `E:\cc swich\`，安装版在
   * `%LOCALAPPDATA%\Programs\…`。检测顺序是"可信度从高到低"：环境变量 →
   * 运行中的进程 → 注册表里的协议处理器 → 上次结果 → 常见安装位 → 受限扫描。
   * 命中后会缓存在面板数据目录，之后不用再扫。**只读**，不写用户配置。
   */
  importLocalDetect: (client: 'ccswitch' | 'zcode' = 'ccswitch') =>
    get<KeyImportDetectResult>('/api/keys/import-local/detect', {client}),
};

/* ── 红包：批量发放带额度的密钥（见 server/redpacket.py）────
 * create 返回**明文 key**，且仅此一次（库里只存哈希）。 */
export const redPacketApi = {
  list: () => get<RedPacket[]>('/api/red-packets'),
  detail: (id: number) => get<RedPacketDetail>(`/api/red-packets/${id}`),
  create: (body: {
    title: string;
    quota_kind: RedPacketKind;
    total_amount: number;
    shares: number;
    mode: RedPacketMode;
    /** 有效期（天）。null = 用后端默认值（7 天） */
    ttl_days: number | null;
    /** 模型白名单：**token 红包必填、积分红包必须为空**（见 server/redpacket.py） */
    models: string[];
  }) => post<CreatedRedPacket>('/api/red-packets', body),
  /** 收回整批（停用这批密钥，可逆）。返回停用的数量。 */
  revoke: (id: number) => post<{revoked: number}>(`/api/red-packets/${id}/revoke`),
};

/* ── 抽奖（**公开**，不需要登录）─────────────────────────
 * 收到链接的是同事朋友，不该要求他们注册账号。防滥用靠「每 IP 一次」
 * + 128 位抽奖码 + 有效期。 */
export const claimApi = {
  info: (code: string) => get<ClaimInfo>(`/api/claim/${encodeURIComponent(code)}`),
  /** 抽一份。同一 IP 第二次会 409（提示「你已经抽过了」）。 */
  draw: (code: string) => post<DrawResult>(`/api/claim/${encodeURIComponent(code)}`, {}),
};

/* ── 访问令牌（管理面作用域化 API Token）──────────────────
 * 与 keyApi 是两套：那个是给下游调模型的网关密钥，这个授权管理接口。
 * 明文只在创建时返回一次。 */
export const tokenApi = {
  list: () => get<ApiToken[]>('/api/tokens'),
  create: (body: {name: string; scope: 'readonly' | 'admin'; expires_at: number | null}) =>
    post<CreatedApiToken>('/api/tokens', body),
  update: (id: number, body: {
    name?: string;
    scope?: 'readonly' | 'admin';
    enabled?: boolean;
    expires_at?: number | null;
  }) => patch<ApiToken>(`/api/tokens/${id}`, body),
  remove: (id: number) => del<{ok: boolean}>(`/api/tokens/${id}`),
};

/* ── 日志 ───────────────────────────────────────────── */
export const logApi = {
  list: (params: Record<string, unknown>) => get<Page<RequestLog>>('/api/logs', params),
  clear: () => post<{ok: boolean}>('/api/logs/clear'),
  /** 账号列的自诊断：日志从哪读、读到几行、为什么可能是空的（issue #232） */
  accountBackfill: () => get<AccountBackfillInfo>('/api/logs/account-backfill'),
};

/* ── 调用抓包（Trace Tap）───────────────────────────── */
export const tapApi = {
  config: () => get<TapConfigResponse>('/api/tap/config'),
  saveConfig: (
    body: Partial<{enabled: boolean; max_body: number; retention_days: number; max_sessions: number}>,
  ) => put<TapConfigResponse>('/api/tap/config', body),
  prune: () => post<{turns: number; stats: TapConfigResponse['stats']}>('/api/tap/prune'),
  sessions: (params: Record<string, unknown>) =>
    get<{total: number; items: TapSession[]}>('/api/tap/sessions', params),
  /** 触发一次历史重算：按库里已有的 UA 重新归类、并把辅助调用挂回主会话。 */
  backfill: () => post<{changed: number; aux: number}>('/api/tap/backfill'),
  session: (id: number) => get<TapSessionDetail>(`/api/tap/sessions/${id}`),
  remove: (id: number) => del<{ok: boolean}>(`/api/tap/sessions/${id}`),
  turn: (id: number) => get<TapTurn>(`/api/tap/turns/${id}`),
  diff: (before: number, after: number) =>
    get<TapDiff>('/api/tap/diff', {before, after}),
  clear: () => post<{ok: boolean; turns: number}>('/api/tap/clear'),
  /**
   * 导出自包含 HTML 的地址。
   *
   * 走浏览器原生下载（而不是 axios 取文本再拼 Blob）：附件带
   * `Content-Disposition`，由浏览器决定落在哪里，也不会把几十 KB 的 HTML
   * 塞进前端内存再拼一遍。带 BASE_PATH —— 子路径部署时裸路径会 404。
   */
  exportUrl: (id: number) => `${BASE_PATH}/api/tap/sessions/${id}/export`,
};

/* ── 用量统计 ───────────────────────────────────────── */
/** 自定义日期范围（issue #257）：两端都含；与 days 同时传时后端优先用日期。 */
export interface StatsRange {
  start?: string;
  end?: string;
}

export const statsApi = {
  /** realm 非空时只统计该版本（界面按版本切换时传） */
  summary: (realm?: Realm) => get<StatsSummary>('/api/stats/summary', {realm}),
  daily: (days = 30, realm?: Realm, range?: StatsRange) =>
    get<UsagePoint[]>('/api/stats/daily', {days, realm, ...range}),
  /**
   * 某天**按小时**的用量（默认今天）。「今日」趋势图用它 —— 范围只有一天时
   * 按天聚合只有一根柱子。后端固定返回 24 个桶（补零），前端不必再补。
   */
  hourly: (day?: string, realm?: Realm) =>
    get<UsageHourPoint[]>('/api/stats/hourly', {day, realm}),

  /** 积分收支（收入 / 支出）按天聚合 + 今日 / 近 7 天合计 */
  creditsFlow: (days = 30, realm?: Realm, range?: StatsRange) =>
    get<CreditsFlow>('/api/stats/credits', {days, realm, ...range}),
  byModel: (days = 30, realm?: Realm, range?: StatsRange) =>
    get<UsageBreakdown[]>('/api/stats/by-model', {days, realm, ...range}),
  byKey: (days = 30, realm?: Realm, range?: StatsRange) =>
    get<UsageBreakdown[]>('/api/stats/by-key', {days, realm, ...range}),
  /** 按「日期 × 账号」聚合（issue #402）；同一范围解析规则 */
  byAccount: (days = 30, realm?: Realm, range?: StatsRange) =>
    get<AccountUsageResponse>('/api/stats/by-account', {days, realm, ...range}),
  /** 按「账号 × 模型」聚合（issue #369） */
  byAccountModel: (days = 30, realm?: Realm, range?: StatsRange) =>
    get<AccountModelUsageResponse>('/api/stats/by-account-model', {days, realm, ...range}),
  /**
   * 上游自己那份统计（issue #59）。口径与本页其它数字不同：含**直连上游**的调用，
   * 且是自上游进程启动以来的累计（没有时段概念）。
   */
  upstream: () => get<UpstreamStats>('/api/stats/upstream'),
  /** 按请求日志回填用量缺口（幂等） */
  rebuildUsage: () =>
    post<{rows_before: number; rows_after: number; requests_delta: number; tokens_delta: number}>(
      '/api/stats/rebuild-usage',
    ),
  repairUsage: () =>
    post<{repaired: number; requests: number; tokens: number}>('/api/stats/repair-usage'),
  /**
   * 实时并发 / RPM / 近 3 分钟走势。
   *
   * 与上面那些「按天聚合」的不是一回事：`inflight`/`capacity` 是**此刻**的瞬时值
   * （来自上游 /status），`rpm_*`/`peaks`/`series` 来自本库、只含已完成请求。所以
   * 它们的刷新节奏也不同（界面每 1 秒拉一次），也不跟 `range` 自定义区间走。
   */
  realtime: (days = 1) => get<StatsRealtime>('/api/stats/realtime', {days}),
};

/* ── 安全 / IP ──────────────────────────────────────── */
export const securityApi = {
  config: () => get<SecurityConfig>('/api/security/config'),
  saveConfig: (body: SecurityUpdate) => post<SecurityConfig>('/api/security/config', body),
  rules: () => get<IpRule[]>('/api/security/rules'),
  addRule: (body: {kind: 'allow' | 'deny'; cidr: string; note?: string}) =>
    post<IpRule>('/api/security/rules', body),
  removeRule: (id: number) => del<{ok: boolean}>(`/api/security/rules/${id}`),
  logs: (limit = 200) => get<IpAccessLog[]>('/api/security/logs', {limit}),
  logsClear: () => post<{ok: boolean}>('/api/security/logs/clear'),
};

/* ── 上游配置 / 用户 ───────────────────────────────── */
/** 代理线路与全局出口代理（设置 → 代理）。凭据一律走服务端的脱敏口径。 */
export const proxyApi = {
  routes: (upstreamId?: number | null) =>
    get<ProxyRouteList>('/api/proxy-routes' + groupQs(upstreamId)),
  create: (name: string, url: string, weight?: number, enabled?: boolean) =>
    post<ProxyRoute & ProxyRouteReload>('/api/proxy-routes', {name, url, weight, enabled}),
  update: (name: string, body: {url?: string; new_name?: string; weight?: number; enabled?: boolean},
           upstreamId?: number | null) =>
    put<ProxyRoute & ProxyRouteReload & {bound_failed?: number}>(`/api/proxy-routes/${encodeURIComponent(name)}` + groupQs(upstreamId), body),
  remove: (name: string, force: boolean, upstreamId?: number | null) => {
    // 查询串自己拼：groupQs 只负责分组参数，force 是这条接口特有的
    const qs = new URLSearchParams();
    if (upstreamId) qs.set('upstream_id', String(upstreamId));
    if (force) qs.set('force', '1');
    const query = qs.toString();
    return del<ProxyRouteReload & {name: string; bound_cleared: number; bound_failed?: number}>(
      `/api/proxy-routes/${encodeURIComponent(name)}${query ? `?${query}` : ''}`);
  },
  import: (text: string) =>
    post<ProxyRouteReload & {imported: number; skipped?: number; problems: string[]}>('/api/proxy-routes/import', {text}),
  saveProbeDaily: (enabled: boolean) => put<{enabled: boolean}>('/api/settings/proxy-probe', {enabled}),
  probe: (name: string) => post<ProxyProbe>('/api/proxy-routes/probe', {name}),
  /** 绑定管理：全部账号 + 各自绑定的线路（空 = 跟随池策略） */
  bindings: (upstreamId?: number | null) =>
    get<RouteBindingsResponse>('/api/proxy-routes/bindings' + groupQs(upstreamId)),
  /** 自动分配 N 台账号到这条线路（未绑定的优先，挑完仍可手动增删） */
  autoAssign: (name: string, count: number, upstreamId?: number | null) =>
    post<{updated: number; requested: number; candidates: number; unbound_left: number}>(
      `/api/proxy-routes/${encodeURIComponent(name)}/auto-assign` + groupQs(upstreamId),
      {count}),
  /** 池配置：开关 / 策略 / 间隔 */
  savePool: (body: {enabled?: boolean; strategy?: string; interval_seconds?: number}) =>
    put<ProxyPool>('/api/settings/proxy-pool', body),
  settings: () => get<ProxySettings>('/api/settings/proxy'),
  saveSettings: (body: {http_proxy?: string; update_proxy?: string;
                           global_proxy_enabled?: boolean}) =>
    put<ProxySettings>('/api/settings/proxy', body),
  probeGlobal: () => post<ProxyProbe>('/api/settings/proxy/probe', {}),
};

export const settingsApi = {
  upstream: () => get<UpstreamConfig>('/api/settings/upstream'),
  saveUpstream: (body: Record<string, unknown>) =>
    post<UpstreamConfig>('/api/settings/upstream', body),
  /** 测试 Upstash 连通性；token 留空表示使用已保存的值 */
  testUpstash: (url: string, token?: string) =>
    post<{ok: boolean; message: string}>('/api/settings/upstash/test', {url, token}),
  /** 上游重载状态（保存配置后自动重启） */
  reloadState: () => get<ReloadState>('/api/upstream/reload-state'),
  /** 立即重启上游（一般无需手动调用，保存配置会自动重载） */
  reloadUpstream: () =>
    post<{ok: boolean; message: string}>('/api/settings/upstash/reload'),
  /** 计费价目表（issue #380）：版本、生效档、覆盖情况、节假日缺口 */
  pricing: () => get<PricingInfo>('/api/settings/pricing'),
  /** 保存覆盖价目；传 null 恢复成随版本分发的那份 */
  savePricing: (body: Record<string, unknown> | null) =>
    put<PricingInfo>('/api/settings/pricing', body),
  modelMap: () => get<Record<string, string>>('/api/settings/model-map'),
  saveModelMap: (body: Record<string, string>) =>
    post<Record<string, string>>('/api/settings/model-map', body),
  users: () => get<UserItem[]>('/api/users'),
  /** 管理端审计日志（登录/改密码/增删用户等，仅管理员可读） */
  auditLogs: (limit = 200) => get<AuditLogPage>('/api/audit-logs', {limit}),
  addUser: (body: {username: string; password: string; role: string}) =>
    post<UserItem>('/api/users', body),
  /** 改密码 / 改角色；会吊销该用户的既有会话（改自己则需重新登录） */
  updateUser: (username: string, body: {password?: string; role?: string}) =>
    patch<UserItem & {sessions_revoked?: boolean; relogin_required?: boolean}>(
      `/api/users/${encodeURIComponent(username)}`, body),
  removeUser: (username: string) => del<{ok: boolean}>(`/api/users/${encodeURIComponent(username)}`),
};

/* ── 页面监控（watchdog）──────────────────────────────── */
/**
 * 上游网页改版监控：配置 / 状态 / 立即检测 / 基线 / 邮件出口 / 测试发信。
 *
 * 全部要求管理员 —— 状态里有账号昵称与收件地址，配置里有 LLM 地址与打码凭据。
 * 「立即检测」是同步返回的：一轮是几次页面抓取 + 一两个只读查询，正常几秒内
 * 结束，界面可以直接把结果写出来，不用再引入一套任务轮询。
 */
export const watchdogApi = {
  wecom: () => get<WeComConfig>('/api/watchdog/wecom'),
  saveWecom: (body: {enabled: boolean; webhook?: string; clear?: boolean}) =>
    put<WeComConfig>('/api/watchdog/wecom', body),
  testWecom: (webhook: string) => post<{ok: boolean}>('/api/watchdog/wecom/test', {webhook}),
  config: () => get<WatchdogConfigResponse>('/api/watchdog/config'),
  /** 只传要改的段即可；打码值 `********` 表示保持原密码/密钥不变 */
  saveConfig: (body: Record<string, unknown>) =>
    put<WatchdogSaveResult>('/api/watchdog/config', body),
  status: () => get<WatchdogStatus>('/api/watchdog/status'),
  /**
   * 一轮可能是「页面 25s + 资源预算 40s + LLM 60s」，超过全局 60s 上限——
   * 超时只影响这一次等待，后端仍会跑完并落库；但界面会显示一条失败，
   * 用户会以为没检测。这里单独放宽到 4 分钟。
   */
  run: async () => (await http.post<WatchdogRunResult>(
    '/api/watchdog/run', {}, {timeout: 240000})).data,
  /** 清掉全部基线：下次检测只重建指纹，不告警（改版后误报时用） */
  resetBaseline: () =>
    post<{ok: boolean; cleared: number; message: string}>('/api/watchdog/baseline', {}),
  /**
   * 三个「测试」都接受表单当前值（不必先保存）：用户填完 SMTP 主机就会点
   * 检测，要求先保存再测试等于把一步藏在别处。未传 body 时后端用已保存配置。
   */
  checkEgress: (mail?: Partial<WatchdogMailConfig>) =>
    post<WatchdogEgress>('/api/watchdog/mail/egress', mail ?? {}),
  testMail: (mail?: Partial<WatchdogMailConfig>) =>
    post<WatchdogMailTest>('/api/watchdog/mail/test', mail ?? {}),
  /** 检测 AstrBot 地址 / 密钥 / scope，并列出可用平台适配器（拼 UMO 用） */
  qqBots: (qq?: Partial<WatchdogQqConfig>) =>
    post<WatchdogQqBotsResult>('/api/watchdog/qq/bots', qq ?? {}),
  /** 发一条 QQ 测试消息（同样用表单当前值，不要求先保存） */
  testQq: async (qq?: Partial<WatchdogQqConfig>) =>
    (await http.post<WatchdogQqTest>(
      '/api/watchdog/qq/test', qq ?? {}, {timeout: 60000})).data,
  testLlm: async (llm?: Partial<WatchdogLlmConfig>) =>
    (await http.post<{ok: boolean; verdict: WatchdogVerdict}>(
      '/api/watchdog/llm/test', llm ?? {}, {timeout: 120000})).data,
};

export type {Account};

/* ── 系统维护（一键更新）──────────────────────────────── */
export const systemApi = {
  updateStatus: () => get<UpdateStatus>('/api/system/update-status'),
  /** 检测新版本；force=true 绕过 6 小时缓存 */
  checkUpdate: (force = false) => get<UpdateCheck>('/api/system/check-update', {force}),
  versions: () => get<Versions>('/api/system/versions'),
  /** GitHub Token（版本检测 / 一键更新的认证）：读回掩码，写只传明文 */
  githubToken: () => get<{configured: boolean; masked: string; source: 'env' | 'panel' | ''}>(
    '/api/settings/github-token'),
  saveGithubToken: (token: string) =>
    put<{configured: boolean; masked: string}>('/api/settings/github-token', {token}),
  /** GitHub 镜像（issue #216）：国内机器用它加速版本检测与发布包下载 */
  githubMirror: () => get<GithubMirror>('/api/settings/github-mirror'),
  saveGithubMirror: (mirror: string) =>
    put<GithubMirror>('/api/settings/github-mirror', {mirror}),
  /** 网关数据面 CORS（issue #445）：给浏览器里的前端页面直连 `/v1` 用 */
  gatewayCors: () => get<GatewayCors>('/api/settings/gateway-cors'),
  saveGatewayCors: (body: Partial<Pick<GatewayCors, 'enabled' | 'origins' | 'max_age'>>) =>
    put<GatewayCors>('/api/settings/gateway-cors', body),
  imageBudget: () => get<ImageBudget>('/api/settings/image-budget'),
  saveImageBudget: (mode: ImageBudget['mode']) =>
    put<ImageBudget>('/api/settings/image-budget', {mode}),
  /** 自动更新：定时检测，在时间窗内自动执行一键更新 */
  autoUpdate: () => get<AutoUpdateInfo>('/api/settings/auto-update'),
  saveAutoUpdate: (cfg: AutoUpdateConfig) =>
    put<AutoUpdateInfo>('/api/settings/auto-update', cfg),
  /**
   * 启动一键更新；target: manager | upstream | both。
   * source='uploaded' 用面板里已上传的离线升级包（issue #153）。
   */
  startUpdate: (target: 'manager' | 'upstream' | 'both', source: 'release' | 'uploaded' = 'release') =>
    post<{ok: boolean; message: string}>('/api/system/update', {target, source}),
  /** 已上传的离线升级包元信息 */
  packageMeta: () => get<UpdatePackageMeta>('/api/system/update-package'),
  /**
   * 上传离线升级包（发布页下载的 .tar.gz）。
   * `expectedSha256` 是发布页那串摘要；服务端默认必填，缺失会直接拒收。
   */
  uploadPackage: (file: File, expectedSha256: string) => {
    const body = new FormData();
    body.append('file', file, file.name);
    body.append('expected_sha256', expectedSha256);
    return post<UpdatePackageMeta>('/api/system/update-package', body);
  },
  deletePackage: () => del<{ok: boolean}>('/api/system/update-package'),
  /**
   * 清除上次更新的结果与日志（issue #105）。
   *
   * 此前失败记录只能靠「下次发起更新」覆盖：状态文件与 update.log 都留着，
   * 界面上那条「更新未完成」与日志永远擦不掉，用户得进容器手删文件。
   * 更新进行中后端会拒绝（409）——那会把「正在更新」看丢。
   */
  clearUpdateStatus: () =>
    del<{ok: boolean; message: string}>('/api/system/update-status'),
  /** 更新日志（解析仓库根目录 CHANGELOG.md，离线可用） */
  changelog: () => get<Changelog>('/api/system/changelog'),
};

/* ── PostgreSQL 异地备份（设置 → 数据备份）────────────── */
export const pgSyncApi = {
  config: () => get<PgSyncConfigResponse>('/api/settings/pg-sync'),
  /** 保存连接配置；password 传掩码或空串表示沿用已保存的值 */
  save: (body: Partial<PgSyncConfig>) =>
    post<{config: PgSyncConfig}>('/api/settings/pg-sync', body),
  /** 探测连通性。表单里刚填的值优先，没填的字段回落到已保存的配置 */
  test: (body: Partial<PgSyncConfig>) =>
    post<PgSyncTestResult>('/api/settings/pg-sync/test', body),
  /** 把本地数据全量推到 PostgreSQL（只读本地，不会改动它） */
  exportData: () =>
    post<{ok: boolean; message: string; status: PgSyncStatus}>('/api/settings/pg-sync/export'),
  /** 从 PostgreSQL 拉回数据。**会覆盖本地数据**，前端必须先二次确认 */
  importData: () =>
    post<{ok: boolean; message: string; status: PgSyncStatus}>('/api/settings/pg-sync/import'),
  status: () => get<PgSyncStatus>('/api/settings/pg-sync/status'),
};

/* ── 数据库维护（issue #492 第二步）────────────────────── */
export const maintenanceApi = {
  database: () => get<DatabaseStatus>('/api/maintenance/database'),
  /**
   * 压缩数据库。3GB 级别的库在机械盘上可能要一两分钟，远超默认 60s 超时；
   * 后端只在替换完成（或明确失败）后返回，所以这里单独放宽。
   */
  compact: async () => (await http.post<DatabaseCompactResult>(
    '/api/maintenance/database/compact', {}, {timeout: 600000})).data,
};

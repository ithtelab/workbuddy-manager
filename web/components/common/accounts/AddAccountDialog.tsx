'use client';

import {useLayoutEffect, useMemo, useRef, useState} from 'react';
import {AccountProxyOptions} from './AccountProxyOptions';
import {groupAccountProxies} from '@/lib/account-proxy-groups';
import {QRCodeSVG} from 'qrcode.react';
import {notify} from '@/lib/toast';
import {useT} from '@/lib/i18n/provider';
import {Loader2, CheckCircle2, AlertTriangle, ExternalLink} from 'lucide-react';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {accountApi, errText} from '@/lib/api';
import {useRealm, type Realm} from '@/lib/realm-context';
import {Button} from '@/components/ui/button';
import {CopyButton, ShareButton} from '@/components/ui/copy-button';
import {
  Dialog,
  DialogContent,
  DialogTitle,
  DialogDescription,
  DialogHeader,
} from '@/components/animate-ui/radix/dialog';

type Phase = 'loading' | 'waiting' | 'success' | 'error'
  | 'retrySave' | 'retryPoll' | 'retrying'
  /**
   * 凭证已写入、但上游的「系统禁用」没解除（或还在后台尝试）。
   *
   * 与 `error` 分开：这时**重扫二维码没有意义**（凭证是对的，缺的是上游那一步），
   * 所以不能给「重新获取」按钮，否则用户会一遍遍重扫同一个已经成功的账号，
   * 却始终看到它留在队列里 —— 那正是这条修复要终结的循环。
   */
  | 'reviveFailed';

/**
 * 连续失败几次才打断轮询。
 *
 * 取 3（约 6 秒）：单次抖动/超时不该打断用户扫码，而持续失败（例如账号目录
 * 无权写入）必须让用户看到原因 —— 否则界面会一直转圈到 5 分钟后再报
 * 「二维码已失效」，把真正的故障藏起来（issue #26）。
 */
const POLL_FAIL_LIMIT = 3;

/**
 * 国际版可选地区（与后端 INTERNATIONAL_REGIONS 保持一致）。
 * 取自国际版官网的短名单；不预选，因为地区属于账号归属信息。
 * label 为 i18n 键：地区名要跟着界面语言走（代码本身是固定的 ISO 码）。
 */
const INTERNATIONAL_REGIONS = [
  {code: 'HK', key: 'region.HK'},
  {code: 'MO', key: 'region.MO'},
  {code: 'SG', key: 'region.SG'},
  {code: 'TH', key: 'region.TH'},
  {code: 'PH', key: 'region.PH'},
  {code: 'MY', key: 'region.MY'},
  {code: 'ID', key: 'region.ID'},
] as const;

/**
 * 「用户回到这个页面了」的信号源列表。
 *
 * 为什么不是只挂 visibilitychange：Chrome 对**被遮挡**的窗口（点授权链接后
 * 那扇页盖住面板就是这种情况）会把定时器节流到约 1 次/分钟，而此时
 * `document.hidden` 仍是 false、`visibilitychange` 一次都不触发 —— 实测
 * 2 秒的定时器在 64 秒里只跑了 2 次。所以还要挂在「人确实在操作」的事件上：
 * 他回来看结果必然会让窗口获得焦点、点一下或敲一下键盘，那一刻立即补一次，
 * 这些事件不受遮挡节流影响。
 *
 * 在**函数内**才去碰 window/document：模块顶层读它们会让静态导出在构建期
 * 预渲染时直接报错（本项目是 output: 'export'）。
 */
function wakeEvents(): Array<[EventTarget, string]> {
  if (typeof window === 'undefined') return [];
  return [
    [document, 'visibilitychange'],
    [window, 'focus'],
    [document, 'pointerdown'],
    [document, 'keydown'],
  ];
}

function loginFailure(error: unknown) {
  const response = (error as {response?: {status?: number; headers?: Record<string, unknown>}})?.response;
  const headers = response?.headers;
  const header = (name: string) => typeof headers?.get === 'function' ? headers.get(name)
    : headers?.[name.toLowerCase()] ?? headers?.[name];
  const status = response?.status ?? 0;
  const raw = String(header('Retry-After') ?? '').trim();
  const wait = /^\d+$/.test(raw) ? Number(raw) * 1000 : Date.parse(raw) - Date.now();
  const retryMs = Number.isFinite(wait) && wait > 0 ? Math.min(wait, 86400000) : status === 429 ? 60000 : 0;
  return {status, retryMs, saving: header('X-WorkBuddy-Login') === 'save-pending'};
}

/**
 * 「重登队列」里点重登时带过来的目标账号。
 *
 * 为什么要把账号本身传进来，而不是像以前那样只打开一个通用的「添加账户」：
 * 这两件事在服务端是不同的语义（`auth_start` 的 `uid` 参数）——
 *
 *   · **版本**必须跟账号走。以前 realm 只取自界面上的全站开关：在国际版账号上
 *     重登、而界面停在国内版时，拿到的是国内版的码、落盘时 realm 还被改写成 cn，
 *     这个账号随后拿国内版令牌去请求 → 聊天 401 → 继续被系统禁用 → 重登多少次
 *     都留在队列里。目标账号已知，版本就不该再问界面。
 *   · **扫到的必须是它**。不校验时，扫另一个号等于「又加了一个账号」，目标账号
 *     一个字节没变，队列里那一行自然纹丝不动。
 *   · 界面要说得清「现在在重登谁」—— 否则用户扫完才发现修的是别的号。
 */
export interface ReloginTarget {
  uid: string;
  nickname?: string;
  realm: Realm;
  file?: string;
  /** 重登沿用账号现有线路，保留默认线路与强制直连的区别。 */
  proxy?: string;
  /** 面板里被「临时停用」（文件名带 .disabled）：重登刷凭证，但不会自动启用它 */
  panel_disabled?: boolean;
}

export function AddAccountDialog({
  open,
  onOpenChange,
  onSuccess,
  upstreamId,
  target: requestedTarget,
}: {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  onSuccess?: (uid?: string) => void;
  /** 目标分组（多账号池）：新账号落进该分组的账号目录；null / 省略 = 默认分组 */
  upstreamId?: number | null;
  /** 非空 = 重登这个账号（不是添加新账号）；版本以它为准 */
  target?: ReloginTarget | null;
}) {
  const t = useT();
  const [phase, setPhase] = useState<Phase>('loading');
  // 成功后账号列表会立刻刷新，刚恢复的账号可能离开重登队列。当前弹窗应保留
  // 本次结果，不能因为队列自动前移就替下一人（或空队列下的新增流程）再发一张码。
  const [completed, setCompleted] = useState<{
    target: ReloginTarget;
    upstreamId?: number | null;
  } | null>(null);
  const lockedTarget = completed && completed.upstreamId === upstreamId ? completed.target : null;
  const target = lockedTarget ?? requestedTarget;
  useLayoutEffect(() => {
    setCompleted(null);
  }, [open, upstreamId]);

  /** 版本：重登时跟目标账号，添加时跟全站切换（国际版要选地区） */
  const {realm: uiRealm, label: uiRealmName} = useRealm();
  const realm: Realm = target?.realm ?? uiRealm;
  const realmName = target ? (realm === 'global' ? t('realm.global') : t('realm.cn')) : uiRealmName;
  /** 国际版地区代码（如 HK）。不预选：地区属于账号归属信息，交由用户决定 */
  const [selectedRegion, setSelectedRegion] = useState<{scope: string; code: string} | null>(null);
  const [proxy, setProxy] = useState<string | undefined>(undefined);
  const [proxyRoutes, setProxyRoutes] = useState<string[]>([]);
  const [proxyRegions, setProxyRegions] = useState<Record<string, string>>();
  const proxyGroups = useMemo(() => groupAccountProxies(proxyRoutes, proxyRegions), [proxyRoutes, proxyRegions]);
  const [routesReady, setRoutesReady] = useState(false);
  const [routeError, setRouteError] = useState('');
  const [authUrl, setAuthUrl] = useState('');
  const [message, setMessage] = useState('');
  const [retryAt, setRetryAt] = useState<Date | null>(null);
  /**
   * 本次「添加账号」授权回来的**是账号池里已有的那个号**（后端 `updated`）。
   *
   * 这是 issue #480 的唯一可观测信号：腾讯那张托管授权页会沿用浏览器里既有
   * 的登录态，重新打开链接就直接是上次那个账号成功页；用户点页面里的「切换
   * 账号」后拿旧 state/cookie 去换渠道（X → GitHub）又会提示登录超时，返回
   * 面板一看「导入的还是原来那个 X 账号」。面板既碰不到那边的 Cookie、也
   * 无权决定授权页认可哪个会话 —— 唯一能做的是**认出来并说清缘由**：这里
   * 一旦发现回来的号本就在池子里，就停掉自动关闭，把那句可执行的做法（换新
   * 链接 + 无痕窗口）摆在弹窗里。重登（target）走的是同一份 `updated`，但
   * 那本来就该是同一个号，所以不计入。
   */
  const [reuseNotice, setReuseNotice] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const targetUid = target?.uid;
  const targetFile = target?.file;
  const loginProxy = target ? target.proxy ?? '' : proxy;
  const ready = !!targetUid || routesReady;
  const scope = JSON.stringify([upstreamId, realm, targetUid, targetFile]);
  const region = selectedRegion?.scope === scope ? selectedRegion.code : '';
  const regionCode = realm === 'global' ? region || undefined : undefined;
  const retryPoll = useRef<(() => void) | null>(null);
  const retryable = phase === 'retrySave' || phase === 'retryPoll';
  const inputsLocked = retryable || phase === 'retrying' || !!lockedTarget || !!retryAt;
  // 用户改昵称、界面语言或父组件重渲染时只更新显示与回调，不重新申请二维码。
  const latest = useRef({onOpenChange, onSuccess, t, target});
  useLayoutEffect(() => {
    latest.current = {onOpenChange, onSuccess, t, target};
  });

  useLayoutEffect(() => {
    setRoutesReady(false);
    setProxyRoutes([]);
    setProxyRegions(undefined);
    setRouteError('');
    if (!open) {
      setSelectedRegion(null);
      return;
    }
    // 重登不查询新账号默认线路，避免查询失败或默认值变更时改用其他线路。
    if (targetUid) return;
    let active = true;
    async function loadRoutes() {
      // 严格模式会在首次挂载时立即清理再运行，只让仍有效的那次查询线路。
      await Promise.resolve();
      if (!active) return;
      try {
        const data = await accountApi.proxies();
        if (!active) return;
        setProxyRoutes(data.routes);
        setProxyRegions(data.regions);
        setProxy(data.default || '');
      } catch (error) {
        if (!active) return;
        // 未读到线路时省略参数，由后端沿用默认配置。空字符串是用户主动清空线路。
        setRouteError(errText(error));
        setProxy(undefined);
      }
      setRoutesReady(true);
    }
    void loadRoutes();
    return () => { active = false; };
  }, [open, targetUid]);

  // 每轮扫码独占 state、计时器与并发锁。新参数提交时先作废上一轮，
  // 迟回的 start/poll（包括异常和 finally）都不能干预新弹窗。
  useLayoutEffect(() => {
    if (!open) return;
    setPhase('loading');
    setMessage(latest.current.t('addAccount.requesting'));
    setAuthUrl('');
    setReuseNotice(false);
    setRetryAt(null);
    if (!ready) return;

    let active = true;
    let state: string;
    let polling = false;
    let failures = 0;
    let timer: number | undefined;
    let closeTimer: number | undefined;
    let retryTimer: number | undefined;
    const deferRetry = (ms: number) => {
      if (!ms) return;
      setRetryAt(new Date(Date.now() + ms));
      // 到时只恢复按钮。保留本次二维码，由用户决定何时再次查询。
      retryTimer = window.setTimeout(() => { if (active) setRetryAt(null); }, ms);
    };
    const stopPoll = () => {
      if (timer === undefined) return;
      window.clearInterval(timer);
      timer = undefined;
      wakeEvents().forEach(([target, event]) => target.removeEventListener(event, tick));
    };

    const tick = () => { void poll(); };
    const poll = async (retry?: 'retrySave' | 'retryPoll') => {
      // 标签页在后台就不查：浏览器本来也会把定时器节流到约 1 次/分钟，
      // 与其让它零星触发，不如等用户切回来时补一次（与 useHeartbeat 同口径）。
      // 判断放在 tick 内部而不是调用处 —— 因为 visibilitychange 在**隐藏与
      // 显示时都会触发**，放外面的话「切走」那一下也会白发一次请求。
      if (!active || (!retry && (timer === undefined || document.hidden))) return;
      if (polling) return;  // 上一次还没回来，跳过本轮
      polling = true;
      if (retry) {
        retryPoll.current = null;
        setPhase('retrying');
        setMessage(latest.current.t(retry === 'retrySave' ? 'addAccount.saving' : 'addAccount.checking'));
      }
      try {
        const res = await accountApi.poll(state, realm, regionCode, upstreamId);
        if (!active) return;
        const {t, target, onSuccess} = latest.current;
        // 拿到任何一次正常响应就清零：计数要表达的是「**连续**失败」，
        // 而不是「累计失败了几次」。不清零的话，几分钟内零散抖三次
        // （每次之间都恢复正常）也会触发中断，把一次正常的扫码打断。
        failures = 0;
        if (res.status === 'success') {
          stopPoll();
          setAuthUrl('');
          if (target) setCompleted({target, upstreamId});
          // 重登：凭证写进去了，但上游的「系统禁用」位只有 revive 能清。
          // 这一步失败（管理接口没开 / api_key 不对 / 账号被封禁）时以前只写
          // 一行日志，界面上什么也没有 —— 用户看到的就是「重登成功了，可它还
          // 在重登队列里」。现在把原因原样摆出来，并保留重试入口。
          const revive = res.revive;
          if (revive && !revive.ok) {
            setPhase('reviveFailed');
            setMessage(revive.pending
              ? t('addAccount.revivePending')
              : t('addAccount.reviveStillDisabled', {reason: revive.message || ''}));
            // 账号本身已落盘，列表必须刷新（凭证确实是新的）
            window.dispatchEvent(new Event('workbuddy-manager:accounts-changed'));
            onSuccess?.(target?.uid ?? res.uid);
            return;
          }
          setPhase('success');
          const accountName = res.nickname || res.uid || '';
          // 「添加账号」却拿回了池子里已有的号 → 几乎只可能是授权页复用了
          // 浏览器里的登录态（issue #480）。重登本来就该是同一个号，不算。
          const reused = !!res.updated && !target?.uid;
          setReuseNotice(reused);
          setMessage(
            res.updated
              ? t('addAccount.successUpdated', {name: accountName})
              : t('addAccount.success', {name: accountName}),
          );
          notify.ok(
            t('addAccount.success', {name: accountName}),
            res.updated ? t('addAccount.successToken') :
              res.realm === 'global' ? t('addAccount.successGlobal') : t('addAccount.successCheckin'),
          );
          // 复用了旧登录态时不自动关窗：那句「请换新链接 + 无痕窗口」只显示
          // 1.6 秒等于没写，用户下次照样看到「导入的还是原来那个号」。
          if (!reused) {
            closeTimer = window.setTimeout(() => {
              if (active) latest.current.onOpenChange(false);
            }, 1600);
          }
          window.dispatchEvent(new Event('workbuddy-manager:accounts-changed'));
          onSuccess?.(target?.uid ?? res.uid);
        } else if (res.status === 'expired') {
          // 真过了有效期（5 分钟）：重新取一张码才是对的
          stopPoll();
          setPhase('error');
          setMessage(t('addAccount.qrExpired'));
        } else if (res.status === 'invalid') {
          // 服务重启、授权记录丢失或轮询会话不匹配都可能导致 state 无效。
          stopPoll();
          setPhase('error');
          setMessage(t('addAccount.stateLost'));
        } else if (res.status === 'realm_mismatch') {
          stopPoll();
          setPhase('error');
          setMessage(t('addAccount.realmMismatch'));
        } else if (res.status === 'account_mismatch') {
          // 扫的是另一个账号：服务端没落盘（也不该落），目标账号原封不动。
          // 直接说清「扫到的是谁、要的是谁」，否则用户只会重复同一个动作。
          stopPoll();
          setPhase('error');
          setMessage(t('addAccount.accountMismatch', {
            got: res.nickname || res.uid || '?',
            want: target?.nickname || res.expected_name || res.expected_uid || '?',
          }));
        } else if (retry && res.status === 'waiting') {
          // 之前只断了网络，服务端仍在等待扫码。恢复原来的这一轮，不能重复发码。
          waitForLogin();
        }
      } catch (e) {
        if (!active) return;
        // 不再静默吞掉：轮询出错（落盘失败 / 网络抖动 / 上游超时）以前会被
        // 丢弃并继续轮询，最后必然走到「二维码已失效」——把真实原因藏了起来。
        // 现在连续失败到阈值就报出来，并保留重试入口。
        failures += 1;
        const {status, saving, retryMs} = loginFailure(e);
        const invalid = [400, 401, 403, 404, 409, 410, 422].includes(status);
        if (invalid || saving || retryMs || retry || failures >= POLL_FAIL_LIMIT) {
          stopPoll();
          deferRetry(retryMs);
          // 明确冲突或失效时才重发码。保存失败以及丢失回执都要复用原 state，
          // 否则会丢掉服务端已经收到的授权，要求用户重复登录。
          if (invalid) {
            setPhase('error');
          } else {
            const action = saving || retry === 'retrySave' ? 'retrySave' : 'retryPoll';
            retryPoll.current = () => { void poll(action); };
            setPhase(action);
          }
          setMessage(errText(e));
        }
      } finally {
        polling = false;
      }
    };

    const waitForLogin = () => {
      setPhase('waiting');
      setMessage(latest.current.t('addAccount.waiting'));
      timer = window.setInterval(tick, 2000);
      // **兜底不能只挂可见性**：「切回标签页立即补一次」挂在 visibilitychange 上，
      // 但 Chrome 对**被遮挡**的窗口（授权页盖住面板就是这样）会节流定时器——
      // 实测 2 秒降到约 1 分钟一次——而 document.hidden 仍是 false、
      // visibilitychange 一次都不触发，那条兜底因此完全失效，用户切回来只能干等。
      //
      // 所以再挂在「用户确实在操作这个页面」的事件上：他回来看结果必然要点一下、
      // 敲一下或让窗口获得焦点，那一刻立即补一次。这些事件不受遮挡节流影响。
      // 检测本身已经在服务端跑了（见 server/routers/accounts.py 的说明），
      // 这里只是去读结果，所以补得越勤也只是读一次内存。
      wakeEvents().forEach(([target, event]) => target.addEventListener(event, tick));
    };
    // 只让严格模式下仍活跃的那次挂载发码。地区和线路必须与这轮授权绑定。
    void Promise.resolve().then(async () => {
      if (!active) return;
      const data = await accountApi.start(realm, upstreamId, regionCode, loginProxy, targetUid);
      if (!active) return;
      state = data.state;
      setAuthUrl(data.authUrl);
      waitForLogin();
    }).catch((e) => {
      if (!active) return;
      deferRetry(loginFailure(e).retryMs);
      setPhase('error');
      setMessage(errText(e));
    });
    return () => {
      active = false;
      retryPoll.current = null;
      stopPoll();
      if (closeTimer !== undefined) window.clearTimeout(closeTimer);
      if (retryTimer !== undefined) window.clearTimeout(retryTimer);
    };
  }, [open, realm, regionCode, upstreamId, loginProxy, ready, targetUid, targetFile, attempt]);

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-[420px]" showCloseButton>
        <DialogHeader>
          <DialogTitle className="break-words">
            {target
              ? t('addAccount.reloginTitle', {name: target.nickname || target.uid})
              : t('addAccount.title', {realm: realmName})}
          </DialogTitle>
          <DialogDescription>
            {phase === 'retrySave' ? t('addAccount.savePending') :
              phase === 'retryPoll' ? t('addAccount.pollPending') :
              target ? t('addAccount.reloginDesc', {realm: realmName}) :
              realm === 'global' ? t('addAccount.descGlobal') : t('addAccount.descCn')}
          </DialogDescription>
        </DialogHeader>

        <div className="flex w-full min-w-0 flex-col items-center gap-4 px-6 pb-6">
          {/* 重登时把「给谁修」摆明：版本已由该账号决定，界面上的全局切换在这里
              不参与（否则国际版账号会被写进一张国内版凭证）。 */}
          {target && (
            <div className="w-full rounded-xl border border-border/60 bg-muted/50 px-3 py-2 text-xs leading-5">
              <div className="flex items-center justify-between gap-2">
                <span className="min-w-0 break-words font-medium">
                  {target.nickname || t('accounts.unnamed')}
                </span>
                <span className="shrink-0 rounded-full bg-background px-2 py-0.5 text-muted-foreground">
                  {realmName}
                </span>
              </div>
              <div className="mt-0.5 truncate font-mono text-muted-foreground">
                {target.uid}
              </div>
              <div className="mt-1 flex justify-between gap-2 border-t border-border/60 pt-1">
                <span className="shrink-0 text-muted-foreground">{t('accounts.proxyLine')}</span>
                <span className="min-w-0 break-words text-end">
                  {loginProxy === '__direct__' ? t('accounts.proxyDirectOnly') : loginProxy || t('accounts.proxyDirect')}
                </span>
              </div>
              {target.panel_disabled && (
                <div className="mt-1 text-amber-600 dark:text-amber-400">
                  {t('addAccount.reloginPanelDisabled')}
                </div>
              )}
            </div>
          )}
          {routeError && <p role="alert" className="text-xs text-destructive">{routeError}</p>}
          {/* 没有配置任何线路时整个选择器都不出现：那时下拉里只有「直连」一项，
              摆出来只会让人以为能选却选不动（线路表读自上游配置的 proxies）。 */}
          {proxyRoutes.length > 0 && (
            <div className="w-full space-y-1.5">
              <div className="text-xs font-medium">{t('accounts.proxyLine')}</div>
              <Select value={proxy ? `route:${proxy}` : 'default'} disabled={!routesReady || inputsLocked}
                      onValueChange={(value) => setProxy(value === 'default' ? '' : value.slice(6))}>
                <SelectTrigger className="h-9 w-full rounded-full text-xs" aria-label={t('accounts.proxyLine')}>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="default">{t('accounts.proxyDirect')}</SelectItem>
                  {proxy && !proxyRoutes.includes(proxy) &&
                    <SelectItem value={`route:${proxy}`}>{proxy} ({t('accounts.proxyMissing')})</SelectItem>}
                  <AccountProxyOptions groups={proxyGroups} />
                </SelectContent>
              </Select>
            </div>
          )}
          {/* 国际版必须先完成地区注册，否则聊天报 14017。
              放在二维码之前：地区一变就要重新申请授权码，先选好再扫省得白扫。 */}
          {realm === 'global' && (
            <div className="w-full space-y-1.5">
              <div className="text-xs font-medium">{t('addAccount.regionLabel')}</div>
              <Select value={region} disabled={inputsLocked}
                      onValueChange={(code) => setSelectedRegion({scope, code})}>
                <SelectTrigger className="h-9 w-full rounded-full text-xs" aria-label={t('addAccount.regionLabel')}>
                  <SelectValue placeholder={t('addAccount.regionPlaceholder')} />
                </SelectTrigger>
                <SelectContent>
                  {INTERNATIONAL_REGIONS.map((r) => (
                    <SelectItem key={r.code} value={r.code} className="text-xs">
                      {t('addAccount.regionOption', {label: t(r.key), code: r.code})}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              {!region && !target && (
                <p className="text-xs leading-5 text-muted-foreground">
                  {t('addAccount.regionHint')}
                </p>
              )}
            </div>
          )}

          {/* 二维码仅在等待扫码时可用，保存失败时直接显示原因和操作。 */}
          {(phase === 'loading' || phase === 'waiting') && (
            <div className="grid size-[212px] shrink-0 place-items-center overflow-hidden rounded-2xl bg-white p-3 ring-1 ring-black/5">
              {phase === 'loading' && <Loader2 aria-hidden className="size-6 text-muted-foreground motion-safe:animate-spin" />}
              {phase === 'waiting' && authUrl && <QRCodeSVG value={authUrl} size={188} level="M" />}
            </div>
          )}

          {/* reviveFailed = 这张码已经用掉了（凭证写入成功），再点开它没有意义；
              reuseNotice 同理：这次链接已经把账号写进池子（state 也已被服务端
              丢弃），再点回去只会又落在那张「授权成功」页上 —— 那正是 issue #480
              的现场。这时该做的是「重新获取」一张新链接。 */}
          {authUrl && phase !== 'reviveFailed' && !reuseNotice && !inputsLocked && phase !== 'error' && (
            <div className="w-full space-y-2">
              {/* 链接本身可点开；旁边给复制与分享，便于把授权链接发给朋友 */}
              <div className="flex w-full items-center gap-1.5 rounded-full bg-muted px-3 py-1.5">
                <ExternalLink className="h-3 w-3 shrink-0 text-muted-foreground" />
                <a
                  href={authUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  title={authUrl}
                  className="min-w-0 flex-1 truncate text-xs text-primary underline-offset-2 hover:underline"
                >
                  {authUrl}
                </a>
              </div>
              <div className="flex flex-wrap items-center justify-center gap-2">
                <CopyButton
                  value={authUrl}
                  size="sm"
                  showLabel
                  label={t('addAccount.copyLink')}
                  variant="outline"
                  className="rounded-full"
                />
                <ShareButton
                  title={t('addAccount.shareTitle')}
                  text={t('addAccount.shareText')}
                  url={authUrl}
                />
              </div>
            </div>
          )}

          {/* 授权页是腾讯托管的（面板只拿到一张链接、再轮询结果），它会沿用
              浏览器里既有的登录态 —— 这是 issue #480，面板侧改不了那边的 Cookie，
              能做的是在「等待授权」时就把做法说清，而不是让用户对着「登录超时」
              和「导入的还是原来那个号」自己猜。 */}
          {phase === 'waiting' && (
            <p className="w-full rounded-xl border border-border/60 bg-muted/50 px-3 py-2 text-xs leading-5 text-muted-foreground">
              {t('addAccount.sessionReuseHint')}
            </p>
          )}
          {reuseNotice && (
            <p
              role="status"
              className="w-full rounded-xl border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs leading-5 text-amber-800 dark:text-amber-300"
            >
              {t('addAccount.sessionReuseNotice')}
            </p>
          )}

          <div
            role={retryable || phase === 'error' || phase === 'reviveFailed' ? 'alert' : 'status'}
            className={
              'flex w-full min-w-0 items-start gap-2 rounded-xl px-3 py-2 text-xs leading-5 ' +
              (phase === 'success' ?
                'bg-emerald-500/10 text-emerald-700 dark:text-emerald-300' :
                retryable ? 'bg-amber-500/10 text-amber-800 dark:text-amber-300' :
                phase === 'error' || phase === 'reviveFailed' ?
                  'bg-destructive/10 text-destructive' :
                  'text-muted-foreground')
            }
          >
            {(phase === 'waiting' || phase === 'retrying') &&
              <Loader2 aria-hidden className="mt-0.5 size-4 shrink-0 motion-safe:animate-spin" />}
            {phase === 'success' && <CheckCircle2 aria-hidden className="mt-0.5 size-4 shrink-0" />}
            {(phase === 'error' || phase === 'reviveFailed' || retryable) &&
              <AlertTriangle aria-hidden className="mt-0.5 size-4 shrink-0" />}
            <span className="min-w-0 break-words">
              {message}
              {retryAt && <span className="block tabular-nums">{t('risk.retryAt')} {retryAt.toLocaleString()}</span>}
            </span>
          </div>

          <div className="flex w-full gap-2">
            <Button variant="outline" className="flex-1 rounded-full" onClick={() => onOpenChange(false)}>
              {t(phase === 'success' || phase === 'reviveFailed' ? 'common.close' : 'common.cancel')}
            </Button>
            {retryable && (
              <Button className="flex-1 rounded-full" disabled={!!retryAt} onClick={() => retryPoll.current?.()}>
                {t(phase === 'retrySave' ? 'addAccount.retrySave' : 'addAccount.retryPoll')}
              </Button>
            )}
            {(phase === 'error' || reuseNotice) && (
              <Button className="flex-1 rounded-full" disabled={!!retryAt} onClick={() => setAttempt(attempt + 1)}>
                {t('addAccount.retry')}
              </Button>
            )}
          </div>
        </div>
      </DialogContent>
    </Dialog>
  );
}

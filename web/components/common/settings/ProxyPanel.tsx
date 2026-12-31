'use client';

import {useCallback, useEffect, useId, useRef, useState} from 'react';
import {
  Activity,
  AlertTriangle,
  Copy,
  Globe,
  Loader2,
  Pencil,
  Plus,
  RefreshCw,
  Search,
  Trash2,
  Upload,
  Users,
} from 'lucide-react';
import {accountApi, errText, proxyApi} from '@/lib/api';
import {useAuth} from '@/lib/auth-context';
import {fmtDateTime} from '@/lib/format';
import {proxyRegion, regionLabel} from '@/lib/proxy-regions';
import {RichText} from '@/lib/i18n/rich-text';
import {useI18n} from '@/lib/i18n/provider';
import {RELOAD_SCHEDULED_EVENT} from '@/lib/reload-state';
import {notify} from '@/lib/toast';
import type {ProxyRoute, ProxyRouteReload, ProxySettings, ProxyPool, RouteAccount} from '@/lib/types';
import {ConfirmDialog} from '@/components/common/layout/ConfirmDialog';
import {EmptyState} from '@/components/common/layout/EmptyState';
import {ProxyRouteDialog, type RouteDraft} from './ProxyRouteDialog';
import {ChatProxySwitch} from './ChatProxySwitch';
import {Badge} from '@/components/ui/badge';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {Switch} from '@/components/ui/switch';
import {Textarea} from '@/components/ui/textarea';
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
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/animate-ui/radix/dialog';

/**
 * 「设置 → 代理」：代理池 + 权重 + 绑定 + 全局兜底。
 *
 * 结构与 Antigravity-Manager 的代理池一致（那边也是这张表 + 一行池配置 + 全局兜底）：
 *   · 池开关 + 策略（优先级 / 轮询 / 随机 / 最少调用）+ 间隔（多久重新挑一条出口）；
 *   · 每条线路：权重、启用开关、地址（脱敏）、绑定账号、操作（测试 / 编辑 / 删除）；
 *   · **账号最多绑一条线路**，不绑 = 跟随池策略（「绑定管理」里逐行改）；
 *   · 「全局上游代理」是池不可用时的兜底出口（开关 + 地址）。
 */
export function ProxyPanel() {
  const {t, locale} = useI18n();
  const {isAdmin} = useAuth();
  const [routes, setRoutes] = useState<ProxyRoute[]>([]);
  const [reloadHint, setReloadHint] = useState<ProxyRouteReload['reload_hint']>();
  const [pool, setPool] = useState<ProxyPool | null>(null);
  const [settings, setSettings] = useState<ProxySettings | null>(null);
  const listRequest = useRef(0);
  const dailyId = useId();
  const dailyRevision = useRef(0);
  const [probeDaily, setProbeDaily] = useState(false);
  const [savingDaily, setSavingDaily] = useState(false);
  const [testing, setTesting] = useState<Set<string>>(() => new Set());
  const [testingGlobal, setTestingGlobal] = useState(false);
  const [saving, setSaving] = useState(false);
  const [editor, setEditor] = useState<{route?: ProxyRoute} | null>(null);
  const [importing, setImporting] = useState<string | null>(null);
  const [globalForm, setGlobalForm] = useState({http: '', update: '', enabled: true});
  const [query, setQuery] = useState('');
  const [region, setRegion] = useState('all');
  const [importNotice, setImportNotice] = useState('');
  const [intervalText, setIntervalText] = useState<string | null>(null);
  const [bindOpen, setBindOpen] = useState(false);
  const [bindLoading, setBindLoading] = useState(false);
  const [accounts, setAccounts] = useState<RouteAccount[]>([]);
  const [autoFor, setAutoFor] = useState<ProxyRoute | null>(null);
  const [autoCount, setAutoCount] = useState('10');

  const load = useCallback(async () => {
    // 只使用列表返回的检测记录，避免旧请求或按同名线路缓存的结果覆盖新配置。
    const request = ++listRequest.current;
    const revision = dailyRevision.current;
    try {
      const list = await proxyApi.routes();
      if (request !== listRequest.current) return;
      setRoutes(list.routes);
      setPool(list.pool);
      if (revision === dailyRevision.current && revision % 2 === 0) {
        setProbeDaily(list.probe_daily === true);
      }
    } catch (e) {
      if (request === listRequest.current) notify.err(errText(e));
    }
  }, []);

  useEffect(() => {
    if (!isAdmin) return;
    void load();
    // 重新检测或导入后只刷新列表，不能把正在编辑的全局代理地址重置。
    let active = true;
    void proxyApi.settings().then((cfg) => {
      if (!active) return;
      setSettings(cfg);
      setGlobalForm({
        http: cfg.http_configured ? cfg.http_proxy : '',
        update: cfg.update_configured ? cfg.update_proxy : '',
        enabled: cfg.global_proxy_enabled,
      });
    }).catch((e) => {
      if (active) notify.err(errText(e));
    });
    return () => {
      active = false;
      listRequest.current = listRequest.current + 1;
    };
  }, [load, isAdmin]);

  async function saveDaily(enabled: boolean) {
    if (!isAdmin || dailyRevision.current % 2) return;
    // 奇数表示写入中。同期返回的列表或更早的读取都不能覆盖写入结果。
    dailyRevision.current++;
    setSavingDaily(true);
    try {
      const result = await proxyApi.saveProbeDaily(enabled);
      setProbeDaily(result.enabled === true);
      notify.ok(t('settings.proxySaved'));
    } catch (e) {
      notify.err(errText(e));
    } finally {
      dailyRevision.current++;
      setSavingDaily(false);
    }
  }

  async function savePool(patch: Partial<ProxyPool>) {
    if (!pool) return;
    setSaving(true);
    try {
      setPool(await proxyApi.savePool({...pool, ...patch}));
      notify.ok(t('settings.proxySaved'));
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setSaving(false);
    }
  }

  function showReloadResult(result: ProxyRouteReload) {
    if (result.reload_scheduled) {
      setReloadHint(undefined);
      window.dispatchEvent(new Event(RELOAD_SCHEDULED_EVENT));
    } else if (result.reload_hint) {
      setReloadHint(result.reload_hint);
    }
  }

  async function submitRoute({name, url, weight, enabled}: RouteDraft) {
    setSaving(true);
    try {
      const result = editor?.route
        ? await proxyApi.update(editor.route.name, {url, weight, enabled})
        : await proxyApi.create(name, url, weight, enabled);
      showReloadResult(result);
      notify.ok(t('settings.proxySaved'));
      setEditor(null);
      if (!editor?.route) resetFilters();
      await load();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setSaving(false);
    }
  }

  async function probe(name: string) {
    setTesting((prev) => new Set(prev).add(name));
    try {
      const result = await proxyApi.probe(name);
      if (result.ok) {
        notify.ok(t('settings.proxyTestOk', {ms: String(result.ms)}),
                  result.exit_info || result.exit_ip || '');
      } else {
        notify.err(t('settings.proxyTestFail'), result.hint);
      }
    } catch (e) {
      const stale = (e as {response?: {status?: number}})?.response?.status === 409;
      notify.err(stale ? t('settings.proxyProbeChanged') : errText(e));
    } finally {
      // 即便检测被后来请求取代，也要刷新列表。刷新失败时不再显示旧的成功记录。
      setRoutes((prev) => prev.map((r) => r.name === name ? {...r, probe: null} : r));
      await load();
      setTesting((prev) => {
        const next = new Set(prev);
        next.delete(name);
        return next;
      });
    }
  }

  async function copyRoute(route: ProxyRoute) {
    // 复制的是脱敏串：密码不进剪贴板（要完整地址得自己回上游 config.json 看）
    try {
      await navigator.clipboard.writeText(route.masked);
      notify.ok(t('settings.proxyCopied'));
    } catch (e) {
      notify.err(errText(e));
    }
  }

  async function remove(name: string, force: boolean) {
    try {
      const result = await proxyApi.remove(name, force);
      showReloadResult(result);
      if (result.bound_failed) {
        notify.warn(t('settings.proxyDeleted'), t('settings.proxyDeletePartial', {count: String(result.bound_failed)}));
      } else {
        notify.ok(t('settings.proxyDeleted'), result.bound_cleared
          ? t('settings.proxyDeletedBound', {count: String(result.bound_cleared)}) : '');
      }
      await load();
    } catch (e) {
      notify.err(errText(e));
    }
  }

  function resetFilters() {
    setQuery('');
    setRegion('all');
  }

  function editImport(text: string | null) {
    setImporting(text);
    setImportNotice('');
  }

  async function runImport() {
    if (saving || !importing?.trim()) return;
    setSaving(true);
    try {
      const result = await proxyApi.import(importing);
      showReloadResult(result);
      if (result.imported) resetFilters();
      const summary = [
        result.imported ? t('settings.proxyImportDone', {count: String(result.imported)}) : '',
        result.skipped ? t('settings.proxyImportSkipped', {count: String(result.skipped)}) : '',
      ].filter(Boolean).join(' · ');
      if (result.problems.length) {
        // 不把服务端的原始地址或凭据带到提示中，仅保留需更正的行供重试。
        // 与后端 str.splitlines() 的行号一致，包括从表格复制的 Unicode 分隔符。
        const input = importing.split(/\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]/);
        const lines = result.problems.map((message) => Number(/^第\s*(\d+)\s*行/.exec(message)?.[1]))
          .filter((line) => line > 0 && line <= input.length);
        if (lines.length === result.problems.length) {
          setImporting(lines.map((line) => input[line - 1]).join('\n'));
          setImportNotice([
            summary,
            t('settings.proxyImportProblems', {count: String(lines.length)}),
            t('settings.proxyImportBadLines', {lines: lines.slice(0, 10).join(', ') + (lines.length > 10 ? '…' : '')}),
          ].filter(Boolean).join(' · '));
        } else {
          setImportNotice([summary, t('settings.proxyImportNoRows')].filter(Boolean).join(' · '));
        }
      } else {
        notify.ok(summary || t('settings.proxyImportDone', {count: '0'}));
        editImport(null);
      }
      await load();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setSaving(false);
    }
  }

  async function saveGlobal() {
    setSaving(true);
    try {
      const next = await proxyApi.saveSettings({
        http_proxy: globalForm.http.trim(),
        update_proxy: globalForm.update.trim(),
        global_proxy_enabled: globalForm.enabled,
      });
      setSettings(next);
      setGlobalForm({
        http: next.http_configured ? next.http_proxy : '',
        update: next.update_configured ? next.update_proxy : '',
        enabled: next.global_proxy_enabled,
      });
      notify.ok(t('settings.proxySaved'));
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setSaving(false);
    }
  }

  async function refreshBindings(): Promise<boolean> {
    setBindLoading(true);
    try {
      setAccounts((await proxyApi.bindings()).accounts);
      return true;
    } catch (e) {
      notify.err(errText(e));
      return false;
    } finally {
      setBindLoading(false);
    }
  }

  async function openBindings() {
    setBindOpen(true);
    setAccounts([]);
    // 失败才关窗：列表没拿到时留在原地，用户看得到错误提示，不会以为「没有账号」。
    if (!(await refreshBindings())) setBindOpen(false);
  }

  async function assign(account: RouteAccount, value: string) {
    try {
      await accountApi.setProxy(account.file, value === '__pool__' ? '' : value);
      setAccounts((prev) => prev.map((a) => (a.file === account.file
        ? {...a, proxy: value === '__pool__' ? '' : value} : a)));
      notify.ok(t('settings.proxySaved'));
      await load();
    } catch (e) {
      notify.err(errText(e));
    }
  }

  async function autoAssign() {
    if (!autoFor) return;
    const count = Number(autoCount || 0);
    if (!Number.isInteger(count) || count <= 0 || count > 1000) {
      notify.warn(t('settings.proxyAutoAssignBadCount'));
      return;
    }
    setSaving(true);
    try {
      const result = await proxyApi.autoAssign(autoFor.name, count);
      notify.ok(t('settings.proxyAutoAssignDone', {count: String(result.updated)}),
                t('settings.proxyAutoAssignLeft', {count: String(result.unbound_left)}));
      setAutoFor(null);
      await load();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setSaving(false);
    }
  }

  if (!isAdmin) {
    return (
      <div className="rounded-[20px] bg-muted p-8 text-center text-sm">
        <div className="font-medium">{t('settings.proxyAdminRequired')}</div>
        <div className="mx-auto mt-2 max-w-[38rem] text-xs text-muted-foreground">
          {t('settings.proxyAdminRequiredDesc')}
        </div>
      </div>
    );
  }

  const regionCodes = new Set(routes.map((r) => proxyRegion(r.probe)).filter(Boolean));
  // 重新检测后原地区可能没有线路，保留当前筛选并显示空状态，避免悄悄切回全部。
  if (region.startsWith('region:')) regionCodes.add(region.slice(7));
  const regions = [...regionCodes]
    .map((code) => ({value: 'region:' + code, label: regionLabel(code, locale)}))
    .sort((a, b) => a.label.localeCompare(b.label, locale));
  const needle = query.trim().toLowerCase();
  const shown = routes.filter((r) => {
    const code = proxyRegion(r.probe);
    if (region !== 'all' && region !== (code ? 'region:' + code : 'unknown')) return false;
    const exit = r.probe?.ok ? r.probe : null;
    return !needle || [r.name, r.masked, ...(r.bound_names || []), exit?.exit_ip, exit?.city,
      exit?.org, exit?.exit_info, regionLabel(code, locale)].some((v) => v?.toLowerCase().includes(needle));
  });
  // 显式映射（不是拼驼峰）：`round_robin` → Round_robin 会拼出一个不存在的
  // 键名，界面上直接显示 `settings.proxyStrategyRound_robin`（两种策略中招）。
  const STRATEGY_KEY: Record<string, string> = {
    priority: 'settings.proxyStrategyPriority',
    round_robin: 'settings.proxyStrategyRoundRobin',
    random: 'settings.proxyStrategyRandom',
    least_connections: 'settings.proxyStrategyLeastConnections',
  };
  const strategyKey = (s: string) => STRATEGY_KEY[s] ?? s;
  const sourceKey = settings?.source === 'off' ? 'settings.proxyGlobalSourceOff'
    : settings?.source === 'panel' ? 'settings.proxyGlobalSourcePanel'
      : settings?.source === 'env' ? 'settings.proxyGlobalSourceEnv'
        : 'settings.proxyGlobalSourceNone';
  // 聊天请求由上游发出；全局代理只覆盖面板自己的请求。没有账号绑定线路时，
  // 这里配得再好聊天也不会走代理（issue #379 的误解来源）。
  const boundTotal = routes.reduce((n, r) => n + (r.bound || 0), 0);
  const showChatScopeWarn = !!settings?.http_configured && boundTotal === 0;
  const assignable = accounts.filter((a) => !a.proxy && !a.file.endsWith('.disabled')).length;

  return (
    <div className="space-y-4">
      {showChatScopeWarn && (
        <div className="rounded-[20px] border border-amber-500/30 bg-amber-500/10 p-4 text-xs leading-5 text-amber-700 dark:text-amber-300">
          <div className="mb-1 flex items-center gap-1.5 font-medium">
            <Globe className="h-3.5 w-3.5" />
            {t('settings.proxyChatScopeTitle')}
          </div>
          <div>{t('settings.proxyChatScopeWarn')}</div>
        </div>
      )}
      {/* ── 池配置 + 线路表 ── */}
      <div className="rounded-[20px] bg-muted p-4">
        <div className="mb-3 flex flex-wrap items-center gap-3">
          <span className="text-sm font-medium">{t('settings.proxyRoutesTitle')}</span>
          {pool && (
            <>
              <Switch checked={pool.enabled}
                      aria-label={t('settings.proxyRoutesTitle')}
                      onCheckedChange={(v) => void savePool({enabled: v})} />
              <Select value={pool.strategy} onValueChange={(v) => void savePool({strategy: v as ProxyPool['strategy']})}>
                <SelectTrigger className="h-8 w-32 rounded-full bg-background text-xs" aria-label={t('settings.proxyStrategyLabel')}>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {pool.strategies.map((s) => (
                    <SelectItem key={s} value={s}>{t(strategyKey(s))}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
              <span className="flex items-center gap-1.5 text-xs text-muted-foreground">
                <RefreshCw className="h-3.5 w-3.5" />
                <Input className="h-8 w-20 rounded-full bg-background text-right text-xs tabular-nums"
                       value={intervalText ?? String(pool.interval_seconds)}
                       onChange={(e) => setIntervalText(e.target.value)}
                       onBlur={() => {
                         // 清空或填了非法值就还原成当前值：这里**不能**把空串当 0 ——
                         // 0 的语义是「每次请求都重新挑出口」，误触会让出口一直变。
                         const raw = (intervalText ?? '').trim();
                         const value = Number(raw);
                         setIntervalText(null);
                         if (!raw || !Number.isInteger(value) || value < 0 || value > 86400
                             || value === pool.interval_seconds) {
                           return;
                         }
                         void savePool({interval_seconds: value});
                       }} />
                {t('settings.proxyIntervalUnit')}
              </span>
              <span className="text-[11px] text-muted-foreground">
                {t('settings.proxyPoolEnabledRoutes', {enabled: String(pool.routes_enabled),
                                                       total: String(pool.routes_total)})}
              </span>
            </>
          )}
          <div className="flex flex-wrap items-center gap-2 sm:ml-auto">
            <Button variant="outline" size="sm" className="h-8 rounded-full"
                    onClick={() => void openBindings()}>
              <Users className="mr-1.5 h-3.5 w-3.5" />
              {t('settings.proxyManageBindings')}
            </Button>
            <Button variant="outline" size="sm" className="h-8 rounded-full"
                    onClick={() => editImport('')}>
              <Upload className="mr-1.5 h-3.5 w-3.5" />
              {t('settings.proxyImport')}
            </Button>
            <Button size="sm" className="h-8 rounded-full"
                    onClick={() => setEditor({})}>
              <Plus className="mr-1.5 h-3.5 w-3.5" />
              {t('settings.proxyAdd')}
            </Button>
          </div>
        </div>
        <div className="mb-3 text-[11px] leading-4 text-muted-foreground">
          <RichText text={t('settings.proxyRoutesDesc')} />
        </div>
        <div className="mb-3 flex items-center justify-between gap-3 rounded-2xl bg-background/60 px-3 py-2.5">
          <div className="min-w-0">
            <label htmlFor={dailyId} className="block cursor-pointer text-xs font-medium">
              {t('settings.proxyDailyTitle')}
            </label>
            <p id={dailyId + '-hint'} className="mt-1 text-[11px] leading-4 text-muted-foreground">
              {t('settings.proxyDailyDesc')}
            </p>
          </div>
          <Switch id={dailyId} aria-label={t('settings.proxyDailyTitle')}
                  aria-describedby={dailyId + '-hint'} checked={probeDaily}
                  disabled={!pool || savingDaily} aria-busy={savingDaily}
                  onCheckedChange={(enabled) => void saveDaily(enabled)} />
        </div>
        {reloadHint && (
          <div role="alert" className="mb-3 flex items-start gap-2 rounded-2xl border border-amber-500/30 bg-amber-500/10 p-3 text-xs leading-5 text-amber-800 dark:text-amber-200">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
            <span className="min-w-0 flex-1">
              {reloadHint === 'manual' ? t('settings.proxyReloadManual') : t('settings.proxyReloadUnknown')}
            </span>
            <Button variant="ghost" size="sm" className="h-6 shrink-0 px-2 text-xs"
                    onClick={() => setReloadHint(undefined)}>
              {t('settings.applyDismiss')}
            </Button>
          </div>
        )}

        {routes.length > 0 && (
          <div className="mb-3 flex flex-wrap items-center gap-2">
            <div className="relative min-w-0 flex-1 basis-44 sm:max-w-xs">
              <Search aria-hidden="true" className="pointer-events-none absolute left-3 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground" />
              <Input className="h-9 w-full rounded-full bg-background pl-9 text-xs"
                     type="search" autoComplete="off" aria-label={t('settings.proxySearch')}
                     value={query} placeholder={t('settings.proxySearch')}
                     onChange={(e) => setQuery(e.target.value)} />
            </div>
            <Select value={region} onValueChange={setRegion}>
              <SelectTrigger className="max-w-full min-w-0 flex-1 basis-36 rounded-full bg-background sm:max-w-52 [&_[data-slot=select-value]]:truncate"
                             aria-label={t('settings.proxyRegionFilter')}>
                <SelectValue />
              </SelectTrigger>
              <SelectContent className="max-w-[min(22rem,calc(100vw-2rem))]">
                <SelectItem value="all">{t('settings.proxyAllRegions')}</SelectItem>
                {regions.map(({value, label}) => (
                  <SelectItem key={value} value={value} className="[overflow-wrap:anywhere]">{label}</SelectItem>
                ))}
                <SelectItem value="unknown">{t('settings.proxyRegionUnknown')}</SelectItem>
              </SelectContent>
            </Select>
          </div>
        )}

        {shown.length === 0 ? (
          routes.length === 0 ? (
            <EmptyState icon={Globe} title={t('settings.proxyEmpty')}
                        description={t('settings.proxyEmptyDesc')} />
          ) : (
            // 有线路但被搜索过滤光了：不能沿用「还没有配置任何线路」，
            // 否则用户会以为线路被删了。
            <EmptyState icon={Search} title={t('settings.proxyNoMatch')}
                        description={t('settings.proxyNoMatchDesc')}>
              <Button variant="outline" size="sm" className="rounded-full"
                      onClick={resetFilters}>
                {t('settings.proxyClearSearch')}
              </Button>
            </EmptyState>
          )
        ) : (
          <div className="@container overflow-hidden rounded-2xl bg-background/60">
            <Table className="table-fixed @max-4xl:block">
              <TableHeader className="@max-4xl:sr-only">
                <TableRow>
                  <TableHead className="w-16 text-xs">{t('settings.proxyWeight')}</TableHead>
                  <TableHead className="w-40 text-left text-xs">{t('settings.proxyLastTested')}</TableHead>
                  <TableHead className="text-left text-xs">{t('settings.proxyUrl')}</TableHead>
                  <TableHead className="w-48 text-left text-xs @5xl:w-64 @6xl:w-80">{t('settings.proxyExitAddress')}</TableHead>
                  <TableHead className="w-32 text-left text-xs">{t('settings.proxyBound')}</TableHead>
                  <TableHead className="w-40 pr-4 text-right text-xs">
                    {t('settings.proxyColActions')}
                  </TableHead>
                </TableRow>
              </TableHeader>
              <TableBody className="@max-4xl:block">
                {shown.map((route) => {
                  const pending = testing.has(route.name);
                  const result = pending ? null : route.probe;
                  const regionName = regionLabel(proxyRegion(result), locale);
                  const exitInfo = result?.ok
                    ? [regionName, result.city, result.org].filter(Boolean).join(' · ') || result.exit_info : '';
                  const hasExit = result?.ok && (result.exit_ip || exitInfo);
                  return (
                    <TableRow key={route.name} className="@max-4xl:grid @max-4xl:grid-cols-[auto_minmax(0,1fr)] @max-4xl:items-center @max-4xl:gap-x-2 @max-4xl:gap-y-3 @max-4xl:p-3 @max-4xl:[&>td]:min-w-0 @max-4xl:[&>td]:p-0">
                      <TableCell className="text-xs tabular-nums text-muted-foreground @max-4xl:text-left">
                        <span aria-hidden="true" className="mr-1 @4xl:hidden">{t('settings.proxyWeight')}</span>
                        {route.weight}
                      </TableCell>
                      <TableCell className="text-left text-[11px] whitespace-normal tabular-nums @max-4xl:text-right">
                        {pending ? (
                          <span className="flex items-center gap-1.5 text-muted-foreground @max-4xl:justify-end">
                            <Loader2 className="h-3 w-3 animate-spin" />{t('settings.proxyTesting')}
                          </span>
                        ) : result ? (
                          <>
                            <span className={result.ok
                              ? 'flex items-center gap-1.5 text-emerald-700 @max-4xl:justify-end dark:text-emerald-400'
                              : 'flex items-center gap-1.5 text-red-600 @max-4xl:justify-end dark:text-red-400'}
                                  title={result.hint}>
                              <span className={`size-1.5 shrink-0 rounded-full ${result.ok
                                ? 'bg-emerald-500' : 'bg-red-500'}`} />
                              {result.ok ? `${result.ms} ms` : t('settings.proxyTestFail')}
                            </span>
                            {!!result.at && (
                              <span className="mt-0.5 block text-muted-foreground">
                                <span className="sr-only">{t('settings.proxyLastTested')} </span>
                                {fmtDateTime(result.at)}
                              </span>
                            )}
                          </>
                        ) : (
                          <span className="flex items-center gap-1.5 text-muted-foreground @max-4xl:justify-end">
                            <span className="h-1.5 w-1.5 rounded-full bg-muted-foreground/40" />
                            {t('settings.proxyProbeNever')}
                          </span>
                        )}
                      </TableCell>
                      <TableCell className="max-w-[24rem] @max-4xl:col-span-2 @max-4xl:row-start-1 @max-4xl:max-w-none">
                        <span className="flex min-w-0 flex-wrap items-center gap-1.5">
                          <span className="min-w-0 truncate font-medium" title={route.name}>{route.name}</span>
                          {!route.enabled && (
                            <Badge variant="secondary" className="text-[10px]">
                              {t('settings.proxyDisabledBadge')}
                            </Badge>
                          )}
                          {route.local && (
                            <Badge variant="secondary" className="text-[10px]">
                              {t('settings.proxyLocalBadge')}
                            </Badge>
                          )}
                          {route.shared_warning && (
                            <Badge className="bg-amber-500/15 text-[10px] text-amber-700 dark:text-amber-300"
                                   title={t('settings.proxySharedWarning', {count: String(route.bound)})}>
                              {t('settings.proxySharedBadge')}
                            </Badge>
                          )}
                          <Button variant="ghost" size="icon" className="ml-auto size-7 rounded-lg @max-4xl:size-9"
                                  title={t('settings.proxyCopy')}
                                  aria-label={t('settings.proxyCopy')}
                                  onClick={() => void copyRoute(route)}>
                            <Copy className="size-3.5" />
                          </Button>
                        </span>
                        <span className="block truncate text-left font-mono text-xs text-muted-foreground" title={route.masked}>
                          {route.masked}
                        </span>
                      </TableCell>
                      <TableCell className={hasExit
                        ? 'text-left text-xs whitespace-normal [overflow-wrap:anywhere] @max-4xl:col-span-2'
                        : 'text-muted-foreground @max-4xl:hidden'}>
                        {hasExit ? (
                          <>
                            <span className="mr-1 text-xs text-muted-foreground @4xl:hidden">
                              {t('settings.proxyExitAddress')}
                            </span>
                            {result.exit_ip && (
                              <bdi className={result.exit_ip.includes(':') ? 'block font-mono' : 'font-mono'}>
                                {result.exit_ip}
                              </bdi>
                            )}
                            {exitInfo && (
                              <span className="mt-0.5 block text-[11px] leading-4 text-muted-foreground">{exitInfo}</span>
                            )}
                          </>
                        ) : '—'}
                      </TableCell>
                      <TableCell className="@max-4xl:col-span-2">
                        <span className="flex flex-wrap items-center gap-1">
                          {route.bound > 0 && (
                            <span aria-hidden="true" className="mr-1 text-xs text-muted-foreground @4xl:hidden">{t('settings.proxyBound')}</span>
                          )}
                          {(route.bound_names || []).map((n) => (
                            <Badge key={n} variant="secondary" className="max-w-full min-w-0 text-[10px]"><span className="truncate">{n}</span></Badge>
                          ))}
                          {route.bound > (route.bound_names || []).length && (
                            <Badge variant="outline" className="text-[10px]">
                              +{route.bound - (route.bound_names || []).length}
                            </Badge>
                          )}
                          {!route.bound && (
                            <span className="text-[11px] text-muted-foreground">
                              {t('settings.proxyNoBindings')}
                            </span>
                          )}
                        </span>
                      </TableCell>
                      <TableCell className="pr-4 @max-4xl:col-span-2">
                        <div className="flex justify-end gap-1 @max-4xl:justify-between @max-4xl:border-t @max-4xl:border-border/70 @max-4xl:pt-2 @max-4xl:[&_button]:h-10 @max-4xl:[&_button]:flex-1 @max-4xl:[&_button]:rounded-xl @max-4xl:[&_svg]:size-4">
                          <Button variant="ghost" size="icon" className="h-7 w-7 rounded-md"
                                  title={t('settings.proxyAutoAssign')}
                                  aria-label={t('settings.proxyAutoAssign')}
                                  disabled={!route.enabled || bindLoading}
                                  onClick={() => {
                                    setAutoFor(route);
                                    setAutoCount('10');
                                    setAccounts([]);
                                    void refreshBindings().then((ok) => {
                                      if (!ok) setAutoFor(null);
                                    });
                                  }}>
                            <Users className="h-3.5 w-3.5" />
                          </Button>
                          <Button variant="ghost" size="icon" className="h-7 w-7 rounded-md"
                                  title={t('settings.proxyTest')}
                                  aria-label={t('settings.proxyTest')}
                                  disabled={testing.has(route.name)}
                                  onClick={() => void probe(route.name)}>
                            <Activity className="h-3.5 w-3.5" />
                          </Button>
                          <Button variant="ghost" size="icon" className="h-7 w-7 rounded-md"
                                  title={t('common.edit')}
                                  aria-label={t('common.edit')}
                                  onClick={() => setEditor({route})}>
                            <Pencil className="h-3.5 w-3.5" />
                          </Button>
                          <ConfirmDialog destructive
                                         title={t('settings.proxyDeleteTitle', {name: route.name})}
                                         description={route.bound
                                           ? t('settings.proxyDeleteBoundWarning',
                                               {count: String(route.bound)})
                                           : t('settings.proxyDeleteDesc')}
                                         confirmText={route.bound
                                           ? t('settings.proxyDeleteForce') : t('common.delete')}
                                         onConfirm={() => remove(route.name, route.bound > 0)}
                                         trigger={
                                           <Button variant="ghost" size="icon"
                                                   className="h-7 w-7 rounded-md text-destructive"
                                                   aria-label={t('common.delete')}
                                                   title={t('common.delete')}>
                                             <Trash2 className="h-3.5 w-3.5" />
                                           </Button>
                                         } />
                        </div>
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </div>
        )}
      </div>

      {/* ── 聊天（生成）请求是否走账号绑定 SOCKS5 ── */}
      <ChatProxySwitch />

      {/* ── 全局上游代理（池不可用时的兜底）── */}
      <div className="rounded-[20px] bg-muted p-4">
        <div className="mb-1 flex items-center gap-2">
          <span className="text-sm font-medium">{t('settings.proxyGlobalTitle')}</span>
          <Switch checked={globalForm.enabled}
                  aria-label={t('settings.proxyGlobalTitle')}
                  onCheckedChange={(v) => setGlobalForm({...globalForm, enabled: v})} />
        </div>
        <div className="mb-3 text-[11px] leading-4 text-muted-foreground">
          <RichText text={t('settings.proxyGlobalDesc')} />
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Input className="h-9 min-w-0 flex-1 basis-64 bg-background font-mono text-xs"
                 placeholder={t('settings.proxyGlobalPlaceholder')}
                 value={globalForm.http}
                 onChange={(e) => setGlobalForm({...globalForm, http: e.target.value})} />
          <Button className="rounded-full" disabled={saving} onClick={() => void saveGlobal()}>
            {t('common.save')}
          </Button>
          <Button variant="outline" className="rounded-full"
                  disabled={testingGlobal}
                  onClick={async () => {
                    setTestingGlobal(true);
                    try {
                      const result = await proxyApi.probeGlobal();
                      notify[result.ok ? 'ok' : 'err'](
                        result.ok ? t('settings.proxyTestOk', {ms: String(result.ms)})
                          : t('settings.proxyTestFail'),
                        result.exit_info || result.hint || (!settings?.effective ? t(sourceKey) : ''));
                    } catch (e) {
                      notify.err(errText(e));
                    } finally {
                      setTestingGlobal(false);
                    }
                  }}>
            {testingGlobal
              ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
              : <Activity className="mr-1.5 h-3.5 w-3.5" />}
            {t('settings.proxyTest')}
          </Button>
        </div>
        <div className="mt-2 text-[11px] leading-4 text-muted-foreground">
          {t(sourceKey, {value: settings?.effective || ''})}
        </div>
      </div>

      {/* ── 更新下载代理 ── */}
      <div className="rounded-[20px] bg-muted p-4">
        <div className="mb-1 text-sm font-medium">{t('settings.proxyUpdateTitle')}</div>
        <div className="mb-3 text-[11px] leading-4 text-muted-foreground">
          <RichText text={t('settings.proxyUpdateDesc')} />
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Input className="h-9 min-w-0 flex-1 basis-64 bg-background font-mono text-xs"
                 placeholder="http://user:pass@host:7890"
                 value={globalForm.update}
                 onChange={(e) => setGlobalForm({...globalForm, update: e.target.value})} />
          <Button className="rounded-full" disabled={saving} onClick={() => void saveGlobal()}>
            {t('common.save')}
          </Button>
        </div>
        {settings?.env_update_proxy ? (
          <div className="mt-2 text-[11px] leading-4 text-muted-foreground">
            {t('settings.proxyUpdateEnv', {value: settings.env_update_proxy})}
          </div>
        ) : null}
      </div>

      {/* ── 说明 ── */}
      <div className="rounded-[20px] bg-muted p-4 text-[11px] leading-5 text-muted-foreground">
        <RichText text={t('settings.proxyScopeNote')} />
      </div>

      {/* 新增 / 编辑线路 */}
      {editor && (
        <ProxyRouteDialog route={editor.route} saving={saving}
                          onClose={() => setEditor(null)} onSave={submitRoute} />
      )}

      {/* 导入 */}
      <Dialog open={importing !== null} onOpenChange={(open) => !open && !saving && editImport(null)}>
        <DialogContent className="max-w-lg grid-cols-[minmax(0,1fr)]">
          <DialogHeader>
            <DialogTitle>{t('settings.proxyImportTitle')}</DialogTitle>
            <DialogDescription>{t('settings.proxyImportDesc')}</DialogDescription>
          </DialogHeader>
          <DialogBody>
            <div className="space-y-3 px-6 py-1">
              {importNotice && (
                <div role="alert" className="rounded-xl bg-amber-500/10 px-3 py-2 text-xs leading-5 text-amber-800 dark:text-amber-200">
                  {importNotice}
                </div>
              )}
              <Textarea className="max-h-72 min-h-40 resize-y rounded-xl bg-muted/55 font-mono text-xs leading-5 [field-sizing:fixed] md:text-xs"
                        aria-label={t('settings.proxyImportTitle')} aria-invalid={!!importNotice}
                        autoComplete="off" spellCheck={false} autoCapitalize="none" autoCorrect="off"
                        disabled={saving} value={importing ?? ''}
                        placeholder={t('settings.proxyImportPlaceholder')}
                        onChange={(e) => editImport(e.target.value)} />
            </div>
          </DialogBody>
          <DialogFooter className="flex-wrap">
            <Button variant="ghost" className="rounded-full" disabled={saving} onClick={() => editImport(null)}>
              {t('common.cancel')}
            </Button>
            <Button className="rounded-full" disabled={saving || !importing?.trim()} onClick={() => void runImport()}>
              {saving && <Loader2 aria-hidden="true" className="size-4 animate-spin" />}
              {t('settings.proxyImportRun')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* 自动分配 N 台 */}
      <Dialog open={autoFor !== null} onOpenChange={(open) => !open && setAutoFor(null)}>
        <DialogContent className="max-w-md grid-cols-[minmax(0,1fr)]">
          <DialogHeader>
            <DialogTitle>
              {t('settings.proxyBindingsTitle', {name: autoFor?.name || ''})}
            </DialogTitle>
            <DialogDescription>{t('settings.proxyAutoAssignDesc')}</DialogDescription>
          </DialogHeader>
          <DialogBody>
            <div className="space-y-3 px-6 py-1">
              <div className="flex flex-wrap items-center gap-2 rounded-2xl bg-muted/40 px-3 py-2">
                <span className="text-xs font-medium">{t('settings.proxyAutoAssign')}</span>
                <Input inputMode="numeric" aria-label={t('settings.proxyAutoAssignUnit')}
                       className="h-8 w-20 rounded-full bg-background text-center text-xs tabular-nums"
                       value={autoCount} onChange={(e) => setAutoCount(e.target.value)} />
                <span className="text-xs text-muted-foreground">
                  {t('settings.proxyAutoAssignUnit')}
                </span>
              </div>
              <p className="text-xs leading-5 text-muted-foreground">
                {bindLoading
                  ? t('settings.proxyBindingsLoading')
                  : t('settings.proxyAutoAssignHint', {count: String(assignable)})}
              </p>
            </div>
          </DialogBody>
          <DialogFooter className="flex-wrap">
            <Button variant="ghost" className="rounded-full" onClick={() => setAutoFor(null)}>
              {t('common.cancel')}
            </Button>
            <Button className="rounded-full" disabled={saving || bindLoading || !assignable} onClick={() => void autoAssign()}>
              {t('settings.proxyAutoAssignRun')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* 绑定管理：逐行「默认（跟随策略）/ 某条线路」 */}
      <Dialog open={bindOpen} onOpenChange={(open) => !open && setBindOpen(false)}>
        <DialogContent className="max-w-2xl grid-cols-[minmax(0,1fr)]">
          <DialogHeader>
            <DialogTitle>{t('settings.proxyBindingsManagerTitle')}</DialogTitle>
            <DialogDescription>{t('settings.proxyBindingsManagerDesc')}</DialogDescription>
          </DialogHeader>
          <DialogBody className="max-h-[min(26rem,calc(100dvh-12rem))]">
            <div className="space-y-2 px-6 py-1">
              {bindLoading ? (
                <div className="flex items-center justify-center gap-2 rounded-2xl bg-muted/40 py-8 text-xs text-muted-foreground">
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  {t('settings.proxyBindingsLoading')}
                </div>
              ) : accounts.length === 0 ? (
                <div className="rounded-2xl bg-muted/40 py-8 text-center text-xs text-muted-foreground">
                  {t('settings.proxyBindingsEmpty')}
                </div>
              ) : accounts.map((row) => (
                <div key={row.file}
                     className="flex flex-col gap-2 rounded-xl bg-muted/40 sm:flex-row sm:items-center sm:gap-3 px-3 py-2">
                  <span className="min-w-0 flex-1 truncate text-xs">
                    {row.nickname || row.uid}
                  </span>
                  <Select value={row.proxy || '__pool__'}
                          onValueChange={(v) => void assign(row, v)}>
                    <SelectTrigger className="h-8 w-full min-w-0 rounded-xl bg-background text-xs sm:w-56" aria-label={t('settings.proxyBindingFor', {name: row.nickname || row.uid})}>
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="__pool__">{t('settings.proxyFollowPool')}</SelectItem>
                      <SelectItem value="__direct__">{t('settings.proxyDirectOnly')}</SelectItem>
                      {routes.filter((r) => !['__pool__', '__direct__'].includes(r.name)).map((r) => (
                        <SelectItem key={r.name} value={r.name}>{r.name}</SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
              ))}
            </div>
          </DialogBody>
          <DialogFooter className="flex-wrap">
            <Button variant="ghost" className="rounded-full" onClick={() => setBindOpen(false)}>
              {t('common.close')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

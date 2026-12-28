'use client';

import {useEffect, useId, useRef, useState} from 'react';
import {ChartNoAxesColumn, CircleAlert, LoaderCircle, X} from 'lucide-react';
import {accountApi, type OfficialUsage, type OfficialUsagePeriod} from '@/lib/api';
import {creditQueryRestricted, isAccountBanned, isRealmUnavailable, sessionInvalid} from '@/lib/account-status';
import {intlLocale} from '@/lib/i18n';
import {useT} from '@/lib/i18n/provider';
import type {Account} from '@/lib/types';
import {Button} from '@/components/ui/button';
import {Popover, PopoverContent, PopoverTrigger} from '@/components/ui/popover';

type Props = {account: Account; upstreamId: number | null; disabled: boolean};
const periods = [
  ['today', 'officialUsage.today'], ['7d', 'officialUsage.last7'], ['month', 'officialUsage.month'],
] as const;

export function OfficialUsageButton(props: Props) {
  const {account: a} = props;
  if (!a.uid || isRealmUnavailable(a) || a.enterprise_id || a.source === 'pool' || a.invalid_reason || a.in_pool !== true ||
      a.poolUnknown || a.healthy === false || a.disabled || a.disabled_by_panel || a.manual_disabled ||
      a.cooling || a.is_expired || sessionInvalid(a) || isAccountBanned(a) || creditQueryRestricted(a) ||
      a.refresh_risk?.paused || a.refresh_risk?.needs_review || (a.refresh_risk?.until ?? 0) * 1000 > Date.now()) {
    return null;
  }
  const domain = a.domain?.trim().toLowerCase();
  const allowed = a.realm === 'global'
    ? /^(?:[a-z0-9-]+\.)*(?:workbuddy|codebuddy)\.ai$/
    : /^(?:copilot\.tencent\.com|(?:[a-z0-9-]+\.)*(?:workbuddy|codebuddy)\.cn)$/;
  if (domain && !allowed.test(domain)) return null;
  return <UsagePopover {...props} />;
}

function failureKey(code?: number) {
  switch (code) {
    case 404:
    case 405: return 'officialUsage.unsupported';
    case -2: return 'officialUsage.unavailable';
    case 401:
    case 12153: return 'officialUsage.auth';
    case 403: return 'officialUsage.restricted';
    case 429: return 'officialUsage.throttled';
    default: return 'officialUsage.failed';
  }
}

// 以服务器日期计算自然日，用 UTC 避免浏览器时区与夏令时造成跨日。
function expectedStart(day: string, period: OfficialUsagePeriod) {
  if (typeof day !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(day)) return null;
  const end = new Date(day + 'T00:00:00Z');
  if (!Number.isFinite(end.valueOf()) || end.toISOString().slice(0, 10) !== day) return null;
  if (period === '7d') end.setUTCDate(end.getUTCDate() - 6);
  if (period === 'month') end.setUTCDate(1);
  return end.toISOString().slice(0, 10);
}

// 旧版面板可能忽略周期参数，只在回执确认范围时展示跨日小计。
function summary(data: OfficialUsage, period: OfficialUsagePeriod) {
  if (data?.ok !== true || data.code !== 0) return failureKey(data?.code);
  const {day, total, sampled, credits, complete, cached} = data;
  if (period !== 'today' && data.period === undefined) return 'officialUsage.periodUnsupported';
  const start = expectedStart(day, period);
  if (!start || (data.period ?? 'today') !== period ||
      (data.start_day ?? (period === 'today' ? day : undefined)) !== start ||
      !Number.isSafeInteger(sampled) || sampled < 0 || sampled > 100 ||
      (total !== null && (!Number.isSafeInteger(total) || total < sampled)) ||
      (credits !== null && (!Number.isFinite(credits) || credits < 0)) ||
      typeof complete !== 'boolean' || typeof cached !== 'boolean') return failureKey();
  return {start, day, total, sampled, credits, complete: complete && total === sampled, cached};
}

function UsagePopover({account, upstreamId, disabled}: Props) {
  const t = useT();
  const title = useId();
  const [open, setOpen] = useState(false);
  const [period, setPeriod] = useState<OfficialUsagePeriod>('today');
  const [result, setResult] = useState<ReturnType<typeof summary> | null>(null);
  const pending = useRef<AbortController | null>(null);
  useEffect(() => () => pending.current?.abort(), []);
  const blocked = disabled || result === 'officialUsage.throttled' || result === 'officialUsage.restricted' ||
    result === 'officialUsage.auth' || result === 'officialUsage.unavailable';

  function toggle(next: boolean) {
    if (!next) {
      pending.current?.abort();
      pending.current = null;
      setOpen(false);
      return;
    }
    if (disabled || open || pending.current) return;
    setOpen(true);
    void query('today');
  }

  async function query(next: OfficialUsagePeriod) {
    pending.current?.abort();
    const request = new AbortController();
    pending.current = request;
    setPeriod(next);
    setResult(null);
    try {
      const data = await accountApi.officialUsage(account.file, upstreamId, request.signal, next, account.account_revision);
      if (!request.signal.aborted) setResult(summary(data, next));
    } catch (error) {
      if (request.signal.aborted) return;
      const status = (error as {response?: {status?: number}})?.response?.status;
      setResult(failureKey(status === 404 || status === 409 ? -2 : status));
    } finally {
      if (pending.current === request) pending.current = null;
    }
  }

  return (
    <Popover open={open} onOpenChange={toggle}>
      <PopoverTrigger asChild>
        <Button type="button" size="icon" variant="ghost" disabled={disabled}
          className="-my-1.5 size-7 rounded-md text-muted-foreground data-[state=open]:bg-muted"
          title={t('officialUsage.query')} aria-label={t('officialUsage.query')}>
          <ChartNoAxesColumn aria-hidden className="size-4" />
        </Button>
      </PopoverTrigger>
      <PopoverContent align="start" collisionPadding={12} sideOffset={6} aria-labelledby={title}
        className="max-h-[var(--radix-popover-content-available-height)] w-[min(20rem,calc(100vw-2rem))] space-y-3 overflow-y-auto rounded-2xl">
        <div className="flex items-start justify-between gap-3">
          <div className="min-w-0">
            <h3 id={title} className="text-sm font-semibold">{t('officialUsage.title')}</h3>
            <bdi className="mt-1 block truncate text-xs text-muted-foreground">{account.nickname || account.uid}</bdi>
          </div>
          <Button type="button" size="icon" variant="ghost" className="size-7 shrink-0 rounded-full"
            aria-label={t('common.close')} onClick={() => toggle(false)}>
            <X aria-hidden className="size-4" />
          </Button>
        </div>
        <div role="group" aria-label={t('officialUsage.period')} className="grid grid-cols-3 gap-1 rounded-xl bg-muted p-1">
          {periods.map(([value, label]) => (
            <button type="button" key={value} aria-pressed={period === value} disabled={blocked}
              onClick={() => { if (period !== value) void query(value); }}
              className="min-h-8 rounded-lg px-1 py-1 text-xs font-medium text-muted-foreground hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring disabled:opacity-60 aria-pressed:bg-background aria-pressed:text-foreground aria-pressed:shadow-xs">
              {t(label)}
            </button>
          ))}
        </div>
        <div role="status" aria-live="polite" aria-busy={!result} className="space-y-3 text-sm">
          {!result ? (
            <div className="flex items-center gap-2 text-muted-foreground">
              <LoaderCircle aria-hidden className="size-4 motion-safe:animate-spin" />
              {t('common.loading')}
            </div>
          ) : typeof result === 'string' ? (
            <div className="flex items-start gap-2">
              <CircleAlert aria-hidden className="mt-0.5 size-4 shrink-0 text-muted-foreground" />
              <p className="min-w-0 break-words leading-5">{t(result)}</p>
            </div>
          ) : (
            <>
              <dl className="space-y-2 rounded-xl bg-muted/60 p-3">
                <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
                  <dt className="text-muted-foreground">{t('officialUsage.requests')}</dt>
                  <dd className="break-all font-medium tabular-nums">
                    {result.total?.toLocaleString(intlLocale()) ?? t('metric.unknown')}
                  </dd>
                </div>
                <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
                  <dt className="text-muted-foreground">
                    {t(result.complete ? 'officialUsage.credits' : 'officialUsage.subtotal')}
                  </dt>
                  <dd className="break-all font-medium tabular-nums">
                    {result.credits?.toLocaleString(intlLocale(), {maximumFractionDigits: 8}) ?? t('metric.unknown')}
                  </dd>
                </div>
              </dl>
              {!result.complete && (
                <p className="text-xs leading-5">{t('officialUsage.partial', {count: result.sampled})}</p>
              )}
              <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
                <span className="tabular-nums">
                  {period === 'today'
                    ? t('officialUsage.serverDay') + ' '
                    : <><time dateTime={result.start}>{result.start}</time> – </>}
                  <time dateTime={result.day}>{result.day}</time>
                </span>
                <span>{t(result.cached ? 'accounts.cache' : 'accounts.live')}</span>
              </div>
            </>
          )}
        </div>
      </PopoverContent>
    </Popover>
  );
}

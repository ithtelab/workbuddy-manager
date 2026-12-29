'use client';

import {useEffect, useId, useRef, useState} from 'react';
import {ChevronDown, CircleCheck, CircleDashed, CirclePause, Clock3, KeyRound, type LucideIcon} from 'lucide-react';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {Switch} from '@/components/ui/switch';
import {upstreamApi} from '@/lib/api';
import {useI18n} from '@/lib/i18n/provider';
import type {SingleAccountSlot, UpstreamStatus} from '@/lib/types';

interface Props {
  label: string;
  description: string;
  checked: boolean;
  saved: boolean;
  disabled: boolean;
  onCheckedChange: (checked: boolean) => void;
  limit: {
    label: string;
    description: string;
    value: number | string;
    saved: number;
    onChange: (value: number | string) => void;
  };
}

const icons: Record<SingleAccountSlot['state'], LucideIcon> = {
  idle: CircleDashed,
  ready: CircleCheck,
  busy: Clock3,
  cooling: Clock3,
  reauth: KeyRound,
  paused: CirclePause,
  unavailable: CircleDashed,
};

type Runtime = NonNullable<UpstreamStatus['single_account']>;
type ActiveCounts = NonNullable<UpstreamStatus['active_accounts']>;
type Snapshot = 'checking' | 'waiting' | 'stillEnabled' | 'unsupported' | 'offline' | Runtime;
type DispatchSnapshot = Snapshot | 'limitUnsupported' | ActiveCounts | null;

export function validAccountLimit(value: unknown): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0 && value <= 100;
}

function validCounts(value: ActiveCounts | undefined): value is ActiveCounts {
  return !!value && validAccountLimit(value.limit) && validAccountLimit(value.cn)
    && validAccountLimit(value.global) && value.cn <= value.limit && value.global <= value.limit;
}

function snapshot(data: UpstreamStatus, expected = true): Snapshot | null {
  if (data?.connected !== true) return 'offline';
  const runtime = data.single_account;
  if (!runtime || typeof runtime.enabled !== 'boolean') return 'unsupported';
  if (runtime.enabled !== expected) return expected ? 'waiting' : 'stillEnabled';
  if (!runtime.enabled) return null;
  for (const slot of [runtime.cn, runtime.global]) {
    if (typeof slot?.state !== 'string' || !Object.hasOwn(icons, slot.state)) return 'offline';
  }
  return runtime;
}

/** 运行上限和配置可能暂时不一致。单账号优先，名额数不代表健康账号数。 */
function dispatchSnapshot(data: UpstreamStatus, single: boolean, limit: number, checkLimit: boolean): DispatchSnapshot {
  if (data?.connected !== true) return 'offline';
  if (single || data.single_account?.enabled === true || !checkLimit) return snapshot(data, single);
  if (!data.active_accounts) return 'limitUnsupported';
  if (!validCounts(data.active_accounts)) return 'offline';
  if (data.active_accounts.limit !== limit) return 'waiting';
  return limit > 0 ? data.active_accounts : null;
}

function CountSlot({realm, counts}: {realm: 'cn' | 'global'; counts: ActiveCounts}) {
  const {t} = useI18n();
  return (
    <div className="flex min-w-0 flex-wrap items-baseline justify-between gap-x-2 rounded-xl bg-muted/60 px-3 py-2">
      <dt className="text-muted-foreground">{t(`realm.${realm}`)}</dt>
      <dd className="font-medium tabular-nums">{t('activeLimit.assigned', {used: counts[realm], limit: counts.limit})}</dd>
    </div>
  );
}

function AccountSlot({realm, slot, summary}: {realm: 'cn' | 'global'; slot: SingleAccountSlot; summary?: boolean}) {
  const {t, locale} = useI18n();
  const Icon = icons[slot.state];
  const uid = typeof slot.uid === 'string' ? slot.uid.trim().slice(0, 8) : '';
  const until = typeof slot.until === 'string' ? Date.parse(slot.until) : NaN;
  const showTime = (slot.state === 'cooling' || slot.state === 'paused') && Number.isFinite(until) && until > Date.now();
  const unavailable = slot.state === 'unavailable';
  const restricted = unavailable && slot.reason === 'restricted';
  const label = restricted ? 'singleAccount.restricted'
    : (unavailable || slot.state === 'cooling') && slot.reason === 'credit_exhausted' ? 'singleAccount.exhausted'
    : unavailable && slot.reason === 'empty' ? 'singleAccount.empty'
    : `singleAccount.${slot.state}`;
  return (
    <div className="flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-1 rounded-xl bg-muted/60 px-3 py-2">
      <dt className="flex flex-wrap items-baseline gap-x-2 font-medium">
        {summary && <span>{t('singleAccount.label')}</span>}
        {t(`realm.${realm}`)}
        {uid && <bdi className="font-mono text-muted-foreground">{uid}</bdi>}
      </dt>
      <dd className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <span className="inline-flex items-center gap-1.5">
          <Icon aria-hidden className={`size-3.5 shrink-0 ${slot.state === 'ready' ? 'text-chart-2' : slot.state === 'reauth' || restricted ? 'text-destructive' : 'text-muted-foreground'}`} />
          {t(label)}
        </span>
        {showTime && (
          <time className="text-muted-foreground tabular-nums" dateTime={slot.until}>
            {t('singleAccount.until', {
              time: new Date(until).toLocaleString(locale, {month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit'}),
            })}
          </time>
        )}
      </dd>
    </div>
  );
}

/** 账号页与首页已有分组快照。只展示本版本的固定账号，不再单独查询上游。 */
export function SingleAccountSummary({upstream, realm, expected}: {
  upstream: UpstreamStatus | null; realm: string; expected?: boolean;
}) {
  const {t} = useI18n();
  const edition = realm === 'global' ? 'global' : 'cn';
  // 同址分组按自己的接单开关展示，不能继承共享进程的成员数。
  if (expected === undefined && upstream?.connected === true && upstream.single_account?.enabled !== true
      && validCounts(upstream.active_accounts) && upstream.active_accounts.limit > 0) {
    return (
      <dl className="min-w-0 text-xs leading-5">
        <CountSlot realm={edition} counts={upstream.active_accounts} />
      </dl>
    );
  }
  if (!upstream || (expected !== true && upstream.single_account?.enabled !== true)) return null;
  const current = snapshot(upstream);
  if (!current || typeof current === 'string') {
    return <p className="text-xs text-muted-foreground">{t(`singleAccount.${current ?? 'offline'}`)}</p>;
  }
  return (
    <div className="min-w-0 space-y-1 text-xs leading-5">
      {expected === false && <p className="text-muted-foreground">{t('singleAccount.stillEnabled')}</p>}
      <dl>
        <AccountSlot realm={edition} slot={current[edition]} summary />
      </dl>
    </div>
  );
}

/** 两种模式共用一个状态请求。关闭后等待热加载，确认已关闭即停止查询。 */
function RunningAccounts({saved, limit}: {saved: boolean; limit: number}) {
  const {t} = useI18n();
  const previous = useRef({saved, limit});
  const [current, setCurrent] = useState<DispatchSnapshot>(null);
  useEffect(() => {
    const wasEnabled = previous.current.saved || previous.current.limit > 0;
    const checkLimit = limit > 0 || previous.current.limit > 0;
    previous.current = {saved, limit};
    const enabled = saved || limit > 0;
    setCurrent(enabled ? 'checking' : null);
    if (!enabled && !wasEnabled) return;
    let alive = true;
    let reading = false;
    let attempts = 0;
    let timer: number | undefined;
    const read = async () => {
      window.clearTimeout(timer);
      if (document.hidden || reading || !alive) return;
      reading = true;
      let next: DispatchSnapshot;
      try {
        next = dispatchSnapshot(await upstreamApi.status(), saved, limit, checkLimit);
      } catch {
        next = 'offline';
      }
      reading = false;
      if (!alive || document.hidden) return;
      setCurrent(next);
      if (!next) {
        document.removeEventListener('visibilitychange', read);
        return;
      }
      attempts = next === 'waiting' ? attempts + 1 : 0;
      timer = window.setTimeout(read, attempts > 0 && attempts < 5 ? 3000 : 15000);
    };
    const start = () => {
      if (!alive) return;
      document.addEventListener('visibilitychange', read);
      void read();
    };
    if (enabled) queueMicrotask(start);
    else timer = window.setTimeout(start, 6000);
    return () => {
      alive = false;
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', read);
    };
  }, [saved, limit]);

  if (!current) return null;
  return (
    <div role="status" className="mt-3 text-xs leading-5">
      {typeof current === 'string' ? (
        <p className="text-muted-foreground">{t(current === 'limitUnsupported' ? 'activeLimit.unsupported' : `singleAccount.${current}`)}</p>
      ) : 'limit' in current ? (
        <dl className="grid gap-2 md:grid-cols-2">
          <CountSlot realm="cn" counts={current} />
          <CountSlot realm="global" counts={current} />
        </dl>
      ) : (
        <dl className="grid gap-2 md:grid-cols-2">
          <AccountSlot realm="cn" slot={current.cn} />
          <AccountSlot realm="global" slot={current.global} />
        </dl>
      )}
    </div>
  );
}

function ActiveLimitField({limit, checked, disabled}: Pick<Props, 'limit' | 'checked' | 'disabled'>) {
  const id = useId();
  const {t} = useI18n();
  const invalid = !validAccountLimit(limit.value);
  const dirty = limit.value !== limit.saved;
  const note = invalid ? 'invalid' : checked ? 'single' : dirty ? 'pending' : '';
  return (
    <div className="mt-3 border-t border-border/60 pt-3">
      <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2">
        <div className="min-w-0 flex-1 basis-52">
          <label htmlFor={id} className="text-sm font-medium">{limit.label}</label>
          <p id={id + '-help'} className="mt-1 text-muted-foreground">{limit.description}</p>
        </div>
        <div className="flex max-w-full flex-wrap items-center gap-1.5">
          {[0, 2].map(value => (
            <Button key={value} type="button" size="sm" variant={limit.value === value ? 'default' : 'ghost'}
              aria-pressed={limit.value === value} aria-controls={id} disabled={disabled || checked}
              className="h-9 rounded-full px-3 text-xs" onClick={() => limit.onChange(value)}>
              {t(value ? 'activeLimit.two' : 'activeLimit.off')}
            </Button>
          ))}
          <Input id={id} type="number" inputMode="numeric" min={0} max={100} step={1}
            aria-invalid={invalid} aria-describedby={id + '-help' + (note ? ' ' + id + '-note' : '')}
            disabled={disabled || checked} value={limit.value}
            onChange={e => {
              const raw = e.target.value;
              limit.onChange(/^\d+$/.test(raw) ? Number(raw) : raw);
            }}
            className="w-20 text-center tabular-nums" />
        </div>
      </div>
      {note && (
        <p id={id + '-note'} className={invalid ? 'mt-1 text-destructive' : 'mt-1 font-medium'}
          role={invalid ? 'alert' : undefined}>
          {t(`activeLimit.${note}`)}
        </p>
      )}
      {!checked && (limit.saved > 0 || (!invalid && limit.value !== 0)) && (
        <p className="mt-1 text-muted-foreground">{t('activeLimit.behavior')}</p>
      )}
    </div>
  );
}

export function SingleAccountField({label, description, checked, saved, disabled, onCheckedChange, limit}: Props) {
  const {t} = useI18n();
  const id = useId();
  return (
    <div className="col-span-full min-w-0 rounded-2xl bg-background/80 p-3 text-xs leading-5 sm:p-4">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <label id={id + '-label'} className="cursor-pointer text-sm font-medium" htmlFor={id}>{label}</label>
          <p id={id + '-desc'} className="mt-1 text-muted-foreground">{description}</p>
        </div>
        <Switch id={id} aria-labelledby={id + '-label'} aria-describedby={id + '-desc'}
          checked={checked} disabled={disabled} onCheckedChange={onCheckedChange} />
      </div>
      {(checked || saved) && <p className="mt-1 text-muted-foreground">{t('singleAccount.protection')}</p>}
      {checked !== saved && <p className="mt-2 font-medium">{t(checked ? 'singleAccount.saveToEnable'
        : limit.value ? 'activeLimit.resume' : 'singleAccount.saveToDisable')}</p>}
      {(checked || saved) && (
        <details className="group mt-2">
          <summary className="flex w-fit cursor-pointer list-none items-center gap-1.5 rounded-md py-1 font-medium text-muted-foreground hover:text-foreground focus-visible:outline-ring [&::-webkit-details-marker]:hidden">
            {t('singleAccount.details')}
            <ChevronDown aria-hidden className="size-3.5 group-open:rotate-180" />
          </summary>
          <div className="max-w-prose space-y-1 pt-1 text-muted-foreground">
            <p>{t('singleAccount.behavior')}</p>
            <p>{t('singleAccount.scope')}</p>
          </div>
        </details>
      )}
      <ActiveLimitField limit={limit} checked={checked} disabled={disabled} />
      <RunningAccounts saved={saved} limit={limit.saved} />
    </div>
  );
}

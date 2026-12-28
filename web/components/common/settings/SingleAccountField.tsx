'use client';

import {useEffect, useId, useState} from 'react';
import {ChevronDown, CircleCheck, CircleDashed, CirclePause, Clock3, KeyRound, type LucideIcon} from 'lucide-react';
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
type Snapshot = 'checking' | 'waiting' | 'unsupported' | 'offline' | Runtime;

function snapshot(data: UpstreamStatus): Snapshot {
  if (data?.connected !== true) return 'offline';
  const runtime = data.single_account;
  if (!runtime || typeof runtime.enabled !== 'boolean') return 'unsupported';
  if (!runtime.enabled) return 'waiting';
  for (const slot of [runtime.cn, runtime.global]) {
    if (typeof slot?.state !== 'string' || !Object.hasOwn(icons, slot.state)) return 'offline';
  }
  return runtime;
}

function AccountSlot({realm, slot}: {realm: 'cn' | 'global'; slot: SingleAccountSlot}) {
  const {t, locale} = useI18n();
  const Icon = icons[slot.state];
  const uid = typeof slot.uid === 'string' ? slot.uid.trim().slice(0, 8) : '';
  const until = typeof slot.until === 'string' ? Date.parse(slot.until) : NaN;
  const showTime = slot.state === 'cooling' && Number.isFinite(until) && until > Date.now();
  return (
    <div className="flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-1 rounded-xl bg-muted/60 px-3 py-2">
      <dt className="flex flex-wrap items-baseline gap-x-2 font-medium">
        {t(`realm.${realm}`)}
        {uid && <bdi className="font-mono text-muted-foreground">{uid}</bdi>}
      </dt>
      <dd className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <span className="inline-flex items-center gap-1.5">
          <Icon aria-hidden className={`size-3.5 shrink-0 ${slot.state === 'ready' ? 'text-chart-2' : slot.state === 'reauth' ? 'text-destructive' : 'text-muted-foreground'}`} />
          {t(`singleAccount.${slot.state}`)}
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

/** 只在配置已保存开启时挂载。等待重载时短暂加快确认，后台标签页暂停。 */
function RunningAccounts() {
  const {t} = useI18n();
  const [current, setCurrent] = useState<Snapshot>('checking');
  useEffect(() => {
    let alive = true;
    let reading = false;
    let attempts = 0;
    let timer: number | undefined;
    const read = async () => {
      window.clearTimeout(timer);
      if (document.hidden || reading || !alive) return;
      reading = true;
      let next: Snapshot;
      try {
        next = snapshot(await upstreamApi.status());
      } catch {
        next = 'offline';
      }
      reading = false;
      if (!alive || document.hidden) return;
      setCurrent(next);
      attempts = next === 'waiting' ? attempts + 1 : 0;
      timer = window.setTimeout(read, attempts > 0 && attempts < 5 ? 3000 : 15000);
    };
    document.addEventListener('visibilitychange', read);
    void read();
    return () => {
      alive = false;
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', read);
    };
  }, []);

  return (
    <div role="status" className="mt-3 text-xs leading-5">
      {typeof current === 'string' ? (
        <p className="text-muted-foreground">{t(`singleAccount.${current}`)}</p>
      ) : (
        <dl className="grid gap-2 md:grid-cols-2">
          <AccountSlot realm="cn" slot={current.cn} />
          <AccountSlot realm="global" slot={current.global} />
        </dl>
      )}
    </div>
  );
}

export function SingleAccountField({label, description, checked, saved, disabled, onCheckedChange}: Props) {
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
      {checked !== saved && <p className="mt-2 font-medium">{t(checked ? 'singleAccount.saveToEnable' : 'singleAccount.saveToDisable')}</p>}
      {saved && <RunningAccounts />}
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
    </div>
  );
}

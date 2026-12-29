'use client';

import {useEffect, useState} from 'react';
import {ArrowDownLeft, ArrowUpRight, ChevronLeft, ChevronRight, ListOrdered, LoaderCircle, RefreshCw} from 'lucide-react';
import {accountApi, type AccountCreditFlow} from '@/lib/api';
import {fmtCreditDetail} from '@/lib/format';
import {useT} from '@/lib/i18n/provider';
import type {Account} from '@/lib/types';
import {Button} from '@/components/ui/button';
import {
  Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle,
} from '@/components/animate-ui/radix/dialog';

type Props = {
  account: Account;
  revision: string;
  upstreamId: number | null;
  trigger: HTMLButtonElement;
  onClose: () => void;
};

type Query = {day?: string; page: number};

// 只对日历日期做运算。服务器与浏览器可能不在同一时区。
function shiftDay(day: string, delta: number) {
  const date = new Date(day + 'T00:00:00Z');
  date.setUTCDate(date.getUTCDate() + delta);
  return date.toISOString().slice(0, 10);
}

function signed(value: number) {
  const amount = Number(value.toFixed(8));
  return (amount > 0 ? '+' : amount < 0 ? '−' : '') + fmtCreditDetail(Math.abs(amount));
}

export function AccountCreditFlowDialog({account, revision, upstreamId, trigger, onClose}: Props) {
  const t = useT();
  const [query, setQuery] = useState<Query>({page: 1});
  const [today, setToday] = useState('');
  const [data, setData] = useState<AccountCreditFlow | null>(null);
  const [error, setError] = useState<'changed' | 'failed' | null>(null);

  useEffect(() => {
    const request = new AbortController();
    const {signal} = request;
    accountApi.creditFlow(account.file, upstreamId, revision, query.day, query.page, signal).then(result => {
      if (signal.aborted) return;
      if (result.day !== (query.day ?? result.today) || result.page !== query.page ||
          !/^\d{4}-\d{2}-\d{2}$/.test(result.day) || !Array.isArray(result.items)) {
        setError('failed');
        return;
      }
      setToday(result.today);
      setData(result);
    }).catch(reason => {
      if (signal.aborted) return;
      const status = reason?.response?.status;
      setError(status === 409 || status === 404 ? 'changed' : 'failed');
    });
    return () => request.abort();
  }, [account.file, upstreamId, revision, query]);

  function read(day?: string, page = 1) {
    setError(null);
    setData(null);
    setQuery({day, page});
  }

  const day = query.day ?? today;
  const pages = data ? Math.ceil(data.total / data.page_size) : 0;
  const loading = !data && !error;
  return (
    <Dialog open onOpenChange={open => { if (!open) onClose(); }}>
      <DialogContent className="flex h-[min(44rem,calc(100dvh-2rem))] max-w-xl flex-col overflow-y-auto"
        onCloseAutoFocus={event => {
          if (trigger.isConnected) { event.preventDefault(); trigger.focus(); }
        }}>
        <DialogHeader className="relative shrink-0 gap-0.5 px-4 pb-3 pe-20 sm:px-6 sm:pe-20">
          <DialogTitle>{t('creditFlow.title')}</DialogTitle>
          <DialogDescription className="flex min-w-0 items-center gap-2">
            <bdi className="truncate font-medium text-foreground">{account.nickname || account.uid}</bdi>
            <span className="shrink-0">{t('creditFlow.serverTime')}</span>
          </DialogDescription>
          <Button type="button" variant="ghost" size="icon" className="absolute end-11 top-2.5 size-7 rounded-md text-muted-foreground"
            aria-label={t('common.refresh')} disabled={loading} onClick={() => read(query.day, query.page)}>
            <RefreshCw aria-hidden className="size-3.5" />
          </Button>
        </DialogHeader>
        <div className="flex shrink-0 flex-wrap items-center gap-1 px-4 pb-3 sm:px-6">
          <div className="flex min-w-0 items-center rounded-xl border bg-background">
            <Button type="button" variant="ghost" size="icon" className="size-8 rounded-xl"
              aria-label={t('creditFlow.prevDay')} disabled={!day || day <= '1970-01-01'}
              onClick={() => read(shiftDay(day, -1))}>
              <ChevronLeft aria-hidden className="size-4" />
            </Button>
            <input type="date" value={day} max={today} min="1970-01-01" disabled={!today}
              aria-label={t('creditFlow.date')}
              className="h-8 min-w-0 bg-transparent px-1 text-xs font-medium tabular-nums focus-visible:outline-ring dark:[color-scheme:dark]"
              onChange={event => {
                const value = event.currentTarget.value;
                if (value && event.currentTarget.validity.valid && value !== day) read(value);
              }} />
            <Button type="button" variant="ghost" size="icon" className="size-8 rounded-xl"
              aria-label={t('creditFlow.nextDay')} disabled={!today || day >= today}
              onClick={() => read(shiftDay(day, 1))}>
              <ChevronRight aria-hidden className="size-4" />
            </Button>
          </div>
          <Button type="button" variant="ghost" size="sm" className="h-8 px-2 text-xs"
            onClick={() => read()}>{t('creditFlow.today')}</Button>
        </div>
        <div key={`${day}-${query.page}`} className="min-h-24 flex-1 overflow-y-auto overscroll-contain px-4 pb-4 sm:px-6 sm:pb-5"
          aria-live="polite" aria-busy={loading}>
          {loading ? (
            <div role="status" className="flex min-h-40 items-center justify-center gap-2 text-sm text-muted-foreground">
              <LoaderCircle aria-hidden className="size-4 motion-safe:animate-spin" />
              {t('common.loading')}
            </div>
          ) : error ? (
            <div role="alert" className="grid min-h-40 place-content-center justify-items-center gap-3 text-sm">
              <p>{t(`creditFlow.${error}`)}</p>
              {error === 'failed' && (
                <Button type="button" variant="outline" size="sm" onClick={() => read(query.day, query.page)}>
                  {t('state.retry')}
                </Button>
              )}
            </div>
          ) : data && (
            <>
              <dl className="grid gap-1.5 rounded-xl bg-muted/60 p-3 tabular-nums sm:grid-cols-3 sm:gap-0 sm:divide-x sm:px-0">
                {(['income', 'expense', 'net'] as const).map(key => (
                  <div key={key} className="flex min-w-0 items-center justify-between gap-2 sm:flex-col sm:gap-1 sm:px-2">
                    <dt className="shrink-0 text-xs text-muted-foreground">{t(`creditFlow.${key}`)}</dt>
                    <dd className="break-all text-end text-sm font-semibold tracking-tight sm:text-center sm:text-lg">
                      {key === 'net' ? signed(data.net) : fmtCreditDetail(data[key])}
                    </dd>
                  </div>
                ))}
              </dl>
              <div className="mt-3 space-y-1 text-xs leading-5 text-muted-foreground">
                <p>{t('creditFlow.scope')}</p>
                {data.missing_credit > 0 && <p>{t('creditFlow.missing', {n: data.missing_credit})}</p>}
                {data.ambiguous && <p>{t('creditFlow.ambiguous')}</p>}
              </div>
              {data.items.length ? (
                <ul className="mt-3 divide-y border-t text-sm" aria-label={t('creditFlow.trigger')}>
                  {data.items.map((item, index) => {
                    const income = item.kind === 'income';
                    const Icon = income ? ArrowDownLeft : ArrowUpRight;
                    return (
                      <li key={`${item.ts}-${index}`} className="flex items-center gap-2 py-2.5 sm:gap-3">
                        <span className={`grid size-7 shrink-0 place-items-center rounded-full ${income
                          ? 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-300' : 'bg-muted text-muted-foreground'}`}>
                          <Icon aria-hidden className="size-4" />
                        </span>
                        <div className="min-w-0 flex-1">
                          <div className="line-clamp-2 font-medium [overflow-wrap:anywhere]" title={item.model || undefined}>
                            {income ? t('creditFlow.deposit') : item.model || t('creditFlow.request')}
                          </div>
                          <time className="text-xs tabular-nums text-muted-foreground">{item.time}</time>
                        </div>
                        <span className={`max-w-[44%] break-all text-end font-medium tabular-nums ${income
                          ? 'text-emerald-700 dark:text-emerald-300' : ''}`}>
                          {item.credits == null ? t('creditFlow.unknown') : signed(income ? item.credits : -item.credits)}
                        </span>
                      </li>
                    );
                  })}
                </ul>
              ) : (
                <div className="grid min-h-28 place-content-center justify-items-center gap-2 text-sm text-muted-foreground">
                  <ListOrdered aria-hidden className="size-5" />
                  {t('creditFlow.empty')}
                </div>
              )}
            </>
          )}
        </div>
        {data && (pages > 1 || data.page > 1) && (
          <div className="flex shrink-0 items-center justify-end gap-2 border-t px-4 py-2 text-xs tabular-nums sm:px-6">
            <span className="me-auto text-muted-foreground">{t('creditFlow.total', {n: data.total})}</span>
            <Button type="button" variant="ghost" size="icon" className="size-8"
              aria-label={t('common.previousPage')} disabled={data.page <= 1}
              onClick={() => read(data.day, data.page - 1)}><ChevronLeft aria-hidden className="size-4" /></Button>
            <span>{data.page} / {pages || 1}</span>
            <Button type="button" variant="ghost" size="icon" className="size-8"
              aria-label={t('common.nextPage')} disabled={data.page >= pages}
              onClick={() => read(data.day, data.page + 1)}><ChevronRight aria-hidden className="size-4" /></Button>
          </div>
        )}
      </DialogContent>
    </Dialog>
  );
}

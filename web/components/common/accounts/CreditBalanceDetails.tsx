'use client';

import {useId, useRef, useState, type ReactNode} from 'react';
import {ChevronDown, X} from 'lucide-react';
import {Dialog, DialogContent, DialogTitle} from '@/components/animate-ui/radix/dialog';
import {Popover, PopoverContent, PopoverTrigger} from '@/components/ui/popover';
import {upcomingExpiries} from '@/lib/dashboard-credits';
import {fmtCreditAmount, fmtCreditDetail, fmtDateTime} from '@/lib/format';
import {useT} from '@/lib/i18n/provider';
import type {CreditsMeta} from '@/lib/types';
import {useNow} from '@/lib/use-now';

const sources = [
  ['plan_base', 'bg-sky-600 dark:bg-sky-400'],
  ['plan_bonus', 'bg-teal-600 dark:bg-teal-400'],
  ['addon', 'bg-violet-500 dark:bg-violet-400'],
  ['benefit', 'bg-amber-500 dark:bg-amber-400'],
  ['model_exclusive', 'bg-rose-500 dark:bg-rose-400'],
] as const;

type Details = Pick<CreditsMeta, 'credit_breakdown' | 'credit_checked_at' | 'expiries'>;
type Props = {
  value: number;
  meta?: Details;
  history?: boolean;
  children: ReactNode;
};

function amount(n: unknown): n is number {
  return typeof n === 'number' && Number.isFinite(n) && n >= 0;
}

export function CreditBalanceDetails({value, meta, history, children}: Props) {
  const t = useT();
  const id = useId();
  const trigger = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState<'popover' | 'dialog' | null>(null);
  if (!meta || !(amount(meta.credit_checked_at) && meta.credit_checked_at > 0)) return children;

  function show(visible: boolean) {
    if (!visible) return setOpen(null);
    // 触屏和矮窗口用完整对话框，避免余额行把明细挤在狭小的半屏内。
    setOpen(window.matchMedia?.('(max-width: 767px), (max-height: 640px)').matches ? 'dialog' : 'popover');
  }

  function restoreFocus(event: Event) {
    if (!trigger.current?.isConnected) return;
    event.preventDefault();
    trigger.current.focus({preventScroll: true});
  }

  return (
    <Popover open={open === 'popover'} onOpenChange={show}>
      <PopoverTrigger asChild>
        <button type="button" ref={trigger} aria-expanded={!!open}
          className="inline-flex min-h-7 min-w-0 max-w-full items-center gap-0.5 rounded-md text-start hover:bg-muted focus-visible:outline-2 focus-visible:outline-ring"
          aria-label={t('accounts.creditDetails.open', {value: fmtCreditDetail(value)})}>
          {children}
          <ChevronDown aria-hidden className="size-3 shrink-0 text-muted-foreground" />
        </button>
      </PopoverTrigger>
      {open === 'dialog' && (
        <Dialog open onOpenChange={show}>
          <DialogContent onCloseAutoFocus={restoreFocus} aria-describedby={undefined}
            className="flex max-w-sm flex-col">
            <DialogTitle className="shrink-0 px-4 pt-4 pe-12 pb-2 text-sm">{t('accounts.creditDetails.title')}</DialogTitle>
            <div className="min-h-0 overflow-y-auto overscroll-contain">
              <Breakdown value={value} meta={meta} history={history} />
            </div>
          </DialogContent>
        </Dialog>
      )}
      {open === 'popover' && (
        <PopoverContent align="start" sideOffset={6} collisionPadding={12} aria-labelledby={id}
          onCloseAutoFocus={event => { if (!event.defaultPrevented && document.activeElement === document.body) restoreFocus(event); }}
          className="max-h-[var(--radix-popover-content-available-height)] w-[min(22rem,calc(100vw-1.5rem))] overflow-y-auto overscroll-contain rounded-2xl p-0 shadow-lg">
          <div className="flex items-center justify-between gap-2 ps-4 pe-2 pt-2">
            <h3 id={id} className="text-sm font-semibold">{t('accounts.creditDetails.title')}</h3>
            <button type="button" onClick={() => setOpen(null)} aria-label={t('common.close')}
              className="grid size-8 place-items-center rounded-full text-muted-foreground hover:bg-muted hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring">
              <X aria-hidden className="size-4" />
            </button>
          </div>
          <Breakdown value={value} meta={meta} history={history} />
        </PopoverContent>
      )}
    </Popover>
  );
}

function Breakdown({value, meta, history}: {value: number; meta: Details; history?: boolean}) {
  const t = useT();
  const now = useNow(1000);
  const detail = meta.credit_breakdown;
  const rows = sources.flatMap(([kind, color]) => {
    const n = detail?.[kind];
    return amount(n) ? [{kind, color, n}] : [];
  });
  // 分组是对总额的拆解，不能再加通用余额或冻结额。没有完整分组时不画占比。
  const parts = rows.filter(row => row.n > 0);
  const showBar = value > 0 && Math.round(rows.reduce((sum, row) => sum + row.n, 0) * 1e8) === Math.round(value * 1e8);
  const next = upcomingExpiries(meta.expiries ?? [], now / 1000).sort((a, b) => a.at - b.at)[0];

  return (
    <div className="space-y-3 px-4 pt-1 pb-4 text-xs tabular-nums [overflow-wrap:anywhere]">
      <div>
        <div className="text-muted-foreground">{t(history ? 'accounts.creditDetails.previous' : 'accounts.creditDetails.balance')}</div>
        <div className="mt-1 text-2xl font-semibold tracking-tight">{fmtCreditDetail(value)}</div>
      </div>
      {detail && amount(detail.general) ? (
        <div className="space-y-3">
          <dl className="grid grid-cols-2 gap-3 rounded-xl bg-muted/60 px-3 py-2.5">
            <div>
              <dt className="text-muted-foreground">{t('accounts.creditDetails.general')}</dt>
              <dd className="mt-1 font-semibold">{fmtCreditDetail(detail.general)}</dd>
            </div>
            <div className="border-s ps-3">
              <dt className="text-muted-foreground">{t('accounts.creditDetails.frozen')}</dt>
              <dd className="mt-1 font-semibold">
                {amount(detail.frozen) ? fmtCreditDetail(detail.frozen) : t('accounts.creditDetails.notProvided')}
              </dd>
            </div>
          </dl>
          {rows.length > 0 && (
            <div className="space-y-2">
              <h4 className="font-medium">{t('accounts.creditDetails.sources')}</h4>
              {showBar && (
                <div aria-hidden className="flex h-1.5 gap-0.5 overflow-hidden rounded-full">
                  {parts.map(({kind, color, n}) => (
                    <span key={kind} className={color} style={{width: (n / value * 100) + '%'}} />
                  ))}
                </div>
              )}
              <dl className="space-y-2">
                {rows.map(({kind, color, n}) => (
                  <div key={kind} className="flex items-center justify-between gap-3">
                    <dt className="flex items-center gap-2 text-muted-foreground">
                      <span aria-hidden className={'size-2 shrink-0 rounded-full ' + color} />
                      {t(`accounts.creditDetails.${kind}`)}
                    </dt>
                    <dd className="text-end font-medium">{fmtCreditDetail(n)}</dd>
                  </div>
                ))}
              </dl>
            </div>
          )}
          {amount(detail.model_exclusive) && detail.model_exclusive > 0 &&
            <p className="leading-5 text-muted-foreground">{t('accounts.creditDetails.exclusiveHint')}</p>}
        </div>
      ) : <p className="leading-5 text-muted-foreground">{t('accounts.creditDetails.unconfirmed')}</p>}
      <dl className="space-y-1.5 border-t pt-3 leading-5 text-muted-foreground">
        {next && (
          <div className="flex flex-wrap justify-between gap-x-2">
            <dt>{t('accounts.creditDetails.next', {value: fmtCreditAmount(next.amount)})}</dt>
            <dd>{fmtDateTime(next.at)}</dd>
          </div>
        )}
        <div className="flex flex-wrap justify-between gap-x-2">
          <dt>{t('accounts.creditDetails.checked')}</dt>
          <dd>{fmtDateTime(meta.credit_checked_at)}</dd>
        </div>
      </dl>
    </div>
  );
}

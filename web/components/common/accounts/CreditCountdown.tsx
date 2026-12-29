'use client';

import {useId, useState} from 'react';
import {ChevronDown, X} from 'lucide-react';
import {Popover, PopoverContent, PopoverTrigger} from '@/components/ui/popover';
import {useT} from '@/lib/i18n/provider';
import {fmtCreditAmount, fmtCreditDetail, fmtDate, fmtDateTime} from '@/lib/format';
import {useNow} from '@/lib/use-now';
import type {CreditExpiry} from '@/lib/types';
import {groupExpiriesByDay} from '@/lib/display-prefs';
import {upcomingExpiries} from '@/lib/dashboard-credits';

type Props = {
  expiries?: CreditExpiry[] | null;
  dailyGroup: boolean;
  // 账号角标一直显示最近一天的合计（#434），仪表盘角标跟随偏好。
  badgeByDay?: boolean;
};

export function CreditCountdown({expiries, dailyGroup, badgeByDay = true}: Props) {
  if (!Array.isArray(expiries) || !expiries.length) return null;
  return <Countdown items={expiries} dailyGroup={dailyGroup} badgeByDay={badgeByDay} />;
}

function Countdown({items, dailyGroup, badgeByDay}: {
  items: CreditExpiry[]; dailyGroup: boolean; badgeByDay: boolean;
}) {
  const t = useT();
  const id = useId();
  const [open, setOpen] = useState(false);
  const [breakdown, setBreakdown] = useState(false);
  // 先逐包排除已失效的部分。不能把日合计当成一笔在当天最早的时刻全部作废。
  const now = Math.floor(Date.now() / 1000);
  const expiries = upcomingExpiries(items, now);
  const days = groupExpiriesByDay(expiries);
  const next = badgeByDay ? days[0] : expiries[0];
  useNow(next && next.at - now < 120 ? 1000 : 60_000);
  if (!next) return null;

  const left = next.at - now;
  // 三档紧迫度：1 天内红 → 7 天内琥珀 → 更远常规色。
  // 分档的意义在于「一眼看出哪笔该先花掉」；全列都染成暖色就等于没有优先级。
  const cls =
    left < 86400
      ? 'bg-red-500/15 text-red-600 dark:text-red-400'
      : left < 7 * 86400
        ? 'bg-amber-500/15 text-amber-600 dark:text-amber-400'
        : 'bg-muted text-muted-foreground';

  const total = expiries.reduce((sum, e) => sum + e.amount, 0);
  const title = t('credit.expiryTipTitle', {total: fmtCreditAmount(total)});
  const tip = dailyGroup ? days : expiries;
  const note = t('credit.expiryTipNote', {time: fmtDateTime(next.at)});
  // 短列表可直接悬停阅读。触屏和长列表都能点击查看完整的可滚动明细。
  const preview = tip.slice(0, 12).map(e =>
    `${fmtCreditAmount(e.amount)} · ${dailyGroup ? fmtDate(e.at) : fmtDateTime(e.at)}`);
  if (tip.length > preview.length) preview.push('…');
  const grouped = dailyGroup && !breakdown;

  return (
    <Popover open={open} onOpenChange={value => { setOpen(value); setBreakdown(false); }}>
      <PopoverTrigger asChild>
        <button type="button"
          className={`inline-block min-h-6 min-w-0 max-w-full rounded-xl px-1.5 py-0.5 text-start text-[11px] font-medium leading-4 tabular-nums whitespace-normal [overflow-wrap:anywhere] hover:ring-1 hover:ring-current focus-visible:outline-2 focus-visible:outline-ring ${cls}`}
          title={[title, ...preview, '', note].join('\n')}
        >
          {fmtCreditAmount(next.amount)} · {countdownText(t, left)}
          <ChevronDown aria-hidden className="ms-0.5 inline-block size-3" />
        </button>
      </PopoverTrigger>
      {open && (
        <PopoverContent align="start" sideOffset={6} collisionPadding={12} aria-labelledby={id}
          className="flex max-h-[var(--radix-popover-content-available-height)] w-[min(21rem,calc(100vw-2rem))] flex-col gap-2 overflow-auto p-3">
          <div className="flex items-center justify-between gap-2">
            <h3 id={id} className="min-w-0 text-sm font-semibold tabular-nums [overflow-wrap:anywhere]"
              title={fmtCreditDetail(total)}>{title}</h3>
            <button type="button" aria-label={t('common.close')} onClick={() => setOpen(false)}
              className="grid size-7 shrink-0 place-items-center rounded-md text-muted-foreground hover:bg-muted">
              <X aria-hidden className="size-4" />
            </button>
          </div>
          <p className="text-xs leading-5 text-muted-foreground">{note}</p>
          {dailyGroup && (
            <div className="grid grid-cols-2 rounded-lg bg-muted p-1">
              {(['expiryByDay', 'expiryByBatch'] as const).map((key, i) => (
                <button key={key} type="button" aria-pressed={breakdown === (i === 1)}
                  className="min-h-7 rounded-md px-1 text-xs font-medium text-muted-foreground aria-pressed:bg-background aria-pressed:text-foreground aria-pressed:shadow-sm"
                  onClick={() => setBreakdown(i === 1)}>
                  {t(`credit.${key}`)}
                </button>
              ))}
            </div>
          )}
          <ul className="max-h-[min(48dvh,20rem)] min-h-16 divide-y divide-border/60 overflow-y-auto overscroll-contain pe-1 text-xs tabular-nums">
            {(grouped ? days : expiries).map((e, index) => (
              <li key={`${e.at}:${index}`} className="flex items-center justify-between gap-2 py-2">
                <span className="min-w-0 text-muted-foreground [overflow-wrap:anywhere]">
                  {grouped ? fmtDate(e.at) : fmtDateTime(e.at)}
                </span>
                <span className="min-w-0 text-end font-medium [overflow-wrap:anywhere]"
                  title={fmtCreditDetail(e.amount)}>{fmtCreditAmount(e.amount)}</span>
              </li>
            ))}
          </ul>
        </PopoverContent>
      )}
    </Popover>
  );
}

/**
 * 倒计时文案。**向下取整**：倒计时说「还有 5.8 小时」不如「还有 5 小时」干脆，
 * 精确时刻由悬停提示里的日期承担。取整方向也是刻意的——宁可让用户以为时间更少，
 * 也不能多报，否则用户按「还有 5 小时」安排任务，实际只剩 4 小时多就作废了。
 *
 * 文案自带「后过期」：单元格里只有一个数字的话看不出在数什么。
 */
function countdownText(t: ReturnType<typeof useT>, left: number): string {
  if (left <= 0) return t('credit.expired');
  if (left < 60) return t('credit.expiring');
  if (left < 3600) {
    const n = Math.floor(left / 60);
    return t('credit.expiresInMinutes', {count: n, n});
  }
  if (left < 86400) {
    const n = Math.floor(left / 3600);
    return t('credit.expiresInHours', {count: n, n});
  }
  const n = Math.floor(left / 86400);
  return t('credit.expiresInDays', {count: n, n});
}

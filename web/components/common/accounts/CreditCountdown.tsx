'use client';

import {useT} from '@/lib/i18n/provider';
import {fmtDateTime, fmtNumber} from '@/lib/format';
import {useNow} from '@/lib/use-now';
import type {CreditExpiry} from '@/lib/types';
import {groupExpiriesByDay} from '@/lib/display-prefs';
import {upcomingExpiries} from '@/lib/dashboard-credits';

/**
 * 积分到期倒计时。
 *
 * 为什么要做：积分按套餐分批过期（CycleEndTime），过期即作废。面板此前只显示
 * 余额合计，用户看不到「这笔钱什么时候没」，于是常有积分白白过期。上游选号时
 * 会把快过期的号排前面去优先消耗，但那解决不了「总量用不完」的情况——最终还是
 * 得让用户看得见到期时间。
 *
 * 只显示**最近一个**到期套餐的倒计时（列表由后端按到期时间升序给出），全部套餐
 * 明细放在悬停提示里：单元格里塞不下多行，而用户最需要知道的正是「最近的那笔
 * 还有多久」。
 *
 * 角标里**必须带上那笔的额度**，不能只写时间。积分是按套餐分批过期的，总额旁边
 * 只挂一个「8 天后到期」会被读成「这些积分全都 8 天后到期」——而更常见的情况是
 * 只有其中一小笔到期、大头还在后面。带上额度才读得出「总额里有多少马上要没」，
 * 悬停里也有逐笔明细与合计可对账。
 *
 * 颜色按紧迫度分档，让快到期的自己跳出来，而不是等用户逐个去算。
 */
export function CreditCountdown({expiries}: {expiries?: CreditExpiry[] | null}) {
  // 没有套餐明细时连共享时钟也不订阅。
  if (!Array.isArray(expiries) || !expiries.length) return null;
  return <Countdown items={expiries} />;
}

function Countdown({items}: {items: CreditExpiry[]}) {
  const t = useT();
  // 同一天内也会先后到期。先剔除已作废的每一笔，再按本地自然日合计（#434）。
  // 换一批套餐时要按渲染时刻判断，不能沿用上次分钟级时钟的旧时间。
  const now = Math.floor(Date.now() / 1000);
  const expiries = upcomingExpiries(items, now);
  const next = groupExpiriesByDay(expiries)[0];
  // 订阅共享时钟。提前一分钟切到秒级，确保最后一分钟内能准时切换。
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

  return (
    <span
      className={`rounded-full px-1.5 py-0.5 text-[10px] leading-3 tabular-nums ${cls}`}
      title={expiryTitle(t, expiries)}
    >
      {/* 额度在前、时间在后：读作「这么多，还有这么久到期」。反过来只写时间的话
          会被当成整列总额的到期时间（见文件头注释）。 */}
      {fmtNumber(next.amount)} · {countdownText(t, left)}
    </span>
  );
}

/** 悬停时逐包列出仍然有效的额度与到期时刻，便于与账单核对。 */
function expiryTitle(t: ReturnType<typeof useT>, all: CreditExpiry[]) {
  const lines = all.map((e) => `${fmtNumber(e.amount)} · ${fmtDateTime(e.at)}`);
  const total = all.reduce((sum, e) => sum + e.amount, 0);
  return [
    t('credit.expiryTipTitle', {total: fmtNumber(total)}),
    ...lines,
    '',
    t('credit.expiryTipNote'),
  ].join('\n');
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

import type {t as translate} from './i18n';

type CheckinCounts = {
  total: number;
  succeeded: number;
  already?: number;
  skipped?: number;
  inactive?: number;
  skip_tasks?: number;
  unconfirmed?: number;
  groups?: string;
};

/**
 * “立即执行”沿用服务端汇总文案。只认带未确认计数的完整模板，保留分组明细。
 * 其他任务和未知格式继续按服务端的 ok 和原始说明展示。
 */
export function dailyCheckinCounts(message: string): CheckinCounts | null {
  const match = /^签到 (\d+)\/(\d+) 成功(?:（(\d+) 个今日已签）)?(?:（(.+)）)?（([1-9]\d*) 个未确认，未提交签到）$/.exec(message);
  if (!match) return null;
  const [, succeeded, total, already, groups, unconfirmed] = match;
  return {succeeded: Number(succeeded), total: Number(total), already: Number(already || 0),
    groups, unconfirmed: Number(unconfirmed)};
}

/** 批量签到和计划手动执行共用。未确认活动时没有提交签到，不计入成功或失败。 */
export function checkinNotice(r: CheckinCounts, t: typeof translate) {
  const {total, succeeded, already = 0, skipped = 0, inactive = 0, skip_tasks = 0, unconfirmed = 0} = r;
  const failed = total - succeeded;
  const counts = {ok: succeeded, total};
  const pending = unconfirmed > 0 ? t('accounts.checkinUnconfirmed', {count: unconfirmed, n: unconfirmed}) : '';
  const notes = [
    skipped > 0 ? t('accounts.checkinSkippedNote', {skipped}) : '',
    inactive > 0 ? t('accounts.checkinInactiveNote', {inactive}) : '',
    skip_tasks > 0 ? t('accounts.checkinSkipTasksNote', {n: skip_tasks}) : '',
    already > 0 && (total > 0 || pending) ? t('accounts.checkinAlreadyNote', {n: already}) : '',
    r.groups,
  ];
  const detail = (...parts: string[]) => [...parts, ...notes].filter(Boolean).join(' ') || undefined;
  if (failed > 0) {
    return {level: 'warn', title: t('accounts.checkinPartial', {failed}),
      detail: detail(t('accounts.checkinPartialDetail', counts), pending)} as const;
  }
  if (pending) {
    return {level: 'info', title: pending,
      detail: detail(total > 0 ? t('accounts.checkinAllDoneDetail', counts) : '')} as const;
  }
  if (total > 0) {
    return {level: 'ok', title: t('accounts.checkinAllDone'),
      detail: detail(t('accounts.checkinAllDoneDetail', counts))} as const;
  }
  if (already > 0) {
    return {level: 'ok', title: t('accounts.checkinNothingPending'),
      detail: detail(t('accounts.checkinNothingPendingDetail', {n: already}))} as const;
  }
  return {level: 'info', title: t('accounts.noCheckinTargets'), detail: detail()} as const;
}

import type {CreditQueuePlan} from './types';

export const QUEUE_LIMITS = {
  slots: [1, 50],
  threshold: [0, 1_000_000],
  interval_minutes: [1, 1440],
} as const;
export type QueueField = keyof typeof QUEUE_LIMITS;
export const QUEUE_FIELDS = Object.keys(QUEUE_LIMITS) as QueueField[];
export type QueueDraft = Pick<CreditQueuePlan, 'enabled' | 'revision'> & Record<QueueField, string>;

const balanceReasons = [
  'schema', 'group_mismatch', 'identity', 'incomplete', 'amount', 'unverified', 'timeout', 'unavailable', 'stale',
] as const;

/** 老记录只有总数。不把未识别的字段当成文案，也不展示和总数矛盾的分类。 */
export function queueUnknownReasons(reasons: Record<string, number> | undefined, total: number) {
  if (!reasons || typeof reasons !== 'object' || Array.isArray(reasons)
      || !Number.isSafeInteger(total) || total <= 0) return [];
  const counts = balanceReasons.flatMap(reason => {
    const count = reasons[reason];
    return Object.hasOwn(reasons, reason) && Number.isSafeInteger(count) && count > 0 ? [{reason, count}] : [];
  });
  if (counts.length !== Object.keys(reasons).length || counts.reduce((sum, entry) => sum + entry.count, 0) !== total) return [];
  return counts.sort((a, b) => b.count - a.count);
}

export function queueDraft(plan: CreditQueuePlan): QueueDraft {
  return {
    enabled: plan.enabled,
    revision: plan.revision,
    slots: String(plan.slots),
    threshold: String(plan.threshold),
    interval_minutes: String(plan.interval_minutes),
  };
}

export function queueFieldValid(key: QueueField, value: string): boolean {
  const [min, max] = QUEUE_LIMITS[key];
  return /^\d+$/.test(value) && Number(value) >= min && Number(value) <= max;
}

export function queueSubmission(saved: CreditQueuePlan, draft: QueueDraft): CreditQueuePlan | null {
  if (draft.revision !== saved.revision) return null;
  // 关闭必须始终可保存，即使用户刚刚把某个数字框清空。
  if (!draft.enabled) return {...saved, enabled: false};
  if (!QUEUE_FIELDS.every((key) => queueFieldValid(key, draft[key]))) return null;
  return {
    ...draft,
    slots: Number(draft.slots),
    threshold: Number(draft.threshold),
    interval_minutes: Number(draft.interval_minutes),
  };
}

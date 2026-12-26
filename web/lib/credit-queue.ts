import type {CreditQueuePlan} from './types';

export const QUEUE_LIMITS = {
  slots: [1, 50],
  threshold: [0, 1_000_000],
  interval_minutes: [1, 1440],
} as const;
export type QueueField = keyof typeof QUEUE_LIMITS;
export const QUEUE_FIELDS = Object.keys(QUEUE_LIMITS) as QueueField[];
export type QueueDraft = Pick<CreditQueuePlan, 'enabled' | 'revision'> & Record<QueueField, string>;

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

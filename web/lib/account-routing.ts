/**
 * Account routing orchestration pure helpers (zero runtime imports; Node testable).
 *
 * Mirrors CPA-style priority tiers for accounts themselves: higher priority
 * layers are preferred, members inside a layer are selected with existing
 * weight multipliers, and sticky sessions move away when the bound account is
 * unavailable or below the active layer.
 */
export type AccountRoutingStrategy = 'round_robin' | 'weighted_round_robin' | 'priority_fill';
export type AccountRoutingFailover = 'fail_closed' | 'tier_fallback';
export type AccountRoutingEditorMode = 'classic' | 'routing';

export const ACCOUNT_ROUTING_STORAGE_KEY = 'wb.account-routing-editor-mode';
export const ACCOUNT_PRIORITY_BOUNDS = {min: -1000, max: 1000} as const;
export const ACCOUNT_WEIGHT_BOUNDS = {min: 0.1, max: 100} as const;
export const ACCOUNT_PRIORITY_LEVELS = [0, -20, -30] as const;

/**
 * 上/下移一层时使用的目标层级（与渲染层级一致）：固定层级 0/-20/-30 始终
 * 可落位，成员/草稿里已存在的自定义层级也参与相邻步进；只有越过可见层级
 * 边界时才合成新的 ±10 层级。没有自定义层级时保持固定层级的原语义。
 */
function stepTargetPriority(
  current: number,
  direction: 'up' | 'down',
  draft: Record<string, number> = {},
  members: readonly AccountRoutingMember[] = [],
): number | null {
  const visible = new Set<number>([...ACCOUNT_PRIORITY_LEVELS, clampAccountPriority(current)]);
  // 渲染层级按“生效优先级”（草稿优先于已保存成员值）计算；不能把成员旧值
  // 也并入可见层级，否则最后一个成员移走后的自定义层会变成幽灵层。
  const memberFiles = new Set<string>();
  for (const member of members) {
    memberFiles.add(member.file);
    const effective = draft[member.file] !== undefined
      ? draft[member.file] : member.priority;
    visible.add(clampAccountPriority(effective));
  }
  for (const [file, value] of Object.entries(draft)) {
    if (memberFiles.has(file)) {
      visible.add(clampAccountPriority(value));
    }
  }
  const levels = [...visible].sort((a, b) => b - a);
  const topFixed = Math.max(...ACCOUNT_PRIORITY_LEVELS);
  if (direction === 'up') {
    const higher = levels.filter((p) => p > current);
    if (higher.length > 0) return higher[higher.length - 1];
    // 顶部即是固定 0 层且没有自定义更高层时不再上移；自定义正优先级（如 50）
    // 仍可继续 +10 直到 1000。
    if (current === topFixed) return null;
    if (current >= ACCOUNT_PRIORITY_BOUNDS.max) return null;
    return Math.min(ACCOUNT_PRIORITY_BOUNDS.max, current + 10);
  }
  const lower = levels.filter((p) => p < current);
  if (lower.length > 0) return lower[0];
  if (current <= ACCOUNT_PRIORITY_BOUNDS.min) return null;
  return Math.max(ACCOUNT_PRIORITY_BOUNDS.min, current - 10);
}

export interface AccountRoutingConfig {
  strategy: AccountRoutingStrategy;
  affinity: boolean;
  affinity_ttl_seconds: number;
  failover: AccountRoutingFailover;
}

export const DEFAULT_ACCOUNT_ROUTING: AccountRoutingConfig = {
  strategy: 'weighted_round_robin',
  affinity: true,
  affinity_ttl_seconds: 1800,
  failover: 'tier_fallback',
};

export interface AccountRoutingMember {
  file: string;
  uid: string;
  nickname: string;
  credits: number | null;
  weight: number;
  priority: number;
  enabled: boolean;
  health: 'healthy' | 'cooling' | 'disabled' | 'unknown';
}

export interface AccountRoutingTier {
  priority: number;
  members: AccountRoutingMember[];
}

export interface AccountRoutingDraft {
  priorities: Record<string, number>;
  weights: Record<string, number>;
  enabled: Record<string, boolean>;
}

export interface AccountRoutingChange {
  key: string;
  kind: 'priority' | 'weight' | 'enabled';
  file: string;
  label: string;
  from: number | boolean;
  to: number | boolean;
}

export function readAccountRoutingMode(): AccountRoutingEditorMode {
  try {
    return window.localStorage.getItem(ACCOUNT_ROUTING_STORAGE_KEY) === 'routing' ? 'routing' : 'classic';
  } catch {
    return 'classic';
  }
}

export function writeAccountRoutingMode(mode: AccountRoutingEditorMode): void {
  try {
    window.localStorage.setItem(ACCOUNT_ROUTING_STORAGE_KEY, mode);
  } catch {
    /* storage unavailable; session state still applies */
  }
}

export function clampAccountPriority(value: unknown): number {
  if (typeof value === 'boolean') return 0;
  if (typeof value === 'string') {
    const text = value.trim();
    if (!/^[+-]?\d+$/.test(text)) return 0;
    value = Number(text);
  }
  if (typeof value !== 'number' || !Number.isFinite(value)) return 0;
  return Math.max(ACCOUNT_PRIORITY_BOUNDS.min,
    Math.min(ACCOUNT_PRIORITY_BOUNDS.max, Math.trunc(value)));
}

export function parseAccountPriorityInput(value: string): number | null {
  const text = value.trim();
  if (!/^[+-]?\d+$/.test(text)) return null;
  const n = Number(text);
  if (!Number.isInteger(n) || n < ACCOUNT_PRIORITY_BOUNDS.min || n > ACCOUNT_PRIORITY_BOUNDS.max) return null;
  return n;
}

export function clampAccountWeight(value: unknown): number {
  if (typeof value === 'boolean') return 1;
  if (typeof value === 'string') {
    const text = value.trim();
    if (!/^[+-]?(?:\d+\.?\d*|\.\d+)$/.test(text)) return 1;
    value = Number(text);
  }
  if (typeof value !== 'number' || !Number.isFinite(value) || value <= 0) return 1;
  return Math.max(ACCOUNT_WEIGHT_BOUNDS.min, Math.min(ACCOUNT_WEIGHT_BOUNDS.max, value));
}

/** Build descending priority tiers. Missing priority means layer 0. */
export function buildAccountTiers(members: readonly AccountRoutingMember[]): AccountRoutingTier[] {
  const byPriority = new Map<number, AccountRoutingMember[]>();
  for (const member of members) {
    const priority = clampAccountPriority(member.priority);
    const list = byPriority.get(priority);
    if (list) list.push(member);
    else byPriority.set(priority, [member]);
  }
  return [...byPriority.entries()]
    .sort(([left], [right]) => right - left)
    .map(([priority, list]) => ({
      priority,
      members: list.slice().sort((left, right) => {
        if (left.enabled !== right.enabled) return left.enabled ? -1 : 1;
        return right.weight - left.weight;
      }),
    }));
}

/** Tier label: 0 -> primary, -20 -> backup 1, -30 -> backup 2, other -> custom. */
export function accountTierLabel(priority: number): {kind: 'primary' | 'backup' | 'custom'; index: number} {
  const p = clampAccountPriority(priority);
  if (p === 0) return {kind: 'primary', index: 0};
  if (p === -20) return {kind: 'backup', index: 1};
  if (p === -30) return {kind: 'backup', index: 2};
  return {kind: 'custom', index: 0};
}

export function accountWeightPercentages(
  tiers: readonly AccountRoutingTier[],
  draftWeights: Record<string, number>,
): Record<string, number> {
  const out: Record<string, number> = {};
  for (const tier of tiers) {
    const active = tier.members.filter((m) => m.enabled);
    const total = active.reduce((sum, m) => sum + Math.max(0.1, draftWeights[m.file] ?? m.weight), 0);
    for (const member of tier.members) {
      out[member.file] = !member.enabled || total <= 0
        ? 0
        : Math.round(((Math.max(0.1, draftWeights[member.file] ?? member.weight) / total) * 1000)) / 10;
    }
  }
  return out;
}

export function stepAccountPriority(
  draft: Record<string, number>,
  file: string,
  direction: 'up' | 'down',
  members: readonly AccountRoutingMember[],
): Record<string, number> {
  const member = members.find((m) => m.file === file);
  if (!member) return {...draft};
  const current = clampAccountPriority(draft[file] ?? clampAccountPriority(member.priority));
  const target = stepTargetPriority(current, direction, draft, members);
  if (target === null || target === current) return {...draft};
  return {...draft, [file]: target};
}

export function canStepAccountPriority(
  draft: Record<string, number>,
  file: string,
  direction: 'up' | 'down',
  members: readonly AccountRoutingMember[],
): boolean {
  const member = members.find((m) => m.file === file);
  if (!member) return false;
  const current = clampAccountPriority(draft[file] ?? clampAccountPriority(member.priority));
  const target = stepTargetPriority(current, direction, draft, members);
  return target !== null && target !== current;
}

export function moveAccountToTier(
  draft: Record<string, number>,
  file: string,
  targetPriority: number,
  members: readonly AccountRoutingMember[],
): Record<string, number> {
  const current = draft[file] ?? clampAccountPriority(members.find((m) => m.file === file)?.priority ?? 0);
  const target = clampAccountPriority(targetPriority);
  if (current === target) return {...draft};
  return {...draft, [file]: target};
}

export function validateAccountTierMove(
  priority: number,
  failover: AccountRoutingFailover,
): string | null {
  if (!Number.isInteger(priority) || priority < ACCOUNT_PRIORITY_BOUNDS.min || priority > ACCOUNT_PRIORITY_BOUNDS.max) {
    return 'priority_out_of_range';
  }
  if (failover === 'fail_closed' && priority < 0) return null;
  return null;
}

export function validateAccountRoutingDraft(
  draft: AccountRoutingDraft,
  members: readonly AccountRoutingMember[],
): string | null {
  for (const member of members) {
    const p = draft.priorities[member.file] ?? clampAccountPriority(member.priority);
    if (!Number.isInteger(p) || p < ACCOUNT_PRIORITY_BOUNDS.min || p > ACCOUNT_PRIORITY_BOUNDS.max) {
      return `账号 ${member.nickname || member.uid} 的优先级需在 -1000~1000 之间`;
    }
    const w = draft.weights[member.file] ?? member.weight;
    if (!Number.isFinite(w) || w <= 0 || w < ACCOUNT_WEIGHT_BOUNDS.min || w > ACCOUNT_WEIGHT_BOUNDS.max) {
      return `账号 ${member.nickname || member.uid} 的权重需在 0.1~100 之间`;
    }
  }
  return null;
}

export function collectAccountRoutingChanges(
  saved: AccountRoutingDraft,
  draft: AccountRoutingDraft,
  members: readonly AccountRoutingMember[],
): AccountRoutingChange[] {
  const out: AccountRoutingChange[] = [];
  for (const member of members) {
    const label = member.nickname || member.uid.slice(0, 8);
    const prevP = saved.priorities[member.file] ?? clampAccountPriority(member.priority);
    const nextP = draft.priorities[member.file] ?? prevP;
    if (prevP !== nextP) out.push({key: `p:${member.file}`, kind: 'priority', file: member.file, label, from: prevP, to: nextP});
    const prevW = saved.weights[member.file] ?? clampAccountWeight(member.weight);
    const nextW = draft.weights[member.file] ?? prevW;
    if (prevW !== nextW) out.push({key: `w:${member.file}`, kind: 'weight', file: member.file, label, from: prevW, to: nextW});
    const prevE = saved.enabled[member.file] ?? member.enabled;
    const nextE = draft.enabled[member.file] ?? prevE;
    if (prevE !== nextE) out.push({key: `e:${member.file}`, kind: 'enabled', file: member.file, label, from: prevE, to: nextE});
  }
  return out;
}

export function validateAccountRoutingPolicy(patch: Partial<AccountRoutingConfig>): string | null {
  if (patch.strategy !== undefined &&
      !['round_robin', 'weighted_round_robin', 'priority_fill'].includes(patch.strategy)) {
    return 'strategy 无效';
  }
  if (patch.affinity !== undefined && typeof patch.affinity !== 'boolean') return 'affinity 无效';
  if (patch.affinity_ttl_seconds !== undefined &&
      (!Number.isInteger(patch.affinity_ttl_seconds) || patch.affinity_ttl_seconds < 0 || patch.affinity_ttl_seconds > 86400)) {
    return '亲和性 TTL 需在 0~86400 秒之间';
  }
  if (patch.failover !== undefined &&
      !['fail_closed', 'tier_fallback'].includes(patch.failover)) return 'failover 无效';
  return null;
}

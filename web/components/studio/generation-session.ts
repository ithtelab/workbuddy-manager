/**
 * 生图台与生视频台「本次浏览器会话」的连续性状态（#579）。
 *
 * 生成请求是同步的、没有可取消的 controller：用户切到别的页面时请求仍在飞，
 * 但组件会卸载，组件内的 busy / 结果列表随之消失。这里按管理员与版本把进行中状态、
 * 本次会话产生的结果和积分累计放到模块级 store，组件重新挂载时原样恢复；
 * 切页期间完成的请求也会写进这里，回到页面即可看到结果。
 *
 * 内联 data: URL 体积大，只活在内存里（标签页关闭即清空）；http 直链仍由
 * studio-storage 持久化到 localStorage。
 */
import {useCallback, useSyncExternalStore} from 'react';
import type {StoredJob, StoredShot} from './studio-storage';

export type GenerationShot = Omit<StoredShot, 'expired'> & {expired?: boolean};

export type GenerationSession = {
  /** 退出再登录时，即使用户名相同，旧回调也不能写入新会话。 */
  readonly id: symbol;
  busy: boolean;
  /** 本次会话累计消耗的积分；重新挂载后继续显示。 */
  creditTotal: number;
  /** 只留在内存的图片（内联图片或持久化失败的直链），最新在前。 */
  shots: GenerationShot[];
  /** 视频提交回执也可能在离页后到达。只有写入失败时保留内存副本。 */
  pendingJobs?: StoredJob[];
  /** 本会话提交的任务和上一次已计入的积分，用于合并轮询返回的累计值。 */
  videoCredits?: ReadonlyMap<string, number>;
};

const sessions = new Map<string, GenerationSession>();
const listeners = new Map<string, Set<() => void>>();

function createSession(): GenerationSession {
  return {id: Symbol(), busy: false, creditTotal: 0, shots: []};
}

/** 当前 scope 的会话状态；首次访问时惰性创建，返回的引用在每次更新后更换。 */
export function getGenerationSession(scope: string): GenerationSession {
  let session = sessions.get(scope);
  if (!session) {
    session = createSession();
    sessions.set(scope, session);
  }
  return session;
}

/** 订阅某个 scope 的变化，返回取消订阅函数。 */
export function subscribeGenerationSession(scope: string, listener: () => void): () => void {
  let set = listeners.get(scope);
  if (!set) {
    set = new Set();
    listeners.set(scope, set);
  }
  set.add(listener);
  return () => {
    set.delete(listener);
    if (set.size === 0) listeners.delete(scope);
  };
}

function publish(scope: string, next: GenerationSession): void {
  sessions.set(scope, next);
  for (const listener of listeners.get(scope) ?? []) listener();
}

/** 换人或退出时清空所有版本的内存记录。旧请求可以结束，但不能再落盘或发通知。 */
export function clearGenerationSessions(): void {
  sessions.clear();
  for (const set of listeners.values()) {
    for (const listener of set) listener();
  }
}

export function isCurrentGenerationSession(scope: string, id: symbol): boolean {
  return !!scope && sessions.get(scope)?.id === id;
}

/** 同一帧的第二次点击、另一份尚未卸载的页面也必须先经过这把锁。 */
export function tryStartGeneration(scope: string, id: symbol): boolean {
  if (!isCurrentGenerationSession(scope, id) || getGenerationSession(scope).busy) return false;
  setGenerationBusy(scope, true);
  return true;
}

export function setGenerationBusy(scope: string, busy: boolean): void {
  const current = getGenerationSession(scope);
  if (current.busy === busy) return;
  publish(scope, {...current, busy});
}

export function addGenerationCredit(scope: string, credit: number | null): void {
  if (credit === null || !Number.isFinite(credit) || credit < 0) return;
  const current = getGenerationSession(scope);
  publish(scope, {...current, creditTotal: current.creditTotal + credit});
}

/** 从最新历史合并提交/轮询结果，避免切页卸载后依赖组件的 setState 写入。 */
export function updateVideoHistory(
  scope: string,
  id: symbol,
  update: (pending: StoredJob[] | undefined) => StoredJob[],
  persist: (jobs: StoredJob[]) => boolean,
  submittedId?: string,
): void {
  if (!isCurrentGenerationSession(scope, id)) return;
  const current = getGenerationSession(scope);
  const jobs = update(current.pendingJobs);
  let creditTotal = current.creditTotal;
  const videoCredits = new Map<string, number>();
  // 只跟踪本会话提交且尚在历史中的任务，跨标签页恢复的记录不计入。
  for (const job of jobs) {
    const previous = current.videoCredits?.get(job.id);
    if (previous === undefined && job.id !== submittedId) continue;
    const last = previous ?? 0;
    const next = job.credit !== null && Number.isFinite(job.credit) && job.credit >= 0 ? job.credit : last;
    creditTotal += next - last;
    videoCredits.set(job.id, next);
  }
  publish(scope, {...current, creditTotal, videoCredits, pendingJobs: persist(jobs) ? undefined : jobs});
}

/** 追加一条结果（最新在前）并截断到 `limit` 条。 */
export function addGenerationShot(
  scope: string,
  shot: GenerationShot,
  limit: number,
): void {
  const current = getGenerationSession(scope);
  // 大图可能占几十 MiB。除条数外也限制累计 URL 长度，始终保留刚取得的成品。
  const shots = [shot];
  let chars = shot.url.length;
  for (const previous of current.shots) {
    if (shots.length >= limit || chars + previous.url.length > 128 * 1024 * 1024) break;
    shots.push(previous);
    chars += previous.url.length;
  }
  publish(scope, {...current, shots});
}

/**
 * 合并本次会话的结果与 localStorage 恢复的直链历史：按 id 去重，会话内的同 id
 * 记录优先；内联图与直链可能交替产生，按生成时间合并并截断。
 */
export function mergeGenerationShots(
  sessionShots: readonly GenerationShot[],
  persistedShots: readonly GenerationShot[],
  limit: number,
): GenerationShot[] {
  const seen = new Set<string>();
  const merged: GenerationShot[] = [];
  for (const shot of [...sessionShots, ...persistedShots]) {
    if (seen.has(shot.id)) continue;
    seen.add(shot.id);
    merged.push(shot);
  }
  return merged.sort((a, b) => b.ts - a.ts).slice(0, limit);
}

const serverSnapshot = createSession();

/** 订阅某个 scope 的生图台会话状态；组件卸载期间 store 仍保留状态。 */
export function useGenerationSession(scope: string): GenerationSession {
  return useSyncExternalStore(
    useCallback((onChange) => subscribeGenerationSession(scope, onChange), [scope]),
    () => getGenerationSession(scope),
    () => serverSnapshot,
  );
}

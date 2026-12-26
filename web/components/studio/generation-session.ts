/**
 * 生图台「本次浏览器会话」的连续性状态（#579）。
 *
 * 生成请求是同步的、没有可取消的 controller：用户切到别的页面时请求仍在飞，
 * 但组件会卸载，组件内的 busy / 结果列表随之消失。这里按 realm 把进行中状态、
 * 本次会话产生的结果和积分累计放到模块级 store，组件重新挂载时原样恢复；
 * 切页期间完成的请求也会写进这里，回到页面即可看到结果。
 *
 * 内联 data: URL 体积大，只活在内存里（标签页关闭即清空）；http 直链仍由
 * studio-storage 持久化到 localStorage。
 */
import {useSyncExternalStore} from 'react';

export type GenerationShot = {
  id: string;
  url: string;
  prompt: string;
  model: string;
  size: string;
  credit: number | null;
  ts: number;
  edit: boolean;
  /** 直链已过期：记录留着，图片显示不了。 */
  expired?: boolean;
};

export type GenerationSession = {
  busy: boolean;
  /** 本次会话累计消耗的积分；重新挂载后继续显示。 */
  creditTotal: number;
  /** 本次会话产生的结果（含不会写入 localStorage 的内联 data: URL），最新在前。 */
  shots: GenerationShot[];
};

const sessions = new Map<string, GenerationSession>();
const listeners = new Map<string, Set<() => void>>();

function createSession(): GenerationSession {
  return {busy: false, creditTotal: 0, shots: []};
}

/** 当前 realm 的会话状态；首次访问时惰性创建，返回的引用在每次更新后更换。 */
export function getGenerationSession(realm: string): GenerationSession {
  let session = sessions.get(realm);
  if (!session) {
    session = createSession();
    sessions.set(realm, session);
  }
  return session;
}

/** 订阅某个 realm 的变化，返回取消订阅函数。 */
export function subscribeGenerationSession(realm: string, listener: () => void): () => void {
  let set = listeners.get(realm);
  if (!set) {
    set = new Set();
    listeners.set(realm, set);
  }
  set.add(listener);
  return () => {
    set?.delete(listener);
  };
}

function publish(realm: string, next: GenerationSession): void {
  sessions.set(realm, next);
  for (const listener of listeners.get(realm) ?? []) listener();
}

export function setGenerationBusy(realm: string, busy: boolean): void {
  const current = getGenerationSession(realm);
  if (current.busy === busy) return;
  publish(realm, {...current, busy});
}

export function addGenerationCredit(realm: string, credit: number | null): void {
  if (credit === null || !Number.isFinite(credit) || credit < 0) return;
  const current = getGenerationSession(realm);
  publish(realm, {...current, creditTotal: current.creditTotal + credit});
}

/** 追加一条结果（最新在前）并截断到 `limit` 条。 */
export function addGenerationShot(
  realm: string,
  shot: GenerationShot,
  limit: number,
): void {
  const current = getGenerationSession(realm);
  publish(realm, {
    ...current,
    shots: [shot, ...current.shots].slice(0, limit),
  });
}

/**
 * 合并本次会话的结果与 localStorage 恢复的直链历史：按 id 去重，会话内的同 id
 * 记录优先（切页期间刚完成的那一条可能还没来得及持久化），保持最新在前并截断。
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
  return merged.slice(0, limit);
}

/** 订阅某个 realm 的生图台会话状态；组件卸载期间 store 仍保留状态。 */
export function useGenerationSession(realm: string): GenerationSession {
  return useSyncExternalStore(
    (onChange) => subscribeGenerationSession(realm, onChange),
    () => getGenerationSession(realm),
    () => getGenerationSession(realm),
  );
}

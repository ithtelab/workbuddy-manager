'use client';

import {useCallback, useEffect, useRef, useState} from 'react';

type Updater<T> = (prev: T[]) => T[];

/**
 * 一份「存在浏览器本地」的列表，按版本分开。切版本时把那个版本存过的记录读回来，
 * 列表每次变化就写回去。
 *
 * 状态里带着自己属于哪个键：这样切换版本的那一次渲染里，列表与键始终配对，
 * 不会把上一个版本的记录写到新版本的键下面。
 *
 * 存储不可用（被禁用、配额用尽）时退化为普通的内存状态，本次使用不受影响。
 */
export function useStoredHistory<T>(
  key: string,
  restore: (key: string) => T[],
  persist: (key: string, items: T[]) => void,
): [T[], (next: T[] | Updater<T>) => void] {
  const [state, setState] = useState(() => ({key, items: restore(key)}));
  const callbacks = useRef({restore, persist});
  callbacks.current = {restore, persist};

  if (state.key !== key) {
    setState({key, items: callbacks.current.restore(key)});
  }

  const setItems = useCallback((next: T[] | Updater<T>) => {
    setState((prev) => ({
      key: prev.key,
      items: typeof next === 'function' ? next(prev.items) : next,
    }));
  }, []);

  useEffect(() => {
    if (state.key === key) callbacks.current.persist(key, state.items);
  }, [key, state]);

  return [state.key === key ? state.items : [], setItems];
}

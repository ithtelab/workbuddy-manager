'use client';

import {createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode} from 'react';
import {clearGenerationSessions} from '@/components/studio/generation-session';
import {authApi, ME_CACHE_KEY} from '@/lib/api';
import {BASE_PATH} from '@/lib/base-path';
import type {Me, Role} from '@/lib/types';

// Cookie 在标签页之间共享。这里只发送变更信号，身份必须由各标签页向 /me 确认。
const AUTH_CHANGED = `${ME_CACHE_KEY}:changed`;

function notifyOtherTabs(channel: BroadcastChannel | null): void {
  if (typeof window === 'undefined') return;
  try {
    // 只有发送消息的实例不会收到该消息。另开一个频道会让本页在刚登录时清空身份。
    if (channel) {
      channel.postMessage('changed');
      return;
    }
  } catch {
    // 频道不可用时继续尝试 storage 事件。
  }
  try {
    window.localStorage.setItem(AUTH_CHANGED, String(Date.now()));
    window.localStorage.removeItem(AUTH_CHANGED);
  } catch {
    // 浏览器禁止所有站点存储时，恢复页面时仍会重新校验身份。
  }
}

// 反代可能用 200 返回登录页、空值或错误对象。它们既不能证明身份，也不能证明已退出。
function parseIdentity(value: unknown): Me | undefined {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return;
  const {username, role, ok, error} = value as Record<string, unknown>;
  if (ok === false || error || typeof username !== 'string' || !username.trim()
      || (role !== 'admin' && role !== 'viewer')) return;
  return {username, role};
}

// 存储仅用于判断下次要不要提示会话已过期。新标签页和整页刷新始终以服务端为准。
function writeCachedMe(me: Me | null): void {
  if (typeof window === 'undefined') return;
  try {
    if (me) window.sessionStorage.setItem(ME_CACHE_KEY, JSON.stringify(me));
    else window.sessionStorage.removeItem(ME_CACHE_KEY);
  } catch {
    /* 隐私模式下 sessionStorage 可能不可用，忽略 */
  }
}

interface AuthContextValue {
  me: Me | null;
  /** 仅在服务端确认过身份后使用本地的个人记录，不信任上次缓存的角色。 */
  verifiedUsername: string;
  verifyingIdentity: boolean;
  anonymous: boolean;
  isAdmin: boolean;
  role: Role | null;
  refresh: () => Promise<void>;
  login: (username: string, password: string) => Promise<void>;
  logout: (revokeAll?: typeof authApi.revokeSessions) => Promise<void>;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({children}: {children: ReactNode}) {
  // undefined 代表还无法确认，null 仅用于面板确认会话失效或主动退出。
  const [identity, setIdentity] = useState<Me | null>();
  const me = identity ?? null;
  const hydrated = useRef(false);
  const channel = useRef<BroadcastChannel | null>(null);
  const [verifyingIdentity, setVerifyingIdentity] = useState(true);
  const confirmed = useRef<Me | null>(null);
  const checking = useRef<AbortController | null>(null);
  const changeRevision = useRef(0);
  const [identityRevision, setIdentityRevision] = useState(0);

  const acceptSession = useCallback((next: Me | null | undefined, newLogin = false) => {
    const previous = confirmed.current;
    if (newLogin || !next || previous?.username !== next.username || previous.role !== next.role) {
      clearGenerationSessions();
      // 换人或降权时丢弃上一用户的组件状态（包括未提交的表单和已加载的列表）。
      if (previous) setIdentityRevision((revision) => revision + 1);
    }
    confirmed.current = next ?? null;
    setIdentity(next);
    writeCachedMe(next ?? null);
  }, []);

  const refresh = useCallback(async () => {
    checking.current?.abort();
    const controller = new AbortController();
    checking.current = controller;
    setVerifyingIdentity(true);
    try {
      const data = parseIdentity(await authApi.me(controller.signal));
      if (data && !controller.signal.aborted) acceptSession(data);
    } catch (e) {
      // 拦截器已将未标记的网关挑战转成普通错误。暂时失败时保留已确认的身份。
      const status = (e as {response?: {status?: number}})?.response?.status;
      if (status === 401 && !controller.signal.aborted) {
        acceptSession(null);
      }
    } finally {
      if (checking.current === controller) {
        checking.current = null;
        setVerifyingIdentity(false);
      }
    }
  }, [acceptSession]);

  const cancelCheck = useCallback(() => {
    const active = checking.current;
    checking.current = null;
    active?.abort();
  }, []);

  const finishChange = useCallback((revision: number, next: Me | null) => {
    cancelCheck();
    notifyOtherTabs(channel.current);
    if (changeRevision.current !== revision) {
      // 请求期间发生换人，迟到的响应也可能刚更新共享 Cookie。
      // 只在这种竞争下重新核实身份，不能直接恢复旧角色或跳回登录页。
      acceptSession(undefined);
      void refresh();
      return false;
    }
    acceptSession(next, !!next);
    return true;
  }, [acceptSession, cancelCheck, refresh]);

  const login = useCallback(async (username: string, password: string) => {
    const revision = ++changeRevision.current;
    cancelCheck();
    try {
      const next = parseIdentity(await authApi.login(username, password));
      if (!next || next.username !== username) throw new Error('请求失败');
      finishChange(revision, next);
    } finally {
      if (!checking.current) setVerifyingIdentity(false);
    }
  }, [cancelCheck, finishChange]);

  const logout = useCallback(async (revokeAll?: typeof authApi.revokeSessions) => {
    const revision = ++changeRevision.current;
    cancelCheck();
    setVerifyingIdentity(true);
    try {
      // 两种操作都由服务端清除本机 Cookie。只有确认成功后才清空本地身份。
      if (revokeAll) await revokeAll();
      else await authApi.logout();
      if (finishChange(revision, null) && typeof window !== 'undefined') {
        window.location.href = `${BASE_PATH}/login`;
      }
    } finally {
      if (!checking.current) setVerifyingIdentity(false);
    }
  }, [cancelCheck, finishChange]);

  useEffect(() => {
    if (hydrated.current) return;
    hydrated.current = true;
    void refresh();
  }, [refresh]);

  useEffect(() => {
    const changed = () => {
      changeRevision.current += 1;
      authApi.sessionChanged();
      acceptSession(undefined);
      void refresh();
    };
    const onStorage = (e: StorageEvent) => {
      if (e.key === AUTH_CHANGED && e.newValue !== null) changed();
    };
    const onPageShow = (e: PageTransitionEvent) => {
      if (e.persisted) changed();
    };
    try {
      if (window.BroadcastChannel) {
        channel.current = new window.BroadcastChannel(AUTH_CHANGED);
        channel.current.onmessage = changed;
      }
    } catch {
      // 同时保留 storage 事件作为兼容路径。
    }
    window.addEventListener('storage', onStorage);
    window.addEventListener('pageshow', onPageShow);
    return () => {
      channel.current?.close();
      channel.current = null;
      window.removeEventListener('storage', onStorage);
      window.removeEventListener('pageshow', onPageShow);
    };
  }, [acceptSession, refresh]);

  return (
    <AuthContext.Provider
      key={identityRevision}
      value={{
        me, verifiedUsername: me?.username ?? '', verifyingIdentity, anonymous: identity === null,
        isAdmin: me?.role === 'admin', role: me?.role ?? null, refresh, login, logout,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error('useAuth 必须在 AuthProvider 内使用');
  return ctx;
}

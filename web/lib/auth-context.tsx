'use client';

import {createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode} from 'react';
import {clearGenerationSessions} from '@/components/studio/generation-session';
import {authApi} from '@/lib/api';
import {BASE_PATH} from '@/lib/base-path';
import type {Me, Role} from '@/lib/types';

const ME_CACHE_KEY = 'wb-me';

/** 缓存登录态，避免每次整页加载都先空一下再填充 */
function readCachedMe(): Me | null {
  if (typeof window === 'undefined') return null;
  try {
    const raw = window.sessionStorage.getItem(ME_CACHE_KEY);
    return raw ? (JSON.parse(raw) as Me) : null;
  } catch {
    return null;
  }
}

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
  loading: boolean;
  isAdmin: boolean;
  role: Role | null;
  refresh: () => Promise<void>;
  login: (username: string, password: string) => Promise<void>;
  logout: () => Promise<void>;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({children}: {children: ReactNode}) {
  const [me, setMe] = useState<Me | null>(null);
  // 有缓存时直接视为已就绪，页面无需为登录校验停留
  const [loading, setLoading] = useState(true);
  const hydrated = useRef(false);
  const [verifiedUsername, setVerifiedUsername] = useState('');
  const [verifyingIdentity, setVerifyingIdentity] = useState(true);
  const confirmed = useRef<Me | null>(null);

  const acceptSession = useCallback((next: Me | null, newLogin = false) => {
    const previous = confirmed.current;
    if (newLogin || !next || previous?.username !== next.username || previous.role !== next.role) {
      clearGenerationSessions();
    }
    confirmed.current = next;
    setVerifiedUsername(next?.username ?? '');
    setMe(next);
    writeCachedMe(next);
  }, []);

  const refresh = useCallback(async () => {
    setVerifyingIdentity(true);
    try {
      const data = await authApi.me();
      acceptSession(data);
    } catch (e) {
      // 只有 401（会话真的失效）才清登录态。网络抖动 / 5xx 时保留缓存：
      // 以前一律 setMe(null) 会在后端瞬时故障时把有效会话用户踢回登录页。
      const status = (e as {response?: {status?: number}}).response?.status;
      if (status === 401) {
        acceptSession(null);
      }
    } finally {
      setVerifyingIdentity(false);
      setLoading(false);
    }
  }, [acceptSession]);

  const login = useCallback(async (username: string, password: string) => {
    const res = await authApi.login(username, password);
    const next = {username: res.username, role: res.role as Role};
    acceptSession(next, true);
    setVerifyingIdentity(false);
    setLoading(false);
  }, [acceptSession]);

  const logout = useCallback(async () => {
    clearGenerationSessions();
    setVerifyingIdentity(true);
    setVerifiedUsername('');
    try {
      await authApi.logout();
    } catch {
      /* 忽略登出异常 */
    }
    acceptSession(null);
    setVerifyingIdentity(false);
    // 裸跳转不走 next/router，basePath 不会自动生效，必须显式拼上
    if (typeof window !== 'undefined') window.location.href = `${BASE_PATH}/login`;
  }, [acceptSession]);

  useEffect(() => {
    if (hydrated.current) return;
    hydrated.current = true;
    // 先用缓存立即还原界面，再后台校验一次
    const cached = readCachedMe();
    if (cached) {
      setMe(cached);
      setLoading(false);
    }
    refresh();
  }, [refresh]);

  return (
    <AuthContext.Provider
      value={{
        me, verifiedUsername, verifyingIdentity, loading,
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

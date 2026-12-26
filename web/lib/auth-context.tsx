'use client';

import {createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode} from 'react';
import {clearGenerationSessions} from '@/components/studio/generation-session';
import {authApi, ME_CACHE_KEY} from '@/lib/api';
import {BASE_PATH} from '@/lib/base-path';
import type {Me, Role} from '@/lib/types';

// Cookie 在标签页之间共享。这里只发送变更信号，身份必须由各标签页向 /me 确认。
const AUTH_CHANGED = `${ME_CACHE_KEY}:changed`;

function notifyOtherTabs(): void {
  if (typeof window === 'undefined') return;
  try {
    if (window.BroadcastChannel) {
      const channel = new window.BroadcastChannel(AUTH_CHANGED);
      channel.postMessage('changed');
      channel.close();
      return;
    }
  } catch {
    // 某些浏览器在隐私模式下不允许创建频道。
  }
  try {
    window.localStorage.setItem(AUTH_CHANGED, String(Date.now()));
    window.localStorage.removeItem(AUTH_CHANGED);
  } catch {
    // 浏览器禁止所有站点存储时，恢复页面时仍会重新校验身份。
  }
}

/** 缓存登录态，避免每次整页加载都先空一下再填充 */
function readCachedMe(): Me | null {
  if (typeof window === 'undefined') return null;
  try {
    const raw = window.sessionStorage.getItem(ME_CACHE_KEY);
    const value = raw ? JSON.parse(raw) : null;
    if (!value || typeof value.username !== 'string' || !value.username ||
        (value.role !== 'admin' && value.role !== 'viewer')) return null;
    return {username: value.username, role: value.role};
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
  logout: (alreadyRevoked?: boolean) => Promise<void>;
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
  const checking = useRef<AbortController | null>(null);
  const [identityRevision, setIdentityRevision] = useState(0);

  const acceptSession = useCallback((next: Me | null, newLogin = false) => {
    const previous = confirmed.current;
    if (newLogin || !next || previous?.username !== next.username || previous.role !== next.role) {
      clearGenerationSessions();
      // 换人或降权时丢弃上一用户的组件状态（包括未提交的表单和已加载的列表）。
      if (previous) setIdentityRevision((revision) => revision + 1);
    }
    confirmed.current = next;
    setVerifiedUsername(next?.username ?? '');
    setMe(next);
    writeCachedMe(next);
  }, []);

  const refresh = useCallback(async () => {
    checking.current?.abort();
    const controller = new AbortController();
    checking.current = controller;
    setVerifyingIdentity(true);
    try {
      const data = await authApi.me(controller.signal);
      if (!controller.signal.aborted) acceptSession(data);
    } catch (e) {
      // 只有 401（会话真的失效）才清登录态。网络抖动 / 5xx 时保留缓存：
      // 以前一律 setMe(null) 会在后端瞬时故障时把有效会话用户踢回登录页。
      const status = (e as {response?: {status?: number}}).response?.status;
      if (status === 401 && !controller.signal.aborted) {
        acceptSession(null);
      }
    } finally {
      if (checking.current === controller) {
        checking.current = null;
        setVerifyingIdentity(false);
        setLoading(false);
      }
    }
  }, [acceptSession]);

  const login = useCallback(async (username: string, password: string) => {
    // 首次加载的 /me 可能晚于登录返回。取消旧校验，也避免它的 401 触发重定向。
    checking.current?.abort();
    checking.current = null;
    try {
      const res = await authApi.login(username, password);
      acceptSession({username: res.username, role: res.role as Role}, true);
      notifyOtherTabs();
    } finally {
      setVerifyingIdentity(false);
      setLoading(false);
    }
  }, [acceptSession]);

  const logout = useCallback(async (alreadyRevoked = false) => {
    checking.current?.abort();
    checking.current = null;
    setVerifyingIdentity(true);
    try {
      // 吊销全部会话时，服务端已经清除了当前 Cookie，无需重复请求。
      // 普通退出失败则交给确认框展示错误，保留再次尝试的入口。
      if (!alreadyRevoked) await authApi.logout();
    } finally {
      setVerifyingIdentity(false);
    }
    acceptSession(null);
    notifyOtherTabs();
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

  useEffect(() => {
    const changed = () => {
      setLoading(true);
      acceptSession(null);
      void refresh();
    };
    const onStorage = (e: StorageEvent) => {
      if (e.key === AUTH_CHANGED && e.newValue !== null) changed();
    };
    const onPageShow = (e: PageTransitionEvent) => {
      if (e.persisted) changed();
    };
    let channel: BroadcastChannel | undefined;
    try {
      if (window.BroadcastChannel) {
        channel = new window.BroadcastChannel(AUTH_CHANGED);
        channel.onmessage = changed;
      }
    } catch {
      // 同时保留 storage 事件作为兼容路径。
    }
    window.addEventListener('storage', onStorage);
    window.addEventListener('pageshow', onPageShow);
    return () => {
      channel?.close();
      window.removeEventListener('storage', onStorage);
      window.removeEventListener('pageshow', onPageShow);
    };
  }, [acceptSession, refresh]);

  return (
    <AuthContext.Provider
      key={identityRevision}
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

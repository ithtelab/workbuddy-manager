'use client';

import {useCallback, useEffect, useState} from 'react';
import {Loader2, Route} from 'lucide-react';
import {proxyApi, errText} from '@/lib/api';
import {useI18n} from '@/lib/i18n/provider';
import {notify} from '@/lib/toast';
import {RELOAD_SCHEDULED_EVENT} from '@/lib/reload-state';
import type {ChatProxyState} from '@/lib/types';
import {chatProxyDisplay, shouldPollChatProxy} from '@/lib/chat-proxy';
import {Switch} from '@/components/ui/switch';
import {RichText} from '@/lib/i18n/rich-text';

export const CHAT_PROXY_CHANGED_EVENT = 'workbuddy:chat-proxy-changed';

/**
 * 聊天（生成）请求是否走账号绑定 SOCKS5 的全局开关。
 * 与上游 config.json 的 upstream.inference_direct 互为反面：开 = 走绑定线路
 * （inference_direct=false），关 = 直连（inference_direct=true）。
 * 旧版代理面板与新版路由编排的网关策略区共用本组件与同一后端配置。
 */
export function ChatProxySwitch({embedded = false}: {embedded?: boolean}) {
  const {t} = useI18n();
  const [state, setState] = useState<ChatProxyState | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const apply = useCallback((next: ChatProxyState) => {
    setState(next);
    const available = next.available !== false;
    setError(available ? null : next.error || t('settings.chatProxyUnavailable'));
  }, [t]);

  // 拉取失败：明确禁用开关并显示失败原因，绝不保留上次的旧状态让用户误点。
  const load = useCallback(async () => {
    try {
      apply(await proxyApi.chatProxy());
    } catch (e) {
      setState({available: false, error: errText(e), inference_direct: null, chat_uses_socks: null});
      setError(errText(e));
    }
  }, [apply]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    const onChanged = (event: Event) => {
      const detail = (event as CustomEvent<ChatProxyState>).detail;
      if (detail && typeof detail === 'object') apply(detail);
      else void load();
    };
    window.addEventListener(CHAT_PROXY_CHANGED_EVENT, onChanged);
    return () => window.removeEventListener(CHAT_PROXY_CHANGED_EVENT, onChanged);
  }, [apply, load]);

  // 保存后等待上游热重载/重启追上配置：轮询 GET，运行期与配置一致（或确认被
  // 环境变量覆盖）后 pending_reload 消失，开关与提示自然收敛。
  const pending = shouldPollChatProxy(state);
  useEffect(() => {
    if (!pending) return;
    let cancelled = false;
    let polls = 0;
    const timer = window.setInterval(() => {
      if (cancelled) return;
      polls += 1;
      void load().finally(() => {
        if (polls >= 20) window.clearInterval(timer);
      });
    }, 1500);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [pending, load]);

  const display = chatProxyDisplay(state);
  const toggle = async (next: boolean) => {
    if (busy || !state || display.usesSocks === null) return;
    setBusy(true);
    try {
      const saved = await proxyApi.saveChatProxy(next);
      apply(saved);
      window.dispatchEvent(new CustomEvent(CHAT_PROXY_CHANGED_EVENT, {detail: saved}));
      if (saved.reload_hint === 'manual' || saved.reload_hint === 'unknown') {
        notify.warn(t('settings.chatProxySaved'), t(saved.reload_hint === 'manual'
          ? 'settings.chatProxyReloadManual' : 'settings.chatProxyReloadUnknown'));
      } else if (saved.reload_scheduled) {
        window.dispatchEvent(new Event(RELOAD_SCHEDULED_EVENT));
        notify.ok(t('settings.chatProxySaved'), t('settings.applying'));
      } else {
        notify.ok(t('settings.chatProxySaved'));
      }
    } catch (e) {
      // 保存失败保持开关为服务端已知旧值，并明确报错（不假装成功）。
      notify.err(t('settings.chatProxySaveFailed'), errText(e));
      await load();
    } finally {
      setBusy(false);
    }
  };

  const available = state !== null && state.available !== false;
  const loaded = state !== null && display.usesSocks !== null;
  const checked = display.checked;

  const body = (
    <>
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2 text-sm font-medium">
            <Route className="h-4 w-4" />
            {t('settings.chatProxyTitle')}
            {busy && <Loader2 className="h-3.5 w-3.5 animate-spin text-muted-foreground" />}
          </div>
          <div className="mt-1 text-[11px] leading-4 text-muted-foreground">
            {display.usesSocks === true
              ? t('settings.chatProxyOn')
              : display.usesSocks === false
                ? t('settings.chatProxyOff')
                : t('settings.chatProxyLoading')}
          </div>
        </div>
        <Switch
          checked={checked}
          disabled={busy || !available || !loaded}
          aria-label={t('settings.chatProxyTitle')}
          onCheckedChange={(value) => void toggle(value)}
        />
      </div>
      {error && (
        <div role="alert" className="mt-2 text-[11px] leading-4 text-destructive">
          {t('settings.chatProxyUnavailable')}: {error}
        </div>
      )}
      {display.showEnvOverride && (
        <div role="alert" className="mt-2 rounded-lg border border-amber-500/30 bg-amber-500/10 px-2 py-1.5 text-[11px] leading-4 text-amber-700 dark:text-amber-300">
          {t('settings.chatProxyEnvOverride')}
        </div>
      )}
      {display.pending && (
        <div className="mt-2 text-[10px] leading-4 text-muted-foreground">
          {t('settings.chatProxyPendingReload')}
        </div>
      )}
      {state?.effective_source === 'config' && state.available !== false && !display.pending && (
        <div className="mt-2 text-[10px] leading-4 text-muted-foreground">
          {t('settings.chatProxyConfigOnly')}
        </div>
      )}
      <div className="mt-2 text-[11px] leading-4 text-muted-foreground">
        <RichText text={t('settings.chatProxyHint')} />
      </div>
    </>
  );

  if (embedded) {
    return <div className="rounded-xl bg-background/70 px-2.5 py-2">{body}</div>;
  }
  return <div className="rounded-[20px] bg-muted p-4">{body}</div>;
}

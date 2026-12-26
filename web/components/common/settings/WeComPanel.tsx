'use client';

import {useCallback, useEffect, useState} from 'react';
import {Bell, Loader2, Save, Send, Trash2} from 'lucide-react';
import {errText, watchdogApi} from '@/lib/api';
import {useAuth} from '@/lib/auth-context';
import {fmtDateTime} from '@/lib/format';
import {useI18n} from '@/lib/i18n/provider';
import {notify} from '@/lib/toast';
import type {WeComConfig} from '@/lib/types';
import {ConfirmDialog} from '@/components/common/layout/ConfirmDialog';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {Label} from '@/components/ui/label';
import {Switch} from '@/components/ui/switch';

export function WeComPanel() {
  const {isAdmin} = useAuth();
  const {t, tp} = useI18n();
  const [saved, setSaved] = useState<WeComConfig | null>(null);
  const [failed, setFailed] = useState(false);
  const [enabled, setEnabled] = useState(false);
  const [webhook, setWebhook] = useState('');
  const [action, setAction] = useState<'save' | 'test' | 'clear' | null>(null);
  const busy = action !== null;

  const load = useCallback(async () => {
    setFailed(false);
    try {
      const config = await watchdogApi.wecom();
      setSaved(config);
      setEnabled(config.enabled);
    } catch {
      setFailed(true);
    }
  }, []);

  useEffect(() => {
    if (isAdmin) void load();
  }, [isAdmin, load]);

  async function save(clear = false) {
    setAction(clear ? 'clear' : 'save');
    try {
      const config = await watchdogApi.saveWecom(
        clear ? {enabled: false, clear: true} : {enabled, webhook: webhook.trim()},
      );
      setSaved(config);
      setEnabled(config.enabled);
      setWebhook('');
      notify.ok(t('watchdog.saved'));
    } finally {
      setAction(null);
    }
  }

  async function test() {
    setAction('test');
    try {
      const {ok} = await watchdogApi.testWecom(webhook.trim());
      if (ok) notify.ok(t('wecom.sent'));
      else notify.err(t('wecom.sendFailed'));
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setAction(null);
    }
  }

  if (!isAdmin) return null;

  const hasAddress = saved?.configured || Boolean(webhook.trim());
  const missing = enabled && !hasAddress;
  const dirty = saved?.enabled !== enabled || Boolean(webhook.trim());
  return (
    <section aria-labelledby="wecom-title" className="min-w-0 space-y-3 rounded-[20px] border border-border p-4 sm:p-5">
      <div className="flex items-center justify-between gap-3">
        <h2 id="wecom-title" className="flex items-center gap-2 text-sm font-medium">
          <Bell aria-hidden className="size-4 shrink-0" />
          {t('wecom.title')}
        </h2>
        {saved && (
          <Switch
            aria-labelledby="wecom-title"
            checked={enabled}
            disabled={busy}
            onCheckedChange={setEnabled}
          />
        )}
      </div>
      {failed ? (
        <div className="flex flex-wrap items-center gap-2 text-sm text-muted-foreground" role="alert">
          {t('state.partialFailed')}
          <Button size="sm" variant="outline" onClick={() => void load()}>{t('state.retry')}</Button>
        </div>
      ) : !saved ? (
        <p role="status" className="text-sm text-muted-foreground">{t('common.loading')}</p>
      ) : (
        <>
          <p className="text-xs leading-5 text-muted-foreground">{t('wecom.hint')}</p>
          <div className="space-y-2">
            <Label htmlFor="wecom-hook">{t('wecom.address')}</Label>
            <Input
              id="wecom-hook"
              value={webhook}
              onChange={(e) => setWebhook(e.target.value)}
              type="password"
              autoComplete="new-password"
              spellCheck={false}
              disabled={busy}
              placeholder="https://qyapi.weixin.qq.com/…"
              aria-required={enabled && !saved.configured}
              aria-invalid={missing}
              aria-describedby={missing ? 'wecom-required' : saved.configured ? 'wecom-keep' : undefined}
            />
            {missing && (
              <p id="wecom-required" className="text-xs text-destructive" role="status">
                {tp('请填写企业微信群机器人的完整 Webhook 地址')}
              </p>
            )}
            {saved.configured && (
              <p id="wecom-keep" className="text-xs text-muted-foreground">{t('wecom.keep')}</p>
            )}
          </div>
          <div className="grid grid-cols-1 gap-2 sm:flex sm:flex-wrap sm:items-center">
            <Button
              size="sm"
              disabled={busy || !dirty || missing}
              onClick={() => void save().catch((e) => notify.err(errText(e)))}
            >
              {action === 'save'
                ? <Loader2 aria-hidden className="size-4 motion-safe:animate-spin" />
                : <Save aria-hidden className="size-4" />}
              {t('wecom.save')}
            </Button>
            <Button size="sm" variant="outline" disabled={busy || !hasAddress} onClick={() => void test()}>
              {action === 'test'
                ? <Loader2 aria-hidden className="size-4 motion-safe:animate-spin" />
                : <Send aria-hidden className="size-4" />}
              {t('wecom.test')}
            </Button>
            {saved.configured && (
              <ConfirmDialog
                destructive
                title={t('wecom.remove')}
                description={t('wecom.removeHint')}
                confirmText={t('common.delete')}
                onConfirm={() => save(true)}
                trigger={
                  <Button size="sm" variant="ghost" disabled={busy} className="text-destructive">
                    <Trash2 aria-hidden className="size-4" />
                    {t('wecom.remove')}
                  </Button>
                }
              />
            )}
          </div>
          {saved.last_attempt_at && (
            <p className={saved.last_ok ? 'text-xs text-muted-foreground' : 'text-xs text-destructive'}>
              {t(saved.last_ok ? 'wecom.lastSent' : 'wecom.lastFailed', {time: fmtDateTime(saved.last_attempt_at)})}
            </p>
          )}
        </>
      )}
    </section>
  );
}

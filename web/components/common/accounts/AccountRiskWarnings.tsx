'use client';

import {useEffect, useId, useRef, useState} from 'react';
import Link from 'next/link';
import {ChevronDown, ShieldAlert} from 'lucide-react';
import {accountRiskApi, errText} from '@/lib/api';
import {taskLogResultText} from '@/lib/tasklog-text';
import {useAsyncAll} from '@/lib/use-async-data';
import {useHeartbeat} from '@/lib/use-heartbeat';
import {useRealm} from '@/lib/realm-context';
import {useAuth} from '@/lib/auth-context';
import {useT} from '@/lib/i18n/provider';
import {fmtDateTime} from '@/lib/format';
import {notify} from '@/lib/toast';
import {Button} from '@/components/ui/button';

function operationLabel(op: string, t: (key: string) => string): string {
  switch (op) {
    case 'token_refresh':
      return t('risk.refresh');
    case 'travel':
      return t('tasks.kindTravel');
    case 'checkin':
      return t('tasks.kindCheckin');
    case 'activity':
      return t('tasks.kindActivity');
    case 'keepalive':
      return t('tasks.kindKeepalive');
    case 'user-resource':
      return t('tasks.kindUserResource');
    case 'school':
      return t('tasks.kindSchool');
    case 'cat':
      return t('tasks.kindCat');
    case 'taskrun':
      return t('tasks.kindTaskrun');
    default:
      return op || t('risk.background');
  }
}

/** 仅在主动展开时加载。换版本、换人或关闭后不保留旧列表。 */
export function AccountRiskReview() {
  const t = useT();
  const {realm} = useRealm();
  const {verifiedUsername, isAdmin} = useAuth();
  const [open, setOpen] = useState(false);
  const panelId = useId();
  return (
    <div className="min-w-0 rounded-[20px] bg-muted">
      <button
        type="button"
        data-slot="risk-review-toggle"
        aria-expanded={open}
        aria-controls={panelId}
        onClick={() => setOpen((prev) => !prev)}
        className="flex w-full items-center gap-2 rounded-[20px] px-3.5 py-3 text-left text-sm font-medium hover:bg-foreground/5 focus-visible:outline focus-visible:outline-2 focus-visible:outline-ring"
      >
        <ShieldAlert className="size-4 shrink-0" />
        <span>{t('risk.title')}</span>
        <span className="ml-auto hidden text-xs font-normal text-muted-foreground sm:block">{t('risk.details')}</span>
        <ChevronDown className={`ml-auto size-4 shrink-0 sm:ml-0 ${open ? 'rotate-180' : ''}`} />
      </button>
      <div id={panelId} hidden={!open}>
        {open && <AccountRiskWarnings key={JSON.stringify([realm, verifiedUsername, isAdmin])} />}
      </div>
    </div>
  );
}

function AccountRiskWarnings() {
  const {realm} = useRealm();
  const {isAdmin} = useAuth();
  const t = useT();
  const [history, setHistory] = useState(false);
  const [busy, setBusy] = useState(false);
  const action = useRef<AbortController | null>(null);
  useEffect(() => () => action.current?.abort(), []);
  const {values, errors, isInitialLoading, isRefreshing, reload} = useAsyncAll(
    {warnings: () => accountRiskApi.list(realm, null, true, history)},
    [realm, history],
  );
  useHeartbeat(() => {
    if (!action.current) void reload();
  }, 30000);
  const data = values.warnings;
  const failed = !!errors.warnings || !!data?.failed_groups?.length;
  const items = data?.items ?? [];
  const distinct = (pausedOnly: boolean) => new Set(
    items.filter((item) => !pausedOnly || item.paused === true)
      .map((item) => JSON.stringify([item.group, item.uid])),
  ).size;
  const pending = items.filter((item) => !item.acknowledged);
  const disabled = busy || isInitialLoading || isRefreshing || !!errors.warnings;

  // 只处理点击时可见的记录。切换身份、版本或离开页面后中止剩余操作。
  async function applyAction(resumeId?: string) {
    if (!isAdmin || disabled || action.current) return;
    const current = new AbortController();
    action.current = current;
    setBusy(true);
    try {
      if (resumeId) {
        await accountRiskApi.resume(resumeId);
      } else {
        for (const item of pending) {
          if (current.signal.aborted) return;
          await accountRiskApi.acknowledge(item.id);
        }
      }
      if (!current.signal.aborted) notify.ok(t(resumeId ? 'risk.resumed' : 'risk.acknowledged'));
    } catch (e) {
      if (!current.signal.aborted) notify.err(errText(e));
    } finally {
      if (!current.signal.aborted) {
        // 批量确认可能有部分成功，失败后同样需要刷新。
        await reload();
        action.current = null;
        if (!current.signal.aborted) setBusy(false);
      }
    }
  }

  return (
    <section aria-label={t('risk.title')} aria-busy={busy || isRefreshing || isInitialLoading}
             className="min-w-0 space-y-3 px-3.5 pb-3.5 text-xs leading-5 [overflow-wrap:anywhere]">
      <p className="text-muted-foreground">{t('risk.explanation')}</p>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
        <label className="inline-flex min-h-8 items-center gap-2">
          <input type="checkbox" disabled={busy} checked={history} onChange={(e) => setHistory(e.target.checked)} />
          {t('risk.history')}
        </label>
        {isAdmin && pending.length > 0 && (
          <Button type="button" variant="outline" size="sm" className="h-auto min-h-9 whitespace-normal sm:ml-auto"
                  disabled={disabled || failed} onClick={() => void applyAction()}>
            {t('risk.acknowledge')}
          </Button>
        )}
      </div>
      {failed && (
        <p role="alert" className="text-destructive">
          {t('risk.loadFailed')} <Button type="button" variant="link" size="sm" disabled={busy || isRefreshing}
                                        onClick={() => void reload()}>{t('state.retry')}</Button>
        </p>
      )}
      {isInitialLoading ? (
        <p role="status">{t('common.loading')}</p>
      ) : !failed && items.length === 0 ? (
        <p role="status" className="rounded-xl bg-background/70 p-3">{t(history ? 'risk.emptyHistory' : 'risk.empty')}</p>
      ) : null}
      {items.length > 0 && (
        <>
          {!failed && (
            <div className="flex flex-wrap gap-x-4 gap-y-1 font-medium">
              <span>{t('risk.count', {n: distinct(false)})}</span>
              <span>{t('risk.pausedCount', {n: distinct(true)})}</span>
            </div>
          )}
          {!failed && items.every((item) => item.paused === false) && <p>{t('risk.noNewPauses')}</p>}
          <ul className="max-h-80 space-y-2 overflow-y-auto">
            {items.map((item) => {
              const translated = (item.detail_cn || item.detail)
                ? taskLogResultText({message_cn: item.detail_cn, message: item.detail})
                : '';
              const rawTail = !item.detail_cn?.includes('：') && item.detail?.includes(': ')
                ? item.detail.slice(item.detail.indexOf(': ') + 2).trim()
                : '';
              const detailText = translated && rawTail && !translated.includes(rawTail)
                ? `${translated} · ${rawTail}`
                : translated;
              return (
                <li key={item.id} className="rounded-lg bg-background/60 p-2.5 text-xs leading-5">
                  <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                    <span className="break-all font-medium">{item.nickname || item.uid}</span>
                    {item.note && (
                      <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[11px] font-medium text-amber-800 dark:text-amber-200">
                        {item.note}
                      </span>
                    )}
                    {item.nickname && item.uid && item.nickname !== item.uid && (
                      <span className="font-mono text-[11px] text-muted-foreground">{item.uid.slice(0, 8)}</span>
                    )}
                    <span className="text-muted-foreground">{item.group}</span>
                    <strong>{t(item.paused === true ? (item.needs_review ? 'risk.review' : 'risk.paused') : item.paused === null ? 'risk.unknown' : item.historical ? 'risk.historical' : 'risk.warning')}</strong>
                  </div>
                  <div className="mt-0.5 font-medium">
                    {operationLabel(item.operation, t)} · HTTP {item.http_status} · {fmtDateTime(item.ts)}
                  </div>
                  {detailText && (
                    <div className="mt-0.5 break-all text-[11px] text-muted-foreground" title={item.detail || undefined}>
                      {detailText}
                    </div>
                  )}
                  {item.paused === true && !item.needs_review && <div>{t('risk.retryAt')} {fmtDateTime(item.pause_until)}</div>}
                  {item.needs_review && <div>{t('risk.repeatCount', {n: item.failures})}</div>}
                  {isAdmin && item.paused === true && item.needs_review && (
                    <Button type="button" variant="outline" size="sm" className="mt-1 h-auto min-h-9 whitespace-normal"
                              disabled={disabled} onClick={() => void applyAction(item.id)}>
                        {t('risk.resume')}
                      </Button>
                    )}
                  {item.action_error && <p className="text-red-600">{t('risk.pauseFailed')} ({item.action_error})</p>}
                </li>
              );
            })}
          </ul>
        </>
      )}
      <p className="text-muted-foreground">
        {t('risk.recovery')} <Link href="/accounts" className="underline">{t('risk.accounts')}</Link>
      </p>
    </section>
  );
}

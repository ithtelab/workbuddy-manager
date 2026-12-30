'use client';

import {useCallback, useEffect, useRef, useState} from 'react';
import {isAxiosError} from 'axios';
import {Loader2, Play, RotateCcw, Save} from 'lucide-react';
import {ConfirmDialog} from '@/components/common/layout/ConfirmDialog';
import {LoadError} from '@/components/common/states/LoadError';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {Label} from '@/components/ui/label';
import {Switch} from '@/components/ui/switch';
import {accountApi, errText} from '@/lib/api';
import {
  QUEUE_FIELDS, QUEUE_LIMITS, queueDraft, queueFieldValid, queueSubmission, queueUnknownReasons, type QueueDraft,
} from '@/lib/credit-queue';
import {fmtDateTime} from '@/lib/format';
import {useT} from '@/lib/i18n/provider';
import {notify} from '@/lib/toast';
import type {CreditQueuePlan, CreditQueueStatus} from '@/lib/types';
import {useHeartbeat} from '@/lib/use-heartbeat';

function GroupResult({group}: {group: CreditQueueStatus['groups'][number]}) {
  const t = useT();
  const last = group.last_round;
  const reason = group.reason || last?.reason;
  const skipped = last && !last.restore && !group.reason && last.unknown > 0;
  const breakdown = skipped ? queueUnknownReasons(last.unknown_reasons, last.unknown) : [];
  return (
    <li className="space-y-1 py-2 text-xs leading-5">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3">
        <span className="min-w-0 font-medium [overflow-wrap:anywhere]">
          {group.id ? group.name : t('accounts.groupDefault')}
        </span>
        <span className="text-muted-foreground tabular-nums">
          {t('creditQueue.counts', {managed: group.managed, exempt: group.exempt})}
          {group.pending > 0 && <span> · {t('creditQueue.pending', {n: group.pending})}</span>}
        </span>
      </div>
      {last && !group.reason && (
        <p className="flex flex-wrap gap-x-3 text-muted-foreground tabular-nums">
          <span>{t(last.restore ? 'creditQueue.lastRestore' : 'creditQueue.lastRun', {at: fmtDateTime(last.at)})}</span>
          <span>{t('creditQueue.results', {active: last.active ?? '—', on: last.enabled, off: last.disabled})}</span>
          {(last.failed > 0 || last.unknown > 0) && (
            <span className="text-amber-800 dark:text-amber-300">
              {t('creditQueue.failures', {unknown: last.unknown, failed: last.failed})}
            </span>
          )}
        </p>
      )}
      {skipped && (
        <div className="space-y-1 border-l-2 border-amber-500/40 pl-2.5 text-amber-800 [overflow-wrap:anywhere] dark:text-amber-300">
          <p>{t('creditQueue.unverifiedKept')}</p>
          {breakdown.length > 0 && (
            <dl className="flex flex-wrap gap-x-4 gap-y-1">
              {breakdown.map(({reason, count}) => (
                <div key={reason} className="flex min-w-0 items-baseline gap-1.5">
                  <dt className="text-foreground">{t(`creditQueue.unknownReason.${reason}`)}</dt>
                  <dd className="font-semibold tabular-nums">{count}</dd>
                </div>
              ))}
            </dl>
          )}
        </div>
      )}
      {reason && <p className="text-amber-800 dark:text-amber-300">{t(`creditQueue.reason.${reason}`)}</p>}
    </li>
  );
}

type Action = 'save' | 'run' | 'restore';

// 只演示首轮分配。状态接口不返回账号名单，编辑参数时也不应触发查分或运行队列。
function QueueExample({plan}: {plan: CreditQueuePlan}) {
  const t = useT();
  const total = 10;
  const active = Math.min(total, plan.slots);
  return (
    <aside className="max-w-2xl space-y-2 rounded-2xl bg-background/80 p-3.5 text-xs leading-5"
           aria-labelledby="credit-queue-example">
      <h4 id="credit-queue-example" className="font-medium">{t('creditQueue.example', {total})}</h4>
      <div className="flex gap-1" aria-hidden="true">
        {Array.from({length: total}, (_, i) => (
          <span key={i} className={'h-1.5 flex-1 rounded-full ' + (i < active ? 'bg-primary' : 'bg-muted-foreground/25')} />
        ))}
      </div>
      <div className="flex flex-wrap justify-between gap-x-3 tabular-nums">
        <span className="font-medium">{t('creditQueue.keep', {n: active})}</span>
        <span className="text-muted-foreground">{t('creditQueue.standby', {n: total - active})}</span>
      </div>
      <p className="text-muted-foreground">
        {t('creditQueue.nextCheck', {minutes: plan.interval_minutes})}{' '}
        {plan.threshold === 0
          ? t('creditQueue.noThreshold')
          : t('creditQueue.below', {threshold: plan.threshold})}
      </p>
      {plan.threshold > 0 && <p className="text-muted-foreground">{t('creditQueue.shortfall')}</p>}
    </aside>
  );
}

export function CreditQueueSection() {
  const t = useT();
  const [data, setData] = useState<CreditQueueStatus | null>(null);
  const [draft, setDraft] = useState<QueueDraft | null>(null);
  const [action, setAction] = useState<Action | null>(null);
  const [failed, setFailed] = useState(false);
  const seq = useRef(0);
  const pending = useRef(false);
  const reading = useRef(false);

  // 心跳只更新服务器快照。草稿保留原 revision，避免覆盖另一位管理员的新设置。
  const load = useCallback(async () => {
    if (pending.current || reading.current) return;
    reading.current = true;
    const mine = ++seq.current;
    try {
      const current = await accountApi.creditQueue();
      if (mine !== seq.current) return;
      setData(current);
      setFailed(false);
    } catch {
      if (mine === seq.current) setFailed(true);
    } finally {
      reading.current = false;
    }
  }, []);
  useEffect(() => { void load(); }, [load]);
  useHeartbeat(load, data?.running ? 3000 : 30000);

  if (!data) {
    return failed ? <LoadError onRetry={load} message={t('creditQueue.loadFailed')} /> : (
      <div aria-busy="true" className="flex items-center gap-2 text-xs text-muted-foreground">
        <Loader2 className="size-4 motion-safe:animate-spin" aria-hidden /> {t('common.loading')}
      </div>
    );
  }

  const {plan, groups, running, restoring} = data;
  const form = draft ?? queueDraft(plan);
  const next = queueSubmission(plan, form);
  const stale = form.revision !== plan.revision;
  const dirty = !next || next.enabled !== plan.enabled || QUEUE_FIELDS.some((key) => next[key] !== plan[key]);
  const managed = groups.reduce((sum, g) => sum + g.managed + g.pending, 0);
  const exempt = groups.reduce((sum, g) => sum + g.exempt, 0);
  const locked = action !== null || restoring || failed || stale;
  const retryRestore = groups.some((g) => g.last_round?.restore && g.managed + g.pending > 0);
  const showDetails = dirty || plan.enabled || !!managed || running || groups.some((g) => g.last_round?.restore);

  async function perform(which: Action) {
    if (pending.current || !next) return;
    pending.current = true;
    seq.current++;
    setAction(which);
    try {
      const result = which === 'save' ? await accountApi.saveCreditQueue(next) :
        which === 'restore' ? await accountApi.restoreCreditQueue() : await accountApi.runCreditQueue();
      setData(result);
      setFailed(false);
      setDraft(null);
      if (which === 'save') notify.ok(t('tasks.planSaved'));
    } catch (e) {
      notify.err(isAxiosError(e) && e.response?.status === 409 ? t('creditQueue.conflict') : errText(e));
    } finally {
      pending.current = false;
      setAction(null);
      void load();
    }
  }

  const saveLabel = !dirty && exempt > 0 ? t('creditQueue.reclaim') : t('common.save');
  const confirmSave = form.enabled && (!plan.enabled || exempt > 0);
  const save = (
    <Button size="sm" className="rounded-full" variant={dirty ? 'default' : 'outline'}
            disabled={locked || !next || (!dirty && !exempt)}
            onClick={confirmSave ? undefined : () => void perform('save')}>
      {action === 'save' ? <Loader2 className="motion-safe:animate-spin" /> : <Save />}
      {saveLabel}
    </Button>
  );

  return (
    <section className="space-y-3 border-t border-border/60 pt-3" aria-labelledby="credit-queue-title">
      <div className="flex items-start gap-2">
        <Switch id="credit-queue-enabled" className="mt-0.5" checked={form.enabled}
                disabled={locked} onCheckedChange={(enabled) => setDraft({...form, enabled})} />
        <div className="min-w-0 flex-1 space-y-1">
          <Label htmlFor="credit-queue-enabled" id="credit-queue-title" className="text-xs font-medium">
            {t('creditQueue.title')}
          </Label>
          <p className="text-xs leading-5 text-muted-foreground">{t('creditQueue.intro')}</p>
        </div>
      </div>
      {failed && <LoadError onRetry={load} message={t('creditQueue.loadFailed')} />}
      {stale && <p className="text-xs text-amber-800 dark:text-amber-300" role="alert">{t('creditQueue.stale')}</p>}
      {showDetails && (
        <>
          {form.enabled && <p className="text-xs leading-5 text-muted-foreground">{t('creditQueue.scope')}</p>}
          {form.enabled && (
            <div className="grid max-w-2xl gap-3 sm:grid-cols-3">
              {QUEUE_FIELDS.map((key) => {
                const [min, max] = QUEUE_LIMITS[key];
                const id = 'credit-queue-' + key;
                const valid = queueFieldValid(key, form[key]);
                return (
                  <div className="grid min-w-0 grid-cols-[minmax(0,1fr)_7rem] items-center gap-x-3 gap-y-1 sm:block sm:space-y-1.5" key={key}>
                    <Label className="text-xs leading-5" htmlFor={id}>{t(`creditQueue.${key}`)}</Label>
                    <Input id={id} type="number" inputMode="numeric" value={form[key]} min={min} max={max}
                           step={1} required disabled={locked} className="row-span-2 bg-background tabular-nums"
                           aria-describedby={id + '-range'} aria-invalid={!valid}
                           onChange={(e) => setDraft({...form, [key]: e.target.value})} />
                    <p id={id + '-range'} className={'text-xs ' + (valid ? 'text-muted-foreground' : 'text-destructive')}>
                      {t('creditQueue.range', {min, max})}
                    </p>
                  </div>
                );
              })}
            </div>
          )}
          {next?.enabled && <QueueExample plan={next} />}
          {form.enabled && <p className="text-xs leading-5 text-muted-foreground">{t('creditQueue.rules')}</p>}
          {(form.enabled || plan.enabled) && (
            <p className="text-xs leading-5 text-muted-foreground">
              {t('creditQueue.turnOff', {restore: t('creditQueue.restore')})}
            </p>
          )}
          <div className="flex flex-wrap items-center gap-2">
            {(dirty || (exempt > 0 && plan.enabled)) && (
              confirmSave ? (
                <ConfirmDialog trigger={save} title={t(plan.enabled ? 'creditQueue.reclaimTitle' : 'creditQueue.enableTitle')}
                               description={t('creditQueue.enableBody', {slots: form.slots})}
                               confirmDisabled={locked || !next} confirmText={saveLabel}
                               onConfirm={() => perform('save')} />
              ) : save
            )}
            {dirty && (
              <Button variant="ghost" size="sm" className="rounded-full"
                      disabled={!!action} onClick={() => setDraft(null)}>
                <RotateCcw /> {t('settings.revert')}
              </Button>
            )}
            {plan.enabled && !dirty && !running && (
              <Button variant="outline" size="sm" className="rounded-full"
                      disabled={locked} onClick={() => void perform('run')}>
                <Play /> {t('tasks.planRunNow')}
              </Button>
            )}
            {!plan.enabled && !dirty && managed > 0 && !running && (
              <ConfirmDialog
                trigger={
                  <Button variant="outline" size="sm" className="rounded-full" disabled={locked}>
                    <RotateCcw /> {t('creditQueue.restore')}
                  </Button>
                }
                title={t('creditQueue.restoreTitle')} description={t('creditQueue.restoreBody')}
                confirmText={t('creditQueue.restore')} confirmDisabled={locked}
                onConfirm={() => perform('restore')}
              />
            )}
            <span role="status" className="flex items-center gap-2 text-xs text-muted-foreground">
              {running && <Loader2 aria-hidden className="size-4 motion-safe:animate-spin" />}
              {running && t(restoring ? 'creditQueue.restoring' : 'creditQueue.running')}
            </span>
          </div>
          {!plan.enabled && !running && managed > 0 && (
            <p className={'text-xs leading-5 ' + (retryRestore ? 'text-amber-800 dark:text-amber-300' : 'text-muted-foreground')}>
              {t(retryRestore ? 'creditQueue.remaining' : 'creditQueue.parked', {n: managed})}
            </p>
          )}
          {groups.some((g) => g.pending > 0) && (
            <p className="text-xs leading-5 text-muted-foreground">{t('creditQueue.pendingHelp')}</p>
          )}
          <ul className="divide-y divide-border/60 border-t border-border/60">
            {groups.map((g) => <GroupResult group={g} key={g.id} />)}
          </ul>
        </>
      )}
    </section>
  );
}

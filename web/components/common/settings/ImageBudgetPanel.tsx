'use client';

import {useState} from 'react';
import {Images, Info, Loader2, Save} from 'lucide-react';
import {LoadError} from '@/components/common/states/LoadError';
import {SkeletonBar} from '@/components/common/states/SkeletonBar';
import {Button} from '@/components/ui/button';
import {Label} from '@/components/ui/label';
import {Select, SelectContent, SelectItem, SelectTrigger, SelectValue} from '@/components/ui/select';
import {errText, systemApi} from '@/lib/api';
import {useT} from '@/lib/i18n/provider';
import {notify} from '@/lib/toast';
import type {ImageBudget} from '@/lib/types';
import {useAsyncAll} from '@/lib/use-async-data';

const MIB = 1024 * 1024;

export function ImageBudgetPanel() {
  const t = useT();
  const {values, isInitialFailed, reload} = useAsyncAll({config: systemApi.imageBudget});
  const [saved, setSaved] = useState<ImageBudget>();
  const [draft, setDraft] = useState<ImageBudget['mode']>();
  const [saving, setSaving] = useState(false);
  const config = saved ?? values.config;
  const mode = draft ?? config?.mode;
  const dirty = mode !== config?.mode;

  async function save() {
    if (!mode || !dirty || saving) return;
    setSaving(true);
    try {
      setSaved(await systemApi.saveImageBudget(mode));
      setDraft(undefined);
      notify.ok(t('imageBudget.saved'));
    } catch (error) {
      notify.err(errText(error));
    } finally {
      setSaving(false);
    }
  }

  if (isInitialFailed) {
    return <LoadError message={t('imageBudget.loadFailed')} onRetry={reload} />;
  }
  if (!config) {
    return (
      <div role="status">
        <span className="sr-only">{t('common.loading')}</span>
        <SkeletonBar className="h-48 rounded-[20px]" />
      </div>
    );
  }

  const rules = (
    <div className="space-y-1">
      <p>{t('imageBudget.thresholds', {
        count: config.trigger_count,
        total: config.trigger_total_bytes / MIB,
        single: config.trigger_single_bytes / MIB,
      })}</p>
      <p>{t('imageBudget.protection', {
        current: config.keep_current, history: config.keep_history, max: config.max_history,
      })}</p>
    </div>
  );

  return (
    <section className="space-y-3 rounded-[20px] border border-border p-5" aria-labelledby="image-budget-title">
      <h3 id="image-budget-title" className="flex items-center gap-2 text-sm font-medium">
        <Images aria-hidden className="size-4 shrink-0" />
        {t('imageBudget.title')}
      </h3>
      <p className="text-xs leading-5 text-muted-foreground">{t('imageBudget.scope')}</p>
      <div className="flex flex-wrap items-center gap-2">
        <Label className="w-full sm:w-auto" htmlFor="image-budget-mode">{t('imageBudget.mode')}</Label>
        <Select
          value={mode}
          disabled={saving || (!config.available && config.mode === 'off')}
          onValueChange={(value) => {
            if (value === 'on' || value === 'off' || value === 'auto') setDraft(value);
          }}
        >
          <SelectTrigger
            id="image-budget-mode"
            aria-label={t('imageBudget.mode')}
            className="min-w-36 flex-1 sm:w-44 sm:flex-none"
            aria-describedby="image-budget-hint"
          >
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="off">{t('imageBudget.off')}</SelectItem>
            <SelectItem value="auto" disabled={!config.available}>{t('imageBudget.auto')}</SelectItem>
            <SelectItem value="on" disabled={!config.available}>{t('imageBudget.on')}</SelectItem>
          </SelectContent>
        </Select>
        <Button
          type="button"
          disabled={!dirty || saving}
          onClick={save}
          aria-busy={saving}
          aria-label={t('imageBudget.save')}
        >
          {saving ? (
            <Loader2 aria-hidden className="size-4 motion-safe:animate-spin" />
          ) : (
            <Save aria-hidden className="size-4" />
          )}
          {t('common.save')}
        </Button>
        {dirty && <span role="status" className="basis-full text-xs text-muted-foreground sm:basis-auto">{t('gatewayCors.unsaved')}</span>}
      </div>
      <div id="image-budget-hint" className="space-y-1 text-xs leading-5 text-muted-foreground">
        {!config.available && (
          <p role="status" className="flex items-start gap-2 text-foreground">
            <Info aria-hidden className="mt-0.5 size-4 shrink-0" />
            {t('imageBudget.unavailable')}
          </p>
        )}
        {config.available && mode === 'off' && <p>{t('imageBudget.offHint')}</p>}
        {mode !== 'off' && config.available ? rules : (
          <details>
            <summary className="cursor-pointer py-1 font-medium text-foreground">{t('imageBudget.rules')}</summary>
            {rules}
          </details>
        )}
      </div>
    </section>
  );
}

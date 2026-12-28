'use client';

import {useEffect, useId, useRef} from 'react';
import {Plus, Trash2} from 'lucide-react';

import {useT} from '@/lib/i18n/provider';
import {modes, problem, type Mode, type PromptRow} from '@/lib/model-prompts';
import type {ModelInfo} from '@/lib/types';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {Textarea} from '@/components/ui/textarea';
import {Select, SelectContent, SelectItem, SelectTrigger, SelectValue} from '@/components/ui/select';

export function ModelPromptRules({rows, onChange, models, disabled}: {
  rows: PromptRow[];
  onChange: (value: PromptRow[]) => void;
  models: ModelInfo[];
  disabled: boolean;
}) {
  const t = useT();
  const list = useId();
  const adding = useRef(false);
  const lastId = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (adding.current) lastId.current?.focus();
    adding.current = false;
  }, [rows.length]);
  const update = (index: number, patch: Partial<PromptRow>) =>
    onChange(rows.map((row, i) => i === index ? {...row, ...patch} : row));
  return (
    <section className="mt-3 min-w-0 space-y-2.5 border-t pt-3" aria-labelledby={`${list}-title`}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h4 id={`${list}-title`} className="text-sm font-medium">
          {t('modelPrompts.title')}
          {rows.length > 0 && <span className="ml-2 text-xs tabular-nums text-muted-foreground">{rows.length}/256</span>}
        </h4>
        <Button type="button" size="sm" variant="outline" className="rounded-full text-xs"
          disabled={disabled || rows.length >= 256}
          onClick={() => {
            adding.current = true;
            onChange([...rows, {id: '', mode: 'append', text: ''}]);
          }}>
          <Plus aria-hidden className="size-3.5" />{t('modelPrompts.add')}
        </Button>
      </div>
      <p className="text-xs leading-5 text-muted-foreground">{t('modelPrompts.hint')}</p>
      <datalist id={list}>
        {Array.from(new Set(models.map(m => m.id))).map(id => <option key={id} value={id} />)}
      </datalist>
      {rows.map((row, index) => {
        const error = problem(rows, row, t);
        const textError = !!error && error === t('modelPrompts.required');
        const errorId = `${list}-error-${index}`;
        return (
          <fieldset key={index} className="min-w-0 space-y-2 rounded-2xl bg-background/60 p-3">
            <legend className="sr-only">{t('modelPrompts.title')} {index + 1}</legend>
            <div className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-2 sm:grid-cols-[minmax(0,1fr)_14rem_auto]">
              <Input className="col-span-2 h-9 w-full bg-background text-sm sm:col-span-1" list={list}
                ref={index === rows.length - 1 ? lastId : undefined}
                aria-label={t('modelPrompts.id')} placeholder={t('modelPrompts.id')}
                aria-invalid={!!error && !textError} aria-describedby={error && !textError ? errorId : undefined}
                value={row.id} disabled={disabled} autoComplete="off" spellCheck={false}
                onChange={e => update(index, {id: e.target.value})} />
              <Select value={row.mode} disabled={disabled}
                onValueChange={mode => update(index, {mode: mode as Mode})}>
                <SelectTrigger className="w-full min-w-0 bg-background" aria-label={t('modelPrompts.mode')}>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent className="max-w-[calc(100vw-1rem)]">
                  {modes.map(mode => (
                    <SelectItem key={mode} value={mode} className="whitespace-normal break-words">
                      {t(`modelPrompts.${mode}`)}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              <Button type="button" size="icon" variant="ghost" className="text-muted-foreground hover:text-destructive"
                aria-label={t('modelPrompts.remove')} title={t('modelPrompts.remove')} disabled={disabled}
                onClick={() => onChange(rows.filter((_, i) => i !== index))}>
                <Trash2 aria-hidden className="size-4" />
              </Button>
            </div>
            {row.mode === 'passthrough' ? (
              row.text && <p className="text-xs leading-5 text-muted-foreground">{t('modelPrompts.clearText')}</p>
            ) : (
              <Textarea value={row.text} rows={3} disabled={disabled}
                className="max-h-72 min-h-24 bg-background text-sm leading-relaxed"
                autoComplete="off" spellCheck={false}
                aria-label={t('modelPrompts.text')} placeholder={t('modelPrompts.text')}
                aria-invalid={textError} aria-describedby={textError ? errorId : undefined}
                onChange={e => update(index, {text: e.target.value})} />
            )}
            {error && <p role="alert" id={errorId} className="text-xs text-destructive">{error}</p>}
          </fieldset>
        );
      })}
      <details className="text-xs leading-5 text-muted-foreground">
        <summary className="cursor-pointer">{t('modelPrompts.details')}</summary>
        <p className="mt-1">{t('modelPrompts.prefix')}</p>
        <p>{t('modelPrompts.scope')}</p>
        <p>{t('modelPrompts.limit')}</p>
      </details>
    </section>
  );
}

'use client';

import {useId} from 'react';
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
  const update = (index: number, patch: Partial<PromptRow>) =>
    onChange(rows.map((row, i) => i === index ? {...row, ...patch} : row));
  return (
    <div className="mt-3 space-y-2 border-t pt-3">
      <div className="flex items-center justify-between gap-3">
        <div>
          <div className="text-xs font-medium">{t('modelPrompts.title')} · {rows.length}</div>
          <p className="mt-1 text-[11px] leading-4 text-muted-foreground">{t('modelPrompts.hint')}</p>
        </div>
        <Button type="button" size="sm" variant="outline" className="shrink-0 rounded-full"
          disabled={disabled || rows.length >= 256}
          onClick={() => onChange([...rows, {id: '', mode: 'append', text: ''}])}>
          <Plus className="size-3.5" />{t('modelPrompts.add')}
        </Button>
      </div>
      <datalist id={list}>
        {Array.from(new Set(models.map((m) => m.id))).map((id) => <option key={id} value={id} />)}
      </datalist>
      {rows.map((row, index) => {
        const error = problem(rows, row, t);
        return (
          <div key={index} className="space-y-2 rounded-2xl bg-background/60 p-3">
            <div className="flex flex-wrap items-center gap-2">
              <Input className="h-8 min-w-40 flex-1 bg-background text-xs" list={list}
                aria-label={t('modelPrompts.id')} placeholder={t('modelPrompts.id')}
                value={row.id} disabled={disabled} autoComplete="off"
                onChange={(e) => update(index, {id: e.target.value})} />
              <Select value={row.mode} disabled={disabled}
                onValueChange={(mode) => update(index, {mode: mode as Mode})}>
                <SelectTrigger className="h-8 w-44 bg-background text-xs" aria-label={t('modelPrompts.mode')}>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {modes.map((mode) => (
                    <SelectItem key={mode} value={mode}>{t('modelPrompts.' + mode)}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
              <Button type="button" size="icon" variant="ghost" className="size-8 text-muted-foreground hover:text-destructive"
                aria-label={t('modelPrompts.remove')} title={t('modelPrompts.remove')} disabled={disabled}
                onClick={() => onChange(rows.filter((_, i) => i !== index))}>
                <Trash2 className="size-4" />
              </Button>
            </div>
            {row.mode !== 'passthrough' && (
              <Textarea value={row.text} rows={3} disabled={disabled}
                className="max-h-72 min-h-20 bg-background text-xs"
                aria-label={t('modelPrompts.text')} placeholder={t('modelPrompts.text')}
                onChange={(e) => update(index, {text: e.target.value})} />
            )}
            {error && <p role="alert" className="text-xs text-destructive">{error}</p>}
          </div>
        );
      })}
    </div>
  );
}

import type {TFn} from '@/lib/i18n/provider';

export const modes = ['append', 'custom', 'passthrough'] as const;
export type Mode = typeof modes[number];
export type PromptRow = {id: string; mode: Mode; text: string};

export function readRules(value: unknown): PromptRow[] {
  return Object.entries((value ?? {}) as Record<string, {mode: Mode; text?: string}>)
      .map(([id, r]) => ({id, mode: r.mode, text: r.text ?? ''}));
}

export function problem(rows: PromptRow[], row: PromptRow, t: TFn) {
  const id = row.id.trim();
  if (!id || /[\s\x00]/.test(id) || new TextEncoder().encode(id).length > 256) return t('modelPrompts.invalid');
  if (rows.some((other) => other !== row && other.id.trim() === id)) return t('modelPrompts.duplicate');
  if (row.mode !== 'passthrough' &&
      (!row.text.trim() || row.text.includes('\0') || new TextEncoder().encode(row.text).length > 65536)) return t('modelPrompts.required');
}

export function encodeRules(rows: PromptRow[], t: TFn) {
  let total = 0;
  if (rows.length > 256) throw new Error(t('modelPrompts.limit'));
  for (const row of rows) {
    const error = problem(rows, row, t);
    if (error) throw new Error(error);
    if (row.mode !== 'passthrough') total += new TextEncoder().encode(row.text).length;
    if (total > 1048576) throw new Error(t('modelPrompts.limit'));
  }
  return Object.fromEntries(rows.map(({id, mode, text}) =>
    [id.trim(), mode === 'passthrough' ? {mode} : {mode, text}]));
}

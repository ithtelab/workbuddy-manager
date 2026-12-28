import type {TFn} from '@/lib/i18n/provider';
import type {UpstreamConfig} from '@/lib/types';

export const modes = ['append', 'custom', 'passthrough'] as const;
export type Mode = typeof modes[number];
export type PromptRow = {id: string; mode: Mode; text: string};

const utf8 = new TextEncoder();
const validId = (id: string) => !!id && !/[\s\p{Cc}\p{Cs}]/u.test(id) && utf8.encode(id).length <= 256;
const validText = (text: string) => !!text.trim() && !text.includes('\0') && !/\p{Cs}/u.test(text) && utf8.encode(text).length <= 65536;
const isMode = (mode: unknown): mode is Mode => modes.some(m => m === mode);

function record(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

export function readRules(value: unknown): PromptRow[] {
  if (value === undefined) return [];
  if (!record(value) || Object.keys(value).length > 256) throw Error('prompt.models');
  let total = 0;
  return Object.entries(value).map(([id, r]) => {
    if (!validId(id) || !record(r) || !isMode(r.mode) ||
        Object.keys(r).some(k => k !== 'mode' && k !== 'text')) throw Error('prompt.models');
    const text = r.text === undefined ? '' : r.text;
    if (typeof text !== 'string' || (r.mode === 'passthrough' ? !!text : !validText(text))) {
      throw Error('prompt.models');
    }
    total += utf8.encode(text).length;
    if (total > 1048576) throw Error('prompt.models');
    return {id, mode: r.mode, text};
  });
}

// 配置也可能由管理员手动编辑。读不到有效结构时禁止回写，不能把损坏的规则当作空列表。
export function promptSnapshot(cfg?: UpstreamConfig | null) {
  try {
    const raw = cfg?.prompt === undefined ? {} : cfg.prompt;
    if (cfg?.prompt_invalid || !record(raw)) throw Error('prompt');
    const {models, ...global} = raw;
    if (Object.keys(global).some(k => k !== 'mode' && k !== 'file') ||
        (global.mode !== undefined && !isMode(global.mode)) ||
        (global.file !== undefined && typeof global.file !== 'string')) throw Error('prompt');
    const revision = typeof cfg?.prompt_revision === 'string' ? cfg.prompt_revision : '';
    return {invalid: false, revision, global, rows: readRules(models)};
  } catch {
    return {invalid: true, revision: '', global: {}, rows: [] as PromptRow[]};
  }
}

export function sameRules(a: PromptRow[], b: PromptRow[]) {
  if (a === b) return true;
  if (a.length !== b.length || new Set(a.map(row => row.id)).size !== a.length) return false;
  const byId = new Map(b.map(row => [row.id, row]));
  return byId.size === b.length && a.every(row => {
    const other = byId.get(row.id);
    return other?.mode === row.mode && other.text === row.text;
  });
}

/** 保存成功必须带回新版本和完整规则。高级 JSON 只改全局时也核对原有模型规则。 */
export function confirmedPrompt(before: ReturnType<typeof promptSnapshot>, patch: Record<string, unknown>,
    saved?: UpstreamConfig) {
  const after = promptSnapshot(saved);
  if (saved?.available === false || !after.revision || !record(saved?.prompt)) return false;
  const expected = {...before.global, ...patch};
  return String(expected.mode ?? 'passthrough').trim().toLowerCase() === (saved.prompt.mode ?? 'passthrough') &&
    String(expected.file ?? '').trim() === (saved.prompt.file ?? '') &&
    sameRules(patch.models === undefined ? before.rows : readRules(patch.models), after.rows);
}

export function problem(rows: PromptRow[], row: PromptRow, t: TFn) {
  const id = row.id.trim();
  if (!validId(id) || /\p{Cc}/u.test(row.id)) return t('modelPrompts.invalid');
  if (rows.some((other) => other !== row && other.id.trim() === id)) return t('modelPrompts.duplicate');
  if (row.mode !== 'passthrough' && !validText(row.text)) return t('modelPrompts.required');
}

export function encodeRules(rows: PromptRow[], t: TFn) {
  let total = 0;
  if (rows.length > 256) throw new Error(t('modelPrompts.limit'));
  for (const row of rows) {
    const error = problem(rows, row, t);
    if (error) throw new Error(error);
    if (row.mode !== 'passthrough') total += utf8.encode(row.text).length;
    if (total > 1048576) throw new Error(t('modelPrompts.limit'));
  }
  return Object.fromEntries(rows.map(({id, mode, text}) =>
    [id.trim(), mode === 'passthrough' ? {mode} : {mode, text}]));
}

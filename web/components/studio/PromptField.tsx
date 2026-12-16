'use client';

import {useEffect, useState} from 'react';
import {Loader2, Sparkles} from 'lucide-react';

import {Button} from '@/components/ui/button';
import {Label} from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {Switch} from '@/components/ui/switch';
import {Textarea} from '@/components/ui/textarea';
import {errText, studioApi} from '@/lib/api';
import {fmtCredit} from '@/lib/format';
import {notify} from '@/lib/toast';
import {useT} from '@/lib/i18n/provider';
import type {Realm} from '@/lib/realm-context';
import type {CatalogModel} from '@/lib/types';
import {capOptimizedPrompt} from '@/components/studio/prompt-limits';
import {
  optimizerKey,
  parseOptimizer,
  readJson,
  writeJson,
} from '@/components/studio/studio-storage';

type Props = {
  value: string;
  onChange: (next: string) => void;
  /** 决定优化指令：出图补构图光线，出片补镜头运动与节奏 */
  kind: 'image' | 'video';
  realm: Realm;
  /** 优化器可选的模型（只列聊天模型；媒体模型不能拿去聊天） */
  chatModels: CatalogModel[];
  disabled?: boolean;
  /** 优化本身也消耗积分，交给页面累计展示 */
  onCredit?: (credit: number) => void;
};

/**
 * 提示词输入框 + 可选的「LLM 提示词优化」。
 *
 * 优化是**可选**的一步：开关默认关着，开了才出现模型选择与「优化」按钮。点下去
 * 用选中的聊天模型把原始描述改写得更出片，结果**回填进输入框**而不是直接拿去
 * 生成 —— 用户可以再手改，最终送出去的是他确认过的文本。
 */
export function PromptField({
  value,
  onChange,
  kind,
  realm,
  chatModels,
  disabled,
  onCredit,
}: Props) {
  const t = useT();
  const [optimize, setOptimize] = useState(false);
  const storageKey = optimizerKey(kind, realm);
  const [model, setModelState] = useState('');
  const [busy, setBusy] = useState(false);

  // 模型列表变了（切版本、目录刷新）就重新对一次：上次选过的模型还在就沿用它，
  // 不在了（目录里已经没有）才退回第一个。选择记在浏览器本地，按台与版本分开。
  useEffect(() => {
    const remembered = parseOptimizer(readJson(storageKey))?.model ?? '';
    setModelState(
      remembered && chatModels.some((m) => m.id === remembered)
        ? remembered
        : (chatModels[0]?.id ?? ''),
    );
  }, [chatModels, storageKey]);

  const setModel = (next: string) => {
    setModelState(next);
    writeJson(storageKey, {model: next});
  };

  const run = async () => {
    const raw = value.trim();
    if (!raw || busy) return;
    if (!model) {
      notify.err(t('studio.optimizeNoModel'));
      return;
    }
    setBusy(true);
    const pending = notify.info(t('studio.optimizing'));
    try {
      const res = await studioApi.optimizePrompt({prompt: raw, kind, model, realm});
      notify.dismiss(pending);
      const optimized = capOptimizedPrompt(res.prompt);
      if (!optimized) {
        notify.err(t('studio.optimizeEmpty'));
        return;
      }
      onChange(optimized);
      if (typeof res.credit === 'number') onCredit?.(res.credit);
      notify.ok(
        t('studio.optimizeDone'),
        typeof res.credit === 'number'
          ? t('studio.creditCost', {v: fmtCredit(res.credit)})
          : undefined,
      );
    } catch (e) {
      notify.dismiss(pending);
      notify.err(t('studio.optimizeFailed'), errText(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-2">
      <div className="flex items-center justify-between gap-2">
        <Label htmlFor="studio-prompt" className="text-xs">
          {t('studio.prompt')}
        </Label>
        <div className="flex items-center gap-2">
          <Switch
            id="studio-optimize"
            checked={optimize}
            disabled={disabled}
            onCheckedChange={setOptimize}
          />
          <Label htmlFor="studio-optimize" className="text-[11px] text-muted-foreground">
            {t('studio.optimize')}
          </Label>
        </div>
      </div>

      <Textarea
        id="studio-prompt"
        value={value}
        rows={5}
        disabled={disabled}
        onChange={(e) => onChange(e.target.value)}
        placeholder={t(kind === 'video' ? 'studio.promptVideoPlaceholder' : 'studio.promptImagePlaceholder')}
        className="bg-background text-xs leading-5"
      />

      {optimize && (
        <div className="flex flex-wrap items-center gap-2 rounded-[12px] bg-background/60 p-2">
          <span className="text-[11px] text-muted-foreground">{t('studio.optimizeModel')}</span>
          <Select value={model} onValueChange={setModel} disabled={disabled || busy}>
            <SelectTrigger className="h-8 min-w-[160px] text-xs" aria-label={t('studio.optimizeModel')}>
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {chatModels.map((m) => (
                <SelectItem key={m.id} value={m.id}>
                  {m.name || m.id}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          <Button
            size="sm"
            className="h-8"
            disabled={disabled || busy || !value.trim() || !model}
            onClick={run}
          >
            {busy ? <Loader2 className="animate-spin" /> : <Sparkles />}
            {t('studio.optimizeRun')}
          </Button>
          <p className="basis-full text-[10px] leading-4 text-muted-foreground">
            {t('studio.optimizeHint')}
          </p>
        </div>
      )}
    </div>
  );
}

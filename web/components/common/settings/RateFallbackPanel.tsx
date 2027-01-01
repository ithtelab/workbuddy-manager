'use client';

/**
 * 「设置 → 模型管理」：6004 限流自动回退规则。
 *
 * 默认为空（opt-in），避免在未告知管理员的情况下从免费模型静默切到付费模型消耗积分。
 * 规则只在当前请求触发上游 6004 / model_cooling 限流时生效，最多重试一次；原模型冷却
 * 恢复后，后续请求仍优先使用原模型。
 */
import {useCallback, useEffect, useState} from 'react';
import {Plus, Trash2} from 'lucide-react';

import {settingsApi} from '@/lib/api';
import {useT} from '@/lib/i18n/provider';
import {RichText} from '@/lib/i18n/rich-text';
import {notify} from '@/lib/toast';
import type {ModelInfo} from '@/lib/types';
import {Button} from '@/components/ui/button';
import {Label} from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';

export function RateFallbackPanel({
  models,
  isAdmin,
}: {
  models: ModelInfo[];
  isAdmin: boolean;
}) {
  const t = useT();
  const [rules, setRules] = useState<Record<string, string>>({});
  const [source, setSource] = useState('');
  const [target, setTarget] = useState('');
  const [saving, setSaving] = useState(false);

  const load = useCallback(async () => {
    try {
      const data = await settingsApi.rateFallback();
      setRules(data ?? {});
    } catch {
      setRules({});
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const save = async (next: Record<string, string>, okMsg: string) => {
    setSaving(true);
    try {
      const saved = await settingsApi.saveRateFallback(next);
      setRules(saved ?? next);
      notify.ok(okMsg);
    } catch (exc) {
      notify.err(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="space-y-4">
      <div className="rounded-[20px] bg-muted p-4">
        <div className="mb-1 text-sm font-medium">{t('settings.rateFallbackTitle')}</div>
        <div className="mb-3 text-[11px] text-muted-foreground">
          <RichText text={t('settings.rateFallbackDesc')} />
        </div>
        <div className="grid grid-cols-1 items-end gap-3 sm:grid-cols-4">
          <div className="space-y-1.5">
            <Label className="text-[11px] text-muted-foreground">{t('settings.rateFallbackSource')}</Label>
            <Select value={source} onValueChange={setSource} disabled={!isAdmin || saving}>
              <SelectTrigger className="bg-background" aria-label={t('settings.rateFallbackSource')}>
                <SelectValue placeholder={t('chat.selectModel')} />
              </SelectTrigger>
              <SelectContent>
                {models.map((m) => (
                  <SelectItem key={m.id} value={m.id}>{m.id}</SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          <div className="space-y-1.5">
            <Label className="text-[11px] text-muted-foreground">{t('settings.rateFallbackTarget')}</Label>
            <Select value={target} onValueChange={setTarget} disabled={!isAdmin || saving}>
              <SelectTrigger className="bg-background" aria-label={t('settings.rateFallbackTarget')}>
                <SelectValue placeholder={t('chat.selectModel')} />
              </SelectTrigger>
              <SelectContent>
                {models.map((m) => (
                  <SelectItem key={m.id} value={m.id}>{m.id}</SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          <div className="sm:col-span-2">
            <Button
              className="rounded-full"
              disabled={!isAdmin || saving || !source || !target || source === target}
              onClick={() => {
                void save({...rules, [source]: target}, t('settings.rateFallbackSaved'));
                setSource('');
                setTarget('');
              }}
            >
              <Plus />
              {t('settings.rateFallbackAdd')}
            </Button>
          </div>
        </div>
      </div>

      <div className="overflow-hidden rounded-[20px] bg-muted">
        <Table>
          <TableHeader>
            <TableRow className="border-b border-border/60 hover:bg-transparent">
              <TableHead className="pl-4 text-[11px] text-muted-foreground">{t('settings.rateFallbackSource')}</TableHead>
              <TableHead className="text-[11px] text-muted-foreground">{t('settings.rateFallbackTarget')}</TableHead>
              {isAdmin && <TableHead className="pr-4 text-right text-[11px] text-muted-foreground">{t('accounts.colActions')}</TableHead>}
            </TableRow>
          </TableHeader>
          <TableBody>
            {Object.entries(rules).map(([src, dst]) => (
              <TableRow key={src} className="border-b border-border/40">
                <TableCell className="pl-4 font-mono text-xs">{src}</TableCell>
                <TableCell className="font-mono text-xs text-muted-foreground">{dst}</TableCell>
                {isAdmin && (
                  <TableCell className="pr-4 text-right">
                    <Button
                      variant="ghost"
                      size="icon"
                      className="h-7 w-7 rounded-md text-red-500 hover:text-red-600"
                      disabled={saving}
                      onClick={() => {
                        const next = {...rules};
                        delete next[src];
                        void save(next, t('settings.rateFallbackRemoved'));
                      }}
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </Button>
                  </TableCell>
                )}
              </TableRow>
            ))}
          </TableBody>
        </Table>
        {!Object.keys(rules).length && (
          <div className="py-10 text-center text-xs text-muted-foreground">
            {t('settings.rateFallbackEmpty')}
          </div>
        )}
      </div>
    </div>
  );
}

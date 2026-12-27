'use client';

import {useState} from 'react';
import {AlertTriangle, Link2, Loader2, Minus, Plus, Route} from 'lucide-react';
import {useI18n} from '@/lib/i18n/provider';
import type {ProxyRoute} from '@/lib/types';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {Label} from '@/components/ui/label';
import {Switch} from '@/components/ui/switch';
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/animate-ui/radix/dialog';

export type RouteDraft = {name: string; url: string; weight: number; enabled: boolean};

type Props = {
  route?: ProxyRoute;
  saving: boolean;
  onClose: () => void;
  onSave: (draft: RouteDraft) => Promise<void>;
};

export function ProxyRouteDialog({route, saving, onClose, onSave}: Props) {
  const {t} = useI18n();
  const [name, setName] = useState(route?.name ?? '');
  const [url, setUrl] = useState(route?.masked ?? '');
  const [urlFocused, setUrlFocused] = useState(false);
  const [weight, setWeight] = useState(String(route?.weight ?? 100));
  const [enabled, setEnabled] = useState(route?.enabled ?? true);
  const invalidName = !route && !!name.trim() && (!/^[A-Za-z0-9._-]{1,32}$/.test(name.trim()) ||
    ['__direct__', '__pool__', '.', '..'].includes(name.trim()));
  const value = Number(weight.trim() || 100);
  const invalidWeight = !/^\d*$/.test(weight.trim()) || value < 1 || value > 1000;
  const canSave = !saving && !!name.trim() && !!url.trim() && !invalidName && !invalidWeight;
  // 失焦时只显示脱敏地址，提交始终使用原值。已保存的密码不会从服务端返回。
  const preview = url.replace(/^(\s*[^:]+:\/\/[^:/@]*:).*@/, '$1***@');
  const inputStyle = 'h-11 rounded-xl border-input bg-background text-sm shadow-xs placeholder:text-sm focus-visible:bg-background focus-visible:ring-2 focus-visible:ring-ring/30';

  function step(delta: number) {
    setWeight(String(Math.max(1, Math.min(1000, (Number.isFinite(value) ? value : 100) + delta))));
  }

  return (
    <Dialog open onOpenChange={(open) => { if (!open && !saving) onClose(); }}>
      <DialogContent className="max-w-md grid-cols-[minmax(0,1fr)] grid-rows-[auto_minmax(0,1fr)_auto]">
        <DialogHeader className="flex-row items-center gap-3 px-5 pt-5 pr-12 pb-4 sm:px-6 [@media(max-height:480px)]:py-3">
          <div className="grid size-10 shrink-0 place-items-center rounded-xl bg-blue-500/10 text-blue-600 dark:text-blue-400">
            <Route className="size-5" aria-hidden="true" />
          </div>
          <div className="min-w-0">
            <DialogTitle className="leading-6">{route ? t('settings.proxyEdit') : t('settings.proxyAdd')}</DialogTitle>
            <DialogDescription className="pt-0.5 leading-4 [@media(max-height:480px)]:sr-only">
              {t('settings.proxyDialogDesc')}
            </DialogDescription>
          </div>
        </DialogHeader>
        <DialogBody>
          <form id="proxy-route-form" className="space-y-4 px-5 pt-1 pb-4 sm:px-6" onSubmit={(e) => {
            e.preventDefault();
            if (canSave) void onSave({name: name.trim(), url: url.trim(), weight: value, enabled});
          }}>
            <div className="space-y-2">
              <Label htmlFor="route-name" className="text-sm">{t('settings.proxyName')}</Label>
              <Input id="route-name" className={inputStyle} value={name} disabled={!!route}
                     autoComplete="off" autoCapitalize="none" spellCheck={false}
                     aria-invalid={invalidName} aria-describedby={invalidName ? 'route-name-error' : undefined}
                     placeholder={t('settings.proxyNamePlaceholder')} onChange={(e) => setName(e.target.value)} />
              {invalidName && <p id="route-name-error" role="alert" className="text-xs text-destructive">{t('settings.proxyNameInvalid')}</p>}
            </div>
            <div className="space-y-2">
              <Label htmlFor="route-url" className="text-sm">{t('settings.proxyUrl')}</Label>
              <div className="relative">
                <Link2 aria-hidden="true" className="pointer-events-none absolute top-1/2 left-3 size-4 -translate-y-1/2 text-muted-foreground" />
                <Input id="route-url" className={inputStyle + ' pl-9'} inputMode="url"
                       autoComplete="off" autoCapitalize="none" spellCheck={false} aria-describedby="route-url-hint"
                       placeholder="socks5://proxy.example.com:1080"
                       value={urlFocused ? url : preview} onFocus={() => setUrlFocused(true)}
                       onBlur={() => setUrlFocused(false)} onChange={(e) => setUrl(e.target.value)} />
              </div>
              <p id="route-url-hint" className="text-xs leading-5 text-muted-foreground">
                {route && url.includes('***') ? t('settings.proxyKeepPassword') : t('settings.proxyUrlHint')}
              </p>
            </div>
            <div className="space-y-1.5 border-t border-border/70 pt-4">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <Label htmlFor="route-weight" className="text-sm">{t('settings.proxyWeight')}</Label>
                <div className="flex items-center rounded-xl border border-input bg-background p-0.5 shadow-xs">
                  <Button type="button" variant="ghost" size="icon" className="size-8 rounded-lg"
                          aria-label={t('settings.proxyWeightDown')} disabled={value <= 1} onClick={() => step(-1)}>
                    <Minus className="size-4" />
                  </Button>
                  <input id="route-weight" className="h-8 w-14 rounded-lg bg-transparent text-center text-sm font-medium tabular-nums outline-none focus-visible:ring-2 focus-visible:ring-ring/60"
                         inputMode="numeric" value={weight} placeholder="100"
                         aria-describedby="route-weight-hint" aria-invalid={invalidWeight}
                         onChange={(e) => setWeight(e.target.value)}
                         onKeyDown={(e) => {
                           if (e.key === 'ArrowUp' || e.key === 'ArrowDown') {
                             e.preventDefault();
                             step(e.key === 'ArrowUp' ? 1 : -1);
                           }
                         }} />
                  <Button type="button" variant="ghost" size="icon" className="size-8 rounded-lg"
                          aria-label={t('settings.proxyWeightUp')} disabled={value >= 1000} onClick={() => step(1)}>
                    <Plus className="size-4" />
                  </Button>
                </div>
              </div>
              <p id="route-weight-hint" className={invalidWeight ? 'text-xs leading-5 text-destructive' : 'text-xs leading-5 text-muted-foreground'}>
                {invalidWeight ? t('settings.proxyWeightInvalid') : t('settings.proxyWeightHint')}
              </p>
            </div>
            <div className="space-y-2">
              <div className="flex min-h-8 items-center justify-between gap-3">
                <Label htmlFor="route-enabled" className="cursor-pointer text-sm">{t('settings.proxyInPool')}</Label>
                <Switch id="route-enabled" checked={enabled} onCheckedChange={setEnabled}
                        aria-describedby={enabled ? undefined : 'route-disabled-hint'}
                        className="h-6 w-11 data-[state=checked]:bg-blue-600 [&>span]:size-5 [&>span]:bg-white [&>span[data-state=checked]]:translate-x-[22px]" />
              </div>
              {!enabled && (
                <p id="route-disabled-hint" role="status" className="flex items-start gap-2 rounded-xl bg-amber-500/10 px-3 py-2 text-xs leading-5 text-amber-800 dark:text-amber-200">
                  <AlertTriangle aria-hidden="true" className="mt-0.5 size-4 shrink-0" />
                  {t('settings.proxyRouteOff')}
                </p>
              )}
            </div>
          </form>
        </DialogBody>
        <DialogFooter className="gap-3 border-t border-border/70 px-5 sm:px-6 [@media(max-height:480px)]:py-2">
          <Button type="button" variant="outline" className="h-10 flex-1 rounded-xl sm:flex-none sm:px-6"
                  disabled={saving} onClick={onClose}>{t('common.cancel')}</Button>
          <Button type="submit" form="proxy-route-form" className="h-10 flex-1 rounded-xl sm:flex-none sm:px-8"
                  disabled={!canSave}>
            {saving && <Loader2 className="size-4 animate-spin" />}
            {t('common.save')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

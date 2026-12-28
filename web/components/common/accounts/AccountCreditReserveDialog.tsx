'use client';

import {useId, useLayoutEffect, useRef, useState} from 'react';
import {Coins, Loader2} from 'lucide-react';
import {accountApi, errText} from '@/lib/api';
import {useT} from '@/lib/i18n/provider';
import {notify} from '@/lib/toast';
import type {Account} from '@/lib/types';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {Label} from '@/components/ui/label';
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/animate-ui/radix/dialog';

type Props = {
  account: Account | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onSaved: () => void;
  upstreamId?: number | null;
};

export function AccountCreditReserveDialog({account, open, ...props}: Props) {
  if (!open || !account) return null;
  // 不同分组可以有同名文件。每次打开、切换分组或改选账号都使用独立草稿。
  return <ReserveEditor key={JSON.stringify([props.upstreamId, account.file, account.uid])}
                        account={account} {...props} />;
}

function ReserveEditor({account, upstreamId, onOpenChange, onSaved}: Omit<Props, 'open'> & {account: Account}) {
  const t = useT();
  const id = useId();
  const [value, setValue] = useState(String(account.credit_reserve ?? 0));
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  // 同一帧内的重复提交也只能写一次。卸载后忽略尚未返回的那次请求。
  const inFlight = useRef(false);
  useLayoutEffect(() => () => { inFlight.current = false; }, []);

  const name = account.nickname || account.uid || account.file;
  const raw = value.trim();
  const points = Number(raw);
  const invalid = raw !== '' && (!/^\d+$/.test(raw) || points > 1_000_000);
  const canSave = raw !== '' && !invalid && !saving;

  function edit(next: string) {
    setValue(next);
    setError('');
  }

  async function save() {
    if (!canSave || inFlight.current) return;
    inFlight.current = true;
    setSaving(true);
    setError('');
    try {
      const result = await accountApi.setCreditReserve(account.file, points, upstreamId, account.uid || undefined);
      // 旧请求不能关闭新账号的弹窗，也不能刷新错误的分组。
      if (!inFlight.current) return;
      if (!result.ok || result.file !== account.file || result.credit_reserve !== points) {
        setError(t('accounts.creditReserveFailed'));
        return;
      }
      // reload_triggered 仅表示请求过重载，无法证明上游版本支持保留积分。
      notify.info(
        points ? t('accounts.creditReserveSaved', {points: String(points)}) : t('accounts.creditReserveCleared'),
        t('accounts.creditReservePending'),
      );
      onOpenChange(false);
      onSaved();
    } catch (e) {
      if (inFlight.current) setError(errText(e));
    } finally {
      if (inFlight.current) {
        inFlight.current = false;
        setSaving(false);
      }
    }
  }

  return (
    <Dialog open onOpenChange={onOpenChange}>
      <DialogContent className="max-w-md grid-cols-[minmax(0,1fr)] grid-rows-[auto_minmax(0,1fr)_auto]"
                     showCloseButton={!saving}
                     onEscapeKeyDown={(e) => { if (saving) e.preventDefault(); }}
                     onInteractOutside={(e) => { if (saving) e.preventDefault(); }}>
        <DialogHeader className="flex-row items-center gap-3 px-5 pt-5 pr-12 pb-4 sm:pl-6 [@media(max-height:480px)]:py-3">
          <div className="grid size-10 shrink-0 place-items-center rounded-xl bg-blue-500/10 text-blue-600 dark:text-blue-400">
            <Coins className="size-5" aria-hidden="true" />
          </div>
          <div className="min-w-0">
            <DialogTitle className="leading-6">{t('accounts.creditReserveTitle')}</DialogTitle>
            <DialogDescription className="truncate pt-0.5 text-sm leading-5" title={name}>{name}</DialogDescription>
          </div>
        </DialogHeader>
        <DialogBody>
          <form id={id} aria-busy={saving} className="space-y-4 px-5 pt-1 pb-4 sm:px-6"
                onSubmit={(e) => { e.preventDefault(); void save(); }}>
            <div className="space-y-2">
              <Label htmlFor={id + '-points'} className="text-sm">{t('accounts.creditReserveLabel')}</Label>
              <div className="flex items-center gap-2">
                <Input id={id + '-points'} inputMode="numeric" autoComplete="off" required
                       className="h-11 rounded-xl border-input bg-background font-medium tabular-nums shadow-xs focus-visible:bg-background focus-visible:ring-ring/30"
                       value={value} disabled={saving} onFocus={(e) => e.target.select()}
                       onChange={(e) => edit(e.target.value)} aria-invalid={invalid} aria-describedby={id + '-hint'} />
                <Button type="button" variant="outline" className="h-11 rounded-xl px-3"
                        disabled={saving || raw === '0'} onClick={() => edit('0')}>
                  {t('accounts.creditReserveReset')}
                </Button>
              </div>
              <p id={id + '-hint'} aria-live="polite"
                 className={invalid ? 'text-xs leading-5 text-destructive' : 'text-xs leading-5 text-muted-foreground'}>
                {invalid ? t('accounts.creditReserveInvalid') : t('accounts.creditReserveHint')}
              </p>
              {error && <p role="alert" className="text-sm leading-5 text-destructive [overflow-wrap:anywhere]">{error}</p>}
              {((account.credit_reserve ?? 0) > 0 || (account.active_credit_reserve ?? 0) > 0) &&
                raw === String(account.credit_reserve ?? 0) && (
                <p className="text-xs leading-5 text-muted-foreground">
                  {account.credit_reserve === account.active_credit_reserve
                    ? t('accounts.creditReserveActive') : t('accounts.creditReservePending')}
                </p>
              )}
            </div>
            <div className="space-y-2 border-t border-border/70 pt-3 text-sm leading-relaxed">
              <p>{t('accounts.creditReserveChecks')}</p>
              <p>{t('accounts.creditReserveRule')}</p>
              <p className="text-xs leading-5 text-muted-foreground">{t('accounts.creditReserveLimits')}</p>
            </div>
          </form>
        </DialogBody>
        <DialogFooter className="gap-3 border-t border-border/70 px-5 sm:px-6 [@media(max-height:480px)]:py-2">
          <Button type="button" variant="outline" className="h-11 flex-1 rounded-xl sm:flex-none sm:px-6"
                  disabled={saving} onClick={() => onOpenChange(false)}>{t('common.cancel')}</Button>
          <Button type="submit" form={id} className="h-11 flex-1 rounded-xl sm:flex-none sm:px-8" disabled={!canSave}>
            {saving && <Loader2 className="size-4 motion-safe:animate-spin" aria-hidden="true" />}
            {t('common.save')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

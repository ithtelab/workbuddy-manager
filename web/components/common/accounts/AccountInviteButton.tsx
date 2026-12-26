'use client';

import {useId, useState} from 'react';
import {Link2} from 'lucide-react';
import {inviteStorageKey, parseInviteLink, readInviteLink, writeInviteLink} from '@/lib/account-invite';
import {useAuth} from '@/lib/auth-context';
import {BASE_PATH} from '@/lib/base-path';
import {useT} from '@/lib/i18n/provider';
import {notify} from '@/lib/toast';
import type {Account} from '@/lib/types';
import {Button} from '@/components/ui/button';
import {CopyButton} from '@/components/ui/copy-button';
import {Textarea} from '@/components/ui/textarea';
import {
  Dialog, DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader,
  DialogTitle, DialogTrigger,
} from '@/components/animate-ui/radix/dialog';

export function AccountInviteButton({account}: {account: Account}) {
  const {me, verifiedUsername} = useAuth();
  const t = useT();
  if (!verifiedUsername || me?.username !== verifiedUsername) return null;
  const key = inviteStorageKey(BASE_PATH, me, account);
  if (!key) return null;
  return (
    <Dialog key={key}>
      <DialogTrigger asChild>
        <Button variant="ghost" size="icon" className="size-7 rounded-md"
          title={t('accounts.inviteTitle')} aria-label={t('accounts.inviteTitle')}>
          <Link2 className="size-3.5" aria-hidden />
        </Button>
      </DialogTrigger>
      <DialogContent className="max-w-md">
        <DialogHeader>
          <DialogTitle>{t('accounts.inviteTitle')}</DialogTitle>
          <DialogDescription className="break-all">
            {account.nickname && account.nickname + ' · '}{account.uid}
          </DialogDescription>
        </DialogHeader>
        <InviteEditor storageKey={key} />
      </DialogContent>
    </Dialog>
  );
}

// 弹窗打开才读取。关闭后丢弃未保存的草稿，重新打开可看到其他标签页的修改。
function InviteEditor({storageKey}: {storageKey: string}) {
  const t = useT();
  const id = useId();
  const [saved, setSaved] = useState(() => readInviteLink(storageKey));
  const [draft, setDraft] = useState(saved);
  const link = parseInviteLink(draft);
  const invalid = !!draft.trim() && !link;

  function save(value: string | null) {
    if (!writeInviteLink(storageKey, value)) {
      notify.err(t('accounts.inviteStorageError'));
      return;
    }
    setSaved(value ?? '');
    setDraft(value ?? '');
    notify.ok(value ? t('accounts.inviteSaved') : t('accounts.inviteCleared'));
  }

  return (
    <>
      <DialogBody>
        <div className="space-y-2 px-6 pb-1">
          <label htmlFor={id} className="block text-sm">{t('accounts.inviteHint')}</label>
          <Textarea id={id} value={draft} dir="ltr" inputMode="url"
            className="max-h-32 resize-none break-all" rows={3} maxLength={256}
            autoComplete="off" autoCapitalize="none" spellCheck={false}
            placeholder="https://www.codebuddy.cn/fission/?inviteCode=…"
            aria-invalid={invalid} aria-describedby={id + '-help'}
            onChange={(event) => setDraft(event.target.value)}
          />
          <div id={id + '-help'} className="space-y-1 text-xs leading-relaxed text-muted-foreground">
            {invalid && <p role="alert" className="text-destructive">{t('accounts.inviteInvalid')}</p>}
            <p>{t('accounts.inviteLocal')}</p>
          </div>
        </div>
      </DialogBody>
      <DialogFooter className="flex-wrap">
        {saved && (
          <Button variant="ghost" className="mr-auto rounded-full text-destructive" onClick={() => save(null)}>
            {t('common.clear')}
          </Button>
        )}
        <Button variant="outline" className="rounded-full" disabled={!link || link === saved}
          onClick={() => save(link)}>
          {t('common.save')}
        </Button>
        <CopyButton key={link} value={link} showLabel size="sm" variant="default" className="h-9 rounded-full" />
      </DialogFooter>
    </>
  );
}

'use client';

import {useEffect, useMemo, useState} from 'react';
import {RefreshCw, TriangleAlert, Users, Zap, CheckCircle2} from 'lucide-react';
import {notify} from '@/lib/toast';
import {useT} from '@/lib/i18n/provider';
import {accountApi, errText} from '@/lib/api';
import type {Account} from '@/lib/types';
import {availabilityLabelKey, availabilityOf, availabilityTitleKey, needsRelogin} from '@/lib/account-status';
import {Badge} from '@/components/ui/badge';
import {Button} from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/animate-ui/radix/dialog';
import {AddAccountDialog, type ReloginTarget} from './AddAccountDialog';

/**
 * 重登队列只收可尝试修复凭证的系统禁用账号，排除上游账号封禁。
 */
export function ReloginQueueDialog({
  open,
  onOpenChange,
  accounts,
  upstreamId,
  onSuccess,
  adminApiEnabled,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** 已合并池状态、并按当前版本过滤后的账号列表 */
  accounts: Account[];
  upstreamId?: number | null;
  onSuccess?: (uid?: string) => void;
  /** 上游「账号管理接口」（admin.enabled）开关；false = 未开启，解封不可用 */
  adminApiEnabled?: boolean | null;
}) {
  const t = useT();
  // 从打开扫码框起锁定账号和分组。心跳更新可能改变队列顺序，甚至清空队列。
  const [login, setLogin] = useState<{target: ReloginTarget; upstreamId?: number | null} | null>(null);
  useEffect(() => {
    if (!open || login?.upstreamId !== upstreamId) setLogin(null);
  }, [open, upstreamId, login]);
  const [busyFile, setBusyFile] = useState<string | null>(null);
  const [selectedIndex, setSelectedIndex] = useState(0);

  // 用户主动停用及上游封禁都不进入重登队列。
  const queue = useMemo(
    () => accounts.filter(needsRelogin),
    [accounts],
  );

  // 账号解禁离开队列或总数缩减时，防止下标越界
  useEffect(() => {
    if (selectedIndex >= queue.length) {
      setSelectedIndex(Math.max(0, queue.length - 1));
    }
  }, [queue.length, selectedIndex]);

  const current = queue[selectedIndex] ?? queue[0];

  function startLogin(account: Account) {
    setLogin({
      upstreamId,
      target: {
        uid: account.uid, nickname: account.nickname, file: account.file, proxy: account.proxy ?? '',
        realm: account.realm ?? 'cn', panel_disabled: account.disabled_by_panel === true,
      },
    });
  }

  function loginHint(account: Account) {
    return t(availabilityTitleKey('needsRelogin', account) ?? 'accounts.badgeNeedsReloginTitle');
  }

  /** ping 测试 = 连通性测试（与账号行内那个 Zap 按钮同一接口） */
  async function ping(a: Account) {
    setBusyFile(a.file);
    try {
      const res = await accountApi.test(a.file, upstreamId);
      if (res.status === 'credit_reserve') {
        notify.info(t('accounts.probeStatusCreditReserve'), t('accounts.probeCreditReserveHint'));
        return;
      }
      (res.ok ? notify.ok : notify.warn)(res.message || t('accounts.testDone'));
      // ping 通过说明该账号已可用：刷新一次让状态与队列同步（后端可能在后台
      // 刚完成「登录后自动解除系统禁用」，列表还停在旧快照上）。
      if (res.ok) onSuccess?.(a.uid);
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusyFile(null);
    }
  }

  // 重登后的列表和运行状态由账号页统一核对。

  function statusBadge(a: Account) {
    const tier = availabilityOf(a);
    return (
      <Badge
        variant="destructive"
        className="rounded-full shrink-0"
        title={loginHint(a)}
      >
        {t(availabilityLabelKey(tier, a))}
      </Badge>
    );
  }

  return (
    <>
      <Dialog open={open} onOpenChange={onOpenChange}>
        <DialogContent
          className="max-w-[640px] max-h-[85vh] flex flex-col p-0 overflow-hidden"
          showCloseButton
        >
          <DialogHeader className="px-6 pt-6 pb-3 border-b border-border/40">
            <div className="flex flex-wrap items-center gap-2 pr-5">
              <Users className="h-5 w-5 text-muted-foreground" />
              <DialogTitle className="text-base font-semibold">
                {t('accounts.reloginQueueTitle')}
              </DialogTitle>
              <Badge variant="secondary" className="rounded-full text-xs ml-1">
                {t('accounts.reloginQueueCount', {count: queue.length})}
              </Badge>
            </div>
            <DialogDescription className="text-xs text-muted-foreground mt-1">
              {t('accounts.reloginQueueDesc')}
            </DialogDescription>
          </DialogHeader>

          {/* 上游管理接口未开启时，重登只换令牌、清不掉禁用位——弹窗顶部先讲清，
              避免用户白重登一遍才发现在白忙（与徽章悬停提示同一口径）。 */}
          {adminApiEnabled === false && queue.some((a) => a.disabled) && (
            <div className="flex items-start gap-2.5 border-b border-border/40 bg-amber-500/10 px-6 py-3">
              <TriangleAlert className="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
              <p className="text-xs leading-4 text-amber-700 dark:text-amber-300">
                {t('accounts.disabledQueueHintAdminOff')}
              </p>
            </div>
          )}

          {queue.length === 0 ? (
            <div className="flex flex-col items-center justify-center py-14 px-6 text-center space-y-3">
              <div className="grid h-12 w-12 place-items-center rounded-full bg-emerald-500/10 text-emerald-600 dark:text-emerald-400">
                <CheckCircle2 className="h-6 w-6" />
              </div>
              <div className="text-sm font-medium">{t('accounts.reloginQueueEmptyTitle')}</div>
              <p className="text-xs text-muted-foreground max-w-sm">
                {t('accounts.reloginQueueEmptyDesc')}
              </p>
            </div>
          ) : (
            <div className="flex-1 overflow-y-auto px-6 py-4 space-y-4">
              {/* 当前操作目标卡片 */}
              {current && (
                <div className="rounded-xl border border-border/70 bg-muted/40 p-4 space-y-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2 text-xs font-semibold text-primary">
                      <span className="grid h-5 w-5 place-items-center rounded-full bg-primary text-xs font-bold text-primary-foreground">
                        {selectedIndex + 1}
                      </span>
                      <span>{t('accounts.reloginQueueCurrent')}</span>
                    </div>
                    {statusBadge(current)}
                  </div>

                  <div className="space-y-1">
                    <div className="text-sm font-semibold truncate">
                      {current.nickname || t('accounts.unnamed')}
                    </div>
                    <div className="font-mono text-xs text-muted-foreground truncate">
                      UID: {current.uid}
                    </div>
                    <p className="text-xs leading-5 text-muted-foreground">{loginHint(current)}</p>
                  </div>

                  <div className="flex flex-wrap items-center justify-between gap-2 pt-2 border-t border-border/40">
                    <span className="text-xs text-muted-foreground">
                      {t('accounts.reloginQueueCurrentHint')}
                    </span>
                    <div className="flex flex-wrap gap-2">
                      <Button
                        variant="outline"
                        size="sm"
                        className="rounded-full h-8 text-xs gap-1.5"
                        disabled={busyFile === current.file}
                        onClick={() => ping(current)}
                      >
                        <Zap className="h-3.5 w-3.5" />
                        {t('accounts.reloginQueuePing')}
                      </Button>
                      <Button
                        size="sm"
                        className="rounded-full h-8 text-xs gap-1.5"
                        onClick={() => startLogin(current)}
                      >
                        <RefreshCw className="h-3.5 w-3.5" />
                        {t('accounts.reloginQueueReloginCurrent')}
                      </Button>
                    </div>
                  </div>
                </div>
              )}

              {/* 队列清单（点击任意行直接跳转并选中该账号） */}
              <div className="space-y-2 mt-4">
                <div className="flex flex-wrap items-center justify-between gap-1 px-1 text-xs text-muted-foreground font-medium">
                  <span>{t('accounts.reloginQueueWaitingCount', {count: queue.length})}</span>
                  <span className="text-xs">{t('accounts.reloginQueueListHint')}</span>
                </div>

                <div className="rounded-xl border border-border/50 divide-y divide-border/40 overflow-hidden bg-background/50">
                  {queue.map((a, i) => {
                    const isSelected = i === selectedIndex;
                    return (
                      <div
                        key={a.file}
                        className={
                          'flex flex-col gap-2 px-3.5 py-2.5 transition-colors sm:flex-row sm:items-center sm:gap-3 ' +
                          (isSelected
                            ? 'bg-primary/10 border-l-2 border-primary'
                            : 'hover:bg-muted/60')
                        }
                      >
                        <button
                          type="button"
                          aria-pressed={isSelected}
                          onClick={() => setSelectedIndex(i)}
                          className="flex min-w-0 flex-1 cursor-pointer items-center gap-3 rounded-md text-left focus-visible:ring-2 focus-visible:ring-ring"
                        >
                          <span
                            className={
                              'grid h-5 w-5 shrink-0 place-items-center rounded-full text-xs font-bold ' +
                              (isSelected
                                ? 'bg-primary text-primary-foreground'
                                : 'bg-muted text-muted-foreground')
                            }
                          >
                            {i + 1}
                          </span>
                          <span className="min-w-0">
                            <span className="block truncate text-xs font-medium">
                              {a.nickname || t('accounts.unnamed')}
                            </span>
                            <span className="block truncate font-mono text-xs text-muted-foreground">
                              {a.uid}
                            </span>
                          </span>
                        </button>

                        <div className="flex flex-wrap items-center justify-between gap-2 sm:justify-end">
                          {statusBadge(a)}
                          <Button
                            size="sm"
                            variant={isSelected ? 'default' : 'outline'}
                            className="h-7 px-2.5 text-xs rounded-full gap-1"
                            onClick={() => {
                              setSelectedIndex(i);
                              startLogin(a);
                            }}
                          >
                            <RefreshCw className="h-3 w-3" />
                            <span>{t('accounts.reloginQueueRelogin')}</span>
                          </Button>
                        </div>
                      </div>
                    );
                  })}
                </div>
              </div>

              <div className="flex items-center gap-2 px-1 pt-1 text-xs text-muted-foreground">
                <TriangleAlert className="h-3.5 w-3.5 shrink-0 text-amber-500" />
                <span>{t('accounts.reloginQueueAdvanceHint')}</span>
              </div>
            </div>
          )}
        </DialogContent>
      </Dialog>

      {/* 重登必须**带着目标账号**进弹窗：版本跟它走、扫到别的号不落盘、
          落盘就地写它已有的文件。以前这里只打开一个通用的「添加账户」，
          于是「重登」与「添加账户」在服务端是同一件事 —— 扫了别的号就等于又加了
          一个账号，队列里那一行自然一直清不掉。 */}
      <AddAccountDialog
        open={open && login !== null && login.upstreamId === upstreamId}
        onOpenChange={(next) => { if (!next) setLogin(null); }}
        onSuccess={onSuccess}
        upstreamId={upstreamId}
        target={login?.target ?? null}
      />
    </>
  );
}

export const ReloginQueue = ReloginQueueDialog;

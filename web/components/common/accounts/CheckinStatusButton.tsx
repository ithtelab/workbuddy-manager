'use client';

import {useEffect, useId, useRef, useState} from 'react';
import {CalendarSearch, CircleAlert, LoaderCircle, RefreshCw, X} from 'lucide-react';
import {accountApi, type CheckinStatus} from '@/lib/api';
import {useT} from '@/lib/i18n/provider';
import type {Account} from '@/lib/types';
import {Button} from '@/components/ui/button';
import {Popover, PopoverContent, PopoverTrigger} from '@/components/ui/popover';

// 仅映射固定摘要，不渲染网关原文、请求地址或账号凭证。
function failureKey(code?: number) {
  switch (code) {
    case 404:
    case 405: return 'checkinStatus.unsupported';
    case -2: return 'checkinStatus.unavailable';
    case 401:
    case 12153: return 'checkinStatus.auth';
    case 403: return 'checkinStatus.restricted';
    case 429: return 'checkinStatus.throttled';
    default: return 'checkinStatus.failed';
  }
}

type Result = Pick<CheckinStatus, 'active' | 'today_checked_in'> | ReturnType<typeof failureKey>;

export function CheckinStatusButton({account, upstreamId, disabled}: {
  account: Account;
  upstreamId: number | null;
  disabled: boolean;
}) {
  const t = useT();
  const id = useId();
  const [open, setOpen] = useState(false);
  const [result, setResult] = useState<Result | null>(null);
  const request = useRef<AbortController | null>(null);
  // 外层按组、文件和 UID 分别挂载。即使旧请求没有响应取消，也不会写回新账号。
  useEffect(() => () => request.current?.abort(), []);

  async function query() {
    if (disabled || request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setResult(null);
    try {
      const data = await accountApi.checkinStatus(account.file, upstreamId, controller.signal);
      if (controller.signal.aborted) return;
      if (data?.ok !== true || data.code !== 0) setResult(failureKey(data?.code));
      else setResult({active: data.active, today_checked_in: data.today_checked_in});
    } catch (error) {
      if (controller.signal.aborted) return;
      const status = (error as {response?: {status?: number}})?.response?.status;
      // 本地 404 可能是账号已移动。上游不支持查询时返回的是业务码 404/405。
      setResult(failureKey(status === 404 || status === 409 ? -2 : status));
    } finally {
      if (request.current === controller) request.current = null;
    }
  }

  function changeOpen(next: boolean) {
    setOpen(next);
    if (next) void query();
    else {
      request.current?.abort();
      request.current = null;
    }
  }

  return (
    <Popover open={open} onOpenChange={changeOpen}>
      <PopoverTrigger asChild>
        <Button type="button" variant="ghost" size="icon" disabled={disabled}
          className="h-7 w-auto gap-1 rounded-md px-1.5 text-xs data-[state=open]:bg-muted md:w-7 md:px-0"
          title={t('checkinStatus.query')} aria-label={t('checkinStatus.query')}>
          <CalendarSearch className="size-3.5" aria-hidden />
          <span className="md:hidden">{t('checkinStatus.query')}</span>
        </Button>
      </PopoverTrigger>
      <PopoverContent align="end" collisionPadding={12} sideOffset={6} aria-labelledby={id}
        className="max-h-[var(--radix-popover-content-available-height)] w-[min(20rem,calc(100vw-2rem))] space-y-3 overflow-y-auto rounded-2xl">
        <div className="flex items-start justify-between gap-3">
          <div className="min-w-0">
            <h3 id={id} className="text-sm font-semibold">{t('checkinStatus.title')}</h3>
            <bdi className="mt-1 block truncate text-xs text-muted-foreground">{account.nickname || account.uid}</bdi>
          </div>
          <Button type="button" variant="ghost" size="icon" className="size-7 shrink-0 rounded-full"
            aria-label={t('common.close')} onClick={() => changeOpen(false)}>
            <X aria-hidden className="size-4" />
          </Button>
        </div>
        <div role="status" aria-live="polite" aria-busy={!result} className="rounded-xl bg-muted/60 p-3 text-sm">
          {!result ? (
            <div className="flex items-center gap-2 text-muted-foreground">
              <LoaderCircle className="size-4 motion-safe:animate-spin" aria-hidden />
              {t('common.loading')}
            </div>
          ) : typeof result === 'string' ? (
            <div className="flex items-start gap-2">
              <CircleAlert className="mt-0.5 size-4 shrink-0 text-muted-foreground" aria-hidden />
              <p className="min-w-0 break-words leading-5">{t(result)}</p>
            </div>
          ) : (
            <dl className="space-y-2">
              <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
                <dt className="text-muted-foreground">{t('checkinStatus.activity')}</dt>
                <dd className="font-medium">{t(result.active === true ? 'checkinStatus.open'
                  : result.active === false ? 'checkinStatus.closed' : 'metric.unknown')}</dd>
              </div>
              <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
                <dt className="text-muted-foreground">{t('checkinStatus.today')}</dt>
                <dd className="font-medium">{t(result.today_checked_in === true ? 'checkinStatus.done'
                  : result.today_checked_in === false ? 'checkinStatus.pending' : 'metric.unknown')}</dd>
              </div>
            </dl>
          )}
        </div>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="min-w-0 flex-[1_1_8rem] text-xs leading-5 text-muted-foreground">{t('checkinStatus.readOnly')}</p>
          <Button type="button" variant="outline" size="sm" disabled={!result || disabled}
            className="gap-1.5 rounded-full text-xs" onClick={() => void query()}>
            <RefreshCw className="size-3.5" aria-hidden />
            {t('common.refresh')}
          </Button>
        </div>
      </PopoverContent>
    </Popover>
  );
}

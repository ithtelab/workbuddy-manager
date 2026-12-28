'use client';

import {ChevronDown, Tag} from 'lucide-react';

import {Popover, PopoverContent, PopoverTrigger} from '@/components/ui/popover';
import {fmtDateTime} from '@/lib/format';
import {useT} from '@/lib/i18n/provider';
import type {CatalogModel} from '@/lib/types';
import {useNow} from '@/lib/use-now';

// 服务端只输出已审核的展示字段。旧缓存或异常响应中的链接和凭据也不进 DOM。
const unsafeText = /[\p{Cc}\p{Cf}<>]|https?:|\/\/|www\.|token|password|bearer|secret|api[-_ ]?key|\b(?:sk-|wbk-|github_pat_|gh[pousr]_|eyJ[\w-]+\.)/iu;

export function aliasSource(model: CatalogModel): string {
  const id = model.alias_of;
  if (typeof id !== 'string' || id === model.id || !/^[a-z0-9][a-z0-9._:+/-]{0,127}$/i.test(id)) return '';
  return unsafeText.test(id) || id.includes('..') ? '' : id;
}

export function ModelAlias({model}: {model: CatalogModel}) {
  const t = useT();
  const source = aliasSource(model);
  if (!source) return null;
  return (
    <span className="max-w-56 whitespace-normal text-xs text-muted-foreground [overflow-wrap:anywhere]">
      {t('models.aliasOf')} <bdi className="font-mono">{source}</bdi>
    </span>
  );
}

function plainText(value: unknown, limit: number): string {
  if (typeof value !== 'string' || value.length > limit * 2 || Array.from(value).length > limit) return '';
  if (unsafeText.test(value.normalize('NFKC'))) return '';
  return value.trim();
}

/** 只显示当前模型的活动信息，积分倍率仍完全取自 credits。 */
export function ModelPromotion({model}: {model: CatalogModel}) {
  const t = useT();
  const {promotion_numeric: numeric, promotion_ends_at: end} = model;
  if (typeof numeric !== 'boolean') return null;
  const label = plainText(model.promotion_label, 32);
  const hint = plainText(model.promotion_hint, 180);
  if (!label && !hint && !numeric) return null;
  if (end !== undefined && (!Number.isSafeInteger(end) || end > 253402300799 || end * 1000 <= Date.now())) return null;
  const title = label || t(numeric ? 'models.creditOffer' : 'models.offerDetails');
  const badge = (
    <Popover>
      <PopoverTrigger asChild>
        <button
          type="button"
          aria-label={title + ' · ' + model.id}
          title=""
          className="group inline-flex min-h-6 max-w-40 items-center gap-1 rounded-md border border-emerald-600/25 bg-emerald-500/10 px-1.5 text-xs font-medium text-emerald-800 hover:bg-emerald-500/15 focus-visible:ring-2 focus-visible:ring-ring dark:text-emerald-300"
        >
          <Tag className="size-3 shrink-0" aria-hidden />
          <bdi className="truncate">{title}</bdi>
          <ChevronDown aria-hidden className="size-3 shrink-0 group-data-[state=open]:rotate-180" />
        </button>
      </PopoverTrigger>
      <PopoverContent
        align="start" collisionPadding={12} sideOffset={6} aria-label={title}
        className="max-h-[var(--radix-popover-content-available-height)] w-[min(18rem,calc(100vw-2rem))] space-y-2 overflow-y-auto whitespace-normal rounded-2xl text-sm [overflow-wrap:anywhere]"
      >
        <p className="font-medium"><bdi>{title}</bdi></p>
        {hint && hint !== title && <p><bdi>{hint}</bdi></p>}
        {end !== undefined && (
          <p className="text-xs tabular-nums text-muted-foreground">{t('models.offerEnds', {time: fmtDateTime(end)})}</p>
        )}
        <p className="text-xs leading-5 text-muted-foreground">{t('models.offerBilling')}</p>
      </PopoverContent>
    </Popover>
  );
  return end === undefined ? badge : <Until end={end}>{badge}</Until>;
}

/** 与积分倒计时共用可见性时钟。到期只移除角标和弹层，无需再查模型接口。 */
function Until({end, children}: {end: number; children: React.ReactNode}) {
  const left = end * 1000 - Date.now();
  const now = useNow(left > 0 && left < 120_000 ? 1000 : 60_000);
  return now < end * 1000 ? children : null;
}

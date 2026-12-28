/**
 * 仪表盘「即将到期积分」用的到期明细。
 *
 * 积分元数据按分组和 uid 存，一次查询会带上所有分组、所有版本的账号。余额已经按
 * 当前版本的账号名单算过了，到期必须走**同一份名单**：否则切到国际版仍会
 * 显示国内版更早的那一笔，金额、时刻和紧急色一起串。刷新换的是同一份 map，
 * 不按名单收的话刷新也改不掉。
 *
 * 只收调用方已经按版本筛过的账号。realm 为空视为国内版的判定留在调用方，
 * 与账号计数共用，不在这里再写一遍。
 *
 * 同一 uid 出现在多个分组时只计一次，使用与余额统计一致的账号副本。
 * 不修改传入的账号列表、元数据，以及其中的到期数组。
 */
import type {Account, CreditExpiry, CreditsMeta} from './types';

type ExpiryAccount = Pick<Account, 'uid' | 'account_revision'> & {
  creditKey?: string;
  creditRevisionMismatch?: boolean;
};

/** 在归并前逐包检查。到期时刻为 epoch 秒，毫秒、非数值和无余额的旧数据都不参与。 */
function validExpiry(e: CreditExpiry): boolean {
  return !!e && Number.isSafeInteger(e.at) && e.at > 0 && e.at <= 253402300799
    && Number.isFinite(e.amount) && e.amount > 0 && e.amount <= Number.MAX_SAFE_INTEGER;
}

export function upcomingExpiries(items: readonly CreditExpiry[], nowSeconds: number): CreditExpiry[] {
  return items.filter(e => validExpiry(e) && e.at > nowSeconds);
}

export function collectScopedExpiries(
  accounts: readonly ExpiryAccount[],
  meta: Record<string, CreditsMeta>,
): CreditExpiry[] {
  const seen = new Set<string>();
  const out: CreditExpiry[] = [];
  for (const account of accounts) {
    if (seen.has(account.uid)) continue;
    seen.add(account.uid);
    const detail = meta[account.creditKey ?? account.uid];
    // 换证后余额可以暂时回退到当前账号快照，但旧凭证的套餐不能跟着回退。
    if (!detail || account.creditRevisionMismatch || detail.auth_status === 'account_restricted') continue;
    if (detail.account_revision !== undefined && (!detail.account_revision
      || detail.account_revision !== account.account_revision)) continue;
    if (!Array.isArray(detail.expiries)) continue;
    for (const expiry of detail.expiries) {
      if (validExpiry(expiry)) out.push(expiry);
    }
  }
  // 只需在名单或查询结果变化时排序。已过期的条目由展示时钟随时间移除。
  return out.sort((a, b) => a.at - b.at);
}

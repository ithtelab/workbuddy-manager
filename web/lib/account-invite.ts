import type {Account, Me} from './types';

/** #525：只记住管理员从官方客户端复制的链接，不能从账号凭据推导邀请码。 */
export function inviteStorageKey(
  basePath: string,
  me: Me | null,
  account: Pick<Account, 'uid' | 'realm'>,
): string | null {
  const realm = account.realm ?? 'cn';
  if (realm !== 'cn' || me?.role !== 'admin') return null;
  if (typeof me.username !== 'string' || !me.username.trim()) return null;
  if (typeof account.uid !== 'string' || !account.uid.trim()) return null;
  // 分组和文件名可能变化，账号身份不变。数组编码避免分隔符出现在用户名中时串号。
  return 'wb.invite.v1.' + JSON.stringify([basePath, me.username, realm, account.uid]);
}

/** 整串白名单。保留原链接，不接收其他站点、重定向参数、凭据或额外查询字段。 */
export function parseInviteLink(raw: string | null): string {
  if (!raw || raw.length > 256) return '';
  const link = raw.trim();
  return /^https:\/\/www\.codebuddy\.cn\/fission\/?\?inviteCode=[a-zA-Z0-9]{1,64}$/.test(link)
    ? link : '';
}

export function readInviteLink(key: string): string {
  try {
    return parseInviteLink(window.localStorage.getItem(key));
  } catch {
    return '';
  }
}

/** 只有显式传 null 才清除。禁止本地存储或配额不足时不能提示已保存。 */
export function writeInviteLink(key: string, value: string | null): boolean {
  try {
    if (value === null) {
      window.localStorage.removeItem(key);
    } else {
      const link = parseInviteLink(value);
      if (!link) return false;
      window.localStorage.setItem(key, link);
    }
    return true;
  } catch {
    return false;
  }
}

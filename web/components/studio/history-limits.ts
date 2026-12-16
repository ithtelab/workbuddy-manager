/** 历史只留在页面内存中；限制条数，避免长时间挂页面时无限累积。 */
export const MAX_SHOTS = 30;
export const MAX_JOBS = 50;

export function limitHistory<T>(items: T[], limit: number): T[] {
  if (!Number.isFinite(limit) || limit <= 0) return [];
  return items.slice(0, Math.floor(limit));
}

export function isObjectUrl(url: string | undefined): url is string {
  return !!url && url.startsWith('blob:');
}

/** 淘汰或卸载历史项时释放其 Object URL；普通 http/data 地址无需处理。 */
export function releaseHistoryObjectUrls<T>(
  items: T[],
  getUrl: (item: T) => string | undefined,
): void {
  for (const item of items) {
    const url = getUrl(item);
    if (!isObjectUrl(url)) continue;
    try {
      URL.revokeObjectURL(url);
    } catch {
      // 已释放或不支持时忽略；不能因为清理失败阻断状态更新。
    }
  }
}

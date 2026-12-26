/** 空白显式等价于 0；输入错误不能静默变成「不限」或「继承」。 */
export const MAX_RPM = 1_000_000;

export function parseRpm(value: string): number | null {
  const text = value.trim();
  if (!text) return 0;
  if (!/^\d+$/.test(text)) return null;
  const n = Number(text);
  return n <= MAX_RPM ? n : null;
}

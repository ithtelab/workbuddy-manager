/**
 * 视频输入图（首帧 / 尾帧 / 参考图）的尺寸边界。
 *
 * 数值取自上游的真实回执（2026-12-08，MiniMax-H3）：
 * `image size 1304x64, expected each side in [256, 5760]`。图标、表情、素材条
 * 这类小图每一边不足 256 像素，上游会直接拒单，所以在交给上游之前等比放大
 * 到每一侧都不小于下限；超过上限的大图同理等比缩小。比例始终保持不变。
 */
export const MIN_IMAGE_SIDE = 256;
export const MAX_IMAGE_SIDE = 5760;

export type ImageFit = {
  width: number;
  height: number;
  /** 需要重画成这个尺寸；false 表示原图直接可用 */
  changed: boolean;
  /** 缩放后是否满足下限。过于狭长的图等比放大也救不了（放大会超过上限），只能如实交给上游 */
  fits: boolean;
};

const positiveInt = (value: unknown): number => {
  const n = typeof value === 'number' && Number.isFinite(value) ? Math.floor(value) : 0;
  return n > 0 ? n : 0;
};

/** 把 `width x height` 等比缩放进 [minSide, maxSide]（每一侧）。 */
export function fitImageSize(
  width: unknown,
  height: unknown,
  minSide = MIN_IMAGE_SIDE,
  maxSide = MAX_IMAGE_SIDE,
): ImageFit {
  const w = positiveInt(width);
  const h = positiveInt(height);
  if (!w || !h || !(minSide > 0) || !(maxSide >= minSide)) {
    return {width: w, height: h, changed: false, fits: false};
  }
  const shortest = Math.min(w, h);
  const longest = Math.max(w, h);
  // 先满足下限，再看会不会顶破上限；顶破了说明这张图的比例超出边界能容纳的范围，
  // 这时以为上限准（宁可短边不足，也不能让长边超限）。
  const fits = longest * (minSide / shortest) <= maxSide;
  let scale = 1;
  if (shortest < minSide && fits) scale = minSide / shortest;
  if (longest * scale > maxSide) scale = maxSide / longest;
  if (scale === 1) return {width: w, height: h, changed: false, fits: shortest >= minSide};
  let outW = Math.max(1, Math.round(w * scale));
  let outH = Math.max(1, Math.round(h * scale));
  // 取整可能让某一侧差一个像素：满足下限的那一侧补回下限，超过上限的一侧压回上限。
  if (fits) {
    if (outW <= outH) outW = Math.max(outW, minSide);
    else outH = Math.max(outH, minSide);
  }
  outW = Math.min(outW, maxSide);
  outH = Math.min(outH, maxSide);
  return {width: outW, height: outH, changed: true, fits};
}

export function imageSizeText(width: number, height: number): string {
  return `${width}x${height}`;
}

/** data URL 里声明的图片类型；不是图片返回空串。 */
export function imageMimeOf(dataUrl: unknown): string {
  if (typeof dataUrl !== 'string') return '';
  const match = /^data:(image\/[a-z0-9.+-]+);base64,/i.exec(dataUrl);
  return match ? match[1].toLowerCase() : '';
}

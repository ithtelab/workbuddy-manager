/** 视频时长选项的客户端安全边界，异常上游元数据不能生成超大数组。 */
export const MIN_VIDEO_SECONDS = 1;
export const MAX_VIDEO_SECONDS = 60;
export const MAX_SECOND_OPTIONS = 16;
const MAX_SECONDS_INPUT_SCAN = 1024;

const FALLBACK_RESOLUTIONS = ['720P', '1080P'];
const FALLBACK_DEFAULT_RESOLUTION = '1080P';
const FALLBACK_RATIOS = ['16:9', '9:16', '1:1'];
const FALLBACK_DEFAULT_RATIO = '16:9';
const FALLBACK_DEFAULT_SECONDS = 5;
const FALLBACK_SECONDS = [4, 5, 6, 8, 10, 12, 15];

export type VideoCapability = {
  resolutions?: string[];
  defaultResolution?: string;
  supportedSeconds?: number[];
  minSeconds?: number;
  maxSeconds?: number;
  defaultSeconds?: number;
  aspectRatios?: string[];
  defaultAspectRatio?: string;
};

function clampSeconds(value: number): number {
  return Math.max(MIN_VIDEO_SECONDS, Math.min(MAX_VIDEO_SECONDS, Math.floor(value)));
}

function normaliseSeconds(values: number[] | undefined, min: number, max: number): number[] {
  if (!Array.isArray(values)) return [];
  return [...new Set(values.slice(0, MAX_SECONDS_INPUT_SCAN).filter((value) =>
    Number.isFinite(value) &&
    Number.isInteger(value) &&
    value >= min &&
    value <= max,
  ))].sort((a, b) => a - b);
}

/** 超过选项上限时均匀取样，并尽量保留上游声明的默认值。 */
function limitSecondOptions(values: number[], preferred?: number): number[] {
  const sorted = [...new Set(values)].sort((a, b) => a - b);
  if (sorted.length <= MAX_SECOND_OPTIONS) return sorted;

  const picked = new Set<number>();
  for (let i = 0; i < MAX_SECOND_OPTIONS; i += 1) {
    const index = Math.round((i * (sorted.length - 1)) / (MAX_SECOND_OPTIONS - 1));
    picked.add(sorted[index]);
  }

  if (
    typeof preferred === 'number' &&
    Number.isInteger(preferred) &&
    preferred >= sorted[0] &&
    preferred <= sorted[sorted.length - 1] &&
    !picked.has(preferred)
  ) {
    const middle = [...picked].filter(
      (value) => value !== sorted[0] && value !== sorted[sorted.length - 1],
    );
    if (middle.length) {
      const replace = middle.reduce((best, value) =>
        Math.abs(value - preferred) < Math.abs(best - preferred) ? value : best,
      );
      picked.delete(replace);
      picked.add(preferred);
    }
  }
  return [...picked].sort((a, b) => a - b);
}

function resolveSeconds(cap: VideoCapability | null | undefined): number[] {
  const hasMin = typeof cap?.minSeconds === 'number' && Number.isFinite(cap.minSeconds);
  const hasMax = typeof cap?.maxSeconds === 'number' && Number.isFinite(cap.maxSeconds);
  const min = hasMin ? clampSeconds(cap!.minSeconds!) : MIN_VIDEO_SECONDS;
  const max = hasMax ? clampSeconds(cap!.maxSeconds!) : MAX_VIDEO_SECONDS;

  const declared = normaliseSeconds(cap?.supportedSeconds, min, max);
  if (declared.length) return limitSecondOptions(declared, cap?.defaultSeconds);

  if (hasMin && hasMax && min <= max) {
    const range: number[] = [];
    for (let value = min; value <= max; value += 1) range.push(value);
    return limitSecondOptions(range, cap?.defaultSeconds);
  }

  if (hasMin || hasMax) {
    const fallback = FALLBACK_SECONDS.filter((value) =>
      (!hasMin || value >= min) && (!hasMax || value <= max),
    );
    if (fallback.length) return fallback;
    if (hasMin && hasMax) return FALLBACK_SECONDS;
    return [hasMin ? min : max];
  }
  return FALLBACK_SECONDS;
}

/** 从模型能力推导出可选项与默认值；能力缺失时逐项回落。 */
export function resolveVideoOptions(cap: VideoCapability | null | undefined) {
  const resolutions = cap?.resolutions?.length ? cap.resolutions : FALLBACK_RESOLUTIONS;
  const resolution =
    cap?.defaultResolution && resolutions.includes(cap.defaultResolution)
      ? cap.defaultResolution
      : resolutions.includes(FALLBACK_DEFAULT_RESOLUTION)
        ? FALLBACK_DEFAULT_RESOLUTION
        : resolutions[0];

  const ratios = cap?.aspectRatios?.length ? cap.aspectRatios : FALLBACK_RATIOS;
  const ratio =
    cap?.defaultAspectRatio && ratios.includes(cap.defaultAspectRatio)
      ? cap.defaultAspectRatio
      : ratios.includes(FALLBACK_DEFAULT_RATIO)
        ? FALLBACK_DEFAULT_RATIO
        : ratios[0];

  const seconds = resolveSeconds(cap);
  const preferred =
    typeof cap?.defaultSeconds === 'number' && seconds.includes(cap.defaultSeconds)
      ? cap.defaultSeconds
      : seconds.includes(FALLBACK_DEFAULT_SECONDS)
        ? FALLBACK_DEFAULT_SECONDS
        : seconds.reduce((best, value) =>
            Math.abs(value - FALLBACK_DEFAULT_SECONDS) <
            Math.abs(best - FALLBACK_DEFAULT_SECONDS)
              ? value
              : best,
          );

  return {resolutions, resolution, ratios, ratio, seconds, defaultSeconds: preferred};
}

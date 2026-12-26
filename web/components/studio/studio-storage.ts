/**
 * 生图台 / 生视频台的本地记忆：提示词优化模型的选择、图片与视频的生成记录。
 *
 * 只存浏览器本地（localStorage），不上传服务器；记录按站点路径、用户、台与版本分开存，
 * 换版本互不干扰，清浏览器数据即清空。
 *
 * 读回来的一切都按不可信数据处理：逐字段校验类型、长度与地址协议。本地存储
 * 是用户（或同源的其它脚本）可改写的，不校验就等于允许把脚本地址塞进页面。
 */
const PREFIX = 'wbm.studio.v1';
/** 单个键最多接受的数据量；超出视为损坏，整条丢弃。 */
const MAX_STORED_CHARS = 512 * 1024;
const MAX_PROMPT_LENGTH = 4000;
const MAX_SHORT_TEXT = 200;
const MAX_ID_LENGTH = 128;

export type StorageLike = {
  getItem: (key: string) => string | null;
  setItem: (key: string, value: string) => void;
};

function browserStorage(): StorageLike | null {
  try {
    if (typeof window === 'undefined') return null;
    // 隐私模式或禁用站点数据时，读取 localStorage 属性本身就会抛错。
    return window.localStorage;
  } catch {
    return null;
  }
}

/** 成品直链的有效期：上游的签名直链约 12 小时过期，之后预览、播放、下载都会失败。 */
export const RESULT_TTL_MS = 12 * 60 * 60 * 1000;

export function optimizerKey(kind: string, realm: string): string {
  return `${PREFIX}.optimizer.${kind}.${realm}`;
}

export function imageHistoryKey(realm: string): string {
  return `${PREFIX}.history.image.${realm}`;
}

export function videoHistoryKey(realm: string): string {
  return `${PREFIX}.history.video.${realm}`;
}

/**
 * 历史里含有提示词和临时签名链接。同源多套部署、不同管理员不能串读。
 * 未确认用户时不读写；旧的无主记录无法安全归属，保留原键但不自动认领。
 */
export function scopedHistoryKey(key: string, username: string, basePath = ''): string {
  if (!username) return '';
  return `${key}.owner.${JSON.stringify([basePath, username])}`;
}

export function readJson(key: string, storage: StorageLike | null = browserStorage()): unknown {
  try {
    const raw = storage?.getItem(key) ?? null;
    if (typeof raw !== 'string' || raw.length > MAX_STORED_CHARS) return null;
    return JSON.parse(raw);
  } catch {
    return null;
  }
}

export function writeJson(key: string, value: unknown, storage: StorageLike | null = browserStorage()): boolean {
  try {
    if (!storage) return false;
    const raw = JSON.stringify(value);
    if (typeof raw !== 'string' || raw.length > MAX_STORED_CHARS) return false;
    storage.setItem(key, raw);
    return true;
  } catch {
    // 存储配额用尽或被禁用：记录留在页面内存里，本次使用不受影响。
    return false;
  }
}

function text(value: unknown, max: number): string {
  return typeof value === 'string' ? value.slice(0, max) : '';
}

function finite(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

/** 只接受完整的 http / https 地址；其余协议（含 data: 与 javascript:）一律不要。 */
export function isHttpUrl(value: unknown, max = 4096): value is string {
  if (typeof value !== 'string' || value.length === 0 || value.length > max) return false;
  if (!/^https?:\/\//i.test(value)) return false;
  // 空白与控制字符会让地址在被使用时产生歧义。
  if (/[\\\s\u0000-\u001f\u007f]/.test(value)) return false;
  try {
    const url = new URL(value);
    return !!url.hostname && !url.username && !url.password;
  } catch {
    return false;
  }
}

const TASK_ID_PATTERN = new RegExp(`^[A-Za-z0-9_-]{1,${MAX_ID_LENGTH}}$`);

function isTaskId(value: unknown): value is string {
  return typeof value === 'string' && TASK_ID_PATTERN.test(value);
}

function timestamp(value: unknown): number | null {
  const n = finite(value);
  if (n === null || n <= 0) return null;
  // 只接受毫秒时间戳；秒级的旧数据换算成毫秒。
  return n < 1e12 ? Math.round(n * 1000) : Math.round(n);
}

// ── 提示词优化模型 ───────────────────────────────────────────────────────────────

export type StoredOptimizer = {model: string};

export function parseOptimizer(raw: unknown): StoredOptimizer | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const model = text((raw as {model?: unknown}).model, MAX_SHORT_TEXT).trim();
  return model ? {model} : null;
}

// ── 生图记录 ─────────────────────────────────────────────────────────────────────

export type StoredShot = {
  id: string;
  url: string;
  prompt: string;
  model: string;
  size: string;
  credit: number | null;
  ts: number;
  edit: boolean;
  /** 直链已过期：记录留着，图片本身显示不了了。 */
  expired: boolean;
};

/** 图片回执可以是直链或内联位图。展示和新标签页打开之前就做协议检查。 */
export function imageResultUrl(item?: {url?: string; b64_json?: string}): string {
  const url = item?.url;
  if (isHttpUrl(url)) return url;
  if (typeof url === 'string' && /^data:image\/(?:avif|gif|jpeg|jpg|png|webp);base64,\S/i.test(url)) return url;
  return typeof item?.b64_json === 'string' && item.b64_json ? `data:image/png;base64,${item.b64_json}` : '';
}

export function shotToStored(shot: unknown): Omit<StoredShot, 'expired'> | null {
  if (!shot || typeof shot !== 'object') return null;
  const source = shot as Record<string, unknown>;
  // 只有带外链的记录能跨次打开恢复；页面内临时生成的 blob: / data: 地址离开本次
  // 会话就失效，存了也只是一条显示不出图的记录。
  if (!isHttpUrl(source.url) || !isTaskId(source.id)) return null;
  const ts = timestamp(source.ts);
  if (ts === null) return null;
  const credit = finite(source.credit);
  return {
    id: source.id,
    url: source.url,
    prompt: text(source.prompt, MAX_PROMPT_LENGTH),
    model: text(source.model, MAX_SHORT_TEXT),
    size: text(source.size, MAX_SHORT_TEXT),
    credit: credit !== null && credit >= 0 ? credit : null,
    ts,
    edit: source.edit === true,
  };
}

export function parseShots(raw: unknown, now = Date.now()): StoredShot[] {
  if (!Array.isArray(raw)) return [];
  const out: StoredShot[] = [];
  const seen = new Set<string>();
  for (const item of raw) {
    if (out.length >= 200) break;
    const stored = shotToStored(item);
    if (!stored || seen.has(stored.id)) continue;
    seen.add(stored.id);
    out.push({...stored, expired: now - stored.ts >= RESULT_TTL_MS});
  }
  return out;
}

/**
 * 请求可能在离开页面或切版本后才完成。直接按发起时的键追加，不能再靠已卸载的
 * React 组件写回；始终读最新列表，避免拿旧快照覆盖其他标签页的记录。
 */
export function persistImageShot(
  key: string,
  shot: unknown,
  limit: number,
  storage: StorageLike | null = browserStorage(),
): boolean {
  const item = shotToStored(shot);
  if (!key || !item || !Number.isInteger(limit) || limit < 1) return false;
  const previous = parseShots(readJson(key, storage))
    .filter((old) => old.id !== item.id)
    .slice(0, limit - 1)
    .map(shotToStored);
  return writeJson(key, [item, ...previous], storage);
}

// ── 生视频记录 ───────────────────────────────────────────────────────────────────

/** 这些状态本身已经说明了结果，过期后保留原样；其余的过期后改标 `expired`。 */
const STATUS_KEPT_AFTER_EXPIRY = new Set([
  'failed',
  'error',
  'cancelled',
  'canceled',
  'query_error',
  'timeout',
  'timed_out',
  'timedout',
  'not_found',
  'gone',
]);

export type StoredJob = {
  id: string;
  prompt: string;
  model: string;
  status: string;
  progress: number;
  credit: number | null;
  seconds: string;
  error: string;
  ts: number;
  /** 成品的签名直链；播放与下载由浏览器直连，不经过面板。 */
  url: string;
};

function statusText(value: unknown): string {
  const status = text(value, 32).trim().toLowerCase();
  return /^[a-z_]{1,32}$/.test(status) ? status : '';
}

export function jobToStored(job: unknown): StoredJob | null {
  if (!job || typeof job !== 'object') return null;
  const source = job as Record<string, unknown>;
  if (!isTaskId(source.id)) return null;
  const ts = timestamp(source.ts);
  if (ts === null) return null;
  const status = statusText(source.status);
  if (!status) return null;
  const url = source.url;
  const progress = finite(source.progress);
  const credit = finite(source.credit);
  // 页面里时长是字符串；上游回执里是数字，两种都收。
  const secondsValue = source.seconds;
  const seconds =
    typeof secondsValue === 'number' && Number.isFinite(secondsValue)
      ? String(secondsValue)
      : text(secondsValue, 16);
  return {
    id: source.id,
    prompt: text(source.prompt, MAX_PROMPT_LENGTH),
    model: text(source.model, MAX_SHORT_TEXT),
    status,
    progress: progress !== null ? Math.max(0, Math.min(100, progress)) : 0,
    credit: credit !== null && credit >= 0 ? credit : null,
    seconds,
    error: text(source.error, 500),
    ts,
    url: isHttpUrl(url) ? url : '',
  };
}

/**
 * 读回任务记录。超过有效期的任务改标 `expired`：上游 12 小时后就查不到这个任务，
 * 留着「生成中」会让页面反复去问一个不存在的任务，留着「已完成」则会给出一个
 * 播放不出来的播放器。本来就失败的任务保留原状态与失败原因。
 */
export function parseJobs(raw: unknown, now = Date.now()): StoredJob[] {
  if (!Array.isArray(raw)) return [];
  const out: StoredJob[] = [];
  const seen = new Set<string>();
  for (const item of raw) {
    if (out.length >= 200) break;
    const stored = jobToStored(item);
    if (!stored || seen.has(stored.id)) continue;
    seen.add(stored.id);
    const expired = now - stored.ts >= RESULT_TTL_MS;
    out.push(
      expired && !STATUS_KEPT_AFTER_EXPIRY.has(stored.status)
        ? {...stored, status: 'expired'}
        : stored,
    );
  }
  return out;
}

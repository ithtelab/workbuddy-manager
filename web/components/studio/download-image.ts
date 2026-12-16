'use client';

/** 下载图片时只接受明确的图片 MIME，避免把错误页或 SVG 当图片保存。 */
const ALLOWED_IMAGE_MIME = new Set([
  'image/avif',
  'image/gif',
  'image/jpeg',
  'image/jpg',
  'image/png',
  'image/webp',
]);

/** 单张成品下载上限：先看 Content-Length，再限制流式读取，避免大响应撑爆内存。 */
export const MAX_IMAGE_DOWNLOAD_BYTES = 32 * 1024 * 1024;

export type ImageDownloadErrorCode =
  | 'aborted'
  | 'http_status'
  | 'invalid_mime'
  | 'invalid_url'
  | 'too_large'
  | 'network';

export class ImageDownloadError extends Error {
  readonly code: ImageDownloadErrorCode;

  constructor(code: ImageDownloadErrorCode, message: string) {
    super(message);
    this.name = 'ImageDownloadError';
    this.code = code;
  }
}

type DownloadImageOptions = {
  signal?: AbortSignal;
  /** 仅用于兼容相对地址；生产环境传当前页面地址。 */
  baseUrl?: string;
  fetchImpl?: typeof fetch;
  documentImpl?: Document;
  urlApi?: Pick<typeof URL, 'createObjectURL' | 'revokeObjectURL'>;
};

function assertSafeImageUrl(raw: string, baseUrl?: string): void {
  if (!raw || raw !== raw.trim()) {
    throw new ImageDownloadError('invalid_url', 'Image URL is empty or has surrounding whitespace');
  }

  let parsed: URL;
  try {
    parsed = new URL(raw, baseUrl);
  } catch {
    throw new ImageDownloadError('invalid_url', 'Image URL is invalid');
  }

  if (parsed.protocol === 'data:') {
    const match = /^data:(image\/(?:avif|gif|jpeg|jpg|png|webp));base64,([\s\S]+)$/i.exec(raw);
    if (!match) {
      throw new ImageDownloadError('invalid_url', 'Only base64 image data URLs are allowed');
    }
    const payload = match[2].replace(/\s/g, '');
    const padding = payload.endsWith('==') ? 2 : payload.endsWith('=') ? 1 : 0;
    const bytes = Math.max(0, Math.floor((payload.length * 3) / 4) - padding);
    if (bytes > MAX_IMAGE_DOWNLOAD_BYTES) {
      throw new ImageDownloadError('too_large', 'Image exceeds the download size limit');
    }
    return;
  }

  if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') {
    throw new ImageDownloadError('invalid_url', 'Only http(s) image URLs are allowed');
  }
  // 内嵌账号密码的地址既可能泄露凭据，也不是上游图片直链的正常形态。
  if (parsed.username || parsed.password) {
    throw new ImageDownloadError('invalid_url', 'Image URL must not contain credentials');
  }
}

function responseMime(res: Response): string {
  return (res.headers.get('content-type') || '').split(';', 1)[0].trim().toLowerCase();
}

async function readLimitedBlob(
  res: Response,
  mime: string,
  signal?: AbortSignal,
): Promise<Blob> {
  const declared = Number(res.headers.get('content-length') || 0);
  if (Number.isFinite(declared) && declared > MAX_IMAGE_DOWNLOAD_BYTES) {
    throw new ImageDownloadError('too_large', 'Image exceeds the download size limit');
  }

  // 某些测试或旧浏览器没有 ReadableStream；仍必须在落盘前检查实际大小。
  if (!res.body || typeof res.body.getReader !== 'function') {
    if (signal?.aborted) throw new ImageDownloadError('aborted', 'Download aborted');
    const blob = await res.blob();
    if (blob.size > MAX_IMAGE_DOWNLOAD_BYTES) {
      throw new ImageDownloadError('too_large', 'Image exceeds the download size limit');
    }
    return blob;
  }

  const reader = res.body.getReader();
  const chunks: BlobPart[] = [];
  let total = 0;
  try {
    while (true) {
      if (signal?.aborted) throw new ImageDownloadError('aborted', 'Download aborted');
      const {done, value} = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > MAX_IMAGE_DOWNLOAD_BYTES) {
        await reader.cancel().catch(() => undefined);
        throw new ImageDownloadError('too_large', 'Image exceeds the download size limit');
      }
      // 复制成独立 ArrayBuffer，避免 Reader 复用底层缓冲区。
      chunks.push(new Uint8Array(value).buffer);
    }
  } finally {
    reader.releaseLock();
  }
  return new Blob(chunks, {type: mime});
}

/**
 * 校验地址后以下载 Blob 的方式保存图片。
 *
 * 不再用 `window.open` 兜底：失败时应给出可感知的错误，而不是把未校验地址交给浏览器。
 * Object URL 只在一次 click 的生命周期内存在，且 finally 保证异常路径也会释放。
 */
export async function downloadImage(
  rawUrl: string,
  name: string,
  options: DownloadImageOptions = {},
): Promise<void> {
  assertSafeImageUrl(rawUrl, options.baseUrl);
  const {signal} = options;
  if (signal?.aborted) throw new ImageDownloadError('aborted', 'Download aborted');

  const fetchImpl = options.fetchImpl || globalThis.fetch;
  if (typeof fetchImpl !== 'function') {
    throw new ImageDownloadError('invalid_url', 'Fetch is unavailable');
  }

  // 上游直链不需要面板会话 Cookie；显式 omit 也避免同源请求意外携带凭据。
  let res: Response;
  try {
    res = await fetchImpl(rawUrl, {credentials: 'omit', signal});
  } catch (error) {
    if (signal?.aborted) throw new ImageDownloadError('aborted', 'Download aborted');
    // 目标存储不允许跨页读取、断网等，浏览器只给一个笼统的错误。
    throw new ImageDownloadError(
      'network',
      error instanceof Error ? error.message : 'Image download request failed',
    );
  }
  if (!res.ok) {
    throw new ImageDownloadError('http_status', `Image download failed: HTTP ${res.status}`);
  }

  const mime = responseMime(res);
  if (!ALLOWED_IMAGE_MIME.has(mime)) {
    throw new ImageDownloadError('invalid_mime', `Unsupported image MIME: ${mime || 'missing'}`);
  }

  const blob = await readLimitedBlob(res, mime, signal);
  if (signal?.aborted) throw new ImageDownloadError('aborted', 'Download aborted');

  const urlApi = options.urlApi || URL;
  const documentImpl = options.documentImpl || globalThis.document;
  if (!documentImpl?.body) {
    throw new ImageDownloadError('invalid_url', 'Document is unavailable');
  }

  const href = urlApi.createObjectURL(blob);
  let a: HTMLAnchorElement | null = null;
  try {
    a = documentImpl.createElement('a');
    a.href = href;
    a.download = name;
    documentImpl.body.appendChild(a);
    a.click();
  } finally {
    try {
      a?.remove();
    } finally {
      try {
        urlApi.revokeObjectURL(href);
      } catch {
        // 释放失败不应掩盖点击错误；浏览器也会在文档卸载时回收 Object URL。
      }
    }
  }
}

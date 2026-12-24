'use client';

/**
 * 把成品直链上的文件存到本地。浏览器直接连成品所在的存储，成品的字节不经过面板。
 *
 * 目标存储不一定允许跨页读取：不允许时这里会以 `network` 失败，调用方应改为
 * 让用户在新标签页里打开直链（同样是直连，只是要用户自己另存）。
 */

/** 单个成品的下载上限：先看 Content-Length，再限制流式读取。 */
export const MAX_VIDEO_DOWNLOAD_BYTES = 512 * 1024 * 1024;

export type VideoDownloadErrorCode = 'aborted' | 'http_status' | 'invalid_url' | 'too_large' | 'network';

export class VideoDownloadError extends Error {
  readonly code: VideoDownloadErrorCode;

  constructor(code: VideoDownloadErrorCode, message: string) {
    super(message);
    this.name = 'VideoDownloadError';
    this.code = code;
  }
}

export type DownloadVideoOptions = {
  signal?: AbortSignal;
  fetchImpl?: typeof fetch;
  documentImpl?: Document;
  urlApi?: Pick<typeof URL, 'createObjectURL' | 'revokeObjectURL'>;
  maxBytes?: number;
};

export function assertSafeVideoUrl(raw: string): void {
  let parsed: URL;
  try {
    parsed = new URL(raw);
  } catch {
    throw new VideoDownloadError('invalid_url', 'Video URL is invalid');
  }
  if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') {
    throw new VideoDownloadError('invalid_url', 'Only http(s) video URLs are allowed');
  }
  if (parsed.username || parsed.password) {
    throw new VideoDownloadError('invalid_url', 'Video URL must not contain credentials');
  }
}

async function readLimitedBlob(res: Response, signal?: AbortSignal, maxBytes = MAX_VIDEO_DOWNLOAD_BYTES): Promise<Blob> {
  const declared = Number(res.headers.get('content-length') || 0);
  if (Number.isFinite(declared) && declared > maxBytes) {
    throw new VideoDownloadError('too_large', 'Video exceeds the download size limit');
  }
  if (!res.body || typeof res.body.getReader !== 'function') {
    const blob = await res.blob();
    if (blob.size > maxBytes) throw new VideoDownloadError('too_large', 'Video exceeds the download size limit');
    return blob;
  }
  const reader = res.body.getReader();
  const chunks: BlobPart[] = [];
  let total = 0;
  try {
    while (true) {
      if (signal?.aborted) throw new VideoDownloadError('aborted', 'Download aborted');
      const {done, value} = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > maxBytes) {
        await reader.cancel().catch(() => undefined);
        throw new VideoDownloadError('too_large', 'Video exceeds the download size limit');
      }
      chunks.push(new Uint8Array(value).buffer);
    }
  } finally {
    reader.releaseLock();
  }
  return new Blob(chunks);
}

/**
 * 校验地址后以下载 Blob 的方式保存文件。
 *
 * 不用 `window.open` 兜底，也不把地址交给面板转发：失败就如实报错，
 * 由调用方决定是否改为让用户在新标签页里打开。
 * Object URL 只在一次 click 的生命周期内存在，`finally` 保证异常路径也会释放。
 */
export async function downloadVideo(
  rawUrl: string,
  name: string,
  options: DownloadVideoOptions = {},
): Promise<void> {
  assertSafeVideoUrl(rawUrl);
  const {signal} = options;
  if (signal?.aborted) throw new VideoDownloadError('aborted', 'Download aborted');

  const fetchImpl = options.fetchImpl || globalThis.fetch;
  if (typeof fetchImpl !== 'function') {
    throw new VideoDownloadError('network', 'Fetch is unavailable');
  }

  // 成品直链不需要面板会话 Cookie；显式 omit 也避免同源请求意外携带凭据。
  let res: Response;
  try {
    res = await fetchImpl(rawUrl, {credentials: 'omit', signal});
  } catch (error) {
    if (signal?.aborted) throw new VideoDownloadError('aborted', 'Download aborted');
    // 跨页读取被目标存储拒绝、断网等，浏览器只给一个笼统的错误。
    throw new VideoDownloadError(
      'network',
      error instanceof Error ? error.message : 'Video download request failed',
    );
  }
  if (!res.ok) {
    throw new VideoDownloadError('http_status', `Video download failed: HTTP ${res.status}`);
  }

  const blob = await readLimitedBlob(res, signal, options.maxBytes);
  if (signal?.aborted) throw new VideoDownloadError('aborted', 'Download aborted');

  const urlApi = options.urlApi || URL;
  const documentImpl = options.documentImpl || globalThis.document;
  if (!documentImpl?.body) {
    throw new VideoDownloadError('network', 'Document is unavailable');
  }
  const href = urlApi.createObjectURL(blob);
  let anchor: HTMLAnchorElement | null = null;
  try {
    anchor = documentImpl.createElement('a');
    anchor.href = href;
    anchor.download = name;
    documentImpl.body.appendChild(anchor);
    anchor.click();
  } finally {
    try {
      anchor?.remove();
    } finally {
      try {
        urlApi.revokeObjectURL(href);
      } catch {
        // 释放失败不应掩盖点击错误；浏览器也会在文档卸载时回收 Object URL。
      }
    }
  }
}

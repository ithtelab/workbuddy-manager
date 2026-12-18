/** 单张图片与上传请求体的前端上限。 */
export const MAX_FILE_BYTES = 8 * 1024 * 1024;

/**
 * 前端统一按 16 MiB 请求体预检。
 *
 * 视频口默认就是 16 MiB；图片口虽然本地默认允许 64 MiB，但两个台共用同一套选图流程，
 * 统一取更保守的上限，避免用户在图片口选完两张图后到视频口才被 413。
 */
export const MAX_REQUEST_BYTES = 16 * 1024 * 1024;

/** 给 prompt/model 等 JSON 字段留出的余量，base64 图片按 data URL 的精确长度计算。 */
export const REQUEST_JSON_OVERHEAD_BYTES = 64 * 1024;

export type UploadSizeInput = {
  dataUrl: string;
};

export type UploadSizeCheck =
  | {ok: true; bytes: number; limit: number}
  | {ok: false; bytes: number; limit: number};

/** data URL 是 ASCII，字符串长度即请求体中的字节数。 */
export function dataUrlBytes(dataUrl: string): number {
  return dataUrl.length;
}

/** 提交前聚合所有会进入 JSON 的图片，避免选完文件才被后端 413。 */
export function checkUploadSize(
  images: UploadSizeInput[],
  limit = MAX_REQUEST_BYTES,
): UploadSizeCheck {
  const imageBytes = images.reduce((total, image) => total + dataUrlBytes(image.dataUrl), 0);
  const bytes = imageBytes + (images.length ? REQUEST_JSON_OVERHEAD_BYTES : 0);
  return {ok: bytes <= limit, bytes, limit};
}

export function formatBytes(bytes: number): string {
  const mb = bytes / 1024 / 1024;
  return `${mb >= 10 ? mb.toFixed(1) : mb.toFixed(2)} MB`;
}

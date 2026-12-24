/**
 * 生图台选模型的口径，与官方客户端一致：按目录标签区分文生图（text-to-image）与
 * 图生图（image-to-image）。`hunyuan-image-alpha` 与 `hunyuan-image-alpha-edit` 各管
 * 一头，官方是两个独立设置（textToImageModel / imageToImageModel），各自取目录里
 * 带对应标签的第一个。
 *
 * 目录没给这两个标签的条目不拦：那可能是回退来源的数据，没有标签可依据。
 */
export const TEXT_TO_IMAGE_TAG = 'text-to-image';
export const IMAGE_TO_IMAGE_TAG = 'image-to-image';

export type ImageModeModel = {
  id: string;
  tags?: string[];
};

function tagState(m: ImageModeModel): {textToImage: boolean; imageToImage: boolean; known: boolean} {
  const tags = Array.isArray(m.tags) ? m.tags.map((tag) => String(tag).toLowerCase()) : [];
  const textToImage = tags.includes(TEXT_TO_IMAGE_TAG);
  const imageToImage = tags.includes(IMAGE_TO_IMAGE_TAG);
  return {textToImage, imageToImage, known: textToImage || imageToImage};
}

/** 这个模型能不能用在当前模式（`editing` = 带参考图的图生图）。 */
export function fitsImageMode(m: ImageModeModel, editing: boolean): boolean {
  const state = tagState(m);
  if (!state.known) return true;
  return editing ? state.imageToImage : state.textToImage;
}

/** 只能图生图的模型（目录写明 image-to-image、没写 text-to-image）。 */
export function isEditOnly(m: ImageModeModel): boolean {
  const state = tagState(m);
  return state.known && state.imageToImage && !state.textToImage;
}

/**
 * 这个模型不带参考图能不能发：只能图生图的必须带参考图，否则上游没有对应的路由。
 * 目录没给标签时退回按名字判断（`*-edit*`）。
 */
export function needsReference(m: ImageModeModel | undefined): boolean {
  if (!m) return false;
  const state = tagState(m);
  if (state.known) return isEditOnly(m);
  return /edit/i.test(m.id);
}

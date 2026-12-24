'use client';

import {useRef} from 'react';
import {ImagePlus, X} from 'lucide-react';

import {Button} from '@/components/ui/button';
import {Label} from '@/components/ui/label';
import {notify} from '@/lib/toast';
import {useT} from '@/lib/i18n/provider';
import {MAX_FILE_BYTES} from '@/components/studio/upload-limits';
import {fitImageSize, imageMimeOf, imageSizeText} from '@/components/studio/image-input';

/** 上传的单张图：data URL 直接塞进 JSON 请求体（上游接受 data URL）。 */
export type PickedImage = {
  name: string;
  dataUrl: string;
  size: number;
  /** 原图尺寸（像素）。只在需要按尺寸处理的场景读取。 */
  width?: number;
  height?: number;
};

type Props = {
  label: string;
  value: PickedImage | null;
  onChange: (next: PickedImage | null) => void;
  disabled?: boolean;
  hint?: string;
  /**
   * 每一边的最小像素（默认不限制）。传了就按它处理：过小的图等比放大到每边都不小于它，
   * 过大的图等比缩小到不超上限，并在放大时提示。视频模型的输入图有硬性下限
   * （见 image-input.ts），不处理会直接被上游拒单。
   */
  minSide?: number;
};

function readAsDataUrl(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ''));
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });
}

function loadImage(dataUrl: string): Promise<HTMLImageElement> {
  return new Promise((resolve, reject) => {
    const image = new Image();
    image.onload = () => resolve(image);
    image.onerror = () => reject(new Error('image decode failed'));
    image.src = dataUrl;
  });
}

type FittedImage = {
  dataUrl: string;
  width: number;
  height: number;
  originalWidth: number;
  originalHeight: number;
  resized: boolean;
};

/** 按下限 / 上限等比缩放；读不出尺寸或画不出图时原样返回，交给上游给出它的报错。 */
async function fitPickedImage(dataUrl: string, minSide: number): Promise<FittedImage> {
  const image = await loadImage(dataUrl);
  const originalWidth = image.naturalWidth;
  const originalHeight = image.naturalHeight;
  const unchanged: FittedImage = {
    dataUrl,
    width: originalWidth,
    height: originalHeight,
    originalWidth,
    originalHeight,
    resized: false,
  };
  const fit = fitImageSize(originalWidth, originalHeight, minSide);
  if (!fit.changed) return unchanged;
  const canvas = document.createElement('canvas');
  canvas.width = fit.width;
  canvas.height = fit.height;
  const context = canvas.getContext('2d');
  if (!context) return unchanged;
  context.imageSmoothingEnabled = true;
  context.imageSmoothingQuality = 'high';
  context.drawImage(image, 0, 0, fit.width, fit.height);
  // 照片保持 JPEG（体积小）；图标、带透明通道的图一律转 PNG，透明不丢。
  const output =
    imageMimeOf(dataUrl) === 'image/jpeg'
      ? canvas.toDataURL('image/jpeg', 0.92)
      : canvas.toDataURL('image/png');
  if (!imageMimeOf(output)) return unchanged;
  return {
    dataUrl: output,
    width: fit.width,
    height: fit.height,
    originalWidth,
    originalHeight,
    resized: true,
  };
}

/** 参考图 / 首帧图 / 蒙版的选择器：选完立刻转成 data URL，界面给缩略图与清除。 */
export function FilePicker({label, value, onChange, disabled, hint, minSide}: Props) {
  const t = useT();
  const inputRef = useRef<HTMLInputElement>(null);

  const pick = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    // 立刻清空 value：不清的话「同一个文件再选一次」不会触发 change。
    e.target.value = '';
    if (!file) return;
    if (file.size > MAX_FILE_BYTES) {
      notify.err(t('studio.fileTooLarge'), t('studio.fileTooLargeDesc', {mb: 8}));
      return;
    }
    try {
      const raw = await readAsDataUrl(file);
      let dataUrl = raw;
      let width: number | undefined;
      let height: number | undefined;
      if (minSide) {
        const fitted = await fitPickedImage(raw, minSide);
        dataUrl = fitted.dataUrl;
        width = fitted.width;
        height = fitted.height;
        if (fitted.resized) {
          notify.info(
            t(fitted.width < fitted.originalWidth ? 'studio.imageShrunk' : 'studio.imageEnlarged'),
            t('studio.imageResizedDetail', {
              name: file.name,
              from: imageSizeText(fitted.originalWidth, fitted.originalHeight),
              to: imageSizeText(fitted.width, fitted.height),
              min: minSide,
            }),
          );
        }
      }
      onChange({name: file.name, dataUrl, size: file.size, width, height});
    } catch {
      notify.err(t('studio.fileReadFailed'));
    }
  };

  return (
    <div className="space-y-1.5">
      <Label className="text-xs">{label}</Label>
      <input
        ref={inputRef}
        type="file"
        accept="image/*"
        className="hidden"
        onChange={pick}
        disabled={disabled}
      />
      {value ? (
        <div className="flex items-center gap-2 rounded-[12px] bg-background/60 p-2">
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img
            src={value.dataUrl}
            alt={value.name}
            className="h-12 w-12 shrink-0 rounded-md object-cover"
          />
          <span className="min-w-0 flex-1 truncate text-[11px] text-muted-foreground">
            {value.name}
          </span>
          {value.width ? (
            <span className="shrink-0 font-mono text-[10px] tabular-nums text-muted-foreground">
              {imageSizeText(value.width, value.height ?? 0)}
            </span>
          ) : null}
          <Button
            variant="ghost"
            size="icon"
            className="h-7 w-7 shrink-0"
            disabled={disabled}
            title={t('studio.fileClear')}
            onClick={() => onChange(null)}
          >
            <X className="h-3.5 w-3.5" />
          </Button>
        </div>
      ) : (
        <Button
          variant="outline"
          size="sm"
          className="h-8 w-full justify-start text-xs"
          disabled={disabled}
          onClick={() => inputRef.current?.click()}
        >
          <ImagePlus className="h-3.5 w-3.5" />
          {t('studio.fileChoose')}
        </Button>
      )}
      {hint && <p className="text-[10px] leading-4 text-muted-foreground">{hint}</p>}
    </div>
  );
}

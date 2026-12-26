'use client';

import {useCallback, useEffect, useMemo, useRef, useState} from 'react';
import {
  Coins,
  Download,
  Image as ImageIcon,
  Info,
  Loader2,
  RefreshCw,
  Sparkles,
  X,
} from 'lucide-react';

import {PageHeader} from '@/components/common/layout/PageHeader';
import {PageSectionTabs} from '@/components/common/layout/PageSectionTabs';
import {EmptyState} from '@/components/common/layout/EmptyState';
import {LoadError} from '@/components/common/states/LoadError';
import {Skeleton} from '@/components/ui/skeleton';
import {Button} from '@/components/ui/button';
import {Badge} from '@/components/ui/badge';
import {Label} from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {FilePicker, type PickedImage} from '@/components/studio/FilePicker';
import {fitsImageMode, needsReference} from '@/components/studio/image-models';
import {PromptField} from '@/components/studio/PromptField';
import {
  downloadImage,
  ImageDownloadError,
  MAX_IMAGE_DOWNLOAD_BYTES,
} from '@/components/studio/download-image';
import {MAX_SHOTS} from '@/components/studio/history-limits';
import {checkUploadSize, formatBytes} from '@/components/studio/upload-limits';
import {
  imageHistoryKey,
  imageResultUrl,
  isHttpUrl,
  parseShots,
  readJson,
  persistImageShot,
  RESULT_TTL_MS,
  scopedHistoryKey,
} from '@/components/studio/studio-storage';
import {
  addGenerationCredit,
  addGenerationShot,
  isCurrentGenerationSession,
  mergeGenerationShots,
  setGenerationBusy,
  tryStartGeneration,
  useGenerationSession,
  type GenerationShot as Shot,
} from '@/components/studio/generation-session';
import {errText, modelApi, studioApi} from '@/lib/api';
import {useAsyncAll} from '@/lib/use-async-data';
import {useAuth} from '@/lib/auth-context';
import {BASE_PATH} from '@/lib/base-path';
import {useRealm} from '@/lib/realm-context';
import {notify} from '@/lib/toast';
import {useT} from '@/lib/i18n/provider';
import {fmtCredit} from '@/lib/format';
import {cn} from '@/lib/utils';
import type {CatalogModel} from '@/lib/types';

/** 常见尺寸；留空 = 不指定，交给上游默认。 */
const SIZES = ['', '1024x1024', '1024x1536', '1536x1024', '1280x720', '720x1280'];
/** 画质档位取官方客户端的文案取值（low / medium / high）。 */
const QUALITIES = ['', 'low', 'medium', 'high'];

/**
 * 这个模型官方客户端会不会发 `quality`。
 *
 * 官方只按模型名前缀判断（实测客户端代码）：`hunyuan-` 与 `gemini-` 两个分支都不发
 * quality/style/background，只有其它分支才发。所以对混元模型摆画质档位是假的 ——
 * 传了上游也不看，不如不显示。
 */
function supportsQuality(m: CatalogModel | undefined): boolean {
  if (!m) return true;
  const id = m.id.toLowerCase();
  return !id.startsWith('hunyuan-') && !id.startsWith('gemini-');
}

function isImageModel(m: CatalogModel): boolean {
  return m.generation_kind === 'image' || m.image_generation === true;
}

function isChatModel(m: CatalogModel): boolean {
  return !m.generation_kind && !m.image_generation && !m.video_generation;
}

export default function ImageStudioPage() {
  const {isAdmin, verifiedUsername, verifyingIdentity, refresh} = useAuth();
  const {realm} = useRealm();
  const historyKey = scopedHistoryKey(imageHistoryKey(realm), isAdmin ? verifiedUsername : '', BASE_PATH);
  if (!historyKey && verifyingIdentity) return <StudioSkeleton />;
  if (isAdmin && !historyKey) return <LoadError variant="page" onRetry={refresh} />;
  // 账号或版本变更时，连同输入、预览和下载状态一起隔离，旧请求仍归原来的键。
  return <ImageStudio key={historyKey} historyKey={historyKey} />;
}

function ImageStudio({historyKey}: {historyKey: string}) {
  const t = useT();
  const {isAdmin} = useAuth();
  const {realm, label: realmName} = useRealm();

  const {values, isInitialLoading, isInitialFailed, isRefreshing, reload} = useAsyncAll(
    {catalog: () => modelApi.catalog(realm)},
    [realm],
  );
  const catalog = values.catalog;

  const imageModels = useMemo(
    () => (catalog?.models ?? []).filter(isImageModel),
    [catalog],
  );
  const chatModels = useMemo(() => (catalog?.models ?? []).filter(isChatModel), [catalog]);

  const [model, setModel] = useState('');
  const [prompt, setPrompt] = useState('');
  const [size, setSize] = useState('');
  const [quality, setQuality] = useState('');
  const [reference, setReference] = useState<PickedImage | null>(null);
  const [mask, setMask] = useState<PickedImage | null>(null);
  const session = useGenerationSession(historyKey);
  const {id: sessionId, busy, creditTotal: sessionCredit} = session;
  const [now, setNow] = useState(Date.now);
  // 内存保留内联图片和未能落盘的结果，已经持久化的直链每次按当前有效期恢复。
  const shots = useMemo(() => {
    if (!historyKey) return [];
    const inMemory = session.shots.map((shot) =>
      isHttpUrl(shot.url) && now - shot.ts >= RESULT_TTL_MS ? {...shot, expired: true} : shot,
    );
    return mergeGenerationShots(inMemory, parseShots(readJson(historyKey), now), MAX_SHOTS);
  }, [historyKey, session, now]);

  const [previewId, setPreviewId] = useState<string | null>(null);
  const preview = shots.find((shot) => shot.id === previewId && !shot.expired);
  const downloadControllersRef = useRef(new Map<string, AbortController>());

  // 别的标签页写入或清空记录、当前直链到期时，同步画廊与大图预览。
  useEffect(() => {
    if (!historyKey) return;
    const refresh = () => setNow(Date.now());
    const changed = (event: StorageEvent) => {
      if (!event.key || event.key === historyKey) refresh();
    };
    window.addEventListener('storage', changed);
    const next = Math.min(
      ...shots.filter((s) => !s.expired && isHttpUrl(s.url)).map((s) => s.ts + RESULT_TTL_MS),
    );
    const timer = Number.isFinite(next)
      ? window.setTimeout(refresh, Math.max(0, Math.min(RESULT_TTL_MS, next - Date.now())))
      : undefined;
    return () => {
      window.removeEventListener('storage', changed);
      window.clearTimeout(timer);
    };
  }, [historyKey, shots]);

  useEffect(() => {
    const controllers = downloadControllersRef.current;
    return () => {
      for (const controller of controllers.values()) controller.abort();
      controllers.clear();
    };
  }, []);

  // 目录到了（或换版本）就选第一个生图模型；参考图属于上一版的内容，一并清掉。
  useEffect(() => {
    setModel(imageModels[0]?.id || '');
    setReference(null);
    setMask(null);
    setQuality('');
  }, [imageModels]);

  // 从模型中心点徽章跳进来时带 `?model=`，预选那个模型。
  useEffect(() => {
    if (!imageModels.length) return;
    const wanted = new URLSearchParams(window.location.search).get('model');
    if (wanted && imageModels.some((m) => m.id === wanted)) setModel(wanted);
  }, [imageModels]);

  const current = imageModels.find((m) => m.id === model);
  const editing = !!reference;
  /** 当前模式（文生图 / 图生图）下可用的模型，与官方按标签选模型的口径一致。 */
  const modeModels = useMemo(
    () => imageModels.filter((m) => fitsImageMode(m, editing)),
    [imageModels, editing],
  );
  // 带上参考图后原先选的文生图模型不能用（反过来也一样）：换成本模式里的第一个。
  useEffect(() => {
    if (!modeModels.some((m) => m.id === model)) {
      setModel(modeModels[0]?.id || '');
    }
  }, [modeModels, model]);

  const generate = useCallback(async () => {
    const text = prompt.trim();
    if (!text || busy) return;
    if (!model) {
      notify.err(t('studio.noImageModel'));
      return;
    }
    if (needsReference(current) && !reference) {
      notify.err(t('studio.needReference'));
      return;
    }
    const upload = checkUploadSize([
      ...(reference ? [reference] : []),
      ...(reference && mask ? [mask] : []),
    ]);
    if (!upload.ok) {
      notify.err(
        t('studio.fileTooLarge'),
        `${formatBytes(upload.bytes)} / ${formatBytes(upload.limit)}`,
      );
      return;
    }
    if (!tryStartGeneration(historyKey, sessionId)) return;
    const pending = notify.info(t('studio.generating'));
    try {
      const body: Record<string, unknown> = {model, realm, prompt: text};
      if (size) body.size = size;
      if (quality) body.quality = quality;
      if (reference) body.image = reference.dataUrl;
      if (reference && mask) body.mask = mask.dataUrl;
      const res = reference
        ? await studioApi.editImage(body)
        : await studioApi.generateImage(body);
      if (!isCurrentGenerationSession(historyKey, sessionId)) return;
      const url = imageResultUrl(res.data?.[0]);
      if (!url) throw new Error(t('studio.noImageReturned'));
      const credit = typeof res.usage?.credit === 'number' ? res.usage.credit : null;
      const shot: Shot = {
        id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
        url,
        prompt: text,
        model,
        size,
        credit,
        ts: Date.now(),
        edit: !!reference,
      };
      // 即便本页已经卸载，也按请求开始时的账号与版本保存直链。
      if (!persistImageShot(historyKey, shot, MAX_SHOTS)) addGenerationShot(historyKey, shot, MAX_SHOTS);
      addGenerationCredit(historyKey, credit);
      notify.ok(
        t('studio.imageDone'),
        credit !== null ? t('studio.creditCost', {v: fmtCredit(credit)}) : undefined,
      );
    } catch (e) {
      if (isCurrentGenerationSession(historyKey, sessionId)) notify.err(t('studio.imageFailed'), errText(e));
    } finally {
      notify.dismiss(pending);
      if (isCurrentGenerationSession(historyKey, sessionId)) setGenerationBusy(historyKey, false);
    }
  }, [busy, current, historyKey, mask, model, prompt, quality, realm, reference, sessionId, size, t]);

  /**
   * 目标存储不允许跨页读取时，浏览器只会报一个笼统的网络错误 —— 这时把这张图的
   * 按钮改成「在新标签页打开」，由用户点一下在新标签页里另存（同样是浏览器直连，
   * 不经过面板转发）。新标签页必须由用户的点击触发，所以不在失败后自动弹。
   */
  const [openInTab, setOpenInTab] = useState<Set<string>>(() => new Set());
  const download = useCallback(
    async (shot: Shot) => {
      if (downloadControllersRef.current.has(shot.id)) return;
      const controller = new AbortController();
      downloadControllersRef.current.set(shot.id, controller);
      try {
        await downloadImage(shot.url, `image-${shot.id}.png`, {
          signal: controller.signal,
          baseUrl: window.location.href,
        });
      } catch (e) {
        if (controller.signal.aborted) return;
        if (e instanceof ImageDownloadError && e.code === 'network' && isHttpUrl(shot.url)) {
          setOpenInTab((prev) => new Set(prev).add(shot.id));
          notify.info(t('studio.videoOpen'), t('studio.imageOpenHint'));
          return;
        }
        const detail =
          e instanceof ImageDownloadError
            ? e.code === 'too_large'
              ? t('studio.fileTooLargeDesc', {
                  mb: Math.floor(MAX_IMAGE_DOWNLOAD_BYTES / 1024 / 1024),
                })
              : t('studio.fileReadFailed')
            : errText(e);
        notify.err(t('studio.download'), detail);
      } finally {
        downloadControllersRef.current.delete(shot.id);
      }
    },
    [t],
  );

  const header = (
    <>
      <PageHeader
        title={t('studio.imageTitle')}
        description={t('studio.imageDesc', {realm: realmName})}
        actions={
          <Button
            variant="outline"
            size="sm"
            className="rounded-full"
            disabled={isRefreshing}
            onClick={() => reload()}
          >
            {isRefreshing ? <Loader2 className="animate-spin" /> : <RefreshCw />}
            {t('studio.refreshModels')}
          </Button>
        }
      />
      <PageSectionTabs />
    </>
  );

  if ((isInitialLoading || isInitialFailed) && !busy && !shots.length) {
    return (
      <div className="flex flex-col gap-4 md:gap-6">
        {header}
        {isInitialFailed ? <LoadError variant="page" onRetry={reload} /> : <StudioSkeleton />}
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-4 md:gap-6">
      {header}

      {!isAdmin ? (
        <div className="flex items-start gap-2.5 rounded-[20px] border border-amber-500/30 bg-amber-500/10 p-4 text-xs">
          <Info className="mt-0.5 h-4 w-4 shrink-0 text-amber-500" />
          <div className="space-y-1">
            <div className="font-medium">{t('studio.adminRequired')}</div>
            <div className="text-muted-foreground">{t('studio.adminRequiredDesc')}</div>
          </div>
        </div>
      ) : (
        <div className="grid items-start gap-4 lg:grid-cols-[360px_minmax(0,1fr)]">
          {/* 控制面板 */}
          <section className="space-y-3 rounded-[20px] bg-muted p-3.5">
            <div className="space-y-1.5">
              <Label className="text-xs">{t('studio.model')}</Label>
              {isInitialFailed ? (
                <LoadError onRetry={reload} />
              ) : isInitialLoading ? (
                <Skeleton className="h-8 w-full" />
              ) : modeModels.length === 0 ? (
                <p className="text-[11px] text-muted-foreground">{t('studio.noImageModelDesc')}</p>
              ) : (
                <Select value={model} onValueChange={setModel} disabled={busy}>
                  <SelectTrigger className="h-8 text-xs" aria-label={t('studio.model')}>
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {modeModels.map((m) => (
                      <SelectItem key={m.id} value={m.id}>
                        {m.name || m.id}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              )}
              {current?.credits && (
                <p className="text-[10px] text-muted-foreground">
                  {t('studio.creditRatio', {v: current.credits})}
                </p>
              )}
            </div>

            <PromptField
              value={prompt}
              onChange={setPrompt}
              kind="image"
              realm={realm}
              chatModels={chatModels}
              disabled={busy}
              onCredit={(c) => {
                if (isCurrentGenerationSession(historyKey, sessionId)) addGenerationCredit(historyKey, c);
              }}
            />

            <div className="grid grid-cols-2 gap-2">
              <div className="space-y-1.5">
                <Label className="text-xs">{t('studio.size')}</Label>
                <Select
                  value={size || '__default__'}
                  onValueChange={(v) => setSize(v === '__default__' ? '' : v)}
                  disabled={busy}
                >
                  <SelectTrigger className="h-8 text-xs" aria-label={t('studio.size')}>
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {SIZES.map((s) => (
                      <SelectItem key={s || 'default'} value={s || '__default__'}>
                        {s || t('studio.default')}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              {supportsQuality(current) && (
                <div className="space-y-1.5">
                  <Label className="text-xs">{t('studio.quality')}</Label>
                  <Select
                    value={quality || '__default__'}
                    onValueChange={(v) => setQuality(v === '__default__' ? '' : v)}
                    disabled={busy}
                  >
                    <SelectTrigger className="h-8 text-xs" aria-label={t('studio.quality')}>
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {QUALITIES.map((q) => (
                        <SelectItem key={q || 'default'} value={q || '__default__'}>
                          {q || t('studio.default')}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
              )}
            </div>

            <FilePicker
              label={t('studio.referenceImage')}
              value={reference}
              onChange={setReference}
              disabled={busy}
              hint={t('studio.referenceHint')}
            />
            {reference && (
              <FilePicker
                label={t('studio.maskImage')}
                value={mask}
                onChange={setMask}
                disabled={busy}
                hint={t('studio.maskHint')}
              />
            )}

            <Button
              className="w-full"
              disabled={busy || !prompt.trim() || !model || modeModels.length === 0}
              onClick={generate}
            >
              {busy ? <Loader2 className="animate-spin" /> : <Sparkles />}
              {editing ? t('studio.editRun') : t('studio.generateRun')}
            </Button>

            <div className="flex items-center justify-between gap-2 text-[11px] text-muted-foreground">
              <span>{t('studio.oncePerClick')}</span>
              <Badge variant="secondary" className="rounded-full text-[10px] tabular-nums">
                <Coins className="mr-1 h-3 w-3" />
                {t('studio.sessionCredit', {v: fmtCredit(sessionCredit)})}
              </Badge>
            </div>
            <p className="text-[10px] leading-4 text-muted-foreground">{t('studio.linkExpiry')}</p>
          </section>

          {/* 结果区 */}
          <section className="min-w-0">
            {busy && (
              <p role="status" className="mb-3 flex items-center gap-2 rounded-2xl bg-muted p-3 text-sm">
                <Loader2 aria-hidden="true" className="size-4 shrink-0 motion-safe:animate-spin" />
                {t('studio.generating')}
              </p>
            )}
            {shots.length === 0 ? (
              !busy && (
                <EmptyState
                  icon={ImageIcon}
                  title={t('studio.noShots')}
                  description={t('studio.noShotsDesc')}
                />
              )
            ) : (
              <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
                {shots.map((s) => (
                  <figure
                    key={s.id}
                    className="overflow-hidden rounded-[20px] bg-muted"
                  >
                    {s.expired ? (
                      <div className="flex aspect-square w-full items-center justify-center bg-background/60 p-4 text-center text-[11px] leading-5 text-muted-foreground">
                        {t('studio.linkExpired')}
                      </div>
                    ) : (
                      /* eslint-disable-next-line @next/next/no-img-element */
                      <img
                        src={s.url}
                        alt={s.prompt}
                        className="aspect-square w-full cursor-zoom-in object-cover"
                        onClick={() => setPreviewId(s.id)}
                      />
                    )}
                    <figcaption className="space-y-1.5 p-3">
                      <p className="line-clamp-2 text-xs leading-5">{s.prompt}</p>
                      <div className="flex flex-wrap items-center gap-1.5 text-[10px] text-muted-foreground">
                        <Badge variant="secondary" className="rounded-md font-mono text-[10px]">
                          {s.model}
                        </Badge>
                        {s.size && <span>{s.size}</span>}
                        {s.edit && <span>{t('studio.edited')}</span>}
                        {s.credit !== null && (
                          <span className="inline-flex items-center gap-1 tabular-nums">
                            <Coins className="h-3 w-3" />
                            {fmtCredit(s.credit)}
                          </span>
                        )}
                      </div>
                      {!s.expired &&
                        (openInTab.has(s.id) && isHttpUrl(s.url) ? (
                          <Button asChild variant="outline" size="sm" className="h-7 w-full text-[11px]">
                            <a href={s.url} target="_blank" rel="noopener noreferrer">
                              <Download className="h-3.5 w-3.5" />
                              {t('studio.videoOpen')}
                            </a>
                          </Button>
                        ) : (
                          <Button
                            variant="outline"
                            size="sm"
                            className="h-7 w-full text-[11px]"
                            onClick={() => void download(s)}
                          >
                            <Download className="h-3.5 w-3.5" />
                            {t('studio.download')}
                          </Button>
                        ))}
                    </figcaption>
                  </figure>
                ))}
              </div>
            )}
          </section>
        </div>
      )}

      {/* 大图预览 */}
      {preview && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/80 p-4"
          onClick={() => setPreviewId(null)}
        >
          <Button
            variant="secondary"
            size="icon"
            className="absolute right-4 top-4 h-8 w-8"
            onClick={() => setPreviewId(null)}
            title={t('common.close')}
          >
            <X className="h-4 w-4" />
          </Button>
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img
            src={preview.url}
            alt={preview.prompt}
            className={cn('max-h-full max-w-full rounded-[16px] object-contain')}
            onClick={(e) => e.stopPropagation()}
          />
        </div>
      )}
    </div>
  );
}

/** 首屏骨架：左控制面板 + 右结果网格，形状与真实版面一致，数据到位时不跳。 */
function StudioSkeleton() {
  return (
    <div className="grid items-start gap-4 lg:grid-cols-[360px_minmax(0,1fr)]">
      <div className="space-y-3 rounded-[20px] bg-muted p-3.5">
        <Skeleton className="h-3 w-20" />
        <Skeleton className="h-8 w-full" />
        <Skeleton className="h-24 w-full" />
        <Skeleton className="h-8 w-full" />
        <Skeleton className="h-9 w-full" />
      </div>
      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
        {Array.from({length: 3}, (_, i) => (
          <Skeleton key={i} className="aspect-square w-full rounded-[20px]" />
        ))}
      </div>
    </div>
  );
}

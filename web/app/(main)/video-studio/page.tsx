'use client';

import {useCallback, useEffect, useMemo, useRef, useState} from 'react';
import {
  Coins,
  Download,
  Info,
  Loader2,
  RefreshCw,
  Sparkles,
  Video,
} from 'lucide-react';

import {PageHeader} from '@/components/common/layout/PageHeader';
import {PageSectionTabs} from '@/components/common/layout/PageSectionTabs';
import {EmptyState} from '@/components/common/layout/EmptyState';
import {LoadError} from '@/components/common/states/LoadError';
import {Skeleton} from '@/components/ui/skeleton';
import {Button} from '@/components/ui/button';
import {Badge} from '@/components/ui/badge';
import {Label} from '@/components/ui/label';
import {Switch} from '@/components/ui/switch';
import {Textarea} from '@/components/ui/textarea';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {FilePicker, type PickedImage} from '@/components/studio/FilePicker';
import {PromptField} from '@/components/studio/PromptField';
import {limitHistory, MAX_JOBS} from '@/components/studio/history-limits';
import {
  jobToStored,
  parseJobs,
  readJson,
  RESULT_TTL_MS,
  scopedHistoryKey,
  videoHistoryKey,
  writeJson,
  type StoredJob as Job,
} from '@/components/studio/studio-storage';
import {
  addGenerationCredit,
  isCurrentGenerationSession,
  setGenerationBusy,
  tryStartGeneration,
  updateVideoHistory,
  useGenerationSession,
} from '@/components/studio/generation-session';
import {checkUploadSize, formatBytes} from '@/components/studio/upload-limits';
import {MIN_IMAGE_SIDE} from '@/components/studio/image-input';
import {resolveVideoOptions} from '@/components/studio/video-options';
import {
  createVideoLinkLookup,
  createVideoPoller,
  isDoneVideoStatus,
  isFinalVideoStatus,
  videoResultUrl,
} from '@/components/studio/video-polling';
import {downloadVideo, VideoDownloadError} from '@/components/studio/video-download';
import {errText, modelApi, studioApi} from '@/lib/api';
import {BASE_PATH} from '@/lib/base-path';
import {useAsyncAll} from '@/lib/use-async-data';
import {useAuth} from '@/lib/auth-context';
import {useRealm} from '@/lib/realm-context';
import {notify} from '@/lib/toast';
import {useT} from '@/lib/i18n/provider';
import {fmtCredit} from '@/lib/format';
import {cn} from '@/lib/utils';
import type {CatalogModel} from '@/lib/types';

/**
 * 目标存储如果一律不允许跨页读取，就不再每次都先试一遍直接保存。
 * 只记在本页面的生命周期里：换一个存储环境（切版本）后重新试。
 */
let directSaveBlocked = false;

function isVideoModel(m: CatalogModel): boolean {
  return m.generation_kind === 'video' || m.video_generation === true;
}

function isChatModel(m: CatalogModel): boolean {
  return !m.generation_kind && !m.image_generation && !m.video_generation;
}

export default function VideoStudioPage() {
  const {isAdmin, verifiedUsername, verifyingIdentity, refresh} = useAuth();
  const {realm} = useRealm();
  const historyKey = scopedHistoryKey(videoHistoryKey(realm), isAdmin ? verifiedUsername : '', BASE_PATH);
  if (!historyKey && verifyingIdentity) return <StudioSkeleton />;
  if (isAdmin && !historyKey) return <LoadError variant="page" onRetry={refresh} />;
  return <VideoStudio key={historyKey} historyKey={historyKey} />;
}

function VideoStudio({historyKey}: {historyKey: string}) {
  const t = useT();
  const {isAdmin} = useAuth();
  const {realm, label: realmName} = useRealm();

  const {values, isInitialLoading, isInitialFailed, isRefreshing, reload} = useAsyncAll(
    {catalog: () => modelApi.catalog(realm)},
    [realm],
  );
  const catalog = values.catalog;

  const videoModels = useMemo(() => (catalog?.models ?? []).filter(isVideoModel), [catalog]);
  const chatModels = useMemo(() => (catalog?.models ?? []).filter(isChatModel), [catalog]);

  const [model, setModel] = useState('');
  const [prompt, setPrompt] = useState('');
  const [seconds, setSeconds] = useState('5');
  const [resolution, setResolution] = useState('1080P');
  const [ratio, setRatio] = useState('16:9');
  // 上游 enable_audio 默认 true；这里跟着默认开，否则用户什么都不动就静默关掉了声音。
  const [audio, setAudio] = useState(true);
  const [negativePrompt, setNegativePrompt] = useState('');
  const [watermark, setWatermark] = useState(true);
  const [firstFrame, setFirstFrame] = useState<PickedImage | null>(null);
  const [lastFrame, setLastFrame] = useState<PickedImage | null>(null);
  const [reference, setReference] = useState<PickedImage | null>(null);
  const session = useGenerationSession(historyKey);
  const {id: sessionId, busy, creditTotal: sessionCredit} = session;
  const [now, setNow] = useState(Date.now);
  const jobs = useMemo(() => {
    if (!historyKey) return [];
    return limitHistory(parseJobs(session.pendingJobs ?? readJson(historyKey), now), MAX_JOBS);
  }, [historyKey, session, now]);
  const setJobs = useCallback((update: (prev: Job[]) => Job[], submittedId?: string) => {
    updateVideoHistory(
      historyKey,
      sessionId,
      (pending) => {
        const latest = parseJobs(pending ?? readJson(historyKey));
        const cleaned = update(latest).map(jobToStored).filter((job) => job !== null);
        return limitHistory(cleaned, MAX_JOBS);
      },
      (next) => writeJson(historyKey, next),
      submittedId,
    );
  }, [historyKey, sessionId]);
  useEffect(() => {
    if (!historyKey) return;
    const changed = (event: StorageEvent) => {
      if (!event.key || event.key === historyKey) setNow(Date.now());
    };
    window.addEventListener('storage', changed);
    const next = Math.min(...jobs
      .filter((j) => isDoneVideoStatus(j.status) || !isFinalVideoStatus(j.status))
      .map((j) => j.ts + RESULT_TTL_MS));
    const timer = Number.isFinite(next)
      ? window.setTimeout(() => setNow(Date.now()), Math.max(0, Math.min(RESULT_TTL_MS, next - Date.now())))
      : undefined;
    return () => {
      window.removeEventListener('storage', changed);
      window.clearTimeout(timer);
    };
  }, [historyKey, jobs]);
  const tRef = useRef(t);
  tRef.current = t;
  const pollerRef = useRef<ReturnType<typeof createVideoPoller> | null>(null);
  if (!pollerRef.current) {
    pollerRef.current = createVideoPoller({
      // Axios 已经加过部署前缀。轮询和补查直链必须使用同一个地址。
      fetchTask: studioApi.videoTask,
      onUpdate: (taskId, patch) => {
        setJobs((prev) => prev.map((job) => (job.id === taskId ? {...job, ...patch} : job)));
      },
      onDone: (job) => {
        if (job.url) notify.ok(tRef.current('studio.videoDone'));
        else notify.info(tRef.current('studio.videoLinkLoading'));
      },
      onError: (job, error) =>
        notify.err(
          tRef.current('studio.videoFailed'),
          job.status === 'expired' ? tRef.current('studio.taskExpiry') : error || undefined,
        ),
      errorText: errText,
    });
  }
  const poller = pollerRef.current;

  // 轮询器只保留 jobs 快照；状态变化后同步，避免依赖 setState 的渲染时点。
  useEffect(() => {
    poller.setJobs(jobs);
  }, [jobs, poller]);

  // 离页时取消定时器和在途请求；重新进入页面时再从现有 jobs 恢复。
  useEffect(() => {
    poller.start();
    return () => poller.stop();
  }, [poller]);

  const [pendingLinks, setPendingLinks] = useState<ReadonlySet<string>>(() => new Set());
  const urlLookup = useRef<ReturnType<typeof createVideoLinkLookup> | null>(null);
  useEffect(() => {
    const lookup = createVideoLinkLookup({
      fetchTask: studioApi.videoTask,
      onPending: setPendingLinks,
      onFound: (job, url) => {
        setJobs((prev) => prev.map((item) =>
          item.id === job.id && item.ts === job.ts && isDoneVideoStatus(item.status) && !item.url
            ? {...item, url}
            : item,
        ));
      },
    });
    urlLookup.current = lookup;
    return () => lookup.stop();
  }, [setJobs]);
  useEffect(() => {
    urlLookup.current?.setJobs(jobs);
  }, [jobs]);

  /**
   * 下载：浏览器直接向成品直链取文件并存到本地，不经过面板转发。
   * 目标存储不允许跨页读取时，浏览器只会报一个笼统的网络错误 —— 这时把按钮改成
   * 「在新标签页打开」，由用户点一下在新标签页里另存（同样是直连）。新标签页必须
   * 由用户的点击触发，所以不在失败后自动弹。
   */
  const [openInTab, setOpenInTab] = useState<Set<string>>(() => new Set());
  const downloading = useRef<Set<string>>(new Set());
  const download = async (job: Job) => {
    if (!job.url || downloading.current.has(job.id)) return;
    downloading.current.add(job.id);
    try {
      await downloadVideo(job.url, `video-${job.id}.mp4`);
    } catch (e) {
      if (e instanceof VideoDownloadError && e.code === 'network') {
        directSaveBlocked = true;
        setOpenInTab((prev) => new Set(prev).add(job.id));
        notify.info(t('studio.videoOpen'), t('studio.videoOpenHint'));
      } else {
        notify.err(t('studio.download'), e instanceof Error ? e.message : errText(e));
      }
    } finally {
      downloading.current.delete(job.id);
    }
  };

  useEffect(() => {
    // 默认选官方客户端的默认视频模型（/v3/config 的 defaultVideoModel），与官方一致；
    // 没有标注时退回第一条能力齐全的视频模型，再没有才取目录里的第一个。
    setModel(
      videoModels.find((m) => m.is_default_video)?.id ||
        videoModels.find((m) => m.video_capability?.complete)?.id ||
        videoModels[0]?.id ||
        '',
    );
    setFirstFrame(null);
    setLastFrame(null);
    setReference(null);
  }, [videoModels]);

  /**
   * 当前模型的能力与由此推导出的选项。
   *
   * 选项**来自模型自己的声明**（官方 `/v3/config` 的 `videoGeneration`），不是我们
   * 猜的清单：能力齐全就严格按它来，不齐全才用官方那套兜底值。
   */
  const current = videoModels.find((m) => m.id === model);
  const cap = current?.video_capability ?? null;
  const complete = cap?.complete === true;
  const options = useMemo(() => resolveVideoOptions(cap), [cap]);
  const audioMode = cap?.audioMode;
  const maxPromptLength = cap?.maxPromptLength;
  /** 传了任何图（首帧 / 尾帧 / 参考图）就是图生视频：官方此时不发 aspect_ratio。 */
  const hasImageInput = !!(firstFrame || lastFrame || reference);

  // 换模型就整组回到**该模型声明的默认值**（与官方一致：默认取模型的 defaultXxx）。
  // 不保留旧选中值：上一版的选项在别的模型那里即使合法也不是它的默认档。
  useEffect(() => {
    setResolution(options.resolution);
    setRatio(options.ratio);
    setSeconds(String(options.defaultSeconds));
    setAudio(
      audioMode === 'always-on'
        ? true
        : audioMode === 'unsupported'
          ? false
          : (cap?.defaultEnableAudio ?? true),
    );
  }, [options, audioMode, cap]);

  useEffect(() => {
    if (!videoModels.length) return;
    const wanted = new URLSearchParams(window.location.search).get('model');
    if (wanted && videoModels.some((m) => m.id === wanted)) setModel(wanted);
  }, [videoModels]);

  const submit = useCallback(async () => {
    const text = prompt.trim();
    if (!text || busy) return;
    if (!model) {
      notify.err(t('studio.noVideoModel'));
      return;
    }
    const upload = checkUploadSize(
      [firstFrame, lastFrame, reference].filter((image): image is PickedImage => !!image),
    );
    if (!upload.ok) {
      notify.err(
        t('studio.fileTooLarge'),
        `${formatBytes(upload.bytes)} / ${formatBytes(upload.limit)}`,
      );
      return;
    }
    if (!tryStartGeneration(historyKey, sessionId)) return;
    const pending = notify.info(t('studio.submitting'));
    try {
      const body: Record<string, unknown> = {
        model,
        realm,
        prompt: text,
        seconds: Number(seconds),
        resolution,
        enable_audio: audio,
        watermark,
      };
      // 官方在图生视频时**不发** aspect_ratio（由输入图片决定比例），照做。
      if (!hasImageInput) body.aspect_ratio = ratio;
      if (negativePrompt.trim()) body.negative_prompt = negativePrompt.trim();
      if (firstFrame) body.image = firstFrame.dataUrl;
      if (lastFrame) body.last_image = lastFrame.dataUrl;
      if (reference) body.reference_images = [reference.dataUrl];
      const res = await studioApi.submitVideo(body);
      if (!isCurrentGenerationSession(historyKey, sessionId)) return;
      const id = res.task_id || res.id || '';
      const job = jobToStored({
        id, prompt: text, model, seconds, status: res.status || 'queued',
        progress: res.progress, credit: res.usage?.credit,
        error: res.error?.message, ts: Date.now(), url: videoResultUrl(res),
      });
      if (!job) throw new Error(t('studio.noTaskId'));
      setJobs((prev) => [job, ...prev.filter((item) => item.id !== job.id)], job.id);
      notify.ok(t('studio.submitted'), t('studio.submittedHint'));
    } catch (e) {
      if (isCurrentGenerationSession(historyKey, sessionId)) notify.err(t('studio.submitFailed'), errText(e));
    } finally {
      notify.dismiss(pending);
      if (isCurrentGenerationSession(historyKey, sessionId)) setGenerationBusy(historyKey, false);
    }
  }, [
    audio, busy, firstFrame, hasImageInput, lastFrame, model, negativePrompt, prompt, ratio,
    realm, reference, resolution, setJobs, historyKey, sessionId,
    seconds, t, watermark,
  ]);

  const header = (
    <>
      <PageHeader
        title={t('studio.videoTitle')}
        description={t('studio.videoDesc', {realm: realmName})}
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

  if (isInitialLoading || isInitialFailed) {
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
              {videoModels.length === 0 ? (
                <p className="text-[11px] text-muted-foreground">{t('studio.noVideoModelDesc')}</p>
              ) : (
                <Select value={model} onValueChange={setModel} disabled={busy}>
                  <SelectTrigger className="h-8 text-xs" aria-label={t('studio.model')}>
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {videoModels.map((m) => (
                      <SelectItem key={m.id} value={m.id}>
                        {m.name || m.id}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              )}
            </div>

            <PromptField
              value={prompt}
              onChange={setPrompt}
              kind="video"
              realm={realm}
              chatModels={chatModels}
              disabled={busy}
              onCredit={(c) => {
                if (isCurrentGenerationSession(historyKey, sessionId)) addGenerationCredit(historyKey, c);
              }}
            />

            <div className="space-y-1.5">
              <Label htmlFor="studio-negative" className="text-xs">
                {t('studio.negativePrompt')}
              </Label>
              <Textarea
                id="studio-negative"
                value={negativePrompt}
                rows={2}
                disabled={busy}
                onChange={(e) => setNegativePrompt(e.target.value)}
                placeholder={t('studio.negativePromptPlaceholder')}
                className="bg-background text-xs leading-5"
              />
              <p className="text-[10px] leading-4 text-muted-foreground">
                {t('studio.negativePromptHint')}
              </p>
            </div>

            {/* 选项来源如实标注：来自模型声明的能力，还是官方那套兜底值 */}
            <p className="text-[10px] leading-4 text-muted-foreground">
              {complete ? t('studio.capabilityFromModel') : t('studio.capabilityFallback')}
            </p>

            <div className="grid grid-cols-3 gap-2">
              <div className="space-y-1.5">
                <Label className="text-xs">{t('studio.seconds')}</Label>
                <Select value={seconds} onValueChange={setSeconds} disabled={busy}>
                  <SelectTrigger className="h-8 text-xs" aria-label={t('studio.seconds')}>
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {options.seconds.map((sec) => (
                      <SelectItem key={sec} value={String(sec)}>
                        {sec}s
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <div className="space-y-1.5">
                <Label className="text-xs">{t('studio.resolution')}</Label>
                <Select value={resolution} onValueChange={setResolution} disabled={busy}>
                  <SelectTrigger className="h-8 text-xs" aria-label={t('studio.resolution')}>
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {options.resolutions.map((r) => (
                      <SelectItem key={r} value={r}>
                        {r}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <div className="space-y-1.5">
                <Label className="text-xs">{t('studio.aspectRatio')}</Label>
                <Select
                  value={ratio}
                  onValueChange={setRatio}
                  disabled={busy || hasImageInput}
                >
                  <SelectTrigger className="h-8 text-xs" aria-label={t('studio.aspectRatio')}>
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {options.ratios.map((r) => (
                      <SelectItem key={r} value={r}>
                        {r}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
            </div>
            {hasImageInput && (
              <p className="text-[10px] leading-4 text-muted-foreground">
                {t('studio.aspectRatioLocked')}
              </p>
            )}

            {audioMode === 'unsupported' ? (
              <p className="text-[11px] text-muted-foreground">{t('studio.audioUnsupported')}</p>
            ) : (
              <div className="space-y-1">
                <div className="flex items-center justify-between gap-2">
                  <Label htmlFor="studio-audio" className="text-xs">
                    {t('studio.enableAudio')}
                  </Label>
                  <Switch
                    id="studio-audio"
                    checked={audioMode === 'always-on' ? true : audio}
                    disabled={busy || audioMode === 'always-on'}
                    onCheckedChange={setAudio}
                  />
                </div>
                {audioMode === 'always-on' && (
                  <p className="text-[10px] leading-4 text-muted-foreground">
                    {t('studio.audioAlwaysOn')}
                  </p>
                )}
              </div>
            )}

            <div className="space-y-1">
              <div className="flex items-center justify-between gap-2">
                <Label htmlFor="studio-watermark" className="text-xs">
                  {t('studio.watermark')}
                </Label>
                <Switch
                  id="studio-watermark"
                  checked={watermark}
                  disabled={busy}
                  onCheckedChange={setWatermark}
                />
              </div>
              <p className="text-[10px] leading-4 text-muted-foreground">
                {t('studio.watermarkHint')}
              </p>
            </div>

            {(!complete || cap?.supportsFirstFrame !== false) && (
              <FilePicker
                label={t('studio.firstFrame')}
                value={firstFrame}
                onChange={setFirstFrame}
                disabled={busy}
                hint={t('studio.firstFrameHint')}
                minSide={MIN_IMAGE_SIDE}
              />
            )}
            {(!complete || cap?.supportsFirstLastFrame !== false) && (
              <FilePicker
                label={t('studio.lastFrame')}
                value={lastFrame}
                onChange={setLastFrame}
                disabled={busy}
                minSide={MIN_IMAGE_SIDE}
                hint={
                  complete && cap?.lastFrameRequiresFirstFrame
                    ? t('studio.lastFrameNeedsFirst')
                    : undefined
                }
              />
            )}
            <FilePicker
              label={t('studio.referenceImage')}
              value={reference}
              onChange={setReference}
              disabled={busy}
              minSide={MIN_IMAGE_SIDE}
            />

            {typeof maxPromptLength === 'number' && maxPromptLength > 0 && (
              <p className="text-[10px] leading-4 text-muted-foreground">
                {t('studio.maxPromptLength', {n: maxPromptLength})}
              </p>
            )}

            <Button
              className="w-full"
              disabled={
                busy ||
                !prompt.trim() ||
                !model ||
                videoModels.length === 0 ||
                (typeof maxPromptLength === 'number' &&
                  maxPromptLength > 0 &&
                  prompt.trim().length > maxPromptLength)
              }
              onClick={submit}
            >
              {busy ? <Loader2 className="animate-spin" /> : <Sparkles />}
              {t('studio.submitRun')}
            </Button>

            <div className="flex items-center justify-between gap-2 text-[11px] text-muted-foreground">
              <span>{t('studio.asyncHint')}</span>
              <Badge variant="secondary" className="rounded-full text-[10px] tabular-nums">
                <Coins className="mr-1 h-3 w-3" />
                {t('studio.sessionCredit', {v: fmtCredit(sessionCredit)})}
              </Badge>
            </div>
            <p className="text-[10px] leading-4 text-muted-foreground">{t('studio.taskExpiry')}</p>
          </section>

          {/* 任务区 */}
          <section className="min-w-0 space-y-3">
            {jobs.length === 0 ? (
              <EmptyState
                icon={Video}
                title={t('studio.noJobs')}
                description={t('studio.noJobsDesc')}
              />
            ) : (
              jobs.map((j) => {
                const done = isDoneVideoStatus(j.status);
                const expired = j.status === 'expired';
                const failed = isFinalVideoStatus(j.status) && !done && !expired;
                // 成品直链：播放与下载由浏览器直连成品所在的存储，不经过面板转发。
                const playable = done && !!j.url;
                const lookingUp = pendingLinks.has(j.id);
                return (
                  <article key={j.id} className="overflow-hidden rounded-[20px] bg-muted">
                    {playable && (
                      <video
                        controls
                        preload="metadata"
                        src={j.url}
                        className="aspect-video w-full bg-black"
                      />
                    )}
                    <div className="space-y-2 p-3.5">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <Badge
                          variant="secondary"
                          className={cn(
                            'rounded-md text-[10px]',
                            done && 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-400',
                            failed && 'bg-red-500/10 text-red-600 dark:text-red-400',
                          )}
                        >
                          {failed
                            ? t('studio.statusFailed')
                            : expired
                              ? t('studio.taskExpired')
                              : done
                                ? t('studio.statusDone')
                                : t('studio.statusRunning', {n: j.progress})}
                        </Badge>
                        <Badge variant="secondary" className="rounded-md font-mono text-[10px]">
                          {j.model}
                        </Badge>
                        <span className="text-[10px] text-muted-foreground">{j.seconds}s</span>
                        {j.credit !== null && (
                          <span className="inline-flex items-center gap-1 text-[10px] tabular-nums text-muted-foreground">
                            <Coins className="h-3 w-3" />
                            {fmtCredit(j.credit)}
                          </span>
                        )}
                        {!isFinalVideoStatus(j.status) && (
                          <Loader2 className="h-3 w-3 animate-spin" />
                        )}
                      </div>

                      {/* 进度条：只有进行中才画，避免终态留一条没意义的满格条 */}
                      {!isFinalVideoStatus(j.status) && (
                        <div
                          role="progressbar"
                          aria-label={j.prompt || j.model}
                          aria-valuenow={j.progress}
                          className="h-1 w-full overflow-hidden rounded-full bg-background"
                        >
                          <div
                            className="h-full bg-foreground/60 transition-[width] motion-reduce:transition-none"
                            style={{width: `${Math.max(2, Math.min(100, j.progress))}%`}}
                          />
                        </div>
                      )}

                      <p className="line-clamp-3 text-xs leading-5">{j.prompt}</p>
                      {j.error && (
                        <p className="text-[11px] text-red-600 dark:text-red-400">{j.error}</p>
                      )}
                      {done && !playable && (
                        <div className="flex flex-wrap items-center gap-2 rounded-xl bg-background/70 p-3">
                          <p role="status" className="min-w-0 flex-[1_1_14rem] text-xs leading-5">
                            {lookingUp ? t('studio.videoLinkLoading') : t('studio.videoLinkMissing')}
                          </p>
                          <Button
                            type="button"
                            variant="outline"
                            size="sm"
                            disabled={lookingUp}
                            onClick={() => urlLookup.current?.retry(j)}
                          >
                            {lookingUp ? <Loader2 className="animate-spin" /> : <RefreshCw />}
                            {t('studio.videoLinkRetry')}
                          </Button>
                        </div>
                      )}
                      <div className="flex items-center gap-2">
                        {playable &&
                          (directSaveBlocked || openInTab.has(j.id) ? (
                            <Button asChild variant="outline" size="sm" className="h-7 text-[11px]">
                              <a href={j.url} target="_blank" rel="noopener noreferrer">
                                <Download className="h-3.5 w-3.5" />
                                {t('studio.videoOpen')}
                              </a>
                            </Button>
                          ) : (
                            <Button
                              variant="outline"
                              size="sm"
                              className="h-7 text-[11px]"
                              onClick={() => void download(j)}
                            >
                              <Download className="h-3.5 w-3.5" />
                              {t('studio.download')}
                            </Button>
                          ))}
                        <span className="truncate font-mono text-[10px] text-muted-foreground">
                          {j.id}
                        </span>
                      </div>
                    </div>
                  </article>
                );
              })
            )}
          </section>
        </div>
      )}
    </div>
  );
}

/** 首屏骨架：左控制面板 + 右任务卡，形状与真实版面一致。 */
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
      <div className="space-y-3">
        {Array.from({length: 2}, (_, i) => (
          <Skeleton key={i} className="h-28 w-full rounded-[20px]" />
        ))}
      </div>
    </div>
  );
}

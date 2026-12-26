/** 视频任务轮询的安全边界：串行、可取消、退避，并且不会永久轮询。 */
export const POLL_INTERVAL_MS = 3000;
export const MAX_POLL_INTERVAL_MS = 30000;
export const MAX_POLL_FAILURES = 5;
export const JOB_TTL_MS = 12 * 60 * 60 * 1000;

const FINAL_STATUSES = new Set([
  'completed',
  'succeeded',
  'success',
  'failed',
  'error',
  'cancelled',
  'canceled',
  'expired',
  'query_error',
  'timeout',
  'timed_out',
  'timedout',
  'not_found',
  'gone',
]);

const DONE_STATUSES = new Set(['completed', 'succeeded', 'success']);

export type VideoPollJob = {
  id: string;
  status: string;
  ts: number;
  progress?: number;
  credit?: number | null;
  seconds?: string;
  error?: string;
  /**
   * 成品的签名直链。播放与下载都直接用它，由浏览器连成品所在的存储，
   * 不让成品的字节经过面板转发（面板的流量要花钱）。
   */
  url?: string;
};

export type VideoPollPatch = Partial<Omit<VideoPollJob, 'id' | 'ts'>>;

export type VideoPollResponse = {
  status?: string;
  progress?: number;
  seconds?: string | number;
  usage?: {credit?: number};
  error?: {message?: string} | string | null;
  data?: {url?: string}[];
  videos?: {url?: string}[];
};

/** 只接受完整的 http / https 地址；其余协议与带空白、控制字符的地址一律不要。 */
export function isSafeVideoUrl(url: unknown): url is string {
  if (typeof url !== 'string' || url.length === 0 || url.length > 4096) return false;
  if (!/^https?:\/\/[^/]/i.test(url) || /[\\\s\u0000-\u001f\u007f]/.test(url)) return false;
  try {
    const parsed = new URL(url);
    return !!parsed.hostname && !parsed.username && !parsed.password;
  } catch {
    return false;
  }
}

/** 从任务回执里取第一条成品直链；没有或地址不可用时返回空串。 */
export function videoResultUrl(response: VideoPollResponse | null | undefined): string {
  for (const candidates of [response?.data, response?.videos]) {
    if (!Array.isArray(candidates)) continue;
    for (const item of candidates) {
      if (item && isSafeVideoUrl(item.url)) return item.url;
    }
  }
  return '';
}

export type VideoPollerOptions = {
  fetchTask: (taskId: string, signal: AbortSignal) => Promise<VideoPollResponse>;
  onUpdate: (taskId: string, patch: VideoPollPatch) => void;
  onDone?: (job: VideoPollJob) => void;
  onError?: (job: VideoPollJob, error: string) => void;
  errorText?: (error: unknown) => string;
  now?: () => number;
  setTimer?: (callback: () => void, ms: number) => ReturnType<typeof setTimeout>;
  clearTimer?: (timer: ReturnType<typeof setTimeout>) => void;
  pollMs?: number;
  maxPollMs?: number;
  maxFailures?: number;
  ttlMs?: number;
};

export function normaliseVideoStatus(status: unknown): string {
  return typeof status === 'string' ? status.trim().toLowerCase() : '';
}

export function isFinalVideoStatus(status: string): boolean {
  return FINAL_STATUSES.has(normaliseVideoStatus(status));
}

export function isDoneVideoStatus(status: string): boolean {
  return DONE_STATUSES.has(normaliseVideoStatus(status));
}

export function isVideoJobExpired(
  job: Pick<VideoPollJob, 'ts'>,
  now = Date.now(),
  ttlMs = JOB_TTL_MS,
): boolean {
  return now - job.ts >= ttlMs;
}

/** 完成回执可能早于成品链接。只读原任务，一次自动补查后由用户决定是否重试。 */
export function createVideoLinkLookup(options: {
  fetchTask: VideoPollerOptions['fetchTask'];
  onFound: (job: VideoPollJob, url: string) => void;
  onPending: (ids: ReadonlySet<string>) => void;
}) {
  const controller = new AbortController();
  const {signal} = controller;
  let missing: VideoPollJob[] = [];
  const tried = new Map<string, number>();
  const pending = new Map<string, VideoPollJob>();
  let running = false;

  const drain = async () => {
    if (running || signal.aborted || !pending.size) return;
    running = true;
    try {
      while (!signal.aborted && pending.size) {
        const job = pending.values().next().value!;
        let url = '';
        try {
          if (!isVideoJobExpired(job)) url = videoResultUrl(await options.fetchTask(job.id, signal));
        } catch {
          // 保留完成记录，允许稍后重试。
        }
        if (signal.aborted) return;
        // 另一标签页可能已补回链接、移除记录，或同一任务号已被复用。
        if (pending.get(job.id) !== job) continue;
        pending.delete(job.id);
        if (url && !isVideoJobExpired(job)) options.onFound(job, url);
        options.onPending(new Set(pending.keys()));
      }
    } finally {
      running = false;
    }
  };

  const setJobs = (jobs: VideoPollJob[]) => {
    if (signal.aborted) return;
    missing = jobs.filter(job => isDoneVideoStatus(job.status) && !job.url && !isVideoJobExpired(job));
    const current = new Map(missing.map(job => [job.id, job.ts]));
    for (const [id, ts] of tried) {
      if (current.get(id) === ts) continue;
      tried.delete(id);
      pending.delete(id);
    }
    for (const job of missing) {
      if (tried.has(job.id)) continue;
      tried.set(job.id, job.ts);
      pending.set(job.id, job);
    }
    options.onPending(new Set(pending.keys()));
    void drain();
  };

  const retry = (job: VideoPollJob) => {
    if (signal.aborted || pending.has(job.id) || isVideoJobExpired(job)) return;
    if (!missing.some(item => item.id === job.id && item.ts === job.ts)) return;
    pending.set(job.id, job);
    options.onPending(new Set(pending.keys()));
    void drain();
  };
  return {setJobs, retry, stop: () => controller.abort()};
}

export function videoPollBackoffMs(
  failures: number,
  pollMs = POLL_INTERVAL_MS,
  maxPollMs = MAX_POLL_INTERVAL_MS,
): number {
  if (failures <= 1) return pollMs;
  return Math.min(maxPollMs, pollMs * 2 ** Math.min(failures - 1, 10));
}

export function videoErrorText(error: unknown): string {
  if (typeof error === 'string') return error.slice(0, 500);
  if (error && typeof error === 'object') {
    const message = (error as {message?: unknown}).message;
    if (typeof message === 'string') return message.slice(0, 500);
  }
  return '';
}

function clampProgress(value: number): number {
  return Math.max(0, Math.min(100, value));
}

/**
 * 与 React 解耦的轮询器，方便用假定时器验证“上一轮结束才排下一轮”。
 *
 * 页面只需在 jobs 变化时调用 setJobs；轮询器内部保存同一份快照并立即写回，
 * 因此不会依赖 setState 的异步渲染时点来决定是否继续。
 */
export function createVideoPoller(options: VideoPollerOptions) {
  const pollMs = Math.max(250, options.pollMs ?? POLL_INTERVAL_MS);
  const maxPollMs = Math.max(pollMs, options.maxPollMs ?? MAX_POLL_INTERVAL_MS);
  const maxFailures = Math.max(1, options.maxFailures ?? MAX_POLL_FAILURES);
  const ttlMs = Math.max(1, options.ttlMs ?? JOB_TTL_MS);
  const now = options.now || Date.now;
  const setTimer =
    options.setTimer || ((callback: () => void, ms: number) => globalThis.setTimeout(callback, ms));
  const clearTimer = options.clearTimer || ((timer: ReturnType<typeof setTimeout>) =>
    globalThis.clearTimeout(timer));

  let jobs: VideoPollJob[] = [];
  let active = false;
  let running = false;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let controller: AbortController | null = null;
  const failures = new Map<string, number>();
  const notified = new Set<string>();

  const hasPending = () =>
    jobs.some((job) => !isFinalVideoStatus(job.status) && !isVideoJobExpired(job, now(), ttlMs));

  const clearScheduled = () => {
    if (timer === null) return;
    clearTimer(timer);
    timer = null;
  };

  const updateJob = (taskId: string, patch: VideoPollPatch) => {
    jobs = jobs.map((job) => (job.id === taskId ? {...job, ...patch} : job));
    options.onUpdate(taskId, patch);
  };

  const finish = (job: VideoPollJob, status: string, error: string, url = '', metadata: VideoPollPatch = {}) => {
    const patch: VideoPollPatch = {...metadata, status, error};
    // 回执没带直链时保留已有的（例如重新打开页面后补取到的那一条）。
    if (url) patch.url = url;
    const finished = {...job, ...patch};
    updateJob(job.id, patch);
    failures.delete(job.id);
    if (notified.has(job.id)) return;
    notified.add(job.id);
    if (isDoneVideoStatus(status)) options.onDone?.(finished);
    else options.onError?.(finished, error);
  };

  const schedule = (delay: number) => {
    if (!active || running || timer !== null || !hasPending()) return;
    timer = setTimer(() => {
      timer = null;
      void round();
    }, delay);
  };

  const round = async () => {
    if (!active || running) return;
    running = true;
    const currentController = new AbortController();
    controller = currentController;

    try {
      for (const snapshot of [...jobs]) {
        if (!active || currentController.signal.aborted) return;
        const job = jobs.find((item) => item.id === snapshot.id);
        if (!job || isFinalVideoStatus(job.status)) continue;
        if (isVideoJobExpired(job, now(), ttlMs)) {
          finish(job, 'expired', '');
          continue;
        }

        try {
          const response = await options.fetchTask(job.id, currentController.signal);
          if (!active || currentController.signal.aborted) return;
          const latest = jobs.find((item) => item.id === job.id);
          if (!latest || isFinalVideoStatus(latest.status)) continue;
          if (isVideoJobExpired(latest, now(), ttlMs)) {
            finish(latest, 'expired', '');
            continue;
          }

          const status = normaliseVideoStatus(response.status) || latest.status;
          const error = videoErrorText(response.error);
          failures.delete(job.id);
          const metadata: VideoPollPatch = {
            progress:
              typeof response.progress === 'number' && Number.isFinite(response.progress)
                ? clampProgress(response.progress)
                : latest.progress,
            credit:
              typeof response.usage?.credit === 'number' &&
              Number.isFinite(response.usage.credit) && response.usage.credit >= 0
                ? response.usage.credit
                : latest.credit,
            seconds:
              response.seconds !== undefined &&
              response.seconds !== null &&
              String(response.seconds).trim()
                ? String(response.seconds)
                : latest.seconds,
          };
          if (isFinalVideoStatus(status)) {
            const url = isDoneVideoStatus(status) ? videoResultUrl(response) : '';
            finish(latest, status, error, url, metadata);
          } else {
            updateJob(job.id, {...metadata, status, error});
          }
        } catch (error) {
          if (!active || currentController.signal.aborted) return;
          const latest = jobs.find((item) => item.id === job.id);
          if (!latest || isFinalVideoStatus(latest.status)) continue;
          const count = (failures.get(job.id) || 0) + 1;
          failures.set(job.id, count);
          const message =
            options.errorText?.(error) || videoErrorText(error) || 'Video task query failed';
          if (count >= maxFailures) {
            finish(latest, 'query_error', message);
          } else {
            updateJob(job.id, {error: message});
          }
        }
      }
    } finally {
      if (controller === currentController) controller = null;
      running = false;
      if (!active) return;

      const pending = jobs.filter(
        (job) => !isFinalVideoStatus(job.status) && !isVideoJobExpired(job, now(), ttlMs),
      );
      if (!pending.length) return;

      let delay = pollMs;
      for (const job of pending) {
        delay = Math.max(
          delay,
          videoPollBackoffMs(failures.get(job.id) || 0, pollMs, maxPollMs),
        );
      }
      schedule(delay);
    }
  };

  const setJobs = (next: VideoPollJob[]) => {
    jobs = next.map((job) => ({...job}));
    const ids = new Set(jobs.map((job) => job.id));
    for (const id of failures.keys()) if (!ids.has(id)) failures.delete(id);
    for (const id of notified) if (!ids.has(id)) notified.delete(id);

    if (!active) return;
    for (const job of jobs) {
      if (!isFinalVideoStatus(job.status) && isVideoJobExpired(job, now(), ttlMs)) {
        finish(job, 'expired', '');
      }
    }

    if (!hasPending()) {
      clearScheduled();
      controller?.abort();
      return;
    }
    if (!running && timer === null) schedule(pollMs);
  };

  const start = () => {
    if (active) return;
    active = true;
    setJobs(jobs);
  };

  const stop = () => {
    active = false;
    clearScheduled();
    controller?.abort();
    controller = null;
  };

  return {start, stop, setJobs};
}

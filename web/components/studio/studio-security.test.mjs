import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';

import {
  downloadImage,
  ImageDownloadError,
  MAX_IMAGE_DOWNLOAD_BYTES,
} from './download-image.ts';
import {
  isObjectUrl,
  limitHistory,
  MAX_JOBS,
  MAX_SHOTS,
  releaseHistoryObjectUrls,
} from './history-limits.ts';
import {capOptimizedPrompt, MAX_OPTIMIZED_PROMPT_LENGTH} from './prompt-limits.ts';
import {
  fitsImageMode,
  isEditOnly,
  needsReference,
} from './image-models.ts';
import {fitImageSize, imageMimeOf, MAX_IMAGE_SIDE, MIN_IMAGE_SIDE} from './image-input.ts';
import {downloadVideo, VideoDownloadError} from './video-download.ts';
import {
  imageHistoryKey,
  isHttpUrl,
  jobToStored,
  optimizerKey,
  parseJobs,
  parseOptimizer,
  parseShots,
  readJson,
  RESULT_TTL_MS,
  shotToStored,
  videoHistoryKey,
  writeJson,
} from './studio-storage.ts';
import {
  checkUploadSize,
  MAX_FILE_BYTES,
  MAX_REQUEST_BYTES,
  REQUEST_JSON_OVERHEAD_BYTES,
} from './upload-limits.ts';
import {
  createVideoLinkLookup,
  createVideoPoller,
  isDoneVideoStatus,
  isFinalVideoStatus,
  JOB_TTL_MS,
  MAX_POLL_FAILURES,
  POLL_INTERVAL_MS,
  videoPollBackoffMs,
  isSafeVideoUrl,
  videoResultUrl,
} from './video-polling.ts';
import {
  MAX_SECOND_OPTIONS,
  MAX_VIDEO_SECONDS,
  MIN_VIDEO_SECONDS,
  resolveVideoOptions,
} from './video-options.ts';

function fakeDocument(clickError) {
  const state = {appended: false, removed: false, clicks: 0, anchor: null};
  const anchor = {
    href: '',
    download: '',
    click() {
      state.clicks += 1;
      if (clickError) throw clickError;
    },
    remove() {
      state.removed = true;
    },
  };
  return {
    state,
    document: {
      body: {
        appendChild(node) {
          assert.equal(node, anchor);
          state.appended = true;
        },
      },
      createElement(tag) {
        assert.equal(tag, 'a');
        state.anchor = anchor;
        return anchor;
      },
    },
  };
}

function fakeUrlApi() {
  const state = {created: [], revoked: []};
  return {
    state,
    api: {
      createObjectURL(blob) {
        state.created.push(blob);
        return `blob:test-${state.created.length}`;
      },
      revokeObjectURL(url) {
        state.revoked.push(url);
      },
    },
  };
}

test('image download rejects unsafe URLs before fetching', async () => {
  for (const url of ['javascript:alert(1)', 'file:///tmp/a.png', 'https://user:pass@example.com/a.png']) {
    let fetched = false;
    await assert.rejects(
      downloadImage(url, 'a.png', {
        baseUrl: 'https://panel.example.test',
        fetchImpl: async () => {
          fetched = true;
          return new Response('no');
        },
      }),
      (error) => error instanceof ImageDownloadError && error.code === 'invalid_url',
    );
    assert.equal(fetched, false);
  }
});

test('image download omits credentials, validates response and releases Object URL', async () => {
  const doc = fakeDocument();
  const urls = fakeUrlApi();
  let request;
  const response = new Response(new Uint8Array([1, 2, 3]), {
    status: 200,
    headers: {'content-type': 'image/png; charset=binary'},
  });
  await downloadImage('https://cdn.example.test/a.png', 'a.png', {
    baseUrl: 'https://panel.example.test',
    documentImpl: doc.document,
    urlApi: urls.api,
    fetchImpl: async (url, init) => {
      request = {url, init};
      return response;
    },
  });
  assert.equal(request.url, 'https://cdn.example.test/a.png');
  assert.equal(request.init.credentials, 'omit');
  assert.equal(doc.state.clicks, 1);
  assert.equal(doc.state.appended, true);
  assert.equal(doc.state.removed, true);
  assert.equal(urls.state.created.length, 1);
  assert.deepEqual(urls.state.revoked, ['blob:test-1']);
});

test('image download reports a blocked cross-origin read as a network failure', async () => {
  await assert.rejects(
    downloadImage('https://bucket.cos.ap-guangzhou.myqcloud.com/a.png?q-sign=1', 'a.png', {
      documentImpl: fakeDocument().document,
      urlApi: fakeUrlApi().api,
      fetchImpl: async () => {
        throw new TypeError('Failed to fetch');
      },
    }),
    (error) => error instanceof ImageDownloadError && error.code === 'network',
  );
});

test('image download revokes Object URL even when click throws', async () => {
  const doc = fakeDocument(new Error('click failed'));
  const urls = fakeUrlApi();
  await assert.rejects(
    downloadImage('https://cdn.example.test/a.png', 'a.png', {
      baseUrl: 'https://panel.example.test',
      documentImpl: doc.document,
      urlApi: urls.api,
      fetchImpl: async () =>
        new Response('png', {status: 200, headers: {'content-type': 'image/png'}}),
    }),
    /click failed/,
  );
  assert.equal(doc.state.removed, true);
  assert.deepEqual(urls.state.revoked, ['blob:test-1']);
});

test('image download rejects non-OK, wrong MIME and oversized bodies', async () => {
  const doc = fakeDocument();
  const urls = fakeUrlApi();
  const base = {
    baseUrl: 'https://panel.example.test',
    documentImpl: doc.document,
    urlApi: urls.api,
  };
  await assert.rejects(
    downloadImage('https://cdn.example.test/a.png', 'a.png', {
      ...base,
      fetchImpl: async () => new Response('no', {status: 500, headers: {'content-type': 'image/png'}}),
    }),
    (error) => error instanceof ImageDownloadError && error.code === 'http_status',
  );
  await assert.rejects(
    downloadImage('https://cdn.example.test/a.png', 'a.png', {
      ...base,
      fetchImpl: async () => new Response('<html>no</html>', {status: 200, headers: {'content-type': 'text/html'}}),
    }),
    (error) => error instanceof ImageDownloadError && error.code === 'invalid_mime',
  );
  await assert.rejects(
    downloadImage('https://cdn.example.test/a.png', 'a.png', {
      ...base,
      fetchImpl: async () =>
        new Response('no', {
          status: 200,
          headers: {'content-type': 'image/png', 'content-length': String(MAX_IMAGE_DOWNLOAD_BYTES + 1)},
        }),
    }),
    (error) => error instanceof ImageDownloadError && error.code === 'too_large',
  );
  await assert.rejects(
    downloadImage('https://cdn.example.test/a.png', 'a.png', {
      ...base,
      fetchImpl: async () => ({
        ok: true,
        status: 200,
        headers: new Headers({'content-type': 'image/png'}),
        body: null,
        blob: async () => ({size: MAX_IMAGE_DOWNLOAD_BYTES + 1, type: 'image/png'}),
      }),
    }),
    (error) => error instanceof ImageDownloadError && error.code === 'too_large',
  );
  assert.equal(urls.state.created.length, 0);
});

test('upload preflight counts base64 data URLs plus JSON overhead', () => {
  const fileBytes = 8 * 1024 * 1024;
  const base64Bytes = 4 * Math.ceil(fileBytes / 3);
  const one = {dataUrl: `data:image/png;base64,${'a'.repeat(base64Bytes)}`};
  const single = checkUploadSize([one]);
  assert.equal(single.ok, true);
  assert.equal(single.bytes, one.dataUrl.length + REQUEST_JSON_OVERHEAD_BYTES);
  assert.equal(MAX_FILE_BYTES, 8 * 1024 * 1024);

  const aggregate = checkUploadSize([one, one]);
  assert.equal(aggregate.ok, false);
  assert.ok(aggregate.bytes > MAX_REQUEST_BYTES);
  assert.equal(checkUploadSize([]).ok, true);
});

test('optimized prompts are trimmed and capped', () => {
  assert.equal(capOptimizedPrompt('  hello  '), 'hello');
  assert.equal(capOptimizedPrompt('x'.repeat(MAX_OPTIMIZED_PROMPT_LENGTH + 100)).length,
    MAX_OPTIMIZED_PROMPT_LENGTH);
  assert.equal(capOptimizedPrompt(null), '');
});

test('history limits evict old items and release only Object URLs', () => {
  assert.equal(MAX_SHOTS > 0 && MAX_SHOTS <= 100, true);
  assert.equal(MAX_JOBS > 0 && MAX_JOBS <= 200, true);
  assert.deepEqual(limitHistory([1, 2, 3], 2), [1, 2]);

  const original = URL.revokeObjectURL;
  const revoked = [];
  URL.revokeObjectURL = (url) => revoked.push(url);
  try {
    const items = [{url: 'blob:one'}, {url: 'https://example.test/a.png'}, {url: 'data:image/png;base64,aa'}];
    releaseHistoryObjectUrls(items, (item) => item.url);
    assert.deepEqual(revoked, ['blob:one']);
    assert.equal(isObjectUrl('blob:one'), true);
    assert.equal(isObjectUrl('https://example.test/a.png'), false);
  } finally {
    URL.revokeObjectURL = original;
  }
});

test('video seconds clamp ranges and cap option count', () => {
  const ranged = resolveVideoOptions({minSeconds: -100, maxSeconds: 100000});
  assert.equal(ranged.seconds.length, MAX_SECOND_OPTIONS);
  assert.equal(ranged.seconds[0], MIN_VIDEO_SECONDS);
  assert.equal(ranged.seconds.at(-1), MAX_VIDEO_SECONDS);
  assert.equal(ranged.defaultSeconds, 5);

  const supported = resolveVideoOptions({
    supportedSeconds: [60, 5, 5, -1, 0, 61, 4.5, Number.NaN, Number.POSITIVE_INFINITY, 30],
    defaultSeconds: 30,
  });
  assert.deepEqual(supported.seconds, [5, 30, 60]);
  assert.equal(supported.defaultSeconds, 30);

  const huge = resolveVideoOptions({
    supportedSeconds: Array.from({length: 5000}, (_, index) => index + 1),
    defaultSeconds: 4321,
  });
  assert.equal(huge.seconds.length, MAX_SECOND_OPTIONS);
  assert.ok(huge.seconds.every((value) => value >= MIN_VIDEO_SECONDS && value <= MAX_VIDEO_SECONDS));
  assert.deepEqual(resolveVideoOptions({minSeconds: 100}).seconds, [MAX_VIDEO_SECONDS]);
  assert.deepEqual(resolveVideoOptions({maxSeconds: 0}).seconds, [MIN_VIDEO_SECONDS]);
});

test('video status helpers treat expired/query_error/timeout as terminal', () => {
  for (const status of ['expired', 'query_error', 'timeout', 'timed_out', 'failed']) {
    assert.equal(isFinalVideoStatus(status), true, status);
    assert.equal(isDoneVideoStatus(status), false, status);
  }
  assert.equal(isFinalVideoStatus('in_progress'), false);
  assert.equal(isDoneVideoStatus('completed'), true);
  assert.equal(videoPollBackoffMs(1), POLL_INTERVAL_MS);
  assert.equal(videoPollBackoffMs(2), POLL_INTERVAL_MS * 2);
  assert.equal(videoPollBackoffMs(20), 30000);
  assert.equal(MAX_POLL_FAILURES, 5);
});

function fakeTimers() {
  let nextId = 1;
  const timers = new Map();
  return {
    setTimer(callback, ms) {
      const id = nextId++;
      timers.set(id, {callback, ms});
      return id;
    },
    clearTimer(id) {
      timers.delete(id);
    },
    get size() {
      return timers.size;
    },
    runNext() {
      const entry = timers.entries().next();
      if (entry.done) return null;
      const [id, timer] = entry.value;
      timers.delete(id);
      timer.callback();
      return timer;
    },
  };
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return {promise, resolve, reject};
}

const flush = () => new Promise((resolve) => setImmediate(resolve));

test('completed videos get one automatic link lookup, then only an explicit retry', async () => {
  const job = {id: 'ready', status: 'completed', ts: Date.now(), credit: 5};
  const link = 'https://bucket.cos.myqcloud.com/result.mp4';
  const requests = [];
  const found = [];
  let pending;
  const response = deferred();
  const lookup = createVideoLinkLookup({
    fetchTask: async (id) => {
      requests.push(id);
      if (requests.length === 1) throw new Error('upstream unavailable');
      if (requests.length === 2) return {data: [{url: 'javascript:void(0)'}]};
      return response.promise;
    },
    onPending: (ids) => { pending = [...ids]; },
    onFound: (job, url) => found.push([job.id, url]),
  });
  lookup.setJobs([
    job,
    {...job, id: 'has-link', url: link},
    {...job, id: 'running', status: 'queued'},
    {...job, id: 'expired', ts: Date.now() - JOB_TTL_MS},
    {...job, id: 'failed', status: 'failed'},
  ]);
  await flush();
  assert.deepEqual(pending, []);
  lookup.setJobs([{...job}]);
  lookup.retry({...job, ts: job.ts - 1});
  assert.deepEqual(requests, ['ready']);
  lookup.retry(job);
  await flush();
  assert.deepEqual(found, []);
  lookup.retry(job);
  lookup.retry(job);
  lookup.setJobs([{...job}]);
  assert.deepEqual(pending, ['ready']);
  response.resolve({videos: [{url: link}], usage: {credit: 99}});
  await flush();
  assert.deepEqual(found, [['ready', link]]);
  assert.equal(job.credit, 5);
  assert.deepEqual(pending, []);
  lookup.setJobs([{...job, url: link}]);
  lookup.retry(job);
  assert.deepEqual(requests, ['ready', 'ready', 'ready']);
  lookup.stop();
});

test('link lookups stay serial and ignore stale or cancelled responses', async () => {
  const first = {id: 'one', status: 'success', ts: Date.now()};
  const next = {...first, id: 'two'};
  const link = 'https://bucket.cos.myqcloud.com/result.mp4';
  const requests = [];
  const found = [];
  const lookup = createVideoLinkLookup({
    fetchTask: (id, signal) => {
      const task = deferred();
      requests.push({id, signal, task});
      return task.promise;
    },
    onPending: () => {},
    onFound: (job, url) => found.push([job.id, url]),
  });
  lookup.setJobs([first, next]);
  lookup.setJobs([{...first, url: link}, next]);
  assert.equal(requests.length, 1);
  requests[0].task.resolve({data: [{url: link + '?older'}]});
  await flush();
  assert.deepEqual(requests.map(r => r.id), ['one', 'two']);
  lookup.stop();
  assert.ok(requests[1].signal.aborted);
  requests[1].task.resolve({data: [{url: link}]});
  await flush();
  lookup.retry(next);
  assert.equal(requests.length, 2);
  assert.deepEqual(found, []);
});

test('video poller runs requests serially and schedules only after the round completes', async () => {
  const timers = fakeTimers();
  const first = deferred();
  const second = deferred();
  const calls = [];
  const updates = [];
  let done = 0;
  const poller = createVideoPoller({
    now: () => 0,
    setTimer: timers.setTimer,
    clearTimer: timers.clearTimer,
    fetchTask: (id) => {
      calls.push(id);
      return id === 'a' ? first.promise : second.promise;
    },
    onUpdate: (id, patch) => updates.push({id, ...patch}),
    onDone: () => { done += 1; },
  });
  poller.setJobs([
    {id: 'a', status: 'queued', ts: 0},
    {id: 'b', status: 'queued', ts: 0},
  ]);
  poller.start();
  assert.equal(timers.size, 1);
  assert.equal(timers.runNext().ms, POLL_INTERVAL_MS);
  assert.deepEqual(calls, ['a']);
  assert.equal(timers.size, 0, 'must not schedule the next round while a request is in flight');

  poller.setJobs([
    {id: 'a', status: 'queued', ts: 0},
    {id: 'b', status: 'queued', ts: 0},
  ]);
  assert.equal(timers.size, 0, 're-entering setJobs must not create another timer');

  first.resolve({status: 'in_progress', progress: 25});
  await flush();
  assert.deepEqual(calls, ['a', 'b']);
  assert.equal(timers.size, 0);

  second.resolve({status: 'completed', progress: 100});
  await flush();
  assert.equal(done, 1);
  assert.equal(updates.some((item) => item.id === 'b' && item.status === 'completed'), true);
  assert.equal(timers.size, 1, 'the next round is scheduled only after both requests finish');
  poller.stop();
});

test('video poller aborts in-flight requests on stop', async () => {
  const timers = fakeTimers();
  let signal;
  let errors = 0;
  const poller = createVideoPoller({
    now: () => 0,
    setTimer: timers.setTimer,
    clearTimer: timers.clearTimer,
    fetchTask: (_id, currentSignal) => {
      signal = currentSignal;
      return new Promise((_resolve, reject) => {
        currentSignal.addEventListener('abort', () =>
          reject(new DOMException('Aborted', 'AbortError')),
        );
      });
    },
    onUpdate: () => {},
    onError: () => { errors += 1; },
  });
  poller.setJobs([{id: 'a', status: 'queued', ts: 0}]);
  poller.start();
  timers.runNext();
  assert.equal(signal.aborted, false);
  poller.stop();
  assert.equal(signal.aborted, true);
  await flush();
  assert.equal(errors, 0);
  assert.equal(timers.size, 0);
});

test('video poller backs off query errors and stops after the failure limit', async () => {
  const timers = fakeTimers();
  const updates = [];
  const errors = [];
  const poller = createVideoPoller({
    now: () => 0,
    pollMs: 250,
    maxPollMs: 1000,
    maxFailures: 3,
    setTimer: timers.setTimer,
    clearTimer: timers.clearTimer,
    fetchTask: async () => { throw new Error('boom'); },
    onUpdate: (id, patch) => updates.push({id, ...patch}),
    onError: (job, error) => errors.push({job, error}),
    errorText: () => 'boom',
  });
  poller.setJobs([{id: 'a', status: 'queued', ts: 0}]);
  poller.start();
  assert.equal(timers.runNext().ms, 250);
  await flush();
  assert.equal(timers.runNext().ms, 250);
  await flush();
  assert.equal(timers.runNext().ms, 500);
  await flush();
  assert.equal(timers.size, 0);
  assert.equal(updates.at(-1).status, 'query_error');
  assert.equal(errors.length, 1);
  assert.equal(errors[0].error, 'boom');
  poller.stop();
});

test('video poller treats returned terminal states and TTL expiry as final', async () => {
  for (const status of ['expired', 'query_error', 'timeout']) {
    const timers = fakeTimers();
    const errors = [];
    const poller = createVideoPoller({
      now: () => 0,
      setTimer: timers.setTimer,
      clearTimer: timers.clearTimer,
      fetchTask: async () => ({status}),
      onUpdate: () => {},
      onError: (job) => errors.push(job.status),
    });
    poller.setJobs([{id: 'a', status: 'queued', ts: 0}]);
    poller.start();
    timers.runNext();
    await flush();
    assert.equal(timers.size, 0, status);
    assert.deepEqual(errors, [status]);
    poller.stop();
  }

  const timers = fakeTimers();
  const updates = [];
  const errors = [];
  const poller = createVideoPoller({
    now: () => JOB_TTL_MS,
    setTimer: timers.setTimer,
    clearTimer: timers.clearTimer,
    fetchTask: async () => ({status: 'in_progress'}),
    onUpdate: (_id, patch) => updates.push(patch),
    onError: (job) => errors.push(job.status),
  });
  poller.setJobs([{id: 'a', status: 'queued', ts: 0}]);
  poller.start();
  assert.equal(timers.size, 0);
  assert.equal(updates.at(-1).status, 'expired');
  assert.deepEqual(errors, ['expired']);
  poller.stop();
});

test('studio pages wire the hardened helpers and do not retain unsafe fallbacks', () => {
  const imagePage = readFileSync(new URL('../../app/(main)/image-studio/page.tsx', import.meta.url), 'utf8');
  const videoPage = readFileSync(new URL('../../app/(main)/video-studio/page.tsx', import.meta.url), 'utf8');
  const filePicker = readFileSync(new URL('./FilePicker.tsx', import.meta.url), 'utf8');
  const promptField = readFileSync(new URL('./PromptField.tsx', import.meta.url), 'utf8');

  assert.doesNotMatch(imagePage, /window\.open/);
  assert.doesNotMatch(videoPage, /setInterval/);
  assert.match(imagePage, /checkUploadSize\(/);
  assert.match(videoPage, /checkUploadSize\(/);
  assert.match(imagePage, /mergeGenerationShots\([\s\S]*MAX_SHOTS\)/);
  assert.match(imagePage, /addGenerationShot\(historyKey, shot, MAX_SHOTS\)/);
  assert.match(videoPage, /limitHistory\([\s\S]*MAX_JOBS/);
  assert.match(videoPage, /poller\.start\(\)[\s\S]*poller\.stop\(\)/);
  assert.match(filePicker, /MAX_FILE_BYTES/);
  assert.match(promptField, /capOptimizedPrompt\(/);
  // 生图台按目录标签区分文生图 / 图生图；生视频台优先官方默认视频模型
  assert.match(imagePage, /fitsImageMode\(/);
  assert.match(imagePage, /needsReference\(current\)/);
  assert.match(videoPage, /is_default_video/);
});

test('image studio picks models by catalog tags the way the official client does', () => {
  const textToImage = {id: 'hunyuan-image-alpha', tags: ['text-to-image']};
  const edit = {id: 'hunyuan-image-alpha-edit', tags: ['image-to-image']};
  const both = {id: 'hy-image', tags: ['text-to-image', 'image-to-image']};
  const untagged = {id: 'gpt-image', tags: ['craft']};

  assert.equal(fitsImageMode(textToImage, false), true);
  assert.equal(fitsImageMode(textToImage, true), false, '文生图模型不能拿去图生图');
  assert.equal(fitsImageMode(edit, true), true);
  assert.equal(fitsImageMode(edit, false), false, '图生图模型不能拿去文生图');
  assert.equal(fitsImageMode(both, false), true);
  assert.equal(fitsImageMode(both, true), true);
  assert.equal(fitsImageMode(untagged, false), true, '没有标签的条目不拦');
  assert.equal(fitsImageMode(untagged, true), true);

  assert.equal(isEditOnly(edit), true);
  assert.equal(isEditOnly(textToImage), false);
  assert.equal(isEditOnly(both), false);

  assert.equal(needsReference(edit), true, '只能图生图的模型必须带参考图');
  assert.equal(needsReference(textToImage), false);
  assert.equal(needsReference(untagged), false);
  assert.equal(needsReference({id: 'x-edit', tags: ['craft']}), true, '没有标签时按名字判断');
  assert.equal(needsReference(undefined), false);
});

test('video input images are scaled into the side limits the upstream enforces', () => {
  assert.equal(MIN_IMAGE_SIDE, 256);
  assert.equal(MAX_IMAGE_SIDE, 5760);

  // 2026-12-08 上游原样拒单的两张图：1304x64 与 200x191
  const strip = fitImageSize(1304, 64);
  assert.deepEqual([strip.width, strip.height, strip.changed, strip.fits], [5216, 256, true, true]);
  const icon = fitImageSize(200, 191);
  assert.deepEqual([icon.width, icon.height, icon.changed, icon.fits], [268, 256, true, true]);

  const fine = fitImageSize(1024, 1024);
  assert.equal(fine.changed, false, '尺寸合格的不动');
  assert.equal(fine.fits, true);

  const huge = fitImageSize(8000, 6000);
  assert.deepEqual([huge.width, huge.height, huge.changed], [5760, 4320, true], '超过上限的等比缩小');

  // 比例过于极端：放大到下限会顶破上限，只能缩到上限并如实标记为不合格
  const extreme = fitImageSize(10000, 100);
  assert.deepEqual([extreme.width, extreme.height, extreme.fits], [5760, 58, false]);

  const broken = fitImageSize(0, 100);
  assert.deepEqual([broken.changed, broken.fits], [false, false]);

  assert.equal(imageMimeOf('data:image/png;base64,AAAA'), 'image/png');
  assert.equal(imageMimeOf('data:text/plain;base64,AAAA'), '');
  assert.equal(imageMimeOf('https://example.com/a.png'), '');
});

function fakeStorage() {
  const map = new Map();
  return {
    map,
    getItem: (key) => (map.has(key) ? map.get(key) : null),
    setItem: (key, value) => {
      map.set(key, String(value));
    },
  };
}

const HOUR = 60 * 60 * 1000;

test('studio storage keeps only what it can safely restore', () => {
  const storage = fakeStorage();
  const key = imageHistoryKey('cn');
  assert.ok(writeJson(key, [{id: 'a'}], storage));
  assert.deepEqual(readJson(key, storage), [{id: 'a'}]);
  assert.equal(readJson('wbm.studio.v1.missing', storage), null);

  storage.setItem(key, '{not json');
  assert.equal(readJson(key, storage), null, '损坏的数据整条丢弃');
  storage.setItem(key, 'x'.repeat(600 * 1024));
  assert.equal(readJson(key, storage), null, '异常大的数据不解析');
  assert.equal(readJson(key, null), null, '没有本地存储时当作空');
  assert.equal(writeJson(key, {}, null), false);

  const throwing = {getItem: () => {throw new Error('blocked');}, setItem: () => {throw new Error('quota');}};
  assert.equal(readJson(key, throwing), null);
  assert.equal(writeJson(key, {a: 1}, throwing), false, '配额用尽不抛错');

  assert.equal(optimizerKey('image', 'cn'), 'wbm.studio.v1.optimizer.image.cn');
  assert.equal(videoHistoryKey('global'), 'wbm.studio.v1.history.video.global');
  assert.notEqual(imageHistoryKey('cn'), imageHistoryKey('global'), '两个版本的记录分开存');
});

test('stored addresses never allow script or in-page schemes', () => {
  assert.equal(isHttpUrl('https://example.com/a.png?q-signature=1'), true);
  assert.equal(isHttpUrl('http://example.com/a.png'), true);
  assert.equal(isHttpUrl('javascript:alert(1)'), false);
  assert.equal(isHttpUrl('JavaScript:alert(1)'), false);
  assert.equal(isHttpUrl('data:image/png;base64,AAAA'), false);
  assert.equal(isHttpUrl('blob:https://example.com/abc'), false);
  assert.equal(isHttpUrl(' https://example.com/a.png'), false, '带空白的地址有歧义');
  assert.equal(isHttpUrl('https://exa mple.com/a.png'), false);
  assert.equal(isHttpUrl('https://example.com/a\n.png'), false);
  assert.equal(isHttpUrl('//example.com/a.png'), false);
});

test('image history restores linked shots and marks expired ones', () => {
  const now = 1_800_000_000_000;
  const stored = [
    {id: 'shot-1', url: 'https://bucket.cos.ap-gz.myqcloud.com/a.png', prompt: '一只猫', model: 'hunyuan-image-alpha',
      size: '1024x1024', credit: 6.91, ts: now - HOUR, edit: false},
    {id: 'shot-2', url: 'https://bucket.cos.ap-gz.myqcloud.com/b.png', prompt: '旧图', model: 'hunyuan-image-alpha',
      size: '', credit: null, ts: now - RESULT_TTL_MS - 1, edit: true},
    {id: 'shot-3', url: 'blob:https://panel/abc', prompt: '本次会话的图', ts: now},
    {id: 'shot-4', url: 'javascript:alert(1)', prompt: '被改写过的记录', ts: now},
    {id: 'shot-5', url: 'https://bucket.cos.ap-gz.myqcloud.com/c.png', prompt: 'x'.repeat(9000), ts: now},
    {id: 'bad id with spaces', url: 'https://example.com/d.png', ts: now},
    {id: 'shot-6', url: 'https://example.com/e.png', ts: 'not a time'},
    'garbage',
  ];
  const shots = parseShots(stored, now);
  assert.deepEqual(shots.map((shot) => shot.id), ['shot-1', 'shot-2', 'shot-5']);
  assert.deepEqual(
    shots.map((shot) => shot.expired),
    [false, true, false],
    '过了直链有效期的记录标成过期',
  );
  assert.ok(shots[2].prompt.length <= 4000, '提示词长度封顶');
  assert.equal(shots[0].credit, 6.91);
  assert.equal(shots[1].credit, null);
  assert.equal(shotToStored({id: 'x', url: 'data:image/png;base64,AAAA', ts: now}), null);
  assert.deepEqual(parseShots({nope: 1}, now), []);
  assert.deepEqual(parseShots(null, now), []);
});

test('video history resumes pending jobs and expires what the upstream no longer keeps', () => {
  const now = 1_800_000_000_000;
  const stored = [
    {id: 'task-running', prompt: '进行中', model: 'minimax-video-h3', status: 'running', progress: 40, seconds: '5', ts: now - HOUR},
    {id: 'task-stale', prompt: '早就提交了', model: 'minimax-video-h3', status: 'queued', progress: 0, seconds: '5', ts: now - RESULT_TTL_MS - 1},
    {id: 'task-done', prompt: '已完成', model: 'kling-video-v3', status: 'completed', credit: 155.57, seconds: '9', ts: now - RESULT_TTL_MS - 1},
    {id: 'task-failed', prompt: '失败', model: 'minimax-video-h3', status: 'failed', error: '2013: image size', seconds: '4', ts: now - RESULT_TTL_MS - 1},
    {id: 'task-bad-status', prompt: 'x', status: 'not a status!', ts: now},
    {id: 'task-evil', prompt: 'x', status: 'completed', ts: now, error: {message: 'x'}},
    {id: 'task-running', prompt: '重复条目', status: 'running', ts: now},
    {id: 'task-progress', prompt: 'x', status: 'running', progress: 250, credit: -3, seconds: 9, ts: 1_800_000_000, error: 'e'},
  ];
  const jobs = parseJobs(stored, now);
  assert.deepEqual(jobs.map((job) => job.id), ['task-running', 'task-stale', 'task-done', 'task-failed', 'task-evil', 'task-progress']);
  assert.deepEqual(
    jobs.map((job) => job.status),
    ['running', 'expired', 'expired', 'failed', 'completed', 'running'],
    '过期的进行中 / 已完成改标过期；本来失败的保留原因',
  );
  assert.equal(jobs[3].error, '2013: image size');
  assert.equal(jobs[5].progress, 100, '进度封顶');
  assert.equal(jobs[5].credit, null, '负数积分不收');
  assert.equal(jobs[5].seconds, '9');
  assert.equal(jobs[5].ts, 1_800_000_000_000, '秒级时间戳换算成毫秒');
  assert.equal(jobToStored({id: 'no time', status: 'queued'}), null);
  assert.equal(jobToStored({id: 'bad id', status: 'queued', ts: now}), null);
});

test('the remembered optimizer model is read back with its shape checked', () => {
  assert.deepEqual(parseOptimizer({model: 'glm-5.2'}), {model: 'glm-5.2'});
  assert.deepEqual(parseOptimizer({model: '  hy4flash  '}), {model: 'hy4flash'});
  assert.equal(parseOptimizer({model: ''}), null);
  assert.equal(parseOptimizer({model: 42}), null);
  assert.equal(parseOptimizer(['glm-5.2']), null);
  assert.equal(parseOptimizer(null), null);
});

test('studio pages persist history and the optimizer choice through the storage helpers', () => {
  const imagePage = readFileSync(new URL('../../app/(main)/image-studio/page.tsx', import.meta.url), 'utf8');
  const videoPage = readFileSync(new URL('../../app/(main)/video-studio/page.tsx', import.meta.url), 'utf8');
  const promptField = readFileSync(new URL('./PromptField.tsx', import.meta.url), 'utf8');
  const filePicker = readFileSync(new URL('./FilePicker.tsx', import.meta.url), 'utf8');

  assert.match(imagePage, /scopedHistoryKey\(imageHistoryKey\(realm\), isAdmin \? verifiedUsername/);
  assert.match(imagePage, /persistImageShot\(historyKey, shot, MAX_SHOTS\)/);
  assert.match(videoPage, /scopedHistoryKey\(videoHistoryKey\(realm\), isAdmin \? verifiedUsername/);
  assert.match(videoPage, /updateVideoHistory\(\s*historyKey,\s*sessionId,/);
  assert.match(videoPage, /fetchTask: studioApi\.videoTask/);
  assert.doesNotMatch(videoPage, /BASE_PATH\}\/api\/studio\/videos/);
  assert.match(promptField, /optimizerKey\(kind, realm\)/);
  assert.match(promptField, /writeJson\(storageKey, \{model: next\}\)/);
  assert.match(filePicker, /fitPickedImage\(raw, minSide\)/);
  // 视频台的三处选图都按上游的下限处理输入图
  assert.equal((videoPage.match(/minSide=\{MIN_IMAGE_SIDE\}/g) ?? []).length, 3);
  assert.match(imagePage, /studio\.linkExpired/);
  assert.match(videoPage, /studio\.taskExpired/);
});

test('every locale carries the new studio strings with matching placeholders', () => {
  const keys = [
    'imageEnlarged',
    'imageShrunk',
    'imageResizedDetail',
    'linkExpired',
    'taskExpired',
    'videoOpen',
    'videoOpenHint',
    'imageOpenHint',
    'taskExpiry',
    'linkExpiry',
  ];
  const placeholders = (text) => [...text.matchAll(/\{(\w+)\}/g)].map((match) => match[1]).sort();
  const base = JSON.parse(readFileSync(new URL('../../lib/i18n/locales/zh-CN.json', import.meta.url), 'utf8')).studio;
  for (const locale of ['zh-CN', 'en', 'ja', 'ko', 'zh-TW']) {
    const studio = JSON.parse(readFileSync(new URL(`../../lib/i18n/locales/${locale}.json`, import.meta.url), 'utf8')).studio;
    for (const key of keys) {
      assert.equal(typeof studio[key], 'string', `${locale} 缺 studio.${key}`);
      assert.ok(studio[key].trim(), `${locale} 的 studio.${key} 为空`);
      assert.deepEqual(placeholders(studio[key]), placeholders(base[key]), `${locale} 的 studio.${key} 占位符不一致`);
    }
  }
});

test('video result links are taken from the task response and only when they are plain http(s)', () => {
  const link = 'https://bucket-125000.cos.ap-guangzhou.myqcloud.com/video/a_0.mp4?q-signature=abc';
  assert.equal(videoResultUrl({status: 'completed', data: [{url: link}]}), link);
  assert.equal(videoResultUrl({status: 'completed', videos: [{url: link}]}), link);
  assert.equal(videoResultUrl({data: [{url: 'javascript:alert(1)'}, {url: link}]}), link, '跳过不安全的地址');
  assert.equal(videoResultUrl({data: [{url: 'data:video/mp4;base64,AAAA'}]}), '');
  assert.equal(videoResultUrl({data: [{url: ' https://example.com/a.mp4'}]}), '', '带空白的地址不要');
  assert.equal(videoResultUrl({data: []}), '');
  assert.equal(videoResultUrl(null), '');
  assert.equal(videoResultUrl({data: {}, videos: [null, {url: link}]}), link);
  assert.equal(videoResultUrl({data: {}, videos: {}}), '');
  for (const url of ['https://', 'https:///example.test', 'https://user:pw@example.test/v', 'https://host\\path']) {
    assert.equal(isSafeVideoUrl(url), false);
  }
  assert.equal(isSafeVideoUrl('http://example.com/a.mp4'), true);
  assert.equal(isSafeVideoUrl('blob:https://panel/abc'), false);
});

test('the poller hands the result link to the page when a task completes', async () => {
  const timers = fakeTimers();
  const updates = [];
  const done = [];
  const link = 'https://bucket.cos.ap-guangzhou.myqcloud.com/video/a_0.mp4?q-sign=1';
  const poller = createVideoPoller({
    now: () => 0,
    setTimer: timers.setTimer,
    clearTimer: timers.clearTimer,
    fetchTask: async () => ({status: 'completed', data: [{url: link}], usage: {credit: 57.14}}),
    onUpdate: (_id, patch) => updates.push(patch),
    onDone: (job) => done.push(job),
  });
  poller.setJobs([{id: 'a', status: 'queued', ts: 0}]);
  poller.start();
  timers.runNext();
  await flush();
  assert.equal(updates.at(-1).url, link);
  assert.equal(updates.at(-1).status, 'completed');
  assert.equal(done.length, 1);
  assert.equal(done[0].url, link);
  assert.equal(done[0].credit, 57.14);
  assert.equal(updates.at(-1).credit, 57.14);
  poller.stop();
});

test('video download saves the file straight from the result link without the panel', async () => {
  const doc = fakeDocument();
  const urls = fakeUrlApi();
  let request;
  await downloadVideo('https://bucket.cos.ap-guangzhou.myqcloud.com/a.mp4?q-sign=1', 'video-a.mp4', {
    documentImpl: doc.document,
    urlApi: urls.api,
    fetchImpl: async (url, init) => {
      request = {url, init};
      return new Response(new Uint8Array([1, 2, 3, 4]), {status: 200});
    },
  });
  assert.equal(request.url, 'https://bucket.cos.ap-guangzhou.myqcloud.com/a.mp4?q-sign=1');
  assert.equal(request.init.credentials, 'omit', '直链不带面板的登录凭据');
  assert.equal(doc.state.clicks, 1);
  assert.equal(doc.state.anchor.download, 'video-a.mp4');
  assert.deepEqual(urls.state.revoked, ['blob:test-1']);

  for (const url of ['javascript:alert(1)', 'blob:https://panel/abc', 'https://user:pass@example.com/a.mp4']) {
    let fetched = false;
    await assert.rejects(
      downloadVideo(url, 'a.mp4', {
        documentImpl: doc.document,
        urlApi: urls.api,
        fetchImpl: async () => {
          fetched = true;
          return new Response('x');
        },
      }),
      (error) => error instanceof VideoDownloadError && error.code === 'invalid_url',
    );
    assert.equal(fetched, false, url);
  }

  // 目标存储不允许跨页读取：浏览器只给笼统的网络错误，页面据此改为新标签页打开
  await assert.rejects(
    downloadVideo('https://bucket.cos.ap-guangzhou.myqcloud.com/a.mp4', 'a.mp4', {
      documentImpl: doc.document,
      urlApi: urls.api,
      fetchImpl: async () => {
        throw new TypeError('Failed to fetch');
      },
    }),
    (error) => error instanceof VideoDownloadError && error.code === 'network',
  );
  await assert.rejects(
    downloadVideo('https://bucket.cos.ap-guangzhou.myqcloud.com/a.mp4', 'a.mp4', {
      documentImpl: doc.document,
      urlApi: urls.api,
      fetchImpl: async () => new Response('expired', {status: 403}),
    }),
    (error) => error instanceof VideoDownloadError && error.code === 'http_status',
    '直链过期要如实报错，不能当成网络问题',
  );
  await assert.rejects(
    downloadVideo('https://bucket.cos.ap-guangzhou.myqcloud.com/a.mp4', 'a.mp4', {
      documentImpl: doc.document,
      urlApi: urls.api,
      maxBytes: 3,
      fetchImpl: async () => new Response(new Uint8Array([1, 2, 3, 4]), {status: 200}),
    }),
    (error) => error instanceof VideoDownloadError && error.code === 'too_large',
  );
});

test('the video studio plays and downloads straight from the result link, never through the panel', () => {
  const videoPage = readFileSync(new URL('../../app/(main)/video-studio/page.tsx', import.meta.url), 'utf8');
  assert.doesNotMatch(videoPage, /videoContentUrl/, '成品的字节不能再经过面板转发');
  assert.match(videoPage, /src=\{j\.url\}/);
  assert.match(videoPage, /downloadVideo\(job\.url/);
  assert.match(videoPage, /rel="noopener noreferrer"/);
  assert.match(videoPage, /videoResultUrl\(res\)/);
  // 图片下载同样直连；存不了时改为新标签页打开，而不是退回让面板转发
  const imagePage = readFileSync(new URL('../../app/(main)/image-studio/page.tsx', import.meta.url), 'utf8');
  assert.doesNotMatch(imagePage, /window\.open/);
  assert.match(imagePage, /rel="noopener noreferrer"/);
  assert.match(imagePage, /ImageDownloadError && e\.code === 'network'/);
  // 记录里只保存 http(s) 的成品直链
  const job = parseJobs(
    [{id: 'task-1', status: 'completed', ts: Date.now(), url: 'https://bucket.cos.ap-gz.myqcloud.com/v/a.mp4?q=1'}],
    Date.now(),
  );
  assert.equal(job[0].url, 'https://bucket.cos.ap-gz.myqcloud.com/v/a.mp4?q=1');
  const unsafe = parseJobs(
    [{id: 'task-2', status: 'completed', ts: Date.now(), url: 'javascript:alert(1)'}],
    Date.now(),
  );
  assert.equal(unsafe[0].url, '');
});

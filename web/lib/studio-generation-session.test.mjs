import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import * as jsxRuntime from 'react/jsx-runtime';
import ts from 'typescript';
import React from 'react';
import {act} from 'react';
import {createRoot} from 'react-dom/client';
import {JSDOM} from 'jsdom';

import * as historyLimits from '../components/studio/history-limits.ts';
import * as imageModels from '../components/studio/image-models.ts';
import * as uploadLimits from '../components/studio/upload-limits.ts';
import * as sessions from '../components/studio/generation-session.ts';
import * as storage from '../components/studio/studio-storage.ts';

const {
  addGenerationCredit,
  addGenerationShot,
  clearGenerationSessions,
  getGenerationSession,
  isCurrentGenerationSession,
  mergeGenerationShots,
  setGenerationBusy,
  subscribeGenerationSession,
  tryStartGeneration,
  updateVideoHistory,
  useGenerationSession,
} = sessions;
const {
  imageHistoryKey,
  imageResultUrl,
  parseShots,
  persistImageShot,
  readJson,
  RESULT_TTL_MS,
  scopedHistoryKey,
  shotToStored,
  videoHistoryKey,
  writeJson,
} = storage;

test('video submission after navigation stays in its original session, even without storage', () => {
  const cn = scopedHistoryKey(videoHistoryKey('cn'), 'a', '/panel');
  const international = scopedHistoryKey(videoHistoryKey('global'), 'a', '/panel');
  const other = scopedHistoryKey(videoHistoryKey('cn'), 'b', '/panel');
  const {id} = getGenerationSession(cn);
  assert.equal(tryStartGeneration(cn, id), true);
  const completed = {id: 'task-1', status: 'queued'};
  updateVideoHistory(cn, id, () => [completed], () => false);
  assert.deepEqual(getGenerationSession(cn).pendingJobs, [completed]);
  assert.equal(getGenerationSession(international).pendingJobs, undefined);
  assert.equal(getGenerationSession(other).pendingJobs, undefined);
  let stored;
  updateVideoHistory(cn, id, (pending) => pending.map(j => ({...j, progress: 42})),
    jobs => { stored = jobs; return true; });
  assert.equal(stored[0].progress, 42);
  assert.equal(getGenerationSession(cn).pendingJobs, undefined);
  clearGenerationSessions();
  getGenerationSession(cn);
  updateVideoHistory(cn, id, () => assert.fail('stale read'), () => assert.fail('stale write'));
});

test('video credits count only this session’s submissions and replace estimates exactly once', () => {
  const scope = 'video-credit';
  const {id} = getGenerationSession(scope);
  const old = {id: 'restored', credit: 40};
  const report = (credit, submittedId) =>
    updateVideoHistory(scope, id, () => [old, {id: 'task', credit}], () => false, submittedId);
  addGenerationCredit(scope, 0.5);
  report(2, 'task');
  assert.equal(getGenerationSession(scope).creditTotal, 2.5);
  for (const value of [5, 5, null, -1, NaN]) {
    report(value);
    assert.equal(getGenerationSession(scope).creditTotal, 5.5);
  }
  updateVideoHistory(scope, id, () => [{id: 'delayed', credit: null}], () => true, 'delayed');
  assert.equal(getGenerationSession(scope).videoCredits.size, 1);
  updateVideoHistory(scope, id, () => [{id: 'delayed', credit: 3}], () => true);
  assert.equal(getGenerationSession(scope).creditTotal, 8.5);
  clearGenerationSessions();
  report(60);
  assert.equal(getGenerationSession(scope).creditTotal, 0);
});

function shot(overrides = {}) {
  return {
    id: 'shot-1',
    url: 'https://example.test/a.png',
    prompt: 'p',
    model: 'm',
    size: '',
    credit: null,
    ts: 1,
    edit: false,
    ...overrides,
  };
}

test('busy state is restored per realm and notifies subscribers', () => {
  const realm = 'realm-busy';
  const events = [];
  const unsubscribe = subscribeGenerationSession(realm, () => events.push('change'));

  assert.equal(getGenerationSession(realm).busy, false);
  setGenerationBusy(realm, true);
  assert.equal(getGenerationSession(realm).busy, true);
  assert.equal(events.length, 1);

  // Same value must not publish a new snapshot.
  setGenerationBusy(realm, true);
  assert.equal(events.length, 1);

  unsubscribe();
  setGenerationBusy(realm, false);
  assert.equal(events.length, 1);
});

test('realms stay isolated when one generation is in flight', () => {
  setGenerationBusy('realm-a', true);
  assert.equal(getGenerationSession('realm-a').busy, true);
  assert.equal(getGenerationSession('realm-b').busy, false);
});

test('the session survives component remount and keeps the latest shot first', () => {
  const realm = 'realm-remount';
  setGenerationBusy(realm, true);
  addGenerationShot(realm, shot({id: 'first', ts: 1}), 30);
  addGenerationShot(realm, shot({id: 'second', ts: 2}), 30);

  // A fresh component mount reads the same module-level session.
  const remounted = getGenerationSession(realm);
  assert.equal(remounted.busy, true);
  assert.deepEqual(remounted.shots.map((s) => s.id), ['second', 'first']);
});

test('shots are capped to the limit', () => {
  const realm = 'realm-cap';
  for (let i = 0; i < 5; i += 1) {
    addGenerationShot(realm, shot({id: `s${i}`, ts: i}), 3);
  }
  assert.deepEqual(getGenerationSession(realm).shots.map((s) => s.id), ['s4', 's3', 's2']);
});

test('credit totals accumulate and ignore invalid values', () => {
  const realm = 'realm-credit';
  addGenerationCredit(realm, 2);
  addGenerationCredit(realm, 3.5);
  addGenerationCredit(realm, null);
  addGenerationCredit(realm, -1);
  addGenerationCredit(realm, Number.NaN);
  assert.equal(getGenerationSession(realm).creditTotal, 5.5);
});

test('merge dedupes by id, keeps session copies first and applies the limit', () => {
  const session = [
    shot({id: 'shared', url: 'data:image/png;base64,AAA'}),
    shot({id: 'inline', url: 'data:image/png;base64,BBB'}),
  ];
  const persisted = [
    shot({id: 'shared', url: 'https://old.example.test/shared.png'}),
    shot({id: 'http', url: 'https://example.test/h.png'}),
  ];
  const merged = mergeGenerationShots(session, persisted, 30);
  assert.deepEqual(merged.map((s) => s.id), ['shared', 'inline', 'http']);
  // The in-session (possibly inline) copy wins over the stored one.
  assert.equal(merged[0].url, 'data:image/png;base64,AAA');
  assert.deepEqual(mergeGenerationShots(session, persisted, 2).map((s) => s.id), ['shared', 'inline']);
});

test('inline data URLs stay out of localStorage while http URLs persist', () => {
  const inline = shot({id: 'inline-1', url: 'data:image/png;base64,AAAA'});
  const http = shot({id: 'http-1', url: 'https://example.test/a.png'});
  assert.equal(shotToStored(inline), null);
  const stored = shotToStored(http);
  assert.ok(stored);
  assert.equal(stored.url, http.url);
  assert.equal(stored.id, http.id);
});

test('a late result stays in the initiating account, site and realm after navigation', async () => {
  await withDom(async () => {
    const key = scopedHistoryKey(imageHistoryKey('cn'), 'alice', '/panel');
    const unrelated = [
      imageHistoryKey('cn'), // legacy data has no proven owner
      scopedHistoryKey(imageHistoryKey('cn'), 'bob', '/panel'),
      scopedHistoryKey(imageHistoryKey('cn'), 'alice', '/other-panel'),
      scopedHistoryKey(imageHistoryKey('global'), 'alice', '/panel'),
      scopedHistoryKey(videoHistoryKey('cn'), 'alice', '/panel'),
    ];
    for (const other of unrelated) writeJson(other, [{id: 'other'}]);
    const now = Date.now();
    const late = shot({id: 'late', ts: now});
    assert.equal(scopedHistoryKey(imageHistoryKey('cn'), ''), '');
    assert.equal(persistImageShot('', late, 30), false);
    assert.equal(persistImageShot(key, shot({id: 'older', ts: now - 1000}), 30), true);
    assert.equal(persistImageShot(key, late, 30), true);
    assert.equal(persistImageShot(key, late, 30), true);
    assert.equal(persistImageShot(key, shot({url: 'data:image/png;base64,AQ=='}), 30), false);
    assert.deepEqual(parseShots(readJson(key)).map((s) => s.id), ['late', 'older']);
    assert.equal(parseShots(readJson(key), now + RESULT_TTL_MS)[0].expired, true);
    const inline = shot({id: 'inline', url: 'data:image/png;base64,AQ==', ts: now - 500});
    const merged = mergeGenerationShots([inline], parseShots(readJson(key)), 3);
    assert.deepEqual(merged.map((s) => s.id), ['late', 'inline', 'older']);
    for (const other of unrelated) assert.deepEqual(readJson(other), [{id: 'other'}]);
    assert.equal(persistImageShot(key, late, 1), true);
    assert.deepEqual(parseShots(readJson(key)).map((s) => s.id), ['late']);
    assert.equal(persistImageShot(key, late, 30, null), false);
  });
});

test('a lock is synchronous and a new login invalidates unfinished work, even for the same admin', () => {
  const key = scopedHistoryKey(imageHistoryKey('cn'), 'alice');
  const old = getGenerationSession(key);
  assert.equal(tryStartGeneration(key, old.id), true);
  assert.equal(tryStartGeneration(key, old.id), false);
  addGenerationShot(key, shot(), 30);
  addGenerationCredit(key, 2);
  assert.equal(isCurrentGenerationSession(key, old.id), true);
  clearGenerationSessions();
  const current = getGenerationSession(key);
  assert.equal(isCurrentGenerationSession(key, old.id), false);
  assert.deepEqual(current.shots, []);
  assert.equal(current.creditTotal, 0);
  assert.equal(current.busy, false);
  assert.equal(tryStartGeneration(key, old.id), false);
  assert.equal(tryStartGeneration(key, current.id), true);
});

test('untrusted image response URLs are checked before preview and save', () => {
  assert.equal(imageResultUrl({url: 'https://cdn.example.test/a.png'}), 'https://cdn.example.test/a.png');
  assert.equal(imageResultUrl({b64_json: 'AQ=='}), 'data:image/png;base64,AQ==');
  assert.equal(imageResultUrl({url: 'data:image/webp;base64,AQ=='}), 'data:image/webp;base64,AQ==');
  for (const url of ['data:text/html;base64,AQ==', 'data:image/svg+xml;base64,AQ==',
    'https://user:password@example.test/a.png', 'blob:https://example.test/123', 'https://', 'file:///a.png']) {
    assert.equal(imageResultUrl({url}), '');
    assert.equal(shotToStored(shot({url})), null);
  }
});

function withDom(run) {
  const dom = new JSDOM('<div id="root"></div>', {url: 'http://example.test'});
  const previous = new Map();
  for (const [key, value] of Object.entries({
    window: dom.window,
    document: dom.window.document,
    IS_REACT_ACT_ENVIRONMENT: true,
  })) {
    previous.set(key, Object.getOwnPropertyDescriptor(globalThis, key));
    Object.defineProperty(globalThis, key, {value, configurable: true, writable: true});
  }
  return run(dom).finally(() => {
    for (const [key, descriptor] of previous) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else delete globalThis[key];
    }
    dom.window.close();
  });
}

function StudioView({realm}) {
  const session = useGenerationSession(realm);
  return React.createElement(
    'div',
    null,
    React.createElement('span', {'data-busy': String(session.busy)}, session.busy ? 'generating' : 'idle'),
    ...session.shots.map((s) => React.createElement('img', {key: s.id, alt: s.url})),
  );
}

test('remount restores an in-flight state and a result completed while unmounted', async () => {
  const realm = 'realm-react';
  await withDom(async () => {
    const root = createRoot(document.getElementById('root'));
    await act(async () => root.render(React.createElement(StudioView, {realm})));
    assert.equal(document.querySelector('[data-busy]').textContent, 'idle');
    assert.equal(document.querySelectorAll('img').length, 0);

    // Navigating away unmounts the page while the synchronous request is still running.
    await act(async () => root.unmount());
    setGenerationBusy(realm, true);

    // The request finishes while the page is gone: the module store keeps the result.
    addGenerationShot(
      realm,
      {
        id: 'away-1',
        url: 'data:image/png;base64,QUJD',
        prompt: 'p',
        model: 'm',
        size: '',
        credit: 1,
        ts: 1,
        edit: false,
      },
      30,
    );
    addGenerationCredit(realm, 1);
    setGenerationBusy(realm, false);

    // Coming back mounts a fresh view reading the same session.
    const remounted = createRoot(document.getElementById('root'));
    await act(async () => remounted.render(React.createElement(StudioView, {realm})));
    assert.equal(document.querySelector('[data-busy]').textContent, 'idle');
    const images = document.querySelectorAll('img');
    assert.equal(images.length, 1);
    assert.equal(images[0].getAttribute('alt'), 'data:image/png;base64,QUJD');
    assert.equal(getGenerationSession(realm).creditTotal, 1);
    await act(async () => remounted.unmount());

    // Still in flight across navigation: the spinner state is restored too.
    setGenerationBusy(realm, true);
    const inFlight = createRoot(document.getElementById('root'));
    await act(async () => inFlight.render(React.createElement(StudioView, {realm})));
    assert.equal(document.querySelector('[data-busy]').textContent, 'generating');
    await act(async () => inFlight.unmount());
  });
});

// 真正执行页面的生成回调。只替换界面控件与网络边界；版本选择、异步完成时机、
// 会话和 localStorage 都走生产代码。只用一个模拟 store 无法发现卸载后漏写或串版。
function imagePageFixture() {
  const state = {realm: 'cn', user: 'alice', pending: [], notices: [], catalogFailed: false};
  const catalog = {models: [{id: 'image-model', generation_kind: 'image'}]};
  const component = () => null;
  const decorations = new Proxy({}, {get: () => component});
  const imports = {
    react: React,
    'react/jsx-runtime': jsxRuntime,
    'lucide-react': decorations,
    '@/components/studio/generation-session': sessions,
    '@/components/studio/studio-storage': storage,
    '@/components/studio/history-limits': historyLimits,
    '@/components/studio/image-models': imageModels,
    '@/components/studio/upload-limits': uploadLimits,
    '@/components/studio/PromptField': {
      PromptField: ({onChange, disabled}) =>
        React.createElement('button', {disabled, onClick: () => onChange('some image')}, 'fill'),
    },
    '@/components/ui/button': {
      Button: ({children, onClick, disabled}) => React.createElement('button', {onClick, disabled}, children),
    },
    '@/lib/api': {
      studioApi: {generateImage: (body) => new Promise((resolve, reject) => state.pending.push({body, resolve, reject}))},
      errText: String,
    },
    '@/lib/use-async-data': {
      useAsyncAll: () => ({values: state.catalogFailed ? {} : {catalog}, isInitialFailed: state.catalogFailed}),
    },
    '@/lib/auth-context': {useAuth: () => ({isAdmin: true, verifiedUsername: state.user})},
    '@/lib/base-path': {BASE_PATH: '/panel'},
    '@/lib/realm-context': {useRealm: () => ({realm: state.realm})},
    '@/lib/i18n/provider': {useT: () => (key) => key},
    '@/lib/format': {fmtCredit: String},
    '@/lib/utils': {cn: String},
    '@/lib/toast': {notify: {info() {}, dismiss() {}, ok: (s) => state.notices.push(s), err: (s) => state.notices.push(s)}},
  };
  const source = readFileSync(new URL('../app/(main)/image-studio/page.tsx', import.meta.url), 'utf8');
  const compiled = ts.transpileModule(source, {
    fileName: 'page.tsx',
    compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
  }).outputText;
  const page = {};
  new Function('require', 'exports', compiled)((id) => {
    if (id in imports) return imports[id];
    if (id.startsWith('@/components/')) return decorations;
    throw new Error('unexpected module ' + id);
  }, page);
  const root = createRoot(document.getElementById('root'));
  const show = (visible = true) => act(async () => root.render(visible ? React.createElement(page.default) : null));
  const click = (name) => act(async () => {
    const button = [...document.querySelectorAll('button')].find((node) => node.textContent === name);
    assert.ok(button && !button.disabled, 'expected enabled button ' + name);
    button.click();
  });
  const submit = async () => {
    await click('fill');
    await click('studio.generateRun');
    return state.pending.shift();
  };
  return {state, show, submit, dispose: () => act(async () => root.unmount())};
}

test('image page routes late completions correctly across navigation, logout and a fresh login', async () => {
  clearGenerationSessions();
  await withDom(async () => {
    const {state, show, submit, dispose} = imagePageFixture();
    const key = scopedHistoryKey(imageHistoryKey('cn'), 'alice', '/panel');
    const other = scopedHistoryKey(imageHistoryKey('global'), 'alice', '/panel');
    const url = 'https://example.test/first.png';
    const images = () => [...document.querySelectorAll('figure img')].map((img) => img.src);
    const busy = () => !!document.querySelector('[role="status"]');
    try {
      await show();
      const first = await submit();
      assert.equal(first.body.realm, 'cn');
      assert.ok(busy());
      await show(false);
      await show();
      assert.ok(busy(), 'still generating after remount');
      state.realm = 'global';
      await show();
      assert.equal(busy(), false);
      await act(async () => first.resolve({data: [{url}], usage: {credit: 2}}));
      assert.deepEqual(images(), []);
      assert.equal(readJson(other), null);
      assert.equal(readJson(key)[0].url, url);
      state.realm = 'cn';
      await show();
      assert.deepEqual(images(), [url]);
      const second = await submit();
      await show(false);
      await act(async () => second.resolve({data: [{b64_json: 'AQ=='}], usage: {credit: 1}}));
      state.catalogFailed = true;
      await show();
      assert.deepEqual(images(), ['data:image/png;base64,AQ==', url]);
      assert.equal(readJson(key).length, 1);
      assert.equal(getGenerationSession(key).creditTotal, 3);
      state.catalogFailed = false;
      await show();
      const pending = await submit();
      await show(false);
      clearGenerationSessions();
      state.user = 'bob';
      await show();
      assert.deepEqual(images(), []);
      state.user = 'alice';
      await show();
      assert.deepEqual(images(), [url], 'only the saved link should survive logout');
      const next = await submit();
      await act(async () => pending.resolve({data: [{url: 'https://example.test/stale.png'}]}));
      assert.ok(busy(), 'old completion must not unlock a newer request');
      assert.equal(readJson(key).length, 1);
      assert.deepEqual(state.notices, ['studio.imageDone', 'studio.imageDone']);
      await act(async () => next.reject(new Error('offline')));
      assert.equal(busy(), false);
      assert.equal(state.notices.at(-1), 'studio.imageFailed');

      // Another tab clears the linked history while this one has the preview open.
      await act(async () => document.querySelector('figure img').click());
      assert.equal(document.querySelectorAll('img').length, 2);
      window.localStorage.removeItem(key);
      await act(async () => {
        window.dispatchEvent(new window.StorageEvent('storage', {key}));
      });
      assert.equal(document.querySelectorAll('img').length, 0);

      // A blocked localStorage must not discard a paid result.
      const fallback = await submit();
      window.Storage.prototype.setItem = () => {throw new Error('quota');};
      await act(async () => fallback.resolve({data: [{url}]}));
      await show(false);
      await show();
      assert.deepEqual(images(), [url]);
      assert.equal(readJson(key), null);
    } finally {
      await dispose();
      clearGenerationSessions();
    }
  });
});

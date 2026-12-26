import assert from 'node:assert/strict';
import {test} from 'node:test';
import React from 'react';
import {act} from 'react';
import {createRoot} from 'react-dom/client';
import {JSDOM} from 'jsdom';

import {
  addGenerationCredit,
  addGenerationShot,
  getGenerationSession,
  mergeGenerationShots,
  setGenerationBusy,
  subscribeGenerationSession,
  useGenerationSession,
} from '../components/studio/generation-session.ts';
import {shotToStored} from '../components/studio/studio-storage.ts';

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

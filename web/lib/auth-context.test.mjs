import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import React, {act} from 'react';
import * as runtime from 'react/jsx-runtime';
import {createRoot} from 'react-dom/client';
import {JSDOM} from 'jsdom';
import ts from 'typescript';

test('a delayed identity check cannot replace a new login, and failed logout can be retried', async () => {
  const dom = new JSDOM('<div id="root"></div>', {url: 'https://panel.example/console/login'});
  const previous = new Map();
  for (const [key, value] of Object.entries({
    window: dom.window, document: dom.window.document, IS_REACT_ACT_ENVIRONMENT: true,
  })) {
    previous.set(key, Object.getOwnPropertyDescriptor(globalThis, key));
    Object.defineProperty(globalThis, key, {value, configurable: true, writable: true});
  }
  const root = createRoot(document.getElementById('root'));
  try {
    const pending = [];
    const key = 'wb-me:/console';
    const old = {username: 'old', role: 'admin'};
    const next = {username: 'next', role: 'viewer'};
    window.sessionStorage.setItem(key, JSON.stringify(old));
    let logoutCalls = 0;
    const authApi = {
      me: signal => new Promise((resolve, reject) => pending.push({signal, resolve, reject})),
      login: async () => next,
      logout: async () => {
        if (++logoutCalls === 1) throw new Error('offline');
      },
    };
    const modules = {
      react: React, 'react/jsx-runtime': runtime,
      '@/lib/api': {authApi, ME_CACHE_KEY: key},
      '@/lib/base-path': {BASE_PATH: '/console'},
      '@/components/studio/generation-session': {clearGenerationSessions() {}},
    };
    const out = {};
    const code = ts.transpileModule(readFileSync(new URL('./auth-context.tsx', import.meta.url), 'utf8'), {
      fileName: 'auth-context.tsx',
      compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
    }).outputText;
    new Function('require', 'exports', code)(id => modules[id], out);
    let auth;
    function User() { auth = out.useAuth(); return null; }
    await act(async () => root.render(React.createElement(out.AuthProvider, null, React.createElement(User))));
    assert.equal(auth.verifiedUsername, '', 'cache is not proof of identity');
    await act(() => auth.login('next', 'test'));
    assert.equal(pending[0].signal.aborted, true);
    await act(async () => pending[0].resolve(old));
    assert.equal(auth.verifiedUsername, 'next');
    assert.equal(auth.isAdmin, false);
    assert.deepEqual(JSON.parse(window.sessionStorage.getItem(key)), next);

    await act(async () => { await assert.rejects(auth.logout(), /offline/); });
    assert.equal(auth.verifiedUsername, 'next');
    assert.equal(auth.verifyingIdentity, false);
    const changed = (name) => window.dispatchEvent(new window.StorageEvent('storage', {
      key: name + ':changed', newValue: '1',
    }));
    await act(async () => { changed('wb-me:/another-panel'); });
    assert.equal(pending.length, 1);
    await act(async () => { changed(key); });
    assert.equal(auth.verifiedUsername, '', 'discard the old tab identity before rechecking');
    assert.equal(auth.me, null);
    assert.equal(auth.loading, true);
    await act(async () => { pending[1].resolve(old); });
    assert.equal(auth.verifiedUsername, 'old');
    await act(async () => {
      window.dispatchEvent(new window.PageTransitionEvent('pageshow', {persisted: true}));
    });
    assert.equal(auth.me, null, 'BFCache may contain data from an earlier login');
    await act(async () => { pending[2].resolve(next); });
    assert.equal(auth.verifiedUsername, 'next');
    await act(() => auth.logout());
    assert.equal(auth.me, null);
    assert.equal(window.sessionStorage.getItem(key), null);
    assert.equal(logoutCalls, 2);
    await act(() => auth.logout(true));
    assert.equal(logoutCalls, 2, 'no second request after revoke');
  } finally {
    await act(async () => root.unmount());
    dom.window.close();
    for (const [key, descriptor] of previous) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else delete globalThis[key];
    }
  }
});

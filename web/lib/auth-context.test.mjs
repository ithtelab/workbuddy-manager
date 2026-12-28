import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import React, {act} from 'react';
import * as runtime from 'react/jsx-runtime';
import {createRoot} from 'react-dom/client';
import {JSDOM} from 'jsdom';
import ts from 'typescript';

test('only a verified session can show private pages, and inconclusive checks do not log users out', async () => {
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
    // A second instance in the same document receives messages from the first one too.
    const channels = new Set();
    window.BroadcastChannel = class {
      constructor(name) { this.name = name; channels.add(this); }
      postMessage(data) {
        for (const channel of channels) {
          if (channel !== this && channel.name === this.name) channel.onmessage?.({data});
        }
      }
      close() { channels.delete(this); }
    };
    const peer = new window.BroadcastChannel(key + ':changed');
    const received = [];
    peer.onmessage = ({data}) => received.push(data);
    const old = {username: 'old', role: 'admin'};
    const next = {username: 'next', role: 'viewer'};
    window.sessionStorage.setItem(key, JSON.stringify(old));
    let logoutCalls = 0;
    let revokeCalls = 0;
    let changes = 0;
    const authApi = {
      me: signal => new Promise((resolve, reject) => pending.push({signal, resolve, reject})),
      sessionChanged: () => { changes++; },
      login: async () => next,
      revokeSessions: async () => {
        revokeCalls++;
        return {ok: true, relogin_required: true};
      },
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
    assert.equal(auth.me, null, 'no private pages or previous role until the server confirms');
    assert.equal(auth.isAdmin, false);
    assert.equal(auth.anonymous, false);
    await act(() => auth.login('next', 'test'));
    assert.equal(pending[0].signal.aborted, true);
    assert.equal(pending.length, 1, 'no extra /me on the tab that just logged in');
    assert.deepEqual(received, ['changed'], 'other tabs get a signal without account data');
    await act(async () => pending[0].resolve(old));
    assert.equal(auth.verifiedUsername, 'next');
    assert.equal(auth.isAdmin, false);
    assert.deepEqual(JSON.parse(window.sessionStorage.getItem(key)), next);

    async function recheck(value, failed = false) {
      await act(async () => {
        const check = auth.refresh();
        if (failed) pending.at(-1).reject(value);
        else pending.at(-1).resolve(value);
        await check;
      });
      assert.equal(auth.verifyingIdentity, false);
    }

    await act(async () => { await assert.rejects(auth.logout(), /offline/); });
    assert.equal(auth.verifiedUsername, 'next');
    assert.equal(auth.verifyingIdentity, false);
    const changed = (name) => window.dispatchEvent(new window.StorageEvent('storage', {
      key: name + ':changed', newValue: '1',
    }));
    await act(async () => { changed('wb-me:/another-panel'); });
    assert.equal(pending.length, 1);
    await act(async () => { peer.postMessage('changed'); });
    assert.equal(auth.verifiedUsername, '', 'discard the old tab identity before rechecking');
    assert.equal(auth.me, null);
    assert.equal(auth.anonymous, false);
    assert.equal(auth.verifyingIdentity, true);
    assert.equal(changes, 1);
    await act(async () => { pending[1].resolve(old); });
    assert.equal(auth.verifiedUsername, 'old');
    await act(async () => {
      window.dispatchEvent(new window.PageTransitionEvent('pageshow', {persisted: true}));
    });
    assert.equal(auth.me, null, 'BFCache may contain data from an earlier login');
    await act(async () => { pending[2].reject({response: {status: 503}}); });
    assert.equal(auth.anonymous, false, 'a gateway failure after restoring a tab is inconclusive');
    assert.equal(auth.verifyingIdentity, false);
    assert.equal(auth.me, null);
    const malformed = [null, undefined, '', '<html>login</html>', {role: 'admin'},
      {...old, username: '  '}, {...old, role: 'alien'}, {...old, ok: false}, {...old, error: 'gateway'}];
    for (const value of malformed) {
      await recheck(value);
      assert.equal(auth.me, null);
      assert.equal(auth.anonymous, false, 'a malformed response cannot redirect to login');
    }
    for (const status of [403, 429, 502, 503]) {
      await recheck({response: {status}}, true);
      assert.equal(auth.me, null);
      assert.equal(auth.anonymous, false);
    }
    await recheck(next);
    assert.equal(auth.verifiedUsername, 'next');
    await act(async () => { changed(key); });
    assert.equal(auth.me, null, 'storage fallback also invalidates the previous account');
    await act(async () => pending.at(-1).resolve(next));
    assert.equal(auth.verifiedUsername, 'next');
    for (const value of malformed) {
      await recheck(value);
      assert.deepEqual(auth.me, next, 'keep the last verified user on transient recheck failures');
    }
    await recheck(new Error('offline'), true);
    assert.deepEqual(auth.me, next);
    await recheck({response: {status: 401}}, true);
    assert.equal(auth.anonymous, true);
    assert.equal(auth.me, null);
    assert.equal(window.sessionStorage.getItem(key), null);
    const originalLogin = authApi.login;
    authApi.login = async () => old;
    await act(async () => { await assert.rejects(auth.login('next', 'test')); });
    assert.equal(auth.me, null, 'reject a successful login for an unexpected identity');
    authApi.login = originalLogin;
    await act(() => auth.login('next', 'test'));
    assert.equal(auth.anonymous, false);
    assert.equal(auth.verifiedUsername, 'next');
    for (const method of ['login', 'logout']) {
      let complete;
      let stale;
      const original = authApi[method];
      authApi[method] = () => new Promise(resolve => { complete = resolve; });
      await act(async () => { stale = method === 'login' ? auth.login('old', 'test') : auth.logout(); });
      await act(async () => { peer.postMessage('changed'); });
      await act(async () => pending.at(-1).resolve(next));
      assert.equal(auth.verifiedUsername, 'next');
      const before = pending.length;
      await act(async () => { complete(method === 'login' ? old : {ok: true}); await stale; });
      assert.equal(auth.me, null, 'a late change must not restore the previous role');
      assert.equal(auth.anonymous, false, 'a late logout must not redirect the active user');
      assert.equal(auth.verifyingIdentity, true);
      assert.equal(pending.length, before + 1, 'recheck the cookie once after overlapping changes');
      await act(async () => pending.at(-1).resolve(next));
      assert.equal(auth.verifiedUsername, 'next');
      assert.equal(auth.isAdmin, false);
      authApi[method] = original;
    }
    await act(() => auth.logout());
    assert.equal(auth.me, null);
    assert.equal(window.sessionStorage.getItem(key), null);
    assert.equal(logoutCalls, 2);
    await act(() => auth.login('next', 'test'));
    await act(async () => {
      await assert.rejects(auth.logout(async () => { throw new Error('unconfirmed'); }), /unconfirmed/);
    });
    assert.equal(auth.verifiedUsername, 'next', 'failed revocation keeps the current user');
    assert.equal(auth.verifyingIdentity, false);
    await act(() => auth.logout(() => authApi.revokeSessions()));
    assert.equal(auth.anonymous, true);
    assert.equal(revokeCalls, 1);
    assert.equal(logoutCalls, 2, 'no second request after revoke');
    peer.close();
  } finally {
    await act(async () => root.unmount());
    dom.window.close();
    for (const [key, descriptor] of previous) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else delete globalThis[key];
    }
  }
});

import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import axios, {AxiosError, AxiosHeaders} from 'axios';
import ts from 'typescript';

// 使用真正的 Axios 拦截器。请求全部在本地适配器里结算，不连接面板或上游。
const code = ts.transpileModule(readFileSync(new URL('./api.ts', import.meta.url), 'utf8'), {
  compilerOptions: {module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, esModuleInterop: true},
}).outputText;

function setup(path = '/panel/accounts') {
  const cache = new Map([['wb-me:/panel', 'cached-user']]);
  const location = {pathname: path, href: path};
  const sessionStorage = {getItem: key => cache.get(key), removeItem: key => cache.delete(key)};
  const modules = {axios, './base-path': {BASE_PATH: '/panel'}, './i18n': {t: key => key, tp: msg => msg}};
  const api = {};
  new Function('require', 'exports', 'window', code)(name => modules[name], api, {location, sessionStorage});
  const calls = [];
  api.http.defaults.adapter = config => new Promise((resolve, reject) => {
    calls.push({
      url: config.url,
      ok: (data = {ok: true}) => resolve({status: 200, data, headers: {}, config}),
      fail(status, data, headers = {}) {
        const response = {status, data, headers: new AxiosHeaders(headers), config};
        reject(new AxiosError('failed', 'ERR_BAD_REQUEST', config, null, response));
      },
    });
  });
  return {api, calls, cache, location};
}

const marker = {'X-WorkBuddy-Session': 'invalid'};

test('a gateway returning HTTP 200 cannot confirm login or revocation', async () => {
  const {api, calls, cache, location} = setup();
  for (const body of ['<html>login</html>', null, {ok: false}, {username: 'user', role: 'viewer'}]) {
    const login = api.authApi.login('user', 'test');
    calls.at(-1).ok(body);
    await assert.rejects(login, /login.verifyFailed/);
  }
  for (const body of [null, '<html>login</html>', {ok: false}, {ok: true}, {ok: true, relogin_required: false}]) {
    const revoke = api.authApi.revokeSessions();
    calls.at(-1).ok(body);
    await assert.rejects(revoke, /login.unconfirmedRevoke/);
  }
  assert.equal(cache.size, 1);
  assert.equal(location.href, location.pathname);
  const valid = api.authApi.revokeSessions();
  calls.at(-1).ok({ok: true, relogin_required: true});
  await valid;
});

test('upstream and login errors leave the panel session intact and trigger no extra requests', async () => {
  const {api, calls, cache, location} = setup();
  for (const [url, status, data, headers] of [
    ['/api/studio/optimize', 401, {detail: '未登录'}],
    ['/api/login', 401, {detail: '用户名或密码错误'}],
    ['/api/accounts', 403, {detail: '权限不足'}, marker],
    ['/api/accounts', 401, {}, {'X-WorkBuddy-Session': 'other'}],
  ]) {
    const request = api.http.get(url);
    calls.at(-1).fail(status, data, headers);
    await assert.rejects(request, e => e.response?.status === status);
    assert.equal(cache.size, 1);
    assert.equal(location.href, location.pathname);
  }
  assert.equal(calls.length, 4);
});

test('a gateway challenge must not look like confirmed panel expiry to AuthProvider', async () => {
  const {api, calls, cache, location} = setup();
  for (const body of ['<html>gateway</html>', {detail: 'gateway challenge'}]) {
    const request = api.authApi.me();
    calls.at(-1).fail(401, body);
    await assert.rejects(request, e => !e.response && e.cause?.response?.status === 401);
    assert.equal(cache.size, 1);
    assert.equal(location.href, location.pathname);
  }
  const legacy = api.authApi.me();
  calls.at(-1).fail(401, {detail: '登录状态已失效，请重新登录'});
  await assert.rejects(legacy, e => e.response?.status === 401);
  assert.equal(location.href, '/panel/login?expired=1');
});

test('panel session expiry and legacy me responses redirect once, respecting public pages and base path', async () => {
  for (const path of ['/panel/accounts', '/panel/claim', '/panel/login', '/panel/']) {
    for (const [url, headers] of [['/api/me', {}], ['/api/accounts', marker]]) {
      const {api, calls, cache, location} = setup(path);
      const first = api.http.get(url);
      const second = api.http.get(url);
      calls[0].fail(401, {detail: '未登录'}, headers);
      await assert.rejects(first);
      calls[1].fail(401, {detail: '未登录'}, headers);
      await assert.rejects(second);
      assert.equal(cache.size, 0);
      assert.equal(location.href, path === '/panel/accounts' ? '/panel/login?expired=1' : path);
    }
  }
});

test('an expired response from an earlier login cannot clear a freshly confirmed session', async () => {
  for (const url of ['/api/login', '/api/me']) {
    const {api, calls, cache, location} = setup();
    const old = api.http.get('/api/accounts');
    const renewed = api.http.post(url);
    calls[1].ok();
    await renewed;
    calls[0].fail(401, {}, marker);
    await assert.rejects(old);
    assert.equal(cache.size, 1);
    assert.equal(location.href, location.pathname);
    const current = api.http.get('/api/accounts');
    calls[2].fail(401, {}, marker);
    await assert.rejects(current);
    assert.equal(cache.size, 0);
    assert.equal(location.href, '/panel/login?expired=1');
  }
});

test('tab changes invalidate old 401s before the next check, and a gateway page cannot confirm logout', async () => {
  const {api, calls, cache, location} = setup();
  const stale = api.http.get('/api/accounts');
  api.authApi.sessionChanged();
  calls[0].fail(401, {}, marker);
  await assert.rejects(stale);
  assert.equal(location.href, location.pathname);
  assert.equal(cache.size, 1);
  const logout = api.authApi.logout();
  calls[1].ok('<html>gateway challenge</html>');
  await assert.rejects(logout, /login.unconfirmedLogout/);
  assert.equal(location.href, location.pathname);
  assert.equal(cache.size, 1);
});

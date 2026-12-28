import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import axios from 'axios';
import ts from 'typescript';

// 检查 Axios 完成序列化后实际发送的 JSON。只用本地适配器，不访问面板、客户端或上游。
const code = ts.transpileModule(readFileSync(new URL('./api.ts', import.meta.url), 'utf8'), {
  compilerOptions: {module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, esModuleInterop: true},
}).outputText;
const modules = {axios, './base-path': {BASE_PATH: '/console'}, './i18n': {t: k => k, tp: s => s}};
const api = {};
new Function('require', 'exports', code)(id => modules[id], api);
api.http.defaults.adapter = async config => ({
  status: 200, headers: {}, config,
  data: {method: config.method, url: api.http.getUri(config), body: JSON.parse(config.data)},
});

const token = 'synthetic-key-for-wire-test';
const baseUrl = 'https://example.invalid/console';
const input = {token, baseUrl, providerName: 'Local', models: ['cn:test'], defaultModel: 'cn:test'};
const body = {token, base_url: baseUrl, provider_name: 'Local', models: ['cn:test'], default_model: 'cn:test'};

test('native export sends the edition and base path only in the JSON body', async () => {
  for (const client of ['opencode', 'claude-code']) {
    assert.deepEqual(await api.keyApi.exportConfig({client, token, baseUrl, realm: 'global'}), {
      method: 'post', url: '/console/api/keys/export', body: {client, token, base_url: baseUrl, realm: 'global'},
    });
  }
});

test('legacy export and import match the API field names including explicit false', async () => {
  const target = {client: 'ccswitch', app: 'codex'};
  assert.deepEqual(await api.keyApi.exportConfig({...input, ...target}), {
    method: 'post', url: '/console/api/keys/export', body: {...body, ...target},
  });
  for (const value of [true, false]) {
    assert.deepEqual(await api.keyApi.importLocal({
      ...input, ...target, setCurrent: value, closeRunning: !value, mode: 'auto',
    }), {
      method: 'post', url: '/console/api/keys/import-local',
      body: {...body, ...target, set_current: value, close_running: !value, mode: 'auto'},
    });
  }
});

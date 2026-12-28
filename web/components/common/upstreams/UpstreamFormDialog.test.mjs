import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {JSDOM} from 'jsdom';
import React, {act, createElement as h} from 'react';
import * as runtime from 'react/jsx-runtime';
import ts from 'typescript';

const source = new URL('./UpstreamFormDialog.tsx', import.meta.url);
const build = new Function('require', 'exports', ts.transpileModule(readFileSync(source, 'utf8'), {
  fileName: 'UpstreamFormDialog.tsx',
  compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
}).outputText);
const main = {is_default: true, base_url: 'http://127.0.0.1:7863/v1', auth_dir: '/data/auths'};
const local = {...main, id: 3, name: 'Trial', is_default: false, auth_dir: '/data/trial', enabled: true,
  local_group_pool: true, local_single_account: true, api_key_masked: 'masked'};

async function mount(t) {
  const dom = new JSDOM('<div id="root"></div>', {pretendToBeVisual: true});
  const globals = {window: dom.window, document: dom.window.document, IS_REACT_ACT_ENVIRONMENT: true};
  const previous = Object.getOwnPropertyDescriptors(globalThis);
  for (const [key, value] of Object.entries(globals)) Object.defineProperty(globalThis, key, {value, configurable: true});
  const {createRoot} = await import('react-dom/client');
  const root = createRoot(document.getElementById('root'));
  t.after(async () => {
    await act(async () => root.unmount());
    dom.window.close();
    for (const key of Object.keys(globals)) {
      if (previous[key]) Object.defineProperty(globalThis, key, previous[key]);
      else delete globalThis[key];
    }
  });

  const writes = [], notices = [], saved = [];
  const write = async (id, payload) => {
    writes.push({id, payload});
    return {...payload, id, ...api.readback};
  };
  const box = ({children}) => children;
  const modules = {
    react: React, 'react/jsx-runtime': runtime,
    '@/lib/i18n/provider': {useT: () => k => k},
    '@/lib/api': {upstreamsApi: {update: write, create: payload => write(null, payload)}, errText: e => e.message},
    '@/lib/toast': {notify: Object.fromEntries(['ok', 'warn', 'err'].map(k => [k, msg => notices.push([k, msg])]))},
    '@/components/animate-ui/radix/dialog': new Proxy({}, {get: () => box}),
    '@/components/ui/button': {Button: 'button'}, '@/components/ui/input': {Input: 'input'},
    '@/components/ui/label': {Label: 'label'}, '@/components/ui/textarea': {Textarea: 'textarea'},
    '@/components/ui/switch': {Switch: ({checked, onCheckedChange, ...props}) => h('button', {
      ...props, role: 'switch', 'aria-checked': checked, onClick: () => onCheckedChange(!checked),
    })},
  };
  const exports = {};
  build(key => modules[key], exports);
  const api = {
    writes, notices, saved,
    render: (editing = null, simple = false, defaultUpstream = main) => act(async () => {
      root.render(h(exports.UpstreamFormDialog, {
        open: true, onOpenChange: () => {}, onSaved: item => saved.push(item), editing, simple, defaultUpstream,
      }));
    }),
    single: () => document.querySelector('[id$="-single"]'),
    input: (name, value) => act(async () => {
      const input = document.querySelector('input[id$="-' + name + '"]');
      const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
      setter.call(input, value);
      input.dispatchEvent(new window.Event('input', {bubbles: true}));
    }),
    submit: async () => {
      await act(async () => [...document.querySelectorAll('button')].find(el => el.textContent === 'common.save').click());
      return writes.at(-1);
    },
  };
  return api;
}

test('local expiry preference survives single-account mode and cannot leak into a remote group', async t => {
  const api = await mount(t);
  await api.render({...local, local_expiring_first: true});
  const toggle = () => document.querySelector('[id$="-expiring"]');
  const hint = () => document.getElementById(toggle().getAttribute('aria-describedby')).textContent;
  assert.equal(toggle().getAttribute('aria-checked'), 'true');
  assert.equal(hint(), 'creditPriority.fixed');
  await act(async () => api.single().click());
  assert.equal(hint(), 'creditPriority.groupScope');
  assert.equal((await api.submit()).payload.local_expiring_first, true);
  await act(async () => toggle().click());
  api.readback = {local_expiring_first: true};
  assert.equal((await api.submit()).payload.local_expiring_first, false);
  assert.deepEqual(api.notices.at(-1), ['warn', 'creditPriority.readbackFailed']);
  await api.input('base_url', 'https://other.invalid/v1');
  assert.equal(toggle(), null);
  assert.equal('local_expiring_first' in (await api.submit()).payload, false);
});

test('simple create defaults off, describes the handover and sends the opted-in group setting only', async t => {
  const api = await mount(t);
  await api.render(null, true);
  await api.input('name', 'Focus');
  assert.equal(api.single().getAttribute('aria-checked'), 'false');
  assert.equal(document.querySelector('label[for="' + api.single().id + '"]').textContent, 'singleAccount.label');
  const description = document.getElementById(api.single().getAttribute('aria-describedby'));
  assert.match(description.textContent, /singleAccount.groupScope/);
  await act(async () => api.single().click());
  assert.match(description.textContent, /singleAccount.groupRecovery/);
  const {id, payload} = await api.submit();
  assert.equal(id, null);
  assert.equal(payload.auth_dir, '/data/auths-Focus');
  assert.equal(payload.local_single_account, true);
  assert.equal('local_group_pool' in payload, false);
  assert.equal('local_pin_state' in payload, false);
  assert.deepEqual(api.notices, [['ok', 'upstreams.created']]);
});

test('edits use the saved setting, omit the flag for a remote endpoint and warn on stale readback', async t => {
  const api = await mount(t);
  await api.render(local);
  assert.equal(api.single().getAttribute('aria-checked'), 'true');
  await act(async () => api.single().click());
  api.readback = {local_single_account: true};
  const {id, payload} = await api.submit();
  assert.equal(id, local.id);
  assert.equal(payload.local_single_account, false);
  assert.equal(payload.api_key, '');
  assert.equal(api.saved.length, 1);
  assert.deepEqual(api.notices, [['warn', 'singleAccount.readbackFailed']]);
  await api.input('base_url', 'https://other.invalid/v1');
  assert.equal(api.single(), null);
  assert.equal('local_single_account' in (await api.submit()).payload, false);
  await api.render({...local, is_default: true});
  assert.equal(api.single(), null);
});

test('draft eligibility follows address aliases, path and directory identity including server-resolved links', async t => {
  const api = await mount(t);
  await api.render({...local, local_group_pool: false, auth_dir: '/link-to-default'});
  assert.equal(api.single(), null, 'existing directory identity is determined by the server');
  await api.input('auth_dir', '/data/trial');
  for (const url of ['LOCALHOST:7863/v1/', 'http://[::1]:7863/v1']) {
    await api.input('base_url', url);
    assert.equal(api.single().getAttribute('aria-checked'), 'false');
  }
  for (const url of ['http://localhost:7863/v2', 'http://localhost/v1', 'https://localhost:7863/v1', 'http://']) {
    await api.input('base_url', url);
    assert.equal(api.single(), null);
  }
  await api.input('base_url', main.base_url);
  for (const dir of ['', 'relative', '/data/other/../auths/']) {
    await api.input('auth_dir', dir);
    assert.equal(api.single(), null);
  }
  await api.render(null, false, {...main, auth_dir: 'D:/Data/Auths'});
  await api.input('auth_dir', 'd:\\data\\auths\\');
  assert.equal(api.single(), null);
});

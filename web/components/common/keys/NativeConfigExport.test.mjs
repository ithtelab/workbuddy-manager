import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {JSDOM} from 'jsdom';
import React, {act, createElement as h} from 'react';
import * as runtime from 'react/jsx-runtime';
import ts from 'typescript';

function compile(fileName) {
  const code = ts.transpileModule(readFileSync(new URL(fileName, import.meta.url), 'utf8'), {
    fileName,
    compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
  }).outputText;
  return modules => {
    const exports = {};
    new Function('require', 'exports', code)(id => modules[id], exports);
    return exports;
  };
}

const component = compile('./NativeConfigExport.tsx');
const page = compile('../../../app/(main)/keys/page.tsx');
const token = 'synthetic-key-for-ui-tests';
const baseUrl = 'https://panel.invalid/console';
const result = ({client, realm}) => ({
  client, realm, filename: client === 'opencode' ? 'opencode.json' : 'settings.json',
  settings_config: client === 'opencode'
    ? {providers: {test: {settings: {apiKey: token}}}, model: 'test/model'}
    : {env: {ANTHROPIC_AUTH_TOKEN: token}, model: 'model'},
});

// 运行真实的密钥页和导出组件。替换网络、剪贴板、下载和与本流程无关的装饰组件。
async function mount(t, {isAdmin = true, bound = 'global', respond = result, copyOk = true, importState} = {}) {
  const dom = new JSDOM('<div id="root"></div>', {url: baseUrl, pretendToBeVisual: true});
  const globals = {window: dom.window, document: dom.window.document, IS_REACT_ACT_ENVIRONMENT: true};
  const previous = Object.getOwnPropertyDescriptors(globalThis);
  for (const [key, value] of Object.entries(globals)) {
    Object.defineProperty(globalThis, key, {value, configurable: true});
  }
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

  const requests = [], copied = [], notices = [], downloads = [];
  const notify = (...args) => notices.push(args);
  const skip = () => null;
  const local = t.mock.fn(async () => importState
    ? {enabled: true, local_caller: true, clients: [{client: 'ccswitch', ...importState}]}
    : {enabled: false, clients: []});
  const keyApi = {
    create: async () => ({id: 7, key: token, realm: bound, models: ['cn:test', 'global:test']}),
    exportConfig: async body => { requests.push(body); return respond(body); },
    importLocalStatus: local, importLocalDetect: local, reveal: local,
    importLocal: async body => { requests.push(body); return {method: body.mode}; },
  };
  const modules = {
    react: React, 'react/jsx-runtime': runtime, 'lucide-react': new Proxy({}, {get: () => skip}),
    '@/lib/api': {keyApi, errText: e => e.message}, '@/lib/base-path': {BASE_PATH: '/console'},
    '@/lib/auth-context': {useAuth: () => ({isAdmin})}, '@/lib/realm-context': {useRealm: () => ({realm: 'cn'})},
    '@/lib/format': {copyText: async text => { copied.push(text); return copyOk; }},
    '@/lib/toast': {notify: {ok: notify, err: notify, warn: notify}},
    '@/lib/use-async-data': {useAsyncAll: () => ({values: {}, errors: {}, reload: async () => true})},
    '@/lib/use-heartbeat': {useHeartbeat: skip}, '@/lib/rpm': {parseRpm: Number},
    '@/lib/i18n': {tp: source => 'translated:' + source},
    '@/lib/i18n/provider': {useT: () => key => key}, '@/lib/i18n/rich-text': {RichText: skip},
    '@/components/common/layout/PageHeader': {PageHeader: ({actions}) => actions},
    '@/components/common/layout/PageSectionTabs': {PageSectionTabs: skip},
    '@/components/common/layout/EmptyState': {EmptyState: skip},
    '@/components/common/layout/ConfirmDialog': {
      ConfirmDialog: ({trigger, description, onConfirm}) => {
        const [open, setOpen] = React.useState(false);
        return open ? h('button', {onClick: onConfirm}, description)
          : React.cloneElement(trigger, {onClick: () => setOpen(true)});
      },
    },
    '@/components/common/keys/RpmField': {RpmField: skip},
    '@/components/common/keys/ModelWhitelistInput': {ModelWhitelistInput: skip},
    '@/components/ui/table': new Proxy({}, {get: () => skip}), '@/components/ui/badge': {Badge: skip},
    '@/components/ui/tabs': {Tabs: skip, TabsList: skip, TabsTrigger: skip},
    '@/components/ui/input': {Input: 'input'}, '@/components/ui/label': {Label: 'label'},
    '@/components/ui/switch': {
      Switch: ({id, checked, disabled, onCheckedChange}) => id === 'key-import-set-current'
        ? h('input', {id, checked, disabled, type: 'checkbox', onChange: e => onCheckedChange(e.target.checked)})
        : null,
    },
    '@/components/ui/textarea': {Textarea: 'textarea'},
    '@/components/ui/button': {Button: 'button'}, '@/components/ui/copy-button': {CopyButton: skip},
    '@/components/ui/select': {
      Select: ({value, onValueChange, children}) =>
        h('select', {value, onChange: e => onValueChange(e.target.value)}, children),
      SelectItem: 'option', SelectContent: React.Fragment, SelectTrigger: skip, SelectValue: skip, SelectSeparator: skip,
    },
    '@/components/animate-ui/radix/dialog': {
      Dialog: ({open, children}) => open ? children : null, DialogContent: 'section',
      DialogBody: 'div', DialogDescription: 'p', DialogFooter: 'footer', DialogHeader: 'header', DialogTitle: 'h2',
    },
  };
  modules['@/components/common/keys/NativeConfigExport'] = component(modules);
  const KeysPage = page(modules).default;
  t.mock.method(window.HTMLAnchorElement.prototype, 'click', function () {
    downloads.push({filename: this.download, href: this.href});
  });
  const button = name => [...document.querySelectorAll('button')].find(b => b.textContent === name);
  const click = name => act(async () => button(name).click());
  const target = value => act(async () => {
    const select = document.querySelector('select');
    select.value = value;
    select.dispatchEvent(new window.Event('change', {bubbles: true}));
  });
  const create = async () => {
    await click('keys.newKey');
    await act(async () => {
      const field = document.querySelector('input[placeholder="keys.namePlaceholder"]');
      Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set.call(field, 'UI test');
      field.dispatchEvent(new window.Event('input', {bubbles: true}));
    });
    await click('keys.create');
  };
  await act(async () => root.render(h(KeysPage)));
  return {button, click, target, create, local, requests, copied, notices, downloads};
}

test('only administrators can enter the create and export flow', async t => {
  const {button, requests, local} = await mount(t, {isAdmin: false});
  assert.equal(button('keys.newKey'), undefined);
  assert.equal(button('keys.exportGenerate'), undefined);
  assert.equal(requests.length + local.mock.callCount(), 0);
});

test('bound key stays masked and only explicit actions copy or download the selected JSON', async t => {
  const {button, click, target, create, local, requests, copied, downloads} = await mount(t);
  await create();
  assert.ok(button('keys.importBtn'));
  assert.ok(!document.body.innerHTML.includes(token));
  await act(async () => document.querySelector('[aria-label="keys.revealTitle"]').click());
  assert.ok(document.body.textContent.includes(token));
  await target('opencode');
  assert.ok(!document.body.innerHTML.includes(token));
  assert.equal(document.querySelector('[type="radio"]'), null);
  assert.ok(document.body.textContent.includes('realm.global'));
  assert.equal(button('keys.importBtn') ?? button('keys.detectBtn'), undefined);
  assert.equal(requests.length, 0);
  button('keys.exportGenerate').focus();
  await click('keys.exportGenerate');
  assert.equal(document.activeElement.getAttribute('role'), 'status');
  assert.deepEqual(requests, [{client: 'opencode', realm: 'global', token, baseUrl}]);
  assert.equal(copied.length + downloads.length, 0);
  assert.ok(!document.body.innerHTML.includes(token));
  await click('common.copy');
  assert.deepEqual(JSON.parse(copied[0]), result(requests[0]).settings_config);
  await target('claude-code');
  assert.equal(button('common.copy'), undefined);
  await click('keys.exportGenerate');
  const blobUrl = t.mock.method(URL, 'createObjectURL', () => 'blob:local-test');
  const revoke = t.mock.method(URL, 'revokeObjectURL', () => {});
  t.mock.method(window, 'setTimeout', fn => fn());
  await click('keys.exportDownload');
  assert.deepEqual(downloads, [{filename: 'settings.json', href: 'blob:local-test'}]);
  assert.deepEqual(JSON.parse(await blobUrl.mock.calls[0].arguments[0].text()), result(requests[1]).settings_config);
  assert.deepEqual(revoke.mock.calls[0].arguments, ['blob:local-test']);
  assert.equal(document.querySelector('a[download]'), null);
  assert.equal(local.mock.callCount(), 1); // Initial cc-switch status probe only.
  assert.ok(!document.body.innerHTML.includes(token));
  await click('keys.savedIt');
  await create();
  assert.equal(button('keys.exportDownload'), undefined);
});

test('unrestricted keys discard late results after version and client changes', async t => {
  const pending = [];
  const {button, create, target, requests, click} = await mount(t, {
    bound: '', respond: body => new Promise(resolve => pending.push(() => resolve(result(body)))),
  });
  await create();
  await click('keys.exportBtn');
  await target('opencode');
  assert.equal(document.querySelector('[type="radio"]:checked').value, 'cn');
  await act(async () => {
    button('keys.exportGenerate').click();
    button('keys.exportGenerate').click();
  });
  assert.equal(requests.length, 2);
  await act(async () => document.querySelector('[type="radio"][value="global"]').click());
  await act(async () => pending[1]());
  assert.equal(button('keys.exportDownload'), undefined);
  await click('keys.exportGenerate');
  assert.deepEqual(requests[2], {client: 'opencode', realm: 'global', token, baseUrl});
  await target('claude-code');
  await act(async () => pending[2]());
  assert.equal(button('keys.exportDownload'), undefined);
  await target('ccswitch-claude');
  await act(async () => pending[0]());
  assert.equal(document.querySelector('textarea'), null);
  assert.ok(button('keys.exportBtn'));
});

test('legacy exports retain client settings, models and import controls', async t => {
  const {button, create, target, click, requests} = await mount(t, {
    respond: ({client, app}) => ({client, settings_config: {app}, provider: {client}}),
  });
  await create();
  for (const [name, app] of [['ccswitch-claude', 'claude'], ['ccswitch-codex', 'codex'], ['zcode', null]]) {
    await target(name);
    const client = app ? 'ccswitch' : 'zcode';
    assert.ok(button('keys.importBtn'));
    assert.equal(button('keys.exportGenerate'), undefined);
    assert.equal(document.querySelector('textarea'), null);
    await click('keys.exportBtn');
    assert.deepEqual(requests.at(-1), {
      client, token, baseUrl, models: ['cn:test', 'global:test'], ...(app ? {app} : {}),
    });
    assert.deepEqual(JSON.parse(document.querySelector('textarea').value), app ? {app} : {client});
  }
});

test('local import can request a restart only after the running-client prompt is confirmed', async t => {
  const importState = {installed: true, running: true, needs_close: true};
  const {create, click, requests} = await mount(t, {importState});
  await create();
  await act(async () => document.querySelector('#key-import-set-current').click());
  await click('keys.importBtn');
  assert.equal(requests.length, 0);
  await click('keys.importHintWillClose');
  assert.deepEqual(requests, [{
    client: 'ccswitch', app: 'claude', token, baseUrl, models: ['cn:test', 'global:test'],
    mode: 'direct', setCurrent: true, closeRunning: true,
  }]);
});

for (const mode of ['deeplink', 'direct']) {
  test(mode + ' import cannot silently close a client', async t => {
    const importState = {installed: true, importable: mode === 'direct', deeplink: mode === 'deeplink',
      needs_close: mode === 'deeplink'};
    const {create, click, requests} = await mount(t, {importState});
    await create();
    await click('keys.importBtn');
    assert.equal(requests[0].mode, mode);
    assert.equal(requests[0].closeRunning, false);
    assert.equal(requests[0].setCurrent, false);
  });
}

test('errors and mismatched results are safe to retry and never echo the request', async t => {
  const responses = [
    () => { throw {response: {status: 409}, message: token}; },
    () => { throw {response: {status: 403, data: {detail: token}}, message: token}; },
    () => { throw {response: {status: 403, data: {detail: '找不到可导出的面板密钥'}}}; },
    () => { throw new Error(token); },
    body => ({...result(body), realm: 'cn'}),
    body => ({...result(body), filename: token}),
    result,
  ];
  const {button, create, target, click, notices} = await mount(t, {
    respond: body => responses.shift()(body), copyOk: false,
  });
  await create();
  await target('claude-code');
  for (const key of [
    'keys.exportUnavailable', 'error.forbidden', 'translated:找不到可导出的面板密钥',
    'keys.exportFailed', 'keys.exportInvalid', 'keys.exportInvalid',
  ]) {
    await click('keys.exportGenerate');
    assert.equal(document.querySelector('[role="alert"]').textContent, key);
    assert.ok(!document.body.innerHTML.includes(token));
    assert.equal(button('common.copy') ?? button('keys.exportDownload'), undefined);
  }
  await click('keys.exportGenerate');
  await click('common.copy');
  assert.deepEqual(notices.at(-1), ['common.copyFailed', 'keys.exportCopyFallback']);
  assert.ok(!JSON.stringify(notices).includes(token));
});

import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import React, {act} from 'react';
import * as runtime from 'react/jsx-runtime';
import {JSDOM} from 'jsdom';
import ts from 'typescript';
import {requestLogDiagnosis} from './request-log-hint.ts';

const page = readFileSync(new URL('../app/(main)/logs/page.tsx', import.meta.url), 'utf8');
const card = page.match(/\{diagnosis && \(\s*<aside[\s\S]*?<\/aside>\s*\)\}/);
assert.ok(card, 'LogsPage must render its diagnosis card');

function compile(source, modules) {
  const exports = {};
  const compiled = ts.transpileModule(source, {
    fileName: 'diagnosis-view.tsx', reportDiagnostics: true,
    compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
  });
  assert.deepEqual(compiled.diagnostics, []);
  new Function('require', 'exports', compiled.outputText)(id => {
    assert.ok(id in modules, `unexpected module: ${id}`);
    return modules[id];
  }, exports);
  return exports;
}

test('clipboard permission denial still permits selecting the redacted diagnosis, not the raw log', async () => {
  const dom = new JSDOM('<div id="root"></div>', {url: 'http://panel.example/logs'});
  const previous = new Map();
  const writes = [], notices = [];
  let fallbackAttempts = 0;
  let grantClipboard = false;
  Object.defineProperty(dom.window.navigator, 'clipboard', {value: {writeText: async value => {
    writes.push(value);
    if (!grantClipboard) throw new Error('clipboard denied');
  }}});
  for (const [key, value] of Object.entries({window: dom.window, document: dom.window.document,
    navigator: dom.window.navigator, IS_REACT_ACT_ENVIRONMENT: true})) {
    previous.set(key, Object.getOwnPropertyDescriptor(globalThis, key));
    Object.defineProperty(globalThis, key, {value, configurable: true, writable: true});
  }
  document.execCommand = command => {
    assert.equal(command, 'copy');
    fallbackAttempts++;
    return false;
  };
  // ReactDOM probes browser input-event support at module load time.
  const {createRoot} = await import('react-dom/client');
  const root = createRoot(document.getElementById('root'));
  try {
    const t = key => key;
    const icon = () => null;
    const modules = {
      react: React, 'react/jsx-runtime': runtime,
      'lucide-react': {Check: icon, Copy: icon, Loader2: icon, Share2: icon},
      '@/lib/i18n': {t, intlLocale: () => 'zh-CN'},
      '@/lib/i18n/provider': {useT: () => t},
      '@/lib/toast': {notify: {ok: (...args) => notices.push(args), err: (...args) => notices.push(args)}},
      '@/lib/utils': {cn: (...args) => args.filter(Boolean).join(' ')},
      '@/components/ui/button': {Button: ({children, disabled, onClick, 'aria-label': label}) =>
        React.createElement('button', {disabled, onClick, 'aria-label': label}, children)},
    };
    const format = compile(readFileSync(new URL('./format.ts', import.meta.url), 'utf8'), modules);
    const {CopyButton} = compile(readFileSync(new URL('../components/ui/copy-button.tsx', import.meta.url), 'utf8'), {
      ...modules, '@/lib/format': format,
    });
    const {View} = compile(`
      import {t, CopyButton, TriangleAlert, requestLogDiagnosis} from 'fixture';
      export function View({detail}) {
        const diagnosis = requestLogDiagnosis(detail);
        return <>${card[0]}</>;
      }`, {...modules, fixture: {t, CopyButton, TriangleAlert: icon, requestLogDiagnosis}});
    const detail = {status: 503, ts: 1700000000, realm: 'cn', latency_ms: 0, stream: false,
      account: 'private-account', key_name: 'private-key', ip: 'private-ip',
      error: JSON.stringify({error: {code: 'no_healthy_account', reason: 'restricted', message: 'private-secret'}})};
    const expected = requestLogDiagnosis(detail).summary;
    await act(async () => root.render(React.createElement(View, {detail})));
    const copy = document.querySelector('button[aria-label="logs.copyDiagnosis"]');
    await act(async () => copy.click());
    assert.deepEqual(writes, [expected]);
    assert.equal(fallbackAttempts, 1);
    assert.deepEqual(notices, [['common.copyFailed', 'common.manualCopy']]);
    // The previous card only exposed a copy button; the fallback instruction was impossible.
    const disclosure = document.querySelector('details');
    assert.ok(disclosure, 'redacted text must be available even when browser copying fails');
    assert.equal(disclosure.open, false);
    await act(async () => disclosure.querySelector('summary').click());
    assert.equal(disclosure.open, true);
    const text = disclosure.querySelector('textarea');
    assert.equal(text.readOnly, true);
    assert.equal(text.value, expected);
    text.focus();
    text.select();
    assert.equal(text.selectionStart, 0);
    assert.equal(text.selectionEnd, expected.length);
    assert.doesNotMatch(text.value, /private-(account|key|ip|secret)/);
    assert.equal(JSON.parse(text.value).reason, 'restricted');

    grantClipboard = true;
    await act(async () => copy.click());
    assert.deepEqual(writes, [expected, expected], 'normal copy still uses the exact same redacted information');
    assert.deepEqual(notices.at(-1), ['common.copiedToClipboard']);
    assert.equal(fallbackAttempts, 1);

    for (const [entry, label] of [
      [{error: '积分保留保护已拦截新请求，请检查可用余额或稍后重试'}, /logs.reserveSource.unknown.*logs.hintReserve/],
      [{error: JSON.stringify({error: {code: 'credit_reserve', reserve_source: 'panel', reserve_reason: 'schema',
        message: 'private-account'}})}, /logs.reserveSource.panel.*logs.reserveReason.schema/],
      [{error: JSON.stringify({error: {code: 'credit_reserve', reserve_source: 'gateway', reserve_reason: 'busy',
        message: 'private-username'}})}, /logs.reserveSource.gateway.*logs.reserveReason.busy/],
      [{status: 400, stream: true, error: JSON.stringify({http_status: 200,
        error: {code: 'channel_check_rejected', message: 'private-id'}})}, /logs.streamFailure.*logs.hintChannel/],
    ]) {
      const next = {...detail, ...entry};
      await act(async () => root.render(React.createElement(View, {detail: next})));
      assert.match(document.querySelector('aside').textContent, label);
      await act(async () => document.querySelector('button[aria-label="logs.copyDiagnosis"]').click());
      const sanitized = requestLogDiagnosis(next).summary;
      assert.equal(writes.at(-1), sanitized);
      assert.equal(document.querySelector('textarea').value, sanitized);
      assert.doesNotMatch(sanitized, /private|积分保留/);
    }
  } finally {
    await act(async () => root.unmount());
    dom.window.close();
    for (const [key, descriptor] of previous) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else delete globalThis[key];
    }
  }
});

test('the manual diagnostics control is localized', () => {
  for (const locale of ['zh-CN', 'zh-TW', 'en', 'ja', 'ko']) {
    const {logs} = JSON.parse(readFileSync(new URL(`./i18n/locales/${locale}.json`, import.meta.url), 'utf8'));
    assert.ok(logs.viewDiagnosis?.trim(), `${locale} must provide the disclosure label`);
  }
});

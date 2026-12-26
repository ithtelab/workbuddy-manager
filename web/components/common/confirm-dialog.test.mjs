import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import React, {act} from 'react';
import * as runtime from 'react/jsx-runtime';
import {JSDOM} from 'jsdom';
import ts from 'typescript';

function compile(file, modules) {
  const code = ts.transpileModule(readFileSync(new URL(file, import.meta.url), 'utf8'), {
    fileName: file,
    compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
  }).outputText;
  const out = {};
  new Function('require', 'exports', code)(id => modules[id], out);
  return out;
}

test('confirmation notifies once per close, clears passwords and lets the user retry', async () => {
  const dom = new JSDOM('<div id="root"></div>', {url: 'https://panel.example/settings'});
  const previous = new Map();
  const globals = {window: dom.window, IS_REACT_ACT_ENVIRONMENT: true};
  for (const key of ['document', 'Node', 'HTMLElement', 'HTMLInputElement', 'NodeFilter',
    'CustomEvent', 'Event', 'MutationObserver', 'getComputedStyle']) globals[key] = dom.window[key];
  for (const [key, value] of Object.entries(globals)) {
    previous.set(key, Object.getOwnPropertyDescriptor(globalThis, key));
    Object.defineProperty(globalThis, key, {value, configurable: true, writable: true});
  }
  const {createRoot} = await import('react-dom/client');
  const root = createRoot(document.getElementById('root'));
  try {
    const events = [];
    const errors = [];
    const requests = [];
    const modules = {
      react: React, 'react/jsx-runtime': runtime,
      '@radix-ui/react-alert-dialog': await import('@radix-ui/react-alert-dialog'),
      '@/lib/api': {
        errText: e => e.message,
        settingsApi: {updateUser: async (user, body) => {
          requests.push({user, ...body});
          if (requests.length === 1) throw new Error('offline');
          return {};
        }},
      },
      '@/lib/base-path': {BASE_PATH: ''},
      '@/lib/i18n/provider': {useT: () => key => key},
      '@/lib/toast': {notify: {err: message => errors.push(message), ok() {}}},
      '@/lib/utils': {cn: () => ''},
      '@/components/ui/button': {buttonVariants: () => ''},
      '@/components/ui/scroll-area': {ScrollArea: 'div'},
    };
    modules['@/components/ui/input'] = compile('../ui/input.tsx', modules);
    modules['@/components/ui/alert-dialog'] = compile('../ui/alert-dialog.tsx', modules);
    const {ConfirmDialog} = compile('./layout/ConfirmDialog.tsx', modules);
    modules['@/components/common/layout/ConfirmDialog'] = {ConfirmDialog};
    const {ResetPasswordDialog} = compile('./settings/ResetPasswordDialog.tsx', modules);
    const trigger = React.createElement('button', {id: 'open'}, 'open');
    const input = () => document.querySelector('input[type=password]');
    const action = () => document.querySelector('[role=alertdialog] button:last-child');
    const open = () => act(async () => document.getElementById('open').click());
    const submit = () => act(async () => action().click());
    const enter = value => act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input(), value);
      input().dispatchEvent(new Event('input', {bubbles: true}));
    });

    await act(async () => root.render(React.createElement(ResetPasswordDialog, {username: 'demo', trigger})));
    await open();
    assert.ok(action().disabled);
    await enter('example-first');
    await submit();
    assert.deepEqual(errors, ['offline']);
    assert.equal(input()?.value, 'example-first', 'failed update should stay open for edits');
    await enter('example-second');
    await submit();
    assert.equal(input(), null);
    assert.deepEqual(requests, [
      {user: 'demo', password: 'example-first'},
      {user: 'demo', password: 'example-second'},
    ]);
    await open();
    assert.equal(input().value, '', 'successful reset must clear the input');
    assert.ok(action().disabled);
    await enter('example-third');
    await act(async () => document.querySelector('[role=alertdialog] button:first-child').click());
    await open();
    assert.equal(input().value, '', 'cancel must also clear the input');

    let finish;
    await act(async () => root.render(React.createElement(ConfirmDialog, {
      trigger, title: 'dialog', description: 'confirm',
      onOpenChange: state => events.push(state),
      onConfirm: () => new Promise(resolve => { finish = resolve; }),
    })));
    await open();
    await submit();
    assert.ok(action().disabled);
    await act(async () => document.dispatchEvent(new window.KeyboardEvent('keydown', {key: 'Escape', bubbles: true})));
    await open();
    await act(async () => finish());
    assert.deepEqual(events, [true, false, true], 'an old completion must not dismiss a new opening');
    await submit();
    await act(async () => finish());
    assert.deepEqual(events, [true, false, true, false]);
  } finally {
    await act(async () => root.unmount());
    // Radix restores focus on a zero-delay timer. Keep JSDOM's Event constructors
    // in place until that final dispatch finishes.
    await new Promise(resolve => setTimeout(resolve, 0));
    dom.window.close();
    for (const [key, descriptor] of previous) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else delete globalThis[key];
    }
  }
});

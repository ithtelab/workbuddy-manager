import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {JSDOM} from 'jsdom';
import React, {act, createElement as h} from 'react';
import * as runtime from 'react/jsx-runtime';
import ts from 'typescript';
import * as config from '../../../lib/i18n/config.ts';
import * as asyncState from '../../../lib/async-state.ts';

// 加载真实的任务页、请求生命周期与五份字典。只替换传输层、计时器和无关控件。
const read = path => readFileSync(new URL('../../../' + path, import.meta.url), 'utf8');
const blank = new Proxy({}, {get: () => () => null});
function compile(path, modules) {
  const code = ts.transpileModule(read(path), {
    fileName: path,
    compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
  }).outputText;
  const exports = {};
  new Function('require', 'exports', code)(id => modules[id] ?? blank, exports);
  return exports;
}

const dictionaries = {'./config': config};
for (const locale of config.LOCALES) {
  const path = './locales/' + locale + '.json';
  dictionaries[path] = {default: JSON.parse(read('lib/i18n/' + path))};
}
const i18n = compile('lib/i18n/index.ts', dictionaries);
const modules = {
  react: React, 'react/jsx-runtime': runtime,
  '@/lib/i18n': i18n, '@/lib/i18n/provider': {useT: () => i18n.t, useI18n: () => i18n},
  '@/lib/i18n/tasklog': compile('lib/i18n/tasklog.ts', {'./index': i18n}),
  '@/lib/async-state': asyncState,
  '@/lib/auth-context': {useAuth: () => ({isAdmin: false})},
  '@/components/ui/table': {
    Table: 'table', TableHeader: 'thead', TableBody: 'tbody', TableRow: 'tr', TableCell: 'td', TableHead: 'th',
  },
};
modules['@/lib/format'] = compile('lib/format.ts', modules);
modules['@/lib/use-async-data'] = compile('lib/use-async-data.ts', modules);
const text = modules['@/lib/tasklog-text'] = compile('lib/tasklog-text.ts', modules);

const legacy = '本轮签到完成：共 2 个，成功 1，已签到 0，失败 1，跳过 0';
const split = '本轮签到完成：共 1 个，成功 1，已签到 0，失败 0，跳过 0（签到失败 0，余额查询失败 1）';
const skipped = '未能确认签到活动，已跳过签到: 签到服务暂时不可用';
const unconfirmed = '未能确认签到活动，已跳过签到';

test('both logs localize check-in and balance counts independently, including older combined failures', () => {
  for (const locale of config.LOCALES) {
    i18n.setActiveLocale(locale);
    const checkin = i18n.t('tasks.runCheckinBreakdown', {total: 1, ok: 1, already: 0, fail: 0, skipped: 0});
    const expected = checkin + ' · ' + i18n.t('tasks.balanceQueryFailures', {n: 1});
    assert.equal(text.checkinResultText({message: split}), expected);
    assert.equal(text.taskLogResultText({message_cn: split.replace('失败 0，跳过', '失败 1，跳过')}), expected);
    assert.doesNotMatch(expected, /tasks\.|\{.*\}/);
    assert.equal(text.checkinResultText({message: '', level: 'info', success: true}), i18n.t('metric.unknown'));
    assert.equal(text.checkinResultText({success: false}), i18n.t('common.failure'));
    assert.equal(text.checkinResultText({success: true}), i18n.t('common.success'));
    const rejection = 'upstream soft_rate (http 429): 上游拒绝了签到请求';
    for (const reason of ['签到响应无效', '签到线路不可用', '签到服务暂时不可用', rejection]) {
      const message = text.checkinResultText({message: '未能确认签到活动，已跳过签到: ' + reason});
      if (reason === rejection) assert.ok(message.includes('upstream soft_rate (http 429)'));
      if (locale === 'en' || locale === 'ko') assert.doesNotMatch(expected + message, /\p{Script=Han}/u);
    }
    assert.equal(text.taskLogResultText({message: split + ' extra'}), split + ' extra');
  }
});

test('switching editions replaces both lists while retaining labeled legacy totals and neutral skips', async t => {
  const dom = new JSDOM('<div id="root"></div>');
  dom.window.matchMedia = () => ({matches: false, addEventListener() {}, removeEventListener() {}});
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

  i18n.setActiveLocale('zh-CN');
  let realm = 'cn';
  const calls = [];
  const rows = version => [
    {id: 1, kind: 'checkin', uid: '', realm: '', message: legacy, level: 'warn'},
    {id: 2, kind: 'checkin', uid: '', realm: version, message: split, level: 'ok'},
    {id: 3, kind: 'checkin', uid: 'user-1', nickname: 'Alex', message: skipped, level: 'info'},
    {id: 4, kind: 'checkin', uid: '', message: '计划任务未执行：offline', level: 'info'},
  ];
  const accountApi = {
    checkinLogs: async (...args) => {
      const version = args[4];
      calls.push(['checkin', version]);
      const items = rows(version).map(log => ({...log, source: 'auto', success: log.level === 'ok'}));
      items.push({id: 5, uid: 'user-2', source: 'manual', kind: 'checkin', success: false, message: 'manual error'});
      items.push({id: 6, uid: 'user-3', realm: version, source: 'manual', kind: 'checkin',
        success: false, code: -4, level: 'info', unconfirmed: true, message: unconfirmed});
      return {items, total: items.length};
    },
    taskLogs: async (...args) => {
      const version = args[5];
      calls.push(['tasks', version]);
      const logs = rows(version);
      if (version === 'cn') logs.push({id: 5, uid: '', kind: 'school', message: 'school error', level: 'error'});
      return {logs, total: logs.length, stats: {total: logs.length}};
    },
    upstreamLogs: async () => ({lines: ['raw']}),
  };
  const Page = compile('app/(main)/tasks/page.tsx', {
    ...modules, '@/lib/api': {accountApi}, '@/lib/realm-context': {useRealm: () => ({realm})},
  }).default;
  const results = message => [...document.querySelectorAll('span[title]')].filter(el => el.title === message);
  const occurrences = label => document.body.textContent.split(label).length - 1;
  for (realm of ['cn', 'global']) {
    await act(async () => root.render(h(Page)));
    assert.deepEqual(calls.splice(0), [['checkin', realm], ['tasks', realm]]);
    // 两张表格与两套移动端卡片各出现一次。匿名跳过、脚本和单账号行不得标成全池汇总。
    assert.equal(occurrences('旧版全池汇总'), 4);
    assert.equal(occurrences(i18n.t('realm.' + realm)), 4);
    assert.equal(occurrences('school error'), realm === 'cn' ? 2 : 0);
    assert.equal(occurrences('全部版本'), 1);
    assert.equal(results(skipped).length, 4);
    assert.equal(results(split).length, 4);
    assert.equal(results(legacy).length, 4);
    assert.equal(results('manual error').length, 2);
    assert.equal(results(unconfirmed).length, 2);
    for (const el of [...results(skipped), ...results(unconfirmed)]) {
      assert.match(el.firstChild.className, /text-muted-foreground/);
    }
    for (const el of results(split)) {
      assert.match(el.firstChild.textContent, /成功 1.*签到失败 0/);
      assert.equal(el.firstChild.lastChild.textContent, '跳过 0');
      assert.match(el.lastChild.textContent, /余额查询失败 1/);
      assert.match(el.lastChild.className, /text-amber/);
      // 窄屏将余额结果独立成行，分隔符只在桌面表格内显示。
      assert.match(el.lastChild.className, /^block /);
      assert.match(el.lastChild.firstChild.className, /hidden md:inline/);
    }
    for (const el of results(legacy)) assert.match(el.firstChild.className, /text-amber/);
    for (const el of results('manual error')) assert.match(el.firstChild.className, /text-red/);
  }
});

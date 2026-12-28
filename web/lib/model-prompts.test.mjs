import assert from 'node:assert/strict';
import test from 'node:test';
import {encodeRules, readRules} from './model-prompts.ts';

const t = key => key;

test('保留模型前缀和换行，切换为透传时丢弃正文', () => {
  const original = {
    'example': {mode: 'custom', text: '第一行\n第二行'},
    'cn:example': {mode: 'append', text: '中文'},
    'global:example': {mode: 'passthrough'},
  };
  const rows = readRules(original);
  assert.deepEqual(encodeRules(rows, t), original);
  rows[0].mode = 'passthrough';
  assert.deepEqual(encodeRules(rows, t).example, {mode: 'passthrough'});
  assert.deepEqual(encodeRules([], t), {});
  assert.deepEqual(readRules(undefined), []);
});

test('校验重复 ID、空白和 UTF-8 字节数', () => {
  const rule = {id: 'example', mode: 'append', text: 'hello'};
  assert.throws(() => encodeRules([rule, {...rule, id: ' example '}], t), /duplicate/);
  assert.throws(() => encodeRules([{...rule, id: 'bad id'}], t), /invalid/);
  for (const text of [' ', 'a\0b', '中'.repeat(21846)]) {
    assert.throws(() => encodeRules([{...rule, text}], t), /required/);
  }
  const rows = Array.from({length: 16}, (_, i) => ({...rule, id: String(i), text: 'a'.repeat(65536)}));
  assert.equal(Object.keys(encodeRules(rows, t)).length, 16);
  assert.throws(() => encodeRules([...rows, rule], t), /limit/);
});

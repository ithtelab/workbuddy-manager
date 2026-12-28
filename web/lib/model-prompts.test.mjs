import assert from 'node:assert/strict';
import test from 'node:test';
import {confirmedPrompt, encodeRules, promptSnapshot, readRules, sameRules} from './model-prompts.ts';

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
  for (const id of ['bad id', 'x\t', 'x\x1fy', 'x\x7f', 'x\x9f', 'x\udc00', '中'.repeat(86)]) {
    assert.throws(() => encodeRules([{...rule, id}], t), /invalid/);
  }
  for (const text of [' ', 'a\0b', '\ud800', '中'.repeat(21846)]) {
    assert.throws(() => encodeRules([{...rule, text}], t), /required/);
  }
  const rows = Array.from({length: 16}, (_, i) => ({...rule, id: String(i), text: 'a'.repeat(65536)}));
  assert.equal(Object.keys(encodeRules(rows, t)).length, 16);
  assert.throws(() => encodeRules([...rows, rule], t), /limit/);
});

test('read malformed configuration as unavailable, never as an editable empty rule set', () => {
  for (const models of [null, [], 'text', {bad: null}, {bad: {mode: 'append', text: 123}},
    {bad: {mode: 'passthrough', text: 'hidden'}}, {bad: {mode: 'typo'}}, {bad: {mode: 'append', text: 'x', other: true}}]) {
    const state = promptSnapshot({prompt_revision: 'r', prompt: {models}});
    assert.ok(state.invalid);
    assert.equal(state.revision, '');
  }
  assert.ok(promptSnapshot({prompt_invalid: true}).invalid);
  assert.deepEqual(promptSnapshot({prompt_revision: 'initial'}).rows, []);
});

test('readback verifies all prompts regardless of key order and detects row duplicates', () => {
  const models = {alpha: {mode: 'append', text: 'one'}, beta: {mode: 'custom', text: 'two'}};
  const before = promptSnapshot({prompt: {models}, prompt_revision: 'start'});
  const patch = {mode: 'append', file: 'global.txt'};
  const saved = {prompt: {...patch, models: {beta: models.beta, alpha: models.alpha}}, prompt_revision: 'after'};
  assert.ok(confirmedPrompt(before, patch, saved));
  assert.equal(confirmedPrompt(before, patch, {prompt: patch, prompt_revision: 'after'}), false);
  assert.equal(confirmedPrompt(before, patch, {...saved, prompt_revision: undefined}), false);
  assert.equal(sameRules([before.rows[0], before.rows[0]], before.rows), false);
});

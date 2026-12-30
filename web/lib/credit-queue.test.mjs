import assert from 'node:assert/strict';
import {test} from 'node:test';
import {queueDraft, queueFieldValid, queueSubmission, queueUnknownReasons} from './credit-queue.ts';

const plan = {enabled: true, slots: 2, threshold: 100, interval_minutes: 5, revision: 'first'};

test('queue counts describe this round only and never use arbitrary strings as labels', () => {
  assert.deepEqual(queueUnknownReasons({schema: 2, timeout: 4}, 6), [
    {reason: 'timeout', count: 4}, {reason: 'schema', count: 2},
  ]);
  for (const reasons of [null, undefined, 'private-id', [], {}, {schema: 3}, {schema: 7}, {schema: '6'},
    {amount: -1}, {timeout: 1.5}, {busy: 6}, {insufficient: 6}, Object.create({schema: 6}),
    {schema: 6, 'private-id': 7}, {amount: 6, identity: 0}]) {
    assert.deepEqual(queueUnknownReasons(reasons, 6), []);
  }
  for (const total of [0, -1, 1.2, '6', Infinity, NaN]) assert.deepEqual(queueUnknownReasons({schema: 6}, total), []);
});

test('active queue form requires integers in the server ranges, including zero as a threshold', () => {
  for (const [key, min, max] of [['slots', 1, 50], ['threshold', 0, 1000000], ['interval_minutes', 1, 1440]]) {
    for (const value of [min, max]) {
      const draft = {...queueDraft(plan), [key]: String(value)};
      assert.equal(queueFieldValid(key, draft[key]), true);
      assert.deepEqual(queueSubmission(plan, draft), {...plan, [key]: value});
    }
    for (const value of ['', ' ', '-1', '1e1', '1.0', String(min - 1), String(max + 1)]) {
      assert.equal(queueSubmission(plan, {...queueDraft(plan), [key]: value}), null);
    }
  }
});

test('stale drafts cannot overwrite a newer plan even when turning off the queue', () => {
  const draft = queueDraft(plan);
  const newer = {...plan, revision: 'latest'};
  assert.equal(queueSubmission(newer, draft), null);
  assert.equal(queueSubmission(newer, {...draft, enabled: false}), null);
});

test('turning the queue off always uses the last saved numbers and never coerces blank inputs to 0', () => {
  const draft = {...queueDraft(plan), enabled: false, threshold: '', slots: '99'};
  assert.deepEqual(queueSubmission(plan, draft), {...plan, enabled: false});
});

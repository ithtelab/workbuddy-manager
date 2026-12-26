import assert from 'node:assert/strict';
import {test} from 'node:test';
import {MAX_RPM, parseRpm} from './rpm.ts';

test('RPM fields accept a blank or explicit zero and bounded whole numbers', () => {
  for (const value of ['', '  ', '0', '000']) assert.equal(parseRpm(value), 0);
  assert.equal(parseRpm(' 005 '), 5);
  assert.equal(parseRpm(String(MAX_RPM)), MAX_RPM);
});

test('invalid input must not silently turn off a rate limit', () => {
  for (const value of ['-1', '+4', '2.9', '1e2', '0x40', 'nine', 'Infinity', String(MAX_RPM + 1)]) {
    assert.equal(parseRpm(value), null, value);
  }
});

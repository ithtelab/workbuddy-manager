import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {requestLogHint} from './request-log-hint.ts';

const hints = [
  [503, '{"error":{"code":"no_healthy_account","requestId":"req-11102"}}', 'hintPool'],
  [503, '绑定分组内当前没有可用的国内版账号（最后原因：14018: insufficient credit）', 'hintCredits'],
  [503, JSON.stringify({error: {message: JSON.stringify({code: 12153, msg: 'expired'})}}), 'hintSession'],
  [400, '{"error":{"message":"bad history","code":"11148"}}', 'hintRequest'],
  [503, "{'error': {'code': 'no_healthy_account', 'message': 'code=11102 unknown service'}}", 'hintModel'],
  [503, '{"error":{"code":"no_healthy_account","message":"{\\"code\\":6004,\\"msg\\":\\"truncated', 'hintModelRate'],
  [429, '11140: retry later', 'hintRestriction'],
  [401, '{"error":{"message":"authentication failed"}}', 'hintAuth'],
  [429, '密钥配额已用尽', 'hintRate'],
  [503, '密钥绑定的上游已停用', 'hintBinding'],
  [503, '绑定分组内当前没有可用的国内版账号（最后原因：上游连接失败）', 'hintConnection'],
  [502, 'All connection attempts failed', 'hintConnection'],
  [503, '{"requestId":"11140","model":"test-11102","metadata":{"code":6004}}', 'hintUnavailable'],
  [503, 'used 14018 tokens, requestId=11102', 'hintUnavailable'],
  [503, '14018 tokens processed', 'hintUnavailable'],
  [503, null, 'hintUnavailable'],
];

test('classifies explicit failure information without guessing from identifiers', () => {
  for (const [status, error, key] of hints) {
    assert.equal(requestLogHint(status, error), 'logs.' + key, error ?? 'empty');
  }
  assert.equal(requestLogHint(200, '11102: not found'), null);
  assert.equal(requestLogHint(404, 'route not found'), null);
  assert.equal(requestLogHint(502, 'unrecognized gateway error'), null);
  assert.equal(requestLogHint(400, 'request 11133'), null);
});

test('every diagnostic has a localized explanation', () => {
  for (const locale of ['zh-CN', 'zh-TW', 'en', 'ja', 'ko']) {
    const path = new URL('./i18n/locales/' + locale + '.json', import.meta.url);
    const {logs} = JSON.parse(readFileSync(path, 'utf8'));
    for (const key of new Set(['troubleshooting', 'accountNotAssigned', ...hints.map(([, , key]) => key)])) {
      assert.ok(logs[key]?.trim(), locale + ' missing logs.' + key);
    }
  }
});

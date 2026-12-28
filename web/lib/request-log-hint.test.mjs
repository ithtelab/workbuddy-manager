import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {requestLogHint} from './request-log-hint.ts';

const hints = [
  ...Object.entries({
    cooling: 'hintCooling', model_cooling: 'hintModelRate', model_missing: 'hintModel', paused: 'hintPaused',
    disabled: 'hintDisabled', reauth: 'hintSession', restricted: 'hintRestricted',
    credit_exhausted: 'hintCredits', busy: 'hintBusy', empty: 'hintEmpty',
    unavailable: 'hintPool', unknown: 'hintPool', upstream_unreachable: 'hintConnection',
  }).map(([reason, hint]) => [503, JSON.stringify({error: {code: 'no_healthy_account', reason}}), hint]),
  ...Object.entries({
    token_revoked: 'hintRevoked', token_expired: 'hintExpired', auth_rejected: 'hintSession',
    account_changed: 'hintAccountChanged',
    auth_gateway_unavailable: 'hintAuthGateway', auth_realm_unavailable: 'hintAuthRealm',
    refresh_busy: 'hintRefreshBusy', refresh_unavailable: 'hintRefreshUnavailable',
    account_restricted: 'hintRestricted', session_dead: 'hintSession', credit_reserve: 'hintReserve',
  }).flatMap(([code, hint]) => [
    [503, JSON.stringify({error: {code, message: 'upstream'}}), hint],
    [503, JSON.stringify({code, error: 'search'}), hint],
  ]),
  [503, '{"error":{"code":"no_healthy_account","message":"Account authorization failed. Check the account login in the manager."}}', 'hintSession'],
  [503, '{"error":{"code":"no_healthy_account","message":"12153 session dead"}}', 'hintSession'],
  [503, '{"error":{"code":"no_healthy_account","message":"401 auth rejected"}}', 'hintSession'],
  [503, '{"error":{"code":"no_healthy_account","metadata":{"reason":"restricted"}}}', 'hintPool'],
  [401, '{"error":{"code":"invalid_api_key","message":"401 auth rejected"}}', 'hintAuth'],
  [401, '{"error":"invalid_grant"}', 'hintSession'],
  [401, '{"error":{"code":"11102","message":"service info not found"}}', 'hintAuth'],
  [503, '{"error":{"code":6004,"message":"service info not found"}}', 'hintModelRate'],
  [404, '{"error":{"code":"model_not_found","message":"11102: service info not found"}}', 'hintModel'],
  [403, '{"code":11140,"msg":"The model provider is rate-limiting requests"}', 'hintModelRate'],
  [503, '积分保留保护已拦截新请求，请检查可用余额或稍后重试', 'hintReserve'],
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

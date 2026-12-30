import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {requestLogHint, requestLogDiagnosis} from './request-log-hint.ts';

const busy = {
  code: 14003, msg: 'too many requests', requestId: 'private-request',
  retry_policy: {retry: true, retry_after: 30},
  displayMsg: {en: 'Model busy. Please switch models or retry later', zh: '模型繁忙，请稍后重试'},
  displayTips: {en: 'This model is currently saturated. ' + 'x'.repeat(512)},
};
const legacy = JSON.stringify({error: {code: 'rate_limit_exceeded',
  gateway_hint: 'rate limited by upstream; retry after reset', message: JSON.stringify(busy)}}).slice(0, 500);
const current = JSON.stringify({error: {code: 'rate_limit_exceeded', reason: 'model_busy', retry_after: 30}});
const long = 'x'.repeat(600);
const balanceReasons = ['schema', 'group_mismatch', 'identity', 'incomplete', 'amount',
  'unverified', 'timeout', 'unavailable', 'stale'];
const reserveReasons = [...balanceReasons, 'insufficient', 'busy'];
const channelError = {
  code: 11128, msg: 'Illegal API invocation from an unapproved channel', requestId: 'private-id',
  retry_policy: {retry: false}, displayMsg: {zh: '请求被拦截，请重新发送'},
  displayTips: {en: 'This call failed channel verification, possibly because it was not sent from an official client.'},
};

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
  [400, 'status_code=400, ' + JSON.stringify(channelError), 'hintChannel'],
  [400, '{"error":{"code":"request_rejected"}}', 'hintRejected'],
  [400, '{"error":{"code":"content_blocked"}}', 'hintContentBlocked'],
  [503, '{"error":{"code":"no_healthy_account","requestId":"req-11102"}}', 'hintPool'],
  [503, '绑定分组内当前没有可用的国内版账号（最后原因：14018: insufficient credit）', 'hintCredits'],
  [503, JSON.stringify({error: {message: JSON.stringify({code: 12153, msg: 'expired'})}}), 'hintSession'],
  [400, '{"error":{"message":"bad history","code":"11148"}}', 'hintRequest'],
  [503, "{'error': {'code': 'no_healthy_account', 'message': 'code=11102 unknown service'}}", 'hintModel'],
  [503, '{"error":{"code":"no_healthy_account","message":"{\\"code\\":6004,\\"msg\\":\\"truncated', 'hintModelRate'],
  [429, '11140: retry later', 'hintRestriction'],
  [401, '{"error":{"message":"authentication failed"}}', 'hintAuth'],
  [429, '密钥配额已用尽', 'hintRate'],
  [429, '该密钥请求过于频繁（60s 内上限 30 次）', 'hintRate'],
  [429, '网关总请求过于频繁（60s 内上限 3 次）', 'hintRateGateway'],
  [429, legacy, 'hintModelBusy'],
  [429, current, 'hintModelBusy'],
  [429, JSON.stringify({code: '14003', displayTips: {en: 'This model is currently saturated.'}}), 'hintModelBusy'],
  [429, JSON.stringify({errCode: '14003', message: '模型繁忙。'}), 'hintModelBusy'],
  [429, JSON.stringify({error_code: '14003', msg: 'too many requests'}), 'hintUpstreamRate'],
  [429, JSON.stringify({code: 14003, metadata: {message: 'Model busy.'}}), 'hintUpstreamRate'],
  [429, '{"error":{"code":"rate_limit_exceeded","message":"14003: 上游请求过于频繁"}}', 'hintUpstreamRate'],
  [429, JSON.stringify({code: 14003, displayMsg: {en: 'This model is not busy'}}), 'hintUpstreamRate'],
  [429, JSON.stringify({code: 14003, displayMsg: {en: 'Model busybox'}}), 'hintUpstreamRate'],
  [429, JSON.stringify({code: 14003, msg: 'Model busy?', displayTips: {en: 'request reversed'}}), 'hintUpstreamRate'],
  [429, JSON.stringify({code: 14003, reason: 'model_busy', message: '[redacted]'}), 'hintModelBusy'],
  [429, JSON.stringify({code: 14003, msg: 'Model busy.', data: {code: 11140}}), 'hintRateUnknown'],
  [429, JSON.stringify({code: {toString: 'private'}, error: {code: 14003, msg: 'Model busy.'}}), 'hintRateUnknown'],
  [429, JSON.stringify({error: {code: 'rate_limit_exceeded', data: {code: {toString: 'private'}}}}), 'hintRateUnknown'],
  [429, JSON.stringify({code: 14003, msg: 'Model busy.', displayTips: {en: 'account banned'}}), 'hintUpstreamRate'],
  [429, JSON.stringify({message: JSON.stringify(busy)}), 'hintRateUnknown'],
  [429, JSON.stringify({code: 14003, error_code: 503, message: 'Model busy.'}), 'hintRateUnknown'],
  [429, JSON.stringify({requestId: '14003', msg: 'Model busy.'}), 'hintRateUnknown'],
  [429, JSON.stringify({code: 'rate_limit_exceeded', reason: 'unknown'}), 'hintRateUnknown'],
  [429, JSON.stringify({metadata: busy, debug: long}), 'hintRateUnknown'],
  [429, 'model busy 14003', 'hintRateUnknown'],
  [429, null, 'hintRateUnknown'],
  [503, JSON.stringify({error: {code: 'no_healthy_account', metadata: {reason: 'restricted'}, message: long}}), 'hintPool'],
  [503, JSON.stringify({error: {code: 'no_healthy_account', reason: 'reauth', metadata: {code: 'account_restricted'}, message: long}}), 'hintSession'],
  [503, JSON.stringify({metadata: {code: 'token_revoked', message: '11140: foo'}, message: long}), 'hintUnavailable'],
  [503, JSON.stringify({error: {code: 'no_healthy_account', reason: 'restricted', message: JSON.stringify(busy)}}), 'hintRestricted'],
  [503, "{'error': {'code': 'no_healthy_account', 'reason':'reauth', 'metadata': {'code':'account_restricted'}, 'msg':'" + long, 'hintSession'],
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

test('diagnostics use an allowlist of historical data, including the legacy truncated #617 envelope', () => {
  const row = {ts: 1700000000, realm: 'cn', status: 429, latency_ms: 0, stream: false,
    account: 'private-account', account_expected: true, ip: 'private-ip', ua: 'private-agent',
    model: 'private-model', key_name: 'private-key', id: 123, mapped_model: 'private-mapping'};
  for (const error of [current, legacy, JSON.stringify(busy)]) {
    const result = requestLogDiagnosis({...row, error});
    assert.equal(result.hint, 'logs.hintModelBusy');
    assert.equal(result.retryAfter, 30);
    const copy = JSON.parse(result.summary);
    assert.deepEqual(copy, {
      utc: '2023-11-14T22:13:20.000Z', realm: 'cn', http: 429, latency_ms: 0, stream: false,
      account: 'recorded', codes: error === current ? ['rate_limit_exceeded']
        : error === legacy ? ['rate_limit_exceeded', '14003'] : ['14003'],
      reason: 'model_busy', retry_after: 30,
    });
  }
  const session = requestLogDiagnosis({...row, status: 503, account: null, account_expected: false,
    error: JSON.stringify({error: {code: 'no_healthy_account', reason: 'reauth', message: 'private'},
      metadata: {reason: 'restricted', code: 'token_revoked', retry_after: 30}})});
  assert.equal(session.hint, 'logs.hintSession');
  assert.equal(JSON.parse(session.summary).account, 'not_expected');
  assert.equal(JSON.parse(session.summary).reason, 'reauth');
  assert.doesNotMatch(session.summary, /private|token_revoked|restricted|retry_after/);
});

test('reserve details use explicit, allowlisted source and reason only', () => {
  const row = {status: 503, account_expected: false, key_name: 'private-key', ip: 'private-ip'};
  for (const reserve_source of ['panel', 'gateway']) {
    for (const reserve_reason of reserveReasons) {
      const error = JSON.stringify({error: {code: 'credit_reserve', reserve_source, reserve_reason,
        message: 'private-message', account: 'private-account', retry_after: 30, reason: 'cooling'}});
      const result = requestLogDiagnosis({...row, error});
      assert.equal(result.hint, 'logs.hintReserve');
      assert.equal(result.reserveSource, reserve_source);
      assert.equal(result.reserveReason, reserve_reason);
      assert.deepEqual(JSON.parse(result.summary), {
        http: 503, account: 'not_expected', codes: ['credit_reserve'], reserve_source, reserve_reason,
      });
    }
  }
  const metadata = {reserve_source: 'gateway', reserve_reason: 'insufficient'};
  for (const error of [
    '积分保留保护已拦截新请求，请检查可用余额或稍后重试',
    JSON.stringify({error: {code: 'credit_reserve', metadata, message: JSON.stringify(metadata)}, ...metadata}),
    JSON.stringify({error: {code: 'credit_reserve', reserve_source: 'panel'}}),
    JSON.stringify({error: {code: 'credit_reserve', reserve_reason: 'insufficient'}}),
    JSON.stringify({error: {code: 'credit_reserve', reserve_source: 'gateway', reserve_reason: 'private'}}),
    JSON.stringify({error: {code: 'credit_reserve', reserve_source: 'private', reserve_reason: 'schema'}}),
    ...['constructor', '__proto__', 'private', 'panel ', ['panel'], null, 2].map(value =>
      JSON.stringify({error: {code: 'credit_reserve', reserve_source: value, reserve_reason: value}})),
  ]) {
    const result = requestLogDiagnosis({...row, error});
    assert.equal(result.reserveSource, 'unknown');
    assert.equal(result.reserveReason, undefined);
    assert.doesNotMatch(result.summary, /reserve_source|reserve_reason|private|panel|gateway/);
  }
  const pool = requestLogDiagnosis({...row, error: JSON.stringify({error: {code: 'no_healthy_account', ...metadata}})});
  assert.equal(pool.reserveSource, undefined);
  assert.doesNotMatch(pool.summary, /reserve_source|reserve_reason/);
  for (const extra of [{code: 401}, {success: true}, {choices: []}]) {
    const error = JSON.stringify({...extra, error: {code: 'credit_reserve', ...metadata}});
    const result = requestLogDiagnosis({...row, error});
    assert.equal(result.reserveSource, undefined);
    assert.doesNotMatch(result.summary, /credit_reserve|reserve_source|reserve_reason/);
  }
});

test('channel verification is a terminal error with a fixed code in redacted summaries', () => {
  const message = JSON.stringify(channelError);
  for (const error of [
    {error: {code: 'channel_check_rejected', message: 'private-user', retry_after: 90}},
    channelError, {code: '11-128', displayTips: {zh: '这次调用没通过渠道校验'}},
    {code: '11128', displayTips: {'zh-hant': '本次呼叫未通過通路驗證'}},
    {error: {code: null, message}}, {error: {message: 'status_code=400, ' + message}},
    {error: {code: '400', message: JSON.stringify({...channelError, padding: long})}},
  ]) {
    const result = requestLogDiagnosis({status: 400, account: 'private-account', error: JSON.stringify(error).slice(0, 500)});
    assert.equal(result.hint, 'logs.hintChannel');
    assert.deepEqual(JSON.parse(result.summary), {http: 400, account: 'recorded', codes: ['channel_check_rejected']});
  }
  const stream = requestLogDiagnosis({status: 400, stream: true,
    error: JSON.stringify({http_status: 200, error: {code: 'channel_check_rejected', message: 'private-id'}})});
  assert.equal(stream.hint, 'logs.hintChannel');
  assert.equal(stream.openingStatus, 200);
  assert.deepEqual(JSON.parse(stream.summary), {
    http: 200, terminal_status: 400, stream: true, account: 'unknown', codes: ['channel_check_rejected'],
  });
  const legacyStream = requestLogDiagnosis({status: 502, stream: true,
    error: JSON.stringify({http_status: 200, error: {code: 'upstream_error', message}})});
  assert.equal(legacyStream.hint, 'logs.hintChannel');
  assert.equal(JSON.parse(legacyStream.summary).terminal_status, 502);
});

test('11128 distinguishes explicit security policy and generic rejections without assuming the channel', () => {
  for (const [error, code, hint] of [
    [{code: 11128, msg: 'Request blocked. Please send it again.'}, 'request_rejected', 'hintRejected'],
    [{code: '11-128', displayMsg: {zh: '请求已被拦截，请重新发送'}}, 'request_rejected', 'hintRejected'],
    [{code: '11128', msg: 'Request blocked by security policy', displayMsg: {zh: '请求被拦截'}},
      'content_blocked', 'hintContentBlocked'],
    [{code: '11128', msg: 'Request blocked', displayTips: {zh: '这次调用没通过渠道校验'}},
      'channel_check_rejected', 'hintChannel'],
    [{code: 'content_blocked', msg: channelError.msg}, 'content_blocked', 'hintContentBlocked'],
    [{code: 'request_rejected', msg: channelError.msg}, 'request_rejected', 'hintRejected'],
  ]) {
    const result = requestLogDiagnosis({status: 400, error: JSON.stringify({error: {...error, requestId: 'private'}})});
    assert.equal(result.hint, 'logs.' + hint);
    assert.deepEqual(JSON.parse(result.summary), {http: 400, account: 'unknown', codes: [code]});
  }
  for (const msg of ['Request blockedness', 'private Request blocked', 'Content review failed', '']) {
    assert.equal(requestLogHint(400, JSON.stringify({code: 11128, msg})), 'logs.hintRejected');
    const stream = JSON.stringify({http_status: 200, error: {code: 11128, msg}});
    assert.equal(requestLogHint(502, stream), null);
  }
  assert.equal(requestLogHint(403, '{"code":11128}'), 'logs.hintRejected');
  assert.equal(requestLogHint(502, '{"http_status":200,"error":{"code":11128,"msg":"Request blocked"}}'), 'logs.hintRejected');
});

test('authorization conflicts override an inferred rejection and never expose private metadata', () => {
  for (const extra of [{data: {code: 'token_revoked'}}, {extError: {code: 'invalid_token'}}, {externalRevocation: true},
    {error_description: 'The access token was revoked'}, {message: '账号访问受限'}, {displayTips: {en: 'offline user session not found'}}]) {
    const error = JSON.stringify({...channelError, ...extra});
    const result = requestLogDiagnosis({status: 400, error});
    assert.doesNotMatch(result.summary, /channel_check_rejected|content_blocked|request_rejected|private/);
    assert.notEqual(result.hint, 'logs.hintChannel');
  }
});

test('a content check sharing 11128, echoed text or conflicting code cannot imply a channel rejection', () => {
  const message = JSON.stringify(channelError);
  for (const error of [
    {code: 11128, msg: 'Content review failed', displayTips: {zh: '内容审核未通过'}},
    {code: 11128, msg: '请求被拦截，请重新发送', metadata: channelError, requestId: channelError.msg},
    {code: 11128, displayTips: {metadata: channelError.msg}}, {code: 11128, message},
    {msg: channelError.msg}, {code: 11133, msg: channelError.msg}, {code: 11128, message: 'unofficial client'},
    {code: 11128, error: {msg: channelError.msg}}, {msg: channelError.msg, error: {code: 11128}},
    {code: 401, error: channelError}, {error: {code: 'account_restricted', message}},
    {error: {code: '400', errCode: 11128, message}}, {error: {code: 'upstream_error', message}},
    {...channelError, errCode: 11133}, {...channelError, success: true}, {...channelError, choices: []},
  ]) {
    const result = requestLogDiagnosis({status: 400, error: JSON.stringify(error)});
    assert.notEqual(result.hint, 'logs.hintChannel');
    assert.doesNotMatch(result.summary, /11128|channel_check_rejected|private/);
  }
  assert.equal(requestLogHint(200, message), null);
  assert.equal(requestLogHint(429, message), 'logs.hintRateUnknown');
});

test('stream errors distinguish the opening HTTP status from the terminal failure', () => {
  for (const [status, code, message, hint] of [
    [429, 'rate_limit_exceeded', '6004: model rate limit', 'hintModelRate'],
    [429, 'rate_limit_exceeded', '6020: waiting in queue', 'hintQueue'],
    [503, 'no_healthy_account', 'private', 'hintRestricted'],
  ]) {
    const event = {code, message, reason: status === 503 ? 'restricted' : undefined, retry_after: 92};
    const row = {stream: true, status, error: JSON.stringify({error: event, http_status: 200})};
    const diagnosis = requestLogDiagnosis(row);
    const summary = JSON.parse(diagnosis.summary);
    assert.equal(diagnosis.hint, 'logs.' + hint);
    assert.equal(diagnosis.openingStatus, 200);
    assert.equal(summary.http, 200);
    assert.equal(summary.terminal_status, status);
    assert.equal(summary.retry_after, status === 429 ? 92 : undefined);
    assert.doesNotMatch(diagnosis.summary, /private/);
    if (hint === 'hintQueue') assert.ok(summary.codes.includes('6020'));
    const direct = requestLogDiagnosis({...row, stream: false});
    assert.equal(direct.openingStatus, undefined);
    assert.equal(JSON.parse(direct.summary).http, status);
    for (const bad of [{http_status: '200'}, {http_status: 202}, {metadata: {http_status: 200}},
      {http_status: 200, error: {code: 'unknown'}}, {http_status: 200, choices: []}]) {
      const res = requestLogDiagnosis({...row, error: JSON.stringify({error: event, ...bad})});
      assert.equal(res.openingStatus, undefined);
      assert.equal(JSON.parse(res.summary).terminal_status, undefined);
    }
  }
});

test('the gateway wait takes precedence over an older nested provider wait', () => {
  const message = JSON.stringify({code: 14003, msg: 'too many requests', retry_policy: {retry_after: 30}});
  const error = JSON.stringify({error: {code: 'rate_limit_exceeded', retry_after: 10800, message}});
  const result = requestLogDiagnosis({status: 429, stream: true, error});
  assert.equal(result.retryAfter, 10800);
  assert.equal(JSON.parse(result.summary).retry_after, 10800);
  assert.equal(requestLogHint(429, '{"error":{"code":"6020"}}'), 'logs.hintQueue');
  const queued = requestLogDiagnosis({stream: true, status: 429,
    error: '{"error":{"code":"upstream_queue","retry_after":12},"http_status":200}'});
  assert.deepEqual([queued.openingStatus, queued.retryAfter, queued.hint], [200, 12, 'logs.hintQueue']);
  assert.equal(requestLogHint(429, '{"metadata":{"code":6020}}'), 'logs.hintRateUnknown');
  assert.equal(requestLogHint(503, '{"error":{"code":6020}}'), 'logs.hintUnavailable');
});

test('single-account rate summaries name the affected scope without inventing a business code', () => {
  for (const [reason, hint] of [['model_cooling', 'hintModelRate'], ['cooling', 'hintCooling']]) {
    const error = JSON.stringify({error: {code: 'rate_limit_exceeded', reason, retry_after: 190,
      message: 'The active account is rate limited. Please wait before retrying.'}});
    const diagnosis = requestLogDiagnosis({status: 429, stream: true, error});
    assert.equal(diagnosis.hint, 'logs.' + hint);
    const summary = JSON.parse(diagnosis.summary);
    assert.equal(summary.reason, reason);
    assert.equal(summary.retry_after, 190);
    assert.deepEqual(summary.codes, ['rate_limit_exceeded']);
  }
  assert.equal(requestLogHint(429, '{"error":{"code":"rate_limit_exceeded","reason":"restricted"}}'), 'logs.hintRateUnknown');
});

test('untrusted or missing fields cannot supply codes, identifiers or a waiting time', () => {
  const bad = 'private';
  const row = {ts: Infinity, realm: bad, latency_ms: bad, stream: bad, status: 503, account: null};
  const error = JSON.stringify({error: {code: bad, reason: bad, message: bad, retry_after: 22, metadata: {retry_after: 33}}});
  assert.deepEqual(JSON.parse(requestLogDiagnosis({...row, error}).summary), {http: 503, account: 'unknown'});
  for (const retry_after of [-1, 1.3, true, '12 seconds', '1e2', '9999999999999999999999', 0, 86401, [2], null]) {
    const res = requestLogDiagnosis({...row, status: 429, account_expected: true,
      error: JSON.stringify({code: 14003, msg: 'Model busy.', retry_after})});
    assert.equal(res.retryAfter, undefined);
    assert.equal(JSON.parse(res.summary).account, 'pending');
    assert.doesNotMatch(res.summary, /retry_after|private/);
  }
  assert.equal(requestLogDiagnosis({...row, status: 429,
    error: JSON.stringify({error: {code: 14003, retry_policy: {retry_after: '86400'}}})}).retryAfter, 86400);
  assert.equal(requestLogDiagnosis({...row, status: 429,
    error: '{"error":{"code":14003,"retry_after":3'}).retryAfter, undefined);
});

test('every diagnostic has a localized explanation', () => {
  for (const locale of ['zh-CN', 'zh-TW', 'en', 'ja', 'ko']) {
    const path = new URL('./i18n/locales/' + locale + '.json', import.meta.url);
    const {logs, creditQueue} = JSON.parse(readFileSync(path, 'utf8'));
    for (const key of ['panel', 'gateway', 'unknown']) assert.ok(logs.reserveSource[key]?.trim(), locale + key);
    for (const key of reserveReasons) assert.ok(logs.reserveReason[key]?.trim(), locale + key);
    for (const key of balanceReasons) assert.ok(creditQueue.unknownReason[key]?.trim(), locale + key);
    assert.ok(creditQueue.unverifiedKept?.trim(), locale);
    for (const key of new Set(['troubleshooting', 'copyDiagnosis', 'retryAfter', 'accountNotAssigned', ...hints.map(([, , key]) => key)])) {
      assert.ok(logs[key]?.trim(), locale + ' missing logs.' + key);
    }
    assert.match(logs.retryAfter, /\{seconds\}/);
    // 流式请求在首帧前收到拒绝时也没有时延或缓存数据，空值不能判定为非流式。
    assert.doesNotMatch(logs.notCollected, /非流式|非串流|non-streaming|非ストリーミング|비스트리밍/i);
  }
});

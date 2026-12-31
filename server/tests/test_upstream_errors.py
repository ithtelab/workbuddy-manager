"""上游拒绝、限流和同址独立组的状态边界。只使用模拟时间和响应。"""
from __future__ import annotations

import json
import time
import unittest
from email.utils import formatdate

from server.services import grouppool, upstreamerrors


class UpstreamErrorsTest(unittest.TestCase):
    def test_header_order_and_fractional_seconds(self):
        now = 1_805_100_000.25
        for headers, want in (
            ({'Retry-After': ' 10800 '}, 10800),
            ({'retry-after': formatdate(now + 301, usegmt=True)}, 301),
            ({'Retry-After': '300', 'Retry-After-Ms': '500'}, 300),
            ({'Retry-After': '0', 'Retry-After-Ms': '1001'}, 2),
            ({'Retry-After': '9999999999999', 'x-ratelimit-reset': '1805100123'}, 123),
            ({'x-ratelimit-reset': '1805100014100'}, 14),
            ({'Retry-After': '86400'}, 86400),
        ):
            with self.subTest(headers=headers):
                actual = upstreamerrors.retry_seconds(headers, '{"retry_after":8}', now=now)
                self.assertEqual(actual, want)

    def test_reject_invalid_or_untrusted_waits(self):
        for supplied in ('', '0', 'false', '3, 5', '-60', '+60', '5.1', '1e3',
                         '86401', '5\ninjected: 1', '4' * 10000, formatdate(1000, usegmt=True)):
            with self.subTest(supplied=supplied[:80]):
                self.assertIsNone(upstreamerrors.retry_seconds({'Retry-After': supplied}))
        for text in ('{"retry_after":true}', '{"retry_after":1.5}', '{"retry_after":9999999}',
                     '{"message":"service unavailable"}', 'reset at 2027-05-11 12:60:00 UTC+8'):
            self.assertIsNone(upstreamerrors.retry_seconds({}, text))

    def test_wait_from_structured_body_or_clock(self):
        for source in ({'retry_after': 198}, {'retry_policy': {'retry_after': '198'}},
                       {'data': {'retry_after': 198}}, {'error': {'retry_after': 198}}):
            self.assertEqual(upstreamerrors.retry_seconds({}, json.dumps(source)), 198)
        for text in ('将在 2027-01-01 08:05:00 UTC+8 重置', 'reset at 2027-01-01T00:05:00Z'):
            self.assertEqual(upstreamerrors.retry_seconds({}, text, now=1798761600.5), 300)
            encoded = json.dumps({'error': {'message': text}})
            self.assertEqual(upstreamerrors.retry_seconds({}, encoded, now=1798761600.5), 300)

    def test_wait_from_reset_at_epoch_field(self):
        now = 1_805_100_000.0
        target = int(now) + 1800
        for body in (
            json.dumps({'code': 6004, 'msg': '频率限制', 'resetAt': target}),
            json.dumps({'code': 6004, 'msg': '频率限制', 'resetAt': target * 1000}),
            json.dumps({'code': 6004, 'reset_at': str(target)}),
            json.dumps({'error': {'code': 6004, 'resetAt': target}}),
            json.dumps({'error': {'data': {'code': 6004, 'resetAtMs': target * 1000}}}),
        ):
            with self.subTest(body=body):
                self.assertEqual(upstreamerrors.retry_seconds({}, body, now=now), 1800)
        nested = json.dumps({'error': {'code': 429, 'message': json.dumps({'code': 6004, 'resetAt': target})}})
        self.assertEqual(upstreamerrors.retry_seconds({}, nested, now=now), 1800)
        for invalid in (
            json.dumps({'code': 6004, 'resetAt': 12345}),
            json.dumps({'code': 6004, 'resetAt': 0}),
            json.dumps({'code': 6004, 'resetAt': 'soon'}),
            json.dumps({'code': 6004, 'resetAt': target - 3600}),
            json.dumps({'code': 6004, 'resetAt': target + 2 * 86400}),
        ):
            with self.subTest(invalid=invalid):
                self.assertIsNone(upstreamerrors.retry_seconds({}, invalid, now=now))

    def test_suffixless_clock_uses_utc8_and_accepts_offsets(self):
        # 2027-01-01 08:05:00 无后缀按上游 UTC+8 墙钟 → 00:05:00Z
        now = 1798761600.5
        for text in (
            '将在 2027-01-01 08:05:00 重置',
            'reset at 2027-01-01 08:05:00',
            '将在 2027-01-01 08:05:00 (UTC+8) 重置',
            '将在 2027-01-01 08:05:00+08:00 重置',
        ):
            with self.subTest(text=text):
                self.assertEqual(upstreamerrors.retry_seconds({}, text, now=now), 300)
        # UTC-5 文案对应 13:05:00Z；GMT 与 (UTC+8) 也应正确识别。
        self.assertEqual(
            upstreamerrors.retry_seconds({}, 'reset at 2027-01-01 08:05:00 UTC-5', now=now),
            300 + 13 * 3600)
        self.assertEqual(
            upstreamerrors.retry_seconds({}, 'reset at 2027-01-01 08:05:00 GMT', now=now),
            300 + 8 * 3600)
        self.assertEqual(
            upstreamerrors.retry_seconds({}, 'reset at 2027-01-01 08:05:00 GMT-5', now=now),
            300 + 13 * 3600)
        self.assertEqual(
            upstreamerrors.retry_seconds({}, 'reset at 2027-01-01 08:05:00 (GMT)', now=now),
            300 + 8 * 3600)
        self.assertEqual(
            upstreamerrors.retry_seconds({}, 'reset at 2027-01-01 08:05:00 +5:00', now=now),
            300 + 3 * 3600)
        self.assertEqual(
            upstreamerrors.retry_seconds({}, 'reset at 2027-01-01 08:05:00 -5:00', now=now),
            300 + 13 * 3600)
        # 超出 Go 解析范围（小时 >14 或分钟 >59）的偏移必须拒绝。
        for bad in ('reset at 2027-01-01 08:05:00 UTC+23', 'reset at 2027-01-01 08:05:00 UTC+14:59',
                    'reset at 2027-01-01 08:05:00 UTC+8:60'):
            with self.subTest(bad=bad):
                self.assertIsNone(upstreamerrors.retry_seconds({}, bad, now=now))

    def test_reset_at_field_not_read_from_echoed_text(self):
        now = 1_805_100_000.0
        target = int(now) + 1800
        echo_only = (
            '<html>echo {"resetAt": %d}</html>' % target,
            json.dumps({'code': 6004, 'msg': 'x', 'metadata': {'resetAt': target}}),
            'GET /x?resetAt=%d' % target,
        )
        for text in echo_only:
            with self.subTest(text=text[:60]):
                self.assertIsNone(upstreamerrors.retry_seconds({}, text, now=now))
        self.assertIsNone(upstreamerrors.retry_seconds(
            {}, json.dumps({'code': 6004, 'metadata': {'resetAt': target}}), now=now))

    def test_bearer_challenge_only_uses_trusted_parts(self):
        for header, want in (
            ('Bearer error="invalid_token", error_description="Token has been revoked"', 'token_revoked'),
            ('Bearer error="invalid_token", error_description="expired"', 'token_expired'),
            ('Bearer error="invalid_token", error_description="revoked, contact support"', 'token_revoked'),
            ('Bearer error="invalid_token", error_description="token is not revoked"', 'auth_rejected'),
            ('Bearer error="invalid_token", error_description="expired or revoked"', 'auth_rejected'),
            ('Basic error="invalid_token", error_description="revoked"', 'auth_rejected'),
            ('Bearer error="invalid_token", Basic error_description="revoked"', 'auth_rejected'),
            ('Basic realm="test", Bearer error="invalid_token", error_description="revoked"', 'token_revoked'),
            ('Bearer realm="revoked", error="invalid_token"', 'auth_rejected'),
            ('Bearer error="invalid_token"', 'auth_rejected'),
        ):
            with self.subTest(want=want, header=header):
                result = upstreamerrors.auth_signal(401, '', {'WWW-Authenticate': header})
                self.assertEqual(result, want)

    def test_ambiguous_error_codes_are_not_credentials(self):
        for status, source, want in (
            (401, {'requestId': 'x12153'}, 'auth_rejected'),
            (401, {'code': 12153, 'msg': 'token revoked'}, 'token_revoked'),
            (401, {'code': 12153, 'msg': 'token expired'}, 'session_dead'),
            (401, {'error': 'invalid_token', 'error_description': 'expired'}, 'token_expired'),
            (400, {'error': 'invalid_grant'}, 'session_dead'),
            (200, {'error': {'code': 'token_revoked'}}, 'token_revoked'),
            (200, {'code': 0, 'message': 'access token revoked'}, ''),
            (200, {'code': 0, 'data': {'code': 12153}}, ''),
            (200, {'error': {'code': 11140, 'displayMsg': {'zh': '检测到异常行为'}}}, 'account_restricted'),
            (401, {'msg': 'refresh token expired', 'requestId': 'revoked'}, 'token_expired'),
            (403, {'code': 11140, 'msg': 'provider busy'}, ''),
            (403, {'code': 11140, 'msg': '检测到异常行为'}, 'account_restricted'),
            (403, {'code': 11140, 'msg': 'request illegal'}, 'account_restricted'),
            (400, {'code': '11-128', 'msg': 'request illegal'}, ''),
            (429, {'code': 12153, 'msg': 'offline user session not found'}, ''),
            (407, {'code': 12153, 'msg': 'token revoked'}, ''),
            (503, {'code': 12153, 'msg': 'token revoked'}, ''),
        ):
            with self.subTest(status=status, source=source):
                self.assertEqual(upstreamerrors.auth_signal(status, json.dumps(source)), want)


class PoolErrorTest(unittest.TestCase):
    def setUp(self):
        grouppool.reset_state()
        self.addCleanup(grouppool.reset_state)
        self.accounts = [{'uid': uid, 'realm': realm, 'expires_at': 0}
                         for uid, realm in [('a', 'cn'), ('b', 'cn'), ('c', 'global')]]

    def test_model_cache_isolated_from_account_and_realm(self):
        a, b, c = (grouppool._runtime_for('g', uid) for uid in 'abc')
        now = time.time()
        a.model_blocks['m'] = (now + 303, grouppool._MODEL_RATE_REASON)
        b.cool_until = now + 155
        c.cool_until = now + 1
        response = grouppool._pool_error('g', self.accounts, 'cn', 'm')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['error']['reason'], 'cooling')
        self.assertEqual(response.headers['retry-after'], '155')
        b.manual_disabled = True
        response = grouppool._pool_error('g', self.accounts, 'cn', 'm')
        self.assertEqual(response.status_code, 503)
        self.assertNotIn('retry-after', response.headers)
        self.assertNotIn('model_not_found', response.text)

    def test_rate_limit_explicit_reset_and_backoff(self):
        now = time.time()
        target = int(now) + 1800
        rt = grouppool._runtime_for('g', 'u')
        grouppool._classify_failure(
            'g', 'u', 'm', 429, 6004,
            json.dumps({'code': 6004, 'msg': 'rate limited', 'resetAt': target}), attempt=None)
        self.assertAlmostEqual(rt.model_blocks['m'][0], target, delta=2.0)
        self.assertEqual(rt.rate_streak, 0, '显式 resetAt 不累计退避次数')
        self.assertEqual(rt.cool_until, 0.0, '6004 只锁模型，不冷却整号')

        rt2 = grouppool._runtime_for('g', 'v')
        grouppool._classify_failure('g', 'v', 'm', 429, 429, 'rate limited')
        first = rt2.cool_until
        self.assertGreater(first, now + 50)
        self.assertLess(first, now + 70)
        self.assertEqual(rt2.rate_streak, 1)
        grouppool._classify_failure('g', 'v', 'm', 429, 429, 'rate limited')
        self.assertAlmostEqual(rt2.cool_until, first, delta=0.01)
        rt2.cool_until = now - 1
        grouppool._classify_failure('g', 'v', 'm', 429, 429, 'rate limited')
        self.assertAlmostEqual(rt2.cool_until, now + 120, delta=3.0)
        self.assertEqual(rt2.rate_streak, 2)
        # A late duplicate receipt cannot shorten the second 120s cooldown.
        grouppool._classify_failure('g', 'v', 'm', 429, 429, 'rate limited')
        self.assertGreaterEqual(rt2.cool_until, now + 115)

    def test_model_rate_streak_isolated_and_credit_reason_kept(self):
        now = time.time()
        rt = grouppool._runtime_for('g', 'u')
        # 无等待 6004 仅影响对应模型的退避计数，不连带其他模型或账号 streak。
        grouppool._classify_failure('g', 'u', 'm1', 429, 6004, 'rate limited')
        first_m1 = rt.model_blocks['m1'][0]
        self.assertAlmostEqual(first_m1, now + 60, delta=3.0)
        grouppool._classify_failure('g', 'u', 'm2', 429, 6004, 'rate limited')
        self.assertAlmostEqual(rt.model_blocks['m2'][0], now + 60, delta=3.0)
        self.assertEqual(rt.rate_streak, 0, '模型限流不得污染账号级退避计数')
        self.assertEqual(rt.model_rate_streaks, {'m1': 1, 'm2': 1})
        # An account-level success without a model must not clear other models.
        grouppool._note_success('g', 'u')
        self.assertEqual(rt.model_rate_streaks, {'m1': 1, 'm2': 1})
        # m1 退避到期后再次无等待限流才翻倍。
        rt.model_blocks['m1'] = (now - 1, grouppool._MODEL_RATE_REASON)
        grouppool._classify_failure('g', 'u', 'm1', 429, 6004, 'rate limited')
        self.assertAlmostEqual(rt.model_blocks['m1'][0], now + 120, delta=3.0)
        self.assertEqual(rt.model_rate_streaks['m1'], 2)
        # 显式 resetAt 只清对应模型计数。
        grouppool._classify_failure(
            'g', 'u', 'm2', 429, 6004,
            json.dumps({'code': 6004, 'msg': 'x', 'resetAt': int(now) + 900}))
        self.assertNotIn('m2', rt.model_rate_streaks)
        self.assertEqual(rt.model_rate_streaks.get('m1'), 2)
        # 账号级 429 独立计数，不受模型状态影响。
        grouppool._classify_failure('g', 'u', '', 429, 429, 'rate limited')
        self.assertAlmostEqual(rt.cool_until, now + 60, delta=3.0)
        self.assertEqual(rt.rate_streak, 1)
        # 积分耗尽等更长冷却原因不被 429（无论更短或更长）改写。
        credit_until = now + 3000
        rt.cool_until = credit_until
        rt.cool_reason = '14018 credit exhausted'
        longer = json.dumps({'code': 6004, 'msg': 'x', 'resetAt': int(now) + 4000})
        grouppool._classify_failure('g', 'u', '', 429, 429, longer)
        self.assertAlmostEqual(rt.cool_until, credit_until, delta=1.0)
        self.assertEqual(rt.cool_reason, '14018 credit exhausted')

    def test_late_failure_cannot_shorten_a_known_model_cooldown(self):
        rt = grouppool._runtime_for('g', 'u')
        until = time.time() + 7200
        rt.model_blocks['m'] = (until, grouppool._MODEL_RATE_REASON)
        grouppool._classify_failure('g', 'u', 'm', 429, 6004, 'rate limited')
        grouppool._classify_failure('g', 'u', 'm', 400, 11102, 'model missing')
        self.assertEqual(rt.model_blocks['m'], (until, grouppool._MODEL_RATE_REASON))
        self.assertFalse(grouppool._begin_attempt('g', 'u', 'm'))
        self.assertEqual(rt.in_flight, 0)

    def test_relogin_clears_only_same_group_revocation(self):
        group = {'id': 1, 'auth_dir': 'one'}
        gkey = grouppool._group_key(group)
        for key in (gkey, 'other'):
            grouppool._classify_failure(key, 'a', 'm', 401, 401, 'access token revoked')
        grouppool._classify_failure(gkey, 'b', 'm', 403, 11140, '{"code":11140,"msg":"unusual activity"}')
        grouppool._classify_failure(gkey, 'b', 'm', 401, 401, 'access token revoked')
        for uid in 'ab':
            grouppool.clear_local_relogin(group, uid)
        self.assertFalse(grouppool.local_account_disabled(group, 'a'))
        self.assertTrue(grouppool.local_account_disabled(group, 'b'))
        self.assertTrue(grouppool._runtime_for('other', 'a').disabled)

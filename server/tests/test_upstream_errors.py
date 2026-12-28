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

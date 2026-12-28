"""真实 HTTP 响应对象。正文、挑战头和临时错误在不同调用路径的优先级应一致。"""
from __future__ import annotations

from contextlib import contextmanager
import time
from unittest import IsolatedAsyncioTestCase, mock

import httpx

from server.services import credits, realm, tencent, upstreamerrors


class UpstreamSessionSignals(IsolatedAsyncioTestCase):
    auth = {'access_token': 'fixture-at', 'refresh_token': 'fixture-rt',
            'uid': 'fixture-one', 'realm': 'cn'}
    revoked = {'WWW-Authenticate': 'Bearer error="invalid_token", '
                                   'error_description="access token revoked, private-fixture"'}
    expired = {'WWW-Authenticate': 'Bearer error="invalid_token", '
                                   'error_description="access token expired, private-fixture"'}

    @contextmanager
    def response(self, status, **kwargs):
        calls = []

        def reply(request):
            calls.append(request.url.path)
            return httpx.Response(status, **kwargs)

        def client(*args, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(reply), follow_redirects=True)

        with mock.patch.object(tencent, '_account_http_client', client), \
             mock.patch.object(tencent.config, 'http_client', client):
            yield calls

    async def test_billing_evidence_and_threshold_eligibility(self):
        for enterprise in ('', 'example'):
            for status, headers, body, signal, counts in (
                (401, self.revoked, None, 'token_revoked', True),
                (401, self.expired, None, 'token_expired', False),
                (401, {}, {'trace_id': 'note-12153'}, 'auth_rejected', True),
                (200, {}, {'code': 12153, 'msg': 'private-fixture'}, 'session_dead', True),
                (401, self.revoked, {'msg': '账号访问受限，您的账号因安全策略限制，当前无法访问'},
                 'account_restricted', False),
                (403, {}, {'code': 11140, 'msg': 'request illegal'}, 'account_restricted', False),
                (429, self.revoked, {'code': 12153}, 'code=429', False),
                (502, self.revoked, {'code': 12153}, 'code=502', False),
            ):
                with self.subTest(signal=signal, enterprise=enterprise), \
                     self.response(status, headers=headers, json=body) as calls:
                    ok, balance, message, _ = await tencent.fetch_credits({**self.auth, 'enterprise_id': enterprise})
                    self.assertFalse(ok)
                    self.assertIsNone(balance)
                    self.assertIn(signal, message)
                    self.assertNotIn('private-fixture', message)
                    self.assertEqual(credits._is_upstream_401(message), counts)
                    self.assertEqual(len(calls), 1)

    async def test_refresh_and_checkin_never_accept_stale_success(self):
        for status, headers, value, signal, counts in (
            (401, self.revoked, None, 'token_revoked', True),
            (401, self.expired, None, 'token_expired', True),
            (401, self.revoked, {'message': '您的账号因安全策略限制，当前无法访问'},
             'account_restricted', False),
            (403, {}, {'code': 0, 'data': {'accessToken': 'private-fixture'}}, 'HTTP 403', False),
            (200, {}, {'code': 12153, 'msg': 'private-fixture'}, '12153', True),
        ):
            with self.subTest(signal=signal), self.response(status, headers=headers, json=value) as calls:
                ok, message, fields = await tencent.refresh_token(self.auth)
                self.assertFalse(ok)
                self.assertIn(signal, message)
                self.assertNotIn('private-fixture', message)
                self.assertEqual(bool(fields.get('session_rejected')), counts)
                self.assertNotIn('access_token', fields)
                code, message = await tencent.checkin(self.auth)
                self.assertNotEqual(code, 0)
                self.assertNotIn('private-fixture', message)
                self.assertEqual(len(calls), 2)

    async def test_probe_auth_and_restriction_errors_do_not_replay(self):
        for status, headers, body, message_part in (
            (401, self.revoked, '', 'token_revoked'),
            (401, self.expired, '', 'token_expired'),
            (401, {}, '{"msg":"账号访问受限，您的账号因安全策略限制，当前无法访问"}', '访问受限'),
            (200, {}, '{"code":12153,"message":"private-fixture"}', 'session_dead'),
            (200, {}, 'data: {"error":{"code":12153,"message":"private-fixture"}}\n\n', 'session_dead'),
        ):
            with self.subTest(status=status, message=message_part), \
                 self.response(status, headers=headers, content=body.encode('utf-8')) as calls:
                ok, message = await tencent.probe_account(self.auth, 'chat')
                self.assertFalse(ok)
                self.assertIn(message_part, message)
                self.assertNotIn('private-fixture', message)
                self.assertEqual(len(calls), 1)

    def test_invalid_envelope_does_not_expose_values(self):
        for code in (False, 0.9, ['private-fixture'], 'private-fixture'):
            with self.subTest(code=code):
                self.assertEqual(tencent._envelope(httpx.Response(200, json={'code': code})), (-1, None))

    def test_revocation_requires_failure_and_literal_true(self):
        for status, body, want in (
            (401, '{"externalRevocation":true}', 'token_revoked'),
            (401, '{"data":{"externalRevocation":true}}', 'token_revoked'),
            (200, '{"success":false,"data":{"externalRevocation":true}}', 'token_revoked'),
            (400, '{"error":{"code":"invalid_grant","data":{"externalRevocation":true}}}', 'token_revoked'),
            (400, '{"error":"invalid_grant","externalRevocation":"true"}', 'session_dead'),
            (400, '{"error":"invalid_grant","externalRevocation":false}', 'session_dead'),
            (400, '{"error":"invalid_grant","data":{"code":"invalid_token"}}', 'session_dead'),
            (403, '{"code":"account_restricted","error":"invalid_grant","externalRevocation":true}', 'account_restricted'),
            (401, '{"externalRevocation":1,"message":"externalRevocation: true"}', 'auth_rejected'),
            (401, '{"message":"<html>APISIX</html>","metadata":{"externalRevocation":true}}', 'auth_rejected'),
            (200, '{"code":0,"externalRevocation":true,"data":{"accessToken":"new"}}', ''),
            (200, '{"code":200,"data":{"externalRevocation":true}}', ''),
            (200, '{"success":true,"error":{},"externalRevocation":true}', ''),
            (200, '{"code":false,"externalRevocation":true}', ''),
            (200, '{"code":0,"error":[],"externalRevocation":true}', ''),
            (200, '{"choices":[{"message":{"content":"externalRevocation: true"}}]}', ''),
            (429, '{"code":12153,"externalRevocation":true}', ''),
            (502, '{"code":12153,"externalRevocation":true}', ''),
        ):
            with self.subTest(status=status, body=body):
                self.assertEqual(upstreamerrors.auth_signal(status, body), want)
                self.assertEqual(upstreamerrors.auth_signal(status, body.encode()), want)

    async def test_gateway_html_never_causes_relogin(self):
        html = '\ufeff<!DOCTYPE HTML><HTML>openresty Authorization Required private-fixture access token revoked'
        self.assertEqual(upstreamerrors.auth_signal(401, html, self.expired), 'token_expired')
        with self.response(401, text=html) as calls:
            ok, message, fields = await tencent.refresh_token(self.auth)
            self.assertFalse(ok)
            self.assertEqual(fields, {'refresh_transient': True, 'retry_after': 0,
                                      'auth_signal': 'auth_gateway_unavailable'})
            self.assertEqual(message, upstreamerrors.AUTH_MESSAGES['auth_gateway_unavailable'])
            ok, balance, message, _ = await tencent.fetch_credits(self.auth)
            self.assertFalse(ok)
            self.assertIsNone(balance)
            self.assertNotIn('private-fixture', message)
            self.assertFalse(credits._is_upstream_401(message))
            ok, message = await tencent.probe_account(self.auth, 'chat')
            self.assertFalse(ok)
            self.assertIn('网关', message)
            self.assertNotIn('private-fixture', message)
            self.assertEqual(len(calls), 3)

    async def test_refresh_accepts_aliases_and_real_lifetimes(self):
        now = int(time.time())
        expiry = now + 3600
        for response, output in (
            ({'access_token': 'new', 'refresh_token': 'rotated', 'expires_in': '3600'},
             {'access_token': 'new', 'refresh_token': 'rotated', 'expires_at': expiry}),
            ({'code': 200, 'data': {'access_token': 'new', 'expiresAt': expiry * 1000}},
             {'access_token': 'new', 'expires_at': expiry}),
            ({'code': 0, 'data': {'accessToken': 'new', 'expires_at': str(expiry), 'expiresIn': 3601}},
             {'access_token': 'new', 'expires_at': expiry}),
            ({'accessToken': 'new', 'access_token': 'new', 'expiresAt': str(expiry),
              'expires_at': expiry * 1000 + 999}, {'access_token': 'new', 'expires_at': expiry}),
            ({'data': {'access_token': 'new', 'externalRevocation': True}}, {'access_token': 'new'}),
        ):
            with self.subTest(response=response), self.response(200, json=response) as calls, \
                 mock.patch.object(time, 'time', return_value=now):
                ok, message, fields = await tencent.refresh_token(self.auth)
                self.assertTrue(ok, message)
                self.assertEqual(fields, output)
                self.assertEqual(len(calls), 1)

    async def test_bad_refresh_never_returns_partial_credentials(self):
        for index, raw in enumerate((
            '{"accessToken":"new","access_token":"private-other"}',
            '{"accessToken":"new","accessToken":"private-other"}',
            '{"accessToken":"new","refreshToken":"one","refresh_token":"private-other"}',
            '{"accessToken":"new","refresh_token":null}',
            '{"accessToken":"new","refresh_token":""}',
            '{"access_token":"new","expiresAt":1,"expires_in":3600}',
            '{"access_token":"new","expires_at":12345678901234567}',
            '{"accessToken":"new","expiresIn":100,"expires_in":"600"}',
            '{"accessToken":"new","expiresIn":true}',
            '{"accessToken":"new","domain":"https://private.example"}',
            '{"accessToken":"new","domain":"invalid\\r\\nprivate-header"}',
            '{"accessToken":"new","success":false}',
            '{"error":"private-marker","accessToken":"new"}',
            '{"data":{"accessToken":"new","error":"private-marker"}}',
            '{"data":{"accessToken":"new"},"refreshToken":"private-other"}',
            '{"data":{"accessToken":"new"},"data":{"accessToken":"private-other"}}',
            '{"access_token":"' + 'x' * 16385 + '"}',
            '{"accessToken":"new","refresh_token":"' + 'x' * 16385 + '"}',
            '{"accessToken":"new","expires_in":"' + '9' * 5000 + '"}',
            '{"accessToken":"new"}' + ' ' * (1 << 20),
        )):
            with self.subTest(index=index), self.response(200, content=raw.encode()) as calls:
                ok, message, fields = await tencent.refresh_token(self.auth)
                self.assertFalse(ok)
                self.assertNotIn('private', message)
                self.assertEqual(fields, {'refresh_transient': True, 'retry_after': 0})
                self.assertEqual(len(calls), 1)

    async def test_refresh_blocks_cache_redirect_and_unsafe_request_headers(self):
        for status in (200, 302, 307, 308):
            headers = {'Age': '10'} if status == 200 else {'Location': 'https://invalid.example/redirect'}
            with self.response(status, headers=headers, json={'access_token': 'private-other'}) as calls:
                ok, message, fields = await tencent.refresh_token(self.auth)
                self.assertFalse(ok)
                self.assertNotIn('private', message)
                self.assertEqual(fields, {'refresh_transient': True, 'retry_after': 0})
                self.assertEqual(len(calls), 1)
        for key in ('access_token', 'refresh_token'):
            for value in ('x\r\nprivate', ' x', 'x' * 16385):
                with self.response(200, json={'access_token': 'new'}) as calls:
                    ok, message, fields = await tencent.refresh_token({**self.auth, key: value})
                    self.assertFalse(ok)
                    self.assertNotIn('private', message)
                    self.assertEqual(fields, {})
                    self.assertFalse(calls)

    async def test_disabled_global_never_sends_credentials_to_domestic_endpoint(self):
        for owner in ({'realm': 'global'}, {'realm': '', 'domain': 'www.workbuddy.ai'},
                      {'realm': 'cn', '_stored_realm': 'global'}, {'realm': 'cn', 'domain': 'workbuddy.ai'}):
            with self.subTest(owner=owner), self.response(200, json={'accessToken': 'new'}) as calls, \
                 mock.patch.object(realm, 'global_enabled', return_value=False):
                ok, message, fields = await tencent.refresh_token({**self.auth, **owner})
                self.assertFalse(ok)
                self.assertIn('版本', message)
                self.assertEqual(fields, {})
                self.assertFalse(calls)

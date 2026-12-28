"""真实 HTTP 响应对象。正文、挑战头和临时错误在不同调用路径的优先级应一致。"""
from __future__ import annotations

from contextlib import contextmanager
from unittest import IsolatedAsyncioTestCase, mock

import httpx

from server.services import credits, tencent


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
            return httpx.AsyncClient(transport=httpx.MockTransport(reply))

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

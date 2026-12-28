"""认证错误页只能证明这次请求未通过，不能把页面回显当作账号证据。"""
from __future__ import annotations

import json
import unittest
from unittest.mock import patch

import httpx

from server.services import credits, tencent, upstreamerrors


class AuthGatewayDocumentTest(unittest.IsolatedAsyncioTestCase):
    def test_html_rejection_requires_no_vendor_marker(self):
        for body in (
            '<html>Bad Gateway</html>',
            '\ufeff \r\n<HTML lang="en"><body>401 Unauthorized</body></HTML>',
            '<!DOCTYPE html><title>Sign in</title><form method="post"></form>',
            ' <!-- route -->\n<!-- edge --> <html>\nRefresh token revoked; 账号访问受限</html>',
            '<html>offline user session not found</html>',
            '<html><script>const e = {"code":12153}</script>access token expired</html>',
        ):
            for status in (401, 403):
                with self.subTest(status=status, body=body):
                    self.assertEqual(upstreamerrors.auth_signal(status, body.encode()),
                                     'auth_gateway_unavailable')

    def test_json_plain_text_and_non_auth_status_are_not_gateway_documents(self):
        for status, text, expected in (
            (401, '{"message":"<html>Bad Gateway</html>"}', 'auth_rejected'),
            (401, '"<html>Bad Gateway</html>"', 'auth_rejected'),
            (401, 'prefix <html>Bad Gateway</html>', 'auth_rejected'),
            (401, '<html-widget>APISIX</html-widget>', 'auth_rejected'),
            (401, 'access token revoked', 'token_revoked'),
            (401, '{"code":12153,"msg":"<html>Sign in</html>"}', 'session_dead'),
            (403, json.dumps({'code': 11140, 'msg': '检测到异常行为'}), 'account_restricted'),
            (200, '<html>Bad Gateway</html>', ''),
            (429, '<html>Bad Gateway</html>', ''),
            (503, '<html>Bad Gateway</html>', ''),
        ):
            with self.subTest(text=text, status=status):
                self.assertEqual(upstreamerrors.auth_signal(status, text, {'Content-Type': 'text/html'}),
                                 expected)

    def test_bearer_challenge_takes_precedence_over_html(self):
        for status in (401, 403):
            for header, expected in (
                ('Bearer error="invalid_token", error_description="revoked"', 'token_revoked'),
                ('Bearer error="invalid_token", error_description="expired"', 'token_expired'),
                ('Bearer error="invalid_token"', 'auth_rejected'),
                ('Basic error="invalid_token", error_description="revoked"', 'auth_gateway_unavailable'),
            ):
                with self.subTest(status=status, header=header):
                    self.assertEqual(upstreamerrors.auth_signal(
                        status, '<html>offline user session not found</html>', {'WWW-Authenticate': header},
                    ), expected)

    async def test_html_does_not_increment_billing_or_refresh_rejection_counters(self):
        auth = {'access_token': 'local-at', 'refresh_token': 'local-rt', 'uid': 'mock', 'realm': 'cn'}
        for status in (401, 403):
            calls = []

            def reply(request):
                calls.append(request.url.path)
                return httpx.Response(status, text='<html>private-marker access token revoked</html>',
                                      headers={'Retry-After': '123'})

            def client(*args, **kwargs):
                return httpx.AsyncClient(transport=httpx.MockTransport(reply))

            with self.subTest(status=status), patch.object(tencent, '_account_http_client', client), \
                    patch.object(tencent.config, 'http_client', client):
                ok, message, fields = await tencent.refresh_token(auth)
                self.assertFalse(ok)
                self.assertTrue(fields.get('refresh_transient'))
                self.assertEqual(fields['retry_after'], 123)
                self.assertFalse(fields.get('session_rejected'))
                self.assertNotIn('private-marker', message)
                ok, _, message, _ = await tencent.fetch_credits(auth)
                self.assertFalse(ok)
                self.assertIn('auth_gateway_unavailable', message)
                self.assertFalse(credits._is_upstream_401(message))
                self.assertNotIn('private-marker', message)
                self.assertEqual(len(calls), 2)

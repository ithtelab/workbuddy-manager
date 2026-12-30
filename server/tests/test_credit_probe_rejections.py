"""#629 余额预检与探测按同一错误节点识别拒绝，不传播服务端正文。"""
from __future__ import annotations

import unittest

import httpx

from server.services import tencent, upstreamerrors


class CreditProbeRejectionTest(unittest.TestCase):
    def test_confirmed_rejections_are_not_login_errors(self):
        for spelling in ('11-128', 11128):
            for status in (200, 400, 403):
                for message, expected in (
                    ('Illegal API invocation from an unapproved channel.', upstreamerrors.CHANNEL_CODE),
                    ('blocked by security policy', 'content_blocked'),
                    ('Request blocked', 'request_rejected'),
                ):
                    response = httpx.Response(status, json={
                        'error': {'code': spelling, 'message': message}, 'debug': 'private-marker',
                    }, headers={'Retry-After': '600'})
                    self.assertEqual(tencent._dispatch_rejection(response), (400, expected, '', None))
                    hint = tencent._probe_failure(status, response.text, response.headers)
                    self.assertIn(upstreamerrors.REQUEST_MESSAGES[expected], hint)
                    self.assertNotIn('private-marker', hint)

    def test_ambiguous_language_and_echo_do_not_trigger_channel_rejection(self):
        message = 'Illegal API invocation from an unapproved channel'
        for code, text in ((11128, 'unapproved channel'), ('11-128', 'Illegal API invocation'), (111280, message)):
            self.assertFalse(tencent._is_channel_check(code, text))
        self.assertTrue(tencent._is_channel_check('11-128', message))
        response = httpx.Response(400, json={'code': 11128, 'msg': 'unknown', 'debug': message})
        self.assertFalse(tencent._is_channel_check(11128, response.text))
        self.assertNotIn('渠道校验', tencent._probe_failure(400, response.text, {}))
        for status in (401, 429, 503):
            response = httpx.Response(status, json={'code': 11128, 'msg': message})
            self.assertEqual(tencent._dispatch_rejection(response)[0], status)

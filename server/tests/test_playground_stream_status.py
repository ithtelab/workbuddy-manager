"""测试台复用网关的流式终态、脱敏和用量记录。只使用内存响应。"""
import asyncio
import json
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import HTTPException

from server.routers import gateway, playground


SECRET = 'fixture-not-a-real-credential'
CONTENT = b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'


def frame(obj):
    return ('data: ' + json.dumps(obj, ensure_ascii=False) + '\n\n').encode()


class PlaygroundStreamStatusTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.request = SimpleNamespace(headers={}, is_disconnected=AsyncMock(return_value=False))
        self.client = SimpleNamespace(build_request=Mock(), send=AsyncMock(), aclose=AsyncMock())
        stack.enter_context(patch.object(playground.upstreamsvc, 'default_upstream',
                                         return_value={'base_url': 'https://fixture.invalid'}))
        stack.enter_context(patch.object(playground, 'client_ip', return_value='127.0.0.1'))
        stack.enter_context(patch.object(playground.upstreamtimeout, 'read_timeout_seconds', return_value=5))
        stack.enter_context(patch.object(playground.config, 'http_client', return_value=self.client))
        stack.enter_context(patch.object(gateway, '_upstream_headers', return_value={}))
        self.record = stack.enter_context(patch.object(gateway, '_record'))

    def upstream(self, *chunks, status=200, content_type='text/event-stream', observed=''):
        async def stream():
            for chunk in chunks:
                if isinstance(chunk, BaseException):
                    raise chunk
                yield chunk

        async def read():
            return b''.join([part async for part in stream()])

        self.resp = SimpleNamespace(
            status_code=status, headers={'content-type': content_type}, wb_stream_error=observed,
            aiter_bytes=stream, aread=read, aclose=AsyncMock(),
        )
        self.client.send.return_value = self.resp

    async def call(self, stream=True):
        body = playground.ChatIn(model='mock', messages=[{'role': 'user', 'content': 'hi'}], stream=stream)
        return await playground.chat(body, self.request, user={})

    def check_log(self, status):
        self.client.aclose.assert_awaited_once()
        if hasattr(self, 'resp'):
            self.resp.aclose.assert_awaited_once()
        self.record.assert_called_once()
        args = self.record.call_args.args
        self.assertIsNone(args[0])
        self.assertEqual(args[4], status)
        self.assertNotIn(SECRET, repr(self.record.call_args))
        return args[9]

    async def test_utf8_split_restriction_at_eof_preserves_bytes_and_usage(self):
        usage = frame({'usage': {'prompt_tokens': 9, 'completion_tokens': 3, 'credit': 0.25}})
        tail = frame({'error': {'code': 12153, 'message': '账号访问受限，您的账号因安全策略限制，当前无法访问'}}).rstrip()
        chunks = [CONTENT, usage, *(bytes([b]) for b in tail)]
        self.upstream(*chunks)
        response = await self.call()
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item async for item in response.body_iterator], chunks)
        detail = json.loads(self.check_log(503))
        self.assertEqual((detail['http_status'], detail['error']['code']), (200, 'account_restricted'))
        self.assertEqual(self.record.call_args.args[5:7], (9, 3))
        self.assertEqual(self.record.call_args.kwargs['usage']['credit'], 0.25)
        self.assertIsNotNone(self.record.call_args.kwargs['first_token'])

    async def test_late_rate_error_after_content_is_not_a_success(self):
        self.upstream(CONTENT, frame({'error': {'code': 6004}}), b'data: [DONE]\n\n')
        response = await self.call()
        self.assertEqual(len([part async for part in response.body_iterator]), 3)
        self.assertEqual(json.loads(self.check_log(429))['error']['code'], 'rate_limit_exceeded')

    async def test_model_busy_in_http_200_json_retains_wait(self):
        self.upstream(json.dumps({'code': 14003, 'displayMsg': {'zh': '模型繁忙，请稍后重试'},
                                  'requestId': SECRET, 'retry_policy': {'retry_after': 30}}).encode(),
                      content_type='application/json')
        response = await self.call()
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers['retry-after'], '30')
        self.assertNotIn(SECRET, response.body.decode())
        self.assertEqual(json.loads(response.body)['error']['reason'], 'model_busy')
        self.assertEqual(json.loads(self.check_log(429))['error']['retry_after'], 30)

    async def test_group_observation_survives_missing_error_frame(self):
        self.upstream(CONTENT, observed='token_revoked')
        response = await self.call()
        self.assertEqual([item async for item in response.body_iterator], [CONTENT])
        self.assertEqual(json.loads(self.check_log(503))['error']['code'], 'token_revoked')

    async def test_single_line_limit_does_not_rewrite_payload_or_log_contents(self):
        chunks = [b'data: ' + b'x' * 17, b'x' * 10, SECRET.encode(), b'\n\n']
        self.upstream(*chunks)
        with patch.object(playground, '_SSE_LINE_LIMIT', 32):
            response = await self.call()
            self.assertEqual([item async for item in response.body_iterator], chunks)
        self.assertIn('超限', self.check_log(502))

    async def test_many_small_lines_can_exceed_single_line_limit(self):
        chunk = CONTENT * 10 + frame({'usage': {'prompt_tokens': 'bad', 'completion_tokens': 4}})
        self.upstream(chunk)
        with patch.object(playground, '_SSE_LINE_LIMIT', 128):
            response = await self.call()
            self.assertEqual([item async for item in response.body_iterator], [chunk])
        self.assertIsNone(self.check_log(200))
        self.assertEqual(self.record.call_args.args[5:7], (0, 4))

    async def test_terminal_http_error_is_read_once_and_sanitized(self):
        self.upstream(json.dumps({'error': {'message': 'Authorization: Bearer ' + SECRET}}).encode(), status=429)
        self.resp.headers['retry-after'] = '75'
        response = await self.call()
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers['retry-after'], '75')
        self.assertNotIn(SECRET, response.body.decode())
        self.assertIn('redacted', self.check_log(429))

    async def test_nonstream_http_error_does_not_expose_credentials(self):
        self.upstream(json.dumps({'error': {'code': 'token_revoked', 'accessToken': SECRET}}).encode(),
                      status=503)
        response = await self.call(False)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(SECRET, response.body.decode())
        self.assertIn('token_revoked', self.check_log(503))

    async def test_nonstream_invalid_envelope_is_not_forwarded_with_private_fields(self):
        self.upstream(json.dumps({'success': False, 'debug': {'accessToken': SECRET}}).encode())
        with self.assertRaises(HTTPException) as caught:
            await self.call(False)
        self.assertEqual(caught.exception.status_code, 502)
        self.assertNotIn(SECRET, caught.exception.detail)
        self.check_log(502)

    async def test_reserve_refusal_does_not_need_account_backfill(self):
        self.upstream(json.dumps({'error': {'code': 'credit_reserve', 'account': SECRET}}).encode(), status=503)
        response = await self.call()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(SECRET, response.body.decode())
        self.check_log(503)
        self.assertFalse(self.record.call_args.kwargs['account_expected'])

    async def test_json_error_before_stream_is_not_forwarded_as_success(self):
        self.upstream(json.dumps({'error': {'code': 12153, 'message': 'Bearer ' + SECRET}}).encode(),
                      content_type='application/json; charset=utf-8')
        response = await self.call()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(SECRET, response.body.decode())
        self.assertIn('session_dead', self.check_log(503))

    async def test_nonstream_success_does_not_interpret_user_text_as_an_error(self):
        raw = json.dumps({'choices': [{'message': {'content': '12153 session dead'}}],
                          'usage': {'prompt_tokens': 6, 'completion_tokens': 2}}).encode()
        self.upstream(raw)
        self.assertEqual((await self.call(False)).body, raw)
        self.assertIsNone(self.check_log(200))
        self.assertEqual(self.record.call_args.args[5:7], (6, 2))

    async def test_connect_error_redacts_url_and_key(self):
        self.client.send.side_effect = httpx.ConnectError('https://user:' + SECRET + '@fixture.invalid')
        with self.assertRaises(HTTPException) as caught:
            await self.call(False)
        self.assertNotIn(SECRET, caught.exception.detail)
        self.assertIn('ConnectError', self.check_log(502))
        self.assertFalse(self.record.call_args.kwargs['account_expected'])

    async def test_nonstream_read_error_redacts_diagnostics(self):
        self.upstream(httpx.ReadError('Authorization: Bearer ' + SECRET))
        with self.assertRaises(HTTPException) as caught:
            await self.call(False)
        self.assertNotIn(SECRET, caught.exception.detail)
        self.check_log(502)

    async def test_upstream_read_failure_and_close_failure_still_record_once(self):
        self.upstream(CONTENT, httpx.ReadError('Bearer ' + SECRET))
        self.resp.aclose.side_effect = RuntimeError(SECRET)
        response = await self.call()
        with self.assertLogs(playground.logger, 'WARNING') as warnings:
            with self.assertRaises(RuntimeError) as caught:
                _ = [part async for part in response.body_iterator]
        self.assertNotIn(SECRET, str(caught.exception))
        self.assertNotIn(SECRET, str(warnings.output))
        self.assertIn('读取失败', self.check_log(502))

    async def test_explicit_disconnect_keeps_http_status(self):
        self.upstream(CONTENT, CONTENT)
        self.request.is_disconnected.side_effect = [False, True]
        response = await self.call()
        self.assertEqual([part async for part in response.body_iterator], [CONTENT])
        self.assertEqual(self.check_log(200), gateway.CLIENT_DISCONNECTED)

    async def test_stream_generator_close_still_records_disconnect(self):
        self.upstream(CONTENT, CONTENT)
        response = await self.call()
        self.assertEqual(await anext(response.body_iterator), CONTENT)
        await response.body_iterator.aclose()
        self.assertEqual(self.check_log(200), gateway.CLIENT_DISCONNECTED)

    async def test_stream_cancellation_is_not_swallowed(self):
        self.upstream(CONTENT, asyncio.CancelledError())
        response = await self.call()
        with self.assertRaises(asyncio.CancelledError):
            _ = [part async for part in response.body_iterator]
        self.assertEqual(self.check_log(200), gateway.CLIENT_DISCONNECTED)

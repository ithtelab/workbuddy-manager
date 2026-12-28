"""分组流式请求结束后，连接关闭异常或客户端断开都不能永久占用并发名额。"""
from __future__ import annotations

import unittest
from unittest import mock

import anyio

from server.services import grouppool


class _Stream:
    status_code = 200
    headers = {'content-type': 'text/event-stream'}

    def __init__(self):
        self.closed = 0

    async def aiter_bytes(self):
        yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
        await anyio.sleep_forever()

    async def aclose(self):
        await anyio.sleep(0)
        self.closed += 1


class _Client:
    def __init__(self, *, fail_close: bool):
        self.stream = _Stream()
        self.closed = 0
        self.fail_close = fail_close

    def build_request(self, *args, **kwargs):
        return object()

    async def send(self, *args, **kwargs):
        return self.stream

    async def aclose(self):
        await anyio.sleep(0)
        self.closed += 1
        if self.fail_close:
            raise OSError('transport closed')


class GroupStreamCleanupTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        grouppool.reset_state()
        self.addCleanup(grouppool.reset_state)
        account = {'uid': 'a', 'realm': 'cn', 'expires_at': 0, 'access_token': 'test',
                   'pick_weight': 1, 'refresh_token': ''}
        upstream = {'id': 7, 'auth_dir': 'unused'}
        self.pool = grouppool.GroupPoolClient(upstream)
        self.runtime = grouppool._runtime_for(grouppool._group_key(upstream), 'a')
        for patch in (
            mock.patch.object(grouppool, '_load_group_accounts', return_value=[account]),
            mock.patch.object(grouppool, '_account_paused', return_value=False),
            mock.patch.object(grouppool.tencent, 'build_chat_headers_for_account',
                              return_value=('cn', 'https://upstream.invalid', {})),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    async def _request(self, client):
        body = {'model': 'chat', 'messages': [{'role': 'user', 'content': 'hi'}]}
        with mock.patch.object(self.pool, '_open_account_client', return_value=client):
            return await self.pool._handle_chat(body, {}, want_stream=True)

    async def test_fragmented_first_error_is_not_a_successful_response(self):
        client = _Client(fail_close=False)
        wire = 'data: {"error":{"code":11133,"message":"工具参数格式错误"}}\r\n\r\n'.encode()

        async def chunks():
            for byte in wire:
                yield bytes([byte])

        client.stream.aiter_bytes = chunks
        response = await self._request(client)
        try:
            self.assertEqual(response.status_code, 400, response.text)
            self.assertEqual(response.json()['error']['code'], '11133')
            self.assertEqual(response.json()['error']['message'], '工具参数格式错误')
        finally:
            await response.aclose()
        self.assertEqual((client.stream.closed, client.closed), (1, 1))
        self.assertEqual((self.runtime.in_flight, self.runtime.err_total), (0, 0))

    async def test_fragmented_success_keeps_exact_bytes_and_heartbeat_is_immediate(self):
        for prefix in (b'', b': ping\n\n'):
            client = _Client(fail_close=False)
            body = 'data: {"choices":[{"delta":{"content":"测试"}}]}\n\ndata: [DONE]\n\n'.encode()
            resume = anyio.Event()

            async def chunks():
                if prefix:
                    yield prefix
                    await resume.wait()
                yield body[:3]
                yield body[3:]

            client.stream.aiter_bytes = chunks
            with anyio.fail_after(2):
                response = await self._request(client)
                try:
                    self.assertEqual(response.status_code, 200)
                    iterator = response.aiter_bytes()
                    received = await anext(iterator)
                    if prefix:
                        self.assertEqual(received, prefix)
                        resume.set()
                    received += b''.join([chunk async for chunk in iterator])
                    self.assertEqual(received, prefix + body)
                finally:
                    await response.aclose()
            self.assertEqual((client.stream.closed, client.closed), (1, 1))

    async def test_cancel_during_partial_line_closes_transport(self):
        client = _Client(fail_close=False)
        with anyio.CancelScope() as scope:
            async def chunks():
                yield b'data: {"error":'
                scope.cancel()
                await anyio.sleep_forever()

            client.stream.aiter_bytes = chunks
            await self._request(client)
        self.assertTrue(scope.cancel_called)
        self.assertEqual((client.stream.closed, client.closed), (1, 1))
        self.assertEqual((self.runtime.in_flight, self.runtime.err_total), (0, 0))

    async def test_business_error_after_heartbeat_or_output_is_not_success(self):
        for prefix in (b': heartbeat\n\n', b'event: error\n',
                       b'data: {"choices":[{"delta":{"content":"test"}}]}\n\n'):
            with self.subTest(prefix=prefix):
                self.runtime.model_blocks.clear()
                self.runtime.err_total = 0
                client = _Client(fail_close=False)
                event = b'data: {"error":{"code":6004,"message":"too many requests"}}\n\n'

                async def chunks():
                    yield prefix
                    for byte in event:
                        yield bytes([byte])
                    yield b'data: [DONE]\n\n'

                client.stream.aiter_bytes = chunks
                response = await self._request(client)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(await response.aread(), prefix + event + b'data: [DONE]\n\n')
                self.assertEqual(self.runtime.success_count, 0)
                self.assertEqual(self.runtime.err_total, 1)
                self.assertIn('chat', self.runtime.model_blocks)
                self.assertIn('6004', response.wb_stream_error)
                self.assertEqual(self.runtime.in_flight, 0)
                self.assertEqual((client.stream.closed, client.closed), (1, 1))

    async def test_stream_started_before_relogin_does_not_update_new_generation(self):
        for tail in (b'data: [DONE]\n\n', b'data: {"error":{"code":"token_revoked"}}\n\n'):
            client = _Client(fail_close=False)

            async def chunks():
                yield b': heartbeat\n\n'
                grouppool.clear_local_relogin(self.pool.upstream, 'a')
                self.runtime.consecutive_fails = 2
                yield tail

            client.stream.aiter_bytes = chunks
            response = await self._request(client)
            self.assertEqual(await response.aread(), b': heartbeat\n\n' + tail)
            self.assertEqual(self.runtime.consecutive_fails, 2)
            self.assertFalse(self.runtime.disabled)
            self.assertEqual((self.runtime.err_total, self.runtime.success_count, self.runtime.in_flight), (0, 0, 0))

    async def test_prefetch_is_bounded_and_does_not_drop_the_overflow(self):
        prefix = b'data: '
        body = b'x' * 65536

        async def chunks():
            yield prefix
            yield body
            await anyio.sleep_forever()

        with anyio.fail_after(2):
            self.assertEqual(await grouppool._read_initial_data(chunks()), prefix + body)

    async def test_partial_line_has_a_deadline(self):
        async def chunks():
            yield b'data: {'
            await anyio.sleep_forever()

        with mock.patch.object(grouppool, '_MAX_REQUEST_SECONDS', 0):
            with self.assertRaises(TimeoutError):
                await grouppool._read_initial_data(chunks())

    async def test_disconnect_does_not_exhaust_group(self):
        clients = []
        for _ in range(grouppool._MAX_IN_FLIGHT_PER_ACCOUNT + 1):
            client = _Client(fail_close=False)
            clients.append(client)
            response = await self._request(client)
            self.assertEqual(response.status_code, 200, response.text)
            with anyio.CancelScope() as scope:
                async for _ in response.aiter_bytes():
                    scope.cancel()
            self.assertTrue(scope.cancel_called)
            await response.aclose()  # 与网关的 finally 一致，重复收尾不能重复扣减
        self.assertEqual(self.runtime.in_flight, 0)
        for client in clients:
            self.assertEqual((client.stream.closed, client.closed), (1, 1))

    async def test_close_failure_still_releases_exactly_one_slot(self):
        first = await self._request(_Client(fail_close=True))
        second = await self._request(_Client(fail_close=False))
        self.assertEqual(self.runtime.in_flight, 2)
        with self.assertLogs(grouppool.logger, level='WARNING') as output:
            await first.aclose()
            await first.aclose()
        self.assertEqual(len(output.records), 1)
        self.assertNotIn('transport closed', output.output[0])
        self.assertEqual(self.runtime.in_flight, 1)
        await second.aclose()
        self.assertEqual(self.runtime.in_flight, 0)

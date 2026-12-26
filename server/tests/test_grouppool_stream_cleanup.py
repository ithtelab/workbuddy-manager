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

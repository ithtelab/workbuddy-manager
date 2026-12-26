"""只使用模拟上游，验证公共接口和测试台视频下载在取消与断开下的资源归还。"""
from __future__ import annotations

import asyncio
from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from starlette.requests import ClientDisconnect  # noqa: E402

from server import config, db  # noqa: E402
from server.routers import gateway, media, studio  # noqa: E402


def _source(*chunks, status=200, mime='video/mp4'):
    async def body():
        for chunk in chunks:
            if isinstance(chunk, BaseException):
                raise chunk
            yield chunk

    return SimpleNamespace(status_code=status, headers={'content-type': mime},
                           aiter_bytes=body, aclose=mock.AsyncMock())


class VideoDownloadCleanupTest(unittest.IsolatedAsyncioTestCase):
    @contextmanager
    def _scenario(self, is_studio):
        with ExitStack() as patches:
            def patch(obj, name, *args, **kwargs):
                return patches.enter_context(mock.patch.object(obj, name, *args, **kwargs))

            slots = patch(media, '_media_slots', media._MediaSlots())
            patch(media, 'MEDIA_GLOBAL_CONCURRENCY', 2)
            patch(media, 'MEDIA_KEY_CONCURRENCY', 2)
            patch(media, 'VIDEO_CONTENT_MAX_BYTES', 1024)
            key_id = None if is_studio else 17
            # 预留同一密钥的另一个请求，避免计数下限 0 掩盖重复释放。
            self.assertTrue(slots.acquire(key_id))
            upstream = {'base_url': 'https://upstream.invalid'}
            patch(media, '_authorize_video_read', return_value=({'id': 17}, 'local', None))
            patch(media, '_video_task_upstream', return_value=(upstream, None))
            patch(studio, '_upstream', return_value=upstream)
            patch(studio, 'client_ip', return_value='local')
            patch(gateway, '_upstream_headers', return_value={})
            patch(media.upstreamtimeout, 'read_timeout_seconds', return_value=30)
            self.warning = patch(media.logger, 'warning')
            self.settled = patch(db, 'studio_video_log_settled' if is_studio else 'video_task_settled',
                                 return_value=False)
            self.settle = (patch(db, 'settle_studio_video_log') if is_studio
                           else patch(media, '_settle_video'))
            self.note_error = (patch(studio, '_note_studio_video_error') if is_studio
                               else patch(media, '_note_video_error'))
            self.request = SimpleNamespace(headers={}, receive=asyncio.Event().wait,
                                           is_disconnected=mock.AsyncMock(return_value=False))
            self.query = _source(b'{}', mime='application/json')
            self.content = _source(b'one', b'two')
            self.client = SimpleNamespace(build_request=mock.Mock(),
                                          send=mock.AsyncMock(side_effect=[self.query, self.content]),
                                          aclose=mock.AsyncMock())
            self.factory = (patch(config, 'http_client', return_value=self.client) if is_studio
                            else patch(media.grouppool, 'upstream_client', return_value=self.client))

            async def open_download():
                if is_studio:
                    return await studio.studio_video_content('mine', self.request, user={})
                return await media._proxy_video_content(self.request, 'mine')

            yield open_download
            self.assertEqual(slots.total, 1)
            self.assertEqual(slots.by_key, {} if is_studio else {17: 1})
            self.assertTrue(slots.acquire(key_id), '释放后下一次下载必须能进入')
            if not self.factory.side_effect:
                self.client.aclose.assert_awaited_once()
            self.assertNotIn('sensitive', str(self.warning.call_args_list))

    async def test_setup_errors_keep_public_diagnostics_and_original_receipt(self):
        for is_studio in (False, True):
            for stage in ('factory', 'preflight_mismatch', 'send'):
                with self.subTest(studio=is_studio, stage=stage), self._scenario(is_studio) as download:
                    self.client.aclose.side_effect = OSError('sensitive close')
                    expected = 'upstream_unavailable'
                    if stage == 'factory':
                        self.factory.side_effect = OSError('sensitive proxy')
                    elif stage == 'preflight_mismatch':
                        self.query.aiter_bytes = _source(b'{"task_id":"sensitive"}').aiter_bytes
                        self.query.aclose.side_effect = OSError('sensitive close')
                        expected = 'video_task_mismatch'
                    else:
                        self.client.send.side_effect = [self.query, OSError('sensitive URL')]
                    response = await download()
                    self.assertEqual(response.status_code, 502)
                    self.assertEqual(json.loads(response.body)['error']['code'], expected)
                    self.assertNotIn(b'sensitive', response.body)
                    self.assertEqual(self.client.send.await_count,
                                     {'factory': 0, 'preflight_mismatch': 1, 'send': 2}[stage])
                    self.settle.assert_not_called()

    async def test_cancellation_propagates_at_each_setup_boundary(self):
        for is_studio in (False, True):
            for stage in ('preflight', 'send', 'error_body', 'close_response', 'close_client'):
                with self.subTest(studio=is_studio, stage=stage), self._scenario(is_studio) as download:
                    cancelled = asyncio.CancelledError()
                    if stage == 'preflight':
                        self.query.aiter_bytes = _source(cancelled).aiter_bytes
                        self.query.aclose.side_effect = OSError('sensitive')
                    elif stage == 'send':
                        self.client.send.side_effect = [self.query, cancelled]
                    elif stage == 'error_body':
                        self.content.status_code = 409
                        self.content.aiter_bytes = _source(cancelled).aiter_bytes
                    else:
                        self.content.headers['content-type'] = 'text/html'
                        source = self.content if stage == 'close_response' else self.client
                        source.aclose.side_effect = cancelled
                    with self.assertRaises(asyncio.CancelledError):
                        await download()
                    self.query.aclose.assert_awaited_once()
                    if stage not in ('preflight', 'send'):
                        self.content.aclose.assert_awaited_once()
                    self.settle.assert_not_called()

    async def test_early_return_survives_failing_response_and_client_close(self):
        for is_studio in (False, True):
            for reason in ('invalid_video_content', 'video_too_large', 'video_task_mismatch', 'not_ready'):
                with self.subTest(studio=is_studio, reason=reason), self._scenario(is_studio) as download:
                    self.content.aclose.side_effect = OSError('sensitive response')
                    self.client.aclose.side_effect = OSError('sensitive client')
                    if reason == 'invalid_video_content':
                        self.content.headers['content-type'] = 'text/html'
                    elif reason == 'video_too_large':
                        self.content.headers['content-length'] = str(media.VIDEO_CONTENT_MAX_BYTES + 1)
                    else:
                        self.content.status_code = 409
                        raw = (b'{"task_id":"sensitive"}' if reason == 'video_task_mismatch'
                               else b'{"error":{"code":"not_ready"}}')
                        self.content.aiter_bytes = _source(raw).aiter_bytes
                    response = await download()
                    self.assertEqual(response.status_code, 409 if reason == 'not_ready' else 502)
                    self.assertEqual(json.loads(response.body)['error']['code'], reason)
                    self.assertNotIn(b'sensitive', response.body)
                    self.content.aclose.assert_awaited_once()
                    self.settle.assert_not_called()

    async def test_stalled_close_cannot_keep_a_slot_forever(self):
        for is_studio in (False, True):
            with self.subTest(studio=is_studio), self._scenario(is_studio) as download:
                self.content.headers['content-type'] = 'text/html'
                self.content.aclose.side_effect = asyncio.Event().wait
                self.client.aclose.side_effect = asyncio.Event().wait
                with mock.patch.object(media, '_VIDEO_CLOSE_TIMEOUT_SECONDS', 0.01):
                    response = await asyncio.wait_for(download(), timeout=2)
                self.assertEqual(json.loads(response.body)['error']['code'], 'invalid_video_content')
                self.content.aclose.assert_awaited_once()
                self.assertEqual(self.warning.call_count, 2)

    async def test_socket_failure_before_or_after_first_chunk(self):
        for is_studio in (False, True):
            for failure in ('http.response.start', 'http.response.body'):
                with self.subTest(studio=is_studio, failure=failure), self._scenario(is_studio) as download:
                    async def send(message):
                        if message['type'] == failure:
                            raise OSError('disconnected')

                    response = await download()
                    self.assertEqual(media._media_slots.total, 2)
                    with self.assertRaises(ClientDisconnect):
                        await response({'type': 'http', 'asgi': {'spec_version': '2.4'}}, mock.AsyncMock(), send)
                    self.content.aclose.assert_awaited_once()
                    # 框架随后再关闭挂在 yield 的生成器也不能重复释放。
                    await response.body_iterator.aclose()
                    self.content.aclose.assert_awaited_once()
                    self.settle.assert_not_called()

    async def test_disconnect_while_waiting_for_preflight_or_content_headers(self):
        for is_studio in (False, True):
            for stage in ('preflight', 'headers'):
                with self.subTest(studio=is_studio, stage=stage), self._scenario(is_studio) as download:
                    waiting = asyncio.Event()

                    async def receive():
                        await waiting.wait()
                        return {'type': 'http.disconnect'}

                    async def upstream(*args, **kwargs):
                        if self.client.send.await_count == 1:
                            return self.query
                        waiting.set()
                        await asyncio.Event().wait()

                    async def query_body():
                        waiting.set()
                        await asyncio.Event().wait()
                        yield b'{}'

                    self.request.receive = receive
                    if stage == 'preflight':
                        self.query.aiter_bytes = query_body
                    self.client.send.side_effect = upstream
                    response = await asyncio.wait_for(download(), timeout=2)
                    self.assertEqual(response.status_code, 499)
                    self.assertEqual(self.client.send.await_count, 1 if stage == 'preflight' else 2)
                    self.query.aclose.assert_awaited_once()
                    self.settle.assert_not_called()

    async def test_asgi_disconnect_shields_async_cleanup(self):
        for is_studio in (False, True):
            with self.subTest(studio=is_studio), self._scenario(is_studio) as download:
                streaming = asyncio.Event()
                closed = []

                async def body():
                    yield b'first'
                    streaming.set()
                    await asyncio.Event().wait()

                async def receive():
                    await streaming.wait()
                    return {'type': 'http.disconnect'}

                async def close():
                    await asyncio.sleep(0)
                    closed.append(True)

                self.content.aiter_bytes = body
                self.content.aclose.side_effect = close
                self.client.aclose.side_effect = close
                response = await download()
                await asyncio.wait_for(response({'type': 'http', 'asgi': {'spec_version': '2.3'}}, receive,
                                                mock.AsyncMock()), timeout=2)
                self.assertEqual(len(closed), 2)
                self.content.aclose.assert_awaited_once()
                self.settle.assert_not_called()

    async def test_only_complete_download_can_settle_once(self):
        for is_studio in (False, True):
            for mode in ('complete', 'settled_during_preflight', 'disconnect', 'partial'):
                with self.subTest(studio=is_studio, mode=mode), self._scenario(is_studio) as download:
                    if mode == 'settled_during_preflight':
                        self.settled.side_effect = [False, True]
                    self.request.is_disconnected.return_value = mode == 'disconnect'
                    self.content.aclose.side_effect = OSError('sensitive close')
                    self.client.aclose.side_effect = OSError('sensitive close')
                    response = await download()
                    if mode == 'partial':
                        self.assertEqual(await anext(response.body_iterator), b'one')
                        await response.body_iterator.aclose()
                    else:
                        chunks = [chunk async for chunk in response.body_iterator]
                        self.assertEqual(chunks, [] if mode == 'disconnect' else [b'one', b'two'])
                    self.content.aclose.assert_awaited_once()
                    self.assertEqual(self.settle.call_count, int(mode == 'complete'))

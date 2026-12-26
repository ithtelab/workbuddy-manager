"""媒体安全修复的离线回归测试。

全部上游调用都走 httpx.MockTransport；不访问真实上游或付费接口。
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from fastapi.testclient import TestClient  # noqa: E402

from server import config, db, keysvc, security  # noqa: E402
from server.routers import gateway, media  # noqa: E402


class _ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


class MediaSecurityHardeningTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self._orig = (config.DB_PATH, config.USERS_FILE, config.STATIC_DIR,
                      config.WB2API_BASE, config.UPSTREAM_CONFIG)
        config.DB_PATH = root / 'manager.db'
        config.USERS_FILE = root / 'users.json'
        config.STATIC_DIR = root / 'no-static'
        config.WB2API_BASE = 'http://default.upstream:7863'
        config.UPSTREAM_CONFIG = root / 'config.json'
        config.UPSTREAM_CONFIG.write_text('{}', encoding='utf-8')
        security.save_users({'secret': 'S' * 64, 'users': [], 'api_keys': []})
        db._conn = None
        db.connect()
        self.addCleanup(self._close_db)
        gateway._rate.clear()
        media._media_slots.total = 0
        media._media_slots.by_key.clear()
        self.key = keysvc.create_key('media-security')
        self.headers = {'Authorization': f'Bearer {self.key["key"]}'}
        from server.main import app
        self.client = TestClient(app)

    def _close_db(self) -> None:
        media._media_slots.total = 0
        media._media_slots.by_key.clear()
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH, config.USERS_FILE, config.STATIC_DIR, config.WB2API_BASE, config.UPSTREAM_CONFIG = self._orig
        gateway._rate.clear()
        try:
            self._tmp.cleanup()
        except PermissionError:
            pass

    def _upstream(self, handler):
        def factory(*args, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return mock.patch.object(config, 'http_client', side_effect=factory)

    def test_missing_invalid_and_disabled_keys_rejected_before_body_read(self) -> None:
        disabled = keysvc.create_key('disabled')
        keysvc.update_key(disabled['id'], {'enabled': False})
        with mock.patch.object(media, '_read_body', side_effect=AssertionError('body 不应被读取')) as read:
            for path in ('/v1/images/generations', '/v1/images/edits', '/v1/videos',
                         '/v1/videos/generations', '/v1/videos/tasks'):
                for headers, want in (({}, 401),
                                      ({'Authorization': 'Bearer bad-token'}, 401),
                                      ({'Authorization': f'Bearer {disabled["key"]}'}, 403)):
                    with self.subTest(path=path, headers=headers):
                        response = self.client.post(path, headers=headers, json={'model': 'x'})
                        self.assertEqual(response.status_code, want, response.text)
        read.assert_not_called()

    def test_two_phase_auth_counts_rate_limit_once(self) -> None:
        hits: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            hits.append(request)
            return httpx.Response(200, json={'data': []})

        with mock.patch.object(gateway, '_rate_limited', wraps=gateway._rate_limited) as limited, \
                self._upstream(handler):
            response = self.client.post('/v1/images/generations', headers=self.headers,
                                        json={'model': 'cn:hunyuan-image-alpha', 'prompt': 'x'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(limited.call_count, 1, '模型解析后不能二次计限流')
        self.assertEqual(len(hits), 1)

    def test_image_response_is_parsed_once_and_actual_bytes_are_capped(self) -> None:
        class FakeResponse:
            status_code = 200
            headers: dict = {}

            async def aiter_bytes(self):
                yield b'{"data": ['
                yield b'"abc"]}'

            def json(self):  # noqa: ANN201
                raise AssertionError('不允许再调用 resp.json()')

        payload, raw = asyncio.run(media._read_response_payload(FakeResponse(), 1024))
        self.assertEqual(payload, {'data': ['abc']})
        self.assertEqual(raw, b'{"data": ["abc"]}')
        stream = _ChunkStream([b'{"data": ["', b'x' * 100, b'"]}'])

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={'content-type': 'application/json'}, stream=stream)

        with mock.patch.object(media, 'IMAGE_RESPONSE_MAX_BYTES', 32), self._upstream(handler):
            response = self.client.post('/v1/images/generations', headers=self.headers,
                                        json={'model': 'cn:hunyuan-image-alpha', 'prompt': 'x'})
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(response.json()['error']['code'], 'upstream_response_too_large')
        self.assertTrue(stream.closed)

    def test_global_and_per_key_media_concurrency_limits(self) -> None:
        hits: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            hits.append(request)
            return httpx.Response(200, json={'data': []})

        with mock.patch.object(media, 'MEDIA_GLOBAL_CONCURRENCY', 1), self._upstream(handler):
            self.assertIsNone(media._acquire_media_slot(self.key['id']))
            try:
                response = self.client.post('/v1/images/generations', headers=self.headers,
                                            json={'model': 'cn:hunyuan-image-alpha', 'prompt': 'x'})
                self.assertEqual(response.status_code, 429, response.text)
                self.assertEqual(response.json()['error']['code'], 'media_concurrency_limited')
            finally:
                media._media_slots.release(self.key['id'])
        self.assertEqual(hits, [])

        other = keysvc.create_key('other')
        with mock.patch.object(media, 'MEDIA_GLOBAL_CONCURRENCY', 0), \
                mock.patch.object(media, 'MEDIA_KEY_CONCURRENCY', 1), self._upstream(handler):
            self.assertIsNone(media._acquire_media_slot(self.key['id']))
            try:
                denied = self.client.post('/v1/images/generations', headers=self.headers,
                                          json={'model': 'cn:hunyuan-image-alpha', 'prompt': 'x'})
                allowed = self.client.post('/v1/images/generations',
                                           headers={'Authorization': f'Bearer {other["key"]}'},
                                           json={'model': 'cn:hunyuan-image-alpha', 'prompt': 'x'})
            finally:
                media._media_slots.release(self.key['id'])
        self.assertEqual(denied.status_code, 429, denied.text)
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertEqual(len(hits), 1)

    def test_media_slot_limits_concurrent_large_body_reads(self) -> None:
        """第一个请求正在读 body 时，第二个大 body 必须在读之前被槽位拒绝。"""
        original_read = media._read_body
        paths = (
            ('/v1/images/generations', {'model': 'cn:hunyuan-image-alpha', 'prompt': 'x'}),
            ('/v1/images/edits', {'model': 'cn:hunyuan-image-alpha', 'prompt': 'x'}),
            ('/v1/videos', {'model': 'cn:minimax-video-h3', 'prompt': 'x'}),
            ('/v1/videos/generations', {'model': 'cn:minimax-video-h3', 'prompt': 'x'}),
            ('/v1/videos/tasks', {'task_id': 'not-owned'}),
        )
        large_body = b'x' * (2 * 1024 * 1024)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={'data': []})

        for path, first_body in paths:
            with self.subTest(path=path):
                entered = threading.Event()
                release = threading.Event()
                calls = 0
                guard = threading.Lock()

                async def blocking_read(*args, **kwargs):
                    nonlocal calls
                    with guard:
                        calls += 1
                        first = calls == 1
                    if first:
                        entered.set()
                        await asyncio.to_thread(release.wait, 5)
                    return await original_read(*args, **kwargs)

                with mock.patch.object(media, 'MEDIA_GLOBAL_CONCURRENCY', 1), \
                        mock.patch.object(media, '_read_body', side_effect=blocking_read), \
                        self._upstream(handler), ThreadPoolExecutor(max_workers=2) as pool:
                    first = pool.submit(self.client.post, path, headers=self.headers, json=first_body)
                    try:
                        self.assertTrue(entered.wait(2), '第一个请求应已进入 body 读取')
                        second = pool.submit(
                            self.client.post, path, content=large_body,
                            headers={**self.headers, 'Content-Type': 'application/json'},
                        )
                        response = second.result(timeout=2)
                        self.assertEqual(response.status_code, 429, response.text)
                        self.assertEqual(response.json()['error']['code'], 'media_concurrency_limited')
                    finally:
                        release.set()
                    self.assertEqual(first.result(timeout=3).status_code, 200 if path != '/v1/videos/tasks' else 404)
                self.assertEqual(calls, 1, '被槽位拒绝的请求不能读取大 body')
                self.assertEqual(media._media_slots.total, 0, '请求结束后必须释放槽位')

    def test_media_slot_released_on_all_body_parse_and_exception_paths(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={'data': []})

        with self._upstream(handler):
            for path in ('/v1/images/generations', '/v1/images/edits', '/v1/videos',
                         '/v1/videos/generations', '/v1/videos/tasks'):
                with self.subTest(path=path, kind='invalid_json'):
                    response = self.client.post(path, content=b'{bad',
                                                headers={**self.headers, 'Content-Type': 'application/json'})
                    self.assertEqual(response.status_code, 400, response.text)
                    self.assertEqual(media._media_slots.total, 0)
                with self.subTest(path=path, kind='read_exception'):
                    with mock.patch.object(media, '_read_body', side_effect=RuntimeError('read failed')):
                        with self.assertRaises(RuntimeError):
                            self.client.post(path, headers=self.headers, json={'model': 'x'})
                    self.assertEqual(media._media_slots.total, 0)
            valid = self.client.post('/v1/images/generations', headers=self.headers,
                                     json={'model': 'cn:hunyuan-image-alpha', 'prompt': 'x'})
            self.assertEqual(valid.status_code, 200, valid.text)

        with mock.patch.object(db, 'reserve_video_task', side_effect=RuntimeError('reserve failed')), \
                self._upstream(handler):
            response = self.client.post('/v1/videos', headers=self.headers,
                                        json={'model': 'cn:minimax-video-h3', 'prompt': 'x'})
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(media._media_slots.total, 0)

    def test_multipart_model_mapping_is_rejected_before_upstream(self) -> None:
        db.set_setting('model_map', {'cn:alias-edit': 'cn:real-edit'})
        boundary = '----MappingBoundary'
        raw = (f'--{boundary}\r\nContent-Disposition: form-data; name="model"\r\n\r\n'
               'cn:alias-edit\r\n'
               f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="x.png"\r\n'
               'Content-Type: image/png\r\n\r\nAA\r\n'
               f'--{boundary}--\r\n').encode()
        hits: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            hits.append(request)
            return httpx.Response(200, json={'data': []})

        with self._upstream(handler):
            response = self.client.post('/v1/images/edits', content=raw,
                                        headers={**self.headers,
                                                 'Content-Type': f'multipart/form-data; boundary={boundary}'})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()['error']['code'], 'model_mapping_requires_json')
        self.assertEqual(hits, [])

    def test_atomic_reservation_cap_blocks_concurrent_submissions(self) -> None:
        now = int(time.time())

        def reserve(i: int) -> str:
            return db.reserve_video_task(reservation_id=f'r-{i}', key_id=self.key['id'],
                                         max_pending=2, ts=now, model='m')

        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(reserve, range(24)))
        self.assertEqual(results.count('ok'), 2)
        self.assertEqual(results.count('task_limit'), 22)
        self.assertEqual(db.query_one('SELECT reserved_video_tokens FROM api_keys')['reserved_video_tokens'], 2)
        for i, result in enumerate(results):
            if result == 'ok':
                db.release_video_reservation(f'r-{i}', self.key['id'], error='test cleanup')
        self.assertEqual(db.query_one('SELECT reserved_video_tokens FROM api_keys')['reserved_video_tokens'], 0)

    def test_due_video_tasks_rotates_past_stuck_pending(self) -> None:
        """最早的 pending 任务不能长期占住每轮配额，后面任务必须能轮到。"""
        for i in range(30):
            db.execute(
                "INSERT INTO request_logs (ts, key_id, protocol, task_id, settled, task_status) "
                "VALUES (?, ?, 'video', ?, 0, 'queued')",
                (1000 + i, self.key['id'], f'stuck-{i}'))
        first = db.due_video_tasks(now=2000, ttl=86400, limit=25)
        first_ids = {r['task_id'] for r in first if r['task_id']}
        self.assertEqual(len(first_ids), 25)
        second = db.due_video_tasks(now=2000, ttl=86400, limit=25)
        second_ids = {r['task_id'] for r in second if r['task_id']}
        self.assertEqual(len(second_ids - first_ids), 5, '第二轮应轮到未被查询的任务')
        self.assertEqual(len(first_ids | second_ids), 30)

    def test_due_video_slots_rotate_too(self) -> None:
        for i in range(30):
            db.execute(
                'INSERT INTO video_task_reservations (id, key_id, ts, settled, submit_deadline) '
                'VALUES (?, ?, ?, 0, 0)',
                (f'slot-{i}', self.key['id'], 1000 + i))
        first = db.due_video_tasks(now=2000, ttl=86400, limit=25)
        first_ids = {r['id'] for r in first if not r['task_id']}
        self.assertEqual(len(first_ids), 25)
        second = db.due_video_tasks(now=2000, ttl=86400, limit=25)
        second_ids = {r['id'] for r in second if not r['task_id']}
        self.assertEqual(len(second_ids - first_ids), 5)
        self.assertEqual(len(first_ids | second_ids), 30)

    def test_background_reconciliation_settles_abandoned_task(self) -> None:
        state = {'n': 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == 'POST':
                state['n'] += 1
                return httpx.Response(200, json={'id': f'abandoned-{state["n"]}', 'status': 'queued'})
            return httpx.Response(200, json={
                'id': 'abandoned-1', 'status': 'completed',
                'usage': {'output_video_tokens': 200, 'credit': 1.5},
            })

        with self._upstream(handler):
            submitted = self.client.post('/v1/videos', headers=self.headers,
                                         json={'model': 'cn:minimax-video-h3', 'prompt': 'x'})
            self.assertEqual(submitted.status_code, 200, submitted.text)
            db.execute('UPDATE request_logs SET ts = ? WHERE task_id = ?',
                       (int(time.time()) - 10, 'abandoned-1'))
            handled = asyncio.run(media.reconcile_video_tasks_once())
        self.assertGreaterEqual(handled, 1)
        row = db.query_one('SELECT * FROM request_logs WHERE task_id = ?', ('abandoned-1',))
        self.assertEqual(row['settled'], 1)
        self.assertEqual(row['task_status'], 'completed')
        self.assertEqual(row['completion_tokens'], 200)
        self.assertAlmostEqual(row['credit'], 1.5)
        self.assertEqual(db.query_one('SELECT reserved_video_tokens FROM api_keys')['reserved_video_tokens'], 0)

    def test_timeout_and_failed_tasks_release_reservation(self) -> None:
        state = {'n': 0, 'fail_query': False}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == 'POST':
                state['n'] += 1
                return httpx.Response(200, json={'id': f'ttl-{state["n"]}', 'status': 'queued'})
            if state['fail_query']:
                return httpx.Response(200, json={'id': 'ttl-2', 'status': 'failed',
                                                 'error': {'message': 'render failed'}})
            return httpx.Response(200, json={'id': 'ttl-1', 'status': 'queued'})

        with self._upstream(handler):
            first = self.client.post('/v1/videos', headers=self.headers,
                                     json={'model': 'cn:minimax-video-h3', 'prompt': 'x'})
            self.assertEqual(first.status_code, 200, first.text)
            db.execute('UPDATE request_logs SET ts = ? WHERE task_id = ?',
                       (int(time.time()) - 120, 'ttl-1'))
            with mock.patch.object(media, 'VIDEO_TASK_TTL_SECONDS', 60):
                asyncio.run(media.reconcile_video_tasks_once())
            row = db.query_one('SELECT * FROM request_logs WHERE task_id = ?', ('ttl-1',))
            self.assertEqual((row['settled'], row['task_status']), (1, 'expired'))
            self.assertEqual(db.query_one('SELECT reserved_video_tokens FROM api_keys')['reserved_video_tokens'], 0)

            state['fail_query'] = True
            second = self.client.post('/v1/videos', headers=self.headers,
                                      json={'model': 'cn:minimax-video-h3', 'prompt': 'x'})
            self.assertEqual(second.status_code, 200, second.text)
            asyncio.run(media.reconcile_video_tasks_once())
            row = db.query_one('SELECT * FROM request_logs WHERE task_id = ?', ('ttl-2',))
            self.assertEqual((row['settled'], row['task_status']), (1, 'failed'))
            self.assertEqual(db.query_one('SELECT reserved_video_tokens FROM api_keys')['reserved_video_tokens'], 0)

    def test_submit_network_failure_releases_reservation(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError('failed https://user:proxy-private@proxy.internal', request=request)

        with self._upstream(handler):
            response = self.client.post('/v1/videos', headers=self.headers,
                                        json={'model': 'cn:minimax-video-h3', 'prompt': 'x'})
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(response.json()['error']['code'], 'upstream_unavailable')
        self.assertNotIn('proxy-private', response.text)
        row = db.query_one('SELECT error FROM request_logs ORDER BY id DESC LIMIT 1')
        self.assertIn('ConnectError', row['error'])
        self.assertNotIn('proxy-private', row['error'])
        self.assertEqual(db.query_one('SELECT COUNT(*) FROM video_task_reservations WHERE settled = 0')['COUNT(*)'], 0)
        self.assertEqual(db.query_one('SELECT reserved_video_tokens FROM api_keys')['reserved_video_tokens'], 0)

    def test_video_content_mime_attachment_and_sandbox_headers(self) -> None:
        state = {'n': 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == 'POST':
                state['n'] += 1
                return httpx.Response(200, json={'id': f'media-{state["n"]}', 'status': 'queued'})
            if request.url.path.endswith('/content'):
                if 'media-2' in request.url.path:
                    return httpx.Response(200, content=b'<script>alert(1)</script>',
                                          headers={'content-type': 'text/html'})
                return httpx.Response(200, content=b'mp4-bytes', headers={
                    'content-type': 'video/mp4',
                    'content-disposition': 'inline; filename="upstream.html"',
                })
            return httpx.Response(200, json={'id': request.url.path.rsplit('/', 1)[-1],
                                             'status': 'completed'})

        with self._upstream(handler):
            for _ in range(2):
                self.assertEqual(self.client.post('/v1/videos', headers=self.headers,
                                                  json={'model': 'cn:minimax-video-h3', 'prompt': 'x'}).status_code, 200)
            good = self.client.get('/v1/videos/media-1/content', headers=self.headers)
            bad = self.client.get('/v1/videos/media-2/content', headers=self.headers)
        self.assertEqual(good.status_code, 200, good.text)
        self.assertEqual(good.headers['content-type'], 'video/mp4')
        self.assertEqual(good.headers['content-disposition'], 'attachment; filename="video.mp4"')
        self.assertIn('sandbox', good.headers['content-security-policy'])
        self.assertNotIn('upstream.html', good.headers['content-disposition'])
        self.assertEqual(bad.status_code, 502, bad.text)
        self.assertEqual(bad.json()['error']['code'], 'invalid_video_content')
        self.assertTrue(bad.headers['content-type'].startswith('application/json'))

    def test_task_errors_are_json_even_when_upstream_returns_html(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == 'POST':
                return httpx.Response(200, json={'id': 'html-error', 'status': 'queued'})
            return httpx.Response(500, content=b'<script>alert(1)</script>',
                                  headers={'content-type': 'text/html'})

        with self._upstream(handler):
            self.client.post('/v1/videos', headers=self.headers,
                             json={'model': 'cn:minimax-video-h3', 'prompt': 'x'})
            response = self.client.get('/v1/videos/html-error', headers=self.headers)
        self.assertEqual(response.status_code, 500, response.text)
        self.assertTrue(response.headers['content-type'].startswith('application/json'))
        self.assertEqual(response.json()['error']['code'], 'upstream_error')
        # HTML 只作为 JSON 字符串值出现，浏览器不会把它当文档执行。
        self.assertEqual(response.json()['error']['message'], '<script>alert(1)</script>')

    def test_additional_upstream_failure_statuses_settle_immediately(self) -> None:
        statuses = ('expired', 'timeout', 'timed_out', 'not_found', 'gone')
        state = {'n': 0, 'status': ''}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == 'POST':
                state['n'] += 1
                return httpx.Response(200, json={'id': f'fail-{state["n"]}', 'status': 'queued'})
            return httpx.Response(200, json={'id': request.url.path.rsplit('/', 1)[-1],
                                             'status': state['status'],
                                             'error': {'message': 'terminal failure'}})

        with self._upstream(handler):
            for status in statuses:
                with self.subTest(status=status):
                    state['status'] = status
                    submitted = self.client.post('/v1/videos', headers=self.headers,
                                                 json={'model': 'cn:minimax-video-h3', 'prompt': 'x'})
                    self.assertEqual(submitted.status_code, 200, submitted.text)
                    task_id = f'fail-{state["n"]}'
                    response = self.client.get(f'/v1/videos/{task_id}', headers=self.headers)
                    self.assertEqual(response.status_code, 200, response.text)
                    row = db.query_one('SELECT settled, task_status FROM request_logs WHERE task_id = ?',
                                       (task_id,))
                    self.assertEqual((row['settled'], row['task_status']), (1, status))
                    self.assertEqual(db.query_one('SELECT reserved_video_tokens FROM api_keys')['reserved_video_tokens'], 0)

    def test_prune_removes_only_old_released_video_reservations(self) -> None:
        now = int(time.time())
        old = now - 91 * 86400
        rows = (
            ('old-done', old, 1, 1),
            ('old-pending', old, 0, 0),
            ('old-unreleased', old, 1, 0),
            ('new-done', now, 1, 1),
        )
        for rid, ts, settled, released in rows:
            db.execute(
                'INSERT INTO video_task_reservations '
                '(id, key_id, ts, settled, token_released) VALUES(?, ?, ?, ?, ?)',
                (rid, self.key['id'], ts, settled, released))
        db._prune_side_tables()
        remaining = {row['id'] for row in db.query('SELECT id FROM video_task_reservations')}
        self.assertEqual(remaining, {'old-pending', 'old-unreleased', 'new-done'})

    def test_task_info_error_is_truncated_and_single_line(self) -> None:
        error = 'bad\r\n<script>x</script>' + 'x' * 600
        _tid, _status, _usage, _model, cleaned = media._task_info(
            {'id': 'x', 'error': {'message': error}})
        self.assertLessEqual(len(cleaned or ''), 500)
        self.assertNotIn('\r', cleaned or '')
        self.assertNotIn('\n', cleaned or '')

    def test_clearing_logs_releases_video_token_reservation(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={'id': 'clear-me', 'status': 'queued'})

        with self._upstream(handler):
            self.client.post('/v1/videos', headers=self.headers,
                             json={'model': 'cn:minimax-video-h3', 'prompt': 'x'})
        self.assertEqual(db.query_one('SELECT reserved_video_tokens FROM api_keys')['reserved_video_tokens'], 1)
        db.execute('DELETE FROM request_logs')
        self.assertEqual(db.query_one('SELECT reserved_video_tokens FROM api_keys')['reserved_video_tokens'], 0)
        self.assertEqual(db.query_one('SELECT token_released FROM video_task_reservations')['token_released'], 1)

    def test_token_quota_reservation_blocks_second_pending_task(self) -> None:
        key = keysvc.create_key('quota-one', quota=1)
        headers = {'Authorization': f'Bearer {key["key"]}'}
        state = {'n': 0}

        def handler(request: httpx.Request) -> httpx.Response:
            state['n'] += 1
            return httpx.Response(200, json={'id': f'quota-{state["n"]}', 'status': 'queued'})

        with self._upstream(handler):
            first = self.client.post('/v1/videos', headers=headers,
                                     json={'model': 'cn:minimax-video-h3', 'prompt': 'x'})
            second = self.client.post('/v1/videos', headers=headers,
                                      json={'model': 'cn:minimax-video-h3', 'prompt': 'x'})
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 429, second.text)
        self.assertEqual(second.json()['error']['code'], 'quota_exhausted')
        db.execute('UPDATE request_logs SET ts = ? WHERE task_id = ?',
                   (int(time.time()) - 120, 'quota-1'))
        with mock.patch.object(media, 'VIDEO_TASK_TTL_SECONDS', 60):
            asyncio.run(media.reconcile_video_tasks_once())
        self.assertEqual(db.query_one('SELECT reserved_video_tokens FROM api_keys')['reserved_video_tokens'], 0)


if __name__ == '__main__':
    unittest.main()

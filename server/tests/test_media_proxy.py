"""媒体对外代理的离线契约测试。

覆盖：鉴权/限流/allowlist、JSON 与 multipart 图片转发、视频提交/查询/下载、
错误与响应头透传、媒体独立请求体上限、日志积分与重复结算防护。
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from fastapi.testclient import TestClient  # noqa: E402

from server import config, db, keysvc, security, upstreamsvc  # noqa: E402
from server.routers import gateway, media  # noqa: E402
from server.services import accountlog, gatewaycors  # noqa: E402


class _ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.iterated = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.iterated += 1
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


class MediaProxyTest(unittest.TestCase):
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
        security.save_users({
            'secret': 'S' * 64,
            'users': [{'username': 'admin', 'role': 'admin', 'pwd_hash': 'x'}],
            'api_keys': [],
        })
        db._conn = None
        db.connect()
        self.addCleanup(self._close_db)
        gateway._rate.clear()
        self.key = keysvc.create_key('media-test')
        self.headers = {'Authorization': f'Bearer {self.key["key"]}'}
        from server.main import app
        self.client = TestClient(app)
        self.timeouts: list[object] = []

    def _close_db(self) -> None:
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
            self.timeouts.append(args[0] if args else kwargs.get('timeout'))
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return mock.patch.object(config, 'http_client', side_effect=factory)

    @staticmethod
    def _auth(token: str | None = None) -> dict:
        return {'Authorization': f'Bearer {token}'} if token else {}

    def _submit_review_video(self, **extra):
        return self.client.post('/v1/videos', headers=self.headers,
                                json={'model': 'global:minimax-video-h3', 'prompt': 'x', **extra})

    def test_image_only_output_tokens_count_against_quota(self):
        usage = {'output_image_tokens': 35333, 'credit': 0.27}
        with self._upstream(lambda r: httpx.Response(200, json={'data': [], 'usage': usage})):
            r = self.client.post('/v1/images/generations', headers=self.headers,
                                 json={'model': 'global:hy-image-3.5', 'prompt': 'x'})
        self.assertEqual(r.status_code, 200, r.text)
        row = db.query_one('SELECT used_tokens, daily_used_tokens FROM api_keys WHERE id=?',
                           (self.key['id'],))
        self.assertEqual(tuple(row), (35333, 35333))
        self.assertEqual(media._media_usage(dict(usage, output_tokens=17))[2], 17)

    def test_input_plus_total_tokens_not_double_counted(self):
        usage = {'input_tokens': 10, 'total_tokens': 30, 'credit': 0.1}
        with self._upstream(lambda r: httpx.Response(200, json={'data': [], 'usage': usage})):
            r = self.client.post('/v1/images/generations', headers=self.headers,
                                 json={'model': 'global:hy-image-3.5', 'prompt': 'x'})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(media._media_usage(usage)[1:3], (10, 20))
        self.assertEqual(media._media_usage({'total_tokens': 30})[1:3], (0, 30))
        self.assertEqual(
            media._media_usage({'input_tokens': 10, 'output_tokens': 0, 'total_tokens': 30})[1:3],
            (10, 0))
        row = db.query_one('SELECT used_tokens, daily_used_tokens FROM api_keys WHERE id=?',
                           (self.key['id'],))
        self.assertEqual(tuple(row), (30, 30), '总额度只能计 30，不能把输入重复算成 40')
        log = db.query_one('SELECT prompt_tokens, completion_tokens FROM request_logs '
                           'WHERE key_id=? ORDER BY id DESC LIMIT 1', (self.key['id'],))
        self.assertEqual(tuple(log), (10, 20))

    def test_exhausted_key_can_read_but_not_generate(self):
        keysvc.update_key(self.key['id'], {'quota': 1, 'daily_quota': 1, 'quota_credit': 1})
        def handler(req):
            if req.url.path.endswith('/content'):
                return httpx.Response(200, headers={'content-type': 'video/mp4'},
                                      stream=_ChunkStream([b'movie']))
            if req.url.path == '/v1/videos':
                return httpx.Response(200, json={'id': 'paid', 'status': 'queued'})
            return httpx.Response(200, json={'id': 'paid', 'status': 'completed',
                                             'usage': {'credit': 2, 'output_tokens': 10}})
        with self._upstream(handler):
            self.assertEqual(self._submit_review_video().status_code, 200)
            self.assertEqual(self.client.get('/v1/videos/paid', headers=self.headers).status_code, 200)
            self.assertEqual(self.client.post('/v1/videos/tasks', headers=self.headers,
                                              json={'task_id': 'paid'}).status_code, 200)
            self.assertEqual(self.client.get('/v1/videos/paid/content', headers=self.headers).content, b'movie')
            self.assertEqual(self.client.get('/v1/videos/other', headers=self.headers).status_code, 404)
            self.assertEqual(self._submit_review_video().status_code, 429)
            keysvc.update_key(self.key['id'], {'rpm_limit': 1})
            gateway._rate.clear()
            self.assertEqual(self.client.get('/v1/videos/paid', headers=self.headers).status_code, 200)
            denied = self.client.get('/v1/videos/paid', headers=self.headers)
            self.assertEqual(denied.json()['error']['code'], 'rate_limit_exceeded')
            keysvc.update_key(self.key['id'], {'ip_allowlist': ['192.0.2.1']})
            denied = self.client.get('/v1/videos/paid', headers=self.headers)
            self.assertEqual(denied.json()['error']['code'], 'ip_not_allowed')

    def test_probe_miss_can_later_settle(self):
        with self._upstream(lambda r: httpx.Response(200, json={'id': 'probe', 'status': 'queued'})):
            self.assertEqual(self._submit_review_video().status_code, 200)
        with self._upstream(lambda r: httpx.Response(404, json={'error': {'code': 'task_not_found'}})):
            self.assertEqual(self.client.get('/v1/videos/probe', headers=self.headers).status_code, 404)
        self.assertFalse(db.video_task_settled(self.key['id'], 'probe'))
        with self._upstream(lambda r: httpx.Response(200, json={'id': 'probe', 'status': 'completed',
                                                               'usage': {'credit': 4}})):
            asyncio.run(media.reconcile_video_tasks_once())
        self.assertTrue(db.video_task_settled(self.key['id'], 'probe'))
        self.assertEqual(db.query_one('SELECT used_credit FROM api_keys')['used_credit'], 4)

    def test_task_reads_follow_original_upstream(self):
        up = upstreamsvc.create_upstream('original', 'http://original.upstream:7863', api_key='original')
        keysvc.update_key(self.key['id'], {'upstream_id': up['id']})
        hosts = []
        def handler(req):
            hosts.append(req.url.host)
            if req.url.path.endswith('/content'):
                return httpx.Response(200, headers={'content-type': 'video/mp4'},
                                      stream=_ChunkStream([b'movie']))
            return httpx.Response(200, json={'id': 'bound', 'status': 'queued'})
        with self._upstream(handler):
            self.assertEqual(self._submit_review_video().status_code, 200)
            keysvc.update_key(self.key['id'], {'upstream_id': None})
            self.assertEqual(self.client.get('/v1/videos/bound', headers=self.headers).status_code, 200)
            self.assertEqual(self.client.post('/v1/videos/tasks', headers=self.headers,
                                              json={'task_id': 'bound'}).status_code, 200)
            self.assertEqual(self.client.get('/v1/videos/bound/content', headers=self.headers).status_code, 200)
        self.assertGreaterEqual(len(hosts), 4)
        self.assertEqual(set(hosts), {'original.upstream'})
        with mock.patch.object(upstreamsvc, 'get_upstream', return_value=None), self._upstream(handler):
            response = self.client.get('/v1/videos/bound', headers=self.headers)
            self.assertEqual(response.status_code, 503)

    def test_video_log_records_global_realm(self):
        with self._upstream(lambda r: httpx.Response(200, json={'id': 'gl', 'status': 'queued'})):
            self.assertEqual(self._submit_review_video().status_code, 200)
        self.assertEqual(db.query_one("SELECT realm FROM request_logs WHERE task_id='gl'")['realm'], 'global')
        # 轮询回执可能仅有裸模型名，实时结算与重建均应沿用提交时的有效版本。
        result = {'id': 'gl', 'status': 'completed', 'model': 'minimax-video-h3', 'usage': {'credit': 3}}
        with self._upstream(lambda r: httpx.Response(200, json=result)):
            self.assertEqual(self.client.get('/v1/videos/gl', headers=self.headers).status_code, 200)
        for rebuild in (False, True):
            if rebuild:
                db.rebuild_usage_from_logs()
            row = db.query_one('SELECT realm, credit FROM usage_daily WHERE key_id=?', (self.key['id'],))
            self.assertEqual(tuple(row), ('global', 3))

    def test_video_wait_default_matches_gateway(self):
        with mock.patch.object(media.upstreamtimeout, 'read_timeout_seconds', return_value=120):
            self.assertEqual(media._video_read_timeout({'wait': True}), 930)
            self.assertEqual(media._video_read_timeout({'wait': False}), 120)

    def test_sync_wait_survives_submission_ttl(self):
        async def handler(req):
            await media.reconcile_video_tasks_once(now=int(time.time()) + 400)
            return httpx.Response(200, json={'id': 'slow', 'status': 'completed', 'usage': {'credit': 2}})
        with self._upstream(handler), mock.patch.object(media, 'VIDEO_SUBMIT_TTL_SECONDS', 300):
            response = self._submit_review_video(wait=True, timeout_seconds=600)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(db.video_task_settled(self.key['id'], 'slow'))

    def test_auth_failures_never_reach_upstream(self) -> None:
        hits: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            hits.append(request)
            return httpx.Response(200, json={'data': []})

        with self._upstream(handler):
            for path, body in (
                ('/v1/images/generations', {'model': 'cn:hunyuan-image-alpha', 'prompt': 'x'}),
                ('/v1/videos', {'model': 'cn:minimax-video-h3', 'prompt': 'x'}),
            ):
                with self.subTest(path=path, kind='missing'):
                    response = self.client.post(path, json=body)
                    self.assertEqual(response.status_code, 401, response.text)
                with self.subTest(path=path, kind='invalid'):
                    response = self.client.post(path, json=body, headers=self._auth('bad-token'))
                    self.assertEqual(response.status_code, 401, response.text)
        self.assertEqual(hits, [])

    def test_video_task_queries_require_same_key_ownership(self) -> None:
        other = keysvc.create_key('other-media')
        hits: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            hits.append(request)
            if request.method == 'POST' and request.url.path == '/v1/videos':
                return httpx.Response(200, json={'id': 'task-owned', 'status': 'queued'})
            return httpx.Response(200, json={'id': 'task-owned', 'status': 'completed'})

        with self._upstream(handler):
            submitted = self.client.post(
                '/v1/videos', headers=self.headers,
                json={'model': 'cn:minimax-video-h3', 'prompt': 'x'},
            )
            self.assertEqual(submitted.status_code, 200, submitted.text)
            self.assertEqual(len(hits), 1)
            other_headers = self._auth(other['key'])
            responses = [
                self.client.get('/v1/videos/task-owned', headers=other_headers),
                self.client.post('/v1/videos/tasks', headers=other_headers,
                                 json={'task_id': 'task-owned'}),
                self.client.get('/v1/videos/task-owned/content', headers=other_headers),
                self.client.get('/v1/videos/not-owned', headers=self.headers),
            ]
            for response in responses:
                self.assertEqual(response.status_code, 404, response.text)
                self.assertEqual(response.json()['error']['code'], 'task_not_found')
        self.assertEqual(len(hits), 1, '归属检查不通过时一次上游都不能打')
        self.assertIsNone(db.query_one(
            'SELECT 1 FROM request_logs WHERE key_id = ? AND task_id = ?',
            (other['id'], 'task-owned'),
        ))

    def test_mismatched_video_receipt_never_transfers_data_or_usage(self) -> None:
        hits = []
        receipt = {'id': 'other', 'object': 'video', 'status': 'completed',
                   'data': [{'url': 'https://example.invalid/other-result'}],
                   'usage': {'credit': 3, 'output_tokens': 40}}

        def handler(request: httpx.Request) -> httpx.Response:
            hits.append(request.url.path)
            if request.url.path == '/v1/videos':
                return httpx.Response(200, json={'id': 'mine', 'status': 'queued'})
            if request.url.path.endswith('/tasks'):
                return httpx.Response(200, json={'data': {**receipt, 'task_id': 'other'}})
            if request.url.path.endswith('/content'):
                return httpx.Response(200, content=b'other-result', headers={'content-type': 'video/mp4'})
            return httpx.Response(200, json=receipt)

        with self._upstream(handler):
            self.assertEqual(self._submit_review_video().status_code, 200)
            for response in (
                self.client.get('/v1/videos/mine', headers=self.headers),
                self.client.post('/v1/videos/tasks', headers=self.headers, json={'task_id': 'mine'}),
                self.client.get('/v1/videos/mine/content', headers=self.headers),
            ):
                self.assertEqual(response.status_code, 502, response.text)
                self.assertEqual(response.json()['error']['code'], 'video_task_mismatch')
                self.assertNotIn('other', response.text)
            self.assertNotIn('/v1/videos/mine/content', hits)
            self.assertEqual(media._media_slots.total, 0)
            with self.assertLogs(media.logger, level='WARNING'):
                asyncio.run(media.reconcile_video_tasks_once())
            self.assertEqual([(r['task_id'], r['settled']) for r in db.query(
                "SELECT task_id, settled FROM request_logs WHERE protocol = 'video'")], [('mine', 0)])
            self.assertIsNone(db.query_one('SELECT 1 FROM usage_daily'))
            self.assertEqual(tuple(db.query_one(
                'SELECT used_tokens, used_credit, reserved_video_tokens FROM api_keys')), (0, 0, 1))
            # 正常回执仍能结算原任务。
            receipt['id'] = 'mine'
            self.assertEqual(self.client.get('/v1/videos/mine', headers=self.headers).status_code, 200)
            self.assertEqual(tuple(db.query_one(
                'SELECT used_tokens, used_credit, reserved_video_tokens FROM api_keys')), (40, 3, 0))

    def test_video_receipt_accepts_missing_id_and_unrelated_envelope_ids(self) -> None:
        responses = [
            {'id': 'submit-trace', 'data': {'task_id': 'mine', 'status': 'queued'}},
            {'id': 'query-trace', 'task_id': 'mine', 'status': 'in_progress'},
            {'id': 'envelope', 'data': {'id': 'mine', 'status': 'running'}},
            {'id': 'request-123', 'request_id': 'request-123', 'trace_id': 'trace-abc',
             'status': 'in_progress'},
            {'data': {'id': 'file-123', 'object': 'file', 'status': 'completed',
                      'url': 'https://example.invalid/file'},
             'status': 'completed', 'usage': {'credit': 5}},
        ]
        sent = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(200, json=responses.pop(0))

        with self._upstream(handler):
            self.assertEqual(self._submit_review_video().status_code, 200)
            response = self.client.post('/v1/videos/tasks', headers=self.headers, json={'id': 'mine'})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(json.loads(sent[-1].content), {'task_id': 'mine'})
            for _ in range(3):
                response = self.client.get('/v1/videos/mine', headers=self.headers)
                self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([(r['task_id'], r['settled'], r['credit']) for r in db.query(
            'SELECT task_id, settled, credit FROM request_logs')], [('mine', 1, 5)])

    def test_explicit_wrong_task_id_is_not_returned_in_error_receipt(self) -> None:
        with self._upstream(lambda r: httpx.Response(200, json={'id': 'mine', 'status': 'queued'})):
            self.assertEqual(self._submit_review_video().status_code, 200)
        bad = {'task_id': 'other', 'error': {'message': 'other task failed'}}
        with self._upstream(lambda r: httpx.Response(404, json=bad)):
            for path in ('/v1/videos/mine', '/v1/videos/mine/content'):
                response = self.client.get(path, headers=self.headers)
                self.assertEqual(response.status_code, 502)
                self.assertNotIn('other', response.text)
        self.assertFalse(db.video_task_settled(self.key['id'], 'mine'))
        with self._upstream(lambda r: httpx.Response(200, json={'id': 'mine', 'status': 'completed'})):
            self.assertEqual(self.client.get('/v1/videos/mine', headers=self.headers).status_code, 200)
        # 已结算时不再做下载前查询，成品端点自己的错误回执也要核对。
        with self._upstream(lambda r: httpx.Response(404, json=bad)):
            response = self.client.get('/v1/videos/mine/content', headers=self.headers)
        self.assertEqual(response.status_code, 502)
        self.assertNotIn('other', response.text)
        self.assertEqual(media._media_slots.total, 0)

    def test_per_key_rate_limit_applies_to_media(self) -> None:
        hits: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            hits.append(request)
            return httpx.Response(200, json={'data': []})

        with mock.patch.object(gateway, 'RATE_MAX_PER_MIN', 1), self._upstream(handler):
            first = self.client.post('/v1/images/generations', headers=self.headers,
                                     json={'model': 'cn:hunyuan-image-alpha', 'prompt': 'x'})
            second = self.client.post('/v1/images/generations', headers=self.headers,
                                      json={'model': 'cn:hunyuan-image-alpha', 'prompt': 'x'})
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 429, second.text)
        self.assertEqual(second.json()['error']['code'], 'rate_limit_exceeded')
        self.assertEqual(db.query_one('SELECT protocol FROM request_logs ORDER BY id DESC LIMIT 1')['protocol'], 'image')
        self.assertEqual(len(hits), 1)

    def test_model_allowlist_rejects_before_upstream(self) -> None:
        key = keysvc.create_key('limited', models=['cn:allowed-image'])
        hits: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            hits.append(request)
            return httpx.Response(200, json={'data': []})

        with self._upstream(handler):
            denied = self.client.post(
                '/v1/images/generations', headers=self._auth(key['key']),
                json={'model': 'cn:denied-image', 'prompt': 'x'},
            )
            allowed = self.client.post(
                '/v1/images/generations', headers=self._auth(key['key']),
                json={'model': 'cn:allowed-image', 'prompt': 'x'},
            )
        self.assertEqual(denied.status_code, 400, denied.text)
        self.assertEqual(denied.json()['error']['code'], 'model_not_allowed')
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertEqual(len(hits), 1)

    def test_json_image_proxy_logs_credit_and_tokens(self) -> None:
        sent: list[httpx.Request] = []
        payload = {
            'created': 1,
            'data': [{'url': 'https://cdn.example/image.png'}],
            'usage': {'input_tokens': 12, 'output_tokens': 34, 'credit': 0.27},
        }

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(200, json=payload, headers={'x-request-id': 'img-1'})

        with self._upstream(handler):
            response = self.client.post(
                '/v1/images/generations', headers=self.headers,
                json={'model': 'cn:hunyuan-image-alpha', 'prompt': 'cat', 'n': 1},
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), payload)
        self.assertEqual(sent[0].url.path, '/v1/images/generations')
        self.assertEqual(json.loads(sent[0].content), {
            'model': 'cn:hunyuan-image-alpha', 'prompt': 'cat', 'n': 1,
        })
        row = db.query_one('SELECT * FROM request_logs ORDER BY id DESC LIMIT 1')
        self.assertEqual(row['protocol'], 'image')
        self.assertEqual(row['status'], 200)
        self.assertEqual(row['prompt_tokens'], 12)
        self.assertEqual(row['completion_tokens'], 34)
        self.assertAlmostEqual(row['credit'], 0.27)
        key_row = db.query_one('SELECT used_credit FROM api_keys WHERE id = ?', (self.key['id'],))
        self.assertAlmostEqual(key_row['used_credit'], 0.27)

    def test_multipart_edit_is_forwarded_byte_for_byte(self) -> None:
        boundary = '----WorkBuddyMediaTestBoundary'
        file_bytes = b'\x89PNG\r\n\x1a\n' + b'image-bytes' * 64
        raw = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="model"\r\n\r\n'
            'cn:hunyuan-image-alpha-edit\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="prompt"\r\n\r\n'
            'make it blue\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="input.png"\r\n'
            'Content-Type: image/png\r\n\r\n'
        ).encode() + file_bytes + f'\r\n--{boundary}--\r\n'.encode()
        sent: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(200, json={'data': [{'url': 'https://cdn.example/edit.png'}]})

        headers = {**self.headers, 'Content-Type': f'multipart/form-data; boundary={boundary}'}
        with self._upstream(handler):
            response = self.client.post('/v1/images/edits', headers=headers, content=raw)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(sent[0].content, raw)
        self.assertEqual(sent[0].headers['content-type'], headers['Content-Type'])
        self.assertEqual(db.query_one('SELECT protocol FROM request_logs ORDER BY id DESC LIMIT 1')['protocol'], 'image')

    def test_video_submit_query_and_download_settle_once(self) -> None:
        state = {'status': 'queued'}
        sent: list[httpx.Request] = []
        stream = _ChunkStream([b'video-', b'bytes'])

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            if request.method == 'POST' and request.url.path == '/v1/videos':
                return httpx.Response(200, json={
                    'id': 'task-1', 'task_id': 'task-1', 'status': 'queued',
                    'model': 'cn:minimax-video-h3',
                })
            if request.url.path == '/v1/videos/task-1':
                if state['status'] == 'completed':
                    return httpx.Response(200, json={
                        'id': 'task-1', 'task_id': 'task-1', 'status': 'completed',
                        'model': 'cn:minimax-video-h3',
                        'usage': {'output_video_tokens': 200000, 'credit': 57.14},
                    })
                return httpx.Response(200, json={
                    'id': 'task-1', 'task_id': 'task-1', 'status': state['status'],
                    'model': 'cn:minimax-video-h3',
                })
            if request.url.path == '/v1/videos/task-1/content':
                return httpx.Response(
                    200, headers={'content-type': 'video/mp4', 'content-length': '11'}, stream=stream,
                )
            return httpx.Response(404, json={'error': {'message': 'not found'}})

        with self._upstream(handler):
            submitted = self.client.post(
                '/v1/videos', headers=self.headers,
                json={'model': 'cn:minimax-video-h3', 'prompt': 'run', 'wait': False,
                      'timeout_seconds': 120},
            )
            self.assertEqual(submitted.status_code, 200, submitted.text)
            submit_body = json.loads(sent[0].content)
            self.assertIs(submit_body['wait'], False)
            self.assertEqual(submit_body['timeout_seconds'], 120)
            pending = db.query_one('SELECT * FROM request_logs ORDER BY id DESC LIMIT 1')
            self.assertEqual(pending['protocol'], 'video')
            self.assertEqual(pending['task_id'], 'task-1')
            self.assertEqual(pending['settled'], 0)
            self.assertEqual(pending['task_status'], 'queued')

            state['status'] = 'completed'
            completed = self.client.get('/v1/videos/task-1', headers=self.headers)
            self.assertEqual(completed.status_code, 200, completed.text)
            row = db.query_one('SELECT * FROM request_logs WHERE task_id = ?', ('task-1',))
            self.assertEqual(row['settled'], 1)
            self.assertEqual(row['task_status'], 'completed')
            self.assertEqual(row['completion_tokens'], 200000)
            self.assertAlmostEqual(row['credit'], 57.14)
            usage = db.query_one('SELECT requests, completion_tokens, credit FROM usage_daily')
            self.assertEqual(usage['requests'], 1)
            self.assertEqual(usage['completion_tokens'], 200000)
            self.assertAlmostEqual(usage['credit'], 57.14)

            again = self.client.get('/v1/videos/task-1', headers=self.headers)
            self.assertEqual(again.status_code, 200, again.text)
            usage = db.query_one('SELECT requests, completion_tokens, credit FROM usage_daily')
            self.assertEqual(usage['requests'], 1)
            self.assertEqual(usage['completion_tokens'], 200000)
            self.assertAlmostEqual(usage['credit'], 57.14)

            content = self.client.get('/v1/videos/task-1/content', headers=self.headers)
            self.assertEqual(content.status_code, 200, content.text)
            self.assertEqual(content.content, b'video-bytes')
            self.assertEqual(content.headers['content-type'], 'video/mp4')
            self.assertEqual(content.headers['content-length'], '11')
            self.assertTrue(stream.closed)

    def test_post_video_tasks_and_content_can_settle_pending_task(self) -> None:
        task_state = {'queried': False}
        streams: list[_ChunkStream] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == 'POST' and request.url.path == '/v1/videos/generations':
                return httpx.Response(200, json={'id': 'task-2', 'status': 'queued'})
            if request.method == 'POST' and request.url.path == '/v1/videos/tasks':
                return httpx.Response(200, json={
                    'id': 'task-2', 'status': 'in_progress',
                })
            if request.url.path == '/v1/videos/task-2':
                task_state['queried'] = True
                return httpx.Response(200, json={
                    'id': 'task-2', 'status': 'completed',
                    'usage': {'output_video_tokens': 10, 'credit': 1.5},
                })
            if request.url.path == '/v1/videos/task-2/content':
                stream = _ChunkStream([b'abc', b'def'])
                streams.append(stream)
                return httpx.Response(200, headers={'content-type': 'video/mp4'}, stream=stream)
            return httpx.Response(404, json={})

        with self._upstream(handler):
            submitted = self.client.post(
                '/v1/videos/generations', headers=self.headers,
                json={'model': 'cn:minimax-video-h3', 'prompt': 'x'},
            )
            self.assertEqual(submitted.status_code, 200, submitted.text)
            polled = self.client.post('/v1/videos/tasks', headers=self.headers,
                                      json={'task_id': 'task-2'})
            self.assertEqual(polled.status_code, 200, polled.text)
            self.assertEqual(db.query_one('SELECT task_status FROM request_logs')['task_status'], 'in_progress')
            content = self.client.get('/v1/videos/task-2/content', headers=self.headers)
            self.assertEqual(content.content, b'abcdef')
            self.assertTrue(task_state['queried'])
            self.assertTrue(streams[0].closed)
            row = db.query_one('SELECT * FROM request_logs')
            self.assertEqual(row['settled'], 1)
            self.assertEqual(row['task_status'], 'completed')
            self.assertAlmostEqual(row['credit'], 1.5)
            self.assertEqual(db.query_one('SELECT requests FROM usage_daily')['requests'], 1)

    def test_late_video_usage_enriches_without_counting_request_twice(self) -> None:
        state = {'with_usage': False}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == 'POST' and request.url.path == '/v1/videos':
                return httpx.Response(200, json={'id': 'task-late', 'status': 'queued'})
            if request.url.path == '/v1/videos/task-late':
                payload = {'id': 'task-late', 'status': 'completed'}
                if state['with_usage']:
                    payload['usage'] = {'output_video_tokens': 99, 'credit': 2.5}
                return httpx.Response(200, json=payload)
            if request.url.path == '/v1/videos/task-late/content':
                return httpx.Response(200, headers={'content-type': 'video/mp4'},
                                      stream=_ChunkStream([b'mp4']))
            return httpx.Response(404, json={})

        with self._upstream(handler):
            submitted = self.client.post(
                '/v1/videos', headers=self.headers,
                json={'model': 'cn:minimax-video-h3', 'prompt': 'x'},
            )
            self.assertEqual(submitted.status_code, 200, submitted.text)
            content = self.client.get('/v1/videos/task-late/content', headers=self.headers)
            self.assertEqual(content.status_code, 200, content.text)
            self.assertEqual(db.query_one('SELECT requests FROM usage_daily')['requests'], 1)
            self.assertIsNone(db.query_one('SELECT credit FROM request_logs')['credit'])

            state['with_usage'] = True
            queried = self.client.get('/v1/videos/task-late', headers=self.headers)
            self.assertEqual(queried.status_code, 200, queried.text)
            row = db.query_one('SELECT credit, completion_tokens FROM request_logs')
            self.assertAlmostEqual(row['credit'], 2.5)
            self.assertEqual(row['completion_tokens'], 99)
            usage = db.query_one('SELECT model, requests, completion_tokens, credit FROM usage_daily')
            self.assertEqual(usage['model'], 'cn:minimax-video-h3')
            self.assertEqual(usage['requests'], 1)
            self.assertEqual(usage['completion_tokens'], 99)
            self.assertAlmostEqual(usage['credit'], 2.5)

    def test_video_wait_timeout_extends_manager_read_timeout(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={'id': 'task-wait', 'status': 'queued'})

        with self._upstream(handler):
            response = self.client.post(
                '/v1/videos', headers=self.headers,
                json={'model': 'cn:minimax-video-h3', 'prompt': 'x', 'wait': True,
                      'timeout_seconds': 600},
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertGreaterEqual(float(self.timeouts[0]), 630)

    def test_error_status_body_and_retry_after_pass_through(self) -> None:
        error = {'error': {'message': 'model is hidden by gateway configuration',
                           'type': 'invalid_request_error', 'code': 'model_unavailable'}}

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, json=error, headers={'retry-after': '17'})

        with self._upstream(handler):
            response = self.client.post(
                '/v1/images/generations', headers=self.headers,
                json={'model': 'cn:hunyuan-image-alpha', 'prompt': 'x'},
            )
        self.assertEqual(response.status_code, 429, response.text)
        self.assertEqual(response.json(), error)
        self.assertEqual(response.headers['retry-after'], '17')
        row = db.query_one('SELECT status, protocol, error FROM request_logs ORDER BY id DESC LIMIT 1')
        self.assertEqual(row['status'], 429)
        self.assertEqual(row['protocol'], 'image')
        self.assertIn('hidden', row['error'])

    def test_content_error_is_streamed_without_buffering(self) -> None:
        error = {'error': {'message': 'video_not_ready', 'code': 'video_not_ready'}}
        raw = json.dumps(error).encode()
        stream = _ChunkStream([raw[:10], raw[10:]])

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == 'POST' and request.url.path == '/v1/videos':
                return httpx.Response(200, json={'id': 'missing', 'status': 'queued'})
            if request.url.path.endswith('/content'):
                return httpx.Response(409, headers={'content-type': 'application/json'}, stream=stream)
            return httpx.Response(404, json={'error': {'message': 'task_not_found'}})

        with self._upstream(handler):
            submitted = self.client.post(
                '/v1/videos', headers=self.headers,
                json={'model': 'cn:minimax-video-h3', 'prompt': 'x'},
            )
            self.assertEqual(submitted.status_code, 200, submitted.text)
            response = self.client.get('/v1/videos/missing/content', headers=self.headers)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json(), error)
        self.assertTrue(stream.closed)

    def test_chunked_content_limit_counts_actual_bytes_and_aborts(self) -> None:
        stream = _ChunkStream([b'123456', b'7890', b'xx'])

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == 'POST' and request.url.path == '/v1/videos':
                return httpx.Response(200, json={'id': 'task-big', 'status': 'queued'})
            if request.url.path == '/v1/videos/task-big':
                return httpx.Response(200, json={'id': 'task-big', 'status': 'completed'})
            if request.url.path == '/v1/videos/task-big/content':
                # 故意不给 Content-Length，验证上限不能依赖上游声明。
                return httpx.Response(200, headers={'content-type': 'video/mp4'}, stream=stream)
            return httpx.Response(404, json={})

        with mock.patch.object(media, 'VIDEO_CONTENT_MAX_BYTES', 10), \
                mock.patch.object(media.logger, 'warning') as warning, self._upstream(handler):
            submitted = self.client.post(
                '/v1/videos', headers=self.headers,
                json={'model': 'cn:minimax-video-h3', 'prompt': 'x'},
            )
            self.assertEqual(submitted.status_code, 200, submitted.text)
            with self.assertRaises(RuntimeError) as caught:
                self.client.get('/v1/videos/task-big/content', headers=self.headers)
        self.assertIn('实际字节', str(caught.exception))
        self.assertTrue(stream.closed)
        self.assertEqual(stream.iterated, 3, '超限块被读出但不应再继续读取或转发')
        warning.assert_called_once()
        self.assertIn('实际字节', db.query_one('SELECT error FROM request_logs')['error'])

    def test_media_body_limits_are_independent(self) -> None:
        hits: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            hits.append(request)
            return httpx.Response(200, json={'data': []})

        with mock.patch.object(media, 'IMAGE_MAX_BODY_MB', 1), self._upstream(handler):
            response = self.client.post(
                '/v1/images/generations',
                content=json.dumps({'model': 'cn:hunyuan-image-alpha', 'prompt': 'x' * (2 * 1024 * 1024)}),
                headers={**self.headers, 'Content-Type': 'application/json'},
            )
        self.assertEqual(response.status_code, 413, response.text)
        self.assertEqual(response.json()['error']['code'], 'payload_too_large')
        self.assertEqual(hits, [])

    def test_bound_group_key_routes_media_to_its_upstream(self) -> None:
        upstream = upstreamsvc.create_upstream('remote', 'http://bound.upstream:7863', api_key='bound-secret')
        key = keysvc.create_key('bound-media', upstream_id=upstream['id'])
        sent: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(200, json={'data': []})

        with self._upstream(handler):
            response = self.client.post(
                '/v1/images/generations', headers=self._auth(key['key']),
                json={'model': 'cn:hunyuan-image-alpha', 'prompt': 'x'},
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(str(sent[0].url), 'http://bound.upstream:7863/v1/images/generations')
        self.assertEqual(sent[0].headers['authorization'], 'Bearer bound-secret')

    def test_media_paths_are_covered_by_inflight_and_cors(self) -> None:
        from server.main import _is_gateway_path
        paths = (
            '/v1/images/generations', '/v1/images/edits', '/v1/videos',
            '/v1/videos/generations', '/v1/videos/tasks', '/v1/videos/task-1',
            '/v1/videos/task-1/content',
        )
        for path in paths:
            with self.subTest(path=path):
                self.assertTrue(_is_gateway_path(path))
                self.assertTrue(gatewaycors.is_data_api_path(path))

    def test_account_log_parser_recognizes_media_modes(self) -> None:
        lines = [
            '2026-12-07T01:02:03.123456789Z | #101 | 01:02:03 | hunyuan-image-alpha | image | 200 | 猫猫(12345678) | TTFB=10ms | total=1.2s |',
            '2026-12-07T01:02:04.123456789Z | #102 | 01:02:04 | minimax-video-h3 | video | 200 | 猫猫(12345678) | TTFB=20ms | total=2.3s |',
        ]
        parsed = accountlog.parse_request_lines(lines)
        self.assertEqual([row['model'] for row in parsed], ['hunyuan-image-alpha', 'minimax-video-h3'])
        self.assertEqual([row['account'] for row in parsed], ['猫猫(12345678)', '猫猫(12345678)'])


if __name__ == '__main__':
    unittest.main()

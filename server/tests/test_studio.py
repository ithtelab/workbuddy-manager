"""模型中心「生图台 / 生视频台」通道的离线契约测试。

覆盖：管理员鉴权（未登录 / 非管理员一次上游都不能打）、生图与图生图的转发路径与
版本前缀、提示词优化的指令与回执清洗、测试台视频任务的 pending → 结算只记一次。
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from fastapi.testclient import TestClient  # noqa: E402

from server import config, db, security, tokensvc  # noqa: E402
from server.routers import gateway, media, studio  # noqa: E402


class StudioTest(unittest.TestCase):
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
        from server.main import app
        self.app = app
        self.client = TestClient(app)
        # 真实浏览器同源 JSON 写请求会带 Origin；CSRF 守卫的合法基线。
        self.client.headers.update({'Origin': 'http://testserver'})
        self._grant_admin()

    def _close_db(self) -> None:
        self.app.dependency_overrides.pop(security.require_admin, None)
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH, config.USERS_FILE, config.STATIC_DIR, config.WB2API_BASE, config.UPSTREAM_CONFIG = self._orig
        gateway._rate.clear()
        try:
            self._tmp.cleanup()
        except PermissionError:
            pass

    def _grant_admin(self) -> None:
        self.app.dependency_overrides[security.require_admin] = lambda: {
            'username': 'admin', 'role': 'admin',
        }

    def _upstream(self, handler):
        def factory(*args, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return mock.patch.object(config, 'http_client', side_effect=factory)

    @staticmethod
    def _log(task_id: str):
        return db.query_one(
            "SELECT * FROM request_logs WHERE key_id IS NULL AND task_id = ? "
            "AND COALESCE(protocol, 'chat') = 'video' ORDER BY id DESC LIMIT 1",
            (task_id,),
        )

    # ── 成品直连 ────────────────────────────────────────────────────────

    def test_result_links_can_be_played_and_fetched_directly(self) -> None:
        """生视频台用签名直链播放与下载，成品的字节不经过面板转发。

        面板的内容安全策略默认只放行同源。成品直链在腾讯云存储上，
        `media-src` / `connect-src` 不放行它，浏览器会直接拦掉播放与下载 ——
        那样就只剩「让面板转发成品」一条路，而面板的出口流量是要花钱的。
        """
        csp = self.client.get('/api/healthz').headers.get('Content-Security-Policy', '')
        self.assertIn("media-src 'self' blob: https://*.myqcloud.com", csp)
        self.assertIn("connect-src 'self' https://*.myqcloud.com", csp)
        # 放行的只有成品所在的存储：脚本、样式等其余来源不因此放松。
        self.assertIn("script-src 'self' 'unsafe-inline'", csp)
        self.assertNotIn('media-src *', csp)
        self.assertNotIn('connect-src *', csp)

    # ── 鉴权 ────────────────────────────────────────────────────────────

    def test_non_admin_never_reaches_upstream(self) -> None:
        hits: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            hits.append(request)
            return httpx.Response(200, json={'data': []})

        self.app.dependency_overrides.pop(security.require_admin, None)
        with self._upstream(handler):
            for path, body in (
                ('/api/studio/images', {'model': 'hunyuan-image-alpha', 'prompt': 'x'}),
                ('/api/studio/images/edits', {'model': 'hunyuan-image-alpha', 'prompt': 'x',
                                              'image': 'data:image/png;base64,AA'}),
                ('/api/studio/videos', {'model': 'minimax-video-h3', 'prompt': 'x'}),
                ('/api/studio/optimize-prompt', {'prompt': 'x', 'kind': 'image',
                                                 'model': 'glm-5.2'}),
            ):
                with self.subTest(path=path):
                    response = self.client.post(path, json=body)
                    self.assertIn(response.status_code, (401, 403), response.text)
            for path in ('/api/studio/videos/task-1', '/api/studio/videos/task-1/content'):
                with self.subTest(path=path):
                    self.assertIn(self.client.get(path).status_code, (401, 403))
        self.assertEqual(hits, [], '未授权时一次上游都不能打')

    # ── 生图 ────────────────────────────────────────────────────────────

    def test_image_generation_forwards_and_records(self) -> None:
        hits: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            hits.append(request)
            return httpx.Response(200, json={
                'data': [{'url': 'https://cos.myqcloud.com/a.png'}],
                'usage': {'input_tokens': 12, 'output_tokens': 34, 'credit': 5.71},
            })

        with self._upstream(handler):
            response = self.client.post('/api/studio/images', json={
                'model': 'hy-image-3.5', 'realm': 'global', 'prompt': '一只猫',
                'size': '1024x1024',
            })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].url.path, '/v1/images/generations')
        sent = json.loads(hits[0].content)
        # 国际版必须显式带前缀，否则裸名默认走国内版账号池。
        self.assertEqual(sent['model'], 'global:hy-image-3.5')
        self.assertNotIn('realm', sent, 'realm 只是本端选域用的字段，不该转发给上游')
        row = db.query_one('SELECT * FROM request_logs ORDER BY id DESC LIMIT 1')
        self.assertIsNone(row['key_id'], '测试台没有密钥，日志按无密钥落库')
        self.assertEqual(row['protocol'], 'image')
        self.assertEqual(row['model'], 'hy-image-3.5')
        self.assertEqual(row['mapped_model'], 'global:hy-image-3.5')
        self.assertEqual(row['realm'], 'global')
        self.assertAlmostEqual(float(row['credit']), 5.71, places=2)

    def test_image_edit_goes_to_edits_endpoint(self) -> None:
        hits: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            hits.append(request)
            return httpx.Response(200, json={'data': [{'url': 'https://cos.myqcloud.com/b.png'}]})

        with self._upstream(handler):
            response = self.client.post('/api/studio/images/edits', json={
                'model': 'hunyuan-image-alpha-edit', 'prompt': '换成夜景',
                'image': 'data:image/png;base64,AAAA',
            })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(hits[0].url.path, '/v1/images/edits')
        self.assertEqual(json.loads(hits[0].content)['image'], 'data:image/png;base64,AAAA')

    def test_upstream_error_is_returned_verbatim(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={'error': {'message': 'n>1 暂不支持'}})

        with self._upstream(handler):
            response = self.client.post('/api/studio/images', json={
                'model': 'hunyuan-image-alpha', 'prompt': 'x', 'n': 2,
            })
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn('n>1', response.text)

    # ── 提示词优化 ──────────────────────────────────────────────────────

    def test_optimize_prompt_cleans_the_answer(self) -> None:
        hits: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            hits.append(request)
            return httpx.Response(200, json={
                'choices': [{'message': {'content': '```\n提示词：一只橘猫趴在窗台，'
                                                    '午后逆光，浅景深\n```'}}],
                'usage': {'prompt_tokens': 30, 'completion_tokens': 20, 'credit': 0.12},
            })

        with self._upstream(handler):
            response = self.client.post('/api/studio/optimize-prompt', json={
                'prompt': '一只猫', 'kind': 'image', 'model': 'glm-5.2', 'realm': 'cn',
            })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['prompt'], '一只橘猫趴在窗台，午后逆光，浅景深')
        self.assertEqual(hits[0].url.path, '/v1/chat/completions')
        sent = json.loads(hits[0].content)
        self.assertFalse(sent['stream'], '优化是拿一整段文本回填，走非流式')
        self.assertEqual(sent['messages'][0]['role'], 'system')
        self.assertIn('生图', sent['messages'][0]['content'])
        self.assertEqual(sent['messages'][1]['content'], '一只猫')
        row = db.query_one('SELECT * FROM request_logs ORDER BY id DESC LIMIT 1')
        self.assertIsNone(row['key_id'])
        self.assertEqual(row['protocol'], 'chat')
        self.assertEqual(int(row['completion_tokens']), 20)

    def test_optimize_prompt_uses_video_instructions(self) -> None:
        hits: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            hits.append(request)
            return httpx.Response(200, json={
                'choices': [{'message': {'content': '镜头缓慢推进'}}],
            })

        with self._upstream(handler):
            response = self.client.post('/api/studio/optimize-prompt', json={
                'prompt': '推一下', 'kind': 'video', 'model': 'glm-5.2',
            })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('视频生成', json.loads(hits[0].content)['messages'][0]['content'])

    def test_optimize_prompt_surfaces_upstream_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={'error': {'message': 'model not found'}})

        with self._upstream(handler):
            response = self.client.post('/api/studio/optimize-prompt', json={
                'prompt': 'x', 'kind': 'image', 'model': 'nope',
            })
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn('model not found', response.text)

    def test_gateway_401_does_not_expire_the_panel_session(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, headers={'X-WorkBuddy-Session': 'invalid'},
                                  json={'error': {'message': 'session_dead'}})

        with self._upstream(handler):
            response = self.client.post('/api/studio/optimize-prompt', json={
                'prompt': 'x', 'kind': 'image', 'model': 'mock-model',
            })
        self.assertEqual(response.status_code, 401, response.text)
        self.assertNotIn('X-WorkBuddy-Session', response.headers)

    # ── 视频任务 ────────────────────────────────────────────────────────

    def test_video_task_settles_once(self) -> None:
        hits: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            hits.append(request)
            if request.method == 'POST':
                return httpx.Response(200, json={'id': 'task-1', 'status': 'queued'})
            return httpx.Response(200, json={
                'id': 'task-1', 'status': 'completed',
                'data': [{'url': 'https://cos.myqcloud.com/v.mp4'}],
                'usage': {'credit': 57.14, 'output_video_tokens': 120},
            })

        with self._upstream(handler):
            submitted = self.client.post('/api/studio/videos', json={
                'model': 'minimax-video-h3', 'prompt': '一只猫', 'seconds': 4,
            })
            self.assertEqual(submitted.status_code, 200, submitted.text)
            self.assertEqual(json.loads(hits[0].content)['model'], 'minimax-video-h3')
            pending = self._log('task-1')
            self.assertIsNotNone(pending, '提交后必须先落一条 pending 记录')
            self.assertEqual(int(pending['settled']), 0)
            self.assertEqual(pending['task_status'], 'queued')

            first = self.client.get('/api/studio/videos/task-1')
            second = self.client.get('/api/studio/videos/task-1')
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(first.json()['status'], 'completed')

        rows = db.query(
            "SELECT * FROM request_logs WHERE key_id IS NULL AND task_id = 'task-1' "
            "AND COALESCE(protocol, 'chat') = 'video'",
        )
        self.assertEqual(len(rows), 1, '重复查询不能新开第二条记录')
        self.assertEqual(int(rows[0]['settled']), 1)
        self.assertEqual(rows[0]['task_status'], 'completed')
        self.assertAlmostEqual(float(rows[0]['credit']), 57.14, places=2)

    def test_global_video_keeps_submitted_model_and_realm_through_settlement(self) -> None:
        for i, requested in enumerate(('minimax-video-h3', 'global:minimax-video-h3')):
            task_id = f'task-global-{i}'

            def handler(request: httpx.Request) -> httpx.Response:
                if request.method == 'POST':
                    return httpx.Response(200, json={'id': task_id, 'status': 'queued'})
                return httpx.Response(200, json={
                    'id': task_id, 'status': 'completed', 'model': 'minimax-video-h3',
                })

            with self.subTest(requested=requested), self._upstream(handler):
                submitted = self.client.post('/api/studio/videos', json={
                    'model': requested, 'realm': 'global', 'prompt': '一只猫',
                })
                self.assertEqual(submitted.status_code, 200, submitted.text)
                self.assertEqual(self._log(task_id)['realm'], 'global')
                response = self.client.get('/api/studio/videos/' + task_id)
                self.assertEqual(response.status_code, 200, response.text)
                row = self._log(task_id)
                self.assertEqual(row['settled'], 1)
                self.assertEqual(row['realm'], 'global')
                self.assertEqual(row['model'], requested)
                self.assertEqual(row['mapped_model'] or row['model'], 'global:minimax-video-h3')

    def test_global_video_recovered_by_task_id_uses_receipt_realm(self) -> None:
        # 没有本地提交记录时，也可能先遇到一次查询失败，再拿到带模型的终态回执。
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith('retry') and not self._log('retry'):
                return httpx.Response(404, json={'error': {'message': 'not found'}})
            return httpx.Response(200, json={
                'id': request.url.path.split('/')[-1], 'status': 'completed',
                'model': 'global:minimax-video-h3',
            })

        with self._upstream(handler):
            self.assertEqual(self.client.get('/api/studio/videos/retry').status_code, 404)
            for task_id in ('retry', 'first'):
                response = self.client.get('/api/studio/videos/' + task_id)
                self.assertEqual(response.status_code, 200, response.text)
                row = self._log(task_id)
                self.assertEqual(row['realm'], 'global')
                self.assertEqual(row['account_expected'], 1)

    def test_video_content_streams_and_settles(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == 'POST':
                return httpx.Response(200, json={'id': 'task-2', 'status': 'queued'})
            if request.url.path.endswith('/content'):
                return httpx.Response(200, content=b'\x00\x01video-bytes',
                                      headers={'content-type': 'video/mp4'})
            return httpx.Response(200, json={'id': 'task-2', 'status': 'in_progress'})

        with self._upstream(handler):
            self.client.post('/api/studio/videos', json={'model': 'minimax-video-h3', 'prompt': 'x'})
            self.assertEqual(int(self._log('task-2')['settled']), 0)
            response = self.client.get('/api/studio/videos/task-2/content')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.content, b'\x00\x01video-bytes')
        settled = self._log('task-2')
        self.assertEqual(int(settled['settled']), 1, '下载成功即说明任务完成，要补记')
        self.assertEqual(settled['task_status'], 'completed')

    def test_studio_rejects_mismatched_video_receipt_before_settlement_and_download(self) -> None:
        hits = []

        def handler(request: httpx.Request) -> httpx.Response:
            hits.append(request.url.path)
            if request.method == 'POST':
                return httpx.Response(200, json={'id': 'mine', 'status': 'queued'})
            return httpx.Response(200, json={
                'id': 'mine', 'task_id': 'other', 'status': 'completed', 'usage': {'credit': 2},
            })

        with self._upstream(handler):
            self.client.post('/api/studio/videos', json={'model': 'minimax-video-h3', 'prompt': 'x'})
            for path in ('/api/studio/videos/mine', '/api/studio/videos/mine/content'):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 502, response.text)
                self.assertEqual(response.json()['error']['code'], 'video_task_mismatch')
                self.assertNotIn('other', response.text)
        self.assertNotIn('/v1/videos/mine/content', hits)
        self.assertIsNone(self._log('other'))
        self.assertEqual(self._log('mine')['settled'], 0)
        self.assertEqual(media._media_slots.total, 0)

    def test_video_task_rejects_unsafe_id(self) -> None:
        hits: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            hits.append(request)
            return httpx.Response(200, json={'id': 'x', 'status': 'completed'})

        with self._upstream(handler):
            response = self.client.get('/api/studio/videos/' + 'x' * 300)
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(hits, [])

    def test_video_submit_error_is_recorded(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={'error': {'message': 'prompt is required'}})

        with self._upstream(handler):
            response = self.client.post('/api/studio/videos', json={
                'model': 'minimax-video-h3', 'realm': 'global',
            })
        self.assertEqual(response.status_code, 400, response.text)
        row = db.query_one('SELECT * FROM request_logs ORDER BY id DESC LIMIT 1')
        self.assertEqual(row['protocol'], 'video')
        self.assertEqual(row['realm'], 'global')
        self.assertIn('prompt is required', row['error'] or '')

    # ── 回执清洗的边界 ──────────────────────────────────────────────────

    # ── 会话边界与 CSRF ──────────────────────────────────

    def test_admin_api_token_cannot_use_studio_consumption_endpoints(self) -> None:
        token = tokensvc.create_token('studio-token', 'admin')['token']
        self.app.dependency_overrides.pop(security.require_admin, None)
        hits: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            hits.append(request)
            return httpx.Response(200, json={'data': []})

        with self._upstream(handler):
            for path, body in (
                ('/api/studio/images', {'model': 'hy-image-3.5', 'prompt': 'x'}),
                ('/api/studio/images/edits', {'model': 'hy-image-3.5', 'prompt': 'x'}),
                ('/api/studio/videos', {'model': 'minimax-video-h3', 'prompt': 'x'}),
                ('/api/studio/optimize-prompt', {'model': 'glm-5.2', 'prompt': 'x'}),
            ):
                with self.subTest(path=path):
                    response = self.client.post(
                        path, json=body, headers={'Authorization': f'Bearer {token}'})
                    self.assertEqual(response.status_code, 403, response.text)
                    self.assertIn('API Token', response.text)
        self.assertEqual(hits, [])

    def test_cookie_writes_reject_cross_site_same_site_and_non_json(self) -> None:
        hits: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            hits.append(request)
            return httpx.Response(200, json={'data': []})

        cases = (
            ({'Origin': 'https://evil.example', 'Sec-Fetch-Site': 'cross-site'}, 403),
            ({'Origin': 'https://sub.example.com', 'Sec-Fetch-Site': 'same-site'}, 403),
            ({'Origin': 'http://testserver', 'Sec-Fetch-Site': 'same-origin'}, 415),
            ({'Origin': '', 'Sec-Fetch-Site': ''}, 403),
        )
        with self._upstream(handler):
            for extra, want in cases:
                with self.subTest(extra=extra):
                    headers = {'Content-Type': 'text/plain', **extra}
                    response = self.client.post(
                        '/api/studio/images', content=json.dumps({'model': 'x', 'prompt': 'x'}),
                        headers=headers)
                    self.assertEqual(response.status_code, want, response.text)
        self.assertEqual(hits, [])

    def test_cookie_write_origin_survives_reverse_proxy_shapes(self) -> None:
        """反代改写 Host / 抹掉端口 / 不透传协议头时，同源请求不能被误伤。"""
        hits: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            hits.append(request)
            return httpx.Response(200, json={'data': []})

        body = {'model': 'hy-image-3.5', 'prompt': 'x'}
        # (对端是否可信代理, 请求头, 期望状态码)
        cases = (
            # 1Panel 默认模板：Host=$host（无端口）+ X-Forwarded-Proto，用户走 HTTPS 域名
            (True, {'Host': 'panel.example.com', 'X-Forwarded-Proto': 'https',
                    'Origin': 'https://panel.example.com',
                    'Sec-Fetch-Site': 'same-origin'}, 200),
            # 同上，但用户走非默认端口：靠 X-Forwarded-Port 还原
            (True, {'Host': 'panel.example.com', 'X-Forwarded-Proto': 'https',
                    'X-Forwarded-Port': '8443',
                    'Origin': 'https://panel.example.com:8443'}, 200),
            # 容器里看反代是网桥地址，不在可信网段：转发头不采信，
            # 靠浏览器同源声明 + 主机名对得上
            (False, {'Host': 'panel.example.com', 'X-Forwarded-Proto': 'https',
                     'Origin': 'https://panel.example.com',
                     'Sec-Fetch-Site': 'same-origin'}, 200),
            # 用户走 IP:非默认端口，反代用 $host 抹掉了端口
            (False, {'Host': '203.0.113.5', 'Origin': 'http://203.0.113.5:7866',
                     'Sec-Fetch-Site': 'same-origin'}, 200),
            # nginx 最简配置：Host 被改写成上游地址 / 容器名
            (False, {'Host': '127.0.0.1:7866', 'Origin': 'http://203.0.113.5:7866',
                     'Sec-Fetch-Site': 'same-origin'}, 200),
            (False, {'Host': 'wbm-manager-1:7866', 'Origin': 'http://203.0.113.5:7866',
                     'Sec-Fetch-Site': 'same-origin'}, 200),
            # 旧浏览器不发 Sec-Fetch-Site：严格比对，Host 对得上就放行
            (False, {'Host': '203.0.113.5:7866', 'Origin': 'http://203.0.113.5:7866'}, 200),
            # ── 以下必须仍然拒绝 ──
            # 旧浏览器 + 反代改写了 Host：服务端无从确认来源
            (False, {'Host': '127.0.0.1:7866', 'Origin': 'http://203.0.113.5:7866'}, 403),
            # 「同源」声明与已知的主机名对不上
            (False, {'Host': 'panel.example.com', 'Origin': 'https://evil.example',
                     'Sec-Fetch-Site': 'same-origin'}, 403),
            # 同站子域：即便端口一致也不行
            (False, {'Host': 'panel.example.com', 'Origin': 'https://sub.example.com',
                     'Sec-Fetch-Site': 'same-site'}, 403),
            # 可信反代给出的 X-Forwarded-Host 是另一个站点
            (True, {'Host': 'panel.example.com', 'X-Forwarded-Host': 'other.example.com',
                    'X-Forwarded-Proto': 'https',
                    'Origin': 'https://panel.example.com'}, 403),
            # 可信反代没给 X-Forwarded-Host：伪造的同名 Host 不能替代它
            (True, {'Host': '127.0.0.1:7866', 'X-Forwarded-Proto': 'https',
                    'Origin': 'https://evil.example'}, 403),
        )
        trusted_client = TestClient(self.app, client=('127.0.0.1', 50000))
        plain_client = TestClient(self.app)
        try:
            with mock.patch.object(config, 'CORS_ORIGINS', []), self._upstream(handler):
                for trusted, headers, want in cases:
                    with self.subTest(headers=headers):
                        client = trusted_client if trusted else plain_client
                        response = client.post('/api/studio/images', json=body, headers=headers)
                        self.assertEqual(response.status_code, want, response.text)
                        # 同站子域在更早一层（Sec-Fetch-Site）就被拒，报的是另一句文案。
                        if want == 403 and headers.get('Sec-Fetch-Site') != 'same-site':
                            self.assertIn('请求 Origin 与面板来源不一致', response.text)
                self.assertEqual(len(hits), sum(1 for _t, _h, want in cases if want == 200))
                # 显式登记公网来源后，不依赖浏览器声明也能通过。
                with mock.patch.object(config, 'CORS_ORIGINS', ['https://panel.example.com']):
                    response = plain_client.post(
                        '/api/studio/images', json=body,
                        headers={'Host': '127.0.0.1:7866', 'Origin': 'https://panel.example.com'})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(len(hits), sum(1 for _t, _h, want in cases if want == 200) + 1)
        finally:
            trusted_client.close()
            plain_client.close()

    def test_studio_task_errors_are_forced_json(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(502, content=b'<html>upstream down</html>',
                                  headers={'content-type': 'text/html'})

        with self._upstream(handler):
            response = self.client.get('/api/studio/videos/task-json')
        self.assertEqual(response.status_code, 502, response.text)
        self.assertTrue(response.headers['content-type'].startswith('application/json'))
        self.assertEqual(response.json()['error']['code'], 'upstream_error')

    def test_studio_video_content_rejects_non_video_mime(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == 'POST':
                return httpx.Response(200, json={'id': 'html-video', 'status': 'queued'})
            return httpx.Response(200, content=b'<script>alert(1)</script>',
                                  headers={'content-type': 'text/html',
                                           'content-disposition': 'inline; filename="x.html"'})

        with self._upstream(handler):
            self.client.post('/api/studio/videos', json={'model': 'minimax-video-h3', 'prompt': 'x'})
            response = self.client.get('/api/studio/videos/html-video/content')
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(response.json()['error']['code'], 'invalid_video_content')
        self.assertTrue(response.headers['content-type'].startswith('application/json'))

    def test_studio_slot_limits_concurrent_large_body_reads(self) -> None:
        original_read = media._read_body
        paths = (
            ('/api/studio/images', {'model': 'hy-image-3.5', 'prompt': 'x'}),
            ('/api/studio/images/edits', {'model': 'hy-image-3.5', 'prompt': 'x'}),
            ('/api/studio/videos', {'model': 'minimax-video-h3', 'prompt': 'x'}),
        )
        large_body = b'x' * (2 * 1024 * 1024)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={'data': []})

        for path, body in paths:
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
                    first = pool.submit(self.client.post, path, json=body)
                    try:
                        self.assertTrue(entered.wait(2))
                        second = pool.submit(
                            self.client.post, path, content=large_body,
                            headers={'Origin': 'http://testserver',
                                     'Content-Type': 'application/json'})
                        response = second.result(timeout=2)
                        self.assertEqual(response.status_code, 429, response.text)
                        self.assertEqual(response.json()['error']['code'], 'media_concurrency_limited')
                    finally:
                        release.set()
                    self.assertEqual(first.result(timeout=3).status_code, 200)
                self.assertEqual(calls, 1)
                self.assertEqual(media._media_slots.total, 0)

    def test_studio_slot_released_on_parse_and_read_exceptions(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={'data': []})

        with self._upstream(handler):
            for path in ('/api/studio/images', '/api/studio/images/edits', '/api/studio/videos'):
                with self.subTest(path=path):
                    response = self.client.post(path, content=b'{bad',
                                                headers={'Origin': 'http://testserver',
                                                         'Content-Type': 'application/json'})
                    self.assertEqual(response.status_code, 400, response.text)
                    self.assertEqual(media._media_slots.total, 0)
                    with mock.patch.object(media, '_read_body', side_effect=RuntimeError('read failed')):
                        with self.assertRaises(RuntimeError):
                            self.client.post(path, json={'model': 'x'})
                    self.assertEqual(media._media_slots.total, 0)

    def test_studio_content_preflight_records_usage(self) -> None:
        hits: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            hits.append(request.method + ' ' + request.url.path)
            if request.method == 'POST':
                return httpx.Response(200, json={'id': 'usage-content', 'status': 'queued'})
            if request.url.path.endswith('/content'):
                return httpx.Response(200, content=b'mp4', headers={'content-type': 'video/mp4'})
            return httpx.Response(200, json={
                'id': 'usage-content', 'status': 'completed',
                'usage': {'output_video_tokens': 120, 'credit': 57.14},
            })

        with self._upstream(handler):
            self.client.post('/api/studio/videos', json={'model': 'minimax-video-h3', 'prompt': 'x'})
            response = self.client.get('/api/studio/videos/usage-content/content')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.content, b'mp4')
        self.assertIn('GET /v1/videos/usage-content', hits, '直接下载前必须查询任务拿 usage')
        row = self._log('usage-content')
        self.assertEqual(row['settled'], 1)
        self.assertEqual(row['completion_tokens'], 120)
        self.assertAlmostEqual(row['credit'], 57.14)

    def test_studio_task_404_remains_retryable(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == 'POST':
                return httpx.Response(200, json={'id': 'gone-task', 'status': 'queued'})
            return httpx.Response(404, json={'error': {'message': 'not found'}})

        with self._upstream(handler):
            self.client.post('/api/studio/videos', json={'model': 'minimax-video-h3', 'prompt': 'x'})
            response = self.client.get('/api/studio/videos/gone-task')
        self.assertEqual(response.status_code, 404, response.text)
        row = self._log('gone-task')
        self.assertEqual(row['settled'], 0)
        self.assertEqual(row['task_status'], 'query_error')

    def test_clean_optimized_strips_wrappers(self) -> None:
        self.assertEqual(studio._clean_optimized('  「一只猫」 '), '一只猫')
        self.assertEqual(studio._clean_optimized('Prompt: a cat'), 'a cat')
        self.assertEqual(studio._clean_optimized('```text\n一只猫\n```'), '一只猫')
        self.assertEqual(studio._clean_optimized('一只猫'), '一只猫')


if __name__ == '__main__':
    unittest.main()

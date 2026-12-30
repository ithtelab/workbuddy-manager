"""Issue #510 回归测试：绑定账号分组的密钥严格在组内选号路由，绝不越界到组外账号。

复现现场（v2.12.2）：
  1. 用户在账号页「+ 添加分组」（默认与默认分组共用同一套上游地址，但拥有独立本地
     账号目录 `auths-<分组名>`），并在该分组内绑定账号；
  2. 创建 API 密钥并绑定该账号分组（页面与数据库均显示已绑定）；
  3. 使用该密钥发起请求时，`upstreamsvc.resolve_for_key` 返回同址分组记录，
     `forward_api_key` 自动沿用默认上游 `api_key`，请求被原封不动发往只读默认目录的
     默认上游实例，最终 100% 路由到了分组之外的默认池账号。

本测试套件覆盖：
  · 创建分组 → 绑定组内与组外账号 → 创建绑定分组的 API Key → 多次路由选号（轮询与权重）
  · 故障转移与组内重试（6004 模型冷却、临时 502 容错、预续期、拒绝时停止）
  · 模型与版本匹配（cn/global 版本隔离、11102 单号缺模型换号与模型级隔离）
  · 多协议入口一致性（/v1/chat/completions 流式与非流式、/v1/messages、/v1/responses、
    /v1/models、/v1/tools/search、/v1/credits）
  · 组内无可用账号（空组 / 全停用 / 跨版本无号 / 全员限流故障）时明确报错，零越界泄漏
  · 未绑定分组的全局密钥及异址独立上游密钥保持原有路由行为零回归
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from collections import OrderedDict
from pathlib import Path
from unittest import mock

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from fastapi.testclient import TestClient  # noqa: E402

from server import config, db, keysvc, security, upstreamsvc  # noqa: E402


UID_OUT_1 = 'out11111-0000-0000-0000-000000000001'
UID_OUT_2 = 'out22222-0000-0000-0000-000000000002'
UID_IN_1 = 'in111111-0000-0000-0000-000000000001'
UID_IN_2 = 'in222222-0000-0000-0000-000000000002'
UID_IN_GLB = 'inglb333-0000-0000-0000-000000000003'
UID_OTHER = 'other444-0000-0000-0000-000000000004'


def _sse_chat_bytes(
    content: str = 'ok',
    *,
    model: str = 'deepseek-v4.1-flash',
    reasoning: str = '',
    prompt_tokens: int = 12,
    completion_tokens: int = 6,
    credit: float = 0.05,
) -> bytes:
    """构造腾讯上游返回的标准 OpenAI 兼容 SSE 字节流。"""
    frames: list[str] = []
    if reasoning:
        frames.append('data: ' + json.dumps({
            'id': 'chatcmpl-g1',
            'object': 'chat.completion.chunk',
            'created': 1700000000,
            'model': model,
            'choices': [{'index': 0, 'delta': {'role': 'assistant', 'reasoning_content': reasoning}}],
        }, ensure_ascii=False))
    frames.append('data: ' + json.dumps({
        'id': 'chatcmpl-g1',
        'object': 'chat.completion.chunk',
        'created': 1700000000,
        'model': model,
        'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': content}}],
    }, ensure_ascii=False))
    frames.append('data: ' + json.dumps({
        'id': 'chatcmpl-g1',
        'object': 'chat.completion.chunk',
        'created': 1700000000,
        'model': model,
        'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}],
        'usage': {
            'prompt_tokens': prompt_tokens,
            'completion_tokens': completion_tokens,
            'total_tokens': prompt_tokens + completion_tokens,
            'credit': credit,
            'prompt_cache_hit_tokens': 8,
            'prompt_cache_miss_tokens': 4,
            'prompt_cache_write_tokens': 0,
        },
    }, ensure_ascii=False))
    frames.append('data: [DONE]')
    return ('\n\n'.join(frames) + '\n\n').encode('utf-8')


class _TencentAndDefaultUpstreamHarness:
    """同时模拟「默认上游 workbuddy2api（只含组外账号）」与「腾讯直连端点（按 Bearer 识别账号）」。

    通过 httpx.MockTransport 拦截所有出站 HTTP：
      · 打向 `http://default.wb2api:7863/*` 的请求 = 落入了默认上游（组外账号池 OUT_1/OUT_2）
      · 打向 `https://copilot.tencent.com/*` 或 `https://www.workbuddy.ai/*` 或
        `https://www.workbuddy.cn/*` 的请求 = 携带某个具体账号 `AT-<uid>` 直连腾讯
    由此可以 100% 精确断言每一次网关调用究竟选了哪个账号、是否误触默认池或组外账号。
    """

    def __init__(self) -> None:
        self.default_upstream_hits: list[tuple[str, str, dict]] = []
        self.tencent_hits: list[dict] = []
        # uid -> 自定义处理函数 (request, body_dict, path) -> httpx.Response
        self.account_behaviors: dict[str, object] = {}

    @staticmethod
    def _uid_from_auth(auth_header: str) -> str:
        if auth_header.lower().startswith('bearer at-refreshed-'):
            return auth_header[20:].strip()
        if auth_header.lower().startswith('bearer at-'):
            return auth_header[10:].strip()
        return auth_header

    def handler(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host or ''
        path = request.url.path
        auth_header = request.headers.get('authorization', '')
        raw_body = request.read()
        try:
            body = json.loads(raw_body.decode('utf-8')) if raw_body else {}
        except Exception:
            body = {}

        # 1) 默认上游实例（组外账号池）
        if host == 'default.wb2api':
            self.default_upstream_hits.append((request.method, str(request.url), dict(request.headers)))
            if path == '/v1/models':
                return httpx.Response(200, json={
                    'object': 'list',
                    'data': [{'id': 'deepseek-v4.1-flash', 'object': 'model'}],
                })
            if path == '/status':
                return httpx.Response(200, json={
                    'connected': True,
                    'accounts': [
                        {'uid': UID_OUT_1, 'nickname': '组外一号', 'credits': 9000,
                         'cooling': False, 'disabled': False},
                        {'uid': UID_OUT_2, 'nickname': '组外二号', 'credits': 8000,
                         'cooling': False, 'disabled': False},
                    ],
                })
            # 若分组密钥打到这里，即复现了 Issue #510（路由到了组外账号 OUT_1）
            if body.get('stream'):
                return httpx.Response(
                    200,
                    headers={'content-type': 'text/event-stream'},
                    content=_sse_chat_bytes(f'LEAKED_TO_OUTSIDE:{UID_OUT_1}'),
                )
            return httpx.Response(200, json={
                'id': 'chatcmpl-outside',
                'object': 'chat.completion',
                'model': body.get('model') or 'deepseek-v4.1-flash',
                'choices': [{
                    'index': 0,
                    'message': {'role': 'assistant', 'content': f'LEAKED_TO_OUTSIDE:{UID_OUT_1}'},
                    'finish_reason': 'stop',
                }],
                'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15},
            })

        # 2) 异址独立上游实例（用于回归测试「独立部署的第二套 workbuddy2api」）
        if host == 'dedicated.wb2api':
            self.default_upstream_hits.append((request.method, str(request.url), dict(request.headers)))
            return httpx.Response(200, json={
                'id': 'chatcmpl-dedicated',
                'object': 'chat.completion',
                'model': body.get('model') or 'deepseek-v4.1-flash',
                'choices': [{
                    'index': 0,
                    'message': {'role': 'assistant', 'content': 'DEDICATED_UPSTREAM_OK'},
                    'finish_reason': 'stop',
                }],
                'usage': {'prompt_tokens': 5, 'completion_tokens': 5, 'total_tokens': 10},
            })

        # 3) 腾讯上游接口（直连账号池选号）
        uid = self._uid_from_auth(auth_header)
        self.tencent_hits.append({
            'uid': uid,
            'method': request.method,
            'url': str(request.url),
            'path': path,
            'host': host,
            'model': body.get('model') if isinstance(body, dict) else None,
            'body': body,
            'headers': dict(request.headers),
        })

        # 令牌刷新端点
        if 'auth/token/refresh' in path or path.endswith('/refresh'):
            behavior = self.account_behaviors.get(f'refresh:{uid}')
            if callable(behavior):
                return behavior(request, body, path)
            return httpx.Response(200, json={
                'code': 0,
                'data': {
                    'accessToken': f'AT-{uid}',
                    'refreshToken': f'RT-NEW-{uid}',
                    'expiresIn': 7200,
                },
            })

        # 模型目录端点
        if path in ('/v3/config', '/v2/plugin/models', '/plugin/models') or 'models' in path:
            return httpx.Response(200, json={
                'code': 0,
                'data': {
                    'models': [
                        {'id': 'deepseek-v4.1-flash', 'name': 'DeepSeek V4.1 Flash',
                         'maxInputTokens': 128000, 'maxOutputTokens': 16384},
                        {'id': 'glm-5.2', 'name': 'GLM 5.2',
                         'maxInputTokens': 128000, 'maxOutputTokens': 8192},
                    ],
                },
            })

        # agenttool 搜索端点
        if path == '/agenttool/v1/search':
            behavior = self.account_behaviors.get(uid)
            if callable(behavior):
                return behavior(request, body, path)
            return httpx.Response(200, json={
                'code': 0,
                'msg': 'ok',
                'results': [{'title': f'hit-{uid}', 'url': 'https://example.com', 'snippet': 'ok'}],
                'total_results': 1,
                'response_time_ms': 12,
                'provider': 'bing',
            })

        # 对话端点（/v2/chat/completions 或 /console/chat/completions）
        behavior = self.account_behaviors.get(uid)
        if callable(behavior):
            return behavior(request, body, path)

        model = (body.get('model') if isinstance(body, dict) else '') or 'deepseek-v4.1-flash'
        return httpx.Response(
            200,
            headers={'content-type': 'text/event-stream'},
            content=_sse_chat_bytes(f'FROM_ACCOUNT:{uid}', model=model),
        )

    def make_client(self, timeout=30, *, connect=10, proxy=None, lane=''):
        transport = httpx.MockTransport(self.handler)
        return httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(timeout, connect=connect))


class Issue510GroupKeyRoutingTest(unittest.TestCase):
    """完整复现并验证 Issue #510 的全链路行为。"""

    def setUp(self) -> None:
        from server.routers import gateway
        window = mock.patch.object(gateway, '_rate', OrderedDict())
        window.start()
        self.addCleanup(window.stop)
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self._orig = (
            config.AUTH_DIR,
            config.DB_PATH,
            config.USERS_FILE,
            config.WB2API_BASE,
            config.TENCENT_BASE,
            config.UPSTREAM_CONFIG,
        )
        config.AUTH_DIR = root / 'auths'
        config.AUTH_DIR.mkdir()
        self.group_a_dir = root / 'auths-chenxiaoxxx'
        self.group_a_dir.mkdir()
        self.group_b_dir = root / 'auths-othergroup'
        self.group_b_dir.mkdir()
        config.DB_PATH = root / 'manager.db'
        config.USERS_FILE = root / 'users.json'
        config.WB2API_BASE = 'http://default.wb2api:7863'
        config.TENCENT_BASE = 'https://copilot.tencent.com'
        config.UPSTREAM_CONFIG = root / 'upstream-config.json'
        config.UPSTREAM_CONFIG.write_text(
            json.dumps({'server': {'api_key': 'default-up-secret'}}),
            encoding='utf-8',
        )

        db._conn = None
        db.connect()
        security.save_users({
            'secret': 'S' * 64,
            'users': [{'username': 'admin', 'role': 'admin', 'pwd_hash': security.make_hash('pw')}],
            'api_keys': [],
        })

        # 写入默认分组（组外）账号与其它分组账号
        self._write_account(config.AUTH_DIR, UID_OUT_1, nickname='组外一号')
        self._write_account(config.AUTH_DIR, UID_OUT_2, nickname='组外二号')
        self._write_account(self.group_b_dir, UID_OTHER, nickname='乙组账号')

        from server.main import app
        self.client = TestClient(app)
        login = self.client.post('/api/login', json={'username': 'admin', 'password': 'pw'})
        self.assertEqual(login.status_code, 200, login.text)
        self.client.cookies.update(dict(login.cookies))

        self.harness = _TencentAndDefaultUpstreamHarness()
        self._http_patch = mock.patch.object(config, 'http_client', side_effect=self.harness.make_client)
        self._http_patch.start()

    def tearDown(self) -> None:
        self._http_patch.stop()
        try:
            from server.services import accountcache, grouppool
            from server.routers import balance as balance_router
            grouppool.reset_state()
            accountcache.clear()
            balance_router._pool_cache.clear()
        except ImportError:
            pass
        self.client.cookies.clear()
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        (
            config.AUTH_DIR,
            config.DB_PATH,
            config.USERS_FILE,
            config.WB2API_BASE,
            config.TENCENT_BASE,
            config.UPSTREAM_CONFIG,
        ) = self._orig
        try:
            self._tmp.cleanup()
        except PermissionError:
            pass

    def _write_account(
        self,
        directory: Path,
        uid: str,
        *,
        nickname: str = '测试号',
        realm: str = 'cn',
        expires_offset: int = 3600,
        weight: float = 0.0,
        disabled: bool = False,
        refresh_token: str | None = None,
    ) -> Path:
        suffix = '.json.disabled' if disabled else '.json'
        path = directory / f'workbuddy-{uid}{suffix}'
        doc: dict = {
            'account': {'uid': uid, 'nickname': nickname, 'enterpriseId': ''},
            'auth': {
                'accessToken': f'AT-{uid}',
                'refreshToken': f'RT-{uid}' if refresh_token is None else refresh_token,
                'expiresAt': int(time.time()) + expires_offset,
                'domain': 'www.workbuddy.ai' if realm == 'global' else 'copilot.tencent.com',
                'realm': realm,
            },
        }
        if weight > 0:
            doc['weight'] = weight
        path.write_text(json.dumps(doc, ensure_ascii=False), encoding='utf-8')
        return path

    def _create_same_instance_group(self, name: str, auth_dir: Path) -> int:
        """完全模拟前端「账号页 → + 添加分组」（极简模式）创建的分组形态：
        base_url 沿用默认分组地址，api_key 为空，auth_dir 为独立分组目录。
        """
        resp = self.client.post('/api/upstreams', json={
            'name': name,
            'base_url': config.WB2API_BASE,
            'api_key': '',
            'auth_dir': str(auth_dir),
        })
        self.assertEqual(resp.status_code, 200, resp.text)
        return int(resp.json()['id'])

    def _create_key(self, name: str, *, upstream_id: int | None = None,
                    realm: str = '', models: list[str] | None = None) -> dict:
        resp = self.client.post('/api/keys', json={
            'name': name,
            'upstream_id': upstream_id,
            'realm': realm,
            'models': models or [],
        })
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    # ── 1) 核心复现与轮询选号 ─────────────────────────────────────────
    def test_bound_key_routes_exclusively_to_group_accounts_with_round_robin(self) -> None:
        """Issue #510 核心回归：绑定分组的密钥连续请求 6 次，100% 落在组内账号并均匀轮询，
        组外（默认池与其它分组）调用数为 0，请求日志准确记录组内账号。"""
        gid = self._create_same_instance_group('chenxiaoxxx', self.group_a_dir)
        self._write_account(self.group_a_dir, UID_IN_1, nickname='日向翔阳')
        self._write_account(self.group_a_dir, UID_IN_2, nickname='一海千鹤')

        created_key = self._create_key('chenxiao-key', upstream_id=gid, realm='cn',
                                       models=['deepseek-v4.1-flash'])
        # 页面列表可查看到该密钥已绑定分组
        listed = {k['id']: k for k in self.client.get('/api/keys').json()}
        self.assertEqual(listed[created_key['id']]['upstream_id'], gid)

        picked_uids: list[str] = []
        for _ in range(6):
            resp = self.client.post(
                '/v1/chat/completions',
                headers={'Authorization': f"Bearer {created_key['key']}"},
                json={
                    'model': 'deepseek-v4.1-flash',
                    'messages': [{'role': 'user', 'content': '你好'}],
                    'stream': False,
                },
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            content = resp.json()['choices'][0]['message']['content']
            self.assertNotIn('LEAKED_TO_OUTSIDE', content, '请求越界泄漏到了默认分组外的账号！')
            self.assertTrue(content.startswith('FROM_ACCOUNT:'))
            picked_uids.append(content.split(':', 1)[1])

        # 1) 100% 只命中所属分组内的两个账号
        self.assertEqual(set(picked_uids), {UID_IN_1, UID_IN_2})
        # 2) 等权重平滑轮询：6 次请求各命中 3 次
        self.assertEqual(picked_uids.count(UID_IN_1), 3)
        self.assertEqual(picked_uids.count(UID_IN_2), 3)
        # 3) 默认上游（组外池）与乙组账号一次都没被碰过
        self.assertEqual(self.harness.default_upstream_hits, [])
        self.assertTrue(all(h['uid'] in {UID_IN_1, UID_IN_2} for h in self.harness.tencent_hits))

        # 4) 请求日志准确写入组内账号昵称(uid8)，供页面核对与按账号筛选
        logs_resp = self.client.get('/api/logs', params={'key_id': str(created_key['id'])})
        self.assertEqual(logs_resp.status_code, 200)
        log_accounts = {item['account'] for item in logs_resp.json()['items']}
        self.assertEqual(log_accounts, {f'日向翔阳({UID_IN_1[:8]})', f'一海千鹤({UID_IN_2[:8]})'})

    def test_weighted_round_robin_respects_account_weight_inside_group(self) -> None:
        """组内账号配置不同手写权重（weight=2 vs weight=1）时，按 2:1 比例在组内选号。"""
        gid = self._create_same_instance_group('权重组', self.group_a_dir)
        self._write_account(self.group_a_dir, UID_IN_1, nickname='高权号', weight=2.0)
        self._write_account(self.group_a_dir, UID_IN_2, nickname='常权号', weight=1.0)
        key = self._create_key('w-key', upstream_id=gid, realm='cn')

        picked = []
        for _ in range(6):
            r = self.client.post(
                '/v1/chat/completions',
                headers={'Authorization': f"Bearer {key['key']}"},
                json={'model': 'glm-5.2', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': False},
            )
            self.assertEqual(r.status_code, 200, r.text)
            picked.append(r.json()['choices'][0]['message']['content'].split(':', 1)[1])

        self.assertEqual(picked.count(UID_IN_1), 4)
        self.assertEqual(picked.count(UID_IN_2), 2)
        self.assertEqual(self.harness.default_upstream_hits, [])

    # ── 2) 流式与多协议（Anthropic / Responses / Models / Search / Credits）──
    def test_streaming_and_all_protocols_stay_within_group(self) -> None:
        """流式 Chat、Anthropic /v1/messages、Responses /v1/responses、/v1/models、
        /v1/tools/search、/v1/credits 全部严格限定在所属分组内。"""
        gid = self._create_same_instance_group('全协议组', self.group_a_dir)
        self._write_account(self.group_a_dir, UID_IN_1, nickname='组内唯一号')
        key = self._create_key('proto-key', upstream_id=gid, realm='cn')
        auth = {'Authorization': f"Bearer {key['key']}"}

        # 1) Chat 流式
        r_stream = self.client.post(
            '/v1/chat/completions',
            headers=auth,
            json={'model': 'deepseek-v4.1-flash', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': True},
        )
        self.assertEqual(r_stream.status_code, 200)
        self.assertIn(f'FROM_ACCOUNT:{UID_IN_1}', r_stream.text)
        self.assertIn('[DONE]', r_stream.text)

        # 2) Anthropic 非流式与流式
        r_anth = self.client.post(
            '/v1/messages',
            headers={'x-api-key': key['key']},
            json={'model': 'deepseek-v4.1-flash', 'max_tokens': 64,
                  'messages': [{'role': 'user', 'content': 'hi'}], 'stream': False},
        )
        self.assertEqual(r_anth.status_code, 200, r_anth.text)
        self.assertEqual(r_anth.json()['content'][0]['text'], f'FROM_ACCOUNT:{UID_IN_1}')

        r_anth_s = self.client.post(
            '/v1/messages',
            headers={'x-api-key': key['key']},
            json={'model': 'deepseek-v4.1-flash', 'max_tokens': 64,
                  'messages': [{'role': 'user', 'content': 'hi'}], 'stream': True},
        )
        self.assertEqual(r_anth_s.status_code, 200)
        self.assertIn(f'FROM_ACCOUNT:{UID_IN_1}', r_anth_s.text)

        # 3) Responses 非流式与流式
        r_resp = self.client.post(
            '/v1/responses',
            headers=auth,
            json={'model': 'deepseek-v4.1-flash', 'input': 'hi', 'stream': False},
        )
        self.assertEqual(r_resp.status_code, 200, r_resp.text)
        self.assertIn(f'FROM_ACCOUNT:{UID_IN_1}', json.dumps(r_resp.json(), ensure_ascii=False))

        r_resp_s = self.client.post(
            '/v1/responses',
            headers=auth,
            json={'model': 'deepseek-v4.1-flash', 'input': 'hi', 'stream': True},
        )
        self.assertEqual(r_resp_s.status_code, 200)
        self.assertIn(f'FROM_ACCOUNT:{UID_IN_1}', r_resp_s.text)

        # 4) /v1/models 只用组内账号，不碰默认池
        r_models = self.client.get('/v1/models', headers=auth)
        self.assertEqual(r_models.status_code, 200, r_models.text)
        model_ids = [m['id'] for m in r_models.json()['data']]
        self.assertIn('deepseek-v4.1-flash', model_ids)

        # 5) /v1/tools/search 只用组内账号
        r_search = self.client.post('/v1/tools/search', headers=auth, json={'query': 'test'})
        self.assertEqual(r_search.status_code, 200, r_search.text)
        self.assertEqual(r_search.json()['results'][0]['title'], f'hit-{UID_IN_1}')

        # 全程默认上游（组外池）零命中，腾讯侧只见过 UID_IN_1
        self.assertEqual(self.harness.default_upstream_hits, [])
        self.assertEqual({h['uid'] for h in self.harness.tencent_hits}, {UID_IN_1})

    # ── 3) 组内故障转移、冷却与自动续期重试 ──────────────────────────
    def test_rate_limit_stops_request_but_keeps_local_model_cooldown(self) -> None:
        """真实的 6004 不能换号重放，后续独立请求才允许根据模型冷却预选账号。"""
        gid = self._create_same_instance_group('容灾组', self.group_a_dir)
        self._write_account(self.group_a_dir, UID_IN_1, nickname='限流号')
        self._write_account(self.group_a_dir, UID_IN_2, nickname='健康号')
        key = self._create_key('retry-key', upstream_id=gid, realm='cn')

        in1_calls = 0

        def fail_429(_req, _body, _path):
            nonlocal in1_calls
            in1_calls += 1
            return httpx.Response(429, json={
                'code': 6004,
                'msg': '请求过于频繁，将在 2099-01-01 00:00:00 UTC+8 重置',
            })

        self.harness.account_behaviors[UID_IN_1] = fail_429

        # 本次请求只发送一次，返回限流。
        r1 = self.client.post(
            '/v1/chat/completions',
            headers={'Authorization': f"Bearer {key['key']}"},
            json={'model': 'deepseek-v4.1-flash', 'messages': [{'role': 'user', 'content': '1'}], 'stream': False},
        )
        self.assertEqual(r1.status_code, 429, r1.text)
        self.assertEqual(r1.json()['error']['code'], 'rate_limit_exceeded')
        self.assertEqual([hit['uid'] for hit in self.harness.tencent_hits], [UID_IN_1])
        self.assertEqual(in1_calls, 1)

        # 第 2、3 次同一模型请求：IN_1 在该模型上冷却中，直接选 IN_2，不再白撞 IN_1
        for _ in range(2):
            r_next = self.client.post(
                '/v1/chat/completions',
                headers={'Authorization': f"Bearer {key['key']}"},
                json={'model': 'deepseek-v4.1-flash', 'messages': [{'role': 'user', 'content': '2'}], 'stream': False},
            )
            self.assertEqual(r_next.status_code, 200)
            self.assertEqual(r_next.json()['choices'][0]['message']['content'], f'FROM_ACCOUNT:{UID_IN_2}')
        self.assertEqual(in1_calls, 1, '6004 冷却期间不应重复请求被限流的账号')

        # 但换另一个未限流的模型 glm-5.2：6004 是模型级冷却，IN_1 对其它模型仍可恢复参选
        self.harness.account_behaviors.pop(UID_IN_1, None)
        seen_other_model = set()
        for _ in range(4):
            r_other = self.client.post(
                '/v1/chat/completions',
                headers={'Authorization': f"Bearer {key['key']}"},
                json={'model': 'glm-5.2', 'messages': [{'role': 'user', 'content': '3'}], 'stream': False},
            )
            self.assertEqual(r_other.status_code, 200)
            seen_other_model.add(r_other.json()['choices'][0]['message']['content'].split(':', 1)[1])
        self.assertEqual(seen_other_model, {UID_IN_1, UID_IN_2})
        self.assertEqual(self.harness.default_upstream_hits, [])

    def test_request_errors_in_first_event_do_not_cool_down_group(self) -> None:
        """HTTP 200 的首帧也会报参数错误。换号不能修复请求，更不该使全组 503。"""
        from server.services import grouppool

        gid = self._create_same_instance_group('请求校验', self.group_a_dir)
        for uid in (UID_IN_1, UID_IN_2):
            self._write_account(self.group_a_dir, uid)
        key = self._create_key('invalid-body', upstream_id=gid, realm='cn')
        auth = {'Authorization': f"Bearer {key['key']}"}
        body = {'model': 'glm-5.2', 'messages': [{'role': 'user', 'content': 'hi'}]}

        for stream in (False, True):
            for code, event in (
                ('11101', {'code': 11101, 'msg': 'unsupported content type'}),
                ('11133', {'error': {'code': '11133', 'message': 'invalid tool schema'}}),
                ('11148', {'error': {'message': json.dumps({'code': 11148, 'msg': 'invalid history'})}}),
            ):
                with self.subTest(stream=stream, code=code):
                    grouppool.reset_state()
                    raw = ('data: ' + json.dumps(event) + '\n\n').encode()
                    self.harness.tencent_hits.clear()
                    for uid in (UID_IN_1, UID_IN_2):
                        self.harness.account_behaviors[uid] = lambda *_: httpx.Response(200, content=raw)
                    result = self.client.post('/v1/chat/completions', headers=auth,
                                              json={**body, 'stream': stream})
                    self.assertEqual(result.status_code, 400, result.text)
                    self.assertEqual(result.json()['error']['code'], code)
                    self.assertEqual(len(self.harness.tencent_hits), 1)
                    self.harness.account_behaviors.clear()
                    self.assertEqual(self.client.post('/v1/chat/completions', headers=auth,
                                                      json=body).status_code, 200)
                    status = self.client.get('/api/upstream/status', params={'upstream_id': gid}).json()
                    self.assertEqual(status['healthy'], 2)
                    self.assertTrue(all(a['err_total'] == 0 for a in status['accounts']))
        self.assertEqual(self.harness.default_upstream_hits, [])

    def test_model_cooldown_preserves_other_models_and_error_code(self) -> None:
        """命中过期前的模型台账时，仍须区分模型缺失、限流及全组不可用。"""
        import datetime

        gid = self._create_same_instance_group('模型限制', self.group_a_dir)
        self._write_account(self.group_a_dir, UID_IN_1)
        key = self._create_key('blocked-model', upstream_id=gid, realm='cn')
        auth = {'Authorization': f"Bearer {key['key']}"}

        def chat(model):
            return self.client.post('/v1/chat/completions', headers=auth, json={
                'model': model, 'messages': [{'role': 'user', 'content': 'hi'}]})

        for model, upstream_status, code, want in (
            ('model-a', 429, 6004, 429),
            ('model-b', 400, 11102, 404),
        ):
            with self.subTest(model=model):
                self.harness.account_behaviors[UID_IN_1] = lambda *_: httpx.Response(
                    upstream_status, json={'code': code, 'msg': 'model unavailable'})
                self.harness.tencent_hits.clear()
                for _ in range(2):
                    response = chat(model)
                    self.assertEqual(response.status_code, want, response.text)
                    if want == 429:
                        self.assertGreater(int(response.headers['retry-after']), 0)
                    else:
                        self.assertNotIn('retry-after', response.headers)
                self.assertEqual(len(self.harness.tencent_hits), 1, '冷却中的模型不应重发')
                status = self.client.get('/api/upstream/status', params={'upstream_id': gid}).json()
                self.assertEqual(status['healthy'], 1)
                self.assertEqual(status['cooling'], 0)
                self.assertEqual(status['realm_totals']['cn']['healthy'], 1)
                account = status['accounts'][0]
                self.assertFalse(account['cooling'])
                block = next(b for b in account['rate_limited_models'] if b['model'] == model)
                self.assertGreater(datetime.datetime.fromisoformat(block['until']).timestamp(), time.time())
                self.assertIn(str(code), block['reason'])
        self.harness.account_behaviors.clear()
        self.assertEqual(chat('model-c').status_code, 200)
        self.assertEqual(self.harness.default_upstream_hits, [])

    def test_full_group_cooldown_is_not_reported_as_a_missing_model(self) -> None:
        """真实账号级冷却优先于残留的模型级台账，不能编造 404。"""
        gid = self._create_same_instance_group('全号冷却', self.group_a_dir)
        self._write_account(self.group_a_dir, UID_IN_1)
        key = self._create_key('account-cooling', upstream_id=gid, realm='cn')
        auth = {'Authorization': f"Bearer {key['key']}"}

        def chat(model):
            return self.client.post('/v1/chat/completions', headers=auth, json={
                'model': model, 'messages': [{'role': 'user', 'content': 'hi'}]})

        self.harness.account_behaviors[UID_IN_1] = lambda *_: httpx.Response(
            400, json={'code': 11102, 'msg': 'service info not found'})
        self.assertEqual(chat('model-a').status_code, 404)
        self.harness.account_behaviors[UID_IN_1] = lambda *_: httpx.Response(
            402, json={'code': 14018, 'msg': 'insufficient credit'})
        self.assertEqual(chat('model-b').status_code, 503)
        result = chat('model-a')
        self.assertEqual(result.status_code, 503)
        self.assertEqual(result.json()['error']['code'], 'no_healthy_account')
        status = self.client.get('/api/upstream/status', params={'upstream_id': gid}).json()
        self.assertEqual(status['cooling'], 1)
        self.assertEqual(status['healthy'], 0)
        self.assertEqual(len(self.harness.tencent_hits), 2)
        self.assertEqual(self.harness.default_upstream_hits, [])

    def test_timed_failures_keep_original_deadline_on_cached_requests(self) -> None:
        from server.services import grouppool

        gid = self._create_same_instance_group('等待组', self.group_a_dir)
        self._write_account(self.group_a_dir, UID_IN_1)
        self._write_account(self.group_a_dir, UID_IN_GLB, realm='global')
        key = self._create_key('cooldown', upstream_id=gid, realm='cn')
        auth = {'Authorization': f"Bearer {key['key']}"}
        for path, stream in (('/v1/chat/completions', True), ('/v1/chat/completions', False),
                             ('/v1/tools/search', False)):
            for status, code in ((429, 6004), (429, 429), (503, 503)):
                with self.subTest(path=path, stream=stream, status=status, code=code):
                    grouppool.reset_state()
                    self.harness.tencent_hits.clear()
                    self.harness.account_behaviors[UID_IN_1] = lambda *_: httpx.Response(
                        status, headers={'Retry-After': '307'},
                        json={'code': code, 'msg': 'unavailable', 'accessToken': 'private-credential'})
                    search = path.endswith('search')
                    body = {'query': 'q'} if search else {
                        'model': 'chat', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': stream}
                    for wanted in (status, 429 if not search and code == 6004 else 503):
                        response = self.client.post(path, headers=auth, json=body)
                        self.assertEqual(response.status_code, wanted, response.text)
                        self.assertTrue(304 <= int(response.headers['retry-after']) <= 307)
                        self.assertNotIn('private-credential', response.text)
                        if wanted == 503:
                            self.assertEqual(response.json()['error']['reason'], 'cooling')
                    self.assertEqual([h['uid'] for h in self.harness.tencent_hits], [UID_IN_1])
        self.assertEqual(self.harness.default_upstream_hits, [])

    def test_definitive_auth_refusal_does_not_refresh_or_replay(self) -> None:
        from server.services import grouppool

        gid = self._create_same_instance_group('认证异常', self.group_a_dir)
        self._write_account(self.group_a_dir, UID_IN_1, weight=20)
        self._write_account(self.group_a_dir, UID_IN_2, weight=1)
        key = self._create_key('reauth', upstream_id=gid, realm='cn')
        auth = {'Authorization': f"Bearer {key['key']}"}
        challenge = 'Bearer error="invalid_token", error_description="token revoked private-diagnostic"'
        for stream in (False, True):
            for status, headers, payload, want in (
                (401, {'WWW-Authenticate': challenge}, {'requestId': 'private-id'}, 'token_revoked'),
                (401, {}, {'msg': 'private-login'}, 'auth_rejected'),
                (401, {}, {'code': 12153, 'msg': 'private-session'}, 'session_dead'),
                (401, {}, {'code': 'token_expired', 'msg': 'private-token'}, 'token_expired'),
                (403, {}, {'code': 11140, 'msg': 'unusual activity private-user'}, 'account_restricted'),
                (200, {}, {'code': 11140, 'displayMsg': {'zh': '账号存在异常行为'}}, 'account_restricted'),
            ):
                with self.subTest(stream=stream, code=want):
                    grouppool.reset_state()
                    self.harness.tencent_hits.clear()
                    self.harness.account_behaviors[UID_IN_1] = lambda *_: httpx.Response(
                        status, headers=headers, json=payload)
                    with mock.patch.object(grouppool, '_try_refresh_account_token') as refresh:
                        response = self.client.post('/v1/chat/completions', headers=auth, json={
                            'model': 'chat', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': stream})
                    self.assertEqual(response.status_code, 503, response.text)
                    self.assertEqual(response.json()['error']['code'], want)
                    self.assertNotIn('private-', response.text)
                    self.assertNotIn('www-authenticate', response.headers)
                    refresh.assert_not_called()
                    self.assertEqual([h['uid'] for h in self.harness.tencent_hits], [UID_IN_1])

    def test_html_gateway_401_stops_dispatch_without_account_state(self) -> None:
        from server.services import grouppool

        gid = self._create_same_instance_group('网关暂不可用', self.group_a_dir)
        self._write_account(self.group_a_dir, UID_IN_1, weight=20)
        self._write_account(self.group_a_dir, UID_IN_2, weight=1)
        key = self._create_key('gateway', upstream_id=gid, realm='cn')
        auth = {'Authorization': f"Bearer {key['key']}"}
        raw = b'<html>APISIX 401 Authorization Required private-fixture access token revoked</html>'
        for uid in (UID_IN_1, UID_IN_2):
            self.harness.account_behaviors[uid] = lambda *_: httpx.Response(401, content=raw)
        with mock.patch.object(grouppool, '_try_refresh_account_token') as refresh:
            for count, stream in enumerate((False, True, False, True), start=1):
                response = self.client.post('/v1/chat/completions', headers=auth, json={
                    'model': 'chat', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': stream})
                self.assertEqual(response.status_code, 503, response.text)
                self.assertEqual(response.json()['error']['code'], 'auth_gateway_unavailable')
                self.assertNotIn('private-fixture', response.text)
                self.assertEqual(len(self.harness.tencent_hits), count)
            refresh.assert_not_called()
        status = self.client.get('/api/upstream/status', params={'upstream_id': gid}).json()
        self.assertEqual(status['healthy'], 2)
        self.assertEqual(status['cooling'], 0)
        self.assertEqual(self.harness.default_upstream_hits, [])

    def test_channel_check_after_partial_output_is_never_replayed(self) -> None:
        gid = self._create_same_instance_group('中途失败', self.group_a_dir)
        self._write_account(self.group_a_dir, UID_IN_1)
        key = self._create_key('partial', upstream_id=gid, realm='cn')
        cases = (
            (b'{"code":11128,"msg":"channel verification"}', 400, 'channel_check_rejected'),
            (b'{"error":{"code":"stream_error","message":"interrupted"}}', 502, 'upstream_stream_error'),
        )
        for count, (error, status, code) in enumerate(cases, start=1):
            with self.subTest(code=code):
                raw = b'data: {"choices":[{"delta":{"content":"answer"}}]}\n\ndata: ' + error + b'\n\n'
                self.harness.account_behaviors[UID_IN_1] = lambda *_, raw=raw: httpx.Response(200, content=raw)
                result = self.client.post('/v1/chat/completions', headers={'Authorization': f"Bearer {key['key']}"},
                                          json={'model': 'chat', 'messages': [{'role': 'user', 'content': 'hi'}]})
                self.assertEqual(result.status_code, status, result.text)
                self.assertEqual(result.json()['error']['code'], code)
                self.assertNotIn('answer', result.text)
                self.assertEqual(len(self.harness.tencent_hits), count)
                self.assertEqual(self.harness.default_upstream_hits, [])

    def test_late_refusal_after_relogin_or_file_update_does_not_disable_new_credentials(self) -> None:
        from server.services import grouppool

        gid = self._create_same_instance_group('并发重登', self.group_a_dir)
        group = {'id': gid, 'auth_dir': str(self.group_a_dir) + '/'}
        key = self._create_key('late-refusal', upstream_id=gid, realm='cn')
        auth = {'Authorization': f"Bearer {key['key']}"}
        for path, stream in (('/v1/chat/completions', True), ('/v1/chat/completions', False),
                             ('/v1/tools/search', False)):
            for replace in (True, False):
                with self.subTest(path=path, stream=stream, replace=replace):
                    grouppool.reset_state()
                    account = self._write_account(self.group_a_dir, UID_IN_1)

                    def delayed(*_):
                        if replace:
                            data = json.loads(account.read_text(encoding='utf-8'))
                            data['auth']['accessToken'] = 'new-at'
                            account.write_text(json.dumps(data), encoding='utf-8')
                        else:
                            grouppool.clear_local_relogin(group, UID_IN_1)
                        return httpx.Response(401, json={'msg': 'access token revoked'})

                    self.harness.account_behaviors[UID_IN_1] = delayed
                    body = {'query': 'q'} if path.endswith('search') else {
                        'model': 'chat', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': stream}
                    result = self.client.post(path, headers=auth, json=body)
                    self.assertEqual(result.status_code, 503)
                    self.assertEqual(result.json()['error']['code'], 'account_changed')
                    rt = grouppool._runtime_for(grouppool._group_key(group), UID_IN_1)
                    self.assertEqual((rt.err_total, rt.in_flight, rt.cool_until), (0, 0, 0))
                    self.assertFalse(rt.disabled)
                    self.assertFalse(rt.auth_failure)

    def test_channel_check_stops_before_console_or_another_account(self) -> None:
        """渠道拒绝需要原样终止，不能更换路径或账号。"""
        gid = self._create_same_instance_group('自愈组', self.group_a_dir)
        self._write_account(self.group_a_dir, UID_IN_1, nickname='渠道校验号', weight=20)
        self._write_account(self.group_a_dir, UID_IN_2, weight=1)
        key = self._create_key('heal-key', upstream_id=gid, realm='cn')

        def channel_check_on_v2(_req, body, path):
            if path.startswith('/v2/'):
                return httpx.Response(400, json={'code': '11-128', 'msg': '未通过渠道校验 official client required'})
            return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                                  content=_sse_chat_bytes(f'CONSOLE_OK:{UID_IN_1}', model=body.get('model') or 'glm-5.2'))

        self.harness.account_behaviors[UID_IN_1] = channel_check_on_v2
        r = self.client.post(
            '/v1/chat/completions',
            headers={'Authorization': f"Bearer {key['key']}"},
            json={'model': 'glm-5.2', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': False},
        )
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json()['error']['code'], 'channel_check_rejected')
        self.assertEqual([h['uid'] for h in self.harness.tencent_hits], [UID_IN_1])
        self.assertEqual(self.harness.default_upstream_hits, [])

    # ── 4) 模型与版本匹配场景 ────────────────────────────────────────
    def test_denied_chat_is_never_replayed_on_another_path_or_account(self) -> None:
        from server.services import grouppool

        class Incomplete(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'{"code":12153,"msg":"token revoked'
                raise httpx.ReadError('private-marker')

        gid = self._create_same_instance_group('拒绝测试', self.group_a_dir)
        self._write_account(self.group_a_dir, UID_IN_1, weight=20)
        self._write_account(self.group_a_dir, UID_IN_2, weight=1)
        key = self._create_key('denied', upstream_id=gid, realm='cn')
        auth = {'Authorization': f"Bearer {key['key']}"}
        wait = {'Retry-After': '73'}
        cases = (
            (403, {}, b'<html>WAF private-marker</html>', 503, 'auth_gateway_unavailable'),
            (403, {}, b'Forbidden private-marker', 503, 'no_healthy_account'),
            (429, wait, b'private-marker', 429, 'rate_limit_exceeded'),
            (429, wait, b'{"code":6020,"msg":"private-marker"}', 429, 'upstream_queue'),
            (502, wait, b'private-marker', 503, 'no_healthy_account'),
            (502, {}, b'{"retry_policy":{"retry":false}}', 503, 'no_healthy_account'),
            (404, {}, b'{"retry_policy":{"retry":false}}', 503, 'no_healthy_account'),
            (405, wait, b'{"msg":"Method Not Allowed"}', 503, 'no_healthy_account'),
            (404, {}, b'{"code":11158,"msg":"private-marker"}', 403, '11158'),
            (404, {}, b'{"code":12153,"msg":"private-marker"}', 503, 'auth_gateway_unavailable'),
            (400, {}, b'{"code":11140,"msg":"provider rate-limiting private-marker"}',
             429, 'rate_limit_exceeded'),
            (200, {}, b'data: {"error":{"code":11128,"message":"channel verification"}}\n\n',
             400, 'channel_check_rejected'),
            (200, {}, b'data: {"code":"11-128","msg":"blocked by security policy"}\n\n',
             400, 'content_blocked'),
            (200, {}, b'{"error":{"code":11158,"message":"private-marker"}}', 403, '11158'),
            (200, {}, b'{"code":11102,"retry_policy":{"retry":false}}', 404, 'model_not_found'),
            (302, {'Location': 'https://elsewhere.invalid/'}, b'', 503, 'auth_gateway_unavailable'),
            (401, {}, None, 503, 'auth_gateway_unavailable'),
            (429, wait, None, 429, 'rate_limit_exceeded'),
        )
        for stream in (False, True):
            for status, headers, raw, expected, code in cases:
                with self.subTest(stream=stream, status=status, code=code, raw=raw):
                    grouppool.reset_state()
                    self.harness.tencent_hits.clear()

                    def reject(*_):
                        if raw is None:
                            return httpx.Response(status, headers=headers, stream=Incomplete())
                        return httpx.Response(status, headers=headers, content=raw)

                    self.harness.account_behaviors[UID_IN_1] = reject
                    result = self.client.post('/v1/chat/completions', headers=auth, json={
                        'model': 'chat', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': stream})
                    self.assertEqual([h['uid'] for h in self.harness.tencent_hits], [UID_IN_1])
                    self.assertEqual(result.status_code, expected, result.text)
                    self.assertEqual(result.json()['error']['code'], code)
                    self.assertNotIn('private-marker', result.text)
                    if headers == wait:
                        self.assertIn(int(result.headers['retry-after']), (72, 73))

    def test_realm_and_model_matching_inside_group(self) -> None:
        """组内同时含 cn 与 global 账号时按请求模型版本精准选号；单号报 11102 自动换组内另一号。"""
        gid = self._create_same_instance_group('双域组', self.group_a_dir)
        self._write_account(self.group_a_dir, UID_IN_1, nickname='国内一号', realm='cn')
        self._write_account(self.group_a_dir, UID_IN_2, nickname='国内二号', realm='cn')
        self._write_account(self.group_a_dir, UID_IN_GLB, nickname='国际一号', realm='global')
        key = self._create_key('unlimited-realm-key', upstream_id=gid, realm='')

        # 国际版模型只命中 UID_IN_GLB
        r_glb = self.client.post(
            '/v1/chat/completions',
            headers={'Authorization': f"Bearer {key['key']}"},
            json={'model': 'global:gpt-5.4', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': False},
        )
        self.assertEqual(r_glb.status_code, 200, r_glb.text)
        self.assertEqual(r_glb.json()['choices'][0]['message']['content'], f'FROM_ACCOUNT:{UID_IN_GLB}')

        # 国内一号没有 special-model（报 11102），自动换国内二号成功；全组都没有则回 404 model_not_found
        self.harness.account_behaviors[UID_IN_1] = lambda _r, b, _p: (
            httpx.Response(404, json={'code': 11102, 'msg': 'service info not found'})
            if b.get('model') == 'special-model'
            else httpx.Response(200, headers={'content-type': 'text/event-stream'},
                                content=_sse_chat_bytes(f'FROM_ACCOUNT:{UID_IN_1}'))
        )
        r_sp = self.client.post(
            '/v1/chat/completions',
            headers={'Authorization': f"Bearer {key['key']}"},
            json={'model': 'special-model', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': False},
        )
        self.assertEqual(r_sp.status_code, 200, r_sp.text)
        self.assertEqual(r_sp.json()['choices'][0]['message']['content'], f'FROM_ACCOUNT:{UID_IN_2}')

        # 若两个国内号都报 11102 → 网关按统一契约回 404 model_not_found，绝不去找组外账号
        self.harness.account_behaviors[UID_IN_2] = lambda _r, _b, _p: httpx.Response(
            404, json={'code': 11102, 'msg': 'service info not found'})
        r_missing = self.client.post(
            '/v1/chat/completions',
            headers={'Authorization': f"Bearer {key['key']}"},
            json={'model': 'special-model', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': False},
        )
        self.assertEqual(r_missing.status_code, 404, r_missing.text)
        self.assertEqual(r_missing.json()['error']['code'], 'model_not_found')
        self.assertEqual(self.harness.default_upstream_hits, [])

    # ── 5) 组内无可用账号时绝不越界泄漏到组外 ────────────────────────
    def test_empty_group_has_no_account_to_backfill(self) -> None:
        """本地直接拒绝的请求不会出现在默认上游日志中，不能等到超时后误报警。"""
        gid = self._create_same_instance_group('空分组', self.group_a_dir)
        key = self._create_key('local-no-account', upstream_id=gid)
        auth = {'Authorization': f"Bearer {key['key']}"}
        for path in ('/v1/chat/completions', '/v1/messages', '/v1/responses'):
            for stream in (False, True):
                with self.subTest(path=path, stream=stream):
                    body = {'model': 'glm-5.2', 'stream': stream, 'max_tokens': 20,
                            'messages': [{'role': 'user', 'content': 'hi'}]}
                    if path == '/v1/responses':
                        body = {'model': 'glm-5.2', 'stream': stream, 'input': 'hi'}
                    response = self.client.post(path, headers=auth, json=body)
                    self.assertEqual(response.status_code, 503)
                    self.assertNotIn('空分组', response.text)
                    row = self.client.get('/api/logs').json()['items'][0]
                    self.assertIsNone(row['account'])
                    self.assertIs(row['account_expected'], False)
        self.assertEqual(self.client.get('/api/logs', params={'account': 'none'}).json()['total'], 0)
        self.assertEqual(self.harness.default_upstream_hits, [])
        self.assertEqual(self.harness.tencent_hits, [])

    def test_group_diagnostics_keep_account_and_transport_secrets_private(self) -> None:
        from server.services import grouppool

        gid = self._create_same_instance_group('private-team', self.group_a_dir)
        self._write_account(self.group_a_dir, UID_IN_1, nickname='private-user')
        key = self._create_key('private-test', upstream_id=gid)
        headers = {'Authorization': f"Bearer {key['key']}"}

        def disconnected(*_):
            raise httpx.ConnectError('cannot connect to https://user:secret@proxy.internal:8080')

        self.harness.account_behaviors[UID_IN_1] = disconnected
        for paused in (True, False):
            for stream in (True, False):
                with self.subTest(paused=paused, stream=stream):
                    grouppool.reset_state()
                    with mock.patch.object(grouppool, '_account_paused', return_value=paused):
                        response = self.client.post('/v1/chat/completions', headers=headers, json={
                            'model': 'glm-5.2', 'stream': stream,
                            'messages': [{'role': 'user', 'content': 'hi'}]})
                    self.assertEqual(response.status_code, 503)
                    self.assertNotIn(grouppool.GROUP_ACCOUNT_HEADER, response.headers)
                    for private in ('private-team', 'private-user', UID_IN_1[:8], 'secret', 'proxy.internal'):
                        self.assertNotIn(private, response.text)
                    row = self.client.get('/api/logs').json()['items'][0]
                    self.assertIn('private-user', row['account'])
                    self.assertNotIn('secret', row['error'])
                    self.assertIn('保护性暂停' if paused else '上游连接失败', row['error'])

    def test_never_leaks_to_outside_accounts_when_group_has_no_available_account(self) -> None:
        """空分组、全部停用、无对应版本账号、或组内全部故障时，一律报错拒绝，绝不回落默认池。"""
        gid = self._create_same_instance_group('空与故障组', self.group_a_dir)
        key = self._create_key('strict-key', upstream_id=gid, realm='')
        auth = {'Authorization': f"Bearer {key['key']}"}

        # 情况 A：分组内没有任何账号（而默认分组有健康的 OUT_1 / OUT_2）
        r_empty = self.client.post(
            '/v1/chat/completions',
            headers=auth,
            json={'model': 'deepseek-v4.1-flash', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': False},
        )
        self.assertEqual(r_empty.status_code, 503, r_empty.text)
        self.assertNotIn('LEAKED_TO_OUTSIDE', r_empty.text)

        # 情况 B：分组内只有被面板停用的账号（.json.disabled）
        disabled_file = self._write_account(self.group_a_dir, UID_IN_1, nickname='已停用号', disabled=True)
        r_disabled = self.client.post(
            '/v1/chat/completions',
            headers=auth,
            json={'model': 'deepseek-v4.1-flash', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': False},
        )
        self.assertEqual(r_disabled.status_code, 503, r_disabled.text)
        disabled_file.unlink()

        # 情况 C：分组内只有 cn 账号，但请求 global 模型
        self._write_account(self.group_a_dir, UID_IN_1, nickname='仅国内号', realm='cn')
        r_wrong_realm = self.client.post(
            '/v1/chat/completions',
            headers=auth,
            json={'model': 'global:gpt-5.4', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': False},
        )
        self.assertEqual(r_wrong_realm.status_code, 503, r_wrong_realm.text)

        # 情况 D：分组内账号本身故障（502 / 402 额度耗尽）
        self.harness.account_behaviors[UID_IN_1] = lambda _r, _b, _p: httpx.Response(
            402, json={'code': 14018, 'msg': 'insufficient credit'})
        r_exhausted = self.client.post(
            '/v1/chat/completions',
            headers=auth,
            json={'model': 'deepseek-v4.1-flash', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': False},
        )
        self.assertGreaterEqual(r_exhausted.status_code, 400)
        self.assertNotIn('LEAKED_TO_OUTSIDE', r_exhausted.text)

        # 铁律断言：以上所有异常场景下，默认上游（组外池）命中次数恒为 0
        self.assertEqual(self.harness.default_upstream_hits, [],
                         '组内无可用账号时严禁越界回落到默认上游账号池！')

    # ── 6) 全局密钥与独立异址上游密钥正常路由（零回归）───────────────
    def test_unbound_global_key_and_dedicated_upstream_key_still_work_normally(self) -> None:
        """未绑定分组的全局密钥继续走默认上游；绑定异址独立实例的密钥继续走该独立实例。"""
        gid = self._create_same_instance_group('chenxiaoxxx', self.group_a_dir)
        self._write_account(self.group_a_dir, UID_IN_1, nickname='组内号')

        # 1) 未绑定分组的全局密钥 → 正常走默认上游
        global_key = self._create_key('global-default-key', upstream_id=None, realm='cn')
        r_def = self.client.post(
            '/v1/chat/completions',
            headers={'Authorization': f"Bearer {global_key['key']}"},
            json={'model': 'deepseek-v4.1-flash', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': False},
        )
        self.assertEqual(r_def.status_code, 200, r_def.text)
        self.assertEqual(len(self.harness.default_upstream_hits), 1)
        self.assertIn('default.wb2api:7863/v1/chat/completions', self.harness.default_upstream_hits[0][1])

        # 2) 密钥从分组解绑改回默认上游 → 立即切回默认上游
        bound = self._create_key('rebind-key', upstream_id=gid, realm='cn')
        r_b1 = self.client.post(
            '/v1/chat/completions',
            headers={'Authorization': f"Bearer {bound['key']}"},
            json={'model': 'deepseek-v4.1-flash', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': False},
        )
        self.assertEqual(r_b1.status_code, 200)
        self.assertIn(f'FROM_ACCOUNT:{UID_IN_1}', r_b1.text)
        self.assertEqual(len(self.harness.default_upstream_hits), 1)

        patch_resp = self.client.patch(f"/api/keys/{bound['id']}", json={'upstream_id': None})
        self.assertEqual(patch_resp.status_code, 200)
        r_b2 = self.client.post(
            '/v1/chat/completions',
            headers={'Authorization': f"Bearer {bound['key']}"},
            json={'model': 'deepseek-v4.1-flash', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': False},
        )
        self.assertEqual(r_b2.status_code, 200)
        self.assertEqual(len(self.harness.default_upstream_hits), 2)

        # 3) 绑定异址独立上游实例（如管理员部署的第二套容器）→ 原样转发到该独立实例地址
        ded_resp = self.client.post('/api/upstreams', json={
            'name': '独立二号机',
            'base_url': 'http://dedicated.wb2api:7991',
            'api_key': 'ded-secret',
            'auth_dir': str(self.group_b_dir),
        })
        self.assertEqual(ded_resp.status_code, 200)
        ded_key = self._create_key('ded-key', upstream_id=ded_resp.json()['id'], realm='cn')
        r_ded = self.client.post(
            '/v1/chat/completions',
            headers={'Authorization': f"Bearer {ded_key['key']}"},
            json={'model': 'deepseek-v4.1-flash', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': False},
        )
        self.assertEqual(r_ded.status_code, 200, r_ded.text)
        self.assertEqual(r_ded.json()['choices'][0]['message']['content'], 'DEDICATED_UPSTREAM_OK')

    # ── 7) 401 自动续期写回本组目录，撤销凭证时停止请求 ──────────────
    def test_preemptive_refresh_writes_to_group_dir_but_revocation_stops_request(self) -> None:
        """发送前可续期已过期令牌，明确撤销时不能继续续期或重放。"""
        gid = self._create_same_instance_group('续期组', self.group_a_dir)
        in1_file = self._write_account(self.group_a_dir, UID_IN_1, nickname='待续期号', weight=10.0)
        self._write_account(self.group_a_dir, UID_IN_2, nickname='备用健康号', weight=0.1)
        out1_before = (config.AUTH_DIR / f'workbuddy-{UID_OUT_1}.json').read_text(encoding='utf-8')
        key = self._create_key('refresh-key', upstream_id=gid, realm='cn')
        auth = {'Authorization': f"Bearer {key['key']}"}

        # 本地令牌到期，预先在本账号续期后仅发送一次。
        doc = json.loads(in1_file.read_text(encoding='utf-8'))
        doc['auth']['expiresAt'] = 1
        in1_file.write_text(json.dumps(doc), encoding='utf-8')
        self.harness.account_behaviors[f'refresh:{UID_IN_1}'] = lambda _r, _b, _p: httpx.Response(
            200,
            json={
                'code': 0,
                'data': {
                    'accessToken': f'AT-REFRESHED-{UID_IN_1}',
                    'refreshToken': f'RT-REFRESHED-{UID_IN_1}',
                    'expiresIn': 7200,
                },
            },
        )

        def require_refreshed_token(req, body, _path):
            bearer = req.headers.get('authorization', '')
            if bearer != f'Bearer AT-REFRESHED-{UID_IN_1}':
                return httpx.Response(401, json={'code': 12153, 'msg': 'session expired'})
            return httpx.Response(
                200,
                headers={'content-type': 'text/event-stream'},
                content=_sse_chat_bytes(f'REFRESHED_OK:{UID_IN_1}', model=body.get('model') or 'glm-5.2'),
            )

        self.harness.account_behaviors[UID_IN_1] = require_refreshed_token
        r1 = self.client.post(
            '/v1/chat/completions',
            headers=auth,
            json={'model': 'glm-5.2', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': False},
        )
        self.assertEqual(r1.status_code, 200, r1.text)
        self.assertEqual(r1.json()['choices'][0]['message']['content'], f'REFRESHED_OK:{UID_IN_1}')
        saved = json.loads(in1_file.read_text(encoding='utf-8'))
        self.assertEqual(saved['auth']['accessToken'], f'AT-REFRESHED-{UID_IN_1}')
        self.assertEqual(saved['auth']['refreshToken'], f'RT-REFRESHED-{UID_IN_1}')
        self.assertEqual((config.AUTH_DIR / f'workbuddy-{UID_OUT_1}.json').read_text(encoding='utf-8'), out1_before)

        # 场景 B：明确撤销优先于 12153。即使有备用账号也不再重试。
        self.harness.tencent_hits.clear()
        refresh = mock.Mock()
        self.harness.account_behaviors[f'refresh:{UID_IN_1}'] = refresh
        self.harness.account_behaviors[UID_IN_1] = lambda _r, _b, _p: httpx.Response(
            401, json={'code': 12153, 'msg': 'token revoked'},
        )
        r2 = self.client.post(
            '/v1/chat/completions',
            headers=auth,
            json={'model': 'glm-5.2', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': False},
        )
        self.assertEqual(r2.status_code, 503, r2.text)
        self.assertEqual(r2.json()['error']['code'], 'token_revoked')
        refresh.assert_not_called()
        self.assertEqual([hit['uid'] for hit in self.harness.tencent_hits], [UID_IN_1])
        self.assertEqual(self.harness.default_upstream_hits, [])

    # ── 8) 显式会话粘性与故障自动重绑 ─────────────────────────────────
    def test_sticky_conversation_stays_on_same_group_account_until_unhealthy(self) -> None:
        """携带 conversation_id 时保持组内会话粘性；粘性账号故障冷却后自动切组内另一账号。"""
        gid = self._create_same_instance_group('粘性组', self.group_a_dir)
        self._write_account(self.group_a_dir, UID_IN_1, nickname='粘性一号')
        self._write_account(self.group_a_dir, UID_IN_2, nickname='粘性二号')
        key = self._create_key('sticky-key', upstream_id=gid, realm='cn')
        auth = {'Authorization': f"Bearer {key['key']}"}

        sticky_picks: list[str] = []
        for _ in range(5):
            r = self.client.post(
                '/v1/chat/completions',
                headers=auth,
                json={
                    'model': 'deepseek-v4.1-flash',
                    'conversation_id': 'conv-fixed-session-01',
                    'messages': [{'role': 'user', 'content': '继续刚才的话题'}],
                    'stream': False,
                },
            )
            self.assertEqual(r.status_code, 200, r.text)
            sticky_picks.append(r.json()['choices'][0]['message']['content'].split(':', 1)[1])

        self.assertEqual(len(set(sticky_picks)), 1, '同一 conversation_id 应稳定命中同一个组内账号')
        bound_uid = sticky_picks[0]
        other_uid = UID_IN_2 if bound_uid == UID_IN_1 else UID_IN_1

        # 让原粘性账号触发 502 服务端故障 → 当次与后续同会话自动切到组内另一健康账号
        self.harness.account_behaviors[bound_uid] = lambda _r, _b, _p: httpx.Response(502, text='bad gateway')
        r_after = self.client.post(
            '/v1/chat/completions',
            headers=auth,
            json={
                'model': 'deepseek-v4.1-flash',
                'conversation_id': 'conv-fixed-session-01',
                'messages': [{'role': 'user', 'content': '故障后继续'}],
                'stream': False,
            },
        )
        self.assertEqual(r_after.status_code, 200, r_after.text)
        self.assertEqual(r_after.json()['choices'][0]['message']['content'], f'FROM_ACCOUNT:{other_uid}')
        self.assertEqual(self.harness.default_upstream_hits, [])

    # ── 9) /v1/credits 余额统计与面板分组在线状态严格隔离 ─────────────
    def test_credits_and_panel_account_status_isolated_per_group(self) -> None:
        """分组密钥查 /v1/credits 只汇总本组账号积分，绝不混入组外默认池的 17000 积分；
        管理端查看该分组账号列表与运行状态时准确反映组内在线池。"""
        from server.services import credits as creditsvc
        from server.routers import balance as balance_router

        creditsvc.record_balance(UID_OUT_1, '组外一号', 9000)
        creditsvc.record_balance(UID_OUT_2, '组外二号', 8000)
        creditsvc.record_balance(UID_IN_1, '组内一号', 120)
        creditsvc.record_balance(UID_IN_2, '组内二号', 80)
        balance_router._pool_cache.clear()

        gid = self._create_same_instance_group('独立计费组', self.group_a_dir)
        self._write_account(self.group_a_dir, UID_IN_1, nickname='组内一号')
        self._write_account(self.group_a_dir, UID_IN_2, nickname='组内二号')
        group_key = self._create_key('group-credit-key', upstream_id=gid, realm='cn')

        empty_dir = Path(self._tmp.name) / 'auths-empty'
        empty_dir.mkdir()
        empty_gid = self._create_same_instance_group('空计费组', empty_dir)
        empty_key = self._create_key('empty-credit-key', upstream_id=empty_gid, realm='cn')

        r_cred = self.client.get('/v1/credits', headers={'Authorization': f"Bearer {group_key['key']}"})
        self.assertEqual(r_cred.status_code, 200, r_cred.text)
        self.assertEqual(r_cred.json()['data']['total_available'], 200.0)

        r_empty_cred = self.client.get('/v1/credits', headers={'Authorization': f"Bearer {empty_key['key']}"})
        self.assertEqual(r_empty_cred.status_code, 200, r_empty_cred.text)
        self.assertEqual(r_empty_cred.json()['data']['total_available'], 0.0)

        # 管理端查看该分组时，2 个组内账号均在池内（in_pool=True）且积分等于各自快照
        r_accts = self.client.get('/api/accounts', params={'upstream_id': gid})
        self.assertEqual(r_accts.status_code, 200, r_accts.text)
        accts_data = r_accts.json()
        self.assertTrue(accts_data['pool_available'])
        self.assertTrue(accts_data['local_group_pool'])
        self.assertEqual({a['uid'] for a in accts_data['accounts']}, {UID_IN_1, UID_IN_2})
        self.assertTrue(all(a['in_pool'] for a in accts_data['accounts']))

        r_st = self.client.get('/api/upstream/status', params={'upstream_id': gid})
        self.assertEqual(r_st.status_code, 200, r_st.text)
        self.assertEqual(r_st.json()['total'], 2)
        self.assertEqual(r_st.json()['healthy'], 2)


if __name__ == '__main__':
    unittest.main()

"""网关错误契约的回归：11102 → 404、429 → Retry-After、/v1 下的 404/405 回 JSON。

三处缺陷的共同点是**客户端拿到的信号会把它带偏**：

  1. 模型不存在时，上游把它包成 `503 no_healthy_account`（`11102 model …
     service info not found` 藏在 message 里）。客户端按 5xx 当故障反复重试，
     运维也以为号池挂了 —— 但换多少账号都不会有这个模型，重试毫无意义。
  2. 429（密钥配额用尽 / 上游 6004 模型限额）不带 `Retry-After`：上游文案里
     明明给了「将在 YYYY-MM-DD HH:MM:SS 重置」的墙钟，客户端却只能从中文里
     自己抠，退避只能靠猜。
  3. `GET /v1/chat/completions` 会落到 SPA 兜底、返回整页 HTML（404 的 Next
     外壳），`PUT /v1/models` 回 `{"detail": …}`：同一个网关路径上，错误形状
     取决于「命中哪条路由」，客户端没法统一处理。

这些用例同时钉住**流式分支**：上游 4xx/5xx 本来就不是 SSE，以前按流原样透传，
既补不了头也改不了状态码。
"""
from __future__ import annotations

import asyncio
import datetime
import json
import os
import sys
import tempfile
import time
import unittest
from collections import OrderedDict
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from server.routers import gateway  # noqa: E402
from server.tests.static_app import load_static_app  # noqa: E402


class RetryAfterParseTest(unittest.TestCase):
    """`_retry_after_seconds`：从上游文案里取重置墙钟。"""

    # 上游文案固定带 `UTC+8`。构造时间时必须**按 UTC+8 造**：拿本机
    # `datetime.now()` 拼一个再贴上 UTC+8，断言会随机器时区漂移（面板跑在
    # UTC 的 CI 上会差 8 小时）。
    _CST = datetime.timezone(datetime.timedelta(hours=8))

    def _text(self, when: datetime.datetime) -> str:
        return ('{"error":{"message":"您的使用量已超出频率限制，将在 '
                + when.strftime('%Y-%m-%d %H:%M:%S')
                + ' UTC+8 重置，您也可以切换其他模型继续使用。"}}')

    def _now(self) -> datetime.datetime:
        return datetime.datetime.now(self._CST)

    def test_parses_future_reset_clock(self) -> None:
        secs = gateway._retry_after_seconds(
            self._text(self._now() + datetime.timedelta(hours=2)))
        self.assertIsNotNone(secs, '带重置墙钟的 429 必须能算出 Retry-After')
        self.assertGreater(secs, 7000)
        self.assertLessEqual(secs, 7300)

    def test_expired_clock_returns_none(self) -> None:
        """墙钟已经过去（时钟偏移 / 旧文案）时不要给一个「负数等待」。"""
        self.assertIsNone(gateway._retry_after_seconds(
            self._text(self._now() - datetime.timedelta(hours=1))))

    def test_missing_clock_returns_none(self) -> None:
        self.assertIsNone(gateway._retry_after_seconds(
            '{"error":{"message":"您的使用量已超出频率限制"}}'))
        self.assertIsNone(gateway._retry_after_seconds(''))
        self.assertIsNone(gateway._retry_after_seconds(None))

    def test_capped_at_one_day(self) -> None:
        """上游给一个月后的重置时间也不该让客户端睡一个月。"""
        secs = gateway._retry_after_seconds(
            self._text(self._now() + datetime.timedelta(days=30)))
        self.assertEqual(secs, 86400)

    def test_negative_offset_is_parsed(self) -> None:
        """`UTC-5` 也要认：同一个上游在不同区域部署时文案可能不同。"""
        tz = datetime.timezone(datetime.timedelta(hours=-5))
        when = datetime.datetime.now(tz) + datetime.timedelta(hours=3)
        text = '将在 ' + when.strftime('%Y-%m-%d %H:%M:%S') + ' UTC-5 重置'
        secs = gateway._retry_after_seconds(text)
        self.assertIsNotNone(secs)
        self.assertGreater(secs, 10500)   # 期望 ≈3 小时
        self.assertLessEqual(secs, 10900)

    def test_offset_is_honored_regardless_of_panel_tz(self) -> None:
        """结果只该由文案里的 UTC±N 决定，与面板进程的时区无关。"""
        text = self._text(self._now() + datetime.timedelta(hours=4))
        first = gateway._retry_after_seconds(text)
        old = os.environ.get('TZ')
        try:
            os.environ['TZ'] = 'UTC'
            if hasattr(time, 'tzset'):
                time.tzset()
            second = gateway._retry_after_seconds(text)
        finally:
            if old is None:
                os.environ.pop('TZ', None)
            else:
                os.environ['TZ'] = old
            if hasattr(time, 'tzset'):
                time.tzset()
        for secs in (first, second):
            self.assertIsNotNone(secs)
            self.assertGreater(secs, 14000)   # 期望 ≈4 小时
            self.assertLessEqual(secs, 14600)

    def test_header_helper(self) -> None:
        self.assertIsNone(gateway._retry_after_header(None))
        self.assertIsNone(gateway._retry_after_header(0))
        self.assertEqual(gateway._retry_after_header(60), {'Retry-After': '60'})


class ModelMissingRewriteTest(unittest.TestCase):
    """`_model_missing_body`：11102 改判 404，其余 5xx 原样。"""

    _TEXT = json.dumps({'error': {
        'code': 'no_healthy_account',
        'gateway_hint': 'upstream has no such model on this backend; switch model or retry on another account',
        'message': json.dumps({'code': 11102, 'msg': 'model [nope] service info not found'}),
    }}, ensure_ascii=False)

    def test_11102_becomes_model_not_found(self) -> None:
        body = gateway._model_missing_body(json.loads(self._TEXT), self._TEXT)
        self.assertIsNotNone(body, '11102 必须改判，否则客户端会把「模型不存在」当故障重试')
        self.assertEqual(body['error']['code'], 'model_not_found')
        self.assertEqual(body['error']['type'], 'invalid_request_error')
        self.assertIn('11102', body['error']['message'], '上游原文要保留，排障要看 requestId')
        self.assertIn('gateway_hint', body['error'], '上游给的可执行建议不能丢')

    def test_plain_5xx_untouched(self) -> None:
        self.assertIsNone(gateway._model_missing_body(
            {'error': {'message': 'internal error'}}, 'internal error'))

    def test_non_json_text_is_tolerated(self) -> None:
        """上游回纯文本 11102 时也要改判（payload 为 None）。"""
        body = gateway._model_missing_body(None, '{"code":11102,"msg":"model [x] service info not found"}')
        self.assertIsNotNone(body)
        self.assertEqual(body['error']['code'], 'model_not_found')


class StreamHttpFailureTest(unittest.IsolatedAsyncioTestCase):
    async def _read(self, chunks, limit=1024):
        async def aiter_bytes():
            for chunk in chunks:
                if isinstance(chunk, Exception):
                    raise chunk
                yield chunk

        client = mock.Mock(aclose=mock.AsyncMock())
        resp = mock.Mock(status_code=503, aiter_bytes=aiter_bytes, aclose=mock.AsyncMock())
        failure = await gateway._read_http_failure(resp, client, limit=limit)
        resp.aclose.assert_awaited_once()
        client.aclose.assert_awaited_once()
        return failure

    async def test_limit_and_incomplete_body_preserve_the_status(self) -> None:
        failure = await self._read([b'12', b'3456', b'78'], limit=5)
        self.assertEqual((failure.status, failure.text), (503, '12345'))
        failure = await self._read([b'busy', OSError('read failed')])
        self.assertEqual((failure.status, failure.text), (503, 'busy'))

    async def test_split_unicode_and_json_over_log_cutoff(self) -> None:
        payload = {'error': {'message': '服务' * 300, 'code': 11102}}
        raw = json.dumps(payload, ensure_ascii=False).encode()
        split = raw.index('服'.encode()) + 1
        failure = await self._read([raw[:split], raw[split:]], limit=4096)
        self.assertEqual(failure.status, 404)
        self.assertEqual(failure.body['error']['message'], payload['error']['message'])

    async def test_json_peek_does_not_buffer_sse_or_modify_success(self):
        for mime, chunks, consumed in (
            ('text/event-stream', [b': ping\n\n', b'data: [DONE]\n\n'], 0),
            ('application/json', [b': ping\n\n', b'data: [DONE]\n\n'], 1),
            ('application/json', [b'{"choices":', b'[]}'], 2),
            ('application/json', [b'{' + b'x' * 65, b'overflow'], 1),
        ):
            with self.subTest(mime=mime, chunks=chunks):
                seen = []

                async def read():
                    for chunk in chunks:
                        seen.append(chunk)
                        yield chunk

                resp = mock.Mock(status_code=200, headers={'content-type': mime},
                                 aiter_bytes=read, aclose=mock.AsyncMock())
                client = mock.Mock(aclose=mock.AsyncMock())
                failure, output = await gateway._stream_handshake(resp, client, limit=64)
                self.assertIsNone(failure)
                self.assertEqual(len(seen), consumed)
                self.assertEqual([item async for item in output], chunks)
                self.assertEqual(seen, chunks)
                client.aclose.assert_not_awaited()
                resp.aclose.assert_not_awaited()

    async def test_split_json_rejection_with_leading_whitespace(self):
        async def read():
            yield b' \r\n'
            yield b' {"code":14003,'
            yield b'"msg":"Model busy."}'

        resp = mock.Mock(status_code=200, headers={'content-type': 'application/json'},
                         aiter_bytes=read, aclose=mock.AsyncMock())
        client = mock.Mock(aclose=mock.AsyncMock())
        failure, output = await gateway._stream_handshake(resp, client)
        self.assertIsNone(output)
        self.assertEqual(failure.status, 429)
        self.assertEqual(failure.body['error']['reason'], 'model_busy')
        client.aclose.assert_awaited_once()
        resp.aclose.assert_awaited_once()

    async def test_broken_or_cancelled_json_peek_releases_both_resources(self):
        for exc in (asyncio.CancelledError(), OSError('private-diagnostic')):
            async def read():
                yield b'{"error":'
                raise exc

            resp = mock.Mock(status_code=200, headers={'content-type': 'application/json'},
                             aiter_bytes=read, aclose=mock.AsyncMock())
            client = mock.Mock(aclose=mock.AsyncMock())
            if isinstance(exc, asyncio.CancelledError):
                with self.assertRaises(asyncio.CancelledError):
                    await gateway._stream_handshake(resp, client)
            else:
                failure, chunks = await gateway._stream_handshake(resp, client)
                self.assertIsNone(chunks)
                self.assertEqual(failure.status, 502)
                self.assertNotIn('private-', failure.text)
            client.aclose.assert_awaited_once()
            resp.aclose.assert_awaited_once()


class OaiErrorHeaderTest(unittest.TestCase):
    def test_retry_after_lands_on_response(self) -> None:
        resp = gateway._oai_error('配额已用尽', 429, 'insufficient_quota', 'quota_exhausted',
                                  retry_after=60)
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(resp.headers['retry-after'], '60')

    def test_no_header_by_default(self) -> None:
        resp = gateway._oai_error('模型不允许', 400, 'invalid_request_error', 'model_not_allowed')
        self.assertNotIn('retry-after', {k.lower() for k in resp.headers})


class GatewayErrorContractHTTPTest(unittest.TestCase):
    """端到端：网关路径上的错误形状（含流式分支的 11102 / 429）。"""

    # 与 RetryAfterParseTest 同口径：按 UTC+8 构造，不随机器时区漂移
    _CST = datetime.timezone(datetime.timedelta(hours=8))
    _RESET_IN = datetime.datetime.now(_CST) + datetime.timedelta(hours=2)
    _BODY_11102 = json.dumps({'error': {
        'code': 'no_healthy_account',
        'gateway_hint': 'upstream has no such model on this backend; switch model or retry on another account',
        'message': json.dumps({'code': 11102, 'msg': 'model [nope] service info not found',
                               'requestId': 'req-11102'}),
    }}, ensure_ascii=False)
    _BODY_6004 = json.dumps({'error': {
        'code': 'rate_limit_exceeded',
        'gateway_hint': 'rate limited by upstream; retry after reset',
        # 上游的真实响应体里中文是**原样 UTF-8**（不是 \u 转义），这里必须照抄，
        # 否则解析逻辑看起来"能用"、实际只对测试样例有效。
        'message': json.dumps({'code': 6004,
                               'msg': '您的使用量已超出频率限制，将在 '
                                      + _RESET_IN.strftime('%Y-%m-%d %H:%M:%S')
                                      + ' UTC+8 重置，您也可以切换其他模型继续使用。'},
                              ensure_ascii=False),
    }}, ensure_ascii=False)

    def setUp(self) -> None:
        # 各组协议样本独立计数，避免在同一分钟内共用一个测试密钥的滑动窗口。
        self.enterContext(mock.patch.object(gateway, '_rate', OrderedDict()))

    @classmethod
    def setUpClass(cls) -> None:
        from fastapi.testclient import TestClient

        from server import config, db, keysvc

        cls._tmp = tempfile.TemporaryDirectory()
        cls._dir = Path(cls._tmp.name)
        cls._orig = (config.DB_PATH, config.USERS_FILE, config.STATIC_DIR)
        config.DB_PATH = cls._dir / 'contract.db'
        config.USERS_FILE = cls._dir / 'users.json'
        # 造一个「有静态产物」的目录：生产形态下 /v1 会先撞上 SPA 兜底路由，
        # 那正是这次要修的那条路径。
        static = cls._dir / 'static'
        (static / '_next').mkdir(parents=True)
        (static / 'index.html').write_text('<html>panel</html>', encoding='utf-8')
        config.STATIC_DIR = static
        config.USERS_FILE.write_text(json.dumps({
            'secret': 'S' * 64,
            'users': [{'username': 'admin', 'role': 'admin', 'pwd_hash': 'x'}],
            'api_keys': [],
        }), encoding='utf-8')

        db._conn = None
        db.connect()
        cls.key = keysvc.create_key(name='gateway-contract-test')['key']
        cls.c = TestClient(load_static_app(cls, static))
        cls.addClassCleanup(cls.c.close)

    @classmethod
    def tearDownClass(cls) -> None:
        from server import config, db
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH, config.USERS_FILE, config.STATIC_DIR = cls._orig
        try:
            cls._tmp.cleanup()
        except PermissionError:
            pass

    # ── 假上游 ────────────────────────────────────────────
    def _post(self, body: dict, upstream_status: int, upstream_body: str,
              path: str = '/v1/chat/completions', retry_after: str = ''):
        from server import config

        class _Resp:
            status_code = upstream_status
            headers = {'content-type': 'application/json', 'retry-after': retry_after}
            text = upstream_body

            def json(self):
                return json.loads(upstream_body)

            async def aread(self):
                return upstream_body.encode()

            async def aiter_bytes(self):
                yield upstream_body.encode()

            async def aclose(self):
                return None

        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, url, **kw):
                return _Resp()

            def build_request(self, *a, **kw):
                return object()

            async def send(self, req, **kw):
                return _Resp()

            async def aclose(self):
                return None

        with mock.patch.object(config, 'http_client', lambda *a, **k: _Client()):
            if path == '/v1/responses':
                body = {'model': body['model'], 'input': 'hi', 'stream': body['stream']}
            return self.c.post(path, json=body,
                               headers={'Authorization': 'Bearer ' + self.key})

    def _body(self, **kw) -> dict:
        body = {'model': 'cn:glm-5.3-flash',
                'messages': [{'role': 'user', 'content': 'hi'}],
                'max_tokens': 8}
        body.update(kw)
        return body

    # ── 路由形状 ─────────────────────────────────────────
    def test_get_chat_returns_json_not_spa_html(self) -> None:
        r = self.c.get('/v1/chat/completions')
        self.assertEqual(r.status_code, 404)
        self.assertIn('application/json', r.headers.get('content-type', ''))
        self.assertEqual(r.json()['error']['code'], 'not_found')

    def test_wrong_method_returns_json(self) -> None:
        r = self.c.put('/v1/models')
        self.assertEqual(r.status_code, 405)
        self.assertIn('application/json', r.headers.get('content-type', ''))
        self.assertEqual(r.json()['error']['code'], 'method_not_allowed')

    # ── 非流式 ───────────────────────────────────────────
    def test_unknown_model_nonstream_is_404(self) -> None:
        r = self._post(self._body(model='nope'), 503, self._BODY_11102)
        self.assertEqual(r.status_code, 404,
                         '11102 不能以 503 出去：客户端会当故障重试，运维会查号池')
        self.assertEqual(r.json()['error']['code'], 'model_not_found')

    def test_upstream_429_nonstream_carries_retry_after(self) -> None:
        r = self._post(self._body(), 429, self._BODY_6004)
        self.assertEqual(r.status_code, 429)
        self.assertIn('retry-after', {k.lower() for k in r.headers},
                      '上游已经给了重置墙钟，网关必须把它变成标准的 Retry-After')
        self.assertGreater(int(r.headers['retry-after']), 7000)

    # ── 流式（本次唯一的行为变更）──────────────────────────
    def test_unknown_model_stream_is_json_404(self) -> None:
        r = self._post(self._body(model='nope', stream=True), 503, self._BODY_11102)
        self.assertEqual(r.status_code, 404)
        self.assertIn('application/json', r.headers.get('content-type', ''))
        self.assertEqual(r.json()['error']['code'], 'model_not_found')

    def test_upstream_429_stream_carries_retry_after(self) -> None:
        r = self._post(self._body(stream=True), 429, self._BODY_6004)
        self.assertEqual(r.status_code, 429)
        self.assertGreater(int(r.headers['retry-after']), 7000)

    def test_model_busy_envelopes_preserve_reason_and_wait_across_protocols(self) -> None:
        from server import db
        from server.tests.test_model_busy import busy, legacy

        current = {'error': {'code': 'rate_limit_exceeded', 'reason': 'model_busy',
                             'message': 'private-response', 'gateway_hint': 'private-diagnostic'}}
        for path in ('/v1/chat/completions', '/v1/messages', '/v1/responses'):
            for stream in (False, True):
                for status, data, header, wait in ((429, legacy(), '', 30), (429, current, '14', 14),
                                                   (400, busy(), '43', 43), (200, busy(), '', 30)):
                    with self.subTest(path=path, stream=stream, status=status, header=header):
                        with mock.patch.object(gateway.tap_svc, 'capture') as capture:
                            r = self._post(self._body(stream=stream), status, json.dumps(data),
                                           path, retry_after=header)
                        self.assertEqual(r.status_code, 429)
                        self.assertEqual(r.headers.get('retry-after'), str(wait))
                        if stream and path == '/v1/messages':
                            self.assertLess(r.text.index('event: error'), r.text.index('event: message_stop'))
                            error = json.loads(next(line[5:] for line in r.text.splitlines()
                                                    if line.startswith('data:')))['error']
                        else:
                            error = r.json()['error']
                        self.assertEqual(error['type'], 'rate_limit_error')
                        self.assertEqual(error['code'], 'rate_limit_exceeded')
                        self.assertEqual(error['reason'], 'model_busy')
                        self.assertEqual(error['retry_after'], wait)
                        row = db.query_one('SELECT status, error FROM request_logs ORDER BY id DESC LIMIT 1')
                        self.assertEqual((row['status'], json.loads(row['error'])['error']), (429, error))
                        self.assertNotIn('private-', r.text + row['error'] + str(capture.call_args))

    def test_error_status_and_diagnostics_agree_across_protocols(self) -> None:
        """不能把上游 503 包成 200，也不能把请求 ID 中的 11102 当成业务码。"""
        from server import db

        unavailable = json.dumps({'error': {'code': 'no_healthy_account', 'message': 'pool busy',
                                            'requestId': 'req-11102'}})
        for path, protocol in (('/v1/chat/completions', 'chat'), ('/v1/responses', 'responses'),
                               ('/v1/messages', 'anthropic')):
            for stream in (True, False):
                for raw, status, want, detail in (
                    (unavailable, 503, 503, 'pool busy'),
                    (self._BODY_11102, 503, 404, '11102'),
                    ('maintenance in progress', 503, 503, 'maintenance in progress'),
                    ('{"error":{"message":"too many requests"}}', 429, 429, 'too many requests'),
                ):
                    with self.subTest(path=path, stream=stream, detail=detail):
                        r = self._post(self._body(stream=stream), status, raw, path, retry_after='41')
                        self.assertEqual(r.status_code, want, r.text)
                        self.assertIn(detail, r.text)
                        row = db.query_one('SELECT status, error, account_expected, protocol FROM request_logs '
                                           'ORDER BY id DESC LIMIT 1')
                        self.assertEqual(row['status'], want)
                        self.assertIn(detail, row['error'])
                        self.assertEqual(row['protocol'], protocol)
                        self.assertEqual(row['account_expected'], 1, '远端请求仍应由对应上游日志回填')
                        if want in (429, 503):
                            self.assertEqual(r.headers.get('retry-after'), '41')
                        else:
                            self.assertNotIn('retry-after', r.headers)
                        if path == '/v1/messages' and stream:
                            self.assertIn('event: error', r.text)
                            self.assertLess(r.text.index('event: error'), r.text.index('event: message_stop'))

    def test_missing_model_is_distinct_from_rate_limits_in_the_real_pool_envelope(self) -> None:
        from server import db

        for reason, message, wait in (
            # 旧版网关第一次拿到 11102 时仍写 model_cooling。
            ('model_cooling', json.dumps({'code': 11102, 'msg': 'private-details'}), ''),
            # 固定账号命中模型负缓存时没有原始错误，只有本地缓存时长。
            ('model_missing', 'private-details', '120'),
        ):
            raw = json.dumps({'error': {'code': 'no_healthy_account', 'reason': reason,
                                         'message': message, 'gateway_hint': 'private-hint'}})
            for path in ('/v1/chat/completions', '/v1/responses', '/v1/messages'):
                for stream in (False, True):
                    with self.subTest(reason=reason, path=path, stream=stream):
                        r = self._post(self._body(stream=stream), 503, raw, path, retry_after=wait)
                        self.assertEqual(r.status_code, 404, r.text)
                        self.assertNotIn('retry-after', r.headers)
                        self.assertIn('11102', r.text)
                        self.assertNotIn('private-', r.text)
                        row = db.query_one('SELECT status, error FROM request_logs ORDER BY id DESC LIMIT 1')
                        self.assertEqual(row['status'], 404)
                        self.assertIn('model_not_found', row['error'])
                        self.assertNotIn('private-', row['error'])

    def test_pool_wait_or_auth_errors_do_not_become_missing_models(self) -> None:
        for status, code, reason, message, wait in (
            (401, 'no_healthy_account', 'model_missing', '11102', ''),
            (403, 'no_healthy_account', 'model_missing', '11102', ''),
            (503, 'no_healthy_account', 'model_cooling', '{"code":6004,"msg":"service info not found"}', '45'),
            (503, 'no_healthy_account', 'model_cooling', '{"code":11102}', '45'),
            (503, 'no_healthy_account', 'model_cooling', '{"requestId":"11102"}', ''),
            (503, 'no_healthy_account', 'model_missing', '{"code":6004}', '45'),
            (503, 'no_healthy_account', 'paused', '{"code":11102}', ''),
            (503, 'auth_rejected', '', '{"code":11102}', ''),
            (503, 6004, '', 'service info not found', '45'),
            (503, 6004, '', '{"code":11102}', '45'),
        ):
            raw = json.dumps({'error': {'code': code, 'reason': reason, 'message': message}})
            with self.subTest(status=status, raw=raw, wait=wait):
                r = self._post(self._body(), status, raw, retry_after=wait)
                self.assertEqual(r.status_code, status, r.text)
                if wait:
                    self.assertEqual(r.headers.get('retry-after'), wait)

    def test_credit_reserve_keeps_code_without_private_data_or_account_backfill(self) -> None:
        from server import db

        raw = json.dumps({'error': {'code': 'credit_reserve', 'message': 'private-name balance 789',
                                    'gateway_hint': 'private-name'},
                          'usage': {'credit': 12, 'prompt_tokens': 123}})
        requests = [(path, self._body(stream=stream))
                    for path in ('/v1/chat/completions', '/v1/responses') for stream in (True, False)]
        requests.append(('/v1/tools/search', {'query': 'test'}))
        for path, body in requests:
            with self.subTest(path=path, stream=body.get('stream')):
                with mock.patch.object(gateway.tap_svc, 'capture') as capture:
                    r = self._post(body, 503, raw, path)
                self.assertEqual(r.status_code, 503, r.text)
                self.assertEqual(r.json()['error']['code'], 'credit_reserve')
                self.assertNotIn('private-name', r.text)
                self.assertNotIn('789', r.text)
                self.assertNotIn('private-name', str(capture.call_args))
                row = db.query_one('SELECT status, error, account_expected, account, credit, prompt_tokens '
                                   'FROM request_logs ORDER BY id DESC LIMIT 1')
                self.assertEqual((row['status'], row['account_expected'], row['prompt_tokens']), (503, 0, 0))
                self.assertFalse(row['account'])
                self.assertIsNone(row['credit'])
                self.assertNotIn('private-name', row['error'])

    def test_safe_pool_diagnostics_across_protocols_and_search(self) -> None:
        from email.utils import formatdate
        from server import db

        cases = [('token_revoked', ''), ('account_changed', ''), ('no_healthy_account', 'cooling'),
                 ('no_healthy_account', 'model_cooling'), ('no_healthy_account', 'busy'),
                 ('no_healthy_account', 'upstream_unreachable'), ('refresh_busy', ''), ('refresh_unavailable', '')]
        for code, reason in cases:
            for path in ('/v1/chat/completions', '/v1/responses', '/v1/messages', '/v1/tools/search'):
                for stream in ((False,) if path == '/v1/tools/search' else (True, False)):
                    with self.subTest(path=path, stream=stream, code=code, reason=reason):
                        details = {'code': code, 'reason': reason, 'message': 'private-proxy',
                                   'accessToken': 'private-field'}
                        search = path == '/v1/tools/search'
                        raw = json.dumps({**details, 'error': 'private-search'} if search else {'error': details})
                        body = {'query': 'test'} if search else self._body(stream=stream)
                        r = self._post(body, 503, raw, path, retry_after=formatdate(time.time() + 300, usegmt=True))
                        self.assertEqual(r.status_code, 503, r.text)
                        self.assertTrue(295 <= int(r.headers['retry-after']) <= 300)
                        self.assertIn(code, r.text)
                        if reason:
                            self.assertIn(reason, r.text)
                        self.assertNotIn('private-', r.text)
                        self.assertNotIn('retry_after', r.text)
                        row = db.query_one('SELECT error FROM request_logs ORDER BY id DESC LIMIT 1')
                        self.assertNotIn('private-', row['error'])
                        diagnostic = json.loads(row['error'])['error']
                        self.assertEqual(diagnostic['code'], code)
                        if reason in ('cooling', 'model_cooling', 'busy') or code == 'refresh_busy':
                            self.assertEqual(diagnostic['retry_after'], int(r.headers['retry-after']))
                        else:
                            self.assertNotIn('retry_after', diagnostic)

    def test_pool_log_wait_requires_a_valid_delay(self) -> None:
        from server import db

        raw = json.dumps({'error': {'code': 'no_healthy_account', 'reason': 'cooling',
                                    'retry_after': -1, 'metadata': {'retry_after': 72}}})
        for header in ('', '0', '-1', '86401', 'retry in 12s'):
            with self.subTest(header=header):
                r = self._post(self._body(), 503, raw, retry_after=header)
                self.assertEqual(r.status_code, 503)
                self.assertNotIn('retry-after', r.headers)
                row = db.query_one('SELECT error FROM request_logs ORDER BY id DESC LIMIT 1')
                self.assertNotIn('retry_after', row['error'])

    def test_credentials_are_not_echoed_by_http_errors(self) -> None:
        from server import db

        raw = json.dumps({'error': {'code': 'invalid_api_key', 'message': 'Authorization: Bearer test-only'},
                          'requestId': 'private-request', 'refreshToken': 'private-token'})
        for path in ('/v1/chat/completions', '/v1/responses', '/v1/messages', '/v1/tools/search'):
            for stream in ((False,) if path == '/v1/tools/search' else (False, True)):
                with self.subTest(path=path, stream=stream):
                    body = {'query': 'test'} if path.endswith('search') else self._body(stream=stream)
                    with mock.patch.object(gateway.tap_svc, 'capture') as tap:
                        response = self._post(body, 401, raw, path)
                    self.assertEqual(response.status_code, 401)
                    error = db.query_one('SELECT error FROM request_logs ORDER BY id DESC LIMIT 1')['error']
                    self.assertIn('invalid_api_key', error)
                    captured = tap.call_args.kwargs if tap.called else {}
                    outputs = [captured.get(k) for k in ('payload', 'error', 'text', 'client_response')]
                    for private in ('private-', 'test-only', 'Bearer'):
                        self.assertNotIn(private, response.text + error + str(outputs))

    def test_unavailable_bindings_keep_internal_identity_in_panel_only(self) -> None:
        from server import db, upstreamsvc

        for upstream, reason, private in (
            (None, '不存在', '#7819'),
            ({'enabled': False, 'name': 'private-tenant'}, '已停用', 'private-tenant'),
        ):
            with mock.patch.object(upstreamsvc, 'get_upstream', return_value=upstream):
                with self.assertRaises(upstreamsvc.UpstreamUnavailable) as caught:
                    upstreamsvc.resolve_for_key({'upstream_id': 7819})
            with mock.patch.object(upstreamsvc, 'resolve_for_key', side_effect=caught.exception):
                for path in ('/v1/messages', '/v1/responses', '/v1/chat/completions'):
                    with self.subTest(reason=reason, path=path):
                        result = self._post(self._body(stream=True), 500, 'should not be reached', path)
                        self.assertEqual(result.status_code, 503)
                        self.assertIn(reason, result.text)
                        self.assertNotIn(private, result.text)
                        row = db.query_one('SELECT error FROM request_logs ORDER BY id DESC LIMIT 1')
                        self.assertIn(private, row['error'])

    def test_model_missing_without_specific_phrase_still_requires_a_code(self) -> None:
        for raw in (
            '{"error":{"code":"11102","message":"unknown service"}}',
            '{"error":{"message":"11102: unknown service"}}',
            '{"error":{"message":"code=11102 unknown service"}}',
            '{"error":"11102: unknown service"}',
            json.dumps({'error': {'message': json.dumps({'code': 11102, 'msg': 'unknown service'})}}),
        ):
            with self.subTest(raw=raw):
                result = self._post(self._body(), 503, raw)
                self.assertEqual(result.status_code, 404, result.text)

    def test_upstream_500_stream_stays_json(self) -> None:
        """普通 5xx 不该被 11102 的改判规则误伤。"""
        body = json.dumps({'error': {'message': 'upstream boom', 'code': 'api_error'}})
        r = self._post(self._body(stream=True), 500, body)
        self.assertEqual(r.status_code, 500)
        self.assertIn('upstream boom', r.text)


if __name__ == '__main__':
    unittest.main()

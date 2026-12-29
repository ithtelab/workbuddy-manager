"""流式转发的「内容空闲」看门狗与客户端断连检测（issue #485）。

现场：上游连接还活着、保活帧一直在来，但正文早就不产出了。`UPSTREAM_TIMEOUT`
是 httpx 的 read timeout，**每收到一个字节就重置**，保活帧会不断把它刷新 ——
于是一条请求可以从 1.8 秒的首帧一直挂到 999 秒，客户端早在 600 秒就弃连了。
这段时间里它一直占着上游连接与并发名额。

这里用假上游复现同一形态：先给一个正文帧，然后只给保活帧，确认
  1. 达到 `STREAM_IDLE_TIMEOUT` 后主动中断，不再无限等待；
  2. 透传不补造事件，客户端可识别流提前结束；
  3. 日志里这条记录带错误说明（不会呈现为「200 正常长耗时」）。
"""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from server import config, db, keysvc, security
from server.services import streamdecode

# 正文帧（choices[0].delta.content 非空）
CONTENT_FRAME = (
    b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
)
# 工具调用增量帧：没有正文，但它是**真实产出**，必须续命。
TOOL_FRAME = (
    b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
    b'"function":{"arguments":"x"}}]}}]}\n\n'
)
# 保活帧：只有注释行 / 空事件，没有任何正文。
KEEPALIVE_FRAME = b': keepalive\n\n'


class SSEActivityTest(unittest.TestCase):
    def test_continued_line_and_payload(self):
        line = 'data: {"x":1}'
        for end in range(len(line)):
            self.assertTrue(streamdecode.has_data_activity(line[:end], line[end:]), end)
        self.assertTrue(streamdecode.has_data_activity(': ping', '\r\ndata: message'))
        self.assertFalse(streamdecode.has_data_activity('data:', '  \r\n'))
        self.assertFalse(streamdecode.has_data_activity(': ', 'data: heartbeat\n\n'))
        self.assertFalse(streamdecode.has_data_activity('', 'event: data: heartbeat\n'))
        self.assertFalse(streamdecode.has_data_activity('data: abc', ''))


class _IdleUpstream:
    """状态 200 的 SSE 上游：一帧正文之后只发保活帧。"""

    status_code = 200
    headers = {'content-type': 'text/event-stream'}

    frame = KEEPALIVE_FRAME

    def __init__(self, split_at: int = 0) -> None:
        self.closed = False
        self.split_at = split_at
        self.elapsed = 0.0
        self.sent = 0

    async def aiter_bytes(self):
        yield CONTENT_FRAME
        # 只推进被测路由的时钟。以收到的实际帧数判断连接何时被切断。
        for _ in range(20):
            self.elapsed += 0.03
            self.sent += 1
            if self.split_at:
                yield self.frame[:self.split_at]
            yield self.frame[self.split_at:]

    async def aclose(self) -> None:
        self.closed = True


class _ToolStream(_IdleUpstream):
    """状态 200 的 SSE 上游：先一帧正文，之后只发 tool_calls 增量（无正文）。

    这是真实存在的形态：模型生成一个大文件的工具参数时，可能连续几分钟只有
    `tool_calls` delta。看门狗按「正文」判会把它误杀，所以必须按数据帧续命。
    """

    frame = TOOL_FRAME


class _Client:
    def __init__(self, resp: _IdleUpstream) -> None:
        self._resp = resp

    def build_request(self, *a, **kw):
        return object()

    async def send(self, req, stream=True):
        return self._resp

    async def post(self, url, **kw):
        return self._resp

    async def aclose(self) -> None:
        return None


class StreamIdleWatchdogTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = config.DB_PATH
        self._orig_users = config.USERS_FILE
        self._orig_idle = config.STREAM_IDLE_TIMEOUT
        config.DB_PATH = Path(self._tmp.name) / 's.db'
        config.USERS_FILE = Path(self._tmp.name) / 'users.json'
        # 100ms 足够区分「会中断」与「一直等」：假上游要发 20×30ms=600ms。
        config.STREAM_IDLE_TIMEOUT = 0.1
        db._conn = None
        db.connect()
        security.save_users({
            'secret': 'S',
            'users': [{'username': 'admin', 'role': 'admin',
                       'pwd_hash': security.make_hash('p')}],
            'api_keys': [],
        })
        from server.main import app
        self.client = TestClient(app)
        self.token = keysvc.create_key('t')['key']
        self.upstream = _IdleUpstream()

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db
        config.USERS_FILE = self._orig_users
        config.STREAM_IDLE_TIMEOUT = self._orig_idle
        try:
            self._tmp.cleanup()
        except PermissionError:
            pass

    def _chat(self, path='/v1/chat/completions'):
        from server.routers import anthropic, gateway, responses

        route = {'/v1/chat/completions': gateway, '/v1/messages': anthropic,
                 '/v1/responses': responses}[path]
        clock = mock.Mock(wraps=time)
        clock.monotonic.side_effect = lambda: self.upstream.elapsed
        body = {'model': 'glm-5.2', 'stream': True}
        if path == '/v1/responses':
            body['input'] = 'hi'
        else:
            body.update(messages=[{'role': 'user', 'content': 'hi'}], max_tokens=128)
        with mock.patch.object(config, 'http_client', lambda *a, **k: _Client(self.upstream)), \
                mock.patch.object(route, 'time', clock):
            return self.client.post(
                path, headers={'Authorization': f'Bearer {self.token}', 'x-api-key': self.token},
                json=body)

    def test_idle_stream_stops_on_fourth_heartbeat(self) -> None:
        r = self._chat()
        self.assertEqual(200, r.status_code, r.text[:300])
        self.assertEqual(self.upstream.sent, 4)
        self.assertEqual(r.content, CONTENT_FRAME + KEEPALIVE_FRAME * 3)
        body = r.content
        self.assertIn(b'hi', body, '首帧正文应已转发给客户端')
        # 转发热路径必须原样透传：中断时**不能**注入网关自己构造的 SSE 帧。
        # 客户端靠「流没有正常结束」判定截断，这与
        # test_gateway_source_does_not_rewrite_sse 是同一条约束。
        self.assertNotIn(b'upstream_idle_timeout', body,
                         '网关不应改写 SSE：中断靠断开连接，不靠注入错误帧')
        self.assertTrue(self.upstream.closed, '中断后必须关闭上游连接')

    def test_abort_is_recorded_as_error(self) -> None:
        self._chat()
        row = db.query_one(
            'SELECT error FROM request_logs ORDER BY id DESC LIMIT 1')
        self.assertIsNotNone(row)
        self.assertIn('idle', (row['error'] or ''),
                      '中断必须落进日志，否则监控会当成正常长耗时请求')

    def test_tool_call_only_stream_is_not_killed(self) -> None:
        """只有 tool_calls 增量、没有正文的流不能被看门狗误杀。

        长工具调用（生成大文件的参数）可能连续几分钟没有 `content` delta。
        看门狗必须按「数据帧」而不是「正文」续命，否则这类合法请求会被中断。
        """
        self.upstream = _ToolStream()
        r = self._chat()
        self.assertEqual(200, r.status_code)
        self.assertEqual(r.content, CONTENT_FRAME + TOOL_FRAME * 20)
        self.assertTrue(self.upstream.closed)
        row = db.query_one(
            'SELECT error FROM request_logs ORDER BY id DESC LIMIT 1')
        self.assertFalse((row['error'] or '').strip(),
                         '正常的工具调用流不应被记成错误')

    def test_split_data_prefix_and_comment_text_across_routes(self):
        for path in ('/v1/chat/completions', '/v1/messages', '/v1/responses'):
            with self.subTest(path=path, kind='tool'):
                self.upstream = _ToolStream(split_at=2)
                reply = self._chat(path)
                self.assertEqual(reply.status_code, 200)
                self.assertEqual(self.upstream.sent, 20)
                if path == '/v1/chat/completions':
                    self.assertEqual(reply.content, CONTENT_FRAME + TOOL_FRAME * 20)
                row = db.query_one('SELECT error FROM request_logs ORDER BY id DESC LIMIT 1')
                self.assertNotIn('idle', row['error'] or '')
            with self.subTest(path=path, kind='comment'):
                self.upstream = _IdleUpstream()
                self.upstream.frame = b': data: heartbeat\n\n'
                reply = self._chat(path)
                self.assertEqual(reply.status_code, 200)
                self.assertEqual(self.upstream.sent, 4)
                row = db.query_one('SELECT error FROM request_logs ORDER BY id DESC LIMIT 1')
                self.assertIn('idle', row['error'] or '')


if __name__ == '__main__':
    unittest.main()

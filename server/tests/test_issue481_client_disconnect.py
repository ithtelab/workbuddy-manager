"""客户端在流式响应中途断开时，必须留下明确的诊断记录（issue #481）。

## 现场

用户看到上游（workbuddy2api）日志里反复出现：

    ERR: [upstream] chat_stream ... transport error: ... context canceled
    WARN: [server] rotate backoff aborted: ctx cancelled

维护者解释：这两行是**请求被取消**，不是崩溃 —— 客户端（piagent）断开或上层
断开时，账号池取消了正在等待的上游请求。但光看这两行分不清是谁先断的：管理端
自己的请求日志里**根本没有这一条**。

## 根因

Starlette 的 StreamingResponse 在 ASGI spec < 2.4 下会用 `listen_for_disconnect`
监听断开并取消整个响应任务。anyio 的取消作用域会在任务退出前**在每个 await 点
重新投递** CancelledError，于是生成器 `finally` 里第一句 `await resp.aclose()`
再次抛出 —— 后面的 `_record()` 与抓包永远走不到：

  · 客户端断开 → 请求日志里凭空少一条（不是记为失败，是没有记录）；
  · 上游连接也只能等 GC，Go 侧只留一行 `context canceled`；
  · 用户无法区分「服务端崩了」还是「客户端先走了」。

## 这里钉住的

  1. 三种流式协议（chat / anthropic / responses）在客户端断开后都要落一条
     request_logs，error 明确是 `client disconnected`；
  2. 上游响应必须被真正关闭（fake 的 `aclose()` 带 await checkpoint —— 没有
     shield 时它在已取消的作用域里会再次抛出，关不掉也记不上）；
  3. 管理端日志有一条 WARNING 说明「客户端断开连接」，`docker logs` 直接可辨；
  4. 取消仍照常向上传播，不吞掉 CancelledError。
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config, db, keysvc  # noqa: E402

# 上游第一个 SSE 数据帧：带正文（role + content），让客户端先真正收到一块数据。
CONTENT_FRAME = (
    b'data: {"choices":[{"delta":{"role":"assistant","content":"hi"}}]}\n\n'
)


class _HangingUpstream:
    """状态 200 的 SSE 上游：发完一帧后一直挂着，直到响应任务被取消。"""

    status_code = 200
    headers = {'content-type': 'text/event-stream'}

    def __init__(self) -> None:
        self.closed = False

    async def aiter_bytes(self):
        yield CONTENT_FRAME
        await asyncio.Event().wait()   # 模拟上游还在长时间生成，永不返回

    async def aclose(self) -> None:
        # 故意留一个 await checkpoint：任务被取消后，若收尾没有 shield，
        # 这一句会再次抛 CancelledError，closed 不会被置位、_record 也走不到。
        await asyncio.sleep(0)
        self.closed = True


class _Client:
    def __init__(self, resp: _HangingUpstream) -> None:
        self._resp = resp

    def build_request(self, *a, **kw):
        return object()

    async def send(self, req, stream=True):
        return self._resp

    async def post(self, url, **kw):
        return self._resp

    async def aclose(self) -> None:
        await asyncio.sleep(0)


class ClientDisconnectDiagnosticsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from server.main import app

        cls._tmp = tempfile.TemporaryDirectory()
        cls._dir = Path(cls._tmp.name)
        cls._orig = (config.DB_PATH, config.USERS_FILE)
        config.DB_PATH = cls._dir / 'disconnect.db'
        config.USERS_FILE = cls._dir / 'users.json'
        config.USERS_FILE.write_text(json.dumps({
            'secret': 'S' * 64,
            'users': [{'username': 'admin', 'role': 'admin', 'pwd_hash': 'x'}],
            'api_keys': [],
        }), encoding='utf-8')
        db._conn = None
        db.connect()
        cls.app = app
        cls.token = keysvc.create_key('disconnect-test')['key']

    @classmethod
    def tearDownClass(cls) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH, config.USERS_FILE = cls._orig
        try:
            cls._tmp.cleanup()
        except PermissionError:
            pass

    def _cases(self) -> list[tuple[str, str, str, dict, dict]]:
        """(协议, logger 名, 路径, 请求头, 请求体)。"""
        auth = {'Authorization': f'Bearer {self.token}'}
        return [
            ('chat', 'workbuddy.gateway', '/v1/chat/completions', auth, {
                'model': 'glm-5.2', 'stream': True,
                'messages': [{'role': 'user', 'content': 'hi'}],
            }),
            ('anthropic', 'workbuddy.anthropic', '/v1/messages',
             {'x-api-key': self.token, 'anthropic-version': '2023-06-01'}, {
                 'model': 'glm-5.2', 'stream': True, 'max_tokens': 64,
                 'messages': [{'role': 'user', 'content': 'hi'}],
             }),
            ('responses', 'workbuddy.responses', '/v1/responses', auth, {
                'model': 'glm-5.2', 'stream': True, 'input': 'hi',
            }),
        ]

    async def _post_then_disconnect(self, path: str, headers: dict,
                                    body_obj: dict) -> list[dict]:
        """按 ASGI spec 2.3 直接跑 app：收到第一块正文后模拟客户端断开。"""
        body = json.dumps(body_obj).encode()
        raw_headers = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
        raw_headers.extend([
            (b'content-type', b'application/json'),
            (b'content-length', str(len(body)).encode()),
        ])
        scope = {
            'type': 'http',
            'asgi': {'version': '3.0', 'spec_version': '2.3'},
            'http_version': '1.1',
            'method': 'POST',
            'scheme': 'http',
            'path': path,
            'raw_path': path.encode(),
            'query_string': b'',
            'root_path': '',
            'headers': raw_headers,
            'client': ('127.0.0.1', 51234),
            'server': ('testserver', 80),
        }
        disconnect = asyncio.Event()
        request_sent = False
        data_chunks = 0
        events: list[dict] = []

        async def receive():
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {'type': 'http.request', 'body': body, 'more_body': False}
            await disconnect.wait()
            return {'type': 'http.disconnect'}

        async def send(message):
            nonlocal data_chunks
            events.append(message)
            if message['type'] == 'http.response.body' and message.get('body'):
                data_chunks += 1
                if data_chunks >= 1:
                    disconnect.set()   # 客户端拿到第一块数据后立刻断开

        await asyncio.wait_for(self.app(scope, receive, send), timeout=5)
        return events

    def test_all_protocols_record_client_disconnect(self) -> None:
        for protocol, logger_name, path, headers, body in self._cases():
            with self.subTest(protocol=protocol):
                upstream = _HangingUpstream()
                with mock.patch.object(
                        config, 'http_client', lambda *a, **k: _Client(upstream)), \
                        self.assertLogs(logger_name, level='WARNING') as logs:
                    asyncio.run(self._post_then_disconnect(path, headers, body))

                self.assertTrue(upstream.closed,
                                '收尾必须关闭上游连接（屏蔽取消后才跑得到）')

                row = db.query_one(
                    'SELECT status, stream, error FROM request_logs '
                    'ORDER BY id DESC LIMIT 1')
                self.assertIsNotNone(row, '客户端断开也必须落一条请求日志')
                self.assertEqual(200, row['status'])
                self.assertEqual(1, row['stream'])
                self.assertIn('client disconnected', (row['error'] or ''),
                              'error 必须明确写出是客户端断开，而不是空（看起来像成功）')

                text = '\n'.join(logs.output)
                self.assertIn('客户端断开连接', text,
                              '管理端日志要留下可区分「谁先断」的一行')
                self.assertNotIn('Traceback', text)

    def test_shielded_cleanup_does_not_hang_request(self) -> None:
        """收尾用了 shield，但取消不能被挂住：整个 ASGI 调用须在超时内返回。"""
        upstream = _HangingUpstream()

        async def scenario():
            with mock.patch.object(
                    config, 'http_client', lambda *a, **k: _Client(upstream)):
                path, headers, body = self._cases()[0][2:]
                return await self._post_then_disconnect(path, headers, body)

        events = asyncio.run(scenario())
        self.assertTrue(any(e.get('body') for e in events
                            if e['type'] == 'http.response.body'))
        self.assertTrue(upstream.closed)
        row = db.query_one(
            'SELECT error FROM request_logs ORDER BY id DESC LIMIT 1')
        self.assertIn('client disconnected', (row['error'] or ''))


if __name__ == '__main__':
    unittest.main()

"""渠道校验与内容审核都必须终止探测，不得将其归类为账号登录失效。"""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config  # noqa: E402
from server.services import tencent  # noqa: E402

# 业务码拼接构造：手抄极易写成 1138/1128，而它正是判据本身。
DASHED = "1" + "1" + "-" + "1" + "2" + "8"
PLAIN = "1" + "1" + "1" + "2" + "8"


def _channel_body() -> bytes:
    return (
        '{"code":' + PLAIN + ',"msg":"request illegal",'
        '"displayTips":{"zh":"这次调用没通过渠道校验，可能不是官方客户端发出的。",'
        '"en":"This call failed channel verification, possibly because it was not sent '
        'from an official client."}}'
    ).encode()


AUTH = {"access_token": "TOK", "uid": "u1", "realm": "cn"}


class _PathAwareClient:
    """按路径应答：/v2 回 400（给定 body），/console 回一条正常的流式数据。"""

    seen: list[str] = []
    body: bytes = b""

    def __init__(self, *a, **k) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def stream(self, method, url, **kw):
        cls = type(self)
        cls.seen.append(url)
        is_v2 = "/v2/" in url

        class _Resp:
            status_code = 400 if is_v2 else 200
            headers = {"content-type": "application/json"}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def aread(self):
                return b"" if not is_v2 else cls.body

            async def aiter_bytes(self):
                if is_v2:
                    return
                yield b'data: {"choices":[{"delta":{"content":"h"}}]}\n\n'

        return _Resp()


class ProbeConsoleFallbackTest(unittest.TestCase):
    def setUp(self) -> None:
        _PathAwareClient.seen = []
        _PathAwareClient.body = _channel_body()

    def test_channel_check_does_not_switch_paths(self) -> None:
        with mock.patch.object(config, "http_client", _PathAwareClient):
            result = asyncio.run(tencent.probe_model(dict(AUTH), "glm-5.2"))
        self.assertEqual((result['status'], result['code']), ('error', PLAIN))
        self.assertIn("渠道校验", result['message'])
        self.assertNotIn("重新登录", result['message'])
        self.assertEqual(len(_PathAwareClient.seen), 1)
        self.assertIn("/v2/", _PathAwareClient.seen[0])

    def test_content_block_does_not_switch_paths(self) -> None:
        """内容审核拦截（同一个业务码）不该触发换路径：那是内容问题，换端点没用。"""
        _PathAwareClient.body = (
            '{"code":"' + DASHED + '","msg":"blocked by security policy"}'
        ).encode()
        with mock.patch.object(config, "http_client", _PathAwareClient):
            ok, msg = asyncio.run(tencent.probe_account(dict(AUTH), "glm-5.2"))
        self.assertFalse(ok)
        self.assertEqual(len(_PathAwareClient.seen), 1,
                         "内容审核拦截不该换路径（换端点解决不了内容问题）")

    def test_is_channel_check_accepts_both_code_spellings(self) -> None:
        for spelling in (DASHED, PLAIN):
            with self.subTest(spelling=spelling):
                self.assertTrue(tencent._is_channel_check(spelling, "没通过渠道校验"))
                self.assertTrue(tencent._is_channel_check(
                    spelling, "This call failed channel verification"))
        # 没有渠道校验文案 → 不命中（内容审核那类要保持原行为）
        self.assertFalse(tencent._is_channel_check(DASHED, "blocked by security policy"))
        self.assertFalse(tencent._is_channel_check(400, "没通过渠道校验"))
        self.assertFalse(tencent._is_channel_check(111280, "没通过渠道校验"))

    def test_probe_only_falls_back_on_unambiguous_missing_paths(self):
        for http_status, headers, raw, category, code, attempts in (
            (404, {}, b'Not Found', 'ok', None, 2),
            (405, {}, b'{"msg":"Method Not Allowed"}', 'ok', None, 2),
            (404, {'Retry-After': '91'}, b'', 'error', '404', 1),
            (405, {}, b'{"retry_policy":{"retry":false}}', 'error', '405', 1),
            (404, {}, b'{"code":11102}', 'no_model', '11102', 1),
            (403, {}, b'<html>WAF private-marker</html>', 'error', None, 1),
            (302, {'Location': 'https://elsewhere.invalid/'}, b'', 'error', None, 1),
            (429, {'Retry-After': '91'}, b'private-marker', 'rate', '429', 1),
            (503, {'Retry-After': '91'}, b'{"code":401,"msg":"private-marker"}', 'error', '503', 1),
            (404, {}, b'{"code":12153,"msg":"private-marker"}', 'error', None, 1),
            (400, {}, b'{"code":11140,"msg":"rate-limiting private-marker"}', 'rate', '429', 1),
            (401, {}, b'private-marker', 'auth', '401', 1),
            (200, {}, b'{"code":12153,"msg":"private-marker"}\n', 'auth', '12153', 1),
            (200, {}, b'data: {"error":{"code":6020}}', 'rate', '6020', 1),
            (200, {}, b'data: {"code":11128,"msg":"channel verification"}\n\n', 'error', '11128', 1),
        ):
            with self.subTest(status=http_status, raw=raw):
                calls = []

                def reply(request):
                    calls.append(request.url.path)
                    if len(calls) == 1:
                        return httpx.Response(http_status, headers=headers, content=raw)
                    return httpx.Response(200, content=b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n')

                def client(*args, **kwargs):
                    return httpx.AsyncClient(transport=httpx.MockTransport(reply), follow_redirects=True)

                with mock.patch.object(config, 'http_client', side_effect=client):
                    result = asyncio.run(tencent.probe_model(dict(AUTH), 'chat'))
                self.assertEqual((result['status'], result['code']), (category, code), result)
                self.assertEqual(len(calls), attempts)
                self.assertNotIn('private-marker', result['message'])
                if code in ('429', '503') and headers:
                    self.assertIn('91', result['message'])


if __name__ == "__main__":
    unittest.main()

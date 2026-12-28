"""面板真实 HTTP 路由的 SSE 防缓冲响应头。上游由内存传输模拟。"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from server import config, security, upstreamsvc
from server.routers import accounts, gateway, playground
from server.tests.static_app import load_static_app


class EventStreamHeadersTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        app = load_static_app(cls, cls.tmp / 'no-static')
        app.dependency_overrides[security.require_admin] = lambda: {'role': 'admin'}
        app.dependency_overrides[security.require_session_admin] = lambda: {'role': 'admin'}
        # 不启动后台任务和定时器。
        cls.client = TestClient(app)
        cls.addClassCleanup(cls.client.close)

    def chat(self, content_type, body):
        def respond(request):
            return httpx.Response(200, headers={'content-type': content_type}, content=body)

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False)
        with (patch.object(config, 'http_client', return_value=client),
              patch.object(upstreamsvc, 'default_upstream', return_value={'base_url': 'https://mock.invalid'}),
              patch.object(playground.upstreamtimeout, 'read_timeout_seconds', return_value=5),
              patch.object(gateway, '_upstream_headers', return_value={}),
              patch.object(gateway, '_record')):
            return self.client.post('/api/playground/chat', json={
                'model': 'mock', 'stream': True, 'messages': [{'role': 'user', 'content': 'hi'}],
            }, headers={'accept': 'text/event-stream', 'accept-encoding': 'gzip'})

    def test_event_stream_disables_proxy_buffering(self):
        stream = b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\ndata: [DONE]\n\n'
        for mime in ('text/event-stream', 'Text/Event-Stream ; charset=UTF-8'):
            with self.subTest(mime=mime):
                response = self.chat(mime, stream)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers.get_list('x-accel-buffering'), ['no'])
                self.assertIn('no-store', response.headers['cache-control'])
                self.assertNotIn('content-encoding', response.headers)
                self.assertEqual(response.content, stream)

    def test_requested_stream_does_not_override_response_type(self):
        for mime in ('application/json; charset=utf-8', 'text/event-stream-extra'):
            with self.subTest(mime=mime):
                response = self.chat(mime, b'{"choices":[]}')
                self.assertEqual(response.status_code, 200)
                self.assertNotIn('x-accel-buffering', response.headers)
                self.assertEqual(response.json(), {'choices': []})

    def test_streamed_zip_download_is_not_an_event_stream(self):
        with (patch.object(accounts, '_group', return_value={'name': 'fixture'}),
              patch.object(accounts, '_require_dir', return_value=self.tmp),
              patch.object(security, 'audit')):
            response = self.client.get('/api/accounts/export')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['content-type'], 'application/zip')
        self.assertIn('attachment', response.headers['content-disposition'])
        self.assertNotIn('x-accel-buffering', response.headers)
        self.assertTrue(response.content.startswith(b'PK'))

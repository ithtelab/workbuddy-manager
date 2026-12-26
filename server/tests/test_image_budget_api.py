"""#529 通过真实路由、内存 SQLite 和 HTTPX 模拟上游验证预算配置与发送体。"""
from __future__ import annotations

import base64
import io
import json
import random
import sqlite3
import unittest
from collections import OrderedDict
from unittest.mock import patch

import httpx
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from server import db, keysvc, security, upstreamsvc
from server.routers import anthropic, gateway, responses, settings
from server.services import grouppool, imagebudget, tap

_SETTINGS = '/api/settings/image-budget'
_MODEL = 'cn:glm-5.3-flash'
_IMAGE = 'data:image/png;base64,' + 'A' * 65536
_NEW = 'data:image/jpeg;base64,compressed'


class ImageBudgetApiTest(unittest.TestCase):
    def setUp(self):
        connection = sqlite3.connect(':memory:', check_same_thread=False)
        self.addCleanup(connection.close)
        connection.row_factory = sqlite3.Row
        connection.executescript(db.SCHEMA)
        self.enterContext(patch.object(db, '_conn', connection))
        db._migrate(connection)
        # 临时库的第一把测试密钥常为 id=1，不能借用其他测试的限流窗口。
        self.enterContext(patch.object(gateway, '_rate', OrderedDict()))
        self.enterContext(patch.object(gateway, 'RATE_MAX_PER_MIN', 0))
        self.enterContext(patch.object(gateway, 'max_body_bytes', return_value=32 * 1024 * 1024))
        self.enterContext(patch.object(upstreamsvc, 'resolve_for_key', return_value={
            'base_url': 'https://upstream.test', 'api_key': 'test-key', 'is_default': True,
        }))

        def user(request: Request):
            if request.headers.get('x-test-token'):
                request.state.token_id = 1
            return {'username': 'fixture', 'role': request.headers.get('x-test-role', 'admin')}

        app = FastAPI()
        app.dependency_overrides[security.current_user] = user
        for module in (settings, gateway, responses, anthropic):
            app.include_router(module.router)
        self.client = self.enterContext(TestClient(app))
        self.auth = {'Authorization': 'Bearer ' + keysvc.create_key(name='image-budget')['key']}
        self.sent = []

        def respond(request):
            payload = json.loads(request.content)
            self.sent.append(payload)
            if payload.get('stream'):
                return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=(
                    b'data: {"choices":[{"index":0,"delta":{"content":"ok"}}]}\n\n'
                    b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
                    b'data: [DONE]\n\n'
                ))
            return httpx.Response(200, json={
                'choices': [{'message': {'role': 'assistant', 'content': 'ok'}, 'finish_reason': 'stop'}],
                'usage': {'prompt_tokens': 1, 'completion_tokens': 1, 'total_tokens': 2},
            })

        def fake_client(*args, **kw):
            return httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False)

        self.enterContext(patch.object(grouppool, 'upstream_client', fake_client))

    def test_only_session_admin_and_json_allowed(self):
        for headers in ({'x-test-role': 'viewer'}, {'x-test-token': '1'}):
            self.assertEqual(self.client.get(_SETTINGS, headers=headers).status_code, 403)
            response = self.client.put(_SETTINGS, headers=headers, json={'mode': 'on'})
            self.assertEqual(response.status_code, 403)
        response = self.client.put(_SETTINGS, headers={'content-type': 'text/plain'},
                                   content='{"mode":"on"}')
        self.assertEqual(response.status_code, 415)
        self.assertEqual(imagebudget.mode(), 'off')
        self.assertFalse(db.list_audit_logs())

    def test_admin_validation_persistence_and_audit(self):
        self.enterContext(patch.object(imagebudget, '_pillow', return_value=object()))
        current = self.client.get(_SETTINGS).json()
        self.assertEqual(current, {
            'mode': 'off', 'available': True, 'trigger_count': 20,
            'trigger_total_bytes': 8388608, 'trigger_single_bytes': 2097152,
            'keep_current': 20, 'keep_history': 10, 'max_history': 40,
        })
        for mode in ('auto', 'on', 'off'):
            result = self.client.put(_SETTINGS, json={'mode': mode})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json(), {**current, 'mode': mode})
            self.assertEqual(self.client.get(_SETTINGS).json(), result.json())
            self.assertEqual(db.get_setting(imagebudget.SETTING_KEY), {'mode': mode})
            audit = db.list_audit_logs()[0]
            self.assertEqual(audit['actor'], 'fixture')
            self.assertEqual(audit['action'], 'update_image_budget')
            self.assertIn('图片预算=' + mode, audit['detail'])
            self.assertTrue(audit['ip'])

        for invalid in ({}, {'mode': 'on', 'keep_current': 0}, {'mode': True},
                        {'mode': 1}, {'mode': None}, {'mode': 'On'}, []):
            self.assertEqual(self.client.put(_SETTINGS, json=invalid).status_code, 422)
        self.assertEqual(imagebudget.mode(), 'off')
        self.assertEqual(len(db.list_audit_logs()), 3)

    def test_missing_dependency_does_not_appear_enabled(self):
        self.enterContext(patch.object(imagebudget, '_pillow', return_value=None))
        self.assertFalse(self.client.get(_SETTINGS).json()['available'])
        for mode in ('on', 'auto'):
            self.assertEqual(self.client.put(_SETTINGS, json={'mode': mode}).status_code, 409)
        self.assertFalse(db.list_audit_logs())
        # 旧环境已开启，依赖丢失后仍可关闭。
        db.set_setting(imagebudget.SETTING_KEY, {'mode': 'on'})
        self.assertEqual(self.client.put(_SETTINGS, json={'mode': 'off'}).status_code, 200)
        self.assertEqual(imagebudget.mode(), 'off')

    @staticmethod
    def _payloads():
        # 第一张是候选图，后面的 20 张均受保护。短图只用作位置标记。
        urls = [_IMAGE] + ['data:image/png;base64,AQ=='] * 20
        images = [{'type': 'input_image', 'image_url': url} for url in urls]
        text = {'type': 'text', 'text': 'exact text'}
        chat = {'model': _MODEL, 'messages': [{'role': 'user', 'content': [text, *images]}]}
        for path in ('/v1/chat/completions', '/v2/chat/completions'):
            yield path, chat
        for path in ('/v1/responses', '/responses'):
            yield path, {'model': _MODEL, 'input': [
                {'type': 'function_call', 'name': 'screenshot', 'call_id': 'c1', 'arguments': '{}'},
                {'type': 'function_call_output', 'call_id': 'c1', 'output': [text, *images]},
            ]}
        yield '/v1/messages', {'model': _MODEL, 'max_tokens': 128, 'messages': [
            {'role': 'assistant', 'content': [
                {'type': 'tool_use', 'id': 'c1', 'name': 'screenshot', 'input': {}}]},
            {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'c1', 'content': [
                text, *[{'type': 'image', 'source': {
                    'type': 'base64', 'media_type': 'image/png', 'data': url.split(',')[1],
                }} for url in urls],
            ]}]},
        ]}

    def _sent_images(self):
        return [part['image_url'] for msg in self.sent[-1]['messages']
                if isinstance(msg.get('content'), list)
                for part in msg['content'] if part['type'] == 'image_url']

    def test_forwarded_body_all_protocols_streaming_and_nonstreaming(self):
        self.enterContext(patch.object(imagebudget, '_pillow', return_value=object()))
        convert = self.enterContext(patch.object(imagebudget, '_convert', return_value=_NEW))
        self.enterContext(patch.object(tap, 'enabled', return_value=True))
        capture = self.enterContext(patch.object(tap, 'capture'))
        self.assertEqual(self.client.put(_SETTINGS, json={'mode': 'auto'}).status_code, 200)
        for path, body in self._payloads():
            for stream in (False, True):
                with self.subTest(path=path, stream=stream):
                    payload = {**body, 'stream': stream}
                    result = self.client.post(path, json=payload, headers=self.auth)
                    self.assertEqual(result.status_code, 200, result.text[:300])
                    sent = self.sent[-1]
                    self.assertEqual(bool(sent.get('stream')), stream)
                    self.assertIn('exact text', json.dumps(sent))
                    self.assertEqual(capture.call_args.kwargs['body'], payload)
                    self.assertEqual(capture.call_args.kwargs['upstream_body'], sent)
                    images = [image['url'] for image in self._sent_images()]
                    self.assertEqual(images, [_NEW] + ['data:image/png;base64,AQ=='] * 20)
                    convert.assert_called_once()
                    convert.reset_mock()

        self.assertEqual(self.client.put(_SETTINGS, json={'mode': 'off'}).status_code, 200)
        path, body = next(self._payloads())
        self.client.post(path, json=body, headers=self.auth)
        self.assertIn(_IMAGE, json.dumps(self.sent[-1]))
        convert.assert_not_called()

    def test_responses_tool_output_real_codec_and_detail(self):
        pillow = imagebudget._pillow()
        if pillow is None:
            self.skipTest('requires Pillow>=13 with JPEG and PNG')
        pixels = random.Random(529).randbytes(256 * 128 * 3)
        with pillow.frombytes('RGB', (256, 128), pixels) as image:
            data = io.BytesIO()
            image.save(data, format='PNG')
        url = 'data:image/png;base64,' + base64.b64encode(data.getvalue()).decode('ascii')
        path, body = next((path, body) for path, body in self._payloads() if path == '/v1/responses')
        output = body['input'][1]['output']
        output[1:2] = [{'type': 'input_image', 'detail': detail, 'image_url': url}
                       for detail in ('original', 'high')]
        self.assertEqual(self.client.put(_SETTINGS, json={'mode': 'auto'}).status_code, 200)
        result = self.client.post(path, json=body, headers=self.auth)
        self.assertEqual(result.status_code, 200, result.text[:300])
        images = self._sent_images()
        self.assertEqual(images[0], {'url': url, 'detail': 'original'})
        self.assertEqual(images[1]['detail'], 'high')
        self.assertTrue(images[1]['url'].startswith('data:image/jpeg;base64,'))
        self.assertLess(len(images[1]['url']), len(url))
        self.assertEqual(images[2:], [{'url': 'data:image/png;base64,AQ=='}] * 20)

    def test_rejected_requests_do_not_start_budget(self):
        apply = self.enterContext(patch.object(imagebudget, 'apply'))
        for path, body in self._payloads():
            self.assertEqual(self.client.post(path, json=body).status_code, 401)
        with patch.object(gateway, 'max_body_bytes', return_value=10):
            for path, body in self._payloads():
                result = self.client.post(path, json=body, headers=self.auth)
                self.assertEqual(result.status_code, 413)
        apply.assert_not_called()
        self.assertFalse(self.sent)

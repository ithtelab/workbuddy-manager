from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from fastapi.testclient import TestClient  # noqa: E402

from server import config, db, keysvc, security  # noqa: E402
from server.routers.gateway import pin_key_realm_model  # noqa: E402
from server.services import wb2api  # noqa: E402


class PinKeyRealmModelTests(unittest.TestCase):
    def test_cn_restricted_key_pins_bare_model(self):
        body = {'model': 'deepseek-v4.1-flash'}
        pin_key_realm_model(body, {'realm': 'cn'})
        self.assertEqual(body['model'], 'cn:deepseek-v4.1-flash')

    def test_unrestricted_key_keeps_bare_model_for_cross_realm(self):
        body = {'model': 'deepseek-v4.1-flash'}
        pin_key_realm_model(body, {'realm': ''})
        self.assertEqual(body['model'], 'deepseek-v4.1-flash')

    def test_explicit_prefix_is_not_double_prefixed(self):
        body = {'model': 'cn:glm-5.2'}
        pin_key_realm_model(body, {'realm': 'cn'})
        self.assertEqual(body['model'], 'cn:glm-5.2')


class CrossRealmConfigValidationTests(unittest.TestCase):
    def test_save_upstream_config_validates_cross_realm(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / 'config.json'
            cfg_path.write_text(json.dumps({'listen': ':7863', 'pool': {}}), encoding='utf-8')
            with mock.patch.object(config, 'UPSTREAM_CONFIG', cfg_path):
                for mode in ('off', 'merge', 'cn_first'):
                    wb2api.save_upstream_config({'pool': {'cross_realm': mode}})
                    saved = json.loads(cfg_path.read_text(encoding='utf-8'))
                    self.assertEqual(saved['pool']['cross_realm'], mode)
                with self.assertRaisesRegex(ValueError, 'cross_realm'):
                    wb2api.save_upstream_config({'pool': {'cross_realm': 'invalid'}})


class GatewayPinKeyRealmE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self._orig = (
            config.AUTH_DIR,
            config.DB_PATH,
            config.USERS_FILE,
            config.WB2API_BASE,
            config.UPSTREAM_CONFIG,
        )
        config.AUTH_DIR = root / 'auths'
        config.AUTH_DIR.mkdir()
        config.DB_PATH = root / 'manager.db'
        config.USERS_FILE = root / 'users.json'
        config.WB2API_BASE = 'http://default.wb2api:7863'
        config.UPSTREAM_CONFIG = root / 'upstream-config.json'
        config.UPSTREAM_CONFIG.write_text(
            json.dumps({'server': {'api_key': 'up-secret'}}),
            encoding='utf-8',
        )

        db._conn = None
        db.connect()
        security.save_users({
            'secret': 'S' * 64,
            'users': [{'username': 'admin', 'role': 'admin', 'pwd_hash': security.make_hash('pw')}],
            'api_keys': [],
        })

        self.cn_key = keysvc.create_key('cn-only', realm='cn')['key']
        self.open_key = keysvc.create_key('unrestricted', realm='')['key']
        self.global_key = keysvc.create_key('global-only', realm='global')['key']

        self.captured_models: list[tuple[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.read().decode('utf-8')) if request.content else {}
            model = body.get('model', '')
            self.captured_models.append((request.url.path, model))
            return httpx.Response(200, json={
                'id': 'chatcmpl-1',
                'object': 'chat.completion',
                'model': model,
                'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'ok'}, 'finish_reason': 'stop'}],
                'usage': {'prompt_tokens': 5, 'completion_tokens': 2, 'total_tokens': 7},
            })

        self._transport = httpx.MockTransport(handler)
        self._http_patch = mock.patch.object(
            config,
            'http_client',
            side_effect=lambda timeout=30, *, connect=10, proxy=None, lane='': httpx.AsyncClient(
                transport=self._transport,
                timeout=httpx.Timeout(timeout, connect=connect),
            ),
        )
        self._http_patch.start()

        from server.main import app
        self.client = TestClient(app)

    def tearDown(self) -> None:
        self._http_patch.stop()
        if db._conn is not None:
            db._conn.close()
            db._conn = None
        (
            config.AUTH_DIR,
            config.DB_PATH,
            config.USERS_FILE,
            config.WB2API_BASE,
            config.UPSTREAM_CONFIG,
        ) = self._orig
        self._tmp.cleanup()

    def _call_three_routes(self, token: str, model: str) -> list[str]:
        self.captured_models.clear()
        hdrs = {'Authorization': f'Bearer {token}'}
        r1 = self.client.post('/v1/chat/completions', headers=hdrs, json={
            'model': model,
            'messages': [{'role': 'user', 'content': 'hi'}],
        })
        self.assertEqual(r1.status_code, 200, r1.text)
        r2 = self.client.post('/v1/messages', headers=hdrs, json={
            'model': model,
            'max_tokens': 32,
            'messages': [{'role': 'user', 'content': 'hi'}],
        })
        self.assertEqual(r2.status_code, 200, r2.text)
        r3 = self.client.post('/v1/responses', headers=hdrs, json={
            'model': model,
            'input': 'hi',
        })
        self.assertEqual(r3.status_code, 200, r3.text)
        return [m for _, m in self.captured_models]

    def test_cn_key_pins_across_all_three_routes(self):
        models = self._call_three_routes(self.cn_key, 'deepseek-v4.1-flash')
        self.assertEqual(models, ['cn:deepseek-v4.1-flash'] * 3)

    def test_unrestricted_key_keeps_bare_model_across_all_three_routes(self):
        models = self._call_three_routes(self.open_key, 'deepseek-v4.1-flash')
        self.assertEqual(models, ['deepseek-v4.1-flash'] * 3)

    def test_global_key_rejects_bare_and_forwards_global_prefix(self):
        r_bad = self.client.post(
            '/v1/chat/completions',
            headers={'Authorization': f'Bearer {self.global_key}'},
            json={'model': 'deepseek-v4.1-flash', 'messages': [{'role': 'user', 'content': 'hi'}]},
        )
        self.assertEqual(r_bad.status_code, 400)
        models = self._call_three_routes(self.global_key, 'global:deepseek-v4.1-flash')
        self.assertEqual(models, ['global:deepseek-v4.1-flash'] * 3)

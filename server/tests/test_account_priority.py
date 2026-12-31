"""Account routing priority read/write/batch API tests (offline)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient
except ImportError:  # optional dependency in this offline sandbox
    FastAPI = HTTPException = TestClient = None

from server import config
from server.services import wb2api


@unittest.skipIf(TestClient is None, 'fastapi/httpx not installed in this environment')
class AccountPriorityApiTest(unittest.TestCase):
    def setUp(self):
        from server import security
        self.security = security
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.auth_dir = Path(self.tmp.name) / 'auths'
        self.auth_dir.mkdir()
        self.file = self.auth_dir / 'workbuddy-a.json'
        self.raw = {'account': {'uid': 'a'}, 'auth': {'accessToken': 't'}, 'custom': 1}
        self.file.write_text(json.dumps(self.raw))
        self.file.chmod(0o600)
        patch = mock.patch.object(config, 'AUTH_DIR', self.auth_dir)
        patch.start()
        self.addCleanup(patch.stop)
        from server.routers import accounts
        app = FastAPI()
        app.include_router(accounts.router)
        app.dependency_overrides[self.security.current_user] = lambda: {'username': 't', 'role': 'admin'}
        app.dependency_overrides[self.security.require_admin] = lambda: {'username': 't', 'role': 'admin'}
        self.client = TestClient(app)
        patch = mock.patch.object(accounts.reload, 'request_restart', return_value=True)
        self.restart = patch.start()
        self.addCleanup(patch.stop)

    def test_list_includes_priority_default_zero(self):
        rows = wb2api.list_auth_accounts(self.auth_dir)
        self.assertEqual(rows[0]['priority'], 0)

    def test_set_priority_roundtrip_and_clear(self):
        r = self.client.put(f'/api/accounts/{self.file.name}/priority', json={'priority': -20})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()['priority'], -20)
        self.assertEqual(json.loads(self.file.read_text())['priority'], -20)
        self.assertEqual(json.loads(self.file.read_text())['custom'], 1)
        self.restart.assert_called_once()
        r = self.client.put(f'/api/accounts/{self.file.name}/priority', json={'priority': 0})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn('priority', json.loads(self.file.read_text()))

    def test_invalid_priority_rejected_without_write(self):
        for value in (1001, -1001, True, 1.0, -0.0, 1.5, 'x', None):
            with self.subTest(value=value):
                r = self.client.put(f'/api/accounts/{self.file.name}/priority', json={'priority': value})
                self.assertEqual(r.status_code, 400)
                self.assertEqual(json.loads(self.file.read_text()), self.raw)

    def test_batch_save_partial_failure_keeps_success_and_draft_is_returned(self):
        second = self.auth_dir / 'workbuddy-b.json'
        second.write_text(json.dumps({'account': {'uid': 'b'}, 'auth': {'accessToken': 't'}}))
        r = self.client.put('/api/accounts/priorities', json={'items': [
            {'file': self.file.name, 'priority': 10},
            {'file': second.name, 'priority': -30},
            {'file': 'workbuddy-missing.json', 'priority': -20},
            {'file': second.name, 'priority': 5000},
        ]})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertFalse(body['ok'])
        self.assertEqual(body['saved'], 2)
        self.assertEqual([x['ok'] for x in body['results']], [True, True, False, False])
        self.assertEqual(json.loads(self.file.read_text())['priority'], 10)
        self.assertEqual(json.loads(second.read_text())['priority'], -30)

    def test_reload_rewrite_preserves_priority_and_weight(self):
        from server.routers import accounts
        self.file.write_text(json.dumps({**self.raw, 'priority': -20, 'weight': 3}))
        result = accounts._uploaded_account(json.loads(self.file.read_text()), self.file.name)
        self.assertEqual(result['priority'], -20)
        self.assertEqual(result['weight'], 3)

    def test_upload_rejects_out_of_range_priority(self):
        from server.routers import accounts
        with self.assertRaises(ValueError):
            accounts._uploaded_account({**self.raw, 'priority': 2000}, self.file.name)


class AccountPriorityServiceTest(unittest.TestCase):
    def setUp(self):
        try:
            import httpx  # noqa: F401
        except ImportError:
            import sys, types, json as _json
            def _atomic_write_json(target, payload):
                target.write_text(_json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            fake = types.ModuleType('server.services.tencent')
            fake._atomic_write_json = _atomic_write_json
            self._fake_tencent = fake
            self._old_tencent = sys.modules.get('server.services.tencent')
            sys.modules['server.services.tencent'] = fake
            self.addCleanup(lambda: (sys.modules.__setitem__('server.services.tencent', self._old_tencent) if self._old_tencent is not None else sys.modules.pop('server.services.tencent', None)))
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.auth_dir = Path(self.tmp.name) / 'auths'
        self.auth_dir.mkdir()
        self.file = self.auth_dir / 'workbuddy-a.json'
        self.raw = {'account': {'uid': 'a'}, 'auth': {'accessToken': 't'}, 'custom': 1}
        self.file.write_text(json.dumps(self.raw))
        self.file.chmod(0o600)

    def test_priority_read_write_and_clear(self):
        self.assertEqual(wb2api.list_auth_accounts(self.auth_dir)[0]['priority'], 0)
        wb2api.set_account_priority(self.file.name, -20, self.auth_dir)
        self.assertEqual(json.loads(self.file.read_text())['priority'], -20)
        self.assertEqual(wb2api.list_auth_accounts(self.auth_dir)[0]['priority'], -20)
        wb2api.set_account_priority(self.file.name, 0, self.auth_dir)
        self.assertNotIn('priority', json.loads(self.file.read_text()))

    def test_batch_priorities_partial_failure_preserves_success(self):
        second = self.auth_dir / 'workbuddy-b.json'
        second.write_text(json.dumps({'account': {'uid': 'b'}, 'auth': {'accessToken': 't'}}))
        out = wb2api.save_account_priorities([
            {'file': self.file.name, 'priority': 10},
            {'file': second.name, 'priority': -30},
            {'file': 'workbuddy-missing.json', 'priority': -20},
            {'file': second.name, 'priority': 5000},
        ], self.auth_dir)
        self.assertEqual([x['ok'] for x in out], [True, True, False, False])
        self.assertEqual(json.loads(self.file.read_text())['priority'], 10)
        self.assertEqual(json.loads(second.read_text())['priority'], -30)

    def test_write_auth_file_preserves_and_clears_priority(self):
        from server.services import tencent
        base = {'uid': 'u1', 'access_token': 'tok', 'refresh_token': '', 'expires_at': 0,
                'domain': '', 'realm': 'cn', 'enterprise_id': '', 'nickname': 'n',
                'device_token': '', 'proxy': ''}
        name, existed = tencent.write_auth_file(base, self.auth_dir)
        self.assertFalse(existed)
        path = self.auth_dir / name
        self.assertNotIn('priority', json.loads(path.read_text()))
        raw = json.loads(path.read_text())
        raw['priority'] = -20
        path.write_text(json.dumps(raw))
        # Re-login/overwrite without priority preserves old value.
        name2, existed2 = tencent.write_auth_file({**base, 'refresh_succeeded_at': 1}, self.auth_dir)
        self.assertTrue(existed2)
        self.assertEqual(json.loads((self.auth_dir / name2).read_text())['priority'], -20)
        # Explicit 0 clears; explicit value overrides.
        tencent.write_auth_file({**base, 'priority': 0}, self.auth_dir)
        self.assertNotIn('priority', json.loads((self.auth_dir / name2).read_text()))
        tencent.write_auth_file({**base, 'priority': 30}, self.auth_dir)
        self.assertEqual(json.loads((self.auth_dir / name2).read_text())['priority'], 30)

    def test_routing_policy_validates_and_mirrors_to_upstream_config(self):
        upstream_cfg = Path(self.tmp.name) / 'upstream-config.json'
        upstream_cfg.write_text(json.dumps({'api_key': 'keep', 'proxies': {'px-a': 'http://a:1'}}))
        from server import db
        with mock.patch.object(config, 'UPSTREAM_CONFIG', upstream_cfg), mock.patch.object(db, 'get_setting', return_value={}), mock.patch.object(db, 'set_setting') as setter:
            default = config.account_routing_config()
            self.assertEqual(default['failover'], 'tier_fallback')
            saved = config.save_account_routing_config({
                'strategy': 'priority_fill', 'affinity': False,
                'affinity_ttl_seconds': 120, 'failover': 'fail_closed',
            })
            self.assertEqual(saved['strategy'], 'priority_fill')
            self.assertFalse(saved['affinity'])
            mirrored = json.loads(upstream_cfg.read_text())
            self.assertEqual(mirrored['account_routing'], saved)
            self.assertEqual(mirrored['api_key'], 'keep')
            self.assertEqual(mirrored['proxies'], {'px-a': 'http://a:1'})
            setter.assert_called_once()
            for bad in ({'strategy': 'x'}, {'affinity': 'no'}, {'failover': 'x'},
                        {'affinity_ttl_seconds': 90000}, {'affinity_ttl_seconds': True},
                        {'affinity_ttl_seconds': 12.5}, {'affinity_ttl_seconds': '30'},
                        {'affinity_ttl_seconds': float('nan')}):
                with self.assertRaises(ValueError, msg=repr(bad)):
                    config.save_account_routing_config(bad)
            # 整数值的 float 仍按整数接受（JSON 数字序列化可能给 120.0）。
            saved_float = config.save_account_routing_config({'affinity_ttl_seconds': 120.0})
            self.assertEqual(saved_float['affinity_ttl_seconds'], 120)

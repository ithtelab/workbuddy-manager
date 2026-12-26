"""#575：网关和单密钥共用 60 秒滑动窗口。所有 HTTP 用例仅走本地测试路由。"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import time
import unittest
from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest import mock

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from server import config, db, keysvc, security
from server.routers import anthropic, gateway, keys, media, responses
from server.routers import security as security_routes
from server.services import pgsync


class WindowTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(gateway, '_rate', OrderedDict()))
        self.enterContext(mock.patch.object(gateway, 'RATE_MAX_PER_MIN', 2))
        self.clock = self.enterContext(mock.patch.object(gateway, 'time', wraps=time))
        self.clock.monotonic.return_value = 100.0

    def test_key_rejection_does_not_consume_global_or_extend_wait(self):
        a = {'id': 1, 'rpm_limit': 1}
        self.assertFalse(gateway._rate_limited(a, 2).limited)
        self.clock.monotonic.return_value = 104.25
        for _ in range(10):
            self.assertEqual(gateway._rate_limited(a, 2).retry_after, 56)
        self.assertFalse(gateway._rate_limited({'id': 2}, 2).limited)
        self.clock.monotonic.return_value = 160.0
        self.assertFalse(gateway._rate_limited(a, 2).limited)

    def test_global_rejection_does_not_consume_key(self):
        a, b = {'id': 1}, {'id': 2, 'rpm_limit': 1}
        self.assertFalse(gateway._rate_limited(a, 1).limited)
        self.clock.monotonic.return_value = 122.5
        for _ in range(20):
            self.assertEqual(gateway._rate_limited(b, 1).retry_after, 38)
        self.assertNotIn(2, gateway._rate)
        self.assertFalse(gateway._rate_limited(b, 2).limited)
        self.assertTrue(gateway._rate_limited(b, 3).limited)

    def test_lowering_limit_waits_for_enough_events_in_both_windows(self):
        a = {'id': 1, 'rpm_limit': 5}
        for i in range(3):
            self.clock.monotonic.return_value = 100 + i * 10
            self.assertFalse(gateway._rate_limited(a, 4).limited)
        self.clock.monotonic.return_value = 129.9
        self.assertFalse(gateway._rate_limited({'id': 2}, 4).limited)
        self.clock.monotonic.return_value = 130.0
        # 单把降为 2，需要等到第 2 条在 170 秒过期；全局降为 1 还要等到 189.9 秒。
        a['rpm_limit'] = 2
        self.assertEqual(gateway._rate_limited(a, 4).retry_after, 40)
        self.assertEqual(gateway._rate_limited(a, 1).retry_after, 60)
        self.clock.monotonic.return_value = 189.89
        self.assertEqual(gateway._rate_limited(a, 1).retry_after, 1)
        self.clock.monotonic.return_value = 190.0
        self.assertFalse(gateway._rate_limited(a, 1).limited)
        self.assertNotIn(2, gateway._rate)

    def test_zero_default_preserves_explicit_limits(self):
        with mock.patch.object(gateway, 'RATE_MAX_PER_MIN', 0):
            a, b = {'id': 1, 'rpm_limit': 1}, {'id': 2, 'rpm_limit': 0}
            self.assertFalse(gateway._rate_limited(a, 3).limited)
            self.assertTrue(gateway._rate_limited(a, 3).limited)
            self.assertFalse(gateway._rate_limited(b, 3).limited)
            self.assertFalse(gateway._rate_limited(b, 3).limited)
            self.assertTrue(gateway._rate_limited(b, 3).limited)
            self.assertFalse(gateway._rate_limited(b, 0).limited)
            self.assertNotIn(None, gateway._rate)
            self.assertNotIn(2, gateway._rate)

    def test_concurrent_admissions_are_atomic(self):
        def request(kid):
            return kid, gateway._rate_limited({'id': kid, 'rpm_limit': 3}, 16).limited

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = pool.map(request, [k for k in range(1, 21) for _ in range(16)])
            counts = Counter(kid for kid, limited in results if not limited)
        self.assertEqual(sum(counts.values()), 16)
        self.assertLessEqual(max(counts.values()), 3)
        self.assertEqual({k: len(v) for k, v in gateway._rate.items() if k is not None}, counts)


class GatewayRpmApiTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.multiple(config, DB_PATH=root / 'test.db',
                                              UPSTREAM_CONFIG=root / 'upstream.json'))
        self.enterContext(mock.patch.object(db, '_conn', None))
        self.addCleanup(db.connect().close)
        self.enterContext(mock.patch.object(gateway, '_rate', OrderedDict()))
        self.enterContext(mock.patch.object(gateway, 'RATE_MAX_PER_MIN', 2))
        self.clock = self.enterContext(mock.patch.object(gateway, 'time', wraps=time))
        self.clock.monotonic.return_value = 100.0
        self.enterContext(mock.patch.object(config, 'http_client',
                                            side_effect=AssertionError('不应访问上游')))
        app = FastAPI()
        for route in (keys, security_routes, gateway, responses, anthropic, media):
            app.include_router(route.router)
        self.user = {'role': 'admin', 'username': 'admin'}
        app.dependency_overrides[security.current_user] = lambda: self.user
        self.client = self.enterContext(TestClient(app))

    def test_migration_and_backup_preserve_limits_without_plaintext(self):
        # 用不含新列的旧表验证迁移，包括重复执行。
        with closing(sqlite3.connect(':memory:')) as conn:
            conn.executescript('\n'.join(line for line in db.SCHEMA.splitlines()
                                         if not line.lstrip().startswith('rpm_limit ')))
            self.assertNotIn('rpm_limit', {r[1] for r in conn.execute('PRAGMA table_info(api_keys)')})
            conn.execute("INSERT INTO api_keys(name, key_hash, prefix, created_at) VALUES('old','h','p',1)")
            db._migrate(conn)
            db._migrate(conn)
            self.assertEqual(conn.execute('SELECT name, rpm_limit FROM api_keys').fetchall(), [('old', 0)])
        self.assertEqual(pgsync._filter_rows('api_keys', ['id', 'key_plain', 'rpm_limit'],
                                             [(1, 'private', 8)]), [(1, '', 8)])
        cfg = [('security', json.dumps({'global_rpm': 50}))]
        self.assertEqual(pgsync._filter_rows('settings', ['key', 'value'], cfg), cfg)

    def test_config_is_independent_and_preserves_old_clients(self):
        url = '/api/security/config'
        self.assertEqual(self.client.get(url).json()['global_rpm'], 0)
        self.assertEqual(self.client.post(url, json={'global_rpm': 4}).status_code, 200)
        original = {'enabled': True, 'mode': 'whitelist'}
        saved = self.client.post(url, json=original).json()
        self.assertEqual(saved['global_rpm'], 4)
        saved = self.client.post(url, json={'global_rpm': 9}).json()
        self.assertTrue(saved['enabled'])
        self.assertEqual(saved['mode'], 'whitelist')
        self.assertEqual(self.client.get(url).json()['global_rpm'], 9)
        self.user['role'] = 'viewer'
        self.assertEqual(self.client.post(url, json={'global_rpm': 0}).status_code, 403)
        self.assertEqual(self.client.get(url).json()['global_rpm'], 9)
        self.assertEqual(self.client.post('/api/keys', json={'name': 'no', 'rpm_limit': 7}).status_code, 403)

    def test_global_config_still_requires_an_admin_session(self):
        def token_user(request: Request):
            request.state.token_id = 1
            return self.user

        self.client.app.dependency_overrides[security.current_user] = token_user
        r = self.client.post('/api/security/config', json={'global_rpm': 5})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(security_routes.get_config()['global_rpm'], 0)

    def test_rate_edits_are_audited_without_key_material(self):
        key = self.client.post('/api/keys', json={'name': 'key', 'rpm_limit': 4}).json()
        self.client.patch(f"/api/keys/{key['id']}", json={'rpm_limit': 8})
        self.client.post('/api/security/config', json={'global_rpm': 9})
        rows = db.list_audit_logs()
        self.assertEqual([r['action'] for r in rows], ['update_security', 'update_key_rpm', 'create_key'])
        self.assertIn('global_rpm=9', rows[0]['detail'])
        self.assertIn('RPM=8', rows[1]['detail'])
        self.assertIn('RPM=4', rows[2]['detail'])
        self.assertTrue(all(r['ip'] for r in rows))
        self.assertNotIn(key['key'], str(rows))

    def test_invalid_saved_values_fall_back_to_deployment_defaults(self):
        key = keysvc.create_key('old')
        db.execute('UPDATE api_keys SET rpm_limit = ? WHERE id = ?', ('invalid', key['id']))
        db.set_setting('security', {'global_rpm': -3})
        self.assertEqual(security_routes.get_config()['global_rpm'], 0)
        found = keysvc.resolve(key['key'])
        self.assertEqual(found['rpm_limit'], 0)
        self.assertEqual([gateway._rate_limited(found).limited for _ in range(3)], [False, False, True])

    def test_invalid_limits_cannot_silently_remove_a_cap(self):
        key = keysvc.create_key('guard', rpm_limit=8)
        for value in (-1, 0.4, True, '7', None, config.MAX_RPM + 1, 10**100):
            with self.subTest(value=value):
                self.assertEqual(self.client.post('/api/security/config',
                                                  json={'global_rpm': value}).status_code, 422)
                self.assertEqual(self.client.post('/api/keys',
                                                  json={'name': 'bad', 'rpm_limit': value}).status_code, 422)
                self.assertEqual(self.client.patch(f"/api/keys/{key['id']}",
                                                   json={'rpm_limit': value}).status_code, 422)
        self.assertEqual(keysvc.resolve(key['key'])['rpm_limit'], 8)

    def test_per_key_edits_apply_to_the_next_request_and_preserve_old_clients(self):
        key = self.client.post('/api/keys', json={'name': 'key', 'rpm_limit': 1}).json()
        url = f"/api/keys/{key['id']}"
        self.assertEqual(self.client.patch(url, json={'name': 'renamed'}).json()['rpm_limit'], 1)
        self.assertEqual(self.client.get('/api/keys').json()[0]['rpm_limit'], 1)
        self.assertEqual(self.client.get(url + '/usage').json()['rpm_limit'], 1)
        headers = {'x-api-key': key['key']}

        def request():
            return self.client.post('/v1/messages/count_tokens', json={}, headers=headers)

        self.assertEqual(request().status_code, 200)
        self.assertEqual(request().status_code, 429)
        self.assertEqual(self.client.patch(url, json={'rpm_limit': 3}).status_code, 200)
        self.assertEqual(request().status_code, 200)
        self.assertEqual(request().status_code, 200)
        self.assertEqual(request().status_code, 429)
        self.assertEqual(self.client.patch(url, json={'rpm_limit': 0}).status_code, 200)
        self.assertEqual(request().status_code, 429, '0 应恢复部署默认 2，而非关闭限流')
        self.clock.monotonic.return_value += 60
        self.assertEqual([request().status_code for _ in range(3)], [200, 200, 429])

    def test_ip_and_key_rejections_do_not_consume_either_window(self):
        key = keysvc.create_key('restricted', rpm_limit=1)
        headers = {'x-api-key': key['key']}
        cfg = {'enabled': True, 'mode': 'whitelist', 'global_rpm': 1}
        self.client.post('/api/security/config', json=cfg)

        def request():
            return self.client.post('/v1/messages/count_tokens', json={}, headers=headers)

        self.assertEqual(request().status_code, 403)
        self.client.post('/api/security/config', json={**cfg, 'enabled': False})
        keysvc.update_key(key['id'], {'enabled': False})
        self.assertEqual(request().status_code, 403)
        self.assertFalse(gateway._rate)
        keysvc.update_key(key['id'], {'enabled': True})
        self.assertEqual(request().status_code, 200)
        self.assertEqual(request().status_code, 429)

    def test_global_rpm_covers_protocols_when_ip_filtering_is_off(self):
        self.enterContext(mock.patch.object(config, 'AUDIT_ALL_ACCESS', True))
        first, second = keysvc.create_key('a'), keysvc.create_key('b')
        cfg = self.client.post('/api/security/config', json={'global_rpm': 1}).json()
        self.assertFalse(cfg['enabled'])
        r = self.client.post('/v1/messages/count_tokens', json={}, headers={'x-api-key': first['key']})
        self.assertEqual(r.status_code, 200)
        self.clock.monotonic.return_value += 1.25
        headers = {'Authorization': 'Bearer ' + second['key']}
        paths = [
            '/v1/models', '/v1/chat/completions', '/v2/chat/completions', '/responses',
            '/v1/responses', '/v1/messages', '/v1/messages/count_tokens', '/v1/tools/search',
            '/v1/images/generations', '/v1/images/edits', '/v1/videos', '/v1/videos/generations',
            '/v1/videos/tasks', '/v1/videos/job', '/v1/videos/job/content',
        ]
        for path in paths:
            with self.subTest(path=path):
                if path in ('/v1/models', '/v1/videos/job', '/v1/videos/job/content'):
                    r = self.client.get(path, headers=headers)
                else:
                    r = self.client.post(path, headers=headers, json={'model': 'a', 'max_tokens': 10})
                self.assertEqual(r.status_code, 429, r.text)
                self.assertEqual(r.headers['Retry-After'], '59')
                self.assertEqual(r.json()['error']['type'], 'rate_limit_error')
                self.assertIn('网关', r.json()['error']['message'])
        rows = db.query('SELECT blocked, reason FROM ip_access_logs ORDER BY id')
        self.assertEqual([tuple(r) for r in rows], [(0, None)] + [(1, 'rate_limited')] * len(paths))
        self.assertEqual(self.client.get('/v1/usage', headers=headers).status_code, 200)
        self.client.post('/api/security/config', json={'global_rpm': 0})
        self.assertEqual(self.client.post('/v1/messages/count_tokens', json={}, headers=headers).status_code, 200)

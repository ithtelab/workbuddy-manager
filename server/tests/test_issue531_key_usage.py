"""issue #531：按 key 查询剩余额度 + 日志按时间窗/key 过滤。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config, db, security  # noqa: E402


class KeyUsageAndLogsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        config.DB_PATH = Path(self._tmp.name) / 'k.db'
        config.USERS_FILE = Path(self._tmp.name) / 'users.json'
        config.AUTH_DIR = Path(self._tmp.name) / 'auths'
        config.STATIC_DIR = Path(self._tmp.name) / 'no-static'
        db._conn = None
        db.connect()
        security.save_users({'secret': 'S', 'users': [
            {'username': 'admin', 'role': 'admin',
             'pwd_hash': security.make_hash('p')}], 'api_keys': []})
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        self._tmp.cleanup()

    def _client(self):
        from fastapi.testclient import TestClient
        from server.main import app
        c = TestClient(app)
        assert c.post('/api/login', json={'username': 'admin',
                                          'password': 'p'}).status_code == 200
        return c

    def test_key_usage_by_id_reports_remaining(self) -> None:
        c = self._client()
        r = c.post('/api/keys', json={
            'name': 'alice', 'quota': 1000, 'quota_credit': 50,
            'daily_quota': 200,
        })
        self.assertEqual(r.status_code, 200, r.text)
        kid = r.json()['id']
        db.execute('UPDATE api_keys SET used_tokens = 250, used_credit = 12, '
                   'daily_used_tokens = 30, daily_used_day = ? WHERE id = ?',
                   (db.day_of(), kid))

        r = c.get(f'/api/keys/{kid}/usage')
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body['id'], kid)
        self.assertEqual(body['quota_credit'], 50)
        self.assertEqual(body['used_credit'], 12)
        self.assertEqual(body['remaining_credit'], 38)
        self.assertEqual(body['remaining_tokens'], 750)
        self.assertEqual(body['daily_remaining_tokens'], 170)
        self.assertNotIn('key', body, '单 key 用量接口不能泄露明文 token')

        r404 = c.get('/api/keys/999999/usage')
        self.assertEqual(r404.status_code, 404)

    def test_logs_from_to_window_and_key_id(self) -> None:
        c = self._client()
        r = c.post('/api/keys', json={'name': 'bob'})
        kid = r.json()['id']
        for ts, status in ((1000, 200), (2000, 200), (3000, 200)):
            db.add_request_log(ts=ts, key_id=kid, ip='1.2.3.4', model='glm-5.2',
                               mapped_model='glm-5.2', status=status,
                               prompt_tokens=1, completion_tokens=1,
                               latency_ms=10, ua='ua', stream=0, credit=0.0,
                               realm='cn')
        r = c.get('/api/logs', params={'key_id': kid, 'from': 1500, 'to': 2500,
                                       'size': 50})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body['total'], 1)
        self.assertEqual([i['ts'] for i in body['items']], [2000])


if __name__ == '__main__':
    unittest.main()

"""登录接口全局限速（issue #508）的回归测试。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import config, db, security
from server.routers import auth


class GlobalFailureWindowTest(unittest.TestCase):
    def setUp(self) -> None:
        self._max = security.LOGIN_RATE_MAX
        self._window = security.LOGIN_RATE_WINDOW
        security.LOGIN_RATE_MAX = 2
        security.LOGIN_RATE_WINDOW = 60
        security.reset_login_rate()

    def tearDown(self) -> None:
        security.LOGIN_RATE_MAX = self._max
        security.LOGIN_RATE_WINDOW = self._window
        security.reset_login_rate()

    def test_blocks_only_after_max_failures(self) -> None:
        self.assertEqual(security.login_rate_limited(), (False, 0))
        security.record_login_failure()
        self.assertEqual(security.login_rate_limited()[0], False)
        security.record_login_failure()
        limited, retry_after = security.login_rate_limited()
        self.assertTrue(limited)
        self.assertGreaterEqual(retry_after, 1)
        self.assertLessEqual(retry_after, 60)

    def test_window_expiry_restores_login(self) -> None:
        security.record_login_failure()
        security.record_login_failure()
        self.assertTrue(security.login_rate_limited()[0])
        security._login_rate_start -= security.LOGIN_RATE_WINDOW + 1
        self.assertEqual(security.login_rate_limited(), (False, 0))
        # 过期后的第一次失败从新窗口重新计数。
        security.record_login_failure()
        self.assertFalse(security.login_rate_limited()[0])


class LoginEndpointRateLimitTest(unittest.TestCase):
    """走 HTTP：达到上限后必须在密码校验之前返回 429，并带 Retry-After。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        root = Path(cls._tmp.name)
        cls._orig = (config.DB_PATH, config.USERS_FILE)
        config.DB_PATH = root / 'manager.db'
        config.USERS_FILE = root / 'users.json'
        config.USERS_FILE.write_text(json.dumps({
            'secret': 'S' * 64,
            'users': [{
                'username': 'admin',
                'role': 'admin',
                'pwd_hash': security.make_hash('correct-horse-battery'),
            }],
            'epoch': 1,
        }), encoding='utf-8')
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        db.connect()
        app = FastAPI()
        app.include_router(auth.router)
        cls.client = TestClient(app)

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

    def setUp(self) -> None:
        security._fail.clear()
        security._user_fail.clear()
        security.reset_login_rate()
        self._max = security.LOGIN_RATE_MAX
        security.LOGIN_RATE_MAX = 2
        self.client.cookies.clear()

    def tearDown(self) -> None:
        security.LOGIN_RATE_MAX = self._max
        security._fail.clear()
        security._user_fail.clear()
        security.reset_login_rate()
        self.client.cookies.clear()

    def _login(self, password: str = 'wrong'):
        return self.client.post('/api/login',
                                json={'username': 'admin', 'password': password})

    def test_third_failure_is_throttled_with_retry_after(self) -> None:
        self.assertEqual(self._login().status_code, 401)
        self.assertEqual(self._login().status_code, 401)
        r = self._login()
        self.assertEqual(r.status_code, 429)
        self.assertIn('登录尝试过于频繁', r.json()['detail'])
        self.assertGreaterEqual(int(r.headers['retry-after']), 1)

    def test_successful_logins_do_not_consume_budget(self) -> None:
        for _ in range(3):
            r = self._login('correct-horse-battery')
            self.assertEqual(r.status_code, 200, r.text)
            self.client.cookies.clear()

    def test_throttle_does_not_hit_per_ip_lockout_message(self) -> None:
        """全局限速与「5 次失败/10 分钟」的按 IP 锁定是两条独立提示。"""
        self._login()
        self._login()
        self.assertIn('登录尝试过于频繁', self._login().json()['detail'])


if __name__ == '__main__':
    unittest.main()

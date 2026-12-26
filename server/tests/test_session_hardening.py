"""管理端会话加固：总时长上限 + 空闲滑动续期 + 一键吊销 + Secure 告警。

起因是用户报「Token 有效期太长了，不会自动失效和轮换，一年内都免密进后台」。

实测澄清：会话是 **7 天**（不是一年 —— 一年那个数字是 `/_next/static/` 的缓存头
`max-age=31536000`，与会话无关）。但报告指出的缺口是真的：7 天里会话不轮换、
也不随活跃度重置，且**没有主动吊销入口**（`sv` 只在改密码/改角色时递增）。

本版三件事，每条都对应一个具体风险：
  1. 缩短总时长（7 天 → 1 天）：限制凭证的有效期上限；
  2. 空闲滑动续期：常用的人不被打扰、放着不用的会话自己过期
     （只减总时长会惩罚常用者、放过闲置者，正好反了）；
  3. 一键吊销所有会话：怀疑凭证被拿到时不必改密码（改密码会连带影响其它用途）。
"""
from __future__ import annotations

import json
import sys
import tempfile
import textwrap
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config, security  # noqa: E402


class _UsersCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig = config.USERS_FILE
        config.USERS_FILE = Path(self._tmp.name) / 'users.json'
        security.save_users({
            'secret': 'S',
            'users': [{'username': 'admin', 'role': 'admin',
                       'pwd_hash': security.make_hash('p')}],
            'api_keys': [],
        })

    def tearDown(self) -> None:
        config.USERS_FILE = self._orig
        try:
            self._tmp.cleanup()
        except PermissionError:
            pass

    def _payload(self, token: str) -> dict:
        cfg = security.load_users()
        return security._unsign(token, cfg['secret']) or {}


class TokenBaselineTest(_UsersCase):
    """载荷里的两个时间基准。"""

    def test_fresh_token_has_iat_and_orig_equal(self) -> None:
        obj = self._payload(security.issue_token('admin', 'admin'))
        self.assertEqual(obj['iat'], obj['orig'])
        self.assertFalse(security.idle_expired(obj))
        self.assertFalse(security.needs_renewal(obj))

    def test_renewal_keeps_orig_but_moves_iat(self) -> None:
        """续期只推后空闲截止，**不延长总寿命**。"""
        base = int(time.time()) - 3600
        first = security.issue_token('admin', 'admin', orig=base)
        o1 = self._payload(first)
        self.assertEqual(o1['orig'], base)
        # 模拟一小时后续期
        renewed = security.issue_token('admin', 'admin', orig=o1['orig'])
        o2 = self._payload(renewed)
        self.assertEqual(o2['orig'], base, '续期不该推后总寿命的起点')
        self.assertEqual(o2['exp'], o1['exp'], 'exp 由 orig 决定，续期后不变')

    def test_exp_is_capped_by_total_days(self) -> None:
        obj = self._payload(security.issue_token('admin', 'admin'))
        self.assertLessEqual(obj['exp'] - obj['orig'], config.SESSION_DAYS * 86400 + 1)


class IdleExpiryTest(_UsersCase):
    def test_idle_expired_boundaries(self) -> None:
        now = int(time.time())
        idle = config.SESSION_IDLE_HOURS * 3600
        # 刚好在窗口内 → 未过期；超出 → 过期
        self.assertFalse(security.idle_expired({'iat': now - idle + 60}))
        self.assertTrue(security.idle_expired({'iat': now - idle - 60}))

    def test_missing_iat_is_treated_as_expired(self) -> None:
        """缺 iat 一律判失效 —— 无法判断活动时间就不能当它「刚活动过」（fail-open）。

        代价是本次升级前签发的旧 cookie 需要重登一次；这是安全修复的合理代价，
        已在 CHANGELOG 说明。
        """
        for bad in ({}, {'iat': None}, {'iat': 0}, {'iat': -1}, {'iat': 'x'}):
            self.assertTrue(security.idle_expired(bad), repr(bad))

    def test_renewal_triggers_after_one_third_of_window(self) -> None:
        now = int(time.time())
        idle = config.SESSION_IDLE_HOURS * 3600
        # 未到 1/3：不续（避免每次请求都重签 cookie）
        self.assertFalse(security.needs_renewal({'iat': now - idle // 4}))
        # 超过 1/3：该续了
        self.assertTrue(security.needs_renewal({'iat': now - idle // 2}))


class IdleDisabledTest(_UsersCase):
    """`WB_SESSION_IDLE_HOURS=0` 的语义：**关掉空闲判定**，不是「立刻过期」。

    `.env.example` 里就是这么写的，但最早的实现是 `> 0 * 3600` ——对任何时间戳都
    成立，于是「设 0 想关掉它」变成「每个会话立刻失效」：登录看起来成功，下一次
    请求就 401，而提示只说「长时间未操作，请重新登录」，完全看不出是配置问题。
    这种「日志里的说法和代码行为相反」的缺陷不会自己暴露，必须有测试钉住。
    """

    def setUp(self) -> None:
        super().setUp()
        self._orig_hours = config.SESSION_IDLE_HOURS
        config.SESSION_IDLE_HOURS = 0

    def tearDown(self) -> None:
        config.SESSION_IDLE_HOURS = self._orig_hours
        super().tearDown()

    def test_zero_disables_idle_check_instead_of_expiring_everything(self) -> None:
        now = int(time.time())
        for obj in ({'iat': now}, {'iat': now - 86400 * 30}, {}):
            self.assertFalse(security.idle_expired(obj),
                             f'关闭空闲判定后不该因闲置而失效: {obj}')

    def test_zero_disables_renewal(self) -> None:
        """没有空闲窗口就无从谈「续期」，不该白白重签 cookie。"""
        now = int(time.time())
        self.assertFalse(security.needs_renewal({'iat': now - 86400 * 30}))

    def test_fresh_login_survives_one_idle_cycle(self) -> None:
        """回归主线：设 0 后**刚登录的会话必须能用**（修复前这一条是红的）。"""
        obj = self._payload(security.issue_token('admin', 'admin'))
        self.assertFalse(security.idle_expired(obj),
                         '设 0 时首次请求不能被判为「长时间未操作」')

    def test_total_lifetime_still_applies(self) -> None:
        """关掉的是**空闲**判定，不是总时长 —— exp 仍然限制会话寿命。"""
        obj = self._payload(security.issue_token('admin', 'admin'))
        self.assertLessEqual(obj['exp'] - obj['orig'], config.SESSION_DAYS * 86400 + 1)


class SessionDaysClampTest(unittest.TestCase):
    """`WB_SESSION_DAYS=0` 必须被钳到 1，不能让 cookie 签出来就已过期。

    在子进程里测：`SESSION_DAYS` 是模块级常量，导入时就定了，进程内改环境变量
    不会重新求值 —— 在测试进程里断言等于什么也测不出来（试过，注入缺陷后照样绿）。
    """

    ROOT = Path(__file__).resolve().parents[2]

    def _run(self, code: str, **env_extra: str) -> str:
        import os
        import subprocess
        env = dict(os.environ, PYTHONPATH=str(self.ROOT), **env_extra)
        out = subprocess.run([sys.executable, '-c', textwrap.dedent(code)],
                             capture_output=True, text=True, env=env, cwd=str(self.ROOT))
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout.strip()

    def _session_days_with(self, value: str) -> int:
        return int(self._run('from server import config; print(config.SESSION_DAYS)',
                             WB_SESSION_DAYS=value))

    def test_zero_and_negative_are_clamped_to_one(self) -> None:
        for bad in ('0', '-1', '-30'):
            self.assertEqual(self._session_days_with(bad), 1,
                             f'WB_SESSION_DAYS={bad} 应被钳到 1（否则登录即过期）')

    def test_valid_values_pass_through(self) -> None:
        self.assertEqual(self._session_days_with('7'), 7)

    def test_login_with_zero_days_still_yields_live_session(self) -> None:
        """端到端：设 0 时**登录签发的 cookie 必须在未来仍然有效**。

        钳位的意义全在这里：0 天会让 exp == orig，`_unsign` 立刻判它过期，
        用户看到的是「登录成功但下一页就退回登录页」。
        注入缺陷时下面的 `_unsign` 返回 None，报错信息会直接指出这一点。
        """
        out = self._run(
            """
            import pathlib, sys, tempfile, time
            td = tempfile.mkdtemp()
            from server import config, security
            config.USERS_FILE = pathlib.Path(td) / 'users.json'
            security.save_users({'secret': 'S', 'users': [
                {'username': 'a', 'role': 'admin', 'pwd_hash': security.make_hash('p')}],
                'api_keys': []})
            tok = security.issue_token('a', 'admin')
            obj = security._unsign(tok, security.load_users()['secret'])
            assert obj is not None, 'cookie 刚签发就被 _unsign 判为过期（exp 已在过去）'
            print(int(obj['exp']) - int(time.time()))
            """,
            WB_SESSION_DAYS='0',
        )
        self.assertGreater(int(out), 0,
                           'WB_SESSION_DAYS=0 时 cookie 签出来就已过期 —— 登录形同虚设')


class RevokeTest(_UsersCase):
    def test_revoke_bumps_sv_and_invalidates_old_token(self) -> None:
        token = security.issue_token('admin', 'admin')
        sv_before = self._payload(token)['sv']
        security.revoke_sessions('admin')
        sv_after = security.session_version(security.load_users(), 'admin')
        self.assertEqual(sv_after, sv_before + 1, 'sv 必须递增')
        # 旧 token 的 sv 已落后 → 鉴权处应判失效（这里直接比对语义）
        self.assertNotEqual(self._payload(token)['sv'], sv_after)

    def test_revoke_only_affects_that_user(self) -> None:
        cfg = security.load_users()
        cfg['users'].append({'username': 'viewer', 'role': 'viewer',
                             'pwd_hash': security.make_hash('p'), 'sv': 3})
        security.save_users(cfg)
        security.revoke_sessions('admin')
        self.assertEqual(security.session_version(security.load_users(), 'viewer'), 3,
                         '吊销某个用户不该影响其它用户')


class SecureWarningTest(unittest.TestCase):
    """反代存在但 cookie 拿不到 Secure 时要告警 —— 这类「以为安全其实没有」很难自查。"""

    def _req(self, headers: dict, scheme: str = 'http'):
        class R:
            def __init__(self) -> None:
                self.headers = headers
                self.url = type('U', (), {'scheme': scheme})()
                # cookie_secure 会读 scope.scheme 与 client.host（对端按可信
                # 反代 127.0.0.1 构造，与「反代在本机」的部署形态一致）
                self.scope = {'scheme': scheme}
                self.client = type('C', (), {'host': '127.0.0.1'})()
        return R()

    def test_warns_behind_proxy_without_proto(self) -> None:
        for h in ({'x-forwarded-for': '1.2.3.4'},
                  {'x-real-ip': '1.2.3.4'},
                  {'x-forwarded-host': 'wb.example.com'}):
            self.assertTrue(security.insecure_cookie_warning(self._req(h)),
                            f'{h} 应告警')

    def test_no_warning_when_secure_already(self) -> None:
        h = {'x-forwarded-for': '1.2.3.4', 'x-forwarded-proto': 'https'}
        self.assertEqual(security.insecure_cookie_warning(self._req(h, 'https')), '')

    def test_no_warning_for_direct_local_access(self) -> None:
        """本地直连 HTTP（无反代）是正常调试形态，不该唠叨。"""
        self.assertEqual(security.insecure_cookie_warning(self._req({})), '')

    def test_explicit_false_is_respected(self) -> None:
        """用户显式关掉 Secure 时不再告警（尊重其选择）。"""
        orig = config.SECURE_COOKIE
        config.SECURE_COOKIE = 'false'
        try:
            self.assertEqual(
                security.insecure_cookie_warning(self._req({'x-forwarded-for': '1.2.3.4'})), '')
        finally:
            config.SECURE_COOKIE = orig


class RevokeEndpointTest(_UsersCase):
    """接口层：吊销端点必须仅管理员可用，且返回 relogin_required。"""

    def setUp(self) -> None:
        super().setUp()
        self._orig_db = config.DB_PATH
        config.DB_PATH = Path(self._tmp.name) / 'm.db'
        from server import db
        db._conn = None
        db.connect()
        self._db = db
        cfg = security.load_users()
        cfg['users'].append({'username': 'viewer', 'role': 'viewer',
                             'pwd_hash': security.make_hash('p')})
        security.save_users(cfg)
        from fastapi.testclient import TestClient
        from server.main import app
        self.client = TestClient(app)

    def tearDown(self) -> None:
        if self._db._conn is not None:
            self._db._conn.close()
        self._db._conn = None
        config.DB_PATH = self._orig_db
        super().tearDown()

    def _login_before_renewal(self) -> str:
        # 使用正常登录签发的会话，推进到空闲窗口中段，不等待真实时钟。
        idle = 3600
        patch = mock.patch.object(config, 'SESSION_IDLE_HOURS', 1)
        patch.start()
        self.addCleanup(patch.stop)
        with mock.patch('server.security.time.time', return_value=time.time() - idle // 2):
            r = self.client.post('/api/login', json={'username': 'admin', 'password': 'p'})
        self.assertEqual(r.status_code, 200, r.text)
        token = self.client.cookies[config.COOKIE_NAME]
        self.assertTrue(security.needs_renewal(self._payload(token)))
        return token

    def test_renewal_does_not_extend_absolute_lifetime(self) -> None:
        before = self._payload(self._login_before_renewal())
        with mock.patch.object(config, 'SESSION_DAYS', config.SESSION_DAYS + 1):
            response = self.client.get('/api/me')
        self.assertEqual(response.status_code, 200)
        after = self._payload(self.client.cookies[config.COOKIE_NAME])
        self.assertGreater(after['iat'], before['iat'])
        for k in ('orig', 'exp', 'username', 'sv'):
            self.assertEqual(after[k], before[k], k)

    def test_revoke_clears_cookie_even_when_renewal_is_due(self) -> None:
        old = self._login_before_renewal()
        r = self.client.post('/api/sessions/revoke')
        self.assertEqual(r.status_code, 200)
        cookies = r.headers.get_list('set-cookie')
        self.assertEqual(len(cookies), 1)
        self.assertIn('Max-Age=0', cookies[0])
        self.assertIsNone(security.renew_session(old))
        self.assertEqual(self.client.get('/api/me').status_code, 401)

    def test_sign_out_retires_this_login_including_its_renewals_only(self) -> None:
        original = self._login_before_renewal()
        other = security.issue_token('admin', 'admin')
        self.assertEqual(self.client.get('/api/me').status_code, 200)
        refreshed = self.client.cookies[config.COOKIE_NAME]
        self.assertNotEqual(original, refreshed)
        self.assertEqual(self.client.post('/api/logout').status_code, 200)
        self.assertIsNone(security.renew_session(original))
        for token, expected in ((refreshed, 401), (original, 401), (other, 200)):
            self.client.cookies.clear()
            self.client.cookies.set(config.COOKIE_NAME, token)
            self.assertEqual(self.client.get('/api/me').status_code, expected)
        row = security.load_users()['users'][0]
        self.assertEqual(list(row['logged_out']), [self._payload(original)['sid']])

    def test_logout_is_idempotent_and_prunes_expired_entries(self) -> None:
        with security.edit_users() as cfg:
            cfg['users'][0]['logged_out'] = {'old-session': time.time() - 60}
        token = security.issue_token('admin', 'admin')
        security.logout_session(token)
        security.logout_session(token)
        row = security.load_users()['users'][0]
        self.assertEqual(len(row['logged_out']), 1)
        self.assertNotIn('old-session', row['logged_out'])
        security.revoke_sessions('admin')
        self.assertNotIn('logged_out', security.load_users()['users'][0])

    @mock.patch.object(config, 'SESSION_IDLE_HOURS', 12)
    def test_logout_survives_shorter_renewal_and_later_expiry_cleanup(self) -> None:
        start = int(time.time())
        with mock.patch.object(config, 'SESSION_DAYS', 7):
            with mock.patch('server.security.time.time', return_value=start):
                token = security.issue_token('admin', 'admin')
            for hours in (10, 17):
                with mock.patch('server.security.time.time', return_value=start + hours * 3600):
                    token = security.renew_session(token)
                    self.assertIsNotNone(token)
        with mock.patch.object(config, 'SESSION_DAYS', 1):
            with mock.patch('server.security.time.time', return_value=start + 22 * 3600):
                shorter = security.renew_session(token)
                self.assertEqual(self._payload(shorter)['exp'], start + 86400)
                security.logout_session(shorter)
            with mock.patch('server.security.time.time', return_value=start + 25 * 3600):
                security.logout_session(security.issue_token('admin', 'admin'))
        with mock.patch.object(config, 'SESSION_DAYS', 7), \
                mock.patch('server.security.time.time', return_value=start + 25 * 3600):
            self.client.cookies.set(config.COOKIE_NAME, token)
            self.assertEqual(self.client.get('/api/me').status_code, 401)
            self.assertIsNone(security.renew_session(token))

    def test_shortened_lifetime_applies_before_renewal(self) -> None:
        with mock.patch.object(config, 'SESSION_DAYS', 7):
            token = security.issue_token('admin', 'admin', orig=int(time.time()) - 86500)
        self.client.cookies.set(config.COOKIE_NAME, token)
        with mock.patch.object(config, 'SESSION_DAYS', 1):
            self.assertEqual(self.client.get('/api/me').status_code, 401)

    def test_malformed_revocation_metadata_fails_closed_until_reset(self) -> None:
        for field, value in [('sv', 'invalid'), ('logged_out', None), ('logged_out', {'old': 'invalid'})]:
            with self.subTest(field=field, value=value):
                token = security.issue_token('admin', 'admin')
                with security.edit_users() as cfg:
                    cfg['users'][0][field] = value
                self.client.cookies.clear()
                self.client.cookies.set(config.COOKIE_NAME, token)
                self.assertEqual(self.client.get('/api/me').status_code, 401)
                self.assertEqual(self.client.post('/api/logout').status_code, 200)
                security.revoke_sessions('admin')
                self.client.cookies.set(config.COOKIE_NAME, security.issue_token('admin', 'admin'))
                self.assertEqual(self.client.get('/api/me').status_code, 200)

    def test_self_password_change_never_renews_old_session(self) -> None:
        self._login_before_renewal()
        r = self.client.patch('/api/users/admin', json={'password': 'changed-for-test-2026'})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()['relogin_required'])
        self.assertNotIn('set-cookie', r.headers)
        self.assertEqual(self.client.get('/api/me').status_code, 401)

    def test_login_does_not_adopt_a_later_session_version(self) -> None:
        original = security.verify_pwd

        def verify_and_revoke(password, stored):
            verified = original(password, stored)
            security.revoke_sessions('admin')
            return verified

        with mock.patch.object(security, 'verify_pwd', side_effect=verify_and_revoke):
            self.client.post('/api/login', json={'username': 'admin', 'password': 'p'})
        self.assertEqual(self.client.get('/api/me').status_code, 401)

    def test_concurrent_changes_preserve_each_revocation(self) -> None:
        with ThreadPoolExecutor(max_workers=4) as pool:
            versions = list(pool.map(security.revoke_sessions, ['admin'] * 8))
        self.assertEqual(sorted(versions), list(range(1, 9)))
        self.assertEqual(security.session_version(security.load_users(), 'admin'), 8)

    def test_browser_writes_check_origin_but_keep_script_compatibility(self) -> None:
        login = {'username': 'admin', 'password': 'p'}
        foreign = {'Origin': 'https://unrelated.example', 'Sec-Fetch-Site': 'cross-site'}
        local = {'Origin': 'http://testserver', 'Sec-Fetch-Site': 'same-origin'}
        self.assertEqual(self.client.post('/api/login', json=login, headers=foreign).status_code, 403)
        self.assertEqual(self.client.post('/api/login', json=login, headers=local).status_code, 200)
        for path in ('/api/logout', '/api/sessions/revoke'):
            for headers in (foreign, {'Origin': 'null'}, {'Sec-Fetch-Site': 'same-site'}):
                with self.subTest(path=path, headers=headers):
                    self.assertEqual(self.client.post(path, headers=headers).status_code, 403)
        self.assertEqual(self.client.get('/api/me').status_code, 200)
        self.assertEqual(self.client.post('/api/logout').status_code, 200)
        self.assertEqual(self.client.get('/api/me').status_code, 401)

    def test_explicitly_trusted_panel_origin(self) -> None:
        headers = {'Origin': 'https://console.example', 'Sec-Fetch-Site': 'same-site'}
        with mock.patch.object(config, 'CORS_ORIGINS', ['https://console.example']):
            r = self.client.post('/api/login', json={'username': 'admin', 'password': 'p'},
                                 headers=headers)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(self.client.post('/api/logout', headers=headers).status_code, 200)

    def test_bare_responses_uses_same_cache_policy_as_v1(self) -> None:
        for path in ('/responses', '/v1/responses'):
            with self.subTest(path=path):
                r = self.client.post(path, json={})
                self.assertIn('no-store', r.headers.get('cache-control', ''))

    def test_requires_admin_and_returns_relogin(self) -> None:
        r = self.client.post('/api/sessions/revoke')
        self.assertEqual(r.status_code, 401, '匿名应被拒')

        self.client.post('/api/login', json={'username': 'viewer', 'password': 'p'})
        self.assertEqual(self.client.post('/api/sessions/revoke').status_code, 403,
                         '只读用户不该能吊销会话')
        self.client.post('/api/logout')

        r = self.client.post('/api/login', json={'username': 'admin', 'password': 'p'})
        self.assertEqual(r.status_code, 200, r.text)
        r = self.client.post('/api/sessions/revoke')
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()['relogin_required'])
        # 吊销后本会话也应失效
        self.assertEqual(self.client.get('/api/me').status_code, 401,
                         '吊销后旧 cookie 应不再被接受')


if __name__ == '__main__':
    unittest.main()

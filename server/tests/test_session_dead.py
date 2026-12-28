"""登录态失效标记（issue #490）。

判定要克制：只认明确的 401 / 12153、连续两次才置位、临时失败不动标记、
查询成功或重登成功立即清除。列表侧把它变成布尔字段 `needs_relogin` 并把积分
快照置空 —— 旧快照会让用户以为账号还能用。
"""
from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from server import config, db
from server.routers import accounts
from server.services import credits, wb2api


class _IsolatedDb(unittest.TestCase):
    """独立临时库：标记存在 settings 表里，不能碰真的 manager.db。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = config.DB_PATH
        self._orig_users = config.USERS_FILE
        config.DB_PATH = Path(self._tmp.name) / 's.db'
        config.USERS_FILE = Path(self._tmp.name) / 'users.json'
        db._conn = None
        db.connect()
        wb2api.invalidate_session_dead_cache()

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db
        config.USERS_FILE = self._orig_users
        wb2api.invalidate_session_dead_cache()
        try:
            self._tmp.cleanup()
        except PermissionError:
            pass


class SessionDeadTest(_IsolatedDb):

    # ── 判定 ──────────────────────────────────────────────
    def test_exact_401_only(self) -> None:
        self.assertTrue(credits._is_upstream_401('查询失败 code=401'))
        # 4010 之类的其它业务码不能被当成 401
        self.assertFalse(credits._is_upstream_401('查询失败 code=4010'))
        self.assertFalse(credits._is_upstream_401('查询失败 code=403'))
        # 网络/代理异常不算登录态失效
        self.assertFalse(credits._is_upstream_401('查询异常: ConnectTimeout'))
        self.assertFalse(credits._is_upstream_401('查询失败 code=401（代理认证失败）'))

    def test_single_failure_does_not_mark(self) -> None:
        credits.note_session_failure('u1')
        self.assertEqual(set(), credits.session_dead_uids(),
                         '一次 401 不应直接判死（可能是网关抖动）')

    def test_two_failures_mark(self) -> None:
        credits.note_session_failure('u1')
        credits.note_session_failure('u1')
        self.assertEqual({'u1'}, credits.session_dead_uids())

    def test_transient_read_failure_does_not_overwrite_existing_marks(self) -> None:
        credits.note_session_failure('u1')
        credits.note_session_failure('u1')
        for options in ({'side_effect': OSError('temporary')}, {'return_value': 'not-json'}):
            with self.subTest(options=options), mock.patch.object(db, 'get_setting', **options):
                credits.note_session_failure('u2')
            self.assertEqual({'u1'}, credits.session_dead_uids())

    def test_clear_on_success(self) -> None:
        credits.note_session_failure('u1')
        credits.note_session_failure('u1')
        self.assertEqual({'u1'}, credits.session_dead_uids())
        credits.clear_session_dead('u1')
        self.assertEqual(set(), credits.session_dead_uids())

    def test_forget_clears_mark(self) -> None:
        credits.note_session_failure('u1')
        credits.note_session_failure('u1')
        credits.forget('u1')
        self.assertEqual(set(), credits.session_dead_uids(),
                         '账号删除后标记必须一起清掉，否则 uid 复用时误报')

    def test_ttl_expiry(self) -> None:
        credits.note_session_failure('u1')
        credits.note_session_failure('u1')
        # 把置位时刻拨回 TTL 之外
        marks = credits._session_dead_raw()
        marks[f'{credits.session_scope()}:u1']['at'] = time.time() - credits._SESSION_DEAD_TTL - 1
        credits._save_session_dead(marks)
        self.assertEqual(set(), credits.session_dead_uids())

    def test_expired_warning_can_be_confirmed_again(self) -> None:
        now = time.time()
        credits._save_session_dead({'u1': {'n': 99, 'at': now - credits._SESSION_DEAD_TTL - 1}})
        credits.note_session_failure('u1')
        self.assertEqual({}, credits.session_dead_since())
        with mock.patch.object(credits.time, 'time', return_value=now + 10):
            credits.note_session_failure('u1')
        with mock.patch.object(credits.time, 'time', return_value=now + 30):
            credits.note_session_failure('u1')
            self.assertEqual({'u1': now + 10}, credits.session_dead_since())

    def test_old_unconfirmed_failure_not_combined_with_fresh_failure(self) -> None:
        with mock.patch.object(credits.time, 'time', return_value=time.time() - 8 * 86400):
            credits.note_session_failure('u1')
        credits.note_session_failure('u1')
        self.assertEqual(set(), credits.session_dead_uids())

    def test_bad_timestamps_do_not_report_permanent_failure(self) -> None:
        now = time.time()
        credits._save_session_dead({'future': now + 8 * 86400, 'bad': 'inf', 'legacy': now})
        self.assertEqual({'legacy': now}, credits.session_dead_since())

    def test_billing_session_error_code_also_requires_two_confirmations(self) -> None:
        # 上游的 HTTP 401 响应带业务信封时，fetch_credits 返回业务码。
        for msg in ('查询失败 code=12153', '企业额度查询失败 code=12153'):
            self.assertTrue(credits._is_upstream_401(msg))
        for msg in ('查询失败 code=121530', '查询失败 code=429', '查询异常: code=12153'):
            self.assertFalse(credits._is_upstream_401(msg))

    def test_billing_http_errors_take_precedence_over_stale_body(self) -> None:
        for enterprise in ('', 'group'):
            for status in (407, 429, 502, 503, 401):
                resp = mock.Mock(status_code=status)
                resp.json.return_value = {'code': 12153}
                client = mock.AsyncMock()
                client.__aenter__.return_value = client
                client.post.return_value = resp
                auth = {'uid': f'u-{enterprise}-{status}', 'access_token': 'at',
                        'enterprise_id': enterprise}
                with mock.patch.object(credits.tencent, '_account_http_client', return_value=client):
                    for _ in range(2):
                        asyncio.run(credits.get_credits(auth, force=True))
                self.assertEqual(status == 401, auth['uid'] in credits.session_dead_uids())

    def test_billing_http_rejection_cannot_clear_warning_with_cached_success(self) -> None:
        for enterprise in ('', 'group'):
            data = {'Accounts': [{'CapacityRemain': 200}], 'limitNum': 200, 'credit': 0}
            for status in (401, 403, 429, 502):
                with self.subTest(enterprise=enterprise, status=status):
                    # 使用独立账号。一次 429 后不能立即用同一会话再请求来构造 502。
                    uid = f'stale-body-{enterprise}-{status}'
                    auth = {'uid': uid, 'access_token': 'at', 'enterprise_id': enterprise}
                    credits.note_session_failure(uid)
                    credits.note_session_failure(uid)
                    resp = mock.Mock(status_code=status)
                    resp.json.return_value = {'code': 0, 'data': data}
                    client = mock.AsyncMock()
                    client.__aenter__.return_value = client
                    client.post.return_value = resp
                    with mock.patch.object(credits.tencent, '_account_http_client', return_value=client):
                        ok, value, message, *_ = asyncio.run(credits.get_credits(auth, force=True))
                    self.assertFalse(ok)
                    self.assertIsNone(value)
                    self.assertIn(f'code={status}', message)
                    self.assertIn(uid, credits.session_dead_uids())
                    self.assertIsNone(credits.cached_credits(uid))

    # ── 本地过期令牌不算「被上游作废」（issue #546）──────────
    def _fetch_401(self, auth: dict) -> tuple:
        async def fake_fetch(_auth: dict):
            return False, None, '查询失败 code=401', []

        with mock.patch.object(credits.tencent, 'fetch_credits', fake_fetch):
            return asyncio.run(credits.get_credits(auth, record=False))

    def test_expired_local_token_401_not_marked(self) -> None:
        """令牌已过期时的 401 是预期结果（还没续期），不能说成被上游作废。"""
        auth = {'uid': 'u-exp', 'access_token': 'at',
                'expires_at': int(time.time()) - 60}
        self._fetch_401(auth)
        self._fetch_401(auth)
        self.assertEqual(set(), credits.session_dead_uids())

    def test_unexpired_token_401_still_marks(self) -> None:
        auth = {'uid': 'u-live', 'access_token': 'at',
                'expires_at': int(time.time()) + 3600}
        self._fetch_401(auth)
        self._fetch_401(auth)
        self.assertEqual({'u-live'}, credits.session_dead_uids())

    def test_missing_expiry_keeps_old_rule(self) -> None:
        """解不出到期时间就不臆测过期：仍按连续 401 计数。"""
        auth = {'uid': 'u-noexp', 'access_token': 'at'}
        self._fetch_401(auth)
        self._fetch_401(auth)
        self.assertEqual({'u-noexp'}, credits.session_dead_uids())

    def test_refreshed_token_counts_again(self) -> None:
        """过期期间不计数；换成未过期的新令牌后 401 仍能正常置位。"""
        auth = {'uid': 'u-ref', 'access_token': 'old',
                'expires_at': int(time.time()) - 60}
        self._fetch_401(auth)
        self._fetch_401(auth)
        self.assertEqual(set(), credits.session_dead_uids())
        auth.update(access_token='new', expires_at=int(time.time()) + 3600)
        self._fetch_401(auth)
        self._fetch_401(auth)
        self.assertEqual({'u-ref'}, credits.session_dead_uids())

    def test_successful_query_clears_mark(self) -> None:
        credits.note_session_failure('u-ok')
        credits.note_session_failure('u-ok')
        self.assertEqual({'u-ok'}, credits.session_dead_uids())

        async def fake_ok(_auth: dict):
            return True, 100, '查询成功', []

        with mock.patch.object(credits.tencent, 'fetch_credits', fake_ok):
            asyncio.run(credits.get_credits({'uid': 'u-ok'}, record=False))
        self.assertEqual(set(), credits.session_dead_uids())

    def test_late_rejection_from_old_login_cannot_rearm_warning(self) -> None:
        async def scenario():
            sent = asyncio.Event()
            finish = asyncio.Event()

            async def delayed(_auth):
                sent.set()
                await finish.wait()
                return False, None, '查询失败 code=401', []

            with mock.patch.object(credits.tencent, 'fetch_credits', delayed):
                pending = asyncio.create_task(credits.get_credits({'uid': 'rotated'}, force=True))
                await sent.wait()
                credits.clear_session_dead('rotated')  # 重新登录或刷新成功
                finish.set()
                await pending

        asyncio.run(scenario())
        self.assertNotIn(f'{credits.session_scope()}:rotated', credits._session_dead_raw())

    def test_overlapping_requests_do_not_confirm_a_single_incident_twice(self) -> None:
        async def delayed(_auth):
            await asyncio.sleep(0)
            return False, None, '查询失败 code=401', []

        async def scenario():
            await asyncio.gather(*(credits.get_credits({'uid': 'busy'}, force=True)
                                   for _ in range(3)))

        with mock.patch.object(credits.tencent, 'fetch_credits', delayed):
            asyncio.run(scenario())
        self.assertEqual(set(), credits.session_dead_uids())
        credits.note_session_failure('busy')
        self.assertEqual({'busy'}, credits.session_dead_uids())

    def test_mark_changes_invalidate_list_cache(self) -> None:
        """标记置位/清除后，列表侧 30 秒缓存必须立刻失效。"""
        wb2api._SESSION_DEAD_CACHE = {'at': time.time(), 'set': set()}
        credits.note_session_failure('u-cache')
        credits.note_session_failure('u-cache')
        self.assertIn('u-cache', wb2api._session_dead_cached(),
                      '置位后列表仍拿旧缓存')
        credits.clear_session_dead('u-cache')
        self.assertNotIn('u-cache', wb2api._session_dead_cached(),
                         '清除后列表仍显示需重登（缓存未失效）')

    # ── 列表合并 ───────────────────────────────────────────
    def test_upstream_auth_failures_hide_stale_balance_without_creating_a_local_warning(self):
        for reason, expected in (
            ('401 token revoked', 'token_revoked'),
            ('401 token expired', 'token_expired'),
            ('12153 session dead', 'session_dead'),
            ('401 auth rejected', 'auth_rejected'),
            ('account restricted by upstream (policy restriction)', 'account_restricted'),
        ):
            with self.subTest(reason=reason):
                status = {'accounts': [{'uid': 'u', 'disabled': True, 'credits': 234,
                                        'disabled_reason': reason}]}
                row = wb2api.merge_pool_status([{'uid': 'u'}], status)[0]
                self.assertFalse(row['needs_relogin'])
                self.assertEqual(row['auth_status'], expected)
                self.assertIsNone(row['credits'])

    def test_known_restriction_takes_precedence_over_a_previous_relogin_warning(self):
        credits.note_session_failure('same')
        credits.note_session_failure('same')
        for reason in ('account restricted by upstream (policy restriction)', '11140 request illegal'):
            status = {'accounts': [{'uid': 'same', 'disabled': True, 'disabled_reason': reason}]}
            row = wb2api.merge_pool_status([{'uid': 'same'}], {})[0]
            self.assertTrue(row['needs_relogin'])
            wb2api.merge_pool_status([row], status)
            self.assertEqual(row['auth_status'], 'account_restricted')
            self.assertFalse(row['needs_relogin'])
            self.assertNotIn('重新登录', row.get('invalid_reason', ''))

    def test_only_active_auth_cooling_hides_stale_credits(self):
        current = {'uid': 'u', 'cooling': True, 'cool_reason': '401 token expired', 'credits': 77}
        status = {'accounts': [current]}
        row = wb2api.merge_pool_status([{'uid': 'u'}], status)[0]
        self.assertEqual(row['auth_status'], 'token_expired')
        self.assertIsNone(row['credits'])
        current['cooling'] = False
        wb2api.merge_pool_status([row], status)
        self.assertNotIn('auth_status', row)
        self.assertEqual(row['credits'], 77)
        current.update(cooling=True, cool_reason='429 rate limit')
        wb2api.merge_pool_status([row], status)
        self.assertNotIn('auth_status', row)
        self.assertEqual(row['credits'], 77)

    def test_merge_pool_status_flags_and_blanks_credits(self) -> None:
        uid = 'a' * 32
        self.addCleanup(self._reset_session_cache)
        wb2api._SESSION_DEAD_CACHE = {'at': time.time(), 'set': {uid}}
        accounts = [{'uid': uid, 'file': 'workbuddy-a.json'}]
        status = {'accounts': [{'uid': uid, 'credits': 1234}]}
        out = wb2api.merge_pool_status(accounts, status)
        self.assertTrue(out[0]['needs_relogin'])
        self.assertIsNone(out[0]['credits'], '失效账号不能继续展示旧快照')
        self.assertIn('登录态失效', out[0]['invalid_reason'])

    def test_merge_pool_status_defaults_false(self) -> None:
        self.addCleanup(self._reset_session_cache)
        wb2api._SESSION_DEAD_CACHE = {'at': time.time(), 'set': set()}
        accounts = [{'uid': 'b' * 32, 'file': 'workbuddy-b.json'}]
        status = {'accounts': [{'uid': 'b' * 32, 'credits': 10}]}
        out = wb2api.merge_pool_status(accounts, status)
        self.assertFalse(out[0]['needs_relogin'])
        self.assertEqual(10, out[0]['credits'])

    @staticmethod
    def _reset_session_cache() -> None:
        wb2api.invalidate_session_dead_cache()


class ProbeClearsMarkTest(_IsolatedDb):
    """测活成功说明令牌可用 → 清掉「需重登」标记（issue #546）。"""

    def _run_test(self, ok: bool) -> dict:
        credits.note_session_failure('uid-probe')
        credits.note_session_failure('uid-probe')
        self.assertEqual({'uid-probe'}, credits.session_dead_uids())
        raw = {'account': {'uid': 'uid-probe'}, 'auth': {'accessToken': 'at'}}

        async def fake_probe(_auth: dict) -> tuple[bool, str]:
            return ok, 'ok' if ok else 'code=401'

        with mock.patch.object(accounts, '_group', return_value={'id': None, 'name': '默认'}), \
             mock.patch.object(accounts, '_require_dir', return_value=config.AUTH_DIR), \
             mock.patch.object(accounts, '_load', return_value=raw), \
             mock.patch.object(accounts.tencent, 'probe_account', fake_probe), \
             mock.patch.object(accounts, '_invalidate_account_cache'):
            return asyncio.run(accounts.account_test('workbuddy-probe.json'))

    def test_probe_success_clears_mark(self) -> None:
        out = self._run_test(True)
        self.assertTrue(out['ok'])
        self.assertEqual(set(), credits.session_dead_uids(),
                         '测活通过后账号仍挂着「需重登」')

    def test_probe_failure_keeps_mark(self) -> None:
        out = self._run_test(False)
        self.assertFalse(out['ok'])
        self.assertEqual({'uid-probe'}, credits.session_dead_uids())


if __name__ == '__main__':
    unittest.main()

import asyncio
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest import mock

from server.services import wb2api


class BannedAccountsTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), '未安装 node，跳过前端逻辑测试')
    def test_frontend_credit_availability(self):
        node = shutil.which('node')
        version = subprocess.check_output([node, '--version'], text=True).strip().lstrip('v')
        if tuple(map(int, version.split('.')[:2])) < (22, 6):
            self.skipTest('需要 node >= 22.6 的 type stripping')
        root = Path(__file__).resolve().parents[2]
        result = subprocess.run(
            [node, '--experimental-strip-types', str(root / 'web/lib/credit-availability.test.mjs')],
            cwd=root, text=True, encoding='utf-8', capture_output=True, timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_ban_requires_semantics_not_11140_alone(self):
        for reason in ('account banned by upstream (request illegal, code 11140, http 403), re-login required',
                       '11140 request illegal', '账号存在异常行为，已被限制使用',
                       'account restricted by upstream (policy restriction)',
                       '账号访问受限', '您的账号因安全策略限制，当前无法访问'):
            self.assertTrue(wb2api.is_account_banned({'disabled': True, 'disabled_reason': reason}))
        for reason in ('11140 The model provider is rate-limiting requests', '12153 session dead', '',
                       'account banned by upstream (request illegal, code 11128, http 400), re-login required'):
            self.assertFalse(wb2api.is_account_banned({'disabled': True, 'disabled_reason': reason}))
        self.assertFalse(wb2api.is_account_banned({'disabled': False, 'disabled_reason': 'request illegal'}))

    def test_revive_refuses_ban_and_unknown_status(self):
        for status in ({'connected': True, 'accounts': [{'uid': 'u', 'disabled': True,
                       'disabled_reason': 'request illegal, code 11140, http 403'}]},
                       {'connected': False}, {'connected': True, 'accounts': []}):
            with self.subTest(status=status), \
                 mock.patch.object(wb2api, 'get_status', new=mock.AsyncMock(return_value=status)), \
                 mock.patch.object(wb2api, '_admin_account_call', new=mock.AsyncMock()) as post:
                ok, message, _ = asyncio.run(wb2api.revive_account('u', base_url='http://group', api_key='key'))
                self.assertFalse(ok)
                self.assertTrue(message)
                post.assert_not_awaited()

    def test_session_failure_still_recoverable(self):
        status = {'connected': True, 'accounts': [{'uid': 'u', 'disabled': True, 'disabled_reason': '12153 session dead'}]}
        with mock.patch.object(wb2api, 'get_status', new=mock.AsyncMock(return_value=status)) as get, \
             mock.patch.object(wb2api, '_admin_account_call', new=mock.AsyncMock(return_value=(True, '', 'ok', {'changed': True, 'disabled': False}))) as post:
            self.assertTrue(asyncio.run(wb2api.revive_account('u', base_url='http://group', api_key='key'))[0])
            get.assert_awaited_once_with(base_url='http://group', api_key='key')
            post.assert_awaited_once_with('u', 'revive', payload={'scope': 'session'},
                                          base_url='http://group', api_key='key')

    def test_revive_applies_to_known_session_reasons_only(self):
        for reason, allowed in (('401 token revoked', True), ('401 token expired', True),
                                ('401 auth rejected', True), ('maintenance', False),
                                ('account restricted by upstream (policy restriction)', False),
                                ('11140 model provider rate limit', False), ('', False)):
            status = {'connected': True, 'accounts': [{'uid': 'u', 'disabled': True,
                                                        'disabled_reason': reason}]}
            with self.subTest(reason=reason), \
                 mock.patch.object(wb2api, 'get_status', new=mock.AsyncMock(return_value=status)), \
                 mock.patch.object(wb2api, '_admin_account_call', new=mock.AsyncMock(
                     return_value=(True, '', 'ok', {'disabled': False}))) as post:
                self.assertIs(asyncio.run(wb2api.revive_account('u'))[0], allowed)
                self.assertEqual(post.await_count, int(allowed))

    def test_account_admin_route_encodes_uid_as_one_segment(self):
        with mock.patch.object(wb2api.config, 'http_client') as factory:
            for uid in ('../admin', '..', '.', 'a\\b', 'a\x00b'):
                self.assertFalse(asyncio.run(wb2api._admin_account_call(uid, 'revive'))[0])
            factory.assert_not_called()

    def test_confirmed_login_clears_old_streak_before_disable_threshold(self):
        from server.routers import accounts
        group = {'base_url': 'http://local'}
        for inline, pending in ((True, True), (True, False), (False, True), (False, False)):
            account = {'uid': 'u', 'disabled': False, 'auth_failures': 2 if pending else 0,
                       'session_sync': not pending}
            status = {'connected': True, 'accounts': [account]}

            async def receive(uid, action, **options):
                self.assertEqual((uid, action, options['payload']), ('u', 'revive', {'scope': 'session'}))
                account.pop('auth_failures')
                return True, '', 'ok', {'changed': True, 'disabled': False}

            with self.subTest(inline=inline), \
                 mock.patch.object(wb2api, 'get_status', new=mock.AsyncMock(return_value=status)), \
                 mock.patch.object(wb2api, '_admin_account_call', side_effect=receive) as post, \
                 mock.patch.object(accounts.upstreamsvc, 'uses_local_group_pool', return_value=False), \
                 mock.patch.object(accounts.upstreamsvc, 'forward_api_key', return_value='key'):
                self.assertFalse(asyncio.run(wb2api.account_disabled('u')))
                if inline:
                    result = asyncio.run(accounts._revive_inline('u', group))
                    self.assertTrue(result['ok'])
                else:
                    asyncio.run(accounts._revive_after_login('u', group))
                post.assert_awaited_once()
                self.assertNotIn('auth_failures', account)

    def test_cooling_account_checkin_depends_on_evidence(self):
        from server.routers import accounts
        for reason, blocked in (('401 token revoked', True), ('12153 session dead', True),
                                ('401 auth rejected', True), ('401 token expired', True),
                                ('account restricted by upstream (policy restriction)', True),
                                ('6004 model rate limit', False), ('14018 credit exhausted', False)):
            items = [{'uid': 'u'}]
            with self.subTest(reason=reason), mock.patch.object(wb2api, '_session_dead_cached', return_value=set()):
                wb2api.merge_pool_status(items, {'accounts': [{'uid': 'u', 'cooling': True, 'cool_reason': reason}]})
                for single in (True, False):
                    self.assertEqual(bool(accounts._checkin_block_reason(items[0], single=single)), blocked)

    def test_login_cannot_auto_revive_banned_account(self):
        from server.routers import accounts
        status = {'connected': True, 'accounts': [{'uid': 'u', 'disabled': True, 'disabled_reason': '11140 request illegal'}]}
        with mock.patch.object(wb2api, 'get_status', new=mock.AsyncMock(return_value=status)), \
             mock.patch.object(wb2api, '_admin_account_call', new=mock.AsyncMock()) as post:
            asyncio.run(accounts._revive_after_login('u', {'base_url': 'http://group'}))
            post.assert_not_awaited()

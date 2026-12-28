"""签到错峰、状态查询或签到回执等待期间，文件和分组都可能已变化。"""
import json
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import call, patch

from server.routers import accounts
from server.services import realm


class CheckinRevalidationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.file = self.directory / 'workbuddy-user.json'
        self.group = {'id': 8, 'auth_dir': str(self.directory), 'base_url': 'https://panel.invalid'}
        self.write()

        def stub(obj, name, **kwargs):
            return stack.enter_context(patch.object(obj, name, **kwargs))

        stub(accounts, '_group', side_effect=lambda _: dict(self.group))
        stub(accounts.config, 'checkin_delay_bounds', return_value=(0, 0))
        stub(realm, 'global_enabled', return_value=True)
        stub(accounts.upstreamsvc, 'uses_local_group_pool', return_value=False)
        stub(accounts.upstreamsvc, 'forward_api_key', return_value='')
        self.status = stub(accounts.wb2api, 'get_status', return_value={})
        self.dead = stub(accounts.wb2api, '_session_dead_cached', return_value=set())
        self.done = stub(accounts.db, 'checkin_done_since', return_value={})
        self.logged = stub(accounts.db, 'add_checkin_log')
        self.send = stub(accounts.tencent, 'checkin', return_value=(0, 'ok'))
        self.balance = stub(accounts.creditsvc, 'get_credits', return_value=(True, 5, 'ok', False, None, []))
        self.invalidate = stub(accounts.creditsvc, 'invalidate')
        self.list_changed = stub(accounts.accountcache, 'invalidate')

    def write(self, **values):
        doc = {'uid': 'user', 'realm': 'global', 'accessToken': 'fixture', **values}
        self.file.write_text(json.dumps(doc), encoding='utf-8')

    async def single(self):
        return await accounts.account_checkin(self.file.name, upstream_id=8, user={})

    async def batch(self):
        return await accounts.checkin_all(upstream_id=8, user={})

    async def test_flat_and_nested_accounts_use_top_level_realm_and_group(self):
        (self.directory / 'workbuddy-other.json').write_text(json.dumps({
            'account': {'uid': 'other'}, 'auth': {'accessToken': 'other-fixture'},
            'realm': 'global', 'proxy_session': 'other-session',
        }), encoding='utf-8')
        result = await self.batch()
        self.assertEqual((result['total'], result['succeeded']), (2, 2))
        payloads = {payload['uid']: payload for (payload, version), _ in self.send.await_args_list
                    if version == 'global'}
        self.assertEqual(set(payloads), {'other', 'user'})
        self.assertEqual(payloads['other']['proxy_session'], 'other-session')
        self.assertEqual(payloads['user']['_risk_auth_dir'], str(self.directory))
        self.invalidate.assert_has_calls([call(uid, auth_dir=self.directory) for uid in payloads], any_order=True)
        self.list_changed.assert_called_with(8)

    async def test_stale_account_or_group_does_not_submit_or_write_a_log(self):
        for route in (self.single, self.batch):
            for change in ('uid', 'realm', 'enterprise', 'expiry', 'missing', 'group'):
                with self.subTest(route=route.__name__, change=change):
                    self.group['auth_dir'] = str(self.directory)
                    self.write()

                    async def change_while_waiting(**_):
                        if change == 'missing':
                            self.file.unlink(missing_ok=True)
                        elif change == 'group':
                            self.group['auth_dir'] = str(self.directory / 'moved')
                        else:
                            self.write(**{
                                'uid': {'uid': 'new'}, 'realm': {'realm': 'cn'},
                                'enterprise': {'enterpriseId': 'new-team'},
                                'expiry': {'expiresAt': int(time.time()) - 1},
                            }[change])
                        return {}

                    self.status.side_effect = change_while_waiting
                    out = await route()
                    row = out['results'][0] if 'results' in out else out
                    self.assertTrue(row['skipped'], row)
                    self.send.assert_not_awaited()
                    self.balance.assert_not_awaited()
                    self.logged.assert_not_called()
                    self.invalidate.assert_not_called()

    async def test_batch_rechecks_new_protection_and_relogin_after_queue(self):
        for state in ({'manual_disabled': True}, {'disabled': True},
                      {'refresh_risk': {'needs_review': True}},
                      {'cooling': True, 'cool_reason': '12153 session dead'}, {}):
            with self.subTest(state=state):
                self.status.side_effect = [{}, {'accounts': [{'uid': 'user', **state}]}]
                self.dead.side_effect = [set(), set() if state else {'user'}]
                out = await self.batch()
                self.assertEqual((out['inactive'], out['total']), (1, 0))
                self.send.assert_not_awaited()
                self.logged.assert_not_called()

    async def test_batch_stops_contacting_previous_gateway_after_group_change(self):
        async def rebind(**_):
            self.group['base_url'] = 'https://new.invalid'
            return {}

        self.status.side_effect = rebind
        out = await self.batch()
        self.assertEqual((out['inactive'], out['total']), (1, 0))
        self.status.assert_awaited_once()
        self.send.assert_not_awaited()
        self.logged.assert_not_called()

    async def test_batch_honors_new_opt_out_and_daily_receipt(self):
        async def opt_out(**_):
            self.write(skip_tasks=True)
            return {}

        self.status.side_effect = opt_out
        out = await self.batch()
        self.assertEqual((out['skip_tasks'], out['total']), (1, 0))
        self.write()
        self.status.side_effect = None
        self.done.side_effect = [{}, {'user': int(time.time())}]
        out = await self.batch()
        self.assertEqual((out['already'], out['total']), (1, 0))
        self.send.assert_not_awaited()
        self.logged.assert_not_called()

    async def test_single_uses_current_credentials_keeps_manual_pause(self):
        async def renew_while_waiting(**_):
            self.write(accessToken='fresh', skip_tasks=True)
            return {'accounts': [{'uid': 'user', 'manual_disabled': True}]}

        self.status.side_effect = renew_while_waiting
        out = await self.single()
        self.assertEqual(out['credits'], 5)
        self.assertEqual(self.send.await_args.args[0]['access_token'], 'fresh')
        self.assertEqual(self.balance.await_args.args[0]['access_token'], 'fresh')
        self.assertTrue(json.loads(self.file.read_text(encoding='utf-8'))['skip_tasks'])

    async def test_single_recognizes_inactive_group_auth_for_both_file_names(self):
        stopped = self.file.with_name(self.file.name + '.disabled')
        self.file.rename(stopped)
        status = {'connected': True, 'accounts': [], 'inactive_auth': {}}
        with patch.object(accounts.upstreamsvc, 'uses_local_group_pool', return_value=True), \
                patch.object(accounts.grouppool, 'group_pool_status', return_value=status):
            for reason in ('account_restricted', 'token_revoked', 'session_dead',
                           'token_expired', 'auth_rejected'):
                status['inactive_auth'] = {'user': reason}
                for name in (self.file.name, stopped.name):
                    with self.subTest(reason=reason, name=name):
                        result = await accounts.account_checkin(name, upstream_id=8, user={})
                        self.assertTrue(result.get('inactive'), result)
                        self.assertTrue(result.get('skipped'), result)
                        self.send.assert_not_awaited()
                        self.balance.assert_not_awaited()
                        self.logged.assert_not_called()

            # #581 手动停用本身仍允许单签，既不恢复账号也不改写文件。
            status['inactive_auth'] = {}
            self.assertTrue((await self.single())['ok'])
            self.send.assert_awaited_once()
            self.assertTrue(stopped.is_file())
            self.assertFalse(self.file.exists())

    async def test_single_rechecks_if_file_was_renamed_during_status_read(self):
        stopped = self.file.with_name(self.file.name + '.disabled')

        async def stop_during_status(**_):
            self.file.rename(stopped)
            return {}

        self.status.side_effect = stop_during_status
        self.assertTrue((await self.single())['inactive'])
        self.send.assert_not_awaited()
        self.logged.assert_not_called()

    async def test_single_does_not_use_previous_token_for_followup_balance(self):
        for changed in ({'accessToken': 'new-login'}, {'expiresAt': int(time.time()) - 1}):
            with self.subTest(change=next(iter(changed))):
                self.write()
                self.invalidate.reset_mock()

                async def changed_during_checkin(*_):
                    self.write(**changed)
                    return 0, 'ok'

                self.send.side_effect = changed_during_checkin
                out = await self.single()
                self.assertTrue(out['ok'])
                self.assertIsNone(out['credits'])
                self.invalidate.assert_called_once_with('user', auth_dir=self.directory)
                self.balance.assert_not_awaited()

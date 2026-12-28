"""活动看门狗只查询实际可用的国内版，账号在排队期间可能被替换。"""
from __future__ import annotations

import asyncio
import unittest
from unittest import mock

from server.services import dailyplan, realm, tencent, watchdog, wb2api


class CompensationRealmTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.rows = []
        self.files = {}
        self.enterContext(mock.patch.object(watchdog.upstreamsvc, 'list_upstreams', return_value=[
            {'auth_dir': 'other-group', 'enabled': False},
            {'auth_dir': 'test-only', 'is_default': False}]))
        self.enterContext(mock.patch.object(wb2api, 'list_auth_accounts', return_value=self.rows))
        self.read = self.enterContext(mock.patch.object(
            wb2api, 'read_account_file', side_effect=lambda file, directory: self.files[file]))
        self.probe = self.enterContext(mock.patch.object(
            tencent, 'compensation_status', return_value=(True, {'claimed': False, 'credit_num': 10}, 'ok')))

    def add(self, uid, raw, **attributes):
        file = f'workbuddy-{uid}.json'
        if 'auth' in raw:
            raw.setdefault('account', {'uid': uid})
        self.rows.append(dict(uid=uid, file=file, **attributes))
        self.files[file] = raw
        return file

    async def test_skips_unavailable_or_unsupported_realms_before_querying(self):
        self.add('top', {'realm': 'global', 'auth': {'accessToken': 'fake'}})
        self.add('nested', {'auth': {'realm': 'global', 'accessToken': 'fake'}})
        self.add('domain', {'auth': {'domain': 'www.workbuddy.ai', 'accessToken': 'fake'}})
        self.add('conflict', {'realm': 'cn', 'auth': {'realm': 'global', 'accessToken': 'fake'}})
        self.add('unavailable', {'auth': {'accessToken': 'fake'}}, realm_unavailable=True)
        self.add('disabled', {'auth': {'accessToken': 'fake'}}, disabled_by_panel=True)
        self.add('paused', {'auth': {'accessToken': 'fake'}, 'skip_tasks': True})
        self.add('moved', {'account': {'uid': 'changed'}, 'auth': {'accessToken': 'fake'}})
        self.add('removed', {'account': {}, 'auth': {'accessToken': 'fake'}})
        for enabled in (True, False):
            with self.subTest(enabled=enabled), mock.patch.object(
                    realm, 'global_enabled', return_value=enabled):
                result = await watchdog.scan_compensation()
                self.assertTrue(result['ok'])
                self.assertEqual(result['total'], 0)
                self.assertEqual(result['results'], [])
        self.probe.assert_not_awaited()

    async def test_domestic_new_and_legacy_formats_stay_available(self):
        self.add('domestic', {'realm': 'cn', 'account': {'uid': 'domestic'},
                              'auth': {'accessToken': 'fake'}})
        self.add('legacy', {'uid': 'legacy', 'accessToken': 'fake'})
        with mock.patch.object(realm, 'global_enabled', return_value=False):
            result = await watchdog.scan_compensation()
        self.assertEqual((result['claimable'], result['failed'], result['total']), (2, 0, 2))
        self.assertEqual(self.probe.await_count, 2)
        for call in self.probe.await_args_list:
            auth, version = call.args
            self.assertEqual(version, 'cn')
            self.assertEqual(auth['realm'], 'cn')
            self.assertEqual(auth['_risk_auth_dir'], 'test-only')
            self.assertTrue(auth['_risk_cached'])

    async def test_rechecks_actual_account_after_waiting_for_a_slot(self):
        for i in range(5):
            last = self.add(str(i), {'auth': {'accessToken': 'fake'}})
        ready = asyncio.Event()
        release = asyncio.Event()

        async def blocked(auth, version):
            if self.probe.await_count == 4:
                ready.set()
            await release.wait()
            return True, {'claimed': False, 'credit_num': 10}, 'ok'

        self.probe.side_effect = blocked
        task = asyncio.create_task(watchdog.scan_compensation())
        try:
            await asyncio.wait_for(ready.wait(), 3)
            self.files[last] = {'account': {'uid': '4'},
                                'auth': {'accessToken': 'different', 'realm': 'global'}}
        finally:
            release.set()
        result = await asyncio.wait_for(task, 3)
        self.assertEqual(result['total'], 4)
        self.assertEqual(self.probe.await_count, 4)

    async def test_another_accounts_success_never_retries_failed_or_uncertain_checks(self):
        self.add('one', {'auth': {'accessToken': 'fake'}})
        self.add('two', {'auth': {'accessToken': 'fake'}})
        cfg = watchdog._default_config()
        cfg.update(auto_claim=True, scan_compensation=True, targets=[{'enabled': True}])
        self.enterContext(mock.patch.object(watchdog, 'load_config', return_value=cfg))
        self.enterContext(mock.patch.object(watchdog, '_check_target', return_value={
            'name': 'local', 'status': 'changed', 'verdict': {}}))
        self.enterContext(mock.patch.object(watchdog, '_should_notify', return_value=False))
        self.enterContext(mock.patch.object(watchdog, '_save_state'))
        self.enterContext(mock.patch.object(watchdog, '_state_target', return_value={}))
        run = self.enterContext(mock.patch.object(dailyplan, 'run_task', return_value=(True, 'ok')))
        available = (True, {'claimed': False, 'credit_num': 10}, 'ok')
        for second in ((False, {}, '401'), (False, {}, '403'), (False, {}, '429'),
                       (True, {}, 'unknown'), (True, {'credit_num': 10}, 'ambiguous'), OSError('test')):
            with self.subTest(second=second):
                self.probe.side_effect = [available, second]
                result = await watchdog.run_once('test')
                self.assertEqual(result['scan']['claimable'], 1)
                self.assertFalse(result['claim']['ok'])
                run.assert_not_awaited()
        self.probe.side_effect = [available, (True, {'claimed': True}, 'ok')]
        result = await watchdog.run_once('test')
        self.assertTrue(result['claim']['ok'])
        run.assert_awaited_once_with('compensation')

"""同址、不同账号目录的保护暂停只作用于本组，包括相同 UID 的情况。"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

import httpx

from server import config, db, upstreamsvc
from server.services import accountcache, accountrisk, credits, grouppool, renew, tencent, wb2api


class LocalGroupRiskTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(temp)
        self.main, self.local, self.other = (root / name for name in ('default', 'local', 'other'))
        self.now = int(time.time())
        self.uid = 'shared-uid'
        for directory in (self.main, self.local, self.other):
            directory.mkdir()
            (directory / 'workbuddy-a.json').write_text(json.dumps({
                'account': {'uid': self.uid, 'nickname': directory.name},
                'auth': {'accessToken': 'at', 'refreshToken': 'rt', 'realm': 'cn',
                         'expiresAt': self.now + (30 if directory == self.local else 864000)},
            }), encoding='utf-8')
        self.enterContext(mock.patch.multiple(
            config, AUTH_DIR=self.main, DB_PATH=root / 'manager.db', USERS_FILE=root / 'users.json',
            WB2API_BASE='http://127.0.0.1:9763', upstream_api_key=lambda: ''))
        self.enterContext(mock.patch.object(db, '_conn', None))
        self.addCleanup(lambda: db._conn and db._conn.close())
        self.enterContext(mock.patch.object(accountrisk, '_warnings_cache', {}))
        self.enterContext(mock.patch.object(accountcache, '_cache', {}))
        self.enterContext(mock.patch.object(grouppool, '_runtime_by_group', {}))
        self.enterContext(mock.patch.object(credits, 'snapshot_entries', return_value={'accounts': []}))
        self.enterContext(mock.patch.object(accountrisk, 'time', mock.Mock(time=lambda: self.now)))
        self.groups = [
            dict(id=i, name=d.name, auth_dir=str(d), base_url='http://localhost:9763/',
                 api_key='', is_default=False, enabled=True)
            for i, d in enumerate((self.local, self.other), 1)
        ]
        self.enterContext(mock.patch.object(
            upstreamsvc, 'list_upstreams', side_effect=lambda include_default=True:
            ([upstreamsvc.default_upstream()] if include_default else []) + self.groups))
        self.enterContext(mock.patch.object(
            upstreamsvc, 'get_upstream', side_effect=lambda i: self.groups[i-1]))
        self.blocked = [
            self.enterContext(mock.patch.object(wb2api, name, side_effect=AssertionError(name)))
            for name in ('get_status', 'set_refresh_risk', 'clear_refresh_risk', '_admin_account_call')
        ]
        accountrisk.initialize()

    def tearDown(self):
        for action in self.blocked:
            action.assert_not_called()

    async def test_local_status_never_imports_default_pool_warnings(self):
        default_status = {'connected': True, 'accounts': [
            {'uid': uid, 'refresh_risk': {'until': self.now + 600, 'failures': 1,
                                        'last_failure_at': self.now}}
            for uid in (self.uid, 'outside')
        ]}
        with mock.patch.object(wb2api, 'get_status', return_value=default_status) as status:
            items = (await accountrisk.warnings(all_groups=True))['items']
            self.assertEqual({item['group'] for item in items}, {'默认上游'})
            self.assertEqual(await accountrisk.paused_targets(self.local), set())
            self.assertEqual(await accountrisk.paused_targets(self.other), set())
            status.assert_awaited_once()
        self.assertTrue(accountrisk.paused_cached(self.uid, self.main))
        self.assertFalse(accountrisk.paused_cached(self.uid, self.local))
        self.assertEqual((await accountrisk.warnings(group_id=1))['items'], [])

    async def test_pause_and_resume_only_affect_selected_directory(self):
        accountcache.put((1,), {'cached': True})
        accountcache.put((None,), {'default': True})
        self.assertTrue(await accountrisk.pause_refresh(self.uid, self.local, retry_after=900))
        self.assertIsNone(accountcache.get((1,)))
        self.assertIsNotNone(accountcache.get((None,)))
        self.assertEqual(await accountrisk.paused_targets(self.local), {self.uid})
        self.assertFalse(accountrisk.paused_cached(self.uid, self.main))
        self.assertFalse(await accountrisk.paused(self.uid, self.other))
        status = grouppool.group_pool_status(self.groups[0])
        self.assertEqual((status['healthy'], status['cooling'], status['disabled']), (0, 1, 0))
        self.assertTrue(status['accounts'][0]['refresh_risk']['paused'])
        self.assertEqual(grouppool.group_pool_status(self.groups[1])['healthy'], 1)
        item, = (await accountrisk.warnings(group_id=1))['items']
        self.assertTrue(item['paused'])
        self.assertEqual(item['pause_until'], self.now + 900)
        self.assertTrue(accountrisk.acknowledge(item['id']))
        await accountrisk.note_refresh_success(self.uid, self.local)
        self.assertTrue(await accountrisk.paused(self.uid, self.local))
        self.assertTrue(await accountrisk.pause_refresh(self.uid, self.other))
        accountcache.put((1,), {'paused': True})
        self.assertEqual(await accountrisk.resume(item['id']), (True, ''))
        self.assertIsNone(accountcache.get((1,)))
        self.assertFalse(await accountrisk.paused(self.uid, self.local))
        self.assertTrue(await accountrisk.paused(self.uid, self.other))
        self.assertEqual((await accountrisk.warnings(group_id=1, active_only=True))['items'], [])
        self.assertEqual(grouppool.group_pool_status(self.groups[0])['healthy'], 1)
        # 重放已解除的同一条日志，不能再次暂停。
        self.assertFalse(await accountrisk.pause_refresh(self.uid, self.local, ts=item['ts']))

    async def test_local_review_matches_gateway_recovery_window(self):
        for expected in (1, 2, 3):
            self.assertTrue(await accountrisk.pause_refresh(self.uid, self.local, retry_after=1))
            self.now += 1
            self.assertTrue(await accountrisk.pause_refresh(self.uid, self.local, retry_after=1))
            item = (await accountrisk.warnings(group_id=1))['items'][0]
            self.assertEqual(item['failures'], expected)
            self.assertEqual(item['pause_until'], self.now + 300)
            self.assertEqual(item['needs_review'], expected == 3)
            self.now += 301
        self.now += 86400
        await accountrisk.note_refresh_success(self.uid, self.local)
        self.assertTrue(await accountrisk.paused(self.uid, self.local))
        self.assertTrue((await accountrisk.resume(item['id']))[0])
        self.assertFalse(await accountrisk.paused(self.uid, self.local))

    async def test_replaying_expired_logs_and_late_retry_do_not_escalate(self):
        self.assertFalse(await accountrisk.pause_refresh(self.uid, self.local, ts=self.now - 600))
        self.assertFalse(await accountrisk.paused(self.uid, self.local))
        self.assertTrue(await accountrisk.pause_refresh(self.uid, self.local, retry_after=90000))
        self.now += 21600 + 301
        self.assertFalse(await accountrisk.paused(self.uid, self.local))
        self.assertTrue(await accountrisk.pause_refresh(self.uid, self.local))
        item = (await accountrisk.warnings(group_id=1))['items'][0]
        self.assertEqual(item['failures'], 1)

    async def test_history_pruning_keeps_only_current_review_until_resume(self):
        self.now -= 90 * 86400
        for _ in range(3):
            self.assertTrue(await accountrisk.pause_refresh(self.uid, self.local))
            self.now += 301
        self.now += 60 * 86400
        cutoff = self.now - 30 * 86400
        self.assertEqual(db.prune_older_than('account_risk_events', cutoff), 2)
        self.assertTrue(await accountrisk.paused(self.uid, self.local))
        item, = (await accountrisk.warnings(group_id=1))['items']
        self.assertTrue(item['needs_review'])
        self.assertTrue((await accountrisk.resume(item['id']))[0])
        self.assertEqual(db.prune_older_than('account_risk_events', cutoff), 1)
        self.assertFalse(await accountrisk.paused(self.uid, self.local))

    async def test_flat_local_account_uses_same_pause_as_local_routing(self):
        (self.local / 'workbuddy-a.json').write_text(
            json.dumps({'uid': self.uid, 'accessToken': 'at', 'refreshToken': 'rt'}), encoding='utf-8')
        self.assertTrue(await accountrisk.pause_refresh(self.uid, self.local))
        self.assertTrue(accountrisk.paused_cached(self.uid, self.local))
        self.assertFalse(accountrisk.paused_cached(self.uid, self.main))

    async def test_independent_remote_group_keeps_its_own_gateway(self):
        remote = self.groups[1]
        remote.update(base_url='http://remote.invalid:9764', api_key='test-only')
        target = {'base_url': remote['base_url'], 'api_key': remote['api_key']}
        risk = {'until': self.now + 300, 'last_failure_at': self.now, 'failures': 1}
        payload = {'uid': self.uid, 'refresh_risk': risk}
        with mock.patch.object(wb2api, 'set_refresh_risk', return_value=(True, '', 'ok', payload)) as pause, \
                mock.patch.object(wb2api, 'get_status', return_value={'connected': True, 'accounts': [payload]}) as status, \
                mock.patch.object(wb2api, 'clear_refresh_risk', return_value=(True, '', 'ok', {})) as clear, \
                mock.patch.object(wb2api, '_admin_account_call') as success:
            self.assertTrue(await accountrisk.pause_refresh(self.uid, self.other))
            self.assertTrue(await accountrisk.paused(self.uid, self.other))
            self.assertFalse(await accountrisk.paused(self.uid, self.local))
            item, = (await accountrisk.warnings(group_id=2))['items']
            await accountrisk.note_refresh_success(self.uid, self.other)
            self.assertTrue((await accountrisk.resume(item['id']))[0])
            pause.assert_awaited_once_with(self.uid, 300, **target)
            self.assertEqual(status.await_args_list, [mock.call(**target), mock.call(**target)])
            success.assert_awaited_once_with(self.uid, 'refresh-risk/success', **target)
            clear.assert_awaited_once_with(self.uid, **target)

    async def test_automatic_and_chat_refresh_obey_local_pause_and_reset_on_success(self):
        # 账号预警、续期进程内的单调时钟与磁盘上的 UTC 截止应一起前进。
        self.enterContext(mock.patch.object(time, 'time', side_effect=lambda: self.now))
        self.enterContext(mock.patch.object(renew, '_refresh_clock', side_effect=lambda: self.now))
        self.enterContext(mock.patch.dict(renew._backoff, {}, clear=True))
        client = mock.AsyncMock()
        client.__aenter__.return_value = client
        client.post.side_effect = [
            httpx.Response(429, headers={'Retry-After': '600'}),
            httpx.Response(200, json={'accessToken': 'renewed', 'expiresIn': 3600}),
        ]
        account = grouppool._load_group_accounts(self.local)[0]
        with mock.patch.object(tencent, '_account_http_client', return_value=client), \
                mock.patch.object(renew.taskpacing.AccountPacer, 'wait'), \
                mock.patch.object(renew, '_record'), mock.patch.dict(renew._last_fail_log, {}, clear=True):
            self.assertEqual((await renew.renew_once())['failed'], 1)
            self.assertTrue(accountrisk.paused_cached(self.uid, self.local))
            self.assertFalse(await grouppool._try_refresh_account_token(account))
            self.assertEqual((await renew.renew_once())['renewed'], 0)
            self.assertEqual(client.post.await_count, 1)
            self.now += 601
            self.assertTrue(await grouppool._try_refresh_account_token(account))
            self.assertEqual(client.post.await_count, 2)
        self.assertTrue(await accountrisk.pause_refresh(self.uid, self.local))
        item = (await accountrisk.warnings(group_id=1))['items'][0]
        self.assertEqual(item['failures'], 1)

"""延迟到达的任务日志和状态快照都不能改变之后的暂停或恢复。"""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from server import config, db, upstreamsvc
from server.services import accountrisk, wb2api


class RefreshRiskOrderTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(config, 'DB_PATH', self.root / 'manager.db'))
        self.enterContext(mock.patch.object(config, 'AUTH_DIR', self.root))
        self.enterContext(mock.patch.object(db, '_conn', None))
        self.addCleanup(db.connect().close)
        self.enterContext(mock.patch.object(accountrisk, '_warnings_cache', {}))
        self.now = int(time.time())
        self.uid = 'review-uid'
        self.account = {'uid': self.uid, 'realm': 'cn'}
        group = {'id': 9, 'auth_dir': str(self.root), 'name': 'test', 'api_key': '',
                 'base_url': 'http://127.0.0.1:1'}
        self.enterContext(mock.patch.object(accountrisk, '_group', return_value=group))
        self.enterContext(mock.patch.object(upstreamsvc, 'default_upstream', return_value=group))
        self.local = self.enterContext(mock.patch.object(upstreamsvc, 'uses_local_group_pool', return_value=False))
        self.enterContext(mock.patch.object(upstreamsvc, 'forward_api_key', return_value=''))
        self.enterContext(mock.patch.object(wb2api, 'list_auth_accounts', return_value=[self.account]))
        self.status = self.enterContext(mock.patch.object(
            wb2api, 'get_status', return_value={'connected': True, 'accounts': [self.account]}))
        self.pause = self.enterContext(mock.patch.object(
            wb2api, 'set_refresh_risk', return_value=(True, '', 'ok', self.paused())))
        accountrisk.initialize()
        db.set_setting('account_risk_enabled_at', self.now - 86400)

    def paused(self, **fields):
        return {**self.account, 'refresh_risk': {
            'until': self.now + 300, 'last_failure_at': self.now, 'failures': 1, **fields}}

    async def test_replaying_an_expired_log_warns_without_starting_a_new_pause(self):
        await accountrisk.handle_tasks([{'uid': self.uid, 'kind': 'keepalive',
                                         'ts': self.now - 301, 'message': 'http 429'}], self.root)
        self.pause.assert_not_awaited()
        self.assertFalse(accountrisk.paused_cached(self.uid, self.root))
        row, = db.query('SELECT * FROM account_risk_events')
        self.assertEqual(row['ts'], self.now - 301)

    async def test_replay_cannot_override_a_recorded_review_when_gateway_is_unavailable(self):
        accountrisk.observe_pause(self.root, self.paused(failures=3, needs_review=True))
        self.status.return_value = {'connected': False}
        self.assertTrue(await accountrisk.pause_refresh(self.uid, self.root, ts=self.now - 1))
        self.pause.assert_not_awaited()
        self.assertTrue(accountrisk.paused_cached(self.uid, self.root))

    async def test_late_pause_reply_cannot_shorten_a_concurrent_wait_from_the_same_second(self):
        async def delayed(*args, **kwargs):
            accountrisk.observe_pause(self.root, self.paused(until=self.now + 900))
            return True, '', 'ok', self.paused(until=self.now + 300)

        self.pause.side_effect = delayed
        self.assertTrue(await accountrisk.pause_refresh(self.uid, self.root))
        self.assertEqual(accountrisk.local_pauses(self.root)[self.uid]['until'], self.now + 900)

    async def test_local_group_wait_never_rounds_down_the_server_deadline(self):
        self.local.return_value = True
        with mock.patch.object(accountrisk.time, 'time', return_value=self.now + 0.9):
            self.assertTrue(await accountrisk.pause_refresh(self.uid, self.root, retry_after=900))
        with mock.patch.object(accountrisk.time, 'time', return_value=self.now + 900.5):
            self.assertTrue(accountrisk.paused_cached(self.uid, self.root))
        with mock.patch.object(accountrisk.time, 'time', return_value=self.now + 901):
            self.assertFalse(accountrisk.paused_cached(self.uid, self.root))

    async def test_log_predating_confirmed_refresh_does_not_pause_either_pool(self):
        self.account['refresh_succeeded_at'] = self.now
        for offset, local in enumerate((False, True), 1):
            self.local.return_value = local
            with self.subTest(local=local):
                self.assertFalse(await accountrisk.pause_refresh(self.uid, self.root, ts=self.now - offset))
                self.assertFalse(accountrisk.paused_cached(self.uid, self.root))
        self.pause.assert_not_awaited()
        # 即使同秒有成功记录，实时拒绝仍然须服从服务端的等待时间。
        self.local.return_value = False
        self.assertTrue(await accountrisk.pause_refresh(self.uid, self.root, retry_after=600))
        self.assertEqual(self.pause.await_args.args, (self.uid, 600))

    async def test_old_status_cannot_clear_a_new_pause_or_drop_it_during_an_outage(self):
        for offset, connected in enumerate((True, False)):
            with self.subTest(connected=connected):
                async def delayed(**kwargs):
                    accountrisk.observe_pause(self.root, self.paused(last_failure_at=self.now + offset))
                    return {'connected': connected, 'accounts': [self.account] if connected else []}

                self.status.side_effect = delayed
                self.assertTrue(await accountrisk.paused(self.uid, self.root))
                self.assertTrue(accountrisk.paused_cached(self.uid, self.root))
                db.execute('DELETE FROM account_risk_events')

    async def test_delayed_warning_status_cannot_rearm_a_manually_resolved_review(self):
        previous = self.paused(failures=3, needs_review=True)
        accountrisk.observe_pause(self.root, previous)
        ident = db.query_one('SELECT id FROM account_risk_events')['id']

        async def delayed(**kwargs):
            self.assertTrue((await accountrisk.resume(ident))[0])
            return {'connected': True, 'accounts': [previous]}

        self.status.side_effect = delayed
        with mock.patch.object(wb2api, 'clear_refresh_risk', return_value=(True, '', 'ok', {})):
            item, = (await accountrisk.warnings())['items']
        self.assertFalse(item['paused'])
        self.assertFalse(item['needs_review'])
        self.assertFalse(accountrisk.paused_cached(self.uid, self.root))
        self.assertTrue(previous['refresh_risk']['needs_review'])

    async def test_earlier_failure_cannot_replace_a_later_review(self):
        accountrisk.observe_pause(self.root, self.paused(failures=3, needs_review=True))
        old = self.paused(last_failure_at=self.now - 600, until=self.now - 300)
        accountrisk.observe_pause(self.root, old)
        self.assertTrue(accountrisk.paused_cached(self.uid, self.root))
        self.status.return_value = {'connected': True, 'accounts': [old]}
        self.assertTrue(await accountrisk.paused(self.uid, self.root))
        self.assertTrue(accountrisk.paused_cached(self.uid, self.root))

    async def test_a_newer_status_takes_precedence_over_a_concurrent_pause(self):
        async def delayed(**kwargs):
            accountrisk.observe_pause(self.root, self.paused(last_failure_at=self.now - 5))
            return {'connected': True, 'accounts': [self.paused(until=0, failures=0)]}

        self.status.side_effect = delayed
        self.assertFalse(await accountrisk.paused(self.uid, self.root))
        self.assertFalse(accountrisk.paused_cached(self.uid, self.root))

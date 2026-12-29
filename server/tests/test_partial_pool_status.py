"""#623 残缺的账号池快照不能解除保护，也不能作为整池余额缓存。"""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from server import config, db, upstreamsvc
from server.routers import balance
from server.services import accountrisk, credits, wb2api


class PartialPoolStatus(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(config, 'AUTH_DIR', self.root))
        self.enterContext(mock.patch.object(config, 'DB_PATH', self.root / 'test.db'))
        self.enterContext(mock.patch.object(db, '_conn', None))
        self.addCleanup(db.connect().close)
        self.enterContext(mock.patch.object(accountrisk, '_warnings_cache', {}))
        self.enterContext(mock.patch.object(balance, '_pool_cache', {}))
        self.group = {'id': 9, 'name': 'test', 'base_url': 'http://127.0.0.1:1', 'auth_dir': str(self.root)}
        self.enterContext(mock.patch.object(upstreamsvc, 'default_upstream', return_value=self.group))
        self.enterContext(mock.patch.object(upstreamsvc, 'resolve_for_key', return_value=self.group))
        self.enterContext(mock.patch.object(upstreamsvc, 'uses_local_group_pool', return_value=False))
        self.enterContext(mock.patch.object(upstreamsvc, 'forward_api_key', return_value=''))
        self.status = self.enterContext(mock.patch.object(wb2api, 'get_status'))
        self.one = {'uid': 'one', 'realm': 'cn', 'credits': 10}
        self.two = {'uid': 'two', 'realm': 'cn', 'credits': 100}
        self.enterContext(mock.patch.object(wb2api, 'list_auth_accounts', return_value=[self.one, self.two]))
        self.now = int(time.time())
        self.review = {'last_failure_at': self.now, 'until': self.now + 300, 'needs_review': True, 'failures': 3}

    async def test_legacy_partial_row_cannot_clear_review_but_complete_recovery_can(self):
        accountrisk.observe_pause(self.root, {**self.one, 'refresh_risk': self.review})
        self.status.return_value = wb2api._status_accounts({'total': 2, 'accounts': [{'UID': 'one', 'Realm': 'cn'}]})
        result = await accountrisk.batch_status(self.group)
        self.assertTrue(result['accounts'][0]['refresh_risk']['needs_review'])
        self.assertTrue(accountrisk.paused_cached('one', self.root))
        restored = {**self.one, 'refresh_risk': {'last_failure_at': self.now, 'until': 0, 'needs_review': False}}
        self.status.return_value = wb2api._status_accounts({'total': 2, 'accounts': [restored, self.two]})
        await accountrisk.batch_status(self.group)
        self.assertFalse(accountrisk.paused_cached('one', self.root))

    async def test_partial_update_accepts_new_pauses_and_never_weakens_a_review(self):
        accountrisk.observe_pause(self.root, {**self.one, 'refresh_risk': self.review})
        extra = {'last_failure_at': self.now + 1, 'until': self.now + 600, 'failures': 1}
        rows = [{**self.one, 'refresh_risk': extra}, {**self.two, 'refresh_risk': extra}]
        self.status.return_value = wb2api._status_accounts({'total': 3, 'accounts': rows})
        self.assertEqual(self.status.return_value.get('status_error'), 'incomplete')
        await accountrisk.batch_status(self.group)
        pauses = accountrisk.local_pauses(self.root)
        self.assertTrue(pauses['one']['needs_review'])
        self.assertEqual(pauses['one']['until'], self.now + 600)
        self.assertEqual(pauses['two']['until'], self.now + 600)

    async def test_partial_warnings_preserve_missing_review_and_show_known_pause(self):
        accountrisk.observe_pause(self.root, {**self.one, 'refresh_risk': self.review})
        listed = {**self.two, 'refresh_risk': self.review}
        self.status.return_value = wb2api._status_accounts({'total': 2, 'accounts': [listed]})
        result = await accountrisk.warnings(active_only=True)
        self.assertEqual(result['failed_groups'], ['test'])
        items = {a['uid']: a for a in result['items']}
        self.assertTrue(items['one']['needs_review'])
        self.assertIsNone(items['one']['paused'])
        self.assertTrue(items['two']['paused'])

    async def test_duplicate_in_partial_batch_cannot_undo_a_new_review(self):
        rows = [{**self.one, 'refresh_risk': self.review}, self.one]
        self.status.return_value = wb2api._status_accounts({'total': 2, 'accounts': rows})
        self.assertEqual(self.status.return_value.get('status_error'), 'incomplete')
        await accountrisk.batch_status(self.group)
        self.assertTrue(accountrisk.paused_cached('one', self.root))

    async def test_partial_sum_is_neither_returned_nor_cached(self):
        self.status.side_effect = [wb2api._status_accounts({'total': 2, 'accounts': [self.one]}),
                                   wb2api._status_accounts({'total': 2, 'accounts': [self.one, self.two]})]
        snapshots = {'accounts': [{'uid': 'one', 'credits': 40}, {'uid': 'two', 'credits': 50},
                                  {'uid': 'other', 'credits': 900}]}
        with mock.patch.object(credits, 'snapshot_entries', return_value=snapshots):
            self.assertEqual(await balance._pool_credits({}, 'cn'), 90)
            self.assertEqual(await balance._pool_credits({}, 'cn'), 110)
            self.assertEqual(await balance._pool_credits({}, 'cn'), 110)
        self.assertEqual(self.status.await_count, 2)

    async def test_partial_remote_only_group_has_no_known_total(self):
        self.group['auth_dir'] = ''
        self.status.return_value = wb2api._status_accounts({'total': 2, 'accounts': [self.one]})
        with mock.patch.object(credits, 'snapshot_entries') as snapshots:
            self.assertIsNone(await balance._pool_credits({}, 'cn'))
            snapshots.assert_not_called()

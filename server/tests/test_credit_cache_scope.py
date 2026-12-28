"""同一 UID 可以在不同分组使用不同账单，余额及到期包必须匹配来源。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server import db
from server.routers import accounts, balance
from server.services import accountrisk, credits, grouppool, realm, tencent, wb2api


class CreditCacheScopeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.groups = {}
        for gid, enterprise in ((1, ''), (2, 'orgA')):
            path = root / str(gid)
            path.mkdir()
            doc = {'account': {'uid': 'same', 'enterpriseId': enterprise},
                   'auth': {'accessToken': 'test-placeholder', 'expiresAt': 4102444800,
                            'domain': 'www.codebuddy.cn', 'realm': 'cn'}}
            (path / 'workbuddy-account.json').write_text(json.dumps(doc), encoding='utf8')
            self.groups[gid] = {'id': gid, 'auth_dir': str(path), 'base_url': 'https://example.invalid'}
        self.values = {'': 123, 'orgA': 456}
        self.settings = {}
        self.logs = []
        self.enterContext(mock.patch.object(db, 'get_setting', side_effect=self.settings.get))
        self.enterContext(mock.patch.object(db, 'set_setting', side_effect=self.settings.__setitem__))
        self.enterContext(mock.patch.object(db, 'add_task_logs', side_effect=self.logs.extend))
        self.enterContext(mock.patch.object(accounts, '_group', side_effect=self.groups.get))
        self.enterContext(mock.patch.object(credits, '_cache', {}))
        self.enterContext(mock.patch.object(credits, '_pending_checks', {}))
        self.enterContext(mock.patch.object(balance, '_pool_cache', {}))
        self.enterContext(mock.patch.object(realm, 'global_enabled', return_value=True))
        self.fetch = self.enterContext(mock.patch.object(tencent, 'fetch_credits', side_effect=self.lookup))

    async def lookup(self, auth):
        value = self.values[auth.get('enterprise_id', '')]
        return True, value, 'ok', [{'at': 4102444800, 'amount': value}]

    async def read(self, group, force=False):
        result = await accounts.refresh_all_credits(
            upstream_id=group, force=force, user={'role': 'admin'})
        row = result['meta']['same']
        self.assertEqual(row['expiries'][0]['amount'], result['credits']['same'])
        self.assertEqual(row['cached'], row['cache_age'] is not None)
        return result['credits']['same'], row['cached']

    async def test_switch_groups_and_refresh_without_cross_charging(self):
        self.assertEqual(await self.read(1), (123, False))
        self.assertEqual(await self.read(2), (456, False))
        self.assertEqual(await self.read(2, True), (456, False))
        self.assertEqual(await self.read(1), (123, True))
        self.assertEqual(self.fetch.await_count, 3)
        self.assertEqual(self.logs, [])
        self.values['orgA'] = 460
        self.assertEqual(await self.read(2, True), (460, False))
        self.assertEqual([log['credits'] for log in self.logs], [4])
        for state in (credits._cache, self.settings):
            self.assertNotIn('test-placeholder', repr(state))
            self.assertNotIn('orgA', repr(state))
        credits.invalidate('same')
        self.assertEqual(await self.read(1), (123, False))
        self.assertEqual(await self.read(2), (460, False))
        self.assertEqual([log['credits'] for log in self.logs], [4])
        credits.forget('same')
        self.assertNotIn('same', credits._cache)
        self.assertEqual(credits.snapshot_entries()['accounts'], [])

    async def test_each_source_field_is_significant(self):
        base = {'uid': 'same', '_risk_auth_dir': self.groups[1]['auth_dir'],
                'realm': 'cn', 'domain': 'www.codebuddy.cn', 'access_token': 'test-placeholder'}
        for new in ({'_risk_auth_dir': self.groups[2]['auth_dir']},
                    {'realm': 'global'}, {'domain': 'other.example'}, {'enterprise_id': 'orgA'}):
            with self.subTest(new=new):
                credits.invalidate()
                await credits.get_credits(base, record=False)
                changed = dict(base, **new)
                self.assertFalse((await credits.get_credits(changed, record=False))[3])
                self.assertTrue((await credits.get_credits(changed, record=False))[3])
                self.assertTrue((await credits.get_credits(base, record=False))[3])

    async def test_cache_ages_are_per_scope_and_expired_entries_are_not_reused(self):
        a = {'uid': 'same', 'realm': 'cn'}
        b = dict(a, enterprise_id='orgA')
        with mock.patch.object(credits, 'time') as timer:
            timer.time.return_value = 100
            await credits.get_credits(a, record=False)
            timer.time.return_value = 120
            await credits.get_credits(b, record=False)
            timer.time.return_value = 150
            self.assertEqual((await credits.get_credits(a, record=False))[3:5], (True, 50))
            self.assertEqual((await credits.get_credits(b, record=False))[3:5], (True, 30))
            timer.time.return_value = 161
            self.assertEqual((await credits.get_credits(a, record=False))[3:5], (False, None))
            self.assertEqual((await credits.get_credits(b, record=False))[3:5], (True, 41))
            self.assertEqual(self.fetch.await_count, 3)
        credits.invalidate()
        self.assertFalse(credits._cache)

    async def test_runtime_realm_override_does_not_merge_bills(self):
        a = {'uid': 'same', 'realm': 'global'}
        await credits.get_credits(a, record=False)
        with mock.patch.object(realm, 'global_enabled', return_value=False):
            self.assertFalse((await credits.get_credits(a, record=False))[3])
            self.assertFalse((await credits.get_credits(dict(a, realm='cn'), record=False))[3])

    async def test_scoped_snapshots_do_not_leak_to_another_group(self):
        await self.read(2)
        with mock.patch.object(accountrisk, 'local_pauses', return_value={}):
            a, b = (grouppool.group_pool_status(g)['accounts'][0] for g in self.groups.values())
        self.assertIsNone(a['credits'])
        self.assertEqual(b['credits'], 456)
        for gid, group in self.groups.items():
            path = Path(group['auth_dir'])
            rows = wb2api.list_auth_accounts(path)
            snap = credits.snapshot_entries(accounts=rows, auth_dir=path)
            self.assertEqual(snap['count'], int(gid == 2))
        self.assertEqual(credits.snapshot_entries()['count'], 1)
        self.settings[credits._SNAP_KEY] = {'same': 90}
        self.assertEqual(credits.snapshot_entries(accounts=rows, auth_dir=path)['accounts'][0]['credits'], 90)

    async def test_key_balance_offline_and_empty_pool_do_not_borrow_a_different_bill(self):
        await self.read(2)
        for status in ({'connected': False},
                       {'connected': True, 'accounts': [{'uid': 'same', 'credits': 0}]}):
            for group_id, expected in ((1, 0), (2, 456)):
                for is_default in (False, True):
                    group = dict(self.groups[group_id], is_default=is_default)
                    balance._pool_cache.clear()
                    with self.subTest(group=group_id, status=status, is_default=is_default), \
                            mock.patch.object(balance.upstreamsvc, 'resolve_for_key', return_value=group), \
                            mock.patch.object(balance.upstreamsvc, 'uses_local_group_pool', return_value=False), \
                            mock.patch.object(balance.upstreamsvc, 'forward_api_key', return_value=''), \
                            mock.patch.object(wb2api, 'get_status', return_value=status):
                        self.assertEqual(await balance._pool_credits({}, 'cn'), expected)

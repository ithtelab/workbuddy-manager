"""#627、#628、#630 使用临时账号目录与 MockTransport 验证展示和严格核验的边界。"""
from __future__ import annotations

import json
import os
import unittest
from unittest import mock

import httpx

from server import db
from server.routers import accounts
from server.services import accountcache, credits, tencent
from server.tests import test_automatic_credits as fixtures


def _cycle(size, used, frozen):
    return {'CapacityUnit': 'credits', 'CycleTotalCapacity': size, 'CycleUsedCapacity': used,
            'CycleRemainCapacity': size - used, 'CycleFrozenCapacity': frozen}


def _summary():
    return {
        'Packages': [dict(_cycle(25, 3, 2), PackageCode='fixture', CycleEndTime='2099-12-31 23:59:59')],
        'CreditGroups': [dict(_cycle(20, 3, 2), Kind='benefit'), dict(_cycle(5, 0, 0), Kind='model_exclusive')],
        'TotalCredits': 20,
    }


def _ok(data, **headers):
    return httpx.Response(200, json={'code': 0, 'data': data}, headers=headers)


class CreditBreakdownTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.f = fixtures.AutomaticCreditsTest()
        self.f.addCleanup = self.addCleanup
        self.f.setUp()
        self.enterContext(mock.patch.object(accountcache, '_cache', {}))
        self.file, self.raw = self.f.write('owner')
        self.row = {'uid': 'owner', 'credits': 20}
        self.f.pool['accounts'] = [self.row]
        self.f.responses['owner'] = _ok(_summary())
        self.fields = {'general': 15, 'model_exclusive': 5, 'benefit': 15, 'frozen': 2}

    async def listing(self):
        return (await accounts.list_accounts(None))['accounts'][0]

    def assert_unconfirmed(self, row):
        self.assertNotIn('credit_checked_at', row)
        self.assertNotIn('credit_breakdown', row)

    async def test_one_bill_shared_with_list_and_single_without_renewing_ttl(self):
        self.assert_unconfirmed(await self.listing())
        first = await self.f.read()
        meta = first['meta']['owner']
        checked = self.f.now
        self.assertEqual(first['credits']['owner'], 20)
        self.assertEqual(meta['credit_breakdown'], self.fields)
        self.assertEqual(meta['credit_checked_at'], checked)
        self.assertEqual(meta['expiries'][0]['amount'], 20)
        meta['credit_breakdown']['general'] = 999
        self.f.now += 35
        for row in (await self.listing(), await accounts.account_credits(self.file.name, False, None),
                    (await self.f.read())['meta']['owner']):
            self.assertEqual(row['credit_checked_at'], checked)
            self.assertEqual(row['credit_breakdown'], self.fields)
        self.assertEqual(self.f.sent, {'owner': 1})
        self.assertNotIn('model_exclusive', json.dumps(db.get_setting(credits._SNAP_KEY)))
        self.f.now += 26
        self.assert_unconfirmed(await self.listing())
        again = await self.f.read()
        self.assertEqual(again['meta']['owner']['credit_checked_at'], self.f.now)
        self.assertEqual(self.f.sent, {'owner': 2})

    async def test_checkin_queries_once_and_replaces_the_entire_bill(self):
        await self.f.read()
        self.f.now += 5
        bill = _summary()
        bill.pop('CreditGroups')
        self.f.responses['owner'] = _ok(bill)
        with mock.patch.object(tencent, 'checkin', return_value=(0, 'ok')):
            result = await accounts.account_checkin(self.file.name, None)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['credit_breakdown'], {'general': 20, 'frozen': 2})
        self.assertEqual(result['credit_checked_at'], self.f.now)
        self.assertEqual(self.f.sent, {'owner': 2})

    async def test_unsupported_groups_keep_total_and_expiries_but_never_previous_groups(self):
        first = await self.f.read()
        for key, value in [('Kind', 'unrecognized'), ('CycleUsedCapacity', 17)]:
            bad = _summary()
            bad['CreditGroups'][0][key] = value
            self.f.responses['owner'] = _ok(bad)
            self.f.now += 1
            result = await self.f.read(True)
            meta = result['meta']['owner']
            self.assertEqual(result['credits']['owner'], 20)
            self.assertEqual(meta['expiries'], first['meta']['owner']['expiries'])
            self.assertNotIn('credit_breakdown', meta)
            self.assertEqual(meta['credit_checked_at'], self.f.now)
            self.assertNotIn('credit_breakdown', await self.listing())
        self.f.responses['owner'] = httpx.Response(503, text='private-marker')
        result = await self.f.read(True)
        self.assertIsNone(result['credits']['owner'])
        self.assert_unconfirmed(result['meta']['owner'])
        self.assert_unconfirmed(await self.listing())
        self.assertNotIn('private-marker', json.dumps(result))
        self.assertEqual(self.f.sent, {'owner': 4})

    async def test_same_amount_and_file_metadata_cannot_bridge_a_relogin(self):
        await self.f.read()
        self.row['credits'] = 19
        self.assert_unconfirmed(await self.listing())
        self.row['credits'] = 20
        accountcache.clear()
        before = await self.listing()
        self.assertEqual(before['credit_breakdown'], self.fields)
        stamp = self.file.stat()
        self.f.write('owner', stamp='b')
        os.utime(self.file, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        after = await self.listing()
        self.assertEqual(after['account_revision'], before['account_revision'])
        self.assert_unconfirmed(after)
        self.assertEqual(self.f.sent, {'owner': 1})
        self.assertFalse((await self.f.read())['meta']['owner']['cached'])

    async def test_only_temporary_cooling_allows_read_only_refresh(self):
        active = '手动冷却（到期 2099-01-01T00:00:00+00:00）：测试'
        for index, reason in enumerate(['运维停用', '额度排队', active.replace('2099', '2020'),
                                        active.replace('2099', 'NaN'), '备注' + active]):
            uid = f'manual-{index}'
            self.f.write(uid)
            self.f.pool['accounts'].append({'uid': uid, 'manual_disabled': True, 'manual_reason': reason})
        for uid, block in [('revoked', {'disabled': True, 'disabled_reason': '401 token revoked'}),
                           ('paused', {'refresh_risk': {'needs_review': True}}),
                           ('expired', {}), ('renamed', {})]:
            self.f.write(uid, expired=uid == 'expired', disabled=uid == 'renamed')
            self.f.pool['accounts'].append(dict(block, uid=uid, manual_disabled=True, manual_reason=active))
        self.f.write('cooling')
        self.f.pool['accounts'].append({'uid': 'cooling', 'cooling': True, 'cool_reason': '6004'})
        self.row.update(manual_disabled=True, manual_reason=active, cooling=False)
        result = await self.f.read()
        self.assertEqual(self.f.sent, {'owner': 1, 'cooling': 1})
        self.assertEqual(result['meta']['owner']['credit_breakdown'], self.fields)
        rows = (await accounts.list_accounts(None))['accounts']
        owner = next(a for a in rows if a['uid'] == 'owner')
        self.assertTrue(owner['manual_disabled'])
        self.assertEqual(owner['credit_breakdown'], self.fields)
        self.assertEqual(self.f.sent, {'owner': 1, 'cooling': 1})

    async def test_strict_result_uses_general_without_extending_display_or_ledger(self):
        initial = await self.f.read()
        baseline = db.get_setting(credits._SNAP_KEY)
        state = {'reason': 'stale', 'valid_until': 1}
        auth = dict(accounts._auth_dict(self.raw, self.f.folder), _credit_file=self.file.name,
                    _strict_credits=True, _credit_verification=state)
        self.f.now += 30
        result = await credits.get_credits(auth)
        self.assertEqual(result[:2], (True, 15))
        self.assertNotIn('reason', state)
        self.assertGreater(state['valid_until'], self.f.now)
        self.assertEqual(result[3:], (False, None, []))
        self.assertEqual(db.get_setting(credits._SNAP_KEY), baseline)
        meta = (await self.f.read())['meta']['owner']
        self.assertTrue(meta['cached'])
        self.assertEqual(meta['credit_checked_at'], initial['meta']['owner']['credit_checked_at'])
        self.assertEqual(meta['credit_breakdown'], self.fields)
        self.assertEqual(self.f.sent, {'owner': 2})
        self.f.write('owner', stamp='b')
        auth['access_token'] = 'old-session'
        self.assertFalse((await credits.get_credits(auth))[0])
        self.assertEqual(state, {'reason': 'stale'})

    async def test_previous_snapshot_does_not_bypass_a_new_pause(self):
        await self.f.read()
        for reason in ({'manual_disabled': True}, {'disabled': True}, {'refresh_risk': {'paused': True}},
                       {'refresh_risk': {'until': self.f.now + 90}}):
            self.f.pool['accounts'] = [dict(self.row, **reason)]
            accountcache.clear()
            current = await self.f.read()
            self.assert_unconfirmed(current['meta']['owner'])
            if 'refresh_risk' in reason:
                self.assertIsNone(current['credits']['owner'])
            else:
                self.assertTrue(current['meta']['owner']['cached'])
            self.assert_unconfirmed(await self.listing())
        self.assertEqual(self.f.sent, {'owner': 1})

    async def test_strict_and_spend_failure_reasons_are_sanitized(self):
        state = {}
        for mode in ('_strict_credits', '_spend_check'):
            auth = dict(accounts._auth_dict(self.raw, self.f.folder), _credit_verification=state, **{mode: True})
            for response, reason in [
                (_ok(dict(_summary(), uid='private-marker')), 'identity'),
                (_ok(dict(_summary(), HasMore=True)), 'incomplete'),
                (_ok(dict(_summary(), TotalCredits=999)), 'amount'),
                (_ok(_summary(), Age='30'), 'stale'),
                (httpx.Response(503, text='private-marker'), 'unavailable'),
                (httpx.Response(504, text='private-marker'), 'timeout'),
            ]:
                self.f.responses['owner'] = response
                state.update(valid_until=123, reason='unknown')
                result = await tencent.fetch_credits(auth)
                self.assertFalse(result[0], result)
                self.assertEqual(state, {'reason': reason})
                self.assertNotIn('private-marker', str(result))
            with mock.patch.object(tencent, '_account_http_client', side_effect=httpx.ReadTimeout('private-marker')):
                self.assertFalse((await tencent.fetch_credits(auth))[0])
                self.assertEqual(state, {'reason': 'timeout'})

    async def test_enterprise_strict_checks_use_current_matching_organization(self):
        state = {}
        bill = {'uid': 'owner', 'enterpriseId': 'team', 'credit': 45, 'limitNum': 200,
                'cycleEndTime': '2099-01-01 12:00:00'}
        for mode in ('_strict_credits', '_spend_check'):
            auth = dict(accounts._auth_dict(self.raw, self.f.folder), _credit_verification=state,
                        enterprise_id='team', **{mode: True})
            self.f.responses['owner'] = _ok(bill)
            result = await tencent.fetch_credits(auth)
            self.assertEqual(result[:2], (True, 155))
            self.assertGreater(state['valid_until'], self.f.now)
            for override in ({'uid': 'other'}, {'enterpriseId': 'other'}, {'cycleEndTime': '2020-01-01 12:00:00'}):
                self.f.responses['owner'] = _ok({**bill, **override})
                self.assertFalse((await tencent.fetch_credits(auth))[0])
                self.assertNotIn('valid_until', state)

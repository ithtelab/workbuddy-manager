"""#627 使用临时账号、内存设置和模拟 HTTP 账单验证队列，不访问真实服务。"""
from __future__ import annotations

from decimal import Decimal
import json
import os
from pathlib import Path
import time
import unittest
from unittest import mock

import httpx

from server.services import creditqueue as queue, credits, resourcesummary, tencent, wb2api
from server.tests import test_credit_queue as fixtures


def _bill(amount: str) -> dict:
    cycle = {
        'CapacityUnit': 'credits', 'CycleTotalCapacity': '3000',
        'CycleUsedCapacity': str(Decimal(3000) - Decimal(amount)),
        'CycleRemainCapacity': amount, 'CycleFrozenCapacity': '0', 'TotalCount': 23,
    }
    return {
        'Packages': [dict(cycle, PackageCode='sample')], 'TotalCredits': amount,
        'SubscriptionPackageCode': '', 'SubscriptionPackageName': '体验版',
        'IsPaidUser': False, 'IsProtectedPriceUser': False, 'ProTrialStatus': 1,
        'CreditGroups': [dict(cycle, Kind='benefit', Name='活动积分')],
    }


class QueueVerificationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # 复用队列测试的临时目录、模拟 /status 和写入回显，清理由本用例接管。
        self.real_query = credits.get_credits
        self.q = fixtures.CreditQueueTest()
        self.q.addCleanup = self.addCleanup
        self.q.setUp()
        self.addAsyncCleanup(self.q.asyncTearDown)
        self.q.save(slots=2, threshold=400, interval_minutes=120)

    def bills(self, responses):
        self.q.patch(credits, 'get_credits', self.real_query)
        for name in ('_pending_checks', '_cache', '_waits', '_restrictions'):
            self.q.patch(credits, name, {})
        for uid in responses:
            self.q.account(uid, None)
        self.requests = []

        def client(auth):
            def respond(request):
                self.requests.append((auth['uid'], request.url.path, auth.get('_strict_credits')))
                data = responses[auth['uid']]
                if callable(data):
                    data = data()
                if isinstance(data, httpx.Response):
                    return data
                return httpx.Response(200, json={'code': 0, 'data': data})
            return httpx.AsyncClient(transport=httpx.MockTransport(respond))

        self.q.patch(tencent, '_account_http_client', client)

    async def test_six_live_summaries_keep_highest_two_without_needing_expiry_details(self):
        amounts = ('2143.9800007', '2070.81000211', '950.78000049',
                   '639.87000093', '408.87000005', '748.9500004')
        self.bills({str(i): _bill(amount) for i, amount in enumerate(amounts)})
        result = await self.q.run_once()
        self.assertEqual(self.requests, [(str(i), resourcesummary.SUMMARY_PATH, True) for i in range(6)])
        self.assertEqual(result['last_round']['unknown'], 0)
        self.assertEqual(result['last_round']['active'], 2)
        self.assertEqual([w[:2] for w in self.q.writes], [(uid, True) for uid in '4352'])
        self.requests.clear()
        self.q.writes.clear()
        await self.q.run_once()
        self.assertEqual([uid for uid, *_ in self.requests], ['0', '1'])
        self.assertFalse(self.q.writes)

    async def test_frozen_and_exclusive_balances_do_not_qualify_for_general_threshold(self):
        bill = _bill('1300')
        bill['Packages'][0]['CycleFrozenCapacity'] = '100'
        bill['TotalCredits'] = '1200'
        bill['CreditGroups'] = [
            {'Kind': 'benefit', 'CapacityUnit': 'credits', 'CycleTotalCapacity': 2100,
             'CycleUsedCapacity': 1700, 'CycleRemainCapacity': 400, 'CycleFrozenCapacity': 100},
            {'Kind': 'model_exclusive', 'CapacityUnit': 'credits', 'CycleTotalCapacity': 900,
             'CycleUsedCapacity': 0, 'CycleRemainCapacity': 900, 'CycleFrozenCapacity': 0},
        ]
        self.bills({'a': bill, 'b': _bill('400')})
        result = await self.q.run_once()
        self.assertEqual(result['last_round']['unknown'], 0)
        self.assertEqual([w[:2] for w in self.q.writes], [('a', True)])
        state = self.q.data[queue._state_key(self.q.default)]
        self.assertEqual(state['managed']['a']['credits_at_disable'], 300)

    async def test_bad_summaries_leave_accounts_untouched_even_with_previous_snapshot(self):
        bill = _bill('5')
        bill['CreditGroups'] = _bill('500')['CreditGroups']
        self.bills({
            'a': bill, 'b': _bill('700'), 'c': dict(_bill('0'), UserId='other'),
            'd': httpx.Response(200, json={'code': 0, 'data': _bill('0')}, headers={'Age': '12'}),
            'e': httpx.Response(504), 'f': httpx.Response(503),
        })
        self.q.snapshots.append({'uid': 'a', 'credits': 0})
        result = await self.q.run_once()
        self.assertEqual(result['last_round']['unknown_reasons'], {
            'group_mismatch': 1, 'identity': 1, 'stale': 1, 'timeout': 1, 'unavailable': 1,
        })
        self.assertEqual(result['last_round']['active'], 6)
        self.assertFalse(self.q.writes)

    async def test_legacy_accounts_verify_cycle_and_ownership_before_display_clamping(self):
        self.q.save(slots=50, threshold=400)
        legacy = {'CapacityUnit': 'credits', 'CycleCapacitySize': 200,
                  'CycleCapacityUsed': 45, 'CycleCapacityRemain': 155}
        group = [{'Kind': 'model_exclusive', 'CycleRemainCapacity': 155}]
        self.bills({
            'good': {'Accounts': [{'CapacityRemain': 500}, {'CapacityUnit': 'point'}]},
            'no-used': {'Accounts': [{'CycleCapacitySize': 800, 'CycleCapacityRemain': 700}]},
            'low': {'Accounts': [dict(legacy, CycleEndTime=int(time.time()) + 3600)]},
            'past': {'Accounts': [dict(legacy, CycleEndTime='2020-01-01 12:00:00')]},
            'resource': {'Accounts': [dict(legacy, DeductionEndTime='2020-01-01 12:00:00')]},
            'expired': {'Accounts': [dict(legacy, ExpiredTime=1600000000)]},
            'frozen': {'Accounts': [dict(legacy, CycleFrozenCapacity=150)]},
            'frozen-total': {'Accounts': [legacy], 'FrozenCredits': 150},
            'used': {'Accounts': [dict(legacy, CycleCapacityUsed=220)]},
            'over': {'Accounts': [dict(legacy, CycleCapacityRemain=250)]},
            'mismatch': {'Accounts': [dict(legacy, CycleCapacityRemain=149)]},
            'total': {'Accounts': [legacy], 'TotalCredits': 20},
            'groups': {'Accounts': [legacy], 'CreditGroups': group},
            'kind': {'Accounts': [dict(legacy, Kind='model_exclusive')]},
            'outer': httpx.Response(200, json={'code': 0, 'CreditGroups': group, 'data': {'Accounts': [legacy]}}),
            'duplicate': {'Accounts': [dict(legacy, PackageCode='same')] * 2},
        })
        last = (await self.q.run_once())['last_round']
        self.assertEqual(last['unknown_reasons'], {
            'incomplete': 3, 'amount': 6, 'group_mismatch': 3, 'schema': 1,
        })
        self.assertEqual([w[:2] for w in self.q.writes], [('low', True)])

    async def test_legacy_precise_and_same_cycle_aliases_cannot_disagree_at_threshold(self):
        self.q.save(slots=50, threshold=400)
        row = {'CycleCapacitySize': 500, 'CycleCapacityUsed': 100, 'CycleCapacityRemain': 400}
        self.bills({
            'equal': {'Accounts': [dict(row, CycleCapacityRemainPrecise='400.00000000')]},
            'base': {'Accounts': [{'CapacityRemain': 400, 'CapacityRemainPrecise': 399.99999999}]},
            'cycle': {'Accounts': [dict(row, CycleCapacityUsedPrecise=100.00000001,
                                        CycleCapacityRemainPrecise=399.99999999)]},
            'alias': {'Accounts': [dict(row, CycleRemainCapacity=0)]},
            'period': {'Accounts': [dict(row, SlicePeriodUsageDetails=[{'CycleTotalCapacity': 550}])]},
        })
        last = (await self.q.run_once())['last_round']
        self.assertEqual(last['unknown_reasons'], {'amount': 4})
        self.assertFalse(self.q.writes)

    async def test_balance_expiring_during_other_queries_cannot_displace_a_healthy_account(self):
        self.q.save(slots=1, threshold=400)
        now = int(time.time())
        top = _bill('900')
        top['Packages'][0]['CycleEndTime'] = now + 5

        def later():
            nonlocal now
            now += 10
            return _bill('700')

        self.bills({'a': top, 'b': later})
        with mock.patch.object(time, 'time', side_effect=lambda: now):
            last = (await self.q.run_once())['last_round']
        self.assertEqual([uid for uid, *_ in self.requests], ['a', 'b'])
        self.assertEqual(last['unknown_reasons'], {'stale': 1})
        self.assertEqual(last['reason'], 'changed')
        self.assertFalse(self.q.writes)

    async def test_legacy_candidate_expiring_while_checking_status_cannot_return_to_pool(self):
        self.q.save(slots=1, threshold=400)
        bills = {'a': _bill('1'), 'b': _bill('700')}
        self.bills(bills)
        await self.q.run_once()
        self.assertEqual([w[:2] for w in self.q.writes], [('a', True)])
        self.q.writes.clear()
        self.requests.clear()
        now = int(time.time())
        bills.update(a={'Accounts': [{'CapacityRemain': 900, 'CycleEndTime': now + 60,
                                       'DeductionEndTime': (now + 5) * 1000}]}, b=_bill('1'))

        def status(**kwargs):
            nonlocal now
            if self.requests:
                now += 5
            return self.q.get_status(**kwargs)

        wb2api.get_status.side_effect = status
        with mock.patch.object(time, 'time', side_effect=lambda: now):
            result = await self.q.run_once()
        self.assertEqual([uid for uid, *_ in self.requests], ['b', 'a'])
        self.assertEqual(result['last_round']['unknown_reasons'], {'stale': 1})
        self.assertEqual(result['managed'], 1)
        self.assertFalse(self.q.writes)

    async def test_backup_relogin_while_persisting_intent_does_not_disable_the_other_account(self):
        self.q.save(slots=1, threshold=400)
        self.bills({'a': _bill('900'), 'b': _bill('700')})
        save = queue.db.set_setting
        rotated = []

        def replace_backup(key, value):
            save(key, value)
            if key == queue._state_key(self.q.default) and value['managed'].get('b', {}).get('pending'):
                rotated.append('a')
                self.rotate('a')

        self.q.patch(queue.db, 'set_setting', replace_backup)
        result = await self.q.run_once()
        self.assertEqual(rotated, ['a'])
        self.assertEqual(result['last_round']['reason'], 'changed')
        self.assertEqual((result['managed'], result['pending']), (0, 0))
        self.assertFalse(self.q.writes)

    async def test_enterprise_cycle_expiring_during_intent_save_leaves_no_pending_write(self):
        now = int(time.time())
        end = time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(now + 5 + 8 * 3600))
        self.bills({'a': {'limitNum': 200, 'credit': 199, 'cycleEndTime': end}, 'b': _bill('700')})
        self.q.set_enterprise('a', 'team')
        save = queue.db.set_setting

        def delayed(key, value):
            nonlocal now
            save(key, value)
            if key == queue._state_key(self.q.default) and value['managed'].get('a', {}).get('pending'):
                now += 5

        self.q.patch(queue.db, 'set_setting', delayed)
        with mock.patch.object(time, 'time', side_effect=lambda: now):
            result = await self.q.run_once()
        self.assertEqual(result['last_round']['unknown_reasons'], {'stale': 1})
        self.assertEqual((result['managed'], result['pending']), (0, 0))
        self.assertFalse(self.q.writes)

    async def test_failures_are_counted_without_accepting_cache_or_leaking_messages(self):
        reasons = ['schema', 'identity', 'incomplete', 'amount', 'unavailable', 'stale',
                   'private-account', {'private-account': 'secret'}]
        for index in range(len(reasons)):
            self.q.account(str(index), 'bad')
        self.q.account('cached', 0)
        self.q.account('timeout', TimeoutError('private-account'))
        self.q.account('invalid', float('nan'))
        self.q.account('healthy', 1000)

        def query(auth, **kwargs):
            uid = auth['uid']
            if uid.isdigit():
                auth['_credit_verification']['reason'] = reasons[int(uid)]
            if uid == 'cached':
                return True, 0, 'private-account', True, 10, []
            return self.q.credits(auth, **kwargs)

        credits.get_credits.side_effect = query
        result = await self.q.run_once()
        expected = {'schema': 1, 'identity': 1, 'incomplete': 1, 'amount': 2, 'unavailable': 1,
                    'stale': 2, 'unverified': 2, 'timeout': 1}
        self.assertEqual(result['last_round']['unknown'], sum(expected.values()))
        self.assertEqual(result['last_round']['unknown_reasons'], expected)
        self.assertFalse(self.q.writes)
        state = self.q.data[queue._state_key(self.q.default)]
        self.assertEqual(state['last_round']['unknown_reasons'], expected)
        for sensitive in ('private-account', 'never log this', 'fake-token', 'workbuddy-'):
            self.assertNotIn(sensitive, json.dumps([state, result]))
        for damaged in (None, {'private-account': 11}, {'stale': True}, {'timeout': 10}):
            if damaged is None:
                state['last_round'].pop('unknown_reasons')
            else:
                state['last_round']['unknown_reasons'] = damaged
            last = queue.status()['groups'][0]['last_round']
            self.assertNotIn('unknown_reasons', last)
            self.assertEqual(last['unknown'], 11)

    def rotate(self, uid):
        path = Path(self.q.default['auth_dir']) / f'workbuddy-{uid}.json'
        original = path.stat()
        data = json.loads(path.read_text(encoding='utf-8'))
        token = data['auth']['accessToken']
        data['auth']['accessToken'] = 'next-token' if token == 'fake-token' else 'fake-token'
        path.write_text(json.dumps(data), encoding='utf-8')
        os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))

    async def test_inflight_relogin_and_local_billing_hold_are_not_zero_balances(self):
        def changed():
            self.rotate('a')
            return _bill('0')

        self.bills({'a': changed, 'b': _bill('0'), 'c': _bill('500')})
        self.q.patch(credits, '_credit_hold', lambda auth, _: 'private hold' if auth['uid'] == 'b' else '')
        result = await self.q.run_once()
        self.assertEqual([uid for uid, *_ in self.requests], ['a', 'c'])
        self.assertEqual(result['last_round']['unknown_reasons'], {'stale': 1, 'unavailable': 1})
        self.assertNotIn('private hold', json.dumps(self.q.data))
        self.assertFalse(self.q.writes)

    async def test_same_uid_relogin_between_listing_and_write_invalidates_target_or_backup(self):
        self.q.account('a', 0)
        self.q.account('b', 500)
        for changed in ('a', 'b'):
            self.q.queries.clear()

            def status(**kwargs):
                if self.q.queries:
                    self.rotate(changed)
                return self.q.get_status(**kwargs)

            wb2api.get_status.side_effect = status
            result = await self.q.run_once()
            self.assertEqual(self.q.queries, ['a', 'b'])
            self.assertEqual(result['last_round']['reason'], 'changed')
            self.assertFalse(self.q.writes)
            self.assertEqual(result['managed'], 0)

    async def test_cached_or_replaced_candidate_cannot_be_enabled_or_cover_another_disable(self):
        self.q.account('a', 0)
        self.q.account('b', 500)
        await self.q.run_once()
        self.assertEqual([w[:2] for w in self.q.writes], [('a', True)])
        self.q.writes.clear()
        self.q.values.update(a=600, b=1)
        self.q.snapshots.append({'uid': 'a', 'credits': 700})

        def cached(auth, **kwargs):
            if auth['uid'] == 'a':
                return True, 600, '', True, 1, []
            return self.q.credits(auth, **kwargs)

        credits.get_credits.side_effect = cached
        result = await self.q.run_once()
        self.assertEqual(result['last_round']['unknown_reasons'], {'stale': 1})
        self.assertFalse(self.q.writes)

        def replaced(auth, **kwargs):
            if auth['uid'] == 'a':
                self.rotate('a')
            return self.q.credits(auth, **kwargs)

        credits.get_credits.side_effect = replaced
        result = await self.q.run_once()
        self.assertEqual(result['last_round']['reason'], 'changed')
        self.assertFalse(self.q.writes)
        self.assertEqual(result['managed'], 1)

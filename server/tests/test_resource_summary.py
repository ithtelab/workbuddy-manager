"""个人套餐汇总和到期批次使用模拟 HTTP 响应，不依赖账号或外部服务。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from unittest import IsolatedAsyncioTestCase, mock

import httpx

from server.services import realm, resourcesummary, tencent


_SUMMARY = '/billing/meter/get-user-resource-summary'
_PAID = 'TCACA_code_038_OhvqZtiPKr'
_FREE = 'TCACA_code_007_nzdH5h4Nl0'


def ok(payload, *, code=0):
    return httpx.Response(200, json={'code': code, 'data': payload})


def package(code='trial', remain='70.5', **extra):
    return {'PackageCode': code, 'CapacityUnit': 'credits', 'CycleRemainCapacity': remain, **extra}


class PersonalResources(IsolatedAsyncioTestCase):
    def setUp(self):
        self.auth = {'uid': 'owner', 'access_token': 'fixture-token', 'realm': 'cn'}
        self.calls = []
        self.responses = []

        def send(request):
            self.calls.append(request)
            if not self.responses:
                raise AssertionError('unexpected request')
            return self.responses.pop(0)

        self.enterContext(mock.patch.object(tencent, '_account_http_client',
                          lambda *_: httpx.AsyncClient(transport=httpx.MockTransport(send))))
        self.enterContext(mock.patch.object(tencent, 'billing_base', side_effect={
            'cn': 'https://www.codebuddy.cn', 'global': 'https://www.workbuddy.ai',
        }.__getitem__))
        self.enterContext(mock.patch.object(realm, 'global_enabled', return_value=True))

    async def fetch(self, *responses, **options):
        self.responses = list(responses)
        self.calls.clear()
        result = await tencent.fetch_credits({**self.auth, **options})
        self.assertEqual(len(self.calls), len(responses))
        self.assertFalse(self.responses)
        return result

    async def test_single_summary_request_per_realm_with_exact_decimal_aggregation(self):
        for version, host in [('cn', 'www.codebuddy.cn'), ('global', 'www.workbuddy.ai')]:
            result = await self.fetch(ok({'Packages': [
                package('a', '19.12345678', CycleTotalCapacity='25', CycleUsedCapacity='5.87654322'),
                package('b', '0.87654322', CycleEndTime='2099-01-01 08:00:00'),
                {'PackageCode': 'not-credit', 'CapacityUnit': 'point', 'CycleRemainCapacity': 9000},
            ]}), realm=version)
            self.assertTrue(result[0], result)
            self.assertEqual(result[1], 20)
            self.assertEqual(result[3], [{'at': 4070908800, 'amount': 0.88, 'created': 0}])
            req = self.calls[0]
            self.assertEqual((req.method, req.url.host, req.url.path), ('POST', host, _SUMMARY))
            self.assertEqual(json.loads(req.content), {})
            self.assertEqual(req.headers['x-user-id'], 'owner')

    async def test_only_missing_expiry_categories_and_no_double_counting(self):
        result = await self.fetch(
            ok({'Packages': [package(_PAID, 80), package(_FREE, 25), package('other', 3)]}),
            ok({'Response': {'Data': {'Accounts': [
                {'PackageCode': _PAID, 'CycleCapacityRemainPrecise': '30', 'DeductionEndTime': 4102444800000},
                {'PackageCode': _PAID, 'CycleCapacityRemainPrecise': '50', 'ExpiredTime': 4092444800},
                {'PackageCode': 'unrelated', 'CapacityRemain': 999},
            ]}}}),
            ok({'accounts': [{'packageCode': _FREE, 'SlicePeriodUsageDetails': [
                {'SlicePeriodCapacityRemainPrecise': '25'}], 'cycleEndTime': '2099-01-01T00:00:00Z'}]}),
        )
        self.assertTrue(result[0], result)
        self.assertEqual(result[1], 108)
        self.assertEqual([p['amount'] for p in result[3]], [25, 50, 30])
        for req, kind, code in zip(self.calls[1:], ('paid', 'free'), (_PAID, _FREE)):
            self.assertEqual(req.url.path, f'/billing/meter/get-user-resource-{kind}-packages')
            body = json.loads(req.content)
            self.assertEqual(body['PackageCodes'], [code])
            self.assertEqual((body['PageNumber'], body['PageSize'], body['Status']), (1, 200, [0, 3]))
            if kind == 'paid':
                self.assertIs(body['NeedRenewInfo'], True)
            else:
                self.assertTrue(body['SlicePeriodStartTime'].endswith(' 00:00:00'))
                self.assertTrue(body['SlicePeriodEndTime'].endswith(' 23:59:59'))
        # 汇总有到期信息或余额为零时无需补查。
        self.assertEqual((await self.fetch(ok({'Packages': [
            package(_PAID, 5, ExpiredTime=4102444800), package(_FREE, 0)]})))[1], 5)

    async def test_mismatched_details_are_not_added_or_assigned_to_expiry(self):
        result = await self.fetch(ok({'Packages': [package(_PAID, 80)]}), ok({'Accounts': [
            {'PackageCode': _PAID, 'CycleCapacityRemainPrecise': 90, 'DeductionEndTime': 4102444800000}]}))
        self.assertEqual((result[0], result[1], result[3]), (True, 80, []))

    async def test_verified_daily_batches_survive_the_year_boundary_in_both_realms(self):
        first = datetime(2026, 12, 29, 21, 0, 12, tzinfo=timezone(timedelta(hours=8)))
        days = [int((first + timedelta(days=i)).timestamp()) for i in range(18)]
        rows = [package(_FREE, 30, CycleEndTime=stamp) for stamp in days]
        rows[0].update(DeductionEndTime='0', ExpiredTime='2026-12-29 21:00:12')
        rows[1] = {'PackageCode': _FREE, 'SlicePeriodUsageDetails': [
            {'SlicePeriodCapacityRemainPrecise': 30, 'cycleEndTime': days[1]}]}
        rows[2] = package(_FREE, 30, DeductionEndTime='0000-00-00 00:00:00',
                          SlicePeriodUsageDetails=[{'DeductionEndTime': days[2] * 1000}])
        for version, start in (('cn', 0), ('global', 0), ('global', 3)):
            with self.subTest(version=version, start=start):
                # 上游只给出新年的 15 批时，不能反推去年还剩 90 分。
                expected = (len(days) - start) * 30
                result = await self.fetch(
                    ok({'Packages': [package(_FREE, expected)]}),
                    ok({'Accounts': rows[start:][::-1], 'TotalCount': len(days) - start}),
                    realm=version)
                self.assertEqual(result[:2], (True, expected))
                self.assertEqual(result[3], [{'at': at, 'amount': 30, 'created': 0} for at in days[start:]])

    async def test_free_package_query_uses_billing_date_across_utc_midnight(self):
        instant = datetime(2026, 12, 31, 16, 1, tzinfo=timezone.utc)
        with mock.patch.object(resourcesummary, 'datetime', wraps=datetime) as clock:
            clock.now.side_effect = lambda tz=None: instant.astimezone(tz) if tz else instant.replace(tzinfo=None)
            result = await self.fetch(ok({'Packages': [package(_FREE, 30)]}),
                                      ok({'Accounts': [package(_FREE, 30, CycleEndTime=1893456000)]}),
                                      realm='global')
        self.assertTrue(result[0], result)
        query = json.loads(self.calls[-1].content)
        self.assertEqual(query['SlicePeriodStartTime'], '2027-01-01 00:00:00')
        self.assertEqual(query['SlicePeriodEndTime'], '2027-01-01 23:59:59')

    async def test_summary_expiry_uses_first_valid_time_without_merging_future_slices(self):
        result = await self.fetch(ok({'Packages': [
            package(_PAID, 80, DeductionEndTime='0', ExpiredTime=1893456000, CycleEndTime=1993456000),
            package(_FREE, 1, DeductionEndTime=1700000000, ExpiredTime=1993456000),
            package('other', 20, SlicePeriodUsageDetails=[
                {'SlicePeriodCapacityRemainPrecise': 20, 'CycleEndTime': 1893456000},
                {'SlicePeriodCapacityRemainPrecise': 20, 'CycleEndTime': 1993456000},
            ]),
        ]}))
        self.assertEqual(result[:2], (True, 101))
        self.assertEqual(result[3], [{'at': 1700000000, 'amount': 1, 'created': 0},
                                     {'at': 1893456000, 'amount': 80, 'created': 0}])

    async def test_preserve_positive_fractions_until_daily_aggregation(self):
        rows = [package(_FREE, '0.004', CycleEndTime=1893456000 + i) for i in range(3)]
        result = await self.fetch(ok({'Packages': [package(_FREE, '0.012')]}), ok({'Accounts': rows}))
        self.assertEqual(result[:2], (True, 0.01))
        self.assertEqual([p['amount'] for p in result[3]], [0.004] * 3)
        single = await self.fetch(ok({'Packages': [package('small', '0.00000001', CycleEndTime=1893456000)]}))
        self.assertEqual(single[:2], (True, 0.00000001))
        self.assertEqual(single[3][0]['amount'], 0.00000001)

    async def test_case_and_single_period_cannot_turn_points_into_credits(self):
        rows = [
            {'PackageCode': 'cloud', 'capacityunit': 'points', 'CycleRemainCapacity': 15000},
            {'PackageCode': 'other', 'SlicePeriodUsageDetails': [
                {'OriginUnit': 'point', 'SlicePeriodCapacityRemainPrecise': 9000}]},
            package('credits', 2),
        ]
        self.assertEqual((await self.fetch(ok({'Packages': rows})))[:2], (True, 2))
        lower = {'packagecode': 'small', 'capacityunit': 'credit', 'createtime': 1893455000000,
                 'sliceperiodusagedetails': [{'cycleremaincapacity': 2, 'cycleendtime': 1893456000}]}
        result = await self.fetch(ok({'packages': [lower]}))
        self.assertEqual(result[:2], (True, 2))
        self.assertEqual(result[3], [{'at': 1893456000, 'amount': 2, 'created': 1893455000}])

    async def test_legacy_expiry_precision_only_depends_on_funded_credit_batches(self):
        row = {'CapacityRemain': 0.87654322, 'CycleEndTime': '2030-01-01 08:00:00'}
        points = {**row, 'capacityunit': 'point', 'CapacityRemain': 15000}
        single = await self.fetch(ok({'Accounts': [row, points]}))
        self.assertEqual(single[:2], (True, 0.88))
        self.assertEqual(single[3], [{'at': 1893456000, 'amount': 0.88, 'created': 0}])
        multi = await self.fetch(ok({'Accounts': [row, {**row, 'CapacityRemain': 0.12345678}]}))
        self.assertEqual(multi[:2], (True, 1))
        self.assertEqual([p['amount'] for p in multi[3]], [0.87654322, 0.12345678])

    async def test_legacy_lowercase_rows_keep_ownership_units_and_decimal_balances(self):
        rows = [
            {'capacityremain': 2, 'cycleendtime': '2030-01-01 08:00:00', 'createtime': 1893455000000},
            {'cyclecapacitysize': 10, 'cyclecapacityused': 2.25, 'cyclecapacityremain': 7.75,
             'userid': 'owner', 'capacityunit': 'credit', 'capacityremain': 500},
            {'capacityremain': 9000, 'originunit': 'point'},
            {'capacityremain': 15000, 'sliceperiodusagedetails': [{'OriginUnit': 'points'}]},
        ]
        for strict in (False, True):
            result = await self.fetch(ok({'accounts': rows}), realm='global', _strict_credits=strict)
            self.assertEqual(result[:2], (True, 9.75))
            self.assertEqual(result[3], [{'at': 1893456000, 'amount': 2, 'created': 1893455000}])
        for bad in ({'capacityremain': '5'}, {'capacityremain': False}, {'userid': 'other'},
                    {'sliceperiodusagedetails': [{'UserID': 'other', 'OriginUnit': 'point'}]}):
            result = await self.fetch(ok({'accounts': [{**rows[0], **bad}]}))
            self.assertEqual(result[:2], (False, None))

    async def test_legacy_expiry_preserves_valid_cycle_and_falls_back_only_when_invalid(self):
        rows = [
            {'CapacityRemain': 1, 'CycleEndTime': '2030-01-01 08:00:00', 'DeductionEndTime': 1993456000},
            {'CapacityRemain': 2, 'CycleEndTime': '0', 'DeductionEndTime': 1893456001000,
             'ExpiredTime': 1993456000},
            {'CapacityRemain': 3, 'ExpiredTime': 1993456000,
             'SlicePeriodUsageDetails': [{'DeductionEndTime': 1893456002}]},
            {'CapacityRemain': 4, 'SlicePeriodUsageDetails': [{'CycleEndTime': '2030-01-01 08:00:03'}]},
            {'CapacityRemain': 5, 'CycleEndTime': 1893456004},
            {'CapacityRemain': 6, 'SlicePeriodUsageDetails': [
                {'CycleEndTime': 1893456005}, {'CycleEndTime': 1893456006}]},
        ]
        result = await self.fetch(ok({'Accounts': rows}))
        self.assertEqual(result[:2], (True, 21))
        self.assertEqual(result[3], [{'at': 1893456000 + i, 'amount': i + 1, 'created': 0} for i in range(4)])
        # 新版 Packages 有自身的日期优先级，不能反过来被旧版影响。
        result = await self.fetch(ok({'Packages': [
            package('new', 1, CycleEndTime='2030-01-01 08:00:00', DeductionEndTime=1993456000)]}))
        self.assertEqual(result[3][0]['at'], 1993456000)

    async def test_trailing_zeroes_beyond_eight_places_do_not_change_the_bill(self):
        for raw in ('"2974.2600000000"', '2974.2600000000'):
            body = ('{"code":0,"data":{"Packages":[{"PackageCode":"trial",'
                    '"CapacityUnit":"credits","CycleTotalCapacity":3000,"CycleUsedCapacity":25.74,'
                    '"CycleRemainCapacity":' + raw + '}]}}')
            for strict in (False, True):
                result = await self.fetch(httpx.Response(200, content=body), _strict_credits=strict)
                self.assertEqual(result[:2], (True, 2974.26))
                # 总量仍匹配，拒绝原因只能是第九位存在有效数字。
                invalid = body.replace('2974.2600000000', '2974.2600000010').replace('25.74', '25.7399999990')
                result = await self.fetch(httpx.Response(200, content=invalid), _strict_credits=strict)
                self.assertEqual(result[:2], (False, None))

    async def test_display_and_verified_balance_handle_frozen_credits_once(self):
        for balance in ('68.75', '70'):
            with self.subTest(balance=balance):
                row = package(_FREE, balance, CycleTotalCapacity=100, CycleUsedCapacity=30,
                              CycleFrozenCapacity='1.25', TotalCount=2)
                detail = [package(_FREE, '60.75', CycleEndTime=1893456000),
                          package(_FREE, 8, CycleEndTime=1893542400)]
                result = await self.fetch(ok({'Packages': [row]}), ok({'Accounts': detail}))
                self.assertEqual(result[:2], (True, 68.75))
                self.assertEqual([p['amount'] for p in result[3]], [60.75, 8])
                verified = await self.fetch(ok({'Packages': [row]}), _strict_credits=True)
                self.assertEqual(verified[:2], result[:2])

    async def test_rejects_unverified_frozen_credit_amounts(self):
        for row in (
            package('a', 70, CycleFrozenCapacity=1),
            package('a', 70, CycleTotalCapacity=100, CycleFrozenCapacity=1),
            package('a', 70, CycleTotalCapacity=100, CycleUsedCapacity=30, CycleFrozenCapacity=71),
            package('a', 70, CycleTotalCapacity=100, CycleUsedCapacity=28, CycleFrozenCapacity=1),
            {'PackageCode': 'a', 'CycleFrozenCapacity': 1, 'CapacitySize': 100,
             'CapacityRemain': 70, 'CapacityUsed': 30},
            package('a', 70, CycleFrozenCapacity=False),
        ):
            with self.subTest(row=row):
                self.assertEqual((await self.fetch(ok({'Packages': [row]})))[:2], (False, None))

    async def test_no_retry_for_rejections_or_missing_route_even_between_categories(self):
        for status in (401, 403, 404, 405, 429, 502):
            for first in ([], [ok({'Packages': [package(_PAID), package(_FREE)]})]):
                error = httpx.Response(status, json={'code': 12153, 'message': '账号访问受限 private-fixture'})
                result = await self.fetch(*first, error)
                self.assertFalse(result[0])
                self.assertIsNone(result[1])
                self.assertNotIn('private-fixture', result[2])
                if status == 401:
                    self.assertIn('account_restricted', result[2])
                self.assertEqual(self.calls[0].url.path, _SUMMARY)

    async def test_rejects_invalid_missing_or_partial_bills(self):
        bad = [
            {}, {'Packages': None}, {'Packages': [None]}, {'Packages': [{}]},
            {'Packages': [package(), package()]}, {'Packages': [package()], 'Accounts': []},
            {'Packages': [package()], 'TotalCount': 5}, {'Packages': [package()], 'HasMore': True},
            {'Packages': [package()], 'PageNumber': 1, 'PageSize': 1},
            {'Packages': [package(), package('TRIAL')]},
            {'Packages': [{'PackageCode': 'broken', 'CycleTotalCapacity': 50, 'CapacityRemain': 45}]},
            {'Packages': [package()], 'UserId': 'different'}, {'Packages': [package(UserId='other')]},
            {'Packages': [package(SlicePeriodUsageDetails=[{'UserId': 'other', 'CycleEndTime': 1893456000}])]},
            {'Packages': [package(SlicePeriodUsageDetails=[{'OriginUnit': 'point'}])]},
            {'Packages': [package(SlicePeriodUsageDetails=[None])]},
            {'Packages': [package(OriginUnit='point')]},
            {'Packages': [package(CycleTotalCapacity=71, CycleUsedCapacity=7)]},
            {'Accounts': [{'CycleCapacitySize': 100}]},
        ] + [{'Packages': [package(remain=value)]} for value in (
            None, False, 'NaN', 'broken', '12.123456789', '-2', '1e5', '92233720368.54775808')]
        for bill in bad:
            with self.subTest(bill=bill):
                success, amount, _, expiries = await self.fetch(ok(bill))
                self.assertFalse(success)
                self.assertIsNone(amount)
                self.assertEqual(expiries, [])
        duplicate = httpx.Response(200, content=b'{"code":0,"data":{"Packages":[],"packages":[]}}')
        self.assertFalse((await self.fetch(duplicate))[0])
        self.assertEqual((await self.fetch(ok({'Packages': []})))[1], 0)
        self.assertEqual((await self.fetch(ok({'data': {'packages': [package(remain=4)]}}, code=200)))[1], 4)

    async def test_reserve_and_auto_queue_only_read_verified_summary(self):
        for mode in ('_strict_credits', '_spend_check'):
            verified = package(_FREE, '50.00000001', CycleTotalCapacity='100', CycleUsedCapacity='49.99999999')
            result = await self.fetch(ok({'Packages': [verified]}), **{mode: True})
            self.assertTrue(result[0], result)
            self.assertGreater(result[1], 50)
            self.assertEqual(self.calls[0].url.path, _SUMMARY)
            self.assertFalse((await self.fetch(ok({'Packages': [package(_PAID)]}), **{mode: True}))[0])
        result = await self.fetch(ok({'limitNum': 400, 'credit': 60}), enterprise_id='team')
        self.assertEqual(result[1], 340)
        self.assertIn('get-enterprise-user-usage', self.calls[0].url.path)

    async def test_enterprise_uses_only_assigned_usage_and_its_own_realm(self):
        for version, host in (('cn', 'www.codebuddy.cn'), ('global', 'www.workbuddy.ai')):
            bill = {'limitNum': '400.75', 'credit': '60.25', 'UserId': 'owner', 'EnterpriseId': 'team',
                    'cycleEndTime': '2030-01-01 08:00:00'}
            ok_, amount, _, expiry = await self.fetch(ok(bill), realm=version, enterprise_id='team')
            self.assertTrue(ok_)
            self.assertEqual(amount, 340.5)
            self.assertEqual(expiry, [{'amount': 340.5, 'at': 1893456000}])
            req = self.calls[0]
            self.assertEqual(req.method, 'POST')
            self.assertEqual(json.loads(req.content), {})
            self.assertEqual(str(req.url), f'https://{host}/v2/billing/meter/get-enterprise-user-usage')
            self.assertEqual(req.headers['X-Enterprise-Id'], 'team')
            self.assertEqual(req.headers['X-Tenant-Id'], 'team')
        snake = {'data': {'limit_num': 240, 'used_num': 90, 'cycleEndTime': '0', 'cycleResetTime': 1893456000000}}
        result = await self.fetch(ok(snake), enterprise_id='team')
        self.assertEqual(result[1], 150)
        self.assertEqual(result[3], [{'amount': 150, 'at': 1893456000}])
        result = await self.fetch(ok({'limitNum': 42, 'credit': 45}), enterprise_id='team')
        self.assertEqual(result[:2], (True, 0))
        result = await self.fetch(ok({'limitNum': -1, 'credit': 45}), enterprise_id='team')
        self.assertEqual(result, (True, None, '企业额度不限量', []))

    async def test_invalid_enterprise_bill_never_becomes_zero_or_unlimited(self):
        valid = {'limitNum': 500, 'credit': 15}
        for bill in ({'limitNum': -1}, {'credit': 50}, {'limitNum': 5}, {'Packages': []},
                     {**valid, 'limitNum': -2}, {**valid, 'credit': False}, {**valid, 'credit': 'NaN'},
                     {**valid, 'credit': -4}, {**valid, 'enterpriseId': 'other'}, {**valid, 'UID': 'other'},
                     {**valid, 'Accounts': []}, {**valid, 'used_num': 40}, {**valid, 'limit_num': 4}):
            with self.subTest(bill=bill):
                result = await self.fetch(ok(bill), enterprise_id='team')
                self.assertEqual(result[:2], (False, None))
        for status in (301, 401, 403, 404, 405, 429, 502):
            resp = httpx.Response(status, json={'code': 0, 'data': valid},
                                  headers={'Location': 'https://unrelated.invalid/redirect'})
            self.assertEqual((await self.fetch(resp, enterprise_id='team'))[:2], (False, None))

    async def test_native_international_account_never_sent_to_domestic_billing(self):
        for enterprise in ('', 'team'):
            with mock.patch.object(realm, 'global_enabled', return_value=False):
                result = await self.fetch(realm='global', enterprise_id=enterprise)
            self.assertEqual(result[:2], (False, None))
            result = await self.fetch(domain='www.workbuddy.ai', enterprise_id=enterprise)
            self.assertEqual(result[:2], (False, None))
            for malformed in ({'realm': 'unknown'}, {'realm': []}, {'auth': {'realm': 'global'}},
                              {'_stored_realm': 'global'}):
                result = await self.fetch(enterprise_id=enterprise, **malformed)
                self.assertEqual(result[:2], (False, None))

    async def test_exception_text_cannot_disclose_headers_or_proxy_credentials(self):
        secret = 'private-fixture'
        for enterprise in ('', 'team'):
            for kind in (httpx.ProxyError, httpx.LocalProtocolError, ValueError):
                client = mock.AsyncMock()
                client.__aenter__.return_value = client
                client.post.side_effect = kind('Authorization: Bearer ' + secret)
                with mock.patch.object(tencent, '_account_http_client', return_value=client):
                    result = await tencent.fetch_credits({**self.auth, 'enterprise_id': enterprise})
                self.assertEqual(result[:2], (False, None))
                self.assertNotIn(secret, result[2])
                self.assertEqual(client.post.await_count, 1)

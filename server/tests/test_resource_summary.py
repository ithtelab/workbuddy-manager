"""个人套餐汇总和到期批次使用模拟 HTTP 响应，不依赖账号或外部服务。"""
from __future__ import annotations

import json
from unittest import IsolatedAsyncioTestCase, mock

import httpx

from server.services import realm, tencent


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
        snake = {'data': {'limit_num': 240, 'used_num': 90, 'cycleResetTime': 1893456000000}}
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

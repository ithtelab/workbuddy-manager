"""同址分组与面板探测的消费准入。临时账号目录和内存 HTTP 传输，不访问真实服务。"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from server import config
from server.services import accountrisk, grouppool, realm, spendbalance, spendguard, tencent


def _packages(*items: dict) -> dict:
    return {'Packages': list(items), 'TotalCount': len(items)}


def _package(code='test', remain=150, **fields) -> dict:
    return {'PackageCode': code, 'CapacityUnit': 'credits', 'CycleTotalCapacity': remain,
            'CycleUsedCapacity': 0, 'CycleRemainCapacity': remain, **fields}


def _ok(data: dict) -> httpx.Response:
    return httpx.Response(200, json={'code': 0, 'data': data})


def _summary_with_groups() -> dict:
    row = _package('sample', '2974.26', CycleTotalCapacity='3000', CycleUsedCapacity='25.74',
                   CycleFrozenCapacity='0', TotalCount=7, UserId='a')
    return {**_packages(row), 'TotalCredits': '2974.26',
            'CreditGroups': [{'GroupName': 'personal', 'Credits': 2974.26, 'UserId': 'a'}]}


class LocalSpendGuardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.pool = grouppool.GroupPoolClient({'id': 42, 'auth_dir': temp.name})
        grouppool.reset_state()
        self.addCleanup(grouppool.reset_state)
        for patch in (
            mock.patch.object(config, 'UPSTREAM_CONFIG', self.directory / 'config.json'),
            mock.patch.object(config, 'account_proxy', return_value=None),
            mock.patch.object(config, 'http_client', side_effect=self._client),
            mock.patch.object(realm, '_read_global_config', return_value={'enabled': True}),
            mock.patch.object(accountrisk, 'paused_cached', return_value=False),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.calls: list[httpx.Request] = []
        self.balance = {'a': 100, 'b': 101}
        self.models = [{'id': 'chat', 'credits': 'x1'}]
        self.auth = self._write()

    def _write(self, uid='a', reserve=100, filename='', enterprise='', **fields):
        path = self.directory / (filename or f'workbuddy-{uid}.json')
        raw = {'account': {'uid': uid, 'nickname': 'private-name', 'enterpriseId': enterprise},
               'auth': {'accessToken': 'test-' + uid, **fields}, 'credit_reserve': reserve}
        path.write_text(json.dumps(raw), encoding='utf-8')
        return grouppool._parse_group_account(path, raw)

    def _client(self, *args, **kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(self._handle), trust_env=False)

    async def _handle(self, request):
        self.calls.append(request)
        path = request.url.path
        if path == '/billing/meter/get-user-resource-summary':
            return _ok(_packages(_package(remain=self.balance[request.headers['X-User-Id']])))
        if path.endswith('/get-enterprise-user-usage'):
            return _ok({'limitNum': 120, 'credit': 20})
        if path == '/v3/config':
            return _ok({'models': self.models})
        if path.endswith('/chat/completions'):
            return httpx.Response(200, content=b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
                                               b'data: [DONE]\n\n')
        if path.endswith('/search'):
            return _ok({'results': []})
        return httpx.Response(404)

    def _chat(self, model='chat', *, stream=False):
        req = self.pool.build_request('POST', '/v1/chat/completions', json={
            'model': model, 'messages': [{'role': 'user', 'content': 'ping'}],
        })
        return self.pool.send(req, stream=stream)

    def _search(self):
        return self.pool.post('/v1/tools/search', json={'query': 'test', 'realm': 'cn'})

    def _blocked(self, response):
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json()['error']['code'], 'credit_reserve')
        self.assertNotIn('private-name', response.text)
        self.assertFalse(response.wb_group_account)

    def _runtime(self):
        return grouppool._runtime_for(grouppool._group_key(self.pool.upstream), 'a')

    async def test_floor_blocks_chat_stream_search_and_probe_without_health_penalty(self):
        self._blocked(await self._chat())
        self._blocked(await self._chat(stream=True))
        self._blocked(await self._search())
        detail = await tencent.probe_model(self.auth, 'chat')
        self.assertEqual((detail['status'], detail['code']), ('credit_reserve', 'credit_reserve'))
        self.assertEqual(sum(r.url.path == '/v3/config' for r in self.calls), 3)
        self.assertFalse(any(r.url.path.endswith(('/chat/completions', '/search')) for r in self.calls))
        runtime = self._runtime()
        self.assertEqual((runtime.err_total, runtime.consecutive_fails, runtime.in_flight), (0, 0, 0))
        self.assertFalse(runtime.cool_until or runtime.disabled or runtime.model_blocks)

    async def test_zero_is_opt_out_invalid_is_denied(self):
        self._write(reserve=0)
        self.assertEqual((await self._chat()).status_code, 200)
        self.assertEqual((await self._search()).status_code, 200)
        self.assertEqual(len(self.calls), 2)
        self.calls.clear()
        for invalid in (True, False, -1, 1.0, None, '0', 1_000_001):
            with self.subTest(invalid=invalid):
                self._write(reserve=invalid)
                self._blocked(await self._chat())
        self.assertEqual(self.calls, [])

    async def test_exact_threshold_uses_unrounded_live_balance_for_each_attempt(self):
        self.balance['a'] = 100.00000001
        # #622 查询结果保留真实精度。两次在界面上都显示为 100，消费仍须逐次核验。
        self.assertEqual((await tencent.fetch_credits(self.auth))[1], 100.00000001)
        self.assertEqual((await self._chat()).status_code, 200)
        self.balance['a'] = 100
        self._blocked(await self._chat())
        self.balance['a'] = 99.99999999
        self._blocked(await self._chat())
        self.assertEqual(sum(r.url.path == '/billing/meter/get-user-resource-summary' for r in self.calls), 4)
        self.assertEqual(sum(r.url.path.endswith('/chat/completions') for r in self.calls), 1)

    async def test_grouped_summary_admits_paid_chat_and_rechecks_frozen_balance(self):
        auth = self._write(reserve=50)
        page = _summary_with_groups()
        original = self._handle

        async def handle(request):
            if request.url.path == '/billing/meter/get-user-resource-summary':
                self.calls.append(request)
                return _ok(page)
            return await original(request)

        model = 'deepseek-v4.1-flash'
        self.models = [{'id': model, 'credits': 'x1'}]
        with mock.patch.object(self, '_handle', side_effect=handle):
            self.assertEqual((await tencent.fetch_credits(auth))[:2], (True, 2974.26))
            for _ in range(7):
                self.assertEqual((await self._chat(model)).status_code, 200)
            page['Packages'][0]['CycleFrozenCapacity'] = '2924.26'
            self._blocked(await self._chat(model))
            page['Packages'][0]['CycleFrozenCapacity'] = '0'
            page['CreditGroups'][0]['UserId'] = 'other'
            self._blocked(await self._chat(model))
        self.assertEqual(sum(r.url.path.endswith('/get-user-resource-summary') for r in self.calls), 10)
        self.assertEqual(sum(r.url.path.endswith('/chat/completions') for r in self.calls), 7)
        self.assertEqual(sum(r.url.path == '/v3/config' for r in self.calls), 1)
        self.assertEqual(self._runtime().err_total, 0)

    async def test_summary_is_live_and_a_failed_or_partial_bill_never_falls_back(self):
        self.models = [{'id': 'chat', 'credits': 'x0'}]
        for response in (httpx.Response(404), _ok({'Accounts': [{'CapacityRemain': 500}]}),
                         _ok(_packages(_package(UserId='other'))), _ok(_packages(_package(), _package())),
                         _ok({**_packages(_package()), 'HasMore': True})):
            with self.subTest(response=response), mock.patch.object(self, '_handle', return_value=response) as send:
                self._blocked(await self._chat())
                send.assert_awaited_once()
                request = send.await_args.args[0]
                self.assertEqual(request.method, 'POST')
                self.assertEqual(str(request.url), 'https://www.codebuddy.cn/billing/meter/get-user-resource-summary')
                self.assertEqual(request.content, b'{}')
                self.assertEqual(request.headers['X-User-Id'], 'a')
                self.assertEqual(request.headers['Authorization'], 'Bearer test-a')
                self.assertEqual(request.headers['Cache-Control'], 'no-cache, no-store')

    async def test_skip_only_protected_candidate_and_preserve_group(self):
        self._write(uid='b')
        self.assertEqual((await self._chat()).status_code, 200)
        chat = [r for r in self.calls if r.url.path.endswith('/chat/completions')]
        self.assertEqual([r.headers['X-User-Id'] for r in chat], ['b'])
        self.assertEqual(self._runtime().err_total, 0)

    async def test_zero_multiplier_requires_one_exact_live_chat_entry(self):
        free = {'id': 'chat', 'credits': 'x0'}
        self.balance['a'] = 0
        for rows in (
            [], [free, free], [{**free, 'id': 'Chat'}], [{**free, 'disabled': True}],
            [free, {'ID': 'chat', 'credits': 'x1'}], [{**free, 'Disabled': True}],
            [{**free, 'tags': ['text-to-image']}], [{**free, 'maxOutputTokens': 64}],
            *[[{**free, 'credits': value}] for value in ('x0.01', 'x00', 'X0', 'x0 ', None, 0)],
        ):
            with self.subTest(rows=rows):
                self.models = rows
                self._blocked(await self._chat())
        for credits in ('x0', 'x0.00'):
            self.models = [{**free, 'credits': credits}]
            self.assertEqual((await self._chat()).status_code, 200)
        self.calls.clear()
        self._blocked(await self._search())
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.calls[0].url.path == '/billing/meter/get-user-resource-summary')

    async def test_unverified_balance_never_uses_free_exception(self):
        self.models = [{'id': 'chat', 'credits': 'x0'}]
        for result in ((False, 1000, 'private-name', []), (True, None, '', []),
                       (True, float('inf'), '', []), (True, True, '', [])):
            with mock.patch.object(tencent, 'fetch_credits', return_value=result):
                self._blocked(await self._chat())
        with mock.patch.object(tencent, 'fetch_credits', side_effect=TimeoutError):
            self._blocked(await self._chat())
        self.assertEqual(self.calls, [])

    async def test_global_and_enterprise_use_the_same_principal_for_catalog_and_chat(self):
        self.models = [{'id': 'chat', 'credits': 'x0'}]
        self._write(realm='global')
        self.assertEqual((await self._chat('global:chat')).status_code, 200)
        self.assertEqual([r.url.host for r in self.calls], ['www.workbuddy.ai'] * 3)
        self.assertEqual([r.headers['Authorization'] for r in self.calls], ['Bearer test-a'] * 3)
        self.assertEqual(json.loads(self.calls[-1].content)['model'], 'chat')
        self.calls.clear()
        probe = await tencent.probe_model(self._write(enterprise='org'), 'chat')
        self.assertEqual(probe['status'], 'ok')
        self.assertTrue(self.calls[0].url.path.endswith('/get-enterprise-user-usage'))
        self.assertTrue(all(r.headers['X-Enterprise-Id'] == 'org' for r in self.calls))
        self.assertEqual(self.calls[1].headers['X-Tenant-Id'], 'org')

    async def test_unverified_endpoint_or_realm_denied_before_network(self):
        self._write(domain='https://untrusted.invalid')
        # 账号文件不能指定 HTTP 请求地址，选号阶段即拒绝，消费检查不会接触凭证。
        denied = await self._chat()
        self.assertEqual(denied.status_code, 503)
        self.assertEqual(denied.json()['error']['code'], 'no_healthy_account')
        self.assertEqual(self.calls, [])
        self._write()
        with mock.patch.object(tencent, 'billing_base', return_value='https://untrusted.invalid'):
            self._blocked(await self._search())
        self._write(realm='global')
        with mock.patch.object(realm, 'global_enabled', return_value=False):
            # 在消费准入前就排除异版凭证，关闭国际版后不能向国内版出站。
            denied = await self._chat()
            self.assertEqual(denied.status_code, 503)
            self.assertEqual(denied.json()['error']['code'], 'no_healthy_account')
            self.assertEqual(grouppool._load_group_accounts(self.directory), [])
        self.assertEqual(self.calls, [])

    async def test_open_stream_prevents_second_debit_until_released(self):
        self.balance['a'] = 101
        for consume in (False, True):
            stream = await self._chat(stream=True)
            try:
                self.assertEqual(stream.status_code, 200)
                self.assertEqual(self._runtime().in_flight, 1)
                before = len(self.calls)
                self._blocked(await self._search())
                self.assertEqual((await tencent.probe_model(self.auth, 'chat'))['status'], 'credit_reserve')
                self.assertEqual(len(self.calls), before)
                if consume:
                    self.assertIn(b'[DONE]', await stream.aread())
                    self.assertEqual(self._runtime().in_flight, 0)
            finally:
                await stream.aclose()
                await stream.aclose()
            self.assertEqual(self._runtime().in_flight, 0)
            self.assertEqual((await self._search()).status_code, 200)

    async def test_cancelled_search_releases_capacity_and_other_accounts_are_independent(self):
        started = asyncio.Event()
        fetch = tencent.fetch_credits

        async def held(auth):
            if auth['uid'] == 'a':
                started.set()
                await asyncio.Event().wait()
            return await fetch(auth)

        with mock.patch.object(tencent, 'fetch_credits', side_effect=held):
            task = asyncio.create_task(self._search())
            try:
                await asyncio.wait_for(started.wait(), 2)
                self.assertEqual(self._runtime().in_flight, 1)
                self._blocked(await self._chat())
                probe = await tencent.probe_model(self._write(uid='b'), 'chat')
                self.assertEqual(probe['status'], 'ok')
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.balance['a'] = 101
        self.assertEqual(self._runtime().in_flight, 0)
        self.assertEqual((await self._chat()).status_code, 200)

    async def test_enabling_reserve_waits_for_an_existing_stream(self):
        self._write(reserve=0)
        self.balance['a'] = 101
        stream = await self._chat(stream=True)
        try:
            self.assertEqual(stream.status_code, 200)
            self.assertEqual((await self._search()).status_code, 200)
            self._write(reserve=100)
            self._blocked(await self._search())
            self.assertEqual(len(self.calls), 2)
        finally:
            await stream.aclose()
        self.assertEqual((await self._search()).status_code, 200)

    async def test_retry_rechecks_balance_before_a_second_path(self):
        self.balance['a'] = 101
        original = self._handle

        async def alternate(request):
            if request.url.path == '/v2/chat/completions':
                self.balance['a'] = 100
                return httpx.Response(404)
            return await original(request)

        with mock.patch.object(self, '_handle', side_effect=alternate):
            self._blocked(await self._chat())
        self.assertEqual(sum(r.url.path == '/billing/meter/get-user-resource-summary' for r in self.calls), 2)
        self.assertFalse(any('/console/chat' in r.url.path for r in self.calls))

    async def test_explicit_preflight_refusal_never_spends_or_tries_another_account(self):
        self._write('b')
        for source in ('balance', 'catalog'):
            for status, code, expected in ((401, 12153, 'session_dead'), (429, 6004, 'rate_limit_exceeded'),
                                           (200, '401', 'auth_rejected'), (403, 11158, '11158'),
                                           (502, 502, 'no_healthy_account')):
                for call in (self._chat, self._search):
                    if source == 'catalog' and call == self._search:
                        continue
                    with self.subTest(source=source, status=status, code=code, operation=call.__name__):
                        grouppool.reset_state()
                        self.calls.clear()

                        async def reject(request):
                            self.calls.append(request)
                            if source == 'catalog' and request.url.path != '/v3/config':
                                return _ok(_packages(_package(remain=90)))
                            return httpx.Response(status, headers={'Retry-After': '180'},
                                                  json={'code': code, 'msg': 'private-marker'})

                        with mock.patch.object(self, '_handle', side_effect=reject):
                            response = await call()
                        self.assertEqual(response.json()['error']['code'], expected, response.text)
                        self.assertIn(int(response.headers['retry-after']), (179, 180))
                        self.assertNotIn('private-marker', response.text)
                        self.assertEqual(len(self.calls), 1 if source == 'balance' else 2)
                        self.assertEqual(self.calls[0].headers['X-User-Id'], 'a')
                        if source == 'catalog':
                            self.assertEqual(self.calls[-1].url.path, '/v3/config')

    async def test_probe_reports_preflight_throttle_without_spending(self):
        async def reject(request):
            self.calls.append(request)
            return httpx.Response(429, headers={'Retry-After': '70'}, json={'msg': 'private-marker'})

        with mock.patch.object(self, '_handle', side_effect=reject):
            report = await tencent.probe_model(self.auth, 'chat')
        self.assertEqual((report['status'], report['code']), ('rate', '429'))
        self.assertIn('70', report['message'])
        self.assertNotIn('private-marker', report['message'])
        self.assertEqual(len(self.calls), 1)

    async def test_timeout_is_not_a_health_failure_and_does_not_leak_a_slot(self):
        async def blocked_query(auth):
            await asyncio.Event().wait()

        with mock.patch.object(spendguard, '_CHECK_TIMEOUT', 0.01), \
                mock.patch.object(tencent, 'fetch_credits', side_effect=blocked_query):
            self._blocked(await self._chat())
        self.balance['a'] = 101
        self.assertEqual(self._runtime().err_total, 0)
        self.assertEqual((await self._chat()).status_code, 200)

    async def test_both_active_copies_of_protected_uid_are_rejected_including_probe(self):
        self.balance['a'] = 101
        duplicate = self._write(filename='workbuddy-copy.json', reserve=0)
        self._blocked(await self._chat())
        self._blocked(await self._search())
        for account in (self.auth, duplicate):
            account['_spend_path'] = account.pop('path')
            self.assertEqual((await tencent.probe_model(account, 'chat'))['status'], 'credit_reserve')
        self.assertEqual(self.calls, [])
        with mock.patch.object(accountrisk, 'local_pauses', return_value={}), \
                mock.patch.object(grouppool.creditsvc, 'snapshot_entries', return_value={}):
            self.assertEqual(grouppool.group_pool_status(self.pool.upstream)['total'], 0)
            path = duplicate['_spend_path']
            path.rename(path.with_name(path.name + '.disabled'))
            accounts = grouppool.group_pool_status(self.pool.upstream)['accounts']
            self.assertEqual([a['credit_reserve'] for a in accounts], [100])
            duplicate['_spend_path'] = path.with_name(path.name + '.disabled')
            detail = await tencent.probe_model(duplicate, 'chat')
            self.assertEqual(detail['status'], 'credit_reserve')
            self.assertEqual(self.calls, [])
        self.assertEqual((await self._chat()).status_code, 200)
        self._write(reserve=0)
        # 恢复原副本后测试同归属、无保留值的兼容路径。不能留下同名停用标记。
        duplicate['_spend_path'].rename(path)
        self._write(filename='workbuddy-copy.json', reserve=0)
        self.assertEqual((await self._chat()).status_code, 200)

    async def test_changed_reserve_is_checked_before_debit_even_when_initially_off(self):
        self.balance['a'] = 101
        original = self._handle

        async def change_after_bill(request):
            response = await original(request)
            self._write(reserve=150)
            return response

        with mock.patch.object(self, '_handle', side_effect=change_after_bill):
            self._blocked(await self._chat())
        self.assertEqual(len(self.calls), 1)
        self._write(reserve=0)

        async def change_after_selection(auth):
            self._write(reserve=150)
            return False

        with mock.patch.object(grouppool, '_account_paused', side_effect=change_after_selection):
            self._blocked(await self._chat())
        self.assertEqual(len(self.calls), 1)

    async def test_duplicate_or_wrong_case_reserve_cannot_disable_guard(self):
        path = self.auth['path']
        for field in ('"credit_reserve":100,"credit_reserve":0', '"Credit_Reserve":100'):
            path.write_text('{"uid":"a","accessToken":"test-a",' + field + '}', encoding='utf-8')
            self.assertEqual((await self._chat()).status_code, 503)
        self.assertEqual(self.calls, [])

    async def test_redirect_and_stale_catalog_are_never_used_for_admission(self):
        self.balance['a'] = 99
        original = self._handle

        async def redirect(request):
            if request.url.path == '/v3/config':
                return httpx.Response(302, headers={'Location': 'https://untrusted.invalid/catalog'})
            return await original(request)

        def client(*args, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(redirect), follow_redirects=True)

        with mock.patch.object(config, 'http_client', side_effect=client):
            self._blocked(await self._chat())
        self.assertEqual([req.url.host for req in self.calls], ['www.codebuddy.cn'])
        self.assertEqual(self.calls[0].headers['Cache-Control'], 'no-cache, no-store')


class VerifiedBalanceTests(unittest.TestCase):
    def test_grouped_summary_cross_checks_totals_without_adding_them(self):
        page = _summary_with_groups()
        row = page['Packages'][0]
        for extra in ({'TotalCredits': '3000'}, {'TotalCredits': 2974.26}, {'CreditGroups': []},
                      {'CreditGroups': [{'GroupType': 1}]},
                      {'CreditGroups': [{'PackageCode': 'sample', 'AvailableCredits': '2974.26'}]},
                      {'CreditGroups': [{'Packages': [row], 'UsedCredits': '25.74', 'TotalCredits': 3000}]}):
            with self.subTest(extra=extra):
                self.assertEqual(spendbalance.read_balance(_ok(page | extra), uid='a'), 2974.26)
        lower = json.dumps(page).lower()
        self.assertEqual(spendbalance.read_balance(_ok(json.loads(lower)), uid='a'), 2974.26)

    def test_frozen_credits_excluded_once_for_both_capacity_breakdowns(self):
        page = _packages(
            _package('inclusive', '41.00000001', CycleFrozenCapacity='1.00000001', PackageId='id-1'),
            _package('exclusive', 10, CycleTotalCapacity=17, CycleUsedCapacity=2, CycleFrozenCapacity=5),
            _package('points', 500, CapacityUnit='point', TotalCount=0),
        )
        page['CreditGroups'] = [
            {'PackageId': 'id-1', 'RemainingCredits': 40, 'FrozenCredits': '1.00000001'},
            {'PackageCode': 'exclusive', 'RemainingCredits': '10', 'FrozenCredits': 5},
        ]
        for value in (50, '51.00000001', '58.00000001'):
            self.assertEqual(spendbalance.read_balance(_ok(page | {'TotalCredits': value}), uid='a'), 50)
        # 跨组总额正确，但套餐归属相反，不能放行。
        first, second = page['CreditGroups']
        first['RemainingCredits'], second['RemainingCredits'] = second['RemainingCredits'], first['RemainingCredits']
        with self.assertRaises(ValueError):
            spendbalance.read_balance(_ok(page), uid='a')

    def test_summary_metadata_cannot_override_invalid_packages_or_partial_page(self):
        page = _summary_with_groups()
        row = page['Packages'][0]
        incomplete = {k: v for k, v in page.items() if k != 'TotalCount'}
        with self.assertRaises(ValueError):
            spendbalance.read_balance(_ok(incomplete | {'PageSize': 1, 'PageNumber': 1}), uid='a')
        for invalid in (
            {'Packages': []}, {'Packages': [{**row, 'CycleRemainCapacity': None}]},
            {'Packages': [{**row, 'CycleEndTime': 1609459200000}]},
            {'Packages': [{**row, 'CapacityUnit': 'points'}]},
            {'Packages': [{**row, 'UserId': 'other'}]}, {'Packages': [{**row, 'TotalCredits': 3000}]},
            {'Packages': [{**row, 'CreditGroups': []}]}, {'CycleFrozenCapacity': 0},
            {'TotalCount': 7}, {'HasMore': True}, {'NextToken': 'more'}, {'TotalCredits': 2974.25},
            {'totalCredits': 2974.26}, {'creditgroups': []}, {'CurrentCredits': 2974.26},
            *[{'TotalCredits': value} for value in (None, True, {}, [], -1, '1e6', '2974.260000001')],
            *[{'Packages': [{**row, 'TotalCount': value}]} for value in ('1', False, 1.5, -1, 2**63, None)],
            *[{'Packages': [{**row, 'CycleFrozenCapacity': value}]} for value in (
                -1, -0.0, '2974.26000001', True, '0.000000001', '5e0', None)],
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                spendbalance.read_balance(_ok(page | invalid), uid='a')

    def test_credit_groups_reject_malformed_conflicting_or_unowned_entries(self):
        page = _summary_with_groups()
        row = page['Packages'][0]
        for groups in (
            {}, None, 'credits', [None], [{}], [{'GroupId': 1}] * 101, [{'UserId': 'a'}],
            [{'Name': 'x', 'UserId': 'b'}], [{'Name': 'x', 'TenantId': 'tenant'}],
            [{'Name': 'x', 'Status': False}], [{'Name': 'x', 'Ok': False}], [{'Name': 'x', 'HasMore': True}],
            [{'Name': 'x', 'CapacityUnit': 'point'}], [{'Name': 'x', 'Balance': 5000}],
            [{'Credits': 3000, 'TotalCredits': 3000}], [{'Credits': 3000, 'credits': 3000}],
            [{'AvailableCredits': 3000}], [{'UsedCredits': 0}], [{'FrozenCredits': 1}],
            [{'Credits': 2974.26}, {'Name': 'other'}], [{'PackageCode': 'missing'}],
            [{'PackageCode': 'sample'}, {'Packages': [row]}], [{'Packages': [row, row]}],
            [{'Packages': [{**row, 'CycleRemainCapacity': 0}]}], [{'Packages': [{**row, 'UserId': 'other'}]}],
            [{'Packages': [{**row, 'TotalCount': 7.0}]}], [{'Packages': [{**row, 'Error': {}}]}],
            [{'Packages': []}], [{'Packages': [None]}], [{'Packages': [row], 'PackageCode': 'sample'}],
            *[[{'Credits': value}] for value in (None, {}, -1, False, '1e3', '2974.260000001')],
        ):
            with self.subTest(groups=groups), self.assertRaises(ValueError):
                spendbalance.read_balance(_ok(page | {'CreditGroups': groups}), uid='a')

    def test_summary_counts_exact_credits_only(self):
        summary = _package('summary', '2328.29000263', CycleTotalCapacity='4485',
                           CycleUsedCapacity='2156.70999737')
        points = _package('points', 15000, CapacityUnit='point')
        page = _packages(points, summary, _package('extra', '0.00000001'))
        page.update(UserId='a', PageNumber=1, PageSize=100, HasMore=False, TotalPages=1)
        self.assertEqual(spendbalance.read_balance(_ok(page), uid='a'), 2328.29000264)
        response = httpx.Response(200, json={'code': 0, 'success': True, 'trace_id': 'trace',
                                             'data': {**page, 'ok': True}})
        self.assertEqual(spendbalance.read_balance(response, uid='a'), 2328.29000264)
        self.assertEqual(spendbalance.read_balance(_ok(_packages(_package(remain=0))), uid='a'), 0)
        with self.assertRaises(ValueError):
            spendbalance.read_balance(_ok(_packages(points)), uid='a')

    def test_mixed_case_billing_fields_are_verified(self):
        row = {k.lower(): v for k, v in _package(UserId='a', Status=0, DeductionEndTime=4099766400000).items()}
        self.assertEqual(spendbalance.read_balance(_ok({'packages': [row]}), uid='a'), 150)
        row['cycleRemainCapacity'] = 0
        with self.assertRaises(ValueError):
            spendbalance.read_balance(_ok(_packages(row)), uid='a')

    def test_package_must_be_complete_and_consistent(self):
        valid = _package()
        invalid = [
            *[{k: v for k, v in valid.items() if k != missing} for missing in valid],
            *[{**valid, k: None} for k in valid],
            *[_package(remain=n) for n in (-1, -0.0, True, '1.000000001', '1e5', '', ' 500', 'NaN',
                                           'Infinity', '92233720368.54775808', 10**20, {}, [])],
            _package('', 100), _package(' ', 100), _package(CapacityUnit='unknown'),
            _package(CapacityUnit=' '), _package(OriginUnit='point'), _package(OriginUnit=None),
            _package(CycleEndTime='2020-01-01T00:00:00'), _package(CycleEndTime=''),
            _package(DeductionEndTime=1609459200000), _package(ExpiredTime='not-a-time'),
            _package(CycleTotalCapacity=100), _package(CycleUsedCapacity=1),
            _package(CycleCapacityRemainPrecise=0), _package(SlicePeriodUsageDetails=[]),
            _package(Status=False), _package(Status=None), _package(Status=1),
            _package(Uid=None), _package(UserId='other'), _package(EnterpriseId='company'),
        ]
        for row in invalid:
            with self.subTest(row=row), self.assertRaises(ValueError):
                spendbalance.read_balance(_ok(_packages(row)), uid='a')

    def test_ambiguous_or_partial_summary_is_unknown(self):
        valid = _package()
        page = _packages(valid)
        for uid in (None, '', ' a ', False):
            with self.subTest(uid=uid), self.assertRaises(ValueError):
                spendbalance.read_balance(_ok(page), uid=uid)
        with self.assertRaises(ValueError):
            spendbalance.read_balance(httpx.Response(200, json={'code': 0, 'data': page, 'Uid': 'b'}), uid='a')
        for malformed in ('-0', '1e2', 'Infinity', 'NaN'):
            body = json.dumps({'code': 0, 'data': page}).replace('150', malformed)
            with self.subTest(malformed=malformed), self.assertRaises(ValueError):
                spendbalance.read_balance(httpx.Response(200, text=body), uid='a')
        for data in (
            _packages(), _packages(valid, {}), _packages(valid, None), _packages(valid, _package('TEST')),
            _packages(_package('a', PackageId='id'), _package('b', PackageId='id')),
            _packages(_package('a', 92233720368), _package('b', 1)),
            {'Response': {'Data': {'Accounts': [{'CapacityRemain': 200}]}}},
            {**page, 'Accounts': []}, {**page, 'Response': {}}, {**page, 'Error': {}},
            {**page, 'TotalCount': 2}, {**page, 'TotalCount': True}, {**page, 'HasMore': True},
            {**page, 'PageNumber': 2}, {**page, 'PageSize': 0}, {**page, 'NextToken': 'more'},
            {'Packages': [valid], 'PageNumber': 1, 'PageSize': 1},
            {**page, 'Ok': 1}, {**page, 'Success': False},
            {**page, 'uid': 'b'}, {**page, 'UserId': None}, {**page, 'tenantId': 'company'},
        ):
            with self.subTest(data=data), self.assertRaises(ValueError):
                spendbalance.read_balance(_ok(data), uid='a')

    def test_enterprise_negative_missing_and_malformed_remain_rejected(self):
        for data in ({'limitNum': -1, 'credit': 0}, {'limitNum': 3, 'credit': 4},
                     {'limitNum': 5}, {'limitNum': 5, 'credit': False}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                spendbalance.read_balance(_ok(data), enterprise=True)

    def test_invalid_envelopes_never_authorize(self):
        for response in (
            httpx.Response(503, json={'code': 0, 'data': {}}),
            httpx.Response(200, json={'code': 0, 'data': {}}, headers={'Age': '5'}),
            httpx.Response(200, json={'code': False, 'data': {}}),
            httpx.Response(200, content=b'{"code":0,"data":{"credit":50,"Credit":0}}'),
            httpx.Response(200, json={'code': 0, 'data': {'text': 'x' * (1 << 20)}}),
        ):
            with self.assertRaises(ValueError):
                spendbalance.verified_data(response)

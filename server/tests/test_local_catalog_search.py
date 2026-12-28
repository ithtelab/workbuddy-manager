"""独立账号池的目录与搜索拒绝信号。仅使用临时账号和模拟传输。"""
from __future__ import annotations

import asyncio
import json
import time
import unittest
from unittest import mock

import httpx

from server import upstreamsvc
from server.services import accountrisk, credits, grouppool, tencent, upstreamerrors
from server.tests.test_local_single_account import SingleGroupFixture


class LocalCatalogSearchTest(SingleGroupFixture, unittest.IsolatedAsyncioTestCase):
    def catalog(self, realm='cn'):
        return self.client.get('/v1/models', realm=realm)

    def search(self):
        return self.client.post('/v1/tools/search', json={'query': 'q'})

    def assert_wait(self, result, status, seconds):
        self.assertEqual(result.status_code, status, result.text)
        self.assertTrue(seconds - 5 <= int(result.headers['retry-after']) <= seconds)
        self.assertNotIn('private-data', result.text)
        self.assertNotIn('private-data', self.raw())

    async def test_catalog_keeps_longest_wait_across_restart_and_endpoints(self):
        async def reply(request):
            if request.url.path.endswith('/v3/config'):
                return httpx.Response(503, headers={'Retry-After': '10800'}, json={'code': 401})
            return httpx.Response(200, json={'error': {'code': '6004', 'retry_after': 900,
                                                        'message': 'private-data'}})

        self.behavior = reply
        self.assert_wait(await self.catalog(), 429, 10800)
        grouppool.reset_state()
        for result in (await self.search(), await self.catalog(), await self.chat()):
            self.assert_wait(result, 503, 10800)
            self.assertEqual(result.json()['error']['reason'], 'cooling')
        self.assertEqual(self.calls, ['aaa-long-uid'] * 2)

    async def test_catalog_keeps_available_data_and_stops_dispatch_immediately(self):
        waiting, release = asyncio.Event(), asyncio.Event()

        async def reply(request):
            if request.url.path.endswith('/v3/config'):
                waiting.set()
                await release.wait()
                return httpx.Response(200, json={'code': 0, 'data': ['available']})
            return httpx.Response(429, headers={'Retry-After-Ms': '600000'}, json={'code': 429})

        self.behavior = reply
        task = asyncio.create_task(self.catalog())
        try:
            await asyncio.wait_for(waiting.wait(), timeout=5)
            self.assert_wait(await self.chat(), 503, 600)
        finally:
            release.set()
            result = await task
        self.assertEqual(result.status_code, 200)
        self.assertEqual([item['id'] for item in result.json()['data']], ['available'])
        self.assert_wait(await self.search(), 503, 600)
        self.assertEqual(self.calls, ['aaa-long-uid'] * 2)

    async def test_catalog_restriction_has_priority_over_revocation(self):
        async def reply(request):
            if request.url.path.endswith('/v3/config'):
                return httpx.Response(401, headers={'WWW-Authenticate':
                    'Bearer error="invalid_token", error_description="Token revoked private-data"'})
            return httpx.Response(200, json={'code': 11140, 'msg': 'unusual activity private-data'})

        self.behavior = reply
        result = await self.catalog()
        self.assertEqual(result.status_code, 503)
        self.assertEqual(result.json()['error']['code'], 'account_restricted')
        self.assertNotIn('private-data', result.text + self.raw())
        grouppool.reset_state()
        self.assertEqual((await self.chat()).json()['error']['reason'], 'restricted')
        self.assertEqual(self.calls, ['aaa-long-uid'] * 2)

    async def test_catalog_only_binds_requested_realm_and_skips_fallback_after_denial(self):
        self.put('world-uid', zone='global')
        paths = []

        async def reply(request):
            paths.append(request.url.path)
            return httpx.Response(401, headers={'WWW-Authenticate':
                'Bearer error="invalid_token", error_description="Token revoked private-data"'})

        self.behavior = reply
        result = await self.catalog('global')
        self.assertEqual(result.json()['error']['code'], 'token_revoked')
        self.assertNotIn('private-data', result.text + self.raw())
        self.assertNotIn('/console/enterprises/personal/models', paths)
        self.assertEqual(self.calls, ['world-uid'] * 2)
        self.assertEqual(self.status()['single_account']['cn']['state'], 'idle')
        grouppool.reset_state()
        self.assertEqual((await self.chat('global:m')).json()['error']['reason'], 'reauth')
        self.assertEqual(len(self.calls), 2)

    async def test_catalog_missing_path_can_still_fall_back(self):
        self.put('world-uid', zone='global')

        async def reply(request):
            if request.url.path.startswith('/console/'):
                return httpx.Response(200, json={'code': 0, 'data': ['available']})
            return httpx.Response(404)

        self.behavior = reply
        result = await self.catalog('global')
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()['data'][0]['id'], 'global:available')
        self.assertEqual(self.calls, ['world-uid'] * 3)

    async def test_catalog_refusal_keeps_only_the_two_independent_primary_queries(self):
        self.group = upstreamsvc.update_upstream(self.group['id'], {'local_single_account': False})
        self.client = grouppool.GroupPoolClient(self.group)
        self.put('world-a', zone='global')
        self.put('world-b', zone='global')
        for status, headers, payload, expected in (
            (404, {'Retry-After': '150'}, {}, 'no_healthy_account'),
            (502, {}, {'retry_policy': {'retry': False}}, 'no_healthy_account'),
            (200, {}, {'code': 11158}, 'request_rejected'),
            (404, {}, {'code': 12153}, 'auth_gateway_unavailable'),
            (400, {}, {'code': 11140, 'msg': 'provider rate-limiting'}, 'rate_limit_exceeded'),
            (200, {}, {'code': '11-128', 'msg': 'private-data'}, 'request_rejected'),
            (200, {}, {'error': {'code': 6020, 'retry_after': 150}}, 'upstream_queue'),
            (302, {'Location': 'https://elsewhere.invalid/'}, {}, 'auth_gateway_unavailable'),
        ):
            with self.subTest(status=status, payload=payload):
                paths = []
                self.calls.clear()
                grouppool.reset_state()

                def reply(request):
                    paths.append(request.url.path)
                    self.calls.append(request.headers.get('authorization'))
                    return httpx.Response(status, headers=headers, json=payload)

                def client(*args, **kwargs):
                    return httpx.AsyncClient(transport=httpx.MockTransport(reply), follow_redirects=True)

                with mock.patch.object(tencent, '_account_http_client', side_effect=client):
                    response = await self.catalog('global')
                self.assertEqual(response.json()['error']['code'], expected, response.text)
                self.assertNotIn('private-data', response.text)
                self.assertCountEqual(paths, ['/v2/enterprises/personal/models', '/v3/config'])
                self.assertEqual(len(set(self.calls)), 1)
                if expected == 'upstream_queue' or 'Retry-After' in headers:
                    self.assert_wait(response, 429 if expected == 'upstream_queue' else 503, 150)
                if expected in ('upstream_queue', 'request_rejected'):
                    self.assertEqual(self.status()['healthy'], 4)

    async def test_catalog_late_error_does_not_disable_new_login(self):
        async def reply(request):
            grouppool.clear_local_relogin(self.group, 'aaa-long-uid')
            return httpx.Response(401, json={'msg': 'token revoked'})

        self.behavior = reply
        self.assertEqual((await self.catalog()).json()['error']['code'], 'account_changed')
        self.behavior = None
        self.assertEqual((await self.chat()).status_code, 200)

    async def test_catalog_no_account_replay_after_503_even_without_binding(self):
        self.group = upstreamsvc.update_upstream(self.group['id'], {'local_single_account': False})
        self.client = grouppool.GroupPoolClient(self.group)

        async def reply(request):
            return httpx.Response(503, headers={'Retry-After': '810'}, json={'code': 401})

        self.behavior = reply
        self.assert_wait(await self.catalog(), 503, 810)
        self.assertEqual(self.calls, ['aaa-long-uid'] * 2)

    async def _check_search_wait(self, payload, status=429):
        async def reply(request):
            return httpx.Response(200, headers={'Retry-After': '350'}, json=payload)

        self.behavior = reply
        result = await self.search()
        self.assert_wait(result, status, 350)
        grouppool.reset_state()
        for cached in (await self.chat(), await self.catalog(), await self.search()):
            self.assert_wait(cached, 503, 350)
        self.assertEqual(self.calls, ['aaa-long-uid'])
        return result.json()['error']

    async def test_search_business_rate_limit(self):
        await self._check_search_wait({'code': 429, 'msg': 'private-data'})

    async def test_search_nested_business_rate_limit(self):
        await self._check_search_wait({'error': {'code': '6004', 'msg': 'private-data'}})

    async def test_search_temporary_unavailability(self):
        await self._check_search_wait({'code': '503', 'msg': 'private-data'}, status=503)

    async def test_search_string_quota(self):
        error = await self._check_search_wait({'code': '15001', 'msg': 'private-data'})
        self.assertEqual(error['code'], 'quota_web_search')

    async def test_failed_search_propagates_the_server_wait_without_replay(self):
        async def reply(request):
            return httpx.Response(502, headers={'Retry-After': '210'}, json={'msg': 'private-data'})

        self.behavior = reply
        self.assert_wait(await self.search(), 503, 210)
        self.assert_wait(await self.chat(), 503, 210)
        self.assertEqual(self.calls, ['aaa-long-uid'])

    async def test_search_result_fields_are_not_business_errors(self):
        data = {'code': 0, 'data': [{'code': 429, 'message': 'token revoked'}]}

        async def reply(request):
            return httpx.Response(200, headers={'Retry-After': '350'}, json=data)

        self.behavior = reply
        self.assertEqual((await self.search()).json(), data)
        self.assertEqual(self.status()['single_account']['cn']['state'], 'ready')


class LocalPreflightTest(SingleGroupFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        data = json.loads(self.a.read_text(encoding='utf-8'))
        data['auth'].update(expiresAt=int(time.time()) - 600, refreshToken='test-refresh')
        self.a.write_text(json.dumps(data), encoding='utf-8')
        self.enterContext(mock.patch.object(credits, 'credentials_changed'))
        self.enterContext(mock.patch.object(accountrisk, 'note_refresh_success'))
        self.renewed = (True, 'ok', {'access_token': 'test-token-renewed',
                                     'refresh_token': 'fresh', 'expires_at': int(time.time()) + 1800})
        self.refresh = self.enterContext(mock.patch.object(tencent, 'refresh_token', return_value=self.renewed))

    async def test_expired_login_is_renewed_before_search_and_not_retried_on_refusal(self):
        async def reply(request):
            return httpx.Response(401, json={'msg': 'token expired'})

        self.behavior = reply
        result = await self.client.post('/v1/tools/search', json={'query': 'q'})
        self.assertEqual(result.json()['error']['code'], 'token_expired')
        self.refresh.assert_awaited_once()
        self.assertEqual(self.calls, ['renewed'])

    async def test_expired_login_is_renewed_once_for_both_catalog_probes(self):
        async def reply(request):
            return httpx.Response(200, json={'code': 0, 'data': ['available']})

        self.behavior = reply
        result = await self.client.get('/v1/models')
        self.assertEqual(result.status_code, 200)
        self.refresh.assert_awaited_once()
        self.assertEqual(self.calls, ['renewed', 'renewed'])

    async def test_expired_login_is_renewed_at_most_once_for_chat(self):
        async def reply(request):
            return httpx.Response(401, json={'msg': 'token expired'})

        self.behavior = reply
        self.assertEqual((await self.chat()).json()['error']['code'], 'token_expired')
        self.refresh.assert_awaited_once()
        self.assertEqual(self.calls, ['renewed'])

    async def test_handoff_waits_for_renewal_and_keeps_old_refusal(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def renew(auth):
            entered.set()
            await release.wait()
            return False, upstreamerrors.AUTH_MESSAGES['token_revoked'], {}

        self.refresh.side_effect = renew
        task = asyncio.create_task(self.chat())
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            self.a.rename(str(self.a) + '.disabled')
            for result in (await self.chat(), await self.client.get('/v1/models'),
                           await self.client.post('/v1/tools/search', json={'query': 'q'})):
                self.assertEqual(result.json()['error']['reason'], 'busy')
            self.assertFalse(self.calls)
        finally:
            release.set()
            first = await task
        self.assertEqual(first.json()['error']['code'], 'token_revoked')
        self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual(self.calls, ['bbb-long-uid'])
        grouppool.reset_state()
        self.assertTrue(grouppool.local_account_disabled(self.group, 'aaa-long-uid'))

    async def test_stale_configuration_prevents_renewal(self):
        async def disable(acct):
            upstreamsvc.update_upstream(self.group['id'], {'enabled': False})
            return False

        with mock.patch.object(grouppool, '_account_paused', side_effect=disable):
            result = await self.client.get('/v1/models')
        self.assertEqual(result.json()['error']['code'], 'account_changed')
        self.refresh.assert_not_awaited()
        self.assertFalse(self.calls)

    async def test_stale_configuration_after_renewal_prevents_dispatch(self):
        async def disable(auth):
            upstreamsvc.update_upstream(self.group['id'], {'enabled': False})
            return self.renewed

        self.refresh.side_effect = disable
        result = await self.client.post('/v1/tools/search', json={'query': 'q'})
        self.assertEqual(result.json()['error']['code'], 'account_changed')
        self.refresh.assert_awaited_once()
        self.assertFalse(self.calls)

"""官方用量查询只读、按账号分组防串用，测试不连接外部服务。"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx

from server import config, security
from server.routers import accounts
from server.services import accountrisk, officialusage as usage, realm, tencent

FIELDS = {'ok', 'code', 'day', 'total', 'sampled', 'credits', 'complete', 'cached'}
TODAY = date.today().isoformat()
PATH = '/billing/meter/get-user-request-usage'


def row(key, cost, **extra):
    return {'requestId': key, 'credit': cost, 'requestTime': TODAY + ' 09:20:15', **extra}


def reply(*rows, **extra):
    return httpx.Response(200, json={
        'code': 0, 'data': {'total': len(rows), 'data': list(rows), **extra},
    })


class UsageTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = self.root / 'workbuddy-demo.json'
        self.raw = {'account': {'uid': 'one'}, 'auth': {
            'accessToken': 'fixture-private', 'realm': 'cn', 'domain': 'www.codebuddy.cn',
        }}
        self.write()
        self.group = {'id': 7, 'enabled': True, 'base_url': 'https://fixture.invalid',
                      'auth_dir': str(self.root)}
        self.requests = []
        self.response = reply(row('private-id', '0.1', input='private-query'), row('two', 0.2))

        async def send(request):
            self.requests.append(request)
            await asyncio.sleep(0)
            return self.response

        self.enterContext(mock.patch.dict(usage._cache, {}, clear=True))
        self.enterContext(mock.patch.object(accounts, '_group', return_value=self.group))
        self.enterContext(mock.patch.object(realm, 'global_enabled', return_value=True))
        self.enterContext(mock.patch.object(realm, 'billing_base', side_effect=realm.origin_of))
        self.enterContext(mock.patch.object(realm, 'chat_base', side_effect={
            'cn': 'https://copilot.tencent.com', 'global': 'https://www.workbuddy.ai'}.__getitem__))
        self.enterContext(mock.patch.object(config, 'UPSTREAM_CONFIG', self.root / 'not-configured.json'))
        self.paused = self.enterContext(mock.patch.object(accountrisk, 'paused_cached', return_value=False))
        self.merge = self.enterContext(mock.patch.object(accounts, '_merge_checkin_status'))
        self.merge.side_effect = lambda group, rows: rows[0].update(in_pool=True)
        self.proxy = self.enterContext(mock.patch.object(config, 'account_proxy', return_value='http://proxy.invalid'))
        self.refresh = self.enterContext(mock.patch.object(tencent, 'refresh_token'))
        self.client = self.enterContext(mock.patch.object(config, 'http_client', side_effect=lambda *a, **kw:
                                       httpx.AsyncClient(transport=httpx.MockTransport(send),
                                                         cookies={'unrelated': 'private-cookie'})))

    def write(self):
        self.file.write_text(json.dumps(self.raw), encoding='utf-8')

    async def query(self):
        result = await accounts.account_official_usage(self.file.name, self.group['id'], user={})
        self.assertEqual(set(result), FIELDS)
        self.assertNotIn('private', json.dumps(result))
        self.assertNotIn('private', repr(usage._cache))
        self.refresh.assert_not_awaited()
        return result

    async def test_only_authenticated_admin_and_one_account(self):
        app = FastAPI()
        app.include_router(accounts.router)
        url = f'/api/accounts/{self.file.name}/official-usage?upstream_id=7'
        with TestClient(app) as client:
            self.assertIn(client.get(url).status_code, (401, 403))
            self.merge.assert_not_awaited()
            app.dependency_overrides[security.require_admin] = lambda: {}
            result = client.get(url)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json(), {'ok': True, 'day': TODAY, 'code': 0, 'credits': 0.3,
                                         'total': 2, 'sampled': 2, 'complete': True, 'cached': False})
        request, = self.requests
        self.assertEqual(request.method, 'POST')
        self.assertEqual(str(request.url), 'https://www.workbuddy.cn' + PATH)
        self.assertEqual(json.loads(request.content), {'startTime': TODAY + ' 00:00:00',
                         'endTime': TODAY + ' 23:59:59', 'pageSize': 100, 'pageNum': 1})
        self.assertNotIn('cookie', request.headers)
        self.assertEqual(request.headers['X-User-Id'], 'one')
        self.assertEqual(request.headers['Origin'], 'https://www.workbuddy.cn')
        self.assertEqual(self.client.call_args.kwargs['proxy'], 'http://proxy.invalid')
        self.assertNotIn('private-id', self.file.read_text(encoding='utf-8'))

    async def test_one_page_and_never_call_it_complete_when_missing_rows_or_total(self):
        self.response = reply(*(row(str(i), '0.00000001') for i in range(100)), total='101')
        result = await self.query()
        self.assertEqual((result['total'], result['sampled'], result['credits']), (101, 100, 0.000001))
        self.assertFalse(result['complete'])
        self.assertEqual(len(self.requests), 1)
        usage._cache.clear()
        self.response = httpx.Response(200, json={'code': '200', 'data': {'data': [row('one', 1)]}})
        result = await self.query()
        self.assertTrue(result['ok'])
        self.assertIsNone(result['total'])
        self.assertFalse(result['complete'])

    async def test_concurrent_readers_share_only_current_account_session(self):
        results = await asyncio.gather(*(self.query() for _ in range(8)))
        self.assertEqual(sum(not result['cached'] for result in results), 1)
        self.assertEqual(len(self.requests), 1)
        self.group['id'] = 8
        self.response = reply()
        self.assertEqual((await self.query())['credits'], 0)
        self.raw['auth']['accessToken'] = 'private-next'
        self.write()
        self.assertFalse((await self.query())['cached'])
        self.raw['account']['uid'] = 'two'
        self.write()
        self.assertFalse((await self.query())['cached'])
        self.raw['auth'].update(realm='global', domain='www.workbuddy.ai')
        self.write()
        self.assertFalse((await self.query())['cached'])
        self.assertEqual(str(self.requests[-1].url), 'https://www.workbuddy.ai' + PATH)
        self.assertEqual(len(self.requests), 5)
        self.paused.return_value = True
        self.assertEqual((await self.query())['code'], -2)
        self.assertEqual(len(self.requests), 5)

    async def test_rotation_invalidates_old_numbers_but_keeps_account_wait(self):
        self.assertEqual((await self.query())['credits'], 0.3)
        self.raw['auth']['refreshToken'] = 'private-rt'
        self.write()
        self.response = httpx.Response(429, json={'retry_after': 600})
        self.assertEqual((await self.query())['code'], 429)
        self.raw['auth']['accessToken'] = 'private-rotated'
        self.write()
        result = await self.query()
        self.assertEqual(result['code'], 429)
        self.assertTrue(result['cached'])
        self.assertIsNone(result['credits'])
        self.assertEqual(len(self.requests), 2)

    async def test_group_missing_or_rebound_does_not_query_other_directory(self):
        with mock.patch.object(accounts, '_group', side_effect=accounts.HTTPException(404)):
            self.assertEqual((await self.query())['code'], -2)
        with mock.patch.object(accounts, '_group', side_effect=[self.group, {**self.group, 'auth_dir': 'another'}]):
            self.assertEqual((await self.query())['code'], -2)
        self.assertFalse(self.requests)

    async def test_foreign_owner_custom_hosts_enterprise_version_off_and_expired_do_not_leave(self):
        for raw in ({'enterprise_id': 'enterprise'}, {'account': {'uid': 'one', 'enterpriseId': 'other'}},
                    {'uid': 'other'}, {'auth': {**self.raw['auth'], 'expiresAt': 100}},
                    {'auth': {**self.raw['auth'], 'domain': 'www.workbuddy.cn.invalid'}},
                    {'auth': {**self.raw['auth'], 'domain': 'www.workbuddy.ai'}},
                    {'auth': {**self.raw['auth'], 'domain': 'https://www.codebuddy.cn'}},
                    {'auth': {**self.raw['auth'], 'accessToken': 'one\nbad'}}):
            self.file.write_text(json.dumps({**self.raw, **raw}), encoding='utf-8')
            self.assertEqual((await self.query())['code'], -2)
        self.write()
        with mock.patch.object(realm, 'billing_base', return_value='https://custom.invalid'):
            self.assertEqual((await self.query())['code'], -2)
        self.raw['auth'].update(realm='global', domain='www.workbuddy.ai')
        self.write()
        with mock.patch.object(realm, 'global_enabled', return_value=False):
            self.assertEqual((await self.query())['code'], -2)
        self.merge.assert_not_awaited()
        self.assertFalse(self.requests)

    async def test_inactive_group_or_account_never_queries_even_when_cached(self):
        self.assertTrue((await self.query())['ok'])
        self.group['enabled'] = False
        self.assertEqual((await self.query())['code'], -2)
        self.group['enabled'] = True
        for flags in ({'in_pool': False}, {'healthy': False}, {'manual_disabled': True},
                      {'disabled': True}, {'cooling': True}, {'refresh_risk': {'paused': True}},
                      {'auth_status': 'account_restricted'}, {'needs_relogin': True},
                      {'refresh_risk': {'needs_review': True}}):
            self.merge.side_effect = lambda _, rows: rows[0].update({'in_pool': True, **flags})
            self.assertEqual((await self.query())['code'], -2)
        self.file.rename(self.file.with_name(self.file.name + '.disabled'))
        self.assertEqual((await self.query())['code'], -2)
        self.assertEqual(len(self.requests), 1)

    async def test_no_replay_for_bad_auth_throttle_unavailable_or_redirect(self):
        for status in (401, 403, 404, 405, 429, 503, 307, 302):
            usage._cache.clear()
            count = len(self.requests)
            self.response = httpx.Response(status, headers={'Retry-After': '900',
                                           'Location': 'https://redirect.invalid/private'},
                                           json={'code': 0, 'message': 'private'})
            result = await self.query()
            self.assertFalse(result['ok'])
            self.assertEqual(result['code'], status if status in (401, 403, 404, 405, 429) else -1)
            self.assertIsNone(result['credits'])
            with mock.patch.object(usage, 'time') as clock:
                clock.time.return_value = 1
                clock.monotonic.return_value = next(iter(usage._cache.values()))[0] - 1
                self.assertTrue((await self.query())['cached'])
            self.assertEqual(len(self.requests), count + 1)
        for code, expected in [(12153, 401), (11140, 403), (6020, 429), (14018, 429), (404, 404)]:
            usage._cache.clear()
            self.response = httpx.Response(200, json={'code': code, 'message': 'private'})
            self.assertEqual((await self.query())['code'], expected)

    async def test_session_replaced_during_status_or_request_discards_response(self):
        def replace(group, rows):
            rows[0].update(in_pool=True)
            self.raw['auth']['accessToken'] = 'different'
            self.write()
        self.merge.side_effect = replace
        self.assertFalse((await self.query())['ok'])
        self.assertFalse(self.requests)
        self.merge.side_effect = lambda group, rows: rows[0].update(in_pool=True)

        def retire(request):
            self.file.rename(self.file.with_name(self.file.name + '.disabled'))
            return self.response

        self.client.side_effect = lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(retire))
        self.assertEqual((await self.query())['code'], -2)
        self.assertFalse(usage._cache)

    async def test_invalid_shape_duplicate_request_wrong_day_or_private_response_is_not_zero(self):
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        for response in (reply(row('a', True)), reply(row('a', -1)), reply(row('a', '0.000000001')),
                         reply(row('a', 'NaN')), reply(row('a', 1), uid='someone'),
                         reply(row('a', 1, userId='someone')), reply(row('a', 1), total=False),
                         reply(row('a', 1), hasMore=True), reply(row('a', 1), pageNum=2),
                         reply(row('a', 1, request_time=yesterday)),
                         reply(row('a', 1, request_id='inconsistent')),
                         reply(row('a', 2), row('a', 3)), reply(row('a', 1), total=0),
                         reply(row('a', 1, requestTime=yesterday)), reply(row('a', 1, requestTime='bad')),
                         reply(*(row(str(i), 1) for i in range(101))),
                         httpx.Response(200, content=b'{"code":0,"CODE":1,"data":{"data":[]}}'),
                         httpx.Response(200, content=b'x' * (1 + (1 << 20))),
                         httpx.Response(200, content=b'private malformed')):
            usage._cache.clear()
            self.response = response
            result = await self.query()
            self.assertEqual(result['code'], -1)
            self.assertIsNone(result['credits'])
            self.assertFalse(result['complete'])

    async def test_aliases_timestamp_normalization_and_rounding(self):
        now = int(datetime.now().timestamp())
        self.response = reply({'credit': 0.00000001, 'request_id': 'private', 'request_time': now},
                              row('two', 0.1, requestTime=str(now * 1000)),
                              row('three', 0.2, requestTime=datetime.now().astimezone().isoformat()))
        result = await self.query()
        self.assertTrue(result['complete'])
        self.assertEqual(result['credits'], 0.30000001)

    async def test_outbound_route_failure_does_not_echo_or_retry(self):
        self.proxy.side_effect = ValueError('https://private:private@example.invalid')
        self.assertEqual((await self.query())['code'], -1)
        self.assertTrue((await self.query())['cached'])
        self.proxy.assert_called_once()
        self.client.assert_not_called()

    async def test_retry_after_honored_until_deadline(self):
        with mock.patch.object(usage, 'time', wraps=usage.time) as clock:
            clock.time.return_value = 1
            clock.monotonic.return_value = 100
            self.response = httpx.Response(429, headers={'Retry-After': '900'})
            self.assertEqual((await self.query())['code'], 429)
            self.response = reply()
            clock.monotonic.return_value = 999.9
            self.assertEqual((await self.query())['code'], 429)
            self.assertEqual(len(self.requests), 1)
            clock.monotonic.return_value = 1000
            self.assertTrue((await self.query())['ok'])
            self.assertEqual(len(self.requests), 2)
            clock.monotonic.return_value = 1060
            self.assertFalse((await self.query())['cached'])
            self.assertEqual(len(self.requests), 3)

    async def test_chunked_large_response_cut_off_and_closed(self):
        class UnexpectedBody(httpx.AsyncByteStream):
            closed = False

            async def __aiter__(self):
                yield b'x' * (1 << 20)
                yield b'!'
                raise AssertionError('must not finish reading oversized response')

            async def aclose(self):
                self.closed = True

        stream = UnexpectedBody()
        self.response = httpx.Response(200, stream=stream)
        self.assertEqual((await self.query())['code'], -1)
        self.assertTrue(stream.closed)

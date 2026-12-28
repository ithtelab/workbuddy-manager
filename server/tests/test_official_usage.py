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
from server.services import accountrisk, officialusage as usage, realm, tencent, wb2api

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

    async def query(self, period='today', **kwargs):
        result = await accounts.account_official_usage(self.file.name, self.group['id'], user={},
                                                       period=period, **kwargs)
        self.assertEqual(set(result), FIELDS if period == 'today' else FIELDS | {'period', 'start_day'})
        if period != 'today':
            self.assertEqual(result['period'], period)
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

    async def test_only_selected_period_and_current_revision_are_queried(self):
        app = FastAPI()
        app.include_router(accounts.router)
        app.dependency_overrides[security.require_admin] = lambda: {}
        url = f'/api/accounts/{self.file.name}/official-usage?upstream_id=7'
        with TestClient(app) as client:
            self.assertEqual(client.get(url + '&period=all').status_code, 422)
            self.assertFalse(client.get(url + '&account_revision=outdated').json()['ok'])
            self.merge.assert_not_awaited()
            self.assertFalse(self.requests)
            revision = wb2api.account_revision(self.file)
            result = client.get(url + '&period=7d&account_revision=' + revision).json()
            self.assertEqual(result['period'], '7d')
            self.assertEqual(result['start_day'], str(date.today() - timedelta(days=6)))
            self.assertEqual(result['day'], TODAY)
            self.assertEqual(result['credits'], 0.3)
            self.assertNotIn('private', json.dumps(result))
        request, = self.requests
        self.assertNotIn('account_revision', str(request.url))
        self.assertNotIn('period', str(request.url))

    async def test_calendar_windows_cross_month_and_year_without_followup_pages(self):
        class NewYear(date):
            @classmethod
            def today(cls):
                return cls(2027, 1, 2)

        with mock.patch.object(usage, 'date', NewYear):
            for period, start in [('7d', '2026-12-27'), ('month', '2027-01-01')]:
                self.response = reply(row('private-id', '0.1', requestTime=start + ' 00:00:00'),
                                      row('private-end', '0.2', requestTime='2027-01-02 23:59:59'), total=105)
                result = await self.query(period)
                self.assertEqual(json.loads(self.requests[-1].content),
                                 {'startTime': start + ' 00:00:00', 'endTime': '2027-01-02 23:59:59',
                                  'pageNum': 1, 'pageSize': 100})
                self.assertEqual(result['start_day'], start)
                self.assertEqual(result['day'], '2027-01-02')
                self.assertEqual(result['credits'], 0.3)
                self.assertFalse(result['complete'])
                self.assertEqual(result['sampled'], 2)
                self.assertEqual(result['total'], 105)
                self.assertTrue((await self.query(period))['cached'])
            self.assertEqual(len(self.requests), 2)
            self.response = reply(row('today', 1, requestTime='2027-01-02'))
            self.assertEqual((await self.query())['credits'], 1)
            self.assertEqual(len(self.requests), 3)

    async def test_wrong_window_rows_are_rejected_even_if_returned_by_official_endpoint(self):
        for period, stamp in [('7d', date.today() - timedelta(days=7)),
                              ('month', date.today().replace(day=1) - timedelta(days=1)),
                              ('month', date.today() + timedelta(days=1))]:
            usage._cache.clear()
            self.response = reply(row('private-id', 2, requestTime=str(stamp)))
            result = await self.query(period)
            self.assertEqual(result['code'], -1)
            self.assertIsNone(result['credits'])
            self.assertFalse(result['complete'])

    async def test_period_change_cannot_repeat_rejected_requests_or_clear_service_wait(self):
        for response, expected in [
            (httpx.Response(401), 401),
            (httpx.Response(403), 403),
            (httpx.Response(429, headers={'Retry-After': '900'}), 429),
            (httpx.Response(503, headers={'Retry-After': '900'}), -1),
            (httpx.Response(200, json={'code': 503, 'retry_after': 900}), -1),
            (httpx.Response(200, json={'code': 6020, 'retry_after': 900}), 429),
            (httpx.Response(200, json={'code': 0, 'data': {'code': 429, 'retry_after': 900}}), 429),
        ]:
            usage._cache.clear()
            before = len(self.requests)
            self.response = response
            result = await self.query('7d')
            self.assertEqual(result['code'], expected)
            self.response = reply()
            if expected not in (401, 403):
                self.raw['auth']['accessToken'] += '-changed'
                self.write()
            for period in ('today', 'month'):
                result = await self.query(period)
                self.assertTrue(result['cached'])
                self.assertEqual(result['code'], expected)
                self.assertIsNone(result['credits'])
            self.assertEqual(len(self.requests), before + 1)

    async def test_gateway_login_document_is_not_an_account_rejection(self):
        for status in (401, 403):
            usage._cache.clear()
            self.response = httpx.Response(status, text='<!doctype html><html>private unauthorized</html>')
            before = len(self.requests)
            result = await self.query('month')
            self.assertEqual(result['code'], -1)
            self.assertTrue((await self.query('7d'))['cached'])
            self.assertEqual(len(self.requests), before + 1)
        usage._cache.clear()
        self.response = httpx.Response(401, text='<html>', headers={
            'WWW-Authenticate': 'Bearer error="invalid_token", error_description="access token revoked"'})
        self.assertEqual((await self.query('month'))['code'], 401)

    async def test_concurrent_periods_share_server_wait_without_exposing_other_period_totals(self):
        self.response = httpx.Response(429, headers={'Retry-After': '900'})
        results = await asyncio.gather(*(self.query(period) for period in ('month', 'today', '7d') * 3))
        self.assertEqual(sum(not result['cached'] for result in results), 1)
        self.assertTrue(all(result['code'] == 429 and result['credits'] is None for result in results))
        self.assertEqual(len(self.requests), 1)

    async def test_rollover_does_not_reuse_monthly_summary_or_chase_new_page(self):
        class Clock(date):
            current = date(2028, 2, 29)

            @classmethod
            def today(cls):
                return cls.current

        with mock.patch.object(usage, 'date', Clock):
            self.response = reply(row('private', '0.8', requestTime='2028-02-01'))
            self.assertEqual((await self.query('month'))['credits'], 0.8)
            Clock.current = date(2028, 3, 1)
            self.response = reply()
            result = await self.query('month')
            self.assertFalse(result['cached'])
            self.assertEqual(result['credits'], 0)
            self.assertEqual(result['start_day'], '2028-03-01')
            self.assertEqual(len(self.requests), 2)

            def midnight(request):
                Clock.current = date(2028, 3, 2)
                return reply(row('late', 1, requestTime='2028-03-01'))

            self.client.side_effect = lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(midnight))
            self.assertEqual((await self.query('7d'))['code'], -2)

    async def test_replacing_identical_account_file_invalidates_numbers_and_late_auth_failure(self):
        def replace():
            new_path = self.file.with_suffix('.new')
            new_path.write_bytes(self.file.read_bytes())
            new_path.replace(self.file)

        self.assertTrue((await self.query('7d'))['ok'])
        replace()
        self.response = reply()
        self.assertEqual((await self.query('7d'))['credits'], 0)
        self.assertEqual(len(self.requests), 2)

        def reauthorize(request):
            replace()
            return httpx.Response(401)

        self.client.side_effect = lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(reauthorize))
        self.assertEqual((await self.query('month'))['code'], -2)
        self.client.side_effect = lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(lambda _: reply()))
        self.assertTrue((await self.query('month'))['ok'])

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

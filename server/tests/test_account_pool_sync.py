"""#623 账号状态独立于余额。只连接合成的上游响应。"""
from __future__ import annotations

import asyncio
import json
from unittest import IsolatedAsyncioTestCase, mock

import httpx

from server import config
from server.routers import accounts
from server.services import accountcache, accountrisk, wb2api
from .test_account_cache_444 import _CacheCase


class StatusReplies(IsolatedAsyncioTestCase):
    async def read(self, reply):
        def respond(request):
            if isinstance(reply, Exception):
                raise reply
            return reply

        with mock.patch.object(config, 'http_client', side_effect=lambda *a, **k: httpx.AsyncClient(
                transport=httpx.MockTransport(respond))):
            return await wb2api.get_status(base_url='http://127.0.0.1:1', api_key='dummy')

    async def test_unavailable_is_classified_and_never_reflects_server_or_transport_text(self):
        secret = 'private-response-test'
        for reply, kind in [
            (httpx.Response(401, text=secret), 'unauthorized'),
            (httpx.Response(403, text=secret), 'unauthorized'),
            (httpx.Response(404, text=secret), 'not_found'),
            (httpx.Response(429, text=secret), 'unavailable'),
            (httpx.Response(503, text=secret), 'unavailable'),
            (httpx.Response(302, json={'accounts': []}), 'invalid_response'),
            (httpx.Response(200, html=secret), 'invalid_response'),
            (httpx.Response(200, json=[secret]), 'invalid_response'),
            (httpx.Response(200, json={'connected': False, 'error': secret, 'accounts': []}), 'unavailable'),
            (httpx.ReadTimeout(secret), 'timeout'),
            (httpx.ConnectError(secret), 'unreachable'),
        ]:
            with self.subTest(kind=kind, reply=type(reply).__name__):
                result = await self.read(reply)
                self.assertIs(result['connected'], False)
                self.assertEqual(result['status_error'], kind)
                self.assertNotIn(secret, json.dumps(result))
                self.assertNotIn('accounts', result)

    async def test_empty_is_distinct_from_missing_and_unusable(self):
        legacy = await self.read(httpx.Response(200, json={'single_account': {'enabled': True}, 'error': 'private'}))
        self.assertEqual(legacy, {'connected': True, 'single_account': {'enabled': True}, 'status_error': 'incomplete'})
        for data in ({'accounts': None}, {'accounts': {}}, {'accounts': [None, {}, [], 'bad']},
                     {'accounts': [{'uid': '  '}, {'uid': False}, {'uid': {'foo': 3}}]},
                     {'accounts': [], 'total': 1}):
            with self.subTest(data=data):
                result = await self.read(httpx.Response(200, json=data))
                self.assertEqual((result['connected'], result['status_error']), (False, 'incomplete'))
        clean = await self.read(httpx.Response(200, json={'accounts': [], 'total': 0, 'error': 'stale',
                                                        'status_error': 'unauthorized'}))
        self.assertEqual(clean, {'accounts': [], 'total': 0, 'connected': True})

    async def test_partial_rows_keep_valid_members_without_claiming_absent_ones(self):
        row = {'uid': 'only', 'realm': 'cn', 'healthy': True}
        for payload in ({'accounts': [row, None, {'uid': ''}]}, {'accounts': [row], 'total': 5}):
            result = await self.read(httpx.Response(200, json=payload))
            self.assertEqual(result['status_error'], 'incomplete')
            self.assertIs(result['connected'], True)
            self.assertEqual(result['accounts'], [row])
            with mock.patch.object(wb2api, 'get_status', return_value=result), \
                 mock.patch.object(accountrisk, '_recorded_pauses', return_value={}):
                status = await accountrisk._remote_status({'base_url': 'http://127.0.0.1:1', 'api_key': ''}, 'stub')
                self.assertEqual([a['uid'] for a in status['accounts']], ['only'])

    async def test_malformed_identity_or_refresh_stamp_is_not_a_verified_member(self):
        for fields in ({'uid': ' only '}, {'uid': 9007199254740993}, {'realm': ' cn '},
                       {'realm': 'cn', 'Realm': 'global'}, {'uid': None, 'UID': 'only'},
                       *({'refresh_succeeded_at': value} for value in
                         ('1789999999', None, True, 1.5, -1, 253402300800))):
            with self.subTest(fields=fields):
                row = {'uid': 'only', 'realm': 'cn', **fields}
                result = await self.read(httpx.Response(200, json={'accounts': [row]}))
                self.assertFalse(result['connected'])
                self.assertEqual(result['status_error'], 'incomplete')
        for risk in ('bad', {'until': 'bad'}, {'failures': 2**66}, {'needs_review': 'false'}):
            with self.subTest(risk=risk):
                result = await self.read(httpx.Response(200, json={'accounts': [{'uid': 'only', 'refresh_risk': risk}]}))
                self.assertEqual(result['status_error'], 'incomplete')
                self.assertFalse(result['connected'])
        for total in (0, '1', True, None):
            with self.subTest(total=total):
                result = await self.read(httpx.Response(200, json={'accounts': [{'uid': 'only'}], 'total': total}))
                self.assertEqual(result['status_error'], 'incomplete')

    async def test_legacy_uid_and_realm_are_normalized_without_mixing_versions(self):
        same = [{'uid': 'one', 'realm': 'cn'}, {'UID': 'one', 'Realm': 'cn'}]
        duplicate = await self.read(httpx.Response(200, json={'accounts': same, 'total': 2}))
        self.assertEqual(duplicate['status_error'], 'incomplete')
        self.assertEqual(len(duplicate['accounts']), 2)
        same[1]['Realm'] = 'global'
        separate = await self.read(httpx.Response(200, json={'accounts': same, 'total': 2}))
        self.assertNotIn('status_error', separate)
        result = await self.read(httpx.Response(200, json={'accounts': [{'UID': 987, 'Realm': 'global'}]}))
        row, = result['accounts']
        self.assertEqual((row['uid'], row['realm']), ('987', 'global'))
        self.assertNotIn('status_error', result)
        conflict = await self.read(httpx.Response(200, json={'accounts': [{'uid': 'first', 'UID': 'other'}]}))
        self.assertFalse(conflict['connected'])


class AccountRecovery(_CacheCase):
    def test_failed_or_incomplete_read_does_not_block_immediate_recovery(self):
        self._write('workbuddy-one.json', 'only')
        for failed in ({'connected': False}, {'connected': True},
                       {'connected': True, 'accounts': [], 'status_error': 'incomplete'}):
            with self.subTest(failed=failed):
                accountcache.clear()
                good = {'connected': True, 'accounts': [{'uid': 'only', 'credits': 25}]}
                with mock.patch.object(wb2api, 'get_status', new=mock.AsyncMock(side_effect=[failed, good])) as fn:
                    self.assertFalse(self._list()['pool_available'])
                    result = self._list()
                    self.assertTrue(result['pool_available'])
                    self.assertTrue(result['accounts'][0]['in_pool'])
                    self.assertEqual(self._list()['accounts'][0]['credits'], 25)
                    self.assertEqual(fn.await_count, 2)

    def test_actual_session_change_stays_unknown_until_gateway_catches_up(self):
        path = self._write('workbuddy-one.json', 'only')
        doc = json.loads(path.read_bytes())
        doc['refresh_succeeded_at'] = 1790000000
        path.write_text(json.dumps(doc), encoding='utf8')
        def status(t):
            return {'connected': True, 'accounts': [{'uid': 'only', 'credits': 100, 'refresh_succeeded_at': t}]}
        with mock.patch.object(wb2api, 'get_status', new=mock.AsyncMock(
                side_effect=[status(1789999999), status(1790000000)])):
            pending = self._list()
            self.assertTrue(pending['pool_available'])
            self.assertEqual(pending['pool_synced'], 0)
            first = pending['accounts'][0]
            self.assertFalse(first['in_pool'])
            self.assertIsNone(first['credits'])
            self.assertTrue(self._list()['accounts'][0]['in_pool'])

    def test_list_started_before_invalidation_cannot_cache_a_stale_status(self):
        self._write('workbuddy-one.json', 'only')
        calls = 0

        async def read(**kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                accountcache.invalidate(self.group['id'])
                return {'connected': True, 'accounts': []}
            return {'connected': True, 'accounts': [{'uid': 'only', 'healthy': True}]}

        with mock.patch.object(wb2api, 'get_status', new=read):
            self.assertEqual(self._list()['pool_synced'], 0)
            self.assertEqual(self._list()['pool_synced'], 1)
            self.assertEqual(self._list()['pool_synced'], 1)
            self.assertEqual(calls, 2)

    def test_previous_success_invalidated_by_new_unavailable_status(self):
        self._write('workbuddy-one.json', 'only')
        good = {'connected': True, 'accounts': [{'uid': 'only', 'credits': 25}]}
        with mock.patch.object(wb2api, 'get_status', new=mock.AsyncMock(
                side_effect=[good, {'connected': False}, {'connected': True, 'accounts': []}])):
            self.assertTrue(self._list()['accounts'][0]['in_pool'])
            self.assertFalse(self.client.get('/api/upstream/status').json()['connected'])
            self.assertFalse(self._list()['accounts'][0]['in_pool'])


class StatusConcurrency(IsolatedAsyncioTestCase):
    async def test_overlapping_readers_share_only_one_live_read_for_the_same_group_and_key(self):
        calls = []
        entered, release = asyncio.Event(), asyncio.Event()
        group = {'id': 3, 'base_url': 'http://127.0.0.1:1', 'auth_dir': 'fake-group', 'api_key': 'dummy'}

        async def fetch(**kw):
            calls.append(kw['api_key'])
            entered.set()
            await release.wait()
            return {'connected': True, 'accounts': []}

        with mock.patch.object(wb2api, 'get_status', new=fetch):
            first = asyncio.create_task(accounts._read_pool_status(group))
            await asyncio.wait_for(entered.wait(), 2)
            others = [asyncio.create_task(accounts._read_pool_status(g)) for g in (
                group, dict(group, api_key='updated'), dict(group, id=4))]
            await asyncio.sleep(0)
            first.cancel()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await first
            self.assertTrue(all(s['connected'] for s in await asyncio.gather(*others)))
            self.assertEqual(sorted(calls), ['dummy', 'dummy', 'updated'])
            await accounts._read_pool_status(group)
            self.assertEqual(len(calls), 4)

    async def test_invalidated_group_cannot_reuse_a_request_started_before_the_edit(self):
        gate = asyncio.Event()
        n = 0
        group = {'id': 42, 'base_url': 'http://127.0.0.1:1', 'auth_dir': 'test', 'api_key': 'dummy'}

        async def fetch(**kw):
            nonlocal n
            n += 1
            if n == 1:
                gate.set()
                await asyncio.Future()
            return {'connected': True, 'accounts': []}

        with mock.patch.object(wb2api, 'get_status', new=fetch):
            first = asyncio.create_task(accounts._read_pool_status(group))
            await asyncio.wait_for(gate.wait(), 2)
            accountcache.invalidate(group['id'])
            try:
                result = await asyncio.wait_for(accounts._read_pool_status(group), 2)
                self.assertTrue(result['connected'])
            finally:
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)
            self.assertEqual(n, 2)

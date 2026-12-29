"""#597 同址本地账号池的绑定、人工交接、重启和在途变更。"""
from __future__ import annotations

import asyncio
import datetime
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx
from starlette.requests import Request

from server import config, db, upstreamsvc
from server.routers import gateway
from server.services import accountrisk, credits, grouppin, grouppool, realm, spendguard, tencent, wb2api
from server.tests.test_issue510_group_key_routing import _sse_chat_bytes


class SingleGroupFixture:
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = self.root / 'local'
        self.directory.mkdir()
        self.enterContext(mock.patch.multiple(
            config, AUTH_DIR=self.root / 'default', DB_PATH=self.root / 'manager.db',
            USERS_FILE=self.root / 'users.json', WB2API_BASE='http://127.0.0.1:9763',
            upstream_api_key=lambda: '', account_proxy=lambda a: None))
        self.enterContext(mock.patch.object(db, '_conn', None))
        self.addCleanup(lambda: db._conn and db._conn.close())
        self.enterContext(mock.patch.object(accountrisk, '_warnings_cache', {}))
        self.enterContext(mock.patch.object(grouppool, '_runtime_by_group', {}))
        self.enterContext(mock.patch.object(grouppool, '_sticky_by_group', {}))
        self.enterContext(mock.patch.object(realm, 'global_enabled', return_value=True))
        self.enterContext(mock.patch.object(credits, 'snapshot_entries', return_value={'accounts': []}))
        self.enterContext(mock.patch.object(wb2api, '_session_dead_cached', return_value=set()))
        self.calls = []
        self.behavior = None
        self.enterContext(mock.patch.object(
            config, 'http_client', side_effect=lambda *a, **kw: httpx.AsyncClient(
                transport=httpx.MockTransport(self.handler))))
        self.group = upstreamsvc.create_upstream('测试组', config.WB2API_BASE,
                                                auth_dir=str(self.directory), local_single_account=True)
        self.gkey = grouppool._group_key(self.group)
        self.client = grouppool.GroupPoolClient(self.group)
        self.a = self.put('aaa-long-uid', weight=9)
        self.b = self.put('bbb-long-uid')

    def put(self, uid, weight=1, zone='cn', exp=4102444800, directory=None):
        path = (directory or self.directory) / f'workbuddy-{uid}.json'
        path.write_text(json.dumps({
            'account': {'uid': uid, 'enterpriseId': 'private-id'},
            'auth': {'accessToken': 'test-token-' + uid, 'expiresAt': exp, 'realm': zone},
            'weight': weight,
        }), encoding='utf-8')
        return path

    async def handler(self, request):
        self.calls.append(request.headers['authorization'].removeprefix('Bearer test-token-'))
        if self.behavior:
            return await self.behavior(request)
        if request.url.path.endswith('/search'):
            return httpx.Response(200, json={'code': 0, 'data': []})
        return httpx.Response(200, content=_sse_chat_bytes())

    def chat(self, model='m', conv='1', client=None):
        return (client or self.client).post('/v1/chat/completions',
                                           json={'model': model, 'conversation_id': conv})

    def status(self):
        return grouppool.group_pool_status(self.group)

    def raw(self):
        return db.query_one('SELECT local_pin_state FROM upstreams WHERE id=?', (self.group['id'],))[0]


class SingleGroupTest(SingleGroupFixture, unittest.IsolatedAsyncioTestCase):
    def expired_copy(self, path: Path) -> None:
        data = json.loads(self.a.read_text(encoding='utf-8'))
        data['auth'].update(expiresAt=int(time.time()) - 600, accessToken='test-token-old-copy')
        path.write_text(json.dumps(data), encoding='utf-8')

    async def test_expired_copy_before_first_request_cannot_replace_fixed_file(self):
        self.expired_copy(self.directory / 'workbuddy-0.json')
        self.assertEqual((await self.chat()).status_code, 200)
        stored = self.raw()
        self.assertEqual(json.loads(stored)['cn']['file'], grouppin.digest(self.a.name))
        grouppool.reset_state()
        self.assertEqual(self.status()['single_account']['cn'], {'state': 'ready', 'uid': 'aaa-long'})
        self.assertEqual((await self.chat('second', 'new')).status_code, 200)
        self.assertEqual(self.raw(), stored)
        self.assertEqual(self.calls, ['aaa-long-uid'] * 2)

    async def test_first_request_does_not_renew_an_expired_copy_before_using_live_file(self):
        path = self.directory / 'workbuddy-0.json'
        self.expired_copy(path)
        data = json.loads(path.read_text(encoding='utf-8'))
        data['auth']['refreshToken'] = 'old-refresh-fixture'
        data['weight'] = 100
        path.write_text(json.dumps(data), encoding='utf-8')
        with mock.patch.object(grouppool, '_try_refresh_account_token', return_value=False) as refresh:
            self.assertEqual((await self.chat()).status_code, 200)
            refresh.assert_not_awaited()
        self.assertEqual(json.loads(self.raw())['cn']['file'], grouppin.digest(self.a.name))
        self.assertEqual(self.calls, ['aaa-long-uid'])

    async def test_unbound_conflicting_copies_do_not_elect_by_filename(self):
        self.b.unlink()
        data = json.loads(self.a.read_text(encoding='utf-8'))
        data['auth']['accessToken'] = 'test-token-other'
        for expiry in (4102444800, 0):
            data['auth']['expiresAt'] = expiry
            self.b.write_text(json.dumps(data), encoding='utf-8')
            self.assertEqual(self.status()['single_account']['cn'],
                             {'state': 'unavailable', 'reason': 'unavailable'})
            self.assertEqual((await self.chat()).json()['error']['reason'], 'unavailable')
            self.assertEqual(self.raw(), '{}')
            self.assertFalse(self.calls)
        data['credit_reserve'] = 50
        self.b.write_text(json.dumps(data), encoding='utf-8')
        self.assertEqual((await self.chat()).json()['error']['code'], 'credit_reserve')
        self.assertFalse(self.calls)
        self.put('independent')
        self.assertEqual(self.status()['single_account']['cn'], {'state': 'idle'})
        self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual(self.calls, ['independent'])

    async def test_late_copy_does_not_take_over_chat_search_or_catalogue(self):
        self.assertEqual((await self.chat()).status_code, 200)
        self.expired_copy(self.directory / 'workbuddy-0.json')
        self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual((await self.client.post('/v1/tools/search', json={'query': 'test'})).status_code, 200)
        with mock.patch.object(tencent, 'fetch_models', return_value=(True, [{'id': 'test'}])) as fetch:
            self.assertEqual((await self.client.get('/v1/models')).status_code, 200)
            self.assertEqual(fetch.await_args.args[0]['file'], self.a.name)
        self.assertEqual(self.calls, ['aaa-long-uid'] * 3)

    async def test_fixed_status_counts_only_proven_files_and_credits_once(self):
        from fastapi.encoders import jsonable_encoder
        from server.routers import balance

        self.b.unlink()
        snapshot = {'accounts': [{'uid': 'aaa-long-uid', 'credits': 123}]}
        self.enterContext(mock.patch.object(credits, 'snapshot_entries', return_value=snapshot))
        self.enterContext(mock.patch.object(balance.upstreamsvc, 'resolve_for_key', return_value=self.group))
        for case in ('ambiguous', 'one_live', 'bound', 'broken'):
            with self.subTest(case=case):
                if case == 'one_live':
                    self.expired_copy(self.b)
                elif case == 'broken':
                    self.a.write_text('{"account":', encoding='utf-8')
                else:
                    self.b.write_bytes(self.a.read_bytes())
                grouppool.reset_state()
                status = self.status()
                valid = case in ('one_live', 'bound')
                self.assertEqual(status['total'], int(valid))
                self.assertEqual(status['healthy'], int(valid))
                self.assertEqual(status['realm_totals']['cn']['healthy'], int(valid))
                with mock.patch.object(balance, '_pool_cache', {}):
                    self.assertEqual(await balance._pool_credits({}, 'cn'), 123 if valid else 0)

                encoded = json.dumps(jsonable_encoder(status))
                for path in (self.a, self.b):
                    self.assertNotIn(path.name, encoded)
                    self.assertNotIn(grouppin.digest(path.name), encoded)
                self.assertNotIn('test-token-', encoded)
                self.assertNotIn('private-id', encoded)
                rows = wb2api.merge_pool_status(wb2api.list_auth_accounts(self.directory), status, self.directory)
                self.assertEqual([row['file'] for row in rows if row['in_pool']], [self.a.name] if valid else [])
                for row in rows:
                    if row['in_pool']:
                        self.assertEqual(row['credits'], 123)
                    else:
                        self.assertIsNone(row['credits'])
                        self.assertEqual(row['invalid_reason_code'], 'ambiguous_identity')
                if case == 'one_live':
                    self.assertEqual(self.raw(), '{}')
                    self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual(self.calls, ['aaa-long-uid'])

    async def test_fixed_status_matches_file_and_normalized_enterprise(self):
        original = json.loads(self.a.read_text(encoding='utf-8'))
        for enterprise in (123, ' org-1 '):
            original['account']['enterpriseId'] = enterprise
            self.a.write_text(json.dumps(original), encoding='utf-8')
            status = self.status()
            rows = wb2api.list_auth_accounts(self.directory)
            account = next(a for a in rows if a['file'] == self.a.name)
            changed = {**account, 'enterprise_id': 'different'}
            wb2api.merge_pool_status([account, changed], status, self.directory)
            self.assertTrue(account['in_pool'])
            self.assertFalse(changed['in_pool'])
            self.assertEqual(changed['invalid_reason_code'], 'ambiguous_identity')

    async def test_broken_replaced_or_ambiguous_pin_never_dispatches_a_copy(self):
        self.assertEqual((await self.chat()).status_code, 200)
        stored = self.raw()
        original = self.a.read_bytes()
        copy = self.directory / 'workbuddy-0.json'
        copy.write_bytes(original)
        for condition in ('broken', 'replaced', 'paused', 'ambiguous'):
            with self.subTest(condition=condition):
                if condition == 'broken':
                    self.a.write_text('{"account":', encoding='utf-8')
                elif condition == 'replaced':
                    self.a.write_bytes(self.b.read_bytes())
                elif condition == 'paused':
                    self.a.write_bytes(original)
                    paused = self.a.rename(str(self.a) + '.disabled')
                else:
                    paused.rename(self.directory / 'workbuddy-clone.json')
                grouppool.reset_state()
                self.assertEqual(self.status()['single_account']['cn'],
                                 {'state': 'unavailable', 'reason': 'unavailable'})
                self.assertEqual((await self.chat()).json()['error']['reason'], 'unavailable')
                self.assertEqual(self.raw(), stored)
                self.assertEqual(self.calls, ['aaa-long-uid'])

    async def test_unique_file_rename_preserves_revocation_and_login_generation(self):
        self.assertEqual((await self.chat()).status_code, 200)
        grouppool._classify_failure(self.gkey, 'aaa-long-uid', 'm', 401, 401, '', auth_signal='token_revoked')
        stored = self.raw()
        moved = self.a.rename(self.directory / 'workbuddy-moved.json')
        grouppool.reset_state()
        self.assertEqual(self.status()['single_account']['cn']['state'], 'reauth')
        self.assertEqual(self.raw(), stored)
        self.assertEqual((await self.chat()).json()['error']['reason'], 'reauth')
        self.assertEqual(json.loads(self.raw())['cn'],
                         {**json.loads(stored)['cn'], 'file': grouppin.digest(moved.name)})
        grouppool.reset_state()
        self.assertTrue(grouppool.local_account_disabled(self.group, 'aaa-long-uid'))
        self.assertEqual(self.calls, ['aaa-long-uid'])
        grouppool.clear_local_relogin(self.group, 'aaa-long-uid')
        self.a = moved
        self.expired_copy(self.directory / 'workbuddy-aaa-long-uid.json')
        self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual(self.calls, ['aaa-long-uid'] * 2)

    async def test_unbound_status_distinguishes_empty_expired_and_ready_realms(self):
        for path in (self.a, self.b):
            path.rename(str(path) + '.disabled')
        self.put('expired', exp=int(time.time()) - 60)
        slots = self.status()['single_account']
        self.assertEqual(slots['cn'], {'state': 'reauth', 'reason': 'reauth'})
        self.assertEqual(slots['global'], {'state': 'unavailable', 'reason': 'empty'})
        for zone in ('cn', 'global'):
            response = await self.chat(zone + ':m')
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()['error']['reason'], slots[zone]['reason'])
        self.put('eligible')
        self.assertEqual(self.status()['single_account']['cn'], {'state': 'idle'})
        self.assertEqual(self.raw(), '{}')
        self.assertFalse(self.calls)

    async def test_unbound_status_only_reports_proven_pauses_and_waits(self):
        now = int(time.time())
        pauses = {'aaa-long-uid': {'until': now + 60, 'needs_review': True},
                  'bbb-long-uid': {'until': now + 300, 'needs_review': False}}
        until = datetime.datetime.fromtimestamp(now + 300, datetime.timezone.utc).isoformat()
        with mock.patch.object(accountrisk, 'local_pauses', return_value=pauses):
            self.assertEqual(self.status()['single_account']['cn'],
                             {'state': 'paused', 'reason': 'paused', 'until': until})
            self.assertEqual((await self.chat()).json()['error']['reason'], 'paused')
            pauses['bbb-long-uid']['needs_review'] = True
            self.assertEqual(self.status()['single_account']['cn'], {'state': 'paused', 'reason': 'paused'})
            pauses.pop('bbb-long-uid')
            self.assertEqual(self.status()['single_account']['cn'], {'state': 'idle'})

        a = grouppool._runtime_for(self.gkey, 'aaa-long-uid')
        b = grouppool._runtime_for(self.gkey, 'bbb-long-uid')
        a.wait_until(now + 300, '14018 credit exhausted')
        b.wait_until(now + 900, '429 rate limit')
        self.assertEqual(self.status()['single_account']['cn'],
                         {'state': 'cooling', 'reason': 'cooling', 'until': until})
        self.assertEqual((await self.chat()).json()['error']['reason'], 'cooling')
        b.disabled = True
        self.assertEqual(self.status()['single_account']['cn'], {'state': 'unavailable', 'reason': 'unavailable'})
        self.assertEqual(self.raw(), '{}')
        self.assertFalse(self.calls)

    async def test_conflicting_pause_marker_is_not_a_handoff_in_status(self):
        self.assertEqual((await self.chat()).status_code, 200)
        pinned = self.raw()
        Path(str(self.a) + '.disabled').write_bytes(self.a.read_bytes())
        for broken in (False, True):
            if broken:
                self.a.write_text('{"account":', encoding='utf-8')
            self.assertEqual(self.status()['single_account']['cn'],
                             {'state': 'unavailable', 'reason': 'unavailable'})
            self.assertEqual((await self.chat()).json()['error']['reason'], 'unavailable')
        self.a.unlink()
        self.assertEqual(self.status()['single_account']['cn'], {'state': 'idle'})
        self.b.rename(str(self.b) + '.disabled')
        self.assertEqual(self.status()['single_account']['cn'], {'state': 'unavailable', 'reason': 'empty'})
        self.assertEqual(self.raw(), pinned)
        self.assertEqual(self.calls, ['aaa-long-uid'])

    async def test_stable_across_conversations_requests_and_restarts(self):
        self.assertEqual(self.status()['single_account']['cn'], {'state': 'idle'})
        self.assertEqual(self.raw(), '{}')
        for i in range(5):
            self.assertEqual((await self.chat(str(i), str(i))).status_code, 200)
        self.put('bbb-long-uid', weight=80)
        grouppool.reset_state()
        self.assertEqual(self.status()['single_account']['cn'], {'state': 'ready', 'uid': 'aaa-long'})
        self.assertEqual((await self.chat('changed', 'new')).status_code, 200)
        search = await self.client.post('/v1/tools/search', json={'query': 'ok'})
        self.assertEqual(search.status_code, 200)
        self.assertEqual(self.calls, ['aaa-long-uid'] * 7)
        with mock.patch.object(tencent, 'fetch_models', return_value=(True, [
                {'id': 'm', 'supports_images': True, 'efforts': ['high']}])) as fetch:
            catalogue = (await self.client.get('/v1/models')).json()
            self.assertTrue(catalogue['data'][0]['supports_images'])
            self.assertEqual(fetch.await_args.args[0]['uid'], 'aaa-long-uid')
            fetch.assert_awaited_once()
        for secret in ('private-id', 'test-token', 'aaa-long-uid', self.a.name, str(self.directory)):
            self.assertNotIn(secret, self.raw())
        self.assertNotIn('local_pin_state', upstreamsvc.get_upstream(self.group['id']))

    async def test_separate_realms_and_groups(self):
        self.put('world-uid', zone='global')
        self.assertEqual((await self.chat('global:m')).status_code, 200)
        self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual(self.status()['single_account']['global']['uid'], 'world-ui')
        other = self.root / 'other'
        other.mkdir()
        self.put('bbb-long-uid', directory=other)
        group = upstreamsvc.create_upstream('另一组', config.WB2API_BASE, auth_dir=str(other),
                                            local_single_account=True)
        self.assertEqual((await self.chat(client=grouppool.GroupPoolClient(group))).status_code, 200)
        self.assertEqual(self.calls, ['world-uid', 'aaa-long-uid', 'bbb-long-uid'])

    async def test_realm_limited_key_only_binds_its_own_catalogue_and_keeps_wait(self):
        self.put('world-uid', zone='global')
        req = Request({'type': 'http', 'headers': [(b'anthropic-version', b'2023-06-01')]})
        self.enterContext(mock.patch.object(gateway, '_authorize', return_value=({'realm': 'global'}, '', None)))
        self.enterContext(mock.patch.object(gateway, '_upstream_for', return_value=(self.group, None)))
        record = self.enterContext(mock.patch.object(gateway, '_record'))
        with mock.patch.object(tencent, 'fetch_models', return_value=(True, [
                {'id': 'm', 'context_length': 12345, 'max_output_tokens': 2345}])) as fetch:
            response = await gateway.list_models(req)
            self.assertEqual(response.status_code, 200)
            model, = json.loads(response.body)['data']
            self.assertEqual((model['id'], model['max_input_tokens'], model['max_tokens']),
                             ('global:m', 12345, 2345))
            self.assertEqual(fetch.await_args.args[0]['uid'], 'world-uid')
            self.assertEqual(self.status()['single_account']['cn']['state'], 'idle')
            grouppool._classify_failure(self.gkey, 'world-uid', 'm', 429, 429, '',
                                        headers={'Retry-After': '300'})
            failed = await gateway.list_models(req)
            self.assertEqual(failed.status_code, 503)
            self.assertEqual(json.loads(failed.body)['error']['reason'], 'cooling')
            self.assertGreater(int(failed.headers['retry-after']), 280)
            fetch.assert_awaited_once()
            self.assertEqual(record.call_count, 2)

    async def test_server_wait_blocks_replay_and_survives_restart(self):
        async def respond(request):
            return httpx.Response(429, headers={'Retry-After': '600'}, json={'code': 429})
        self.behavior = respond
        first = await self.chat()
        self.assertEqual(first.status_code, 429)
        self.assertLessEqual(590, int(first.headers['retry-after']))
        self.behavior = None
        grouppool.reset_state()
        state = self.status()['single_account']['cn']
        self.assertEqual(state['state'], 'cooling')
        self.assertIn('until', state)
        with mock.patch.object(tencent, 'fetch_models') as fetch:
            for result in (await self.chat('other'), await self.client.get('/v1/models'),
                           await self.client.post('/v1/tools/search', json={'query': 'example'})):
                self.assertEqual(result.status_code, 503)
                self.assertEqual(result.json()['error']['reason'], 'cooling')
                self.assertGreater(int(result.headers['retry-after']), 580)
            fetch.assert_not_awaited()
        self.assertEqual(self.calls, ['aaa-long-uid'])

    async def test_model_block_is_scoped_and_recovery_is_explicit(self):
        async def respond(request):
            return httpx.Response(429, headers={'Retry-After': '450'}, json={'code': 6004})
        self.behavior = respond
        self.assertEqual((await self.chat()).status_code, 429)
        self.behavior = None
        grouppool.reset_state()
        self.assertFalse(grouppool.clear_local_missing_model(self.group, 'aaa-long-uid', 'm'))
        self.assertEqual((await self.chat()).status_code, 429)
        self.assertEqual((await self.chat('other')).status_code, 200)
        self.assertEqual(self.calls, ['aaa-long-uid', 'aaa-long-uid'])
        grouppool._classify_failure(self.gkey, 'aaa-long-uid', 'other', 400, 11102, '')
        grouppool.reset_state()
        self.assertEqual((await self.chat('other')).status_code, 404)
        self.assertTrue(grouppool.clear_local_missing_model(self.group, 'aaa-long-uid', 'other'))
        grouppool.reset_state()
        self.assertEqual((await self.chat('other')).status_code, 200)

    async def test_revocation_and_policy_after_manual_handoff(self):
        async def respond(request):
            return httpx.Response(401, headers={'WWW-Authenticate':
                'Bearer error="invalid_token", error_description="Token has been revoked"'})
        self.behavior = respond
        self.assertEqual((await self.chat()).json()['error']['code'], 'token_revoked')
        self.behavior = None
        grouppool.reset_state()
        self.assertEqual((await self.chat()).json()['error']['reason'], 'reauth')
        self.assertEqual(self.calls, ['aaa-long-uid'])
        self.a.rename(str(self.a) + '.disabled')
        self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual(self.calls[-1], 'bbb-long-uid')
        grouppool._classify_failure(self.gkey, 'bbb-long-uid', 'm', 403, 11140, 'request illegal')
        grouppool.reset_state()
        status = self.status()
        rows = wb2api.merge_pool_status([{'uid': 'aaa-long-uid', 'disabled_by_panel': True}], status)
        self.assertFalse(rows[0]['in_pool'])
        self.assertEqual(rows[0]['auth_status'], 'token_revoked')
        self.assertTrue(grouppool.local_account_disabled(self.group, 'aaa-long-uid'))
        grouppool.clear_local_relogin(self.group, 'aaa-long-uid')
        grouppool.clear_local_relogin(self.group, 'bbb-long-uid')
        grouppool.reset_state()
        self.assertFalse(grouppool.local_account_disabled(self.group, 'aaa-long-uid'))
        self.assertTrue(grouppool.local_account_disabled(self.group, 'bbb-long-uid'))
        self.assertEqual((await self.chat()).json()['error']['reason'], 'restricted')
        self.assertEqual(len(self.calls), 2)

    async def test_broken_file_is_not_an_admin_handoff(self):
        await self.chat()
        self.a.write_text('{"account":', encoding='utf-8')
        self.assertEqual((await self.chat()).json()['error']['reason'], 'unavailable')
        self.assertEqual(self.status()['single_account']['cn']['state'], 'unavailable')
        self.assertEqual(len(self.calls), 1)
        self.a.unlink()
        self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual(self.calls[-1], 'bbb-long-uid')

    async def test_login_uses_resolved_directory_and_original_database_scope(self):
        group = upstreamsvc.update_upstream(self.group['id'], {
            'auth_dir': str(self.directory) + '/', 'local_single_account': True})
        self.assertEqual((await self.chat(client=grouppool.GroupPoolClient(group))).status_code, 200)
        grouppool._classify_failure(self.gkey, 'aaa-long-uid', 'm', 401, 401, 'access token revoked')
        grouppool.reset_state()
        grouppool.clear_local_relogin({**group, 'auth_dir': str(self.root)}, 'aaa-long-uid')
        self.assertTrue(grouppool.local_account_disabled(group, 'aaa-long-uid'))
        grouppool.clear_local_relogin({**group, 'auth_dir': str(self.directory.resolve())}, 'aaa-long-uid')
        grouppool.reset_state()
        self.assertFalse(grouppool.local_account_disabled(group, 'aaa-long-uid'))

    async def test_corrupt_or_stale_db_binding_fails_closed(self):
        db.execute('UPDATE upstreams SET local_pin_state=?', ('{"cn":{"owner":"fake"}}',))
        self.assertEqual((await self.chat()).json()['error']['reason'], 'unavailable')
        self.assertEqual(self.status()['single_account']['cn']['state'], 'unavailable')
        group = upstreamsvc.update_upstream(self.group['id'], {'local_single_account': False})
        self.assertEqual((await self.chat()).status_code, 503)
        self.assertEqual(self.raw(), '{}')
        self.assertFalse(self.calls)
        self.put('aaa-long-uid')
        grouppool.reset_state()
        client = grouppool.GroupPoolClient(group)
        for conv in ('foo', 'bar'):
            self.assertEqual((await self.chat(conv=conv, client=client)).status_code, 200)
        self.assertEqual(set(self.calls), {'aaa-long-uid', 'bbb-long-uid'})
        self.assertEqual(self.raw(), '{}')

    async def test_handoff_waits_for_old_request_to_finish(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def hold(request):
            entered.set()
            await release.wait()
            return httpx.Response(429, headers={'Retry-After': '500'}, json={'code': 429})
        self.behavior = hold
        task = asyncio.create_task(self.chat())
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            self.a.rename(str(self.a) + '.disabled')
            self.assertEqual(self.status()['single_account']['cn'], {'state': 'busy', 'reason': 'busy'})
            self.assertEqual((await self.chat('another')).json()['error']['reason'], 'busy')
            self.assertEqual(self.calls, ['aaa-long-uid'])
        finally:
            release.set()
            first = await task
        self.assertEqual(first.status_code, 429)
        self.behavior = None
        self.assertEqual(self.status()['single_account']['cn'], {'state': 'idle'})
        self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual(self.calls[-1], 'bbb-long-uid')
        self.b.rename(str(self.b) + '.disabled')
        Path(str(self.a) + '.disabled').rename(self.a)
        grouppool.reset_state()
        self.assertEqual((await self.chat()).json()['error']['reason'], 'cooling')
        self.assertEqual(len(self.calls), 2)

    async def test_queued_request_does_not_send_after_config_change(self):
        async def change(*args, **kwargs):
            upstreamsvc.update_upstream(self.group['id'], {'local_single_account': False})
            return True
        with mock.patch.object(spendguard.SpendGuard, 'allows', side_effect=change):
            self.assertEqual((await self.chat()).json()['error']['code'], 'account_changed')
        self.assertFalse(self.calls)
        self.assertEqual(self.raw(), '{}')

    async def test_temporary_group_pause_accepts_wait_but_not_new_requests(self):
        async def pause(request):
            upstreamsvc.update_upstream(self.group['id'], {'enabled': False})
            return httpx.Response(429, headers={'Retry-After': '900'}, json={'code': 429})
        self.behavior = pause
        self.assertEqual((await self.chat()).status_code, 429)
        self.behavior = None
        self.assertEqual((await self.chat()).status_code, 503)
        grouppool.reset_state()
        upstreamsvc.update_upstream(self.group['id'], {'enabled': True})
        response = await self.chat()
        self.assertEqual(response.json()['error']['reason'], 'cooling')
        self.assertGreater(int(response.headers['retry-after']), 880)
        self.assertEqual(self.calls, ['aaa-long-uid'])

    async def test_expired_without_refresh_is_not_healthy(self):
        self.put('aaa-long-uid', exp=int(time.time()) - 60)
        self.assertEqual(self.status()['healthy'], 1)
        self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual(self.calls, ['bbb-long-uid'])

    async def test_duplicate_identity_conflicts_are_not_dispatchable(self):
        self.b.unlink()
        original = json.loads(self.a.read_text(encoding='utf-8'))
        for mode in ('realm', 'enterprise', 'disabled'):
            with self.subTest(mode=mode):
                duplicate = json.loads(json.dumps(original))
                path = self.b
                if mode == 'realm':
                    duplicate['auth']['realm'] = 'global'
                elif mode == 'enterprise':
                    duplicate['account']['enterpriseId'] = 'second-company'
                else:
                    path = Path(str(self.a) + '.disabled')
                path.write_text(json.dumps(duplicate), encoding='utf-8')
                status = self.status()
                self.assertEqual(status['healthy'], 0)
                row, = wb2api.merge_pool_status([{'uid': 'aaa-long-uid'}], status)
                self.assertEqual(row['invalid_reason_code'], 'ambiguous_identity')
                self.assertEqual((await self.chat()).status_code, 503)
                self.assertEqual((await self.chat('global:m')).status_code, 503)
                self.assertEqual(self.raw(), '{}')
                path.unlink()
        self.assertFalse(self.calls)
        self.assertEqual((await self.chat()).status_code, 200)

"""模型可见性只由本版本和本分组决定。所有请求均使用合成回执。"""
from __future__ import annotations

import asyncio
import json
import time
import unittest
from unittest import mock

import httpx
from starlette.requests import Request

from server import config, db
from server.routers import accounts, gateway
from server.services import accountrisk, modelcatalog, realm, tencent, wb2api


def _cat(*models, source='tencent'):
    return {'source': source, 'models': [{'id': m} for m in models]}


class RealmCatalogTest(unittest.IsolatedAsyncioTestCase):
    async def compare(self, cn, worldwide, expected):
        items = _cat('cn:here', 'cn:away', 'global:here', 'global:away')['models']
        payload = {'data': items}

        async def get_catalog(version):
            return {'cn': cn, 'global': worldwide}[version]

        with mock.patch.object(wb2api, 'get_models', return_value=(True, payload)), \
                mock.patch.object(modelcatalog, 'catalog', get_catalog), \
                mock.patch.object(db, 'get_setting', return_value={}):
            panel = await accounts.models(user={'role': 'admin'})
            result = await gateway._drop_models_outside_catalog(payload, {'realm': ''})
        self.assertEqual([m['id'] for m in panel['models']], expected)
        self.assertEqual(panel['count'], len(expected))
        result = gateway._bare_cn_model_ids(result)
        self.assertEqual([m['id'] for m in result['data']], expected)

    async def test_stale_entry_not_kept_by_other_realm(self):
        await self.compare(_cat('here'), _cat('away'), ['here', 'global:away'])
        await self.compare(_cat('cn:here'), _cat('global:away'), ['here', 'global:away'])

    async def test_unconfirmed_or_empty_catalog_does_not_remove_models(self):
        for cat in (_cat(), _cat('away', source='upstream'), {'source': 'tencent', 'models': [None]},
                    _cat('cn:away'), _cat('global:cn:here'), _cat('hunyuan-image-test'),
                    dict(_cat('away'), partial=True)):
            with self.subTest(cat=cat):
                await self.compare(_cat('here'), cat, ['here', 'away', 'global:here', 'global:away'])

    async def test_nested_prefix_cannot_change_realm_after_scope_check(self):
        payload = {'data': _cat('cn:here', 'cn:global:away', 'global:cn:here', 'global:away')['models']}
        with mock.patch.object(wb2api, 'get_models', return_value=(True, payload)), \
                mock.patch.object(modelcatalog, 'catalog', return_value=_cat(source='none')):
            panel = await accounts.models(realm='cn', user={'role': 'admin'})
            scoped = gateway._scope_models(payload, {'realm': 'cn'})
        self.assertEqual([m['id'] for m in panel['models']], ['here'])
        self.assertEqual([m['id'] for m in gateway._bare_cn_model_ids(scoped)['data']], ['here'])

    async def test_alias_uses_target_realm_not_name_or_bare_id_union(self):
        key = {'realm': '', 'models': ['alias', 'stale']}
        payload = {'data': [{'id': 'global:away'}, {'id': 'away'}]}
        with mock.patch.object(db, 'get_setting', return_value={'alias': 'global:away', 'stale': 'away'}), \
                mock.patch.object(modelcatalog, 'catalog', side_effect=[_cat('here'), _cat('away')]):
            scoped = gateway._scope_models(payload, key)
            result = await gateway._drop_models_outside_catalog(scoped, key)
        self.assertEqual([m['id'] for m in result['data']], ['alias'])

    async def test_remote_catalog_never_consults_default_accounts_or_relaxes_whitelist(self):
        key = {'realm': 'cn', 'upstream_id': 81, 'models': ['special']}
        group = {'id': 81, 'enabled': True, 'is_default': False, 'base_url': 'http://remote.invalid'}
        request = Request({'type': 'http', 'path': '/v1/models', 'headers': []})
        urls = []

        def send(req):
            urls.append(str(req.url))
            return httpx.Response(200, json={'data': _cat('cn:special', 'cn:other', 'global:special')['models']})

        client = httpx.AsyncClient(transport=httpx.MockTransport(send))
        with mock.patch.object(gateway, '_authorize', return_value=(key, '127.0.0.1', None)), \
                mock.patch.object(gateway, '_upstream_for', return_value=(group, None)), \
                mock.patch.object(gateway, '_record'), \
                mock.patch.object(gateway, '_upstream_headers', return_value={}), \
                mock.patch.object(gateway.grouppool, 'upstream_client', return_value=client), \
                mock.patch.object(db, 'get_setting', return_value={}), \
                mock.patch.object(modelcatalog, 'catalog', return_value=_cat('other')) as default:
            response = await gateway.list_models(request)
        self.assertEqual(urls, ['http://remote.invalid/v1/models'])
        default.assert_not_called()
        self.assertEqual(response.status_code, 200)
        self.assertEqual([m['id'] for m in json.loads(response.body)['data']], ['special'])

    async def test_http_and_business_denials_stop_alternate_path(self):
        for status, body, expected in ((403, {}, 403), (200, {'code': 403}, 403),
                                       (200, {'error': {'code': '403'}}, 403),
                                       (401, {}, 401), (429, {}, 429), (503, {}, 503)):
            with self.subTest(status=status, body=body):
                paths = []
                failures = []

                def respond(req):
                    paths.append(req.url.path)
                    return httpx.Response(status, json=body, headers={'Retry-After': '90'})

                def client(*args, **kwargs):
                    return httpx.AsyncClient(transport=httpx.MockTransport(respond))

                with mock.patch.object(realm, 'global_enabled', return_value=True), \
                        mock.patch.object(tencent, '_account_http_client', side_effect=client), \
                        mock.patch.object(tencent, '_hdr', return_value={}), \
                        mock.patch.object(tencent, 'chat_base', return_value='https://offline.invalid'):
                    ok, _ = await tencent.fetch_models(
                        {'access_token': 'local', 'realm': 'global'},
                        on_failure=lambda *failure: failures.append(failure))
                self.assertFalse(ok)
                self.assertCountEqual(paths, ['/v2/enterprises/personal/models', '/v3/config'])
                self.assertEqual([(status, wait) for status, _, wait in failures], [(expected, 90)] * 2)

    def test_chat_exports_exclude_media_generation_but_keep_image_inputs(self):
        payload = {'models': [{'id': 'can-see', 'supports_images': True},
                              {'id': 'video', 'generation_kind': 'video'},
                              {'id': 'draw', 'modalities': {'output': ['image']}}]}
        with mock.patch.dict(modelcatalog._cache, {'cn': {'payload': payload}}):
            self.assertEqual(modelcatalog.cached_ids('cn'), {'can-see', 'draw', 'video'})
            self.assertEqual(modelcatalog.cached_ids('cn', chat_only=True), {'can-see'})
            payload['models'].pop(0)
            self.assertIsNone(modelcatalog.cached_ids('cn', chat_only=True))


class AccountEligibilityTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        modelcatalog.invalidate()
        self.addCleanup(modelcatalog.invalidate)
        self.now = int(time.time())
        self.a = {'file': 'workbuddy-x.json', 'uid': 'first', 'enterprise_id': 'org',
                  'realm': 'cn', 'domain': 'codebuddy.cn', 'nickname': 'One',
                  'proxy': 'east', 'proxy_session': 'keep-me', 'expires_at': self.now + 900,
                  'remain_seconds': 900, 'refresh_succeeded_at': self.now - 10}
        self.b = dict(self.a, file='workbuddy-y.json', uid='second', remain_seconds=500,
                      expires_at=self.now + 500, proxy='', proxy_session='')
        self.rows = [self.a]
        self.files = {row['file']: self.raw(row) for row in (self.a, self.b)}
        self.enterContext(mock.patch.object(wb2api, 'list_auth_accounts', return_value=self.rows))
        self.read = self.enterContext(mock.patch.object(wb2api, 'read_account_file',
                                                        side_effect=self.files.__getitem__))
        self.upstream = self.enterContext(mock.patch.object(wb2api, 'get_models', return_value=(False, {})))
        self.paused = self.enterContext(mock.patch.object(accountrisk, 'paused_cached', return_value=False))
        self.dead = self.enterContext(mock.patch.object(wb2api, '_session_dead_cached', return_value=set()))
        self.real_fetch = tencent.fetch_models
        self.fetch = self.enterContext(mock.patch.object(tencent, 'fetch_models',
                                                         return_value=(True, [{'id': 'chat'}])))

    @staticmethod
    def raw(row):
        return {'auth': {'realm': row['realm'], 'domain': row['domain'],
                         'accessToken': 'local-' + row['uid'], 'expiresAt': row['expires_at']},
                'account': {'uid': row['uid'], 'enterpriseId': row['enterprise_id'],
                            'nickname': row['nickname']},
                'proxy': row['proxy'], 'proxy_session': row['proxy_session'],
                'refresh_succeeded_at': row['refresh_succeeded_at']}

    async def test_disabled_unavailable_invalid_or_paused_is_not_queried(self):
        self.rows.extend([dict(self.a, disabled_by_panel=True), dict(self.a, invalid_reason='bad'),
                          dict(self.a, realm_unavailable=True), dict(self.a, is_expired=True)])
        self.rows.pop(0)
        await modelcatalog.catalog('cn', force=True)
        self.fetch.assert_not_called()
        self.rows[:] = [self.a]
        self.paused.return_value = True
        await modelcatalog.catalog('cn', force=True)
        self.paused.return_value = False
        self.dead.return_value = {self.a['uid']}
        await modelcatalog.catalog('cn', force=True)
        self.fetch.assert_not_called()
        self.upstream.assert_not_called()

    async def test_reread_identity_expiry_and_route_before_request(self):
        for change in (dict(uid='foreign'), dict(enterprise_id='other'), dict(realm='global'),
                       dict(domain='another.invalid'), dict(proxy=''), dict(proxy_session='other'),
                       dict(refresh_succeeded_at=self.now), dict(expires_at=self.now - 1)):
            with self.subTest(change=change):
                self.files[self.a['file']] = self.raw(dict(self.a, **change))
                await modelcatalog.catalog('cn', force=True)
                self.fetch.assert_not_called()
                self.upstream.assert_not_called()

    async def test_generation_changed_with_otherwise_identical_profile(self):
        self.a['account_revision'] = 'old'
        with mock.patch.object(wb2api, 'account_revision', return_value='replacement'):
            await modelcatalog.catalog('cn', force=True)
            self.fetch.assert_not_called()
            self.upstream.assert_not_called()

    async def test_disabled_proxy_never_uses_default_egress_or_another_account(self):
        self.rows.append(self.b)
        self.fetch.side_effect = self.real_fetch
        with mock.patch.object(config, 'account_proxy', side_effect=ValueError('private route details')), \
                mock.patch.object(config, 'http_client') as direct, \
                mock.patch.object(tencent, '_hdr', return_value={}):
            out = await modelcatalog.catalog('cn', force=True)
        self.assertEqual(out['source'], 'none')
        self.assertNotIn('private route details', str(out))
        direct.assert_not_called()
        self.fetch.assert_awaited_once()
        self.upstream.assert_not_called()

    async def test_partially_denied_catalog_can_be_shown_but_cannot_shrink(self):
        async def incomplete(auth, **options):
            options['on_failure'](403, '', 120)
            return True, [{'id': 'partial-model'}]

        self.fetch.side_effect = incomplete
        out = await modelcatalog.catalog('cn', force=True)
        self.assertIn('partial-model', {m['id'] for m in out['models']})
        self.assertIsNone(await modelcatalog.authoritative_models('cn'))
        self.fetch.assert_awaited_once()
        self.upstream.assert_not_called()

    async def test_preexisting_proxy_session_and_legacy_flat_account(self):
        await modelcatalog.catalog('cn', force=True)
        sent = self.fetch.await_args.args[0]
        self.assertEqual((sent['proxy'], sent['proxy_session']), ('east', 'keep-me'))
        self.files[self.a['file']] = {**self.a, 'access_token': 'dummy-flat'}
        await modelcatalog.catalog('cn', force=True)
        self.assertEqual(self.fetch.await_args.args[0]['access_token'], 'dummy-flat')

    async def test_changed_session_does_not_overwrite_catalog(self):
        async def reply(auth, **options):
            self.files[self.a['file']]['auth']['accessToken'] = 'new-token'
            return True, [{'id': 'stale-chat'}]
        self.fetch.side_effect = reply
        out = await modelcatalog.catalog('cn', force=True)
        self.assertNotIn('stale-chat', {m['id'] for m in out['models']})

    async def test_account_replaced_before_alternate_probe_sends_nothing_else(self):
        self.a.update(realm='global', domain='workbuddy.ai')
        self.files[self.a['file']] = self.raw(self.a)
        self.fetch.side_effect = self.real_fetch
        paths = []

        def reply(req):
            paths.append(req.url.path)
            self.files[self.a['file']]['auth']['accessToken'] = 'local-replacement'
            return httpx.Response(404)

        with mock.patch.object(realm, 'global_enabled', return_value=True), \
                mock.patch.object(tencent, '_hdr', return_value={}), \
                mock.patch.object(tencent, 'chat_base', return_value='https://offline.invalid'), \
                mock.patch.object(tencent, '_account_http_client',
                                  side_effect=lambda *_: httpx.AsyncClient(transport=httpx.MockTransport(reply))):
            out = await modelcatalog.catalog('global')
        self.assertEqual(paths, ['/v2/enterprises/personal/models'])
        self.assertEqual(out['source'], 'none')
        self.upstream.assert_not_called()

    async def test_invalidated_inflight_result_cannot_replace_current_generation(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def reply(auth, **options):
            if not entered.is_set():
                entered.set()
                await release.wait()
                return True, [{'id': 'stale-chat'}]
            return True, [{'id': 'current-chat'}]

        self.fetch.side_effect = reply
        pending = asyncio.create_task(modelcatalog.catalog('cn'))
        await asyncio.wait_for(entered.wait(), 1)
        modelcatalog.invalidate('cn')
        try:
            current = await asyncio.wait_for(modelcatalog.catalog('cn'), 1)
        finally:
            release.set()
            stale = await pending
        self.assertIn('current-chat', {m['id'] for m in current['models']})
        self.assertNotIn('stale-chat', {m['id'] for m in stale['models']})
        self.assertIn('current-chat', modelcatalog.cached_ids('cn', chat_only=True))

    async def test_denied_requests_never_try_next_account_or_gateway(self):
        self.rows.append(self.b)
        for status, signal in ((401, 'session_dead'), (403, ''), (429, ''), (503, '')):
            with self.subTest(status=status):
                modelcatalog.invalidate()
                self.fetch.reset_mock()
                self.upstream.reset_mock()

                async def failed(auth, **options):
                    if options.get('on_failure'):
                        options['on_failure'](status, signal, 420)
                    return False, 'private upstream details'

                self.fetch.side_effect = failed
                now = time.time()
                with mock.patch.object(modelcatalog.time, 'time', return_value=now):
                    out = await modelcatalog.catalog('cn', force=True)
                with mock.patch.object(modelcatalog.time, 'time', return_value=now + 150):
                    await modelcatalog.catalog('cn', force=True)
                self.assertNotIn('private upstream details', str(out))
                self.fetch.assert_awaited_once()
                self.upstream.assert_not_called()

    async def test_unavailable_edition_does_not_fetch_or_serve_cached_global(self):
        modelcatalog._slot('global').update(at=time.time(), ttl=300, payload=_cat('obsolete'))
        with mock.patch.object(realm, 'global_enabled', return_value=False):
            self.assertFalse((await modelcatalog.catalog('global'))['models'])
            self.assertFalse((await modelcatalog.catalog('global', force=True))['models'])
            self.assertIsNone(modelcatalog.cached_ids('global'))
        self.fetch.assert_not_called()
        self.upstream.assert_not_called()

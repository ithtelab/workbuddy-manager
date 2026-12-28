"""关闭国际版时，凭证、历史和账号池状态必须保留在原版。"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from server import config
from server.routers import accounts
from server.services import accountrisk, credits, globalinit, realm, renew, tencent, wb2api


class RealmIsolationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.group = {'id': 12, 'name': 'fixture', 'enabled': True, 'base_url': 'http://127.0.0.1:1'}
        self.intl = {'account': {'uid': 'abroad'}, 'realm': 'global',
                     'auth': {'accessToken': 'demo-a', 'refreshToken': 'demo-b'}}
        self.path = self.base / 'workbuddy-a.json'
        self.path.write_text(json.dumps(self.intl), encoding='utf-8')
        self.toggle = self.enterContext(mock.patch.object(realm, 'global_enabled', return_value=False))
        self.outbound = self.enterContext(mock.patch.object(config, 'http_client', side_effect=AssertionError))
        self.enterContext(mock.patch.object(accounts, '_group', return_value=self.group))
        self.enterContext(mock.patch.object(accounts, '_require_dir', return_value=self.base))
        self.enterContext(mock.patch.object(accounts, '_group_dir', return_value=self.base))
        self.enterContext(mock.patch.object(accounts.upstreamsvc, 'uses_local_group_pool', return_value=True))
        self.enterContext(mock.patch.object(wb2api, '_session_dead_cached', return_value=set()))
        self.enterContext(mock.patch.object(credits, 'billing_restricted', return_value=False))

    def tearDown(self):
        self.outbound.assert_not_called()

    async def test_outbound_guards_cover_all_auth_shapes(self):
        for raw in (self.intl, {'access_token': 'demo-a', 'refresh_token': 'demo-b', 'uid': 'abroad',
                                'domain': 'eu.workbuddy.ai'},
                    {**self.intl, 'realm': 'cn', 'domain': 'www.workbuddy.ai'},
                    {**self.intl, 'realm': 'cn', 'domain': 'https://untrusted.invalid'},
                    {**self.intl, 'realm': 'global', 'auth': {**self.intl['auth'], 'realm': 'cn'}}):
            with self.subTest(fields=tuple(raw)):
                auth = accounts._auth_dict(raw, self.base)
                self.assertIsNone(realm.routable_realm(raw))
                self.assertIsNone(realm.routable_realm(auth))
                self.assertIsNone(realm.routable_realm(globalinit.auth_dict_from_raw(raw)))
                self.assertFalse((await tencent.refresh_token(renew._account_payload(raw)))[0])
                self.assertFalse((await tencent.fetch_credits(auth))[0])
                self.assertFalse((await tencent.fetch_models(auth))[0])
                self.assertFalse((await tencent.probe_account(auth))[0])
                self.assertFalse((await tencent.registration_status(auth))[0])
                self.assertFalse((await tencent.init_global_account(auth))['ok'])
                self.assertFalse((await tencent.compensation_status(auth))[0])
                self.assertEqual((await tencent.claim_compensation(auth))[0], 'skipped')
                for requested in ('cn', 'global'):
                    self.assertFalse((await tencent.checkin_status(auth, requested))['ok'])
                    self.assertEqual((await tencent.checkin(auth, requested))[0], -2)
                with self.assertRaises(ValueError):
                    tencent.build_chat_headers_for_account(auth)

    async def test_login_and_inflight_status_do_not_outlive_disable(self):
        with self.assertRaises(RuntimeError):
            await tencent.start_login('global')
        with mock.patch.dict(tencent._state_cache, {'state': (time.time(), 'global', '')}):
            self.assertEqual((await tencent.poll_login('state'))['status'], 'invalid')
        self.toggle.return_value = True
        auth = accounts._auth_dict(self.intl, self.base)

        async def checking(*args):
            self.toggle.return_value = False
            return False

        client = mock.MagicMock()
        with mock.patch.object(accountrisk, 'paused', side_effect=checking), self.assertRaises(RuntimeError):
            async with tencent._risk_checked_client(client, auth):
                self.fail('disabled during status check')
        client.__aenter__.assert_not_awaited()

    def test_preserve_native_realm_manual_disable_wait_and_recovery(self):
        rows = wb2api.list_auth_accounts(self.base)
        row = rows[0]
        self.assertEqual(row['realm'], 'global')
        self.assertFalse(row['checkin_supported'])
        self.assertTrue(row['realm_unavailable'])
        remote = {'uid': 'abroad', 'manual_disabled': True, 'cooling': True,
                  'cool_remaining_sec': 133, 'credits': 11, 'realm_unavailable': True}
        with mock.patch.object(wb2api, '_session_dead_cached', return_value={'abroad'}):
            wb2api.merge_pool_status(rows, {'accounts': [remote]}, self.base)
        self.assertFalse(row['needs_relogin'])
        self.assertIsNone(row['credits'])
        self.assertEqual(row['invalid_reason_code'], 'realm_unavailable')
        self.assertTrue(row['manual_disabled'])
        self.assertEqual(row['cool_remaining_sec'], 133)
        self.toggle.return_value = True
        wb2api.merge_pool_status(rows, {'accounts': [remote]}, self.base)
        self.assertTrue(row['realm_unavailable'])
        remote.pop('realm_unavailable')
        wb2api.merge_pool_status(rows, {'accounts': [remote]}, self.base)
        self.assertFalse(row['realm_unavailable'])
        self.assertTrue(row['checkin_supported'])
        self.assertFalse(row.get('invalid_reason'))
        self.assertEqual(row['credits'], 11)
        self.assertTrue(row['manual_disabled'])
        self.assertEqual(row['cool_remaining_sec'], 133)
        self.assertEqual(json.loads(self.path.read_text('utf-8')), self.intl)

    async def test_mixed_group_and_flat_enterprise(self):
        doc = {'access_token': 'local-at', 'refresh_token': 'local-rt', 'uid': 'local',
               'enterprise_id': 'org', 'expires_at': 1999999999}
        (self.base / 'workbuddy-b.json').write_text(json.dumps(doc), encoding='utf-8')
        rows = wb2api.list_auth_accounts(self.base)
        self.assertEqual(rows[1]['enterprise_id'], 'org')
        self.assertFalse(rows[1]['checkin_supported'])
        self.assertEqual(accounts._auth_dict(doc)['expires_at'], doc['expires_at'])
        with mock.patch.object(credits, 'get_credits', return_value=(True, 50, '', False, 0, [])) as fetch:
            result = await accounts.refresh_all_credits(True, 12, None, {'role': 'admin'})
        self.assertEqual((result['credits'], result['skipped']), ({'local': 50}, 1))
        self.assertEqual(fetch.await_args.args[0]['enterprise_id'], 'org')
        with mock.patch.object(accounts, '_refresh_one_token',
                               return_value={'ok': True, 'uid': 'local', 'nickname': '', 'message': ''}) as refresh:
            result = await accounts.refresh_all_tokens(12, {})
            refresh.assert_awaited_once_with('workbuddy-b.json', self.base)
        self.assertEqual((result['total'], result['skipped']), (1, 1))
        with mock.patch.object(renew, '_iter_accounts', return_value=[(self.base, rows[0])]), \
                mock.patch.object(renew, 'refresh_and_save') as refresh:
            stats = await renew.refresh_all(force=True)
        refresh.assert_not_awaited()
        self.assertEqual((stats['checked'], stats['skipped']), (0, 1))
        with mock.patch.object(accounts.grouppool, 'group_pool_status', return_value={}), \
                mock.patch.object(accounts.db, 'checkin_done_since', return_value={}), \
                mock.patch.object(accounts.db, 'add_checkin_log'), mock.patch.object(tencent, 'checkin') as checkin:
            summary = await accounts.checkin_all(12, {})
        self.assertEqual(summary['total'], 0)
        checkin.assert_not_awaited()

    async def test_remote_can_pause_global_without_changing_local_config(self):
        self.toggle.return_value = True
        status = {'accounts': [{'uid': 'abroad', 'realm_unavailable': True}]}
        with mock.patch.object(accounts.grouppool, 'group_pool_status', return_value=status), \
                mock.patch.object(credits, 'get_credits') as fetch:
            result = await accounts.refresh_all_credits(False, 12, None, {})
        fetch.assert_not_awaited()
        self.assertEqual((result['total'], result['skipped']), (0, 1))

    async def test_compensation_respects_status_and_identity_changes(self):
        raw = {**self.intl, 'realm': 'cn'}
        self.path.write_text(json.dumps(raw), encoding='utf-8')
        with mock.patch.object(tencent, 'claim_compensation') as claim:
            for reply in [(False, {}, 'HTTP 429'), (True, {}, ''), (True, {'claimed': 0}, '')]:
                with mock.patch.object(tencent, 'compensation_status', return_value=reply):
                    await accounts.claim_compensation_all(12, {})

            async def changed(*args):
                self.path.write_text(json.dumps(self.intl), encoding='utf-8')
                return True, {'claimed': False}, ''

            with mock.patch.object(tencent, 'compensation_status', side_effect=changed) as status:
                await accounts.claim_compensation_all(12, {})
                status.assert_awaited_once()
            claim.assert_not_awaited()

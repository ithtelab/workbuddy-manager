"""旧的账单与续期失败属于当时的凭证，其他进程写入的新会话不能继承。"""
from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from server import config, db, upstreamsvc
from server.routers import accounts
from server.services import accountcache, credits, realm, renew, tencent, wb2api


class CreditSessionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.other = self.root / 'other'
        self.other.mkdir()
        self.filename = 'workbuddy-private-name.json'
        self.path = self.root / self.filename
        self.expires = int(time.time()) + 7200
        self.doc = {
            'account': {'uid': 'same', 'enterpriseId': 'private-org'},
            'auth': {'accessToken': 'old-access', 'refreshToken': 'old-refresh',
                     'realm': 'cn', 'expiresAt': self.expires},
            'device_token': 'private-device',
        }
        self.write()
        self.settings = {}
        self.enterContext(mock.patch.object(config, 'AUTH_DIR', self.root))
        self.enterContext(mock.patch.object(upstreamsvc, 'list_upstreams', return_value=[
            {'id': 1, 'auth_dir': str(self.root)}, {'id': 2, 'auth_dir': str(self.other)},
        ]))
        self.enterContext(mock.patch.object(db, 'get_setting', side_effect=self.settings.get))
        self.enterContext(mock.patch.object(db, 'set_setting', side_effect=self.settings.__setitem__))
        self.enterContext(mock.patch.object(credits, '_cache', {}))
        self.enterContext(mock.patch.object(credits, '_pending_checks', {}))
        self.enterContext(mock.patch.object(credits, '_restrictions', {}))
        self.enterContext(mock.patch.object(credits, '_waits', {}))
        self.enterContext(mock.patch.object(wb2api, '_SESSION_DEAD_CACHE', {'at': 0, 'set': set()}))
        self.enterContext(mock.patch.object(accountcache, '_cache', {}))
        self.enterContext(mock.patch.object(realm, 'global_enabled', return_value=True))
        self.fetch = self.enterContext(mock.patch.object(
            tencent, 'fetch_credits', return_value=(False, None, '查询失败 code=12153', [])))

    def write(self):
        self.path.write_text(json.dumps(self.doc), encoding='utf-8')

    def auth(self, directory=None):
        directory = directory or self.root
        raw = wb2api.read_account_file_any(self.filename, directory)
        return {**accounts._auth_dict(raw, directory), '_credit_file': self.filename}

    async def query(self, directory=None):
        return await credits.get_credits(self.auth(directory), force=True, record=False)

    def marked(self):
        return wb2api.merge_pool_status(wb2api.list_auth_accounts(self.root), {}, self.root)[0]['needs_relogin']

    async def test_external_refresh_invalidates_confirmed_warning_even_when_list_was_cached(self):
        await self.query()
        await self.query()
        self.assertTrue(self.marked())
        self.assertTrue(credits.session_dead_since(all_scopes=True))
        self.doc['auth']['accessToken'] = 'new-access'
        self.write()
        self.assertFalse(self.marked())
        self.assertFalse(credits.session_dead_since(all_scopes=True))
        await self.query()
        self.assertFalse(self.marked())
        await self.query()
        self.assertTrue(self.marked())
        for private in ('private-org', 'private-device', 'new-access', 'old-access', 'old-refresh',
                        self.filename, self.root.name):
            self.assertNotIn(private, repr(self.settings))

    async def test_pending_failures_do_not_span_credential_generations(self):
        for changed in ('refresh', 'time', 'device', 'enterprise', 'realm'):
            with self.subTest(changed):
                credits.clear_session_dead('same', self.root)
                await self.query()
                if changed == 'refresh':
                    self.doc['auth']['refreshToken'] = 'rotated-only'
                elif changed == 'time':
                    self.doc['refresh_succeeded_at'] = int(time.time())
                    self.doc['auth']['expiresAt'] += 600
                elif changed == 'device':
                    self.doc['device_token'] = 'new-device'
                elif changed == 'enterprise':
                    self.doc['account']['enterpriseId'] = ''
                else:
                    self.doc['auth']['realm'] = 'global'
                self.write()
                await self.query()
                self.assertFalse(credits.session_dead_uids(self.root))
                await self.query()
                self.assertEqual({'same'}, credits.session_dead_uids(self.root))

    async def test_confirmed_refresh_rejection_survives_rename_but_not_external_rotation(self):
        with mock.patch.object(tencent, 'refresh_token',
                               return_value=(False, '会话失效', {'session_rejected': True})):
            for _ in range(2):
                result = await renew.refresh_and_save(self.filename, self.root,
                                                      renew._account_payload(self.doc, self.root))
                self.assertFalse(result[0])
        self.assertTrue(self.marked())
        self.path = self.path.rename(self.path.with_suffix('.json.disabled'))
        self.doc.update(weight=44, nickname='renamed')
        self.doc['auth']['expiresAt'] *= 1000
        self.write()
        self.assertTrue(self.marked())
        self.doc['auth']['refreshToken'] = 'rotated-externally'
        self.write()
        self.assertFalse(self.marked())

    async def test_inflight_refresh_only_rotation_discards_late_billing_and_does_not_hit_old_cache(self):
        old = self.auth()
        self.fetch.return_value = (True, 123, 'ok', [])
        await self.query()
        started, finish = asyncio.Event(), asyncio.Event()

        async def delayed(_):
            started.set()
            await finish.wait()
            return False, None, '查询失败 code=401', []

        self.fetch.side_effect = delayed
        pending = asyncio.create_task(self.query())
        await asyncio.wait_for(started.wait(), timeout=2)
        self.doc['auth']['refreshToken'] = 'replacement'
        self.write()
        finish.set()
        self.assertNotIn('401', (await pending)[2])
        self.assertFalse(credits._session_dead_raw())
        self.fetch.side_effect = None
        self.fetch.return_value = (True, 456, 'ok', [])
        self.assertEqual((await credits.get_credits(self.auth(), record=False))[1:4], (456, 'ok', False))
        self.doc['auth']['accessToken'] = 'latest'
        self.write()
        self.assertFalse((await credits.get_credits(old, record=False))[0])
        self.assertEqual(self.fetch.await_count, 3)

    async def test_stale_credential_cannot_reuse_cached_balance_or_start_a_query(self):
        self.fetch.return_value = (True, 123, 'ok', [])
        auth = self.auth()
        await self.query()
        self.doc['auth']['accessToken'] = 'replacement'
        self.write()
        for force in (False, True):
            stale = await credits.get_credits(auth, force=force, record=False)
            self.assertFalse(stale[0] or stale[3])
        self.fetch.assert_awaited_once()

    async def test_other_group_and_explicit_policy_are_independent_of_changed_session(self):
        (self.other / self.filename).write_bytes(self.path.read_bytes())
        for directory in (self.root, self.other):
            await self.query(directory)
            await self.query(directory)
        self.assertEqual(2, len(credits.session_dead_since(all_scopes=True)))
        self.doc['auth']['accessToken'] = 'replacement'
        self.write()
        self.assertEqual(1, len(credits.session_dead_since(all_scopes=True)))
        self.assertEqual({'same'}, credits.session_dead_uids(self.other))
        self.fetch.return_value = False, None, '查询失败 account_restricted', []
        await self.query()
        row = {'uid': 'same', 'file': self.filename}
        self.assertTrue(credits.billing_restricted(row, self.root))
        self.doc['auth']['refreshToken'] = 'new-refresh'
        self.write()
        self.assertFalse(credits.billing_restricted(row, self.root))
        status = {'accounts': [{'uid': 'same', 'disabled': True,
                                'disabled_reason': 'account restricted by upstream (policy restriction)'}]}
        self.assertEqual(wb2api.merge_pool_status([row], status, self.root)[0]['auth_status'],
                         'account_restricted')

    async def test_old_restriction_does_not_mute_another_sessions_confirmed_warning(self):
        self.fetch.return_value = False, None, '查询失败 account_restricted', []
        await self.query()
        self.doc['auth']['refreshToken'] = 'new-refresh'
        self.write()
        self.fetch.return_value = False, None, '查询失败 code=12153', []
        await self.query()
        await self.query()
        self.assertTrue(self.marked())
        self.assertTrue(credits.session_dead_since(all_scopes=True))

    async def test_io_failure_preserves_the_record_until_the_file_can_be_verified(self):
        await self.query()
        await self.query()
        mark = self.settings[credits._SESSION_DEAD_KEY]
        with mock.patch.object(wb2api, 'read_account_file_any', side_effect=PermissionError('busy')):
            self.assertFalse(credits.session_dead_since(all_scopes=True))
        self.assertEqual(self.settings[credits._SESSION_DEAD_KEY], mark)
        self.assertEqual({'same'}, credits.session_dead_uids(self.root))

    async def test_flat_legacy_credential_is_accepted_and_millisecond_expiry_is_respected(self):
        self.doc = {'uid': 'same', 'access_token': 'flat', 'expires_at': (int(time.time()) - 1) * 1000}
        self.write()
        self.assertTrue(credits.credit_file_current(self.auth()))
        self.assertTrue(credits._locally_expired(self.doc))
        await self.query()
        await self.query()
        self.assertFalse(credits.session_dead_uids(self.root))

    async def batch(self):
        with mock.patch.object(accounts.accountrisk, 'batch_status', return_value={'connected': False}), \
                mock.patch.object(accounts, '_group', return_value={
                'id': 1, 'auth_dir': str(self.root), 'base_url': 'http://127.0.0.1:1'}):
            return await accounts.refresh_all_credits(force=True, upstream_id=1, user={'role': 'admin'})

    async def test_batch_meta_matches_current_account_and_never_exposes_the_session(self):
        expected = wb2api.account_revision(self.path)
        self.assertTrue(expected)
        reply = await self.batch()
        self.assertEqual(reply['meta']['same']['account_revision'], expected)
        mark = next(iter(credits._session_dead_raw().values()))
        self.assertNotIn(mark['session'], repr(reply))
        with mock.patch.object(wb2api, 'read_account_file', side_effect=PermissionError('busy')):
            reply = await self.batch()
        self.assertEqual(reply['meta']['same']['account_revision'], '')
        self.assertNotIn('busy', repr(reply))

    async def test_batch_cannot_attach_old_restriction_to_a_new_account_revision(self):
        second = self.root / 'workbuddy-second.json'
        second.write_text(json.dumps({'account': {'uid': 'second'},
                                      'auth': {'accessToken': 'other-token', 'realm': 'cn'}}), encoding='utf8')

        async def delayed_peer(auth, **kwargs):
            if auth['uid'] == 'same':
                return False, None, '查询失败 account_restricted', False, None, []
            self.doc['auth']['accessToken'] = 'replacement-with-longer-token'
            self.write()
            return True, 1, 'ok', False, None, []

        with mock.patch.object(config, 'CREDITS_CONCURRENCY', 1), \
                mock.patch.object(credits, 'get_credits', side_effect=delayed_peer):
            result = await self.batch()
        self.assertFalse(result['meta']['same']['account_revision'])
        self.assertNotIn('auth_status', result['meta']['same'])
        self.assertNotIn('account_restricted', repr(result))
        self.assertEqual(result['meta']['second']['account_revision'], wb2api.account_revision(second))

"""旧版账号的兼容别名不能覆盖较新凭证，也不能把不同身份拼成一次续期。"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from server.routers import accounts
from server.services import creditreserve, grouppool, renew, tencent, wb2api


class StoredAccountAliasesTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = self.base / 'workbuddy-fixture.json'
        self.now = int(time.time())
        self.doc = {
            'account': {'uid': 'fixture-identity', 'enterpriseId': 'org'},
            'auth': {'accessToken': 'current-at', 'refreshToken': 'current-rt',
                     'realm': 'cn', 'expiresAt': self.now + 3600},
            'refresh_succeeded_at': self.now - 60,
            'weight': 3, 'extra': {'access_token': 'unrelated-extension'},
        }

    def write(self, raw):
        data = json.dumps(raw).encode()
        self.file.write_bytes(data)
        return data

    def read(self):
        return wb2api.read_account_file(self.file.name, self.base)

    def test_existing_aliases_and_only_existing_aliases_follow_rotation(self):
        self.doc.update(uid='fixture-identity', refreshSucceededAt=(self.now - 60) * 1000,
                        expiresIn=3660, expires_at=0, access_token='current-at')
        self.doc['account'].update(enterprise_id='org', refresh_token='current-rt')
        self.doc['auth'].update(expires_at=str((self.now + 3600) * 1000),
                                access_token='current-at', refresh_token='current-rt')
        self.write(self.doc)
        fields = {'access_token': 'next-at', 'refresh_token': 'next-rt',
                  'expires_at': self.now + 7200, 'refresh_succeeded_at': self.now}
        tencent.update_auth_tokens(self.file.name, fields, self.base,
                                   expected=renew._account_payload(self.read(), self.base))
        saved = self.read()
        self.assertEqual(saved['auth']['access_token'], 'next-at')
        self.assertEqual(saved['account']['refresh_token'], 'next-rt')
        self.assertEqual(saved['auth']['expires_at'], self.now + 7200)
        self.assertEqual(saved['refreshSucceededAt'], self.now)
        self.assertEqual(saved['expiresIn'], 7200)
        self.assertNotIn('refreshToken', saved)
        self.assertNotIn('access_token', saved['account'])
        self.assertEqual(saved['extra'], self.doc['extra'])
        self.assertEqual(saved['weight'], 3)
        imported = accounts._uploaded_account(saved, self.file.name)
        self.assertEqual({k: imported[k] for k in fields}, fields)

    def test_provably_older_mirror_is_repaired_only_on_next_success(self):
        self.doc['auth']['expiresAt'] = self.now - 5  # 最新 AT 已自然到期，仍可用本代 RT 续期。
        for clock in ({'refreshSucceededAt': self.now - 300}, {'expires_at': self.now - 70}):
            raw = {**self.doc, **clock, 'access_token': 'older-at', 'refresh_token': 'older-rt'}
            before = self.write(raw)
            with self.assertRaises(ValueError):
                accounts._uploaded_account(creditreserve.load_account_json(before, upload=True), self.file.name)
            payload = renew._account_payload(self.read(), self.base)
            account, = grouppool._load_group_accounts(self.base)
            for item in (payload, account):
                self.assertEqual((item['access_token'], item['refresh_token']), ('current-at', 'current-rt'))
            self.assertEqual(self.file.read_bytes(), before)
            # 服务端没有换 RT。若遗留 RT 未同步，下次读取就会出现无法判断先后的冲突。
            tencent.update_auth_tokens(self.file.name, {'access_token': 'next-at', 'expires_at': 0,
                                                        'refresh_succeeded_at': self.now},
                                       self.base, expected=payload)
            saved = self.read()
            self.assertEqual(saved['access_token'], 'next-at')
            self.assertEqual(saved['refresh_token'], 'current-rt')
            self.assertEqual(accounts._uploaded_account(saved, self.file.name)['expires_at'], 0)

    def test_flat_legacy_refresh_stamp_is_repaired_only_without_credential_conflicts(self):
        # v2.16.0 扁平续期已同步双令牌，但没有更新旧 refreshSucceededAt。
        raw = {**self.doc['account'], **self.doc['auth'],
               'refresh_succeeded_at': self.now - 60, 'refreshSucceededAt': self.now - 300}
        for change in ({'access_token': 'other-at'}, {'refresh_token': 'other-rt'},
                       {'expires_at': self.now - 300}, {'refreshSucceededAt': self.now - 10}):
            before = self.write({**raw, **change})
            with self.assertRaises(ValueError):
                self.read()
            self.assertEqual(self.file.read_bytes(), before)
        before = self.write(raw)
        payload = renew._account_payload(self.read(), self.base)
        self.assertEqual(self.file.read_bytes(), before)
        tencent.update_auth_tokens(self.file.name, {'access_token': 'next-at', 'expires_at': self.now + 7200,
                                                    'refresh_succeeded_at': self.now},
                                   self.base, expected=payload)
        saved = self.read()
        self.assertEqual(saved['refreshSucceededAt'], self.now)
        self.assertEqual(saved['refreshToken'], 'current-rt')
        self.assertNotIn('auth', saved)
        self.assertEqual(accounts._uploaded_account(saved, self.file.name)['access_token'], 'next-at')

    async def test_ambiguous_or_newer_aliases_are_not_used_or_rewritten(self):
        send = self.enterContext(mock.patch.object(tencent, 'refresh_token'))
        payload = renew._account_payload(self.doc, self.base)
        older = self.now - 300
        for change in (
            {'access_token': 'private-at'}, {'refreshToken': 'private-rt'},
            {'expires_at': self.now + 3601}, {'refreshSucceededAt': self.now - 1},
            {'uid': 'different-user', 'refreshSucceededAt': older},
            {'enterprise_id': 'different-org', 'refreshSucceededAt': older},
            {'realm': 'global', 'refreshSucceededAt': older, 'refresh_token': 'private-rt'},
            {'refreshSucceededAt': older, 'expires_at': self.now + 8000, 'access_token': 'private-at'},
            {'refreshSucceededAt': self.now - 60, 'refresh_token': 'private-rt'},
        ):
            with self.subTest(keys=tuple(change)):
                before = self.write({**self.doc, **change})
                with self.assertRaises(ValueError) as caught:
                    self.read()
                self.assertNotIn('private', str(caught.exception))
                self.assertNotIn('fixture-identity', str(caught.exception))
                self.assertEqual(grouppool._load_group_accounts(self.base), [])
                result = await renew.refresh_and_save(self.file.name, self.base, payload)
                self.assertFalse(result[0])
                self.assertEqual(self.file.read_bytes(), before)
        send.assert_not_awaited()

    def test_refresh_token_only_preserves_unrelated_time_and_extension_fields(self):
        self.doc.update(expiresIn=3660, refresh_token='current-rt')
        self.doc['auth']['refresh_token'] = 'current-rt'
        self.write(self.doc)
        tencent.update_auth_tokens(self.file.name, {'refresh_token': 'rotated'}, self.base)
        self.doc['refresh_token'] = 'rotated'
        self.doc['auth'].update(refreshToken='rotated', refresh_token='rotated')
        self.assertEqual(self.read(), self.doc)

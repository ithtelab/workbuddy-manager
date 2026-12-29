"""#440 账单请求有路由错误、过期回执或限流时，不给账号累计重登次数。"""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from server import config, db
from server.services import accountcache, credits, renew, tencent, wb2api


class BillingReauthTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(config, 'AUTH_DIR', folder))
        self.settings = {}
        self.enterContext(patch.object(db, 'get_setting', side_effect=self.settings.get))
        self.enterContext(patch.object(db, 'set_setting', side_effect=self.settings.__setitem__))
        for name in ('_cache', '_pending_checks', '_restrictions', '_waits'):
            self.enterContext(patch.object(credits, name, {}))
        self.enterContext(patch.object(accountcache, '_cache', {}))
        self.enterContext(patch.object(wb2api, '_SESSION_DEAD_CACHE', {'at': 0, 'set': set()}))
        self.now = int(time.time())
        self.expires = self.now + 3600
        self.enterContext(patch.object(time, 'time', side_effect=lambda: self.now))
        self.calls = 0
        self.enterContext(patch.object(tencent, '_account_http_client', side_effect=lambda *_:
                                       httpx.AsyncClient(transport=httpx.MockTransport(self.reply))))

    def reply(self, request):
        self.calls += 1
        return self.response()

    async def query(self, uid, enterprise=''):
        auth = {'uid': uid, 'realm': 'cn', 'access_token': 'fixture', 'enterprise_id': enterprise,
                'expires_at': self.expires}
        result = await credits.get_credits(auth, force=True, record=False)
        self.assertNotIn('private-fixture', result[2])
        return result

    async def test_transport_errors_do_not_confirm_stale_body(self):
        for enterprise in ('', 'org'):
            for status in (302, 404, 405, 408, 429, 503):
                with self.subTest(enterprise=enterprise, status=status):
                    uid = f'u-{enterprise}-{status}'
                    self.response = lambda: httpx.Response(status, json={'code': 12153, 'msg': 'private-fixture'})
                    for _ in range(2):
                        result = await self.query(uid, enterprise)
                        self.assertFalse(result[0])
                        self.assertIn(f'code={status}', result[2])
                        self.now += 90
                    self.assertNotIn(uid, credits.session_dead_uids())

    async def test_cached_reply_cannot_confirm_or_clear_a_warning(self):
        for enterprise in ('', 'org'):
            with self.subTest(enterprise=enterprise):
                uid = 'cached-' + enterprise
                self.response = lambda: httpx.Response(401, headers={'Age': '99'}, json={'code': 12153})
                for _ in range(2):
                    self.assertFalse((await self.query(uid, enterprise))[0])
                self.assertNotIn(uid, credits.session_dead_uids())
                self.response = lambda: httpx.Response(401, json={'code': 12153})
                for _ in range(2):
                    self.assertFalse((await self.query(uid, enterprise))[0])
                self.assertIn(uid, credits.session_dead_uids())
                data = {'limitNum': 70, 'credit': 10} if enterprise else {'Accounts': [{'CapacityRemain': 60}]}
                self.response = lambda: httpx.Response(200, headers={'Age': '99'}, json={'code': 0, 'data': data})
                self.assertFalse((await self.query(uid, enterprise))[0])
                self.assertIn(uid, credits.session_dead_uids())
                self.response = lambda: httpx.Response(200, headers={'Age': '0'}, json={'code': 0, 'data': data})
                self.assertEqual((await self.query(uid, enterprise))[:2], (True, 60))
                self.assertNotIn(uid, credits.session_dead_uids())

    async def test_billing_throttle_cannot_upgrade_to_relogin(self):
        for i, (code, body) in enumerate((
            (429, {'code': 429}),
            (6020, {'code': 6020}),
            (429, {'error': {'code': '429'}}),
            (6020, {'errCode': 6020}),
            (429, {'code': 401, 'data': {'error_code': 429}}),
            (429, {'code': 429, 'error': 'rate_limit_exceeded', 'metadata': {'code': 'invalid_token'}}),
        )):
            with self.subTest(body=body):
                uid = f'busy-{i}'
                self.response = lambda: httpx.Response(401, headers={'Retry-After': '70'}, json=body)
                before = self.calls
                for _ in range(2):
                    self.assertIn(f'code={code}', (await self.query(uid))[2])
                    self.now += 69
                    self.assertIn('1 秒后再查积分', (await self.query(uid))[2])
                    self.now += 1
                self.assertEqual(self.calls - before, 2)
                self.assertNotIn(uid, credits.session_dead_uids())

    async def test_discarded_reply_still_honors_wait_header(self):
        self.response = lambda: httpx.Response(
            401, headers={'Retry-After': '120'}, json={'code': 12153, 'msg': 'x' * (1 << 20)})
        self.assertFalse((await self.query('oversize'))[0])
        self.now += 117
        self.assertIn('3 秒后再查积分', (await self.query('oversize'))[2])
        self.assertEqual(self.calls, 1)
        self.assertFalse(credits._session_dead_raw())

    async def test_ambiguous_json_cannot_mark_a_session(self):
        for status in (200, 401):
            self.response = lambda: httpx.Response(status, content=b'{"code":429,"Code":401,"code":12153}')
            with self.subTest(status=status):
                for _ in range(2):
                    self.assertFalse((await self.query('conflict'))[0])
                self.assertFalse(credits._session_dead_raw())

    async def test_explicit_rejection_is_not_downgraded_to_throttle(self):
        for i, (signal, body) in enumerate((
            ('token_revoked', {'code': 429, 'externalRevocation': True}),
            ('session_dead', {'code': 12153, 'error': {'code': 429}}),
            ('account_restricted', {'code': 6020, 'error': {'code': 'account_restricted'}}),
            ('auth_rejected', {'code': 401, 'metadata': {'code': 429}}),
            ('auth_rejected', {'code': 429, 'error': {'code': 'auth_rejected'}}),
            ('auth_rejected', {'code': 429, 'error': 'invalid_token'}),
            ('auth_rejected', {'code': 6020, 'error': 'auth_rejected'}),
            ('auth_rejected', {'code': 429, 'error': ' UNAUTHORIZED '}),
            ('auth_rejected', {'code': 429, 'error': '401'}),
            ('auth_rejected', {'code': 6020, 'error': {'code': 401}}),
            ('auth_rejected', {'code': 429, 'extError': {'errCode': 'invalid_token'}}),
            ('auth_rejected', {'error': {'code': 6020, 'data': {'code': 'auth_rejected'}}}),
        )):
            with self.subTest(signal=signal, body=body):
                uid = f'explicit-{i}'
                self.response = lambda: httpx.Response(401, json=body)
                for _ in range(2):
                    self.assertIn(signal, (await self.query(uid))[2])
                    self.now += 61
                self.assertEqual(uid in credits.session_dead_uids(), signal != 'account_restricted')

    async def test_auth_challenge_and_billing_wait_are_both_preserved(self):
        for i, (code, enterprise) in enumerate(((429, ''), (6020, 'org'))):
            uid = f'challenge-{i}'
            headers = {'www-authenticate': 'Bearer error="invalid_token", realm="private-fixture"',
                       'Retry-After': '100'}
            self.response = lambda: httpx.Response(401, headers=headers, json={'code': code})
            before = self.calls
            for _ in range(2):
                self.assertIn('auth_rejected', (await self.query(uid, enterprise))[2])
                self.now += 97
                self.assertIn('3 秒后再查积分', (await self.query(uid, enterprise))[2])
                self.now += 3
            self.assertEqual(self.calls - before, 2)
            self.assertIn(uid, credits.session_dead_uids())

    async def test_timeout_then_real_denial_then_refresh_are_separate(self):
        folder = config.AUTH_DIR
        path = folder / 'workbuddy-example.json'
        doc = {'account': {'uid': 'example'}, 'auth': {
            'realm': 'cn', 'accessToken': 'first', 'refreshToken': 'sample', 'expiresAt': self.expires}}
        path.write_text(json.dumps(doc), encoding='utf-8')
        auth = {**renew._account_payload(doc, folder), '_credit_file': path.name}

        def marked():
            rows = wb2api.merge_pool_status(wb2api.list_auth_accounts(folder), {}, folder)
            return rows[0]['needs_relogin']

        for status, expected in ((408, False), (401, False), (401, True)):
            self.response = lambda: httpx.Response(status, json={'code': 401})
            self.assertFalse((await credits.get_credits(auth, force=True, record=False))[0])
            self.assertEqual(marked(), expected)
        doc['auth']['accessToken'] = 'refreshed'
        path.write_text(json.dumps(doc), encoding='utf-8')
        self.assertFalse(marked())
        self.assertEqual(self.calls, 3)

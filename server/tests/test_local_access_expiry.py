"""#440 服务早于本地到期时间判定 AT 失效。所有请求进入进程内模拟服务。"""
from __future__ import annotations

import asyncio
import json
import time
import unittest
from unittest import mock

import httpx

from server import db, upstreamsvc
from server.services import accountrisk, credits, grouppool, renew, tencent, upstreamerrors
from server.tests.test_issue510_group_key_routing import _sse_chat_bytes
from server.tests.test_local_single_account import SingleGroupFixture


class LocalAccessExpiryTest(SingleGroupFixture, unittest.IsolatedAsyncioTestCase):
    uid = 'aaa-long-uid'

    def setUp(self):
        super().setUp()
        self.now = int(time.time())
        self.clock = self.enterContext(mock.patch.object(grouppool.time, 'time', return_value=self.now))
        doc = json.loads(self.a.read_text(encoding='utf-8'))
        doc['auth'].update(expiresAt=self.now + 86400, refreshToken='test-refresh')
        self.a.write_text(json.dumps(doc), encoding='utf-8')
        self.enterContext(mock.patch.dict(renew._backoff, {}, clear=True))
        self.enterContext(mock.patch.object(credits, 'credentials_changed'))
        self.enterContext(mock.patch.object(accountrisk, 'note_refresh_success'))
        self.renewed = (True, 'ok', {'access_token': 'test-token-renewed',
                                     'refresh_token': 'rotated', 'expires_at': self.now + 3600})
        self.original_refresh = tencent.refresh_token
        self.refresh = self.enterContext(mock.patch.object(tencent, 'refresh_token', return_value=self.renewed))

        async def reply(request):
            if request.headers['authorization'] == 'Bearer test-token-renewed':
                return httpx.Response(200, content=_sse_chat_bytes())
            return httpx.Response(401, headers={'Retry-After': '129'}, json={'msg': 'access token expired'})

        self.behavior = reply

    def ordinary(self):
        self.b.unlink()
        self.group = upstreamsvc.update_upstream(self.group['id'], {'local_single_account': False})
        self.client = grouppool.GroupPoolClient(self.group)

    async def reject(self):
        result = await self.chat()
        self.assertEqual((result.status_code, result.json()['error']['code']), (503, 'token_expired'))
        self.assertEqual(result.headers['retry-after'], '129')
        self.assertEqual(self.calls, [self.uid])
        self.refresh.assert_not_awaited()

    async def recover(self):
        self.clock.return_value = self.now + 128
        blocked = await self.chat()
        self.assertEqual((blocked.status_code, blocked.headers['retry-after']), (503, '1'))
        self.refresh.assert_not_awaited()
        self.assertEqual(self.calls, [self.uid])
        self.clock.return_value = self.now + 130
        self.assertEqual((await self.chat()).status_code, 200)
        self.refresh.assert_awaited_once()
        self.assertEqual(self.refresh.await_args.args[0]['uid'], self.uid)
        self.assertEqual(self.calls, [self.uid, 'renewed'])

    async def test_normal_group_refreshes_only_on_a_new_request(self):
        self.ordinary()
        await self.reject()
        await self.recover()
        self.assertEqual(self.raw(), '{}')

    async def test_normal_group_does_not_replay_on_a_second_available_account(self):
        self.group = upstreamsvc.update_upstream(self.group['id'], {'local_single_account': False})
        self.client = grouppool.GroupPoolClient(self.group)
        await self.reject()
        self.clock.return_value = self.now + 130
        self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual(self.calls, [self.uid, 'renewed'])
        self.assertEqual(self.refresh.await_args.args[0]['uid'], self.uid)

    async def test_sse_refusal_then_http_refresh_and_new_chat_on_same_identity(self):
        exchanges = []

        async def endpoint(request):
            if request.url.path == '/v2/plugin/auth/token/refresh':
                exchanges.append((request.headers['x-user-id'], request.headers['x-refresh-token']))
                return httpx.Response(200, json={'data': {
                    'accessToken': 'test-token-renewed', 'refreshToken': 'rotated', 'expiresIn': 3600}})
            if request.headers['authorization'] == 'Bearer test-token-renewed':
                return httpx.Response(200, content=_sse_chat_bytes())
            event = json.dumps({'error': {'code': 'token_expired', 'message': 'access token expired'}})
            return httpx.Response(200, headers={'Retry-After': '129'}, content=f'data: {event}\n\n'.encode())

        self.behavior = endpoint
        self.refresh.side_effect = self.original_refresh
        await self.reject()
        self.clock.return_value = self.now + 130
        result = await self.chat()
        self.assertEqual(result.status_code, 200)
        self.assertEqual(exchanges, [(self.uid, 'test-refresh')])
        self.assertEqual(self.calls, [self.uid, self.uid, 'renewed'])
        saved = json.loads(self.a.read_text(encoding='utf-8'))['auth']
        self.assertEqual(saved['accessToken'], 'test-token-renewed')
        self.assertEqual(saved['refreshToken'], 'rotated')

    async def test_invalid_refresh_payload_leaves_expired_access_pending(self):
        await self.reject()
        self.clock.return_value = self.now + 130
        saved = self.a.read_bytes()

        async def malformed(request):
            return httpx.Response(200, json={'accessToken': 'test-token-renewed', 'expiresIn': False})

        self.behavior = malformed
        self.refresh.side_effect = self.original_refresh
        for _ in range(2):
            result = await self.chat()
            self.assertEqual(result.json()['error']['code'], 'auth_gateway_unavailable')
            self.assertGreater(int(result.headers['retry-after']), 0)
        self.assertEqual(self.a.read_bytes(), saved)
        self.assertIn('expired_access', self.raw())
        self.refresh.assert_awaited_once()
        self.assertEqual(self.calls, [self.uid, self.uid])

    async def test_fixed_group_honors_wait_and_recovers_after_restart(self):
        await self.reject()
        generation = json.loads(self.raw())['cn']['expired_access']
        self.assertRegex(generation, r'^[a-f0-9]{64}$')
        for private in ('test-refresh', 'test-token', self.uid, self.a.name):
            self.assertNotIn(private, self.raw())
        grouppool.reset_state()
        self.assertNotIn(generation, json.dumps(self.status()))
        await self.recover()
        self.assertNotIn('expired_access', self.raw())
        grouppool.reset_state()
        self.assertEqual((await self.chat()).status_code, 200)
        self.refresh.assert_awaited_once()

    async def test_new_login_is_not_refreshed_from_an_old_notice(self):
        await self.reject()
        doc = json.loads(self.a.read_text(encoding='utf-8'))
        doc['auth']['accessToken'] = 'test-token-renewed'
        self.a.write_text(json.dumps(doc), encoding='utf-8')
        grouppool.reset_state()
        self.clock.return_value = self.now + 130
        self.assertEqual((await self.chat()).status_code, 200)
        self.refresh.assert_not_awaited()
        self.assertNotIn('expired_access', self.raw())

    async def test_corrupt_expiry_marker_cannot_trigger_refresh_or_handoff(self):
        await self.reject()
        record = json.loads(self.raw())
        record['cn']['expired_access'] = 'private-marker'
        db.execute('UPDATE upstreams SET local_pin_state=? WHERE id=?', (json.dumps(record), self.group['id']))
        grouppool.reset_state()
        self.clock.return_value = self.now + 130
        self.assertEqual((await self.chat()).json()['error']['reason'], 'unavailable')
        self.refresh.assert_not_awaited()
        self.assertEqual(self.calls, [self.uid])

    async def test_rotating_only_refresh_token_does_not_reuse_expired_access(self):
        await self.reject()
        self.clock.return_value = self.now + 130
        self.refresh.return_value = True, 'ok', {'access_token': 'test-token-' + self.uid, 'refresh_token': 'rotated'}
        for _ in range(2):
            grouppool.reset_state()
            result = await self.chat()
            self.assertEqual(result.status_code, 503)
            self.assertGreater(int(result.headers['retry-after']), 0)
        self.assertEqual(self.calls, [self.uid])
        self.refresh.assert_awaited_once()
        doc = json.loads(self.a.read_text(encoding='utf-8'))
        self.assertEqual(doc['auth']['refreshToken'], 'rotated')
        self.assertNotIn('refresh_succeeded_at', doc)

    async def test_unmodified_local_expiry_is_not_a_fresh_lease(self):
        self.ordinary()
        await self.reject()
        self.clock.return_value = self.now + 130
        self.refresh.return_value = True, 'ok', {'access_token': 'test-token-' + self.uid,
                                                 'expires_at': self.now + 86400}
        self.assertEqual((await self.chat()).status_code, 503)
        self.assertEqual(self.calls, [self.uid])
        self.refresh.assert_awaited_once()

    async def test_only_refresh_token_changed_in_another_process_is_not_reusable_access(self):
        doc = json.loads(self.a.read_text(encoding='utf-8'))
        doc['refresh_succeeded_at'] = self.now - 100
        self.a.write_text(json.dumps(doc), encoding='utf-8')
        account = grouppool._parse_group_account(self.a, doc)
        account['_access_expired'] = True
        doc['auth']['refreshToken'] = 'rotated'
        self.a.write_text(json.dumps(doc), encoding='utf-8')
        self.assertFalse(await grouppool._try_refresh_account_token(account))
        self.refresh.assert_not_awaited()

    async def test_joining_a_scheduled_refresh_cannot_accept_an_expired_token_echo(self):
        await self.reject()
        self.clock.return_value = self.now + 130
        started, resume = asyncio.Event(), asyncio.Event()

        async def rotate_only(account):
            started.set()
            await resume.wait()
            return True, 'ok', {'access_token': account['access_token'], 'refresh_token': 'rotated'}

        self.refresh.side_effect = rotate_only
        doc = json.loads(self.a.read_text(encoding='utf-8'))
        account = renew._account_payload(doc, self.directory)
        pending = asyncio.create_task(renew.refresh_and_save(self.a.name, self.directory, account))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            caller = grouppool._parse_group_account(self.a, doc)
            caller['_access_expired'] = True
            asyncio.get_running_loop().call_soon(resume.set)
            self.assertFalse(await grouppool._try_refresh_account_token(caller))
        finally:
            resume.set()
            await pending
        self.refresh.assert_awaited_once()
        self.refresh.side_effect = None
        grouppool.reset_state()
        self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual(self.calls, [self.uid, 'renewed'])

    async def test_concurrent_new_requests_share_one_refresh(self):
        await self.reject()
        entered, resume = asyncio.Event(), asyncio.Event()

        async def renew_once(account):
            entered.set()
            await resume.wait()
            return self.renewed

        self.refresh.side_effect = renew_once
        self.clock.return_value = self.now + 130
        pending = [asyncio.create_task(self.chat(conv=str(i))) for i in range(2)]
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
        finally:
            resume.set()
            responses = await asyncio.gather(*pending)
        self.assertEqual([r.status_code for r in responses], [200, 200])
        self.refresh.assert_awaited_once()
        self.assertEqual(self.calls, [self.uid, 'renewed', 'renewed'])

    async def test_refresh_rejection_cannot_schedule_another_access_renewal(self):
        await self.reject()
        self.clock.return_value = self.now + 130

        async def expired_refresh(request):
            return httpx.Response(401, json={'msg': 'refresh token expired', 'requestId': 'private'})

        self.behavior = expired_refresh
        self.refresh.side_effect = self.original_refresh
        result = await self.chat()
        self.assertEqual(result.json()['error']['code'], 'token_expired')
        self.assertNotIn('expired_access', self.raw())
        self.assertNotIn('private', result.text)
        self.clock.return_value += 90
        grouppool.reset_state()
        self.assertEqual((await self.chat()).status_code, 503)
        self.assertEqual(self.calls, [self.uid, self.uid])
        self.refresh.assert_awaited_once()

    async def test_invalid_grant_after_early_expiry_does_not_dispatch_the_old_token(self):
        await self.reject()
        self.clock.return_value = self.now + 130
        self.refresh.return_value = False, 'private', {'auth_signal': 'session_dead', 'session_rejected': True}
        self.assertEqual((await self.chat()).json()['error']['code'], 'session_dead')
        self.clock.return_value += 90
        grouppool.reset_state()
        self.assertEqual((await self.chat()).status_code, 503)
        self.assertEqual(self.calls, [self.uid])
        self.refresh.assert_awaited_once()

    async def test_immediately_expired_replacement_does_not_start_a_refresh_loop(self):
        await self.reject()

        async def expired(request):
            return httpx.Response(401, json={'code': 'token_expired'})

        self.behavior = expired
        self.clock.return_value = self.now + 130
        for _ in range(3):
            grouppool.reset_state()
            self.assertEqual((await self.chat()).status_code, 503)
            self.clock.return_value += 90
        self.refresh.assert_awaited_once()
        self.assertEqual(self.calls, [self.uid, 'renewed'])
        self.assertEqual(self.status()['single_account']['cn']['state'], 'reauth')
        self.behavior = None
        grouppool.clear_local_relogin(self.group, self.uid)
        grouppool.reset_state()
        self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual(self.calls, [self.uid, 'renewed', 'renewed'])

    async def test_transient_refresh_failure_keeps_access_expiry_and_does_not_dispatch(self):
        await self.reject()
        self.clock.return_value = self.now + 130
        self.refresh.side_effect = httpx.ReadError('private-network')
        for _ in range(2):
            result = await self.chat()
            self.assertEqual(result.json()['error']['code'], 'auth_gateway_unavailable')
            self.assertGreater(int(result.headers['retry-after']), 0)
            self.assertNotIn('private-network', result.text)
        self.assertIn('expired_access', self.raw())
        self.refresh.assert_awaited_once()
        self.assertEqual(self.calls, [self.uid])

    async def test_slow_success_on_the_same_old_token_does_not_clear_the_expiry(self):
        entered, resume = asyncio.Event(), asyncio.Event()
        original = self.behavior

        async def slow(request):
            if not entered.is_set():
                entered.set()
                await resume.wait()
                return httpx.Response(200, content=_sse_chat_bytes())
            return await original(request)

        self.behavior = slow
        first = asyncio.create_task(self.chat())
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            self.assertEqual((await self.chat()).json()['error']['code'], 'token_expired')
            self.clock.return_value = self.now + 130
        finally:
            resume.set()
            result = await first
        self.assertEqual(result.status_code, 200)
        self.assertEqual((await self.chat()).status_code, 200)
        self.refresh.assert_awaited_once()
        self.assertEqual(self.calls, [self.uid, self.uid, 'renewed'])

    async def test_refresh_token_expired_on_the_chat_endpoint_cannot_trigger_a_refresh(self):
        async def denied(request):
            return httpx.Response(401, json={'msg': 'refresh token expired'})

        self.behavior = denied
        self.assertEqual((await self.chat()).status_code, 503)
        self.assertNotIn('expired_access', self.raw())
        self.clock.return_value = self.now + 130
        self.assertEqual((await self.chat()).status_code, 503)
        self.refresh.assert_not_awaited()
        self.assertEqual(self.calls, [self.uid, self.uid])


class AccessSignalTest(unittest.TestCase):
    def test_only_unambiguous_access_expiry_authorizes_renewal(self):
        for status, data, allowed in (
            (401, {'msg': 'access token expired'}, True),
            (401, {'msg': 'access token expired, please refresh'}, True),
            (401, {'msg': 'Access token has been expired.'}, True),
            (401, {'msg': 'token expired'}, True),
            (401, {'msg': '访问令牌已过期'}, True),
            (401, {'msg': '访问令牌已经过期'}, True),
            (401, {'msg': '存取權杖已過期'}, True),
            (200, {'error': {'code': 'token_expired'}}, True),
            (400, {'error': 'invalid_token', 'error_description': 'expired'}, True),
            (200, {'choices': [{'message': 'access token expired'}]}, False),
            (401, {'msg': 'refresh token expired'}, False),
            (401, {'msg': 'unknown if token expired'}, False),
            (401, {'msg': 'access token expired or invalid'}, False),
            (401, {'msg': 'access token expired?'}, False),
            (401, {'msg': 'access token expired, request illegal'}, False),
            (401, {'msg': 'access token expired, account banned'}, False),
            (401, {'msg': 'access token expired, too many requests'}, False),
            (401, {'msg': 'access token expired, invalid grant'}, False),
            (200, {'code': 'token_expired', 'success': True}, False),
            (401, {'msg': 'device token expired', 'code': 'token_expired'}, False),
            (401, {'msg': 'RT expired', 'code': 'token_expired'}, False),
            (401, {'msg': 'access token expired', 'code': ['invalid_grant']}, False),
            (401, {'msg': 'refreshToken has expired', 'code': 'token_expired'}, False),
            (401, {'code': 'token_expired', 'retry_policy': {'retry': False}}, False),
            (401, {'error': {'code': 'token_expired', 'retry_policy': {'retry': False}}}, False),
            (401, {'data': {'code': 'token_expired', 'retry_policy': {'retry': False}}}, False),
            (401, {'code': 'token_revoked', 'msg': 'access token expired'}, False),
            (401, {'code': 12153, 'msg': 'access token expired'}, False),
            (401, {'code': 14003, 'msg': 'access token expired'}, False),
            (401, {'code': 'account_restricted', 'msg': 'access token expired'}, False),
            (401, {'metadata': {'code': 'token_expired'}}, False),
            (403, {'msg': 'access token expired'}, False),
            (503, {'msg': 'access token expired'}, False),
        ):
            with self.subTest(status=status, data=data):
                signal = upstreamerrors.auth_signal(status, json.dumps(data), access_only=True)
                self.assertEqual(signal == 'token_expired', allowed)
        for desc, allowed in (('expired', True), ('access token expired', True), ('refresh token expired', False)):
            headers = {'WWW-Authenticate': f'Bearer error="invalid_token", error_description="{desc}"'}
            signal = upstreamerrors.auth_signal(401, '', headers, access_only=True)
            self.assertEqual(signal == 'token_expired', allowed)

    def test_conflicting_fields_or_gateway_html_never_authorize_renewal(self):
        header = {'WWW-Authenticate': 'Bearer error="invalid_token", error_description="expired"'}
        for body in ('<html>gateway</html>', '{"code":"token_revoked","code":"token_expired"}',
                     '{"code":"token_expired","retry_policy":{"retry":false,"retry":true}}'):
            self.assertNotEqual(upstreamerrors.auth_signal(401, body, header, access_only=True), 'token_expired')
        header['WWW-Authenticate'] += ', Bearer error="invalid_token", error_description="refresh token expired"'
        self.assertNotEqual(upstreamerrors.auth_signal(401, '', header, access_only=True), 'token_expired')

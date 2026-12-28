"""同址分组在重登、热切换与重启后仍需遵守服务器的等待时间。"""
from __future__ import annotations

import asyncio
import json
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

from server import db, upstreamsvc
from server.services import accountrisk, grouppool, renew, tencent, wb2api
from server.tests.test_local_single_account import SingleGroupFixture


class SeparateWaitTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(grouppool, '_runtime_by_group', {}))
        self.now = int(time.time())
        self.enterContext(mock.patch.object(grouppool.time, 'time', return_value=self.now))

    def test_earlier_deadline_is_not_lost_when_relogin_clears_a_later_one(self):
        group = {'id': 17}
        key = grouppool._group_key(group)
        for signal in ('session_dead', 'auth_rejected', 'token_expired', 'token_revoked'):
            for status in (429, 503):
                for auth_first in (True, False):
                    uid = f'{signal}-{status}-{auth_first}'
                    with self.subTest(case=uid):
                        for auth in (auth_first, not auth_first):
                            if auth:
                                grouppool._classify_failure(key, uid, 'm', 401, 401, '', auth_signal=signal)
                            else:
                                grouppool._classify_failure(key, uid, 'm', status, status, '',
                                                            headers={'Retry-After': '37'})
                        grouppool.clear_local_relogin(group, uid)
                        rt = grouppool._runtime_for(key, uid)
                        self.assertFalse(rt.disabled or rt.auth_failure)
                        self.assertFalse(rt.healthy_for_model(self.now + 36, 'm'))
                        self.assertTrue(rt.healthy_for_model(self.now + 37, 'm'))

    def test_error_metadata_cannot_disable_an_account_or_exhaust_its_credits(self):
        for status, marker in ((403, 'account banned'), (400, 'request illegal'), (400, 'no credit'),
                               (400, 'service info not found')):
            with self.subTest(marker=marker):
                raw = json.dumps({'code': status, 'msg': 'invalid parameter', 'metadata': {'echo': marker}})
                grouppool._classify_failure('g', marker, 'm', status, status, raw)
                rt = grouppool._runtime_for('g', marker)
                self.assertFalse(rt.disabled or rt.model_blocks or rt.auth_failure)
                self.assertNotIn('credit', rt.cool_reason)
        for raw in ('account banned', '{"code":11140,"msg":"request illegal"}'):
            self.assertEqual(grouppool._classify_failure('g', raw, 'm', 403, 11140, raw),
                             'account_restricted')

    def test_concurrent_model_and_account_rates_report_the_real_deadline(self):
        for first, last in ((429, '6004'), ('6004', 429)):
            uid = str(first)
            grouppool._classify_failure('g', uid, 'm', 429, first, '', headers={'Retry-After': '100'})
            outcome = grouppool._failure_outcome('g', uid, 'm', 429, last, '', '', '', '',
                                                 headers={'Retry-After': '30'})
            self.assertEqual(outcome['until'], self.now + 100)


class PinnedLoginTest(SingleGroupFixture, unittest.IsolatedAsyncioTestCase):
    uid = 'aaa-long-uid'

    def reject(self, status, code, wait=0, model='m', signal=''):
        return grouppool._classify_failure(self.gkey, self.uid, model, status, code, '',
                                           headers={'Retry-After': str(wait)}, auth_signal=signal)

    def slot(self):
        return self.status()['single_account']['cn']

    def test_status_projects_only_the_recorded_refresh_timestamp(self):
        stamp = int(time.time()) - 90
        doc = json.loads(self.a.read_text(encoding='utf-8'))
        doc['refresh_succeeded_at'] = stamp
        self.a.write_text(json.dumps(doc), encoding='utf-8')
        other = json.loads(self.b.read_text(encoding='utf-8'))
        other['auth']['refresh_succeeded_at'] = stamp
        self.b.write_text(json.dumps(other), encoding='utf-8')
        rows = {row['uid']: row['refresh_succeeded_at'] for row in self.status()['accounts']}
        self.assertEqual(rows, {self.uid: stamp, 'bbb-long-uid': 0})
        self.assertTrue(all(type(value) is int for value in rows.values()))
        self.assertFalse(self.calls)

    async def test_keep_account_and_model_wait_through_restart_and_login(self):
        await self.chat()
        self.reject(429, 429, 46)
        self.reject(429, 6004, 240)
        self.reject(401, 12153, signal='session_dead')
        grouppool.reset_state()
        self.assertEqual(self.slot()['state'], 'reauth')
        grouppool.clear_local_relogin(self.group, self.uid)
        grouppool.reset_state()
        self.assertEqual(self.slot()['state'], 'cooling')
        other = await self.chat('other')
        self.assertEqual(other.status_code, 503)
        self.assertTrue(39 <= int(other.headers['retry-after']) <= 46)
        blocked = await self.chat()
        self.assertTrue(230 <= int(blocked.headers['retry-after']) <= 240)
        self.assertEqual(self.calls, [self.uid])

    async def test_longer_service_wait_does_not_extend_a_login_warning(self):
        await self.chat()
        self.reject(503, 503, 400)
        self.reject(401, 401, signal='auth_rejected')
        grouppool.reset_state()

        def row():
            return wb2api.merge_pool_status([{'uid': self.uid}], self.status())[0]

        self.assertEqual(row().get('auth_status'), 'auth_rejected')
        with mock.patch.object(grouppool.time, 'time', return_value=time.time() + 90):
            self.assertNotIn('auth_status', row())
            self.assertEqual(self.slot()['state'], 'cooling')
            self.assertGreater(int((await self.chat()).headers['retry-after']), 300)
        self.assertEqual(self.calls, [self.uid])

    async def test_paused_group_accepts_relogin_without_dispatching(self):
        await self.chat()
        self.reject(401, 401, signal='token_revoked')
        self.reject(402, 14018, 720)
        paused = upstreamsvc.update_upstream(self.group['id'], {'enabled': False})
        grouppool.reset_state()
        grouppool.clear_local_relogin(paused, self.uid)
        self.assertFalse(grouppool.local_account_disabled(paused, self.uid))
        self.assertEqual((await self.chat()).status_code, 503)
        self.assertFalse(upstreamsvc.get_upstream(self.group['id'])['enabled'])
        upstreamsvc.update_upstream(self.group['id'], {'enabled': True})
        grouppool.reset_state()
        result = await self.chat()
        self.assertEqual(result.json()['error']['reason'], 'credit_exhausted')
        self.assertGreater(int(result.headers['retry-after']), 700)
        self.assertEqual(self.calls, [self.uid])

    async def test_manual_handoff_keeps_both_deadlines_on_the_old_owner(self):
        await self.chat()
        self.reject(401, 12153, signal='session_dead')
        self.reject(503, 503, 43)
        self.a.rename(str(self.a) + '.disabled')
        self.assertEqual((await self.chat()).status_code, 200)
        grouppool.reset_state()
        self.assertEqual(self.status()['inactive_auth'][self.uid], 'session_dead')
        grouppool.clear_local_relogin(self.group, self.uid)
        self.b.rename(str(self.b) + '.disabled')
        Path(str(self.a) + '.disabled').rename(self.a)
        grouppool.reset_state()
        result = await self.chat()
        self.assertEqual(result.status_code, 503)
        self.assertGreater(int(result.headers['retry-after']), 32)
        self.assertEqual(self.calls, [self.uid, 'bbb-long-uid'])

    async def test_old_rejection_after_login_does_not_override_real_wait(self):
        started, resume = asyncio.Event(), asyncio.Event()

        async def delayed(request):
            started.set()
            await resume.wait()
            return httpx.Response(401, json={'msg': 'token revoked'})

        self.behavior = delayed
        task = asyncio.create_task(self.chat())
        try:
            await asyncio.wait_for(started.wait(), 5)
            self.reject(429, 429, 45)
            grouppool.clear_local_relogin(self.group, self.uid)
        finally:
            resume.set()
            response = await task
        self.assertEqual(response.json()['error']['code'], 'account_changed')
        grouppool.reset_state()
        self.assertEqual(self.slot()['state'], 'cooling')
        self.assertFalse(grouppool.local_account_disabled(self.group, self.uid))
        self.assertEqual(self.calls, [self.uid])

    async def test_relogin_in_another_worker_invalidates_the_old_login_only(self):
        await self.chat()
        self.reject(401, 401, signal='token_revoked')
        self.reject(503, 503, 125)
        with mock.patch.object(grouppool, '_runtime_by_group', {}):
            grouppool.clear_local_relogin(self.group, self.uid)
        self.assertFalse(grouppool.local_account_disabled(self.group, self.uid))
        self.assertEqual(self.slot()['state'], 'cooling')
        self.assertGreater(int((await self.chat()).headers['retry-after']), 110)
        self.assertEqual(self.calls, [self.uid])

    async def test_late_rejection_cannot_poison_another_workers_new_login(self):
        async def delayed(request):
            with mock.patch.object(grouppool, '_runtime_by_group', {}):
                grouppool.clear_local_relogin(self.group, self.uid)
            return httpx.Response(401, json={'msg': 'token revoked'})

        self.behavior = delayed
        response = await self.chat()
        self.assertEqual(response.json()['error']['code'], 'account_changed')
        grouppool.reset_state()
        self.assertEqual(self.slot()['state'], 'ready')
        self.assertEqual(self.calls, [self.uid])

    async def test_relogin_in_another_worker_after_handoff_removes_stale_revocation(self):
        await self.chat()
        self.reject(401, 401, signal='token_revoked')
        paused = self.a.rename(str(self.a) + '.disabled')
        self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual(self.status()['inactive_auth'][self.uid], 'token_revoked')
        with mock.patch.object(grouppool, '_runtime_by_group', {}):
            grouppool.clear_local_relogin(self.group, self.uid)
        self.assertNotIn(self.uid, self.status()['inactive_auth'])
        self.b.rename(str(self.b) + '.disabled')
        paused.rename(self.a)
        self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual(self.calls, [self.uid, 'bbb-long-uid', self.uid])

    async def test_expiry_only_extension_also_invalidates_a_late_rejection(self):
        async def delayed(request):
            self.put(self.uid, exp=4102444900)
            return httpx.Response(401, json={'msg': 'token revoked'})

        self.behavior = delayed
        response = await self.chat()
        self.assertEqual(response.json()['error']['code'], 'account_changed')
        self.assertEqual(self.slot()['state'], 'ready')
        self.assertEqual(self.calls, [self.uid])

    async def test_gateway_error_page_never_overwrites_the_header_wait_or_login(self):
        async def gateway(request):
            return httpx.Response(403, headers={'Retry-After': '95'},
                                  text='<html>account banned token revoked private-fixture</html>')

        self.behavior = gateway
        result = await self.chat()
        self.assertEqual(result.json()['error']['code'], 'auth_gateway_unavailable')
        self.assertTrue(85 <= int(result.headers['retry-after']) <= 95)
        self.assertNotIn('private-fixture', self.raw() + result.text)
        self.assertEqual(self.status()['accounts'][0]['err_total'], 0)
        grouppool.reset_state()
        self.assertEqual(self.slot()['state'], 'cooling')
        self.assertEqual((await self.chat()).status_code, 503)
        self.assertEqual(self.calls, [self.uid])

    async def test_business_503_in_a_stream_honors_the_declared_delay(self):
        async def delayed(request):
            return httpx.Response(200, headers={'Retry-After': '900'},
                                  content=b'data: {"code":"503","msg":"try later"}\n\n')

        self.behavior = delayed
        result = await self.chat()
        self.assertEqual(result.json()['error']['reason'], 'cooling')
        self.assertGreater(int(result.headers['retry-after']), 890)
        grouppool.reset_state()
        self.assertEqual(self.status()['accounts'][0]['cool_reason'], 'upstream 503')
        self.assertGreater(int((await self.chat()).headers['retry-after']), 890)
        self.assertEqual(self.calls, [self.uid])

    async def test_stream_wait_uses_the_error_event_after_a_heartbeat(self):
        async def delayed(request):
            return httpx.Response(200, content=(
                b': heartbeat\n\ndata: {"error":{"code":503,"retry_after":450}}\n\n'
                b'data: {"code":401,"msg":"token revoked"}\n\n'))

        self.behavior = delayed
        req = self.client.build_request('POST', '/v1/chat/completions', json={'model': 'm'})
        result = await self.client.send(req, stream=True)
        self.assertEqual(result.status_code, 503)
        self.assertTrue(440 <= int(result.headers['retry-after']) <= 450)
        self.assertEqual(self.slot()['state'], 'cooling')
        self.assertEqual(self.calls, [self.uid])

    async def test_json_credit_wait_blocks_search_and_chat_without_replay(self):
        async def credit(request):
            return httpx.Response(200, json={'error': {'code': 402, 'retry_after': 720}})

        self.behavior = credit
        result = await self.client.post('/v1/tools/search', json={'query': 'example'})
        self.assertEqual(result.status_code, 503)
        self.assertEqual(result.json()['error']['reason'], 'credit_exhausted')
        self.assertGreater(int(result.headers['retry-after']), 710)
        grouppool.reset_state()
        self.assertEqual(self.slot()['state'], 'cooling')
        self.assertGreater(int((await self.chat()).headers['retry-after']), 710)
        self.assertEqual(self.calls, [self.uid])

    async def test_read_legacy_auth_only_wait_and_fail_closed_on_corrupt_deadline(self):
        await self.chat()
        records = json.loads(self.raw())
        records['cn'].update(until=time.time() + 30, auth='token_expired', reason='401 token expired')

        def store():
            db.execute('UPDATE upstreams SET local_pin_state=? WHERE id=?',
                       (json.dumps(records), self.group['id']))
            grouppool.reset_state()

        store()
        self.assertEqual(self.slot()['state'], 'reauth')
        grouppool.clear_local_relogin(self.group, self.uid)
        self.assertEqual(self.slot()['state'], 'ready')
        records['cn']['auth_until'] = 'untrusted'
        store()
        self.assertEqual(self.slot()['state'], 'unavailable')
        self.assertEqual((await self.chat()).status_code, 503)
        self.assertEqual(self.calls, [self.uid])

    async def test_deleting_last_owner_leaves_next_binding_to_the_first_request(self):
        await self.chat()
        self.a.unlink()
        self.assertEqual(self.slot()['state'], 'idle')
        self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual(self.slot()['uid'], 'bbb-long')


class RefreshSignalsTest(SingleGroupFixture, unittest.IsolatedAsyncioTestCase):
    def with_refresh_token(self, *, expired):
        doc = json.loads(self.a.read_text(encoding='utf-8'))
        doc['auth']['refreshToken'] = 'synthetic-refresh'
        if expired:
            doc['auth']['expiresAt'] = 1
        self.a.write_text(json.dumps(doc), encoding='utf-8')

    def refresh_endpoint(self, status, body, headers=None):
        self.enterContext(mock.patch.dict(renew._backoff, {}, clear=True))
        self.enterContext(mock.patch.object(accountrisk, 'paused', return_value=False))
        self.enterContext(mock.patch.object(accountrisk, 'pause_refresh', return_value=True))
        reply = mock.Mock(side_effect=lambda request: httpx.Response(status, json=body, headers=headers))
        self.enterContext(mock.patch.object(
            tencent, '_account_http_client',
            side_effect=lambda _: httpx.AsyncClient(transport=httpx.MockTransport(reply))))
        return reply

    async def test_preflight_uses_verified_signal_not_message_text(self):
        self.with_refresh_token(expired=True)
        ret = False, 'private', {'auth_signal': 'account_restricted'}
        with mock.patch.object(renew, 'refresh_and_save', return_value=ret):
            result = await self.chat()
        self.assertEqual(result.json()['error']['code'], 'account_restricted')
        self.assertNotIn('private', self.raw() + result.text)
        self.assertFalse(self.calls)
        grouppool.clear_local_relogin(self.group, 'aaa-long-uid')
        grouppool.reset_state()
        self.assertEqual((await self.chat()).json()['error']['reason'], 'restricted')

    async def test_local_failure_is_not_a_login_rejection(self):
        self.with_refresh_token(expired=True)
        ret = False, 'file lock unavailable', {}
        with mock.patch.object(renew, 'refresh_and_save', return_value=ret):
            result = await self.chat()
        self.assertEqual(result.json()['error']['code'], 'auth_gateway_unavailable')
        self.assertNotIn('file lock', result.text)
        self.assertNotEqual(self.status()['single_account']['cn']['state'], 'reauth')
        self.assertFalse(self.calls)

    async def test_expired_response_with_explicit_wait_does_not_refresh_or_retry(self):
        self.with_refresh_token(expired=False)

        async def expired(request):
            return httpx.Response(401, json={'msg': 'token expired'}, headers={'Retry-After': '120'})

        self.behavior = expired
        with mock.patch.object(renew, 'refresh_and_save') as refresh:
            result = await self.chat()
        refresh.assert_not_awaited()
        self.assertEqual(result.json()['error']['code'], 'token_expired')
        self.assertGreater(int(result.headers['retry-after']), 110)
        grouppool.clear_local_relogin(self.group, 'aaa-long-uid')
        grouppool.reset_state()
        self.assertGreater(int((await self.chat()).headers['retry-after']), 110)
        self.assertEqual(self.calls, ['aaa-long-uid'])

    async def test_plain_401_expires_without_forcing_refresh_or_login(self):
        self.with_refresh_token(expired=False)

        async def reject(request):
            return httpx.Response(401, json={'msg': 'private-marker'})

        self.behavior = reject
        with mock.patch.object(renew, 'refresh_and_save') as refresh:
            self.assertEqual((await self.chat()).json()['error']['code'], 'auth_rejected')
            self.assertEqual(self.status()['single_account']['cn']['state'], 'cooling')
            self.behavior = None
            with mock.patch.object(grouppool.time, 'time', return_value=time.time() + 90):
                self.assertEqual((await self.chat()).status_code, 200)
            refresh.assert_not_awaited()
        self.assertEqual(self.calls, ['aaa-long-uid'] * 2)

    async def test_renewed_credential_is_not_refreshed_again_after_a_late_expiry_notice(self):
        self.with_refresh_token(expired=False)

        async def expired(request):
            return httpx.Response(401, json={'msg': 'token expired'})

        self.behavior = expired
        with mock.patch.object(renew, 'refresh_and_save') as refresh:
            self.assertEqual((await self.chat()).json()['error']['code'], 'token_expired')
            doc = json.loads(self.a.read_text(encoding='utf-8'))
            doc['auth']['accessToken'] = 'test-token-renewed'
            self.a.write_text(json.dumps(doc), encoding='utf-8')
            self.behavior = None
            with mock.patch.object(grouppool.time, 'time', return_value=time.time() + 90):
                self.assertEqual((await self.chat()).status_code, 200)
            refresh.assert_not_awaited()
        self.assertEqual(self.calls, ['aaa-long-uid', 'renewed'])

    async def test_late_renewal_refusal_cannot_disable_a_new_login(self):
        self.with_refresh_token(expired=True)

        async def refresh(*args):
            grouppool.clear_local_relogin(self.group, 'aaa-long-uid')
            return False, 'private', {'auth_signal': 'token_revoked'}

        with mock.patch.object(renew, 'refresh_and_save', side_effect=refresh):
            result = await self.chat()
        self.assertEqual(result.json()['error']['code'], 'account_changed')
        self.assertFalse(self.calls)
        grouppool.reset_state()
        self.assertFalse(grouppool.local_account_disabled(self.group, 'aaa-long-uid'))

    async def test_refresh_service_wait_survives_relogin_as_a_503(self):
        self.with_refresh_token(expired=True)
        refresh = self.refresh_endpoint(200, {'code': 503, 'retry_after': 301})
        result = await self.chat()
        self.assertEqual(result.json()['error']['code'], 'auth_gateway_unavailable')
        self.assertGreater(int(result.headers['retry-after']), 290)
        grouppool.clear_local_relogin(self.group, 'aaa-long-uid')
        grouppool.reset_state()
        self.assertEqual(self.status()['accounts'][0]['cool_reason'], 'upstream 503')
        self.assertGreater(int((await self.chat()).headers['retry-after']), 290)
        refresh.assert_called_once()
        self.assertFalse(self.calls)

    async def test_transient_rejection_keeps_code_without_revoking_credentials(self):
        self.with_refresh_token(expired=True)
        refresh = self.refresh_endpoint(401, {'msg': 'private'})
        result = await self.chat()
        self.assertEqual(result.json()['error']['code'], 'auth_rejected')
        self.assertGreater(int(result.headers['retry-after']), 0)
        self.assertNotIn('private', result.text + self.raw())
        self.assertFalse(grouppool.local_account_disabled(self.group, 'aaa-long-uid'))
        self.assertGreater(int((await self.chat()).headers['retry-after']), 0)
        refresh.assert_called_once()
        self.assertFalse(self.calls)

    async def test_refresh_throttle_after_expired_response_is_not_a_login_rejection(self):
        self.with_refresh_token(expired=False)

        async def expired(request):
            return httpx.Response(401, json={'msg': 'token expired'})

        self.behavior = expired
        refresh = self.refresh_endpoint(429, {'msg': 'private'}, {'Retry-After': '420'})
        rejected = await self.chat()
        self.assertEqual(rejected.json()['error']['code'], 'token_expired')
        self.assertEqual(self.status()['single_account']['cn']['state'], 'cooling')
        refresh.assert_not_called()
        # 冷却结束后的独立请求可恢复本账号，不能重放上次被拒绝的请求。
        with mock.patch.object(grouppool.time, 'time', return_value=time.time() + 90):
            result = await self.chat()
        self.assertEqual(result.status_code, 503)
        self.assertGreater(int(result.headers['retry-after']), 410)
        self.assertNotIn('token_expired', result.text)
        self.assertNotIn('private', result.text + self.raw())
        grouppool.clear_local_relogin(self.group, 'aaa-long-uid')
        grouppool.reset_state()
        self.assertEqual(self.status()['single_account']['cn']['state'], 'cooling')
        self.assertGreater(int((await self.chat()).headers['retry-after']), 410)
        refresh.assert_called_once()
        self.assertEqual(self.calls, ['aaa-long-uid'])

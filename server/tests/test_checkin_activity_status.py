"""签到活动只读接口、版本隔离、状态门禁与重入。所有出站请求用 MockTransport。"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import security
from server.routers import accounts
from server.services import checkinstatus, tencent


CN = '/v2/billing/meter/checkin-activity-status'
GLOBAL = '/billing/meter/checkin-activity-status'
DAILY = '/v2/billing/meter/daily-checkin'
OPEN = {'code': 0, 'data': {'today_checked_in': False}}
FIELDS = {'ok', 'code', 'message', 'active', 'today_checked_in'}


class CheckinStatusTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.auth = {'uid': 'one', 'access_token': 'test-only', 'realm': 'cn', '_checkin_group': 10}
        self.calls = []
        self.reply = httpx.Response(200, json=OPEN)
        self.daily_reply = httpx.Response(200, json={'code': 0})
        self.enterContext(mock.patch.object(checkinstatus, '_cache', {}))

        async def mock_request(request):
            self.calls.append((request.url.host, request.url.path))
            self.assertEqual(request.method, 'POST')
            self.assertEqual(request.content, b'{}')
            await asyncio.sleep(0)
            if request.url.path == DAILY:
                return self.daily_reply
            return self.reply

        def mock_client(*args, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(mock_request), follow_redirects=True)

        self.enterContext(mock.patch.object(tencent, '_account_http_client', mock_client))

    async def test_status_is_read_only_and_reused_for_manual_action(self):
        self.reply = httpx.Response(200, json={
            'code': 200, 'requestId': 'private-fixture', 'message': 'private-fixture',
            'data': {'todayCheckedIn': False, 'token': 'private-fixture'}})
        status = await tencent.checkin_status(self.auth)
        self.assertEqual(set(status), FIELDS)
        self.assertTrue(status['ok'] and status['active'])
        self.assertIs(status['today_checked_in'], False)
        self.assertNotIn('private-fixture', str(status))
        self.assertEqual(self.calls, [('www.codebuddy.cn', CN)])
        results = await asyncio.gather(*(tencent.checkin(self.auth) for _ in range(6)))
        self.assertEqual(sorted(r[0] for r in results), [0] + [10001] * 5)
        self.assertTrue((await tencent.checkin_status(self.auth))['today_checked_in'])
        self.assertEqual([path for _, path in self.calls], [CN, DAILY])
        self.assertNotIn('test-only', str(checkinstatus._cache))

    async def test_cache_is_scoped_to_group_credentials_and_realm(self):
        self.reply = httpx.Response(200, json={'code': 0, 'data': {'active': True, 'todayCheckedIn': True}})
        for changed in ({}, {}, {'_checkin_group': 11}, {'access_token': 'rotated'},
                        {'realm': 'global'}, {'uid': 'another'}):
            account = {**self.auth, **changed}
            code, _ = await tencent.checkin(account, account['realm'])
            self.assertEqual(code, 10001)
        self.assertEqual([path for _, path in self.calls], [CN, CN, CN, GLOBAL, CN])
        self.assertEqual(self.calls[3][0], 'www.workbuddy.ai')

    async def test_retry_after_is_respected_for_status_and_submission(self):
        for i, phase in enumerate(('status', 'submission')):
            self.calls.clear()
            denied = httpx.Response(429, json={'code': 0}, headers={'Retry-After': '1800'})
            self.reply = denied if phase == 'status' else httpx.Response(200, json=OPEN)
            self.daily_reply = denied
            auth = {**self.auth, '_checkin_group': 80 + i}
            self.assertEqual((await tencent.checkin(auth))[0], 429)
            status = await tencent.checkin_status(auth)
            self.assertEqual(status['code'], 429)
            key = checkinstatus.scope(auth, 'cn', tencent.billing_base('cn'))
            self.assertEqual(checkinstatus.cached(key).ttl, 1800)
            self.assertEqual([path for _, path in self.calls], [CN] if phase == 'status' else [CN, DAILY])

    async def test_errors_and_ambiguous_replies_never_submit(self):
        cases = [
            httpx.Response(401, json={'code': 0, 'message': 'private-fixture'}),
            httpx.Response(403, json=OPEN), httpx.Response(404, json=OPEN), httpx.Response(405, json=OPEN),
            httpx.Response(429, headers={'Retry-After': '1100'}, json=OPEN),
            httpx.Response(503, json=OPEN), httpx.Response(200, content=b'not-json'),
            httpx.Response(307, headers={'location': 'https://example.invalid/other'}),
            httpx.Response(200, json={'code': 10001, 'msg': 'today already private-fixture'}),
            httpx.Response(200, json={'code': 12153, 'message': 'private-fixture'}),
            httpx.Response(200, json={'code': 0, 'success': False, 'data': OPEN['data']}),
            httpx.Response(200, json={'code': 0, 'data': {'today_checked_in': 0}}),
            httpx.Response(200, json={'code': 0, 'data': {'today_checked_in': False, 'todayCheckedIn': True}}),
            httpx.Response(200, content=b'{"code":429,"code":0,"data":{"today_checked_in":false}}'),
            httpx.Response(200, content=b'{"code":0,"data":{"today_checked_in":true,"today_checked_in":false}}'),
            httpx.Response(200, json=OPEN, headers={'Age': '90'}),
            httpx.Response(200, json={'code': 0, 'data': {'today_checked_in': False, 'error': 'denied'}}),
            httpx.Response(200, json={'code': 0, 'data': {}}),
            httpx.Response(200, json={'data': OPEN['data']}),
            httpx.Response(200, json={'code': False, 'data': OPEN['data']}),
        ]
        for i, reply in enumerate(cases):
            with self.subTest(case=i):
                self.calls.clear()
                self.reply = reply
                auth = {**self.auth, '_checkin_group': 100 + i}
                status = await tencent.checkin_status(auth)
                self.assertEqual(set(status), FIELDS)
                self.assertFalse(status['ok'])
                self.assertIsNone(status['today_checked_in'])
                self.assertIsNone(status['active'])
                self.assertNotIn('private-fixture', str(status))
                code, _ = await tencent.checkin(auth)
                self.assertNotIn(code, (0, 10001))
                self.assertEqual(self.calls, [('www.codebuddy.cn', CN)])

    async def test_unconfirmed_preflight_is_not_a_rejection_or_a_submitted_failure(self):
        for i, (reply, skipped) in enumerate((
            (httpx.Response(200, content=b'not-json'), True),
            (httpx.Response(200, json={'code': None, 'data': OPEN['data']}), True),
            (httpx.Response(200, json={'code': False, 'data': OPEN['data']}), True),
            (httpx.Response(200, json={'code': 0, 'data': {}}), True),
            (httpx.Response(200, json={'code': 0, 'data': {'today_checked_in': 'false'}}), True),
            (httpx.Response(200, json={'code': 10001, 'message': 'already checked in'}), False),
            (httpx.Response(200, json={'code': 0, 'success': False, 'data': OPEN['data']}), False),
            (httpx.Response(200, json={'code': 0, 'data': {'error': 'private-fixture'}}), False),
            (httpx.Response(401, json=OPEN), False),
            (httpx.Response(429, json=OPEN), False),
            (httpx.Response(503, json=OPEN), False),
        )):
            with self.subTest(i=i):
                self.calls.clear()
                self.reply = reply
                auth = {**self.auth, '_checkin_group': 200 + i}
                # 预查与后续点击使用同一个回执，不为显示原因再请求。
                self.assertFalse((await tencent.checkin_status(auth))['ok'])
                code, message = await tencent.checkin(auth)
                self.assertEqual(code == -4, skipped)
                self.assertNotIn(code, (0, 10001))
                self.assertNotIn('private-fixture', message)
                self.assertEqual([path for _, path in self.calls], [CN])

        self.reply = httpx.Response(200, json=OPEN)
        for i, body in enumerate((b'not-json', b'{"code":-4}', b'{"code":-2}',
                                  b'{"code":0,"ok":false}', b'{"code":10001,"error":"denied"}')):
            self.calls.clear()
            self.daily_reply = httpx.Response(200, content=body)
            auth = {**self.auth, '_checkin_group': 300 + i}
            for _ in range(2):
                self.assertEqual((await tencent.checkin(auth))[0], -1)
            self.assertEqual([path for _, path in self.calls], [CN, DAILY])

    async def test_global_requires_explicit_open_and_cn_respects_closed(self):
        for i, (realm, data) in enumerate((
            ('global', {'today_checked_in': False}),
            ('global', {'active': 'true', 'today_checked_in': False}),
            ('global', {'active': False}), ('cn', {'active': False, 'todayCheckedIn': False}),
        )):
            self.reply = httpx.Response(200, json={'code': 200, 'data': data})
            auth = {**self.auth, 'realm': realm, '_checkin_group': i + 20}
            result = await tencent.checkin_status(auth, realm)
            if data.get('active') is False:
                self.assertTrue(result['ok'])
                self.assertIs(result['active'], False)
            code, _ = await tencent.checkin(auth, realm)
            self.assertNotIn(code, (0, 10001))
        self.assertEqual([path for _, path in self.calls], [GLOBAL, GLOBAL, GLOBAL, CN])

    async def test_a_replaced_or_misrouted_credential_cannot_submit(self):
        auth = {**self.auth, '_checkin_current': lambda: not self.calls}
        self.assertNotEqual((await tencent.checkin(auth))[0], 0)
        self.assertNotEqual((await tencent.checkin(self.auth, 'global'))[0], 0)
        self.assertEqual([path for _, path in self.calls], [CN])


class CheckinStatusRouteTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.group = {'id': 11, 'enabled': True, 'base_url': 'https://fixture.invalid', 'auth_dir': str(self.root)}
        self.account = self.root / 'workbuddy-one.json'
        self.account.write_text(json.dumps({
            'auth': {'accessToken': 'test-only', 'realm': 'cn'}, 'account': {'uid': 'one'},
        }), encoding='utf-8')
        self.enterContext(mock.patch.object(accounts, '_group', return_value=self.group))
        self.merge = self.enterContext(mock.patch.object(accounts, '_merge_checkin_status'))
        self.log = self.enterContext(mock.patch.object(accounts.db, 'add_checkin_log'))
        self.submit = self.enterContext(mock.patch.object(tencent, '_submit_checkin'))
        self.credits = self.enterContext(mock.patch.object(accounts.creditsvc, 'get_credits'))
        self.query = self.enterContext(mock.patch.object(tencent, '_query_checkin_status',
                                                         return_value=checkinstatus.ALREADY))
        self.app = FastAPI()
        self.app.include_router(accounts.router)
        self.client = self.enterContext(TestClient(self.app))
        self.url = '/api/accounts/workbuddy-one.json/checkin-status?upstream_id=11'

    def test_disabled_group_or_expired_session_skips_all_requests(self):
        self.app.dependency_overrides[security.require_admin] = lambda: {}
        self.group['enabled'] = False
        result = self.client.get(self.url).json()
        self.assertFalse(result['ok'])
        self.assertEqual(set(result), FIELDS)
        self.merge.assert_not_awaited()
        self.group['enabled'] = True

        async def mark_restricted(group, rows):
            rows[0]['auth_status'] = 'account_restricted'

        self.merge.side_effect = mark_restricted
        self.assertFalse(self.client.get(self.url).json()['ok'])
        self.query.assert_not_awaited()
        self.submit.assert_not_awaited()

    def test_admin_read_only_does_not_persist_a_checkin(self):
        self.app.dependency_overrides[security.require_admin] = lambda: {}
        result = self.client.get(self.url).json()
        self.assertEqual(result, checkinstatus.ALREADY.public())
        self.query.assert_awaited_once()
        self.submit.assert_not_awaited()
        self.log.assert_not_called()
        self.credits.assert_not_awaited()

    def test_unconfirmed_preflight_does_not_submit_or_log_a_success(self):
        self.app.dependency_overrides[security.require_admin] = lambda: {}
        self.query.return_value = checkinstatus.UNKNOWN
        with mock.patch.object(accounts.db, 'checkin_done_since', return_value={}):
            response = self.client.post(self.url.replace('/checkin-status', '/checkin'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'ok': False, 'code': -4, 'unconfirmed': True, 'skipped': True,
                                            'message': '未能确认签到活动，已跳过签到'})
        self.assertEqual(self.log.call_args.args[2:5], ('manual', False, -4))
        self.query.assert_awaited_once()
        self.submit.assert_not_awaited()
        self.credits.assert_not_awaited()

    def test_viewer_is_forbidden(self):
        self.app.dependency_overrides[security.current_user] = lambda: {'role': 'viewer'}
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.merge.assert_not_awaited()
        self.query.assert_not_awaited()

    def test_conflicting_version_or_replaced_credential_never_submits(self):
        self.app.dependency_overrides[security.require_admin] = lambda: {}
        account = json.loads(self.account.read_text(encoding='utf-8'))
        self.account.write_text(json.dumps({**account, 'realm': 'global'}), encoding='utf-8')
        self.assertEqual(self.client.get(self.url).status_code, 400)
        self.query.assert_not_awaited()
        self.account.write_text(json.dumps(account), encoding='utf-8')

        async def replace(*args):
            account['auth']['accessToken'] = 'changed'
            self.account.write_text(json.dumps(account), encoding='utf-8')
            return checkinstatus.Status(0, '今日未签到', True, False)

        self.query.side_effect = replace
        with mock.patch.object(accounts.db, 'checkin_done_since', return_value={}):
            result = self.client.post(self.url.replace('/checkin-status', '/checkin')).json()
        self.assertTrue(result['skipped'])
        self.query.assert_awaited_once()
        self.submit.assert_not_awaited()
        self.log.assert_not_called()

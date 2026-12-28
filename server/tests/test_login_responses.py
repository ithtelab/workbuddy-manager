"""扫码发码、取令牌和读取账号三个 HTTP 回执必须分别可信，才允许落盘。"""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx
from fastapi import HTTPException

from server import config
from server.routers import accounts
from server.services import renew, tencent, wb2api
from server.services.filelock import refresh_lock


class LoginResponseTest(unittest.IsolatedAsyncioTestCase):
    state = 'issued-for-test'
    user = {'username': 'operator'}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.enterContext(mock.patch.object(config, 'AUTH_DIR', self.directory))
        self.enterContext(mock.patch.dict(tencent._state_cache, clear=True))
        self.addCleanup(accounts._forget_login, self.state)
        self.enterContext(mock.patch.object(config, 'account_proxy', return_value=None))
        self.enterContext(mock.patch.object(accounts, '_poll_login_background'))
        self.enterContext(mock.patch.object(accounts, '_schedule_revive_after_login'))
        self.enterContext(mock.patch.object(accounts.reload, 'request_reload_or_restart'))
        self.enterContext(mock.patch.object(accounts.db, 'add_checkin_log'))
        self.enterContext(mock.patch.object(accounts.db, 'record_account_added'))
        self.enterContext(mock.patch.object(accounts.creditsvc, 'credentials_changed'))
        self.checkin = self.enterContext(mock.patch.object(tencent, 'checkin', return_value=(0, 'ok')))
        self.base = self.enterContext(mock.patch.object(
            tencent, 'chat_base', return_value='https://copilot.tencent.com'))
        self.requests = []
        self.hook = None
        self.link = {'authUrl': 'https://www.codebuddy.cn/auth?state=' + self.state,
                     'state': self.state}
        self.tokens = {'accessToken': 'private-test-token', 'expiresIn': '3600'}
        self.account = {'uid': 'user-01', 'nickname': '测试 用户 👩‍💻'}
        self.replies = {
            'state': (200, {'code': 0, 'data': self.link}),
            'token': (200, {'code': 0, 'data': self.tokens}),
            'account': (200, {'code': 0, 'data': self.account}),
        }
        self.enterContext(mock.patch.object(
            tencent, '_account_http_client',
            side_effect=lambda _: httpx.AsyncClient(
                transport=httpx.MockTransport(self._reply), follow_redirects=True)))

    def _reply(self, request):
        self.requests.append(request.url)
        self.assertIn('no-store', request.headers['cache-control'])
        step = request.url.path.split('/')[-1]
        if self.hook:
            self.hook(step)
        status, body = self.replies[step]
        if isinstance(body, httpx.Response):
            return body
        return httpx.Response(status, json=body)

    async def _start(self):
        return await accounts.auth_start(user=self.user)

    async def _poll(self):
        return await accounts.auth_poll(self.state, user=self.user)

    async def test_fresh_short_login_is_not_immediately_renewed(self):
        await self._start()
        self.tokens['refreshToken'] = 'refresh-a'
        before = int(time.time())
        result = await self._poll()
        entry, = wb2api.list_auth_accounts(self.directory)
        self.assertEqual(result['status'], 'success')
        issued = entry['refresh_succeeded_at']
        self.assertGreaterEqual(issued, before)
        self.assertFalse(renew._needs_renew(entry['expires_at'], issued + 60, issued))
        self.assertTrue(renew._needs_renew(entry['expires_at'], issued + 3500, issued))

    async def test_login_absolute_ms_snake_case_and_no_fabricated_expiry(self):
        now = int(time.time())
        self.tokens.clear()
        self.tokens.update(access_token='fresh', refresh_token='rotated', expires_at=(now + 600) * 1000)
        await self._start()
        result = await self._poll()
        self.assertEqual(result['status'], 'success')
        saved = wb2api.read_account_file(result['file'], self.directory)
        self.assertEqual(saved['auth']['expiresAt'], now + 600)
        self.assertEqual(saved['auth']['refreshToken'], 'rotated')
        accounts._forget_login(self.state)
        self.tokens.pop('expires_at')
        await self._start()
        result = await self._poll()
        self.assertEqual(result['status'], 'success')
        self.assertEqual(wb2api.read_account_file(result['file'], self.directory)['auth']['expiresAt'], 0)

    async def test_login_duplicate_alias_or_conflicting_lifetime_fails_closed(self):
        await self._start()
        for changes in ({'access_token': 'other'}, {'expires_in': 4000},
                        {'expires_at': int(time.time()) - 1},
                        {'expiresAt': int(time.time()) + 18000},
                        {'refreshToken': 'one', 'refresh_token': 'two'}):
            with self.subTest(keys=list(changes)):
                self.replies['token'] = (200, {'code': 0, 'data': {**self.tokens, **changes}})
                await self._assert_refused()

    async def test_renewal_lock_stalls_only_local_save_and_does_not_repeat_authorization(self):
        await self._start()
        path = self.directory / 'workbuddy-user-01.json'
        with refresh_lock(path), self.assertRaises(HTTPException) as caught:
            await self._poll()
        self.assertEqual(caught.exception.headers['X-WorkBuddy-Login'], 'save-pending')
        self.assertFalse(path.exists())
        self.assertEqual((await self._poll())['status'], 'success')
        self.assertEqual(len(self.requests), 3)
        self.checkin.assert_awaited_once()

    async def test_relogin_honors_target_route_and_rejects_changed_binding_before_token(self):
        path = self.directory / 'workbuddy-user-01.json'
        original = {'account': self.account, 'auth': {'realm': 'cn', 'accessToken': 'older'},
                    'proxy': 'private-line', 'proxy_session': 'keep-route'}
        path.write_text(json.dumps(original))
        with mock.patch.object(config, 'DEFAULT_ACCOUNT_PROXY', 'default-line'):
            detail = await accounts.auth_start(user=self.user, body={'uid': self.account['uid']})
        self.assertEqual(detail['proxy'], 'private-line')
        self.assertNotIn('keep-route', json.dumps(detail))
        path.write_text(json.dumps({**original, 'proxy': 'changed-line'}))
        with self.assertRaises(HTTPException) as ctx:
            await self._poll()
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(json.loads(path.read_bytes())['auth']['accessToken'], 'older')

    async def test_relogin_does_not_resurrect_earlier_session_when_disk_is_newer(self):
        path = self.directory / 'workbuddy-user-01.json'
        raw = {'account': self.account, 'auth': {'realm': 'cn', 'accessToken': 'old'}}
        path.write_text(json.dumps(raw))
        await accounts.auth_start(user=self.user, body={'uid': self.account['uid']})

        def newer(step):
            if step == 'account':
                path.write_text(json.dumps({**raw, 'auth': {'realm': 'cn', 'accessToken': 'newer'}}))

        self.hook = newer
        with self.assertRaises(HTTPException) as ctx:
            await self._poll()
        self.assertEqual(ctx.exception.status_code, 409)
        self.checkin.assert_not_awaited()
        self.assertEqual(json.loads(path.read_bytes())['auth']['accessToken'], 'newer')

    async def test_relogin_preserves_route_session_and_respects_disabled_tasks(self):
        path = self.directory / 'workbuddy-user-01.json.disabled'
        path.write_text(json.dumps({
            'account': self.account, 'auth': {'realm': 'cn', 'accessToken': 'old'},
            'proxy': 'private-line', 'proxy_session': 'stable', 'skip_tasks': True,
        }))
        self.enterContext(mock.patch.object(accounts, '_revive_inline', return_value={'attempted': False}))
        await accounts.auth_start(user=self.user, body={'uid': self.account['uid']})
        out = await self._poll()
        self.assertEqual(out['status'], 'success')
        self.assertEqual(out['file'], path.name)
        self.assertNotIn('stable', str(out))
        saved = json.loads(path.read_bytes())
        self.assertEqual(saved['proxy_session'], 'stable')
        self.assertTrue(saved['skip_tasks'])
        self.assertEqual(saved['auth']['accessToken'], self.tokens['accessToken'])
        self.checkin.assert_not_awaited()

    async def test_unavailable_optional_checkin_still_saves_authorization_once(self):
        self.checkin.side_effect = RuntimeError('private-fixture')
        await self._start()
        result = await self._poll()
        self.assertEqual(result['status'], 'success')
        self.assertNotIn('private-fixture', str(result))
        self.assertEqual(await self._poll(), result)
        self.assertEqual(len(self.requests), 3)
        self.checkin.assert_awaited_once()

    async def test_new_authorization_cannot_overwrite_account_created_during_pending_save(self):
        await self._start()
        path = self.directory / 'workbuddy-user-01.json'
        with refresh_lock(path), self.assertRaises(HTTPException):
            await self._poll()
        saved = {'account': self.account, 'auth': {'realm': 'cn', 'accessToken': 'another'}}
        path.write_text(json.dumps(saved))
        with self.assertRaises(HTTPException) as ctx:
            await self._poll()
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(json.loads(path.read_bytes()), saved)
        self.assertEqual(len(self.requests), 3)
        self.assertNotIn(self.state, accounts._login_ready)

    async def test_same_named_route_change_aborts_before_poll(self):
        path = self.directory / 'workbuddy-user-01.json'
        path.write_text(json.dumps({'account': self.account, 'proxy': 'line',
                                    'auth': {'realm': 'cn', 'accessToken': 'old'}}))
        config.account_proxy.return_value = 'http://first.invalid'
        await accounts.auth_start(user=self.user, body={'uid': self.account['uid']})
        config.account_proxy.return_value = 'http://second.invalid'
        with self.assertRaises(HTTPException) as ctx:
            await self._poll()
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(len(self.requests), 1)
        self.assertNotIn('http', ctx.exception.detail)

    async def _assert_refused(self, expected=502):
        with self.assertRaises(HTTPException) as ctx:
            await self._poll()
        self.assertEqual(ctx.exception.status_code, expected)
        self.assertNotIn('private-test', ctx.exception.detail)
        self.assertNotIn(self.state, accounts._login_ready)
        if expected == 409:
            self.assertFalse(tencent.is_pending(self.state))
            self.assertEqual(accounts._login_polls[self.state]['status'], 'rejected')
            self.assertNotIn('private-test', str(accounts._login_polls[self.state]))
        else:
            self.assertNotIn(self.state, accounts._login_polls)
        self.checkin.assert_not_awaited()
        self.assertFalse(list(self.directory.iterdir()))
        return ctx.exception

    async def test_rejects_bad_authorization_link_before_registering_state(self):
        for url in ('', 'javascript:noop()', 'http://www.codebuddy.cn/a',
                    'https://www.codebuddy.cn.attacker.invalid/a', 'https://notcodebuddy.cn/a',
                    'https://www.codebuddy.cn:8443/a', 'https://www.codebuddy.cn:private-test/',
                    'https://www.codebuddy.cn/a?state=wrong', 'https://www.codebuddy.cn/a?state=a&state=b',
                    'https://user@www.codebuddy.cn/a', 'https://attacker.invalid\\@www.codebuddy.cn/a',
                    'https://www.codebuddy.cn/a\n', {'url': 'private-test'}):
            with self.subTest(url=url):
                self.link['authUrl'] = url
                with self.assertRaises(HTTPException) as ctx:
                    await self._start()
                self.assertEqual(ctx.exception.status_code, 502)
                self.assertNotIn('private-test', ctx.exception.detail)
                self.assertFalse(tencent._state_cache)
        self.link['authUrl'] = 'https://www.codebuddy.cn/a'
        for state in ('', 'private-test\r', [], True):
            self.link['state'] = state
            with self.assertRaises(HTTPException):
                await self._start()
            self.assertFalse(tencent._state_cache)

    async def test_pins_endpoints_preserves_pending_and_uses_valid_optional_fields(self):
        self.base.return_value = 'https://custom.example:8443'
        self.link['authUrl'] = self.base.return_value + '/login'
        await self._start()
        self.base.return_value = 'https://elsewhere.example'
        self.replies['token'] = (200, {'code': 1, 'msg': 'login ing'})
        self.assertEqual(await self._poll(), {'status': 'waiting'})
        self.checkin.assert_not_awaited()
        self.replies['token'] = (200, {'code': '0', 'data': self.tokens})
        result = await self._poll()
        self.assertEqual(result['status'], 'success')
        self.assertNotIn('private-test', str(result))
        self.assertEqual([url.host for url in self.requests], ['custom.example'] * 4)
        raw = json.loads((self.directory / result['file']).read_text(encoding='utf-8'))
        self.assertEqual(raw['account']['nickname'], self.account['nickname'])
        self.assertEqual(raw['auth']['refreshToken'], '')
        self.assertGreater(raw['auth']['expiresAt'], time.time())
        self.checkin.assert_awaited_once()

    async def test_neither_http_nor_business_failure_can_authorize(self):
        self.replies['state'] = (401, {'code': 0, 'data': self.link})
        with self.assertRaises(HTTPException) as ctx:
            await self._start()
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertFalse(tencent._state_cache)
        self.replies['state'] = (200, {'code': 0, 'data': self.link})
        for step, candidate in (('token', self.tokens), ('account', self.account)):
            original = self.replies[step]
            for status, code, expected in ((401, 0, 409), (429, 0, 429), (502, 0, 502), (200, 12153, 409)):
                with self.subTest(step=step, http=status, code=code):
                    accounts._forget_login(self.state)
                    await self._start()
                    self.replies[step] = (status, {'code': code, 'msg': 'private-test', 'data': candidate})
                    await self._assert_refused(expected)
                    self.assertTrue(self.requests[-1].path.endswith('/' + step))
            accounts._forget_login(self.state)
            await self._start()
            self.replies[step] = (200, {'code': 0, 'data': ['private-test']})
            await self._assert_refused()
            self.replies[step] = original
        self.replies['account'] = (200, {'code': 1234, 'data': self.account})
        await self._assert_refused()

    async def test_start_wait_uses_only_validated_header_or_default(self):
        for header, seconds in (('9', '9'), ('private-test', '60')):
            self.replies['state'] = (429, httpx.Response(429, headers={'Retry-After': header}))
            with self.assertRaises(HTTPException) as ctx:
                await self._start()
            self.assertEqual(ctx.exception.status_code, 429)
            self.assertEqual(ctx.exception.headers, {'Retry-After': seconds})
            self.assertNotIn('private-test', ctx.exception.detail)
            self.assertFalse(tencent._state_cache)

    async def test_poll_preserves_wait_and_resumes_same_authorization_only_when_due(self):
        await self._start()
        self.replies['token'] = (429, httpx.Response(429, headers={'Retry-After': '13'}))
        with mock.patch.object(accounts, 'time', wraps=time) as clock:
            clock.monotonic.return_value = 100
            self.assertEqual((await self._assert_refused(429)).headers, {'Retry-After': '13'})
            self.replies['token'] = (200, {'code': 0, 'data': self.tokens})
            clock.monotonic.return_value = 112.75
            self.assertEqual((await self._assert_refused(429)).headers, {'Retry-After': '1'})
            self.assertEqual(len(self.requests), 2)
            clock.monotonic.return_value = 113
            self.assertEqual((await self._poll())['status'], 'success')
        self.assertEqual(len(self.requests), 4)
        self.checkin.assert_awaited_once()

    async def test_poll_honors_wait_in_pending_and_error_responses(self):
        for status, body, headers, expected in (
            (200, {'code': 1}, {'Retry-After': '7'}, '7'),
            (200, {'code': 0, 'data': {}}, {'Retry-After': '17'}, '17'),
            (200, {'code': 6020, 'retry_after': 11}, {}, '11'),
            (200, {'code': 11140, 'msg': '请求过于频繁'}, {}, '60'),
            (503, {'code': 12153}, {'Retry-After-Ms': '1401'}, '2'),
        ):
            with self.subTest(status=status, body=body):
                accounts._forget_login(self.state)
                await self._start()
                self.replies['token'] = (status, httpx.Response(status, json=body, headers=headers))
                error = await self._assert_refused(429)
                self.assertEqual(error.headers, {'Retry-After': expected})
                self.assertTrue(tencent.is_pending(self.state))

    async def test_valid_issued_token_is_not_discarded_for_a_retry_header(self):
        await self._start()
        self.replies['token'] = (200, httpx.Response(
            200, json={'code': 0, 'data': self.tokens}, headers={'Retry-After': '20'}))
        self.assertEqual((await self._poll())['status'], 'success')
        self.assertEqual(len(self.requests), 3)
        self.checkin.assert_awaited_once()

    async def test_denied_poll_never_replays_but_gateway_errors_remain_recoverable(self):
        for status, body in (
            (403, {'message': 'private-test'}),
            (200, {'code': 11140, 'message': '安全策略限制 private-test'}),
            (200, {'code': 1, 'retry_policy': {'retry': False}}),
            (200, {'code': 0, 'data': {}, 'retry_policy': {'retry': False}}),
        ):
            with self.subTest(status=status, body=body):
                accounts._forget_login(self.state)
                await self._start()
                self.replies['token'] = (status, body)
                denial = await self._assert_refused(409)
                count = len(self.requests)
                self.assertEqual((await self._assert_refused(409)).detail, denial.detail)
                self.assertEqual(len(self.requests), count)
        accounts._forget_login(self.state)
        await self._start()
        self.replies['token'] = (401, httpx.Response(401, text='<html>private-test</html>'))
        await self._assert_refused()
        self.replies['token'] = (200, {'code': 1})
        self.assertEqual(await self._poll(), {'status': 'waiting'})

    async def test_invalid_token_fields_cannot_reach_account_endpoint(self):
        await self._start()
        for key, bad in (('accessToken', []), ('accessToken', 'private-test\nx'),
                         ('refreshToken', 'private-test '), ('domain', 'private-test\x00y'),
                         ('expiresIn', True), ('expiresIn', 'private-test'), ('expiresIn', 0),
                         ('expiresIn', 0.5), ('expiresIn', 10**18),
                         ('uid', '../private-test'), ('state', 'other')):
            with self.subTest(key=key, value=bad):
                self.replies['token'] = (200, {'code': 0, 'data': {**self.tokens, key: bad}})
                await self._assert_refused()
        self.assertFalse(any(url.path.endswith('/account') for url in self.requests))

    async def test_account_identity_and_headers_must_be_well_formed(self):
        await self._start()
        for key, bad in (('uid', 'x' * 81), ('uid', '../private-test'), ('uid', 123),
                         ('nickname', 'private-test\nx'), ('nickname', '\u202ex'), ('nickname', ['x']),
                         ('enterpriseId', 'private-test\ry'), ('state', 'other')):
            with self.subTest(key=key, value=bad):
                self.replies['account'] = (200, {'code': 0, 'data': {**self.account, key: bad}})
                await self._assert_refused()
        self.replies['account'] = (200, {'code': 0, 'data': self.account})
        self.tokens['uid'] = 'different-user'
        await self._assert_refused()

    async def test_cached_ambiguous_or_contradictory_receipts_do_not_authorize(self):
        await self._start()
        accepted = {'code': 0, 'data': self.account}
        for body in (
            httpx.Response(200, headers={'Age': '30'}, json=accepted),
            httpx.Response(200, content=b' ' * (1 << 20) + json.dumps(accepted).encode()),
            httpx.Response(200, content=b'{"code":12153,"code":0,"data":{"uid":"u"}}'),
            httpx.Response(200, content=b'{"code":0,"data":{"UID":"u","uid":"v"}}'),
            {**accepted, 'success': False},
            {**accepted, 'error': 'private-test'},
            {'code': False, 'data': self.account},
            {'code': 0, 'data': {**self.account, 'code': 1234}},
            {'code': 0, 'data': {**self.account, 'success': False}},
        ):
            self.replies['account'] = (200, body)
            await self._assert_refused()

    async def test_never_follows_account_redirect(self):
        await self._start()
        self.replies['account'] = (302, httpx.Response(
            302, headers={'Location': 'https://other.invalid/auth/account'}))
        await self._assert_refused()
        self.assertEqual([url.host for url in self.requests], ['copilot.tencent.com'] * 3)

    async def test_state_expires_during_token_or_account_request(self):
        for phase in ('token', 'account'):
            with self.subTest(phase=phase), mock.patch.object(tencent, 'time') as clock:
                clock.time.return_value = time.time()

                def expire(step):
                    if step == phase:
                        clock.time.return_value += tencent.STATE_TTL

                self.hook = expire
                await self._start()
                self.assertEqual(await self._poll(), {'status': 'expired'})
                self.assertFalse(tencent.is_pending(self.state))
                self.assertTrue(self.requests[-1].path.endswith('/' + phase))
        self.assertFalse(list(self.directory.iterdir()))
        self.checkin.assert_not_awaited()

    async def test_cancelled_state_and_sensitive_network_error(self):
        await self._start()

        def fail(step):
            if step == 'account':
                raise httpx.LocalProtocolError('private-test-token')

        self.hook = fail
        await self._assert_refused()
        self.hook = lambda step: tencent.drop_state(self.state)
        self.assertEqual(await self._poll(), {'status': 'invalid'})
        self.assertTrue(self.requests[-1].path.endswith('/token'))
        self.checkin.assert_not_awaited()

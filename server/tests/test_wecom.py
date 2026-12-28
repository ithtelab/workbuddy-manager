"""企业微信重登提醒（#584）。只用临时库和模拟传输，不接触真实机器人。"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
import httpx

from server import config, db, security
from server.routers import watchdog
from server.services import credits, pgsync, wb2api, wecom


_KEY = 'fake-wecom-robot-secret'
_URL = 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=' + _KEY
_UID = 'abcdefgh1234567890'
_PATH = '/api/watchdog/wecom'


class WeComTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(config, 'DB_PATH', Path(tmp) / 'test.db'))
        self.enterContext(mock.patch.object(db, '_conn', None))
        db.connect()
        self.addCleanup(lambda: db._conn.close())
        self.addCleanup(wb2api.invalidate_session_dead_cache)
        self.post = self.enterContext(mock.patch.object(wecom, '_post', return_value=True))

    @staticmethod
    def enable():
        wecom.save_config({'enabled': True, 'webhook': _URL})

    @staticmethod
    def mark(uid=_UID):
        credits.note_session_failure(uid)
        credits.note_session_failure(uid)

    async def test_disabled_by_default_and_when_setting_is_malformed(self):
        self.assertFalse(wecom.public_config()['enabled'])
        self.mark()
        for cfg in [None, {'key': _KEY, 'enabled': 'true'}, {'key': '?', 'enabled': True}]:
            db.set_setting(wecom._SETTING, cfg)
            with mock.patch.object(credits, 'session_dead_since') as read:
                await wecom.check_once()
                read.assert_not_called()
        self.post.assert_not_called()

    async def test_scheduler_has_one_worker_and_stops_cleanly(self):
        with mock.patch.object(wecom, '_task', None):
            wecom.start_scheduler()
            task = wecom._task
            await asyncio.sleep(0)
            wecom.start_scheduler()
            self.assertIs(task, wecom._task)
            wecom.stop_scheduler()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertIsNone(wecom._task)

    async def test_only_confirmed_marks_rearm_after_recovery_even_between_polls(self):
        self.enable()
        credits.note_session_failure(_UID)
        await wecom.check_once()
        self.post.assert_not_called()
        credits.note_session_failure(_UID)
        await wecom.check_once()
        self.assertEqual(self.post.call_count, 1)
        self.assertIn('abcdefgh…', self.post.call_args.args[1])
        self.assertNotIn(_UID, self.post.call_args.args[1])
        self.assertNotIn(_UID, str(db.get_setting(wecom._SETTING)))
        db._conn.close()
        db._conn = None
        db.connect()
        credits.note_session_failure(_UID)
        await wecom.check_once()
        self.assertEqual(self.post.call_count, 1)
        credits.clear_session_dead(_UID)
        with mock.patch.object(time, 'time', return_value=time.time() + 2):
            self.mark()
            await wecom.check_once()
        self.assertEqual(self.post.call_count, 2)

    async def test_pause_resume_and_key_rotation(self):
        self.mark()
        self.enable()
        await wecom.check_once()
        wecom.save_config({'enabled': False})
        self.mark('another-user-uid')
        await wecom.check_once()
        self.assertEqual(self.post.call_count, 1)
        wecom.save_config({'enabled': True, 'webhook': ''})
        await wecom.check_once()
        self.assertNotIn('abcdefgh', self.post.call_args.args[1])
        wecom.save_config({'enabled': True, 'webhook': _URL + '-new'})
        await wecom.check_once()
        self.assertEqual(self.post.call_args.args[0], _KEY + '-new')
        self.assertIn('abcdefgh', self.post.call_args.args[1])

    async def test_same_uid_in_another_group_is_a_separate_sanitized_event(self):
        self.enable()
        self.mark()
        await wecom.check_once()
        directory = config.AUTH_DIR / 'private-account-directory'
        for _ in range(2):
            credits.note_session_failure(_UID, directory)
        await wecom.check_once()
        await wecom.check_once()
        self.assertEqual(self.post.call_count, 2)
        msg = self.post.call_args.args[1]
        self.assertIn('abcdefgh…', msg)
        self.assertNotIn('private-account-directory', msg)
        self.assertNotIn(credits.session_scope(directory), msg)
        self.assertNotIn(_UID, msg)

    async def test_retry_only_pending_marks(self):
        self.mark()
        self.enable()
        self.post.return_value = False
        with self.assertLogs(wecom.logger, 'WARNING') as messages:
            await wecom.check_once()
        self.assertNotIn(_KEY, str(messages.output))
        self.assertFalse(wecom.public_config()['last_ok'])
        self.post.return_value = True
        await wecom.check_once()
        self.assertEqual(self.post.call_count, 1)
        with mock.patch.object(time, 'time', return_value=time.time() + 70):
            await wecom.check_once()
            await wecom.check_once()
        self.assertEqual(self.post.call_count, 2)
        self.assertTrue(wecom.public_config()['last_ok'])

    async def test_no_retry_after_recovery_and_no_reviving_removed_key(self):
        self.enable()
        self.mark()
        self.post.return_value = False
        with self.assertLogs(wecom.logger, 'WARNING'):
            await wecom.check_once()
        credits.clear_session_dead(_UID)
        with mock.patch.object(time, 'time', return_value=time.time() + 90):
            await wecom.check_once()
            self.post.assert_called_once()
            self.mark()
            self.post.side_effect = lambda *_: wecom.save_config({'enabled': False, 'clear': True})
            await wecom.check_once()
        self.assertEqual(self.post.call_count, 2)
        self.assertFalse(wecom.public_config()['configured'])
        self.assertNotIn(_KEY, str(db.get_setting(wecom._SETTING)))

    async def test_batched_alerts_have_bounded_size_and_hide_nonstandard_uids(self):
        self.enable()
        active = {'short': 1, 'not-valid\n@all': 1}
        active.update({f'{i:08d}suffix': 2 for i in range(wecom._BATCH)})
        with mock.patch.object(credits, 'session_dead_since', return_value=active):
            for _ in range(3):
                await wecom.check_once()
        self.assertEqual(self.post.call_count, 2)
        for call in self.post.call_args_list:
            msg = call.args[1]
            self.assertLessEqual(len(msg.encode('utf-8')), 2048)
            self.assertNotIn('short', msg)
            self.assertNotIn('@all', msg)
            self.assertNotIn('suffix', msg)

    def test_reject_other_targets_and_ambiguous_input(self):
        for value in [_KEY, _URL.replace('https:', 'http:'), _URL.replace('qq.com', 'qq.com.test'),
                      _URL.replace('qq.com', 'qq.com@other.test'), _URL + '#anchor', _URL + '&query=1',
                      _URL.replace('send?', 'upload_media?'), _URL + '%0a', None, {}, False]:
            with self.subTest(value=value), self.assertRaises(ValueError) as failure:
                wecom.save_config({'enabled': True, 'webhook': value})
            self.assertNotIn(_KEY, str(failure.exception))
        self.assertFalse(wecom.public_config()['configured'])
        self.post.assert_not_called()

    def test_manual_test_uses_form_without_saving_and_never_echoes_secret(self):
        client = self._client()
        response = client.post(_PATH + '/test', json={'webhook': _URL})
        self.assertEqual(response.json(), {'ok': True})
        self.assertFalse(wecom.public_config()['configured'])
        saved = client.put(_PATH, json={'enabled': True, 'webhook': _URL})
        self.assertTrue(saved.json()['configured'])
        self.assertNotIn(_KEY, saved.text)
        self.assertNotIn(_KEY, client.get(_PATH).text)
        self.assertTrue(client.post(_PATH + '/test', json={}).json()['ok'])
        self.assertEqual(self.post.call_args.args[0], _KEY)
        logs = db.list_audit_logs()
        self.assertEqual(len(logs), 3)
        self.assertNotIn(_KEY, str(logs))
        self.assertEqual(pgsync._filter_rows('settings', ['key', 'value'], [(wecom._SETTING, _KEY)]), [])

    def test_json_only_with_private_validation_errors(self):
        client = self._client()
        for body in ['[' + _KEY, json.dumps(_URL), '"bad"', '{}', '[]', '{"enabled": "true"}']:
            r = client.put(_PATH, content=body, headers={'Content-Type': 'application/json'})
            self.assertEqual(r.status_code, 400)
            self.assertNotIn(_KEY, r.text)
        r = client.post(_PATH + '/test', content='x' * 4097, headers={'Content-Type': 'application/json'})
        self.assertEqual(r.status_code, 413)
        r = client.post(_PATH + '/test', content='{}', headers={'Content-Type': 'text/plain'})
        self.assertEqual(r.status_code, 415)
        self.post.assert_not_called()

    def test_session_admin_required(self):
        for role, token in [('viewer', False), ('admin', True)]:
            client = self._client(role, token)
            self.assertEqual(client.get(_PATH).status_code, 403)
            self.assertEqual(client.put(_PATH, json={'enabled': True, 'webhook': _URL}).status_code, 403)
            self.assertEqual(client.post(_PATH + '/test', json={'webhook': _URL}).status_code, 403)
        self.post.assert_not_called()

    def _client(self, role='admin', token=False):
        def actor(request: Request):
            if token:
                request.state.token_id = 1
            return {'role': role, 'username': 'operator'}

        app = FastAPI()
        app.include_router(watchdog.router)
        app.dependency_overrides[security.current_user] = actor
        return self.enterContext(TestClient(app))


class WeComTransportTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(config, 'effective_http_proxy', return_value=''))
        transport = self.enterContext(mock.patch.object(httpx, 'HTTPTransport'))
        self.handler = transport.return_value.__enter__.return_value.handle_request

    def test_post_fixed_https_target_and_require_real_success(self):
        for status, body, expected in [
            (200, b'{"errcode":0}', True), (302, b'{"errcode":0}', False),
            (403, b'{"errcode":0}', False), (200, b'{}', False), (200, b'{"errcode":false}', False),
            (200, b'{"errcode":93000}', False), (200, b'error', False), (200, b' ' * 17000, False),
        ]:
            with self.subTest(status=status, body=body[:20]):
                self.handler.reset_mock()
                self.handler.return_value = httpx.Response(status, stream=httpx.ByteStream(body))
                self.assertEqual(wecom._post(_KEY, 'hello'), expected)
                self.handler.assert_called_once()
                request = self.handler.call_args.args[0]
                self.assertEqual(request.method, 'POST')
                self.assertEqual(str(request.url), _URL)
                self.assertEqual(json.loads(request.content), {'msgtype': 'text', 'text': {'content': 'hello'}})

    def test_errors_do_not_leak_webhook_to_logs(self):
        self.handler.side_effect = httpx.ConnectError(_URL)
        with self.assertNoLogs(level='DEBUG'):
            self.assertFalse(wecom._post(_KEY, 'hello'))


if __name__ == '__main__':
    unittest.main()

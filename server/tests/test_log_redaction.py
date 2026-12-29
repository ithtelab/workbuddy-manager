"""请求日志的错误字段既不能存新凭证，也不能把历史凭证再次发给浏览器。"""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from server import config, db, keysvc
from server.logsafe import has_credentials
from server.routers import accounts, gateway, logs, stats
from server.services import speedhealth, tap


SECRET = 'dummyPrivateValue'
CHALLENGE = f'WWW-Authenticate: Bearer error="invalid_token", error_description="{SECRET}"'


class RequestLogRedactionTest(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(config, 'DB_PATH', root / 'logs.db'))
        self.enterContext(mock.patch.object(db, '_conn', None))
        self.enterContext(mock.patch.object(db, '_request_log_writes', 0))
        self.addCleanup(db.connect().close)

    def _last(self) -> dict:
        return dict(db.query_one('SELECT * FROM request_logs ORDER BY id DESC LIMIT 1'))

    def test_gateway_replaces_complete_sensitive_message_but_retains_reason(self) -> None:
        for code in ('token_expired', 'token_revoked', 'auth_rejected', 'session_dead',
                     'account_restricted', 'account_changed', 'refresh_busy', 'refresh_unavailable',
                     'invalid_api_key', '11140', '12153'):
            with self.subTest(code=code):
                error = json.dumps({'error': {'code': code, 'message': CHALLENGE,
                                              'requestId': SECRET}})
                gateway._record(None, '127.0.0.1', 'test', '', 401, 3, 5, 20, 'ua', error, True)
                row = self._last()
                self.assertNotIn(SECRET, row['error'])
                self.assertNotIn('WWW-Authenticate', row['error'])
                self.assertEqual(json.loads(row['error'])['error']['code'], code)
                self.assertEqual((row['status'], row['prompt_tokens'], row['completion_tokens']),
                                 (401, 3, 5))

    def test_busy_diagnostic_keeps_only_verified_fields(self) -> None:
        for code in ('rate_limit_exceeded', 14003, '14003'):
            error = {'code': code, 'message': CHALLENGE, 'requestId': SECRET,
                     'reason': 'model_busy', 'retry_after': 30}
            db.add_request_log(ts=1, status=429, error=json.dumps({'error': error}))
            self.assertEqual(json.loads(self._last()['error']), {
                'error': {'code': code, 'message': '[redacted]', 'reason': 'model_busy', 'retry_after': 30},
            })
        for wait in (True, -1, 0, 86401, 30.1, SECRET, [30], {'value': 30}):
            error = {'code': 'rate_limit_exceeded', 'message': CHALLENGE,
                     'metadata': {'reason': 'model_busy', 'retry_after': 30},
                     'reason': SECRET, 'retry_after': wait}
            db.add_request_log(ts=1, status=429, error=json.dumps({'error': error}))
            self.assertEqual(json.loads(self._last()['error']), {
                'error': {'code': 'rate_limit_exceeded', 'message': '[redacted]'},
            })
        error = {'code': 'account_restricted', 'reason': 'model_busy', 'retry_after': 30, 'message': CHALLENGE}
        db.add_request_log(ts=1, status=503, error=json.dumps({'error': error}))
        self.assertEqual(json.loads(self._last()['error']), {
            'error': {'code': 'account_restricted', 'message': '[redacted]'},
        })

    def test_sensitive_forms_and_truncated_messages(self) -> None:
        for value in (
            f'authOrizAtion:\tBasic {SECRET}', f'x-api-key: {SECRET}',
            f'Set-Cookie: token={SECRET}', f'proxy-authorization: Custom {SECRET}',
            f'Bearer {SECRET}', f'wbk_{SECRET}', f'wbt_{SECRET}', f'sk-{SECRET}',
            f'{{"accessToken": "{SECRET}', f"{{'refresh_token':'{SECRET}'}}",
            json.dumps({'error': {'message': json.dumps({'access_token': SECRET})}}),
            f'{{"token":"{SECRET}", "more": "unclosed', f'password={SECRET}',
            f'http://demo:{SECRET}@proxy.invalid:9000', f'https://example.invalid/?token={SECRET}',
            f'https://example.invalid/?access%5Ftoken%3D{SECRET}', f'{{"access\\u0054oken":"{SECRET}"}}',
            f'{"x" * 465}Authorization: {SECRET}{"x" * 2000}',
            f'header:\r\nAuthor\x00ization: {SECRET}', f'Author\tization: {SECRET}',
            f'{{"code": "{SECRET}", "message": "{CHALLENGE}"}}',
        ):
            with self.subTest(value=value[:30]):
                db.add_request_log(ts=1, status=503, error=value)
                message = self._last()['error']
                self.assertTrue(message)
                self.assertNotIn(SECRET, message)
        gateway._record(None, '127.0.0.1', 'test', '', 401, 0, 0, 20, 'ua',
                        f'Bearer\t{SECRET}', False)
        self.assertNotIn(SECRET, self._last()['error'])
        for reason in ('reauth', 'model_missing'):
            error = json.dumps({'error': {'code': 'no_healthy_account', 'reason': reason, 'message': CHALLENGE}})
            db.add_request_log(ts=1, status=503, error=error)
            self.assertEqual(json.loads(self._last()['error'])['error']['reason'], reason)
            self.assertNotIn(SECRET, self._last()['error'])

    def test_credential_marker_straddles_capture_chunk(self) -> None:
        self.assertTrue(has_credentials('x' * 8185 + f'Authorization: Basic {SECRET}'))
        self.assertFalse(has_credentials('eyJ' * 20000))

    def test_historical_unsafe_rows_are_masked_on_read_without_db_rewrite(self) -> None:
        db.execute('INSERT INTO request_logs(ts,status,error) VALUES(?,?,?)',
                   (1, 401, f'Authorization: Basic {SECRET}'))
        result = logs.list_logs(user={'role': 'viewer'})
        self.assertEqual(result['total'], 1)
        self.assertNotIn(SECRET, str(result))
        self.assertTrue(result['items'][0]['error'])
        self.assertIn(SECRET, self._last()['error'])

    def test_viewer_cannot_read_credentials_from_upstream_task_lines(self) -> None:
        prefix = '2026-12-26T12:00:05.000000000Z '
        lines = [f'{prefix}keepalive failed Authorization: Bearer {SECRET}',
                 f'{prefix}checkin failed {CHALLENGE}', f'{prefix}travel done', 'other line']
        with mock.patch.object(accounts.wb2api, 'read_container_logs', return_value=lines):
            result = accounts.upstream_logs(user={'role': 'viewer'})
        self.assertEqual((result['available'], result['total']), (True, 4))
        self.assertEqual(result['lines'], ['[redacted]', '[redacted]', 'travel done'])

    def test_ordinary_errors_keep_their_meaning(self) -> None:
        for value in (None, '', 'client disconnected', 'invalid token', 'invalid API key',
                      'basic validation failed', 'basic settings', 'http://localhost:8080 failed',
                      '{"url":"https://example.invalid","contact":"user@example.invalid"}',
                      'max_tokens: 123456', 'prompt_tokens=333', 'first token timeout',
                      '{"error":{"code":"no_healthy_account","message":"pool busy"}}',
                      '{"error":{"code":6004,"message":"模型触发限流"}}'):
            with self.subTest(value=value):
                db.add_request_log(ts=1, status=429, error=value)
                self.assertEqual(self._last()['error'], value)
                self.assertEqual(logs.list_logs(user={'role': 'admin'})['items'][0]['error'], value)
        db.add_request_log(ts=1, error='line\r\n\x00\x7f\u2028more' + '热' * 5000)
        self.assertTrue(self._last()['error'].startswith('linemore'))
        self.assertEqual(len(self._last()['error']), 500)

    def test_account_filter_and_aggregates_never_echo_credential_labels(self) -> None:
        gateway._record(None, '127.0.0.1', 'test', '', 200, 50, 500, 2000, 'ua', None, True,
                        account='长名字' * 30 + '(aabbccdd)')
        self.assertTrue(self._last()['account'].endswith('(aabbccdd)'))
        self.assertLessEqual(len(self._last()['account']), 64)
        self.assertEqual(logs.list_logs(account='aabbccdd', user={})['total'], 1)
        name = f'Authorization: Basic {SECRET}'
        now = int(time.time())
        db.add_request_log(ts=now, account=name, status=200, completion_tokens=500,
                           stream=1, latency_ms=2000)
        self.assertNotIn(SECRET, self._last()['account'])
        db.execute('UPDATE request_logs SET account=? WHERE id=?', (name, self._last()['id']))
        for result in (logs.list_logs(user={}), stats.by_account(user={}),
                       stats.by_account_model(user={}), speedhealth.collect(now=now + 2)):
            self.assertTrue(result)
            self.assertNotIn(SECRET, str(result))

    def test_video_task_paths_also_scrub_reservation_and_subsequent_updates(self) -> None:
        kid = keysvc.create_key('test')['id']

        def reserve(rid: str) -> None:
            self.assertEqual(db.reserve_video_task(reservation_id=rid, key_id=kid,
                                                   max_pending=2, ts=1), 'ok')

        reserve('failed')
        self.assertTrue(db.release_video_reservation('failed', kid, error=CHALLENGE))
        reserve('ready')
        self.assertEqual(db.attach_video_task(reservation_id='ready', key_id=kid, task_id='a',
                                              task_status='pending', ts=1, status=202,
                                              latency=21, error=CHALLENGE), 'attached')
        for row in db.query('SELECT error FROM video_task_reservations'):
            self.assertNotIn(SECRET, row['error'])
        self.assertNotIn(SECRET, self._last()['error'])
        self.assertEqual(db.update_video_task_status(kid, 'a', 'pending', error=CHALLENGE), 1)
        self.assertNotIn(SECRET, self._last()['error'])
        self.assertTrue(db.settle_video_request_log(key_id=kid, task_id='a', error=CHALLENGE))
        self.assertNotIn(SECRET, self._last()['error'])
        self.assertEqual(db.record_video_task_error(kid, 'a', CHALLENGE), 1)
        self.assertNotIn(SECRET, self._last()['error'])
        db.add_request_log(ts=1, protocol='video', task_id='b', settled=False)
        self.assertEqual(db.update_studio_video_status('b', 'pending', error=CHALLENGE), 1)
        self.assertNotIn(SECRET, self._last()['error'])
        self.assertTrue(db.settle_studio_video_log(task_id='b', error=CHALLENGE))
        self.assertNotIn(SECRET, self._last()['error'])

    def test_capture_scrubs_error_copies_and_old_rows_before_export(self) -> None:
        self.enterContext(mock.patch.object(tap, '_turn_writes', 0))
        tap.save_settings({'enabled': True})
        error = {'error': {'code': 'token_revoked', 'message': CHALLENGE}}
        request = {'model': 'demo', 'messages': [{'role': 'user', 'content': 'test'}]}
        bad = f'{{"accessToken":"{SECRET}"}}'
        tid = tap.capture(body=request, upstream_body={**request, 'accessToken': SECRET},
                          headers=[('WWW-Authenticate', CHALLENGE)], key=None,
                          ua='ua', path='/v1/messages', protocol='anthropic', status=503,
                          payload=error, client_response=bad, error=json.dumps(error))
        self.assertIsNotNone(tid)
        row = db.query_one('SELECT * FROM tap_turns WHERE id = ?', (tid,))
        self.assertNotIn(SECRET, str(dict(row)))
        self.assertEqual(tap.turn(tid)['response']['error']['code'], 'token_revoked')
        self.assertEqual(tap.turn(tid)['request']['body'], request)

        # 旧截断行、翻译后的响应和重建文本也不允许通过详情或导出泄漏。
        db.execute('UPDATE tap_turns SET error=?, response_text=?, client_response_text=?, '
                   'recon_json=?, usage_json=?, request_json=? WHERE id=?',
                   (CHALLENGE, 'x' * 8185 + f'Authorization: Basic {SECRET}', bad[:-4], bad,
                    bad, json.dumps({'headers': {'Authorization': f'Bearer {SECRET}'}}), tid))
        session = row['session_id']
        for view in (tap.session(session), tap.turn_view(tid), tap.export_html(session)):
            self.assertIsNotNone(view)
            self.assertNotIn(SECRET, str(view))

    def test_capture_keeps_ordinary_errors_and_successful_conversations(self) -> None:
        self.enterContext(mock.patch.object(tap, '_turn_writes', 0))
        tap.save_settings({'enabled': True})
        for status, body in ((503, {'error': {'message': 'pool busy'}}),
                             (200, {'choices': [{'message': {'content': 'Explain accessToken: as a key.'}}]})):
            tid = tap.capture(body={}, headers=None, key=None, ua=None, path='/v1/messages',
                              protocol='anthropic', status=status, payload=body, client_response=body,
                              error='pool busy' if status == 503 else None)
            self.assertEqual(tap.turn(tid)['response'], body)
            self.assertEqual(tap.turn(tid)['client_response'], body)

    def test_legacy_success_status_with_sse_error_frame_is_also_protected(self) -> None:
        self.enterContext(mock.patch.object(tap, '_turn_writes', 0))
        tap.save_settings({'enabled': True})
        frame = json.dumps({'error': {'code': 'token_expired', 'message': CHALLENGE}})
        stream = f': keepalive\n\ndata: {frame}\n\ndata: [DONE]\n'
        tid = tap.capture(body={}, headers=None, key=None, ua=None, path='/v1/chat/completions',
                          protocol='chat', status=200, stream=True, text=stream)
        self.assertIsNotNone(tid)
        row = db.query_one('SELECT * FROM tap_turns WHERE id = ?', (tid,))
        self.assertNotIn(SECRET, str(dict(row)))
        db.execute('UPDATE tap_turns SET response_text=? WHERE id=?', (stream, tid))
        self.assertNotIn(SECRET, str(tap.turn_view(tid)))

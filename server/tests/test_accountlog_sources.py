"""只有实际转到默认实例的请求，才应等待默认上游的运行日志。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx
from fastapi.testclient import TestClient

from server import config, db, keysvc, security, upstreamsvc
from server.routers import gateway
from server.services import accountlog


class AccountLogSourceTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.multiple(
            config, DB_PATH=self.root / 'logs.db', USERS_FILE=self.root / 'users.json',
            STATIC_DIR=self.root / 'static', AUTH_DIR=self.root / 'auths',
            UPSTREAM_CONFIG=self.root / 'config.json', WB2API_BASE='http://127.0.0.1:7863',
        ))
        config.UPSTREAM_CONFIG.write_text('{}', encoding='utf-8')
        security.save_users({'secret': 'T' * 64, 'users': [], 'api_keys': []})
        self.enterContext(mock.patch.multiple(db, _conn=None, _request_log_writes=0))
        self.addCleanup(db.connect().close)
        self.enterContext(mock.patch.dict(gateway._rate, clear=True))
        from server.main import app
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.foreign = upstreamsvc.create_upstream('remote', 'http://remote.invalid:7863')
        self.key = keysvc.create_key('remote', upstream_id=self.foreign['id'])
        self.headers = {'Authorization': 'Bearer ' + self.key['key']}
        self.respond = lambda _: httpx.Response(503, json={'error': {'message': 'busy'}})
        self.enterContext(mock.patch.object(config, 'http_client', side_effect=lambda *a, **kw:
            httpx.AsyncClient(transport=httpx.MockTransport(lambda req: self.respond(req)), trust_env=False)))

    def send(self, path, *, stream=False, status=503):
        body = {'model': 'model-a', 'stream': stream, 'max_tokens': 20, 'prompt': 'sample',
                'messages': [{'role': 'user', 'content': 'sample'}], 'input': 'sample'}
        response = self.client.post(path, json=body, headers=self.headers)
        self.assertEqual(response.status_code, status, response.text)
        return db.query_one('SELECT * FROM request_logs ORDER BY id DESC LIMIT 1')

    def test_foreign_chat_rows_never_consume_default_account_events(self):
        foreign = self.send('/v1/chat/completions')
        self.assertEqual(foreign['account_expected'], 0)
        self.assertFalse(accountlog._has_pending_accounts(0, foreign['ts']))
        keysvc.update_key(self.key['id'], {'upstream_id': None})
        default = self.send('/v1/chat/completions')
        self.assertEqual(default['account_expected'], 1)
        db.execute('UPDATE request_logs SET ts = 1000, latency_ms = 10')
        self.assertEqual(db.attach_request_accounts([
            {'ts': 1000, 'model': 'model-a', 'account': 'default-account'}]), 1)
        rows = db.query('SELECT account FROM request_logs ORDER BY id')
        self.assertEqual([r['account'] for r in rows], [None, 'default-account'])

    def test_foreign_chat_stream_and_http_errors_all_use_the_original_route(self):
        for path in ('/v1/chat/completions', '/v1/responses', '/v1/messages'):
            for stream in (False, True):
                for mode in ('success', 'remote-error', 'read-timeout'):
                    with self.subTest(path=path, stream=stream, mode=mode):
                        def respond(request):
                            if mode == 'read-timeout':
                                raise httpx.ReadTimeout('synthetic')
                            if mode == 'remote-error':
                                return httpx.Response(503, json={'error': {'message': 'busy'}})
                            if stream:
                                return httpx.Response(200, headers={'Content-Type': 'text/event-stream'},
                                                      content=b'data: [DONE]\n\n')
                            return httpx.Response(200, json={'choices': [{'message': {
                                'role': 'assistant', 'content': 'ok'}, 'finish_reason': 'stop'}]})

                        self.respond = respond
                        row = self.send(path, stream=stream, status={
                            'read-timeout': 502, 'remote-error': 503, 'success': 200}[mode])
                        self.assertEqual(row['account_expected'], 0)

    def test_rebinding_during_flight_cannot_move_a_request_to_a_different_log(self):
        def change_key(request):
            keysvc.update_key(self.key['id'], {'upstream_id': None})
            return httpx.Response(503, json={'error': {'message': 'busy'}})

        self.respond = change_key
        self.assertEqual(self.send('/v1/chat/completions')['account_expected'], 0)
        self.assertEqual(self.send('/v1/chat/completions')['account_expected'], 1)

    def test_untrusted_response_headers_cannot_supply_local_account_labels(self):
        self.respond = lambda _: httpx.Response(
            503, json={'error': {'message': 'busy'}},
            headers={'X-WB-Group-Account': 'forged(12345678)'})
        for upstream_id in (self.foreign['id'], None):
            keysvc.update_key(self.key['id'], {'upstream_id': upstream_id})
            for path in ('/v1/chat/completions', '/v1/messages', '/v1/responses',
                         '/v1/images/generations', '/v1/videos'):
                with self.subTest(upstream_id=upstream_id, path=path):
                    row = self.send(path)
                    self.assertIsNone(row['account'])
                    self.assertEqual(row['account_expected'], int(upstream_id is None))

    def test_only_default_search_may_return_the_expected_short_uid_header(self):
        for uid, label, expected in (
            (self.foreign['id'], 'uid12345', None),
            (None, 'uid12345', 'uid12345'),
            (None, 'uid12345-private', None),
            (None, 'uid=123', None),
        ):
            with self.subTest(uid=uid, label=label):
                keysvc.update_key(self.key['id'], {'upstream_id': uid})
                self.respond = lambda _: httpx.Response(
                    200, json={'code': 0, 'results': []}, headers={'X-WB-Group-Account': label})
                response = self.client.post('/v1/tools/search', json={'query': 'sample'}, headers=self.headers)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertNotIn('X-WB-Group-Account', response.headers)
                row = db.query_one('SELECT * FROM request_logs ORDER BY id DESC LIMIT 1')
                self.assertEqual(row['account'], expected)
                self.assertEqual(row['account_expected'], 0)

    def test_same_endpoint_with_shared_directory_still_uses_the_default_log(self):
        for directory in ('', str(config.AUTH_DIR)):
            group = upstreamsvc.create_upstream('shared-' + str(bool(directory)), 'http://localhost:7863/',
                                                auth_dir=directory)
            keysvc.update_key(self.key['id'], {'upstream_id': group['id']})
            for path in ('/v1/chat/completions', '/v1/images/generations'):
                with self.subTest(path=path, directory=directory):
                    self.assertEqual(self.send(path)['account_expected'], 1)

    def test_same_endpoint_with_separate_directory_uses_only_its_local_account(self):
        group = upstreamsvc.create_upstream('independent', 'http://localhost:7863/',
                                            auth_dir=str(self.root / 'another-pool'))
        keysvc.update_key(self.key['id'], {'upstream_id': group['id']})
        self.assertTrue(upstreamsvc.uses_local_group_pool(group))
        self.assertFalse(gateway._uses_default_account_log(group))
        # 真实本地池在响应对象上携带标签。即使没有响应（读取超时），也不应等待默认日志。
        label = 'group-user(abc12345)'
        response = gateway.grouppool._GroupResponse(200, account_label=label)
        self.assertEqual(gateway._account_fields(response, backfill=False),
                         {'account': label, 'account_expected': False})
        with mock.patch.object(gateway.grouppool, 'upstream_client', config.http_client):
            self.respond = mock.Mock(side_effect=httpx.ReadTimeout('synthetic'))
            for path in ('/v1/chat/completions', '/v1/responses', '/v1/messages'):
                with self.subTest(path=path):
                    self.assertEqual(self.send(path, status=502)['account_expected'], 0)

    def test_remote_images_and_videos_do_not_expect_default_log_even_after_settlement(self):
        for path in ('/v1/images/generations', '/v1/videos'):
            for mode in ('http-error', 'read-timeout', 'success'):
                with self.subTest(path=path, mode=mode):
                    def respond(request):
                        if mode == 'read-timeout':
                            raise httpx.ReadTimeout('synthetic')
                        if mode == 'http-error':
                            return httpx.Response(503, json={'error': {'message': 'busy'}})
                        if path == '/v1/videos':
                            return httpx.Response(200, json={'id': 'remote-task', 'status': 'completed'})
                        return httpx.Response(200, json={'data': []})

                    self.respond = respond
                    row = self.send(path, status={'http-error': 503, 'read-timeout': 502, 'success': 200}[mode])
                    self.assertEqual(row['account_expected'], 0)
                    if path == '/v1/videos' and mode == 'success':
                        self.assertEqual((row['video_upstream_id'], row['task_id'], row['settled']),
                                         (self.foreign['id'], 'remote-task', 1))

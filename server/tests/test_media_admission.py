"""用临时数据库和内存 HTTP 传输复核媒体准入与分组隔离。"""
from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

import httpx
from fastapi.testclient import TestClient

from server import config, db, keysvc, security, upstreamsvc
from server.routers import gateway, media
from server.services import grouppool


class MediaAdmissionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(mock.patch.multiple(
            config, DB_PATH=self.root / 'manager.db', USERS_FILE=self.root / 'users.json',
            STATIC_DIR=self.root / 'no-static', AUTH_DIR=self.root / 'default-auths',
            UPSTREAM_CONFIG=self.root / 'config.json', WB2API_BASE='http://default.example:7863',
        ))
        config.UPSTREAM_CONFIG.write_text('{}', encoding='utf-8')
        security.save_users({'secret': 'T' * 64, 'users': [], 'api_keys': []})
        self.enterContext(mock.patch.object(db, '_conn', None))
        self.enterContext(mock.patch.object(db, '_request_log_writes', 0))
        self.addCleanup(db.connect().close)
        self.enterContext(mock.patch.dict(gateway._rate, clear=True))
        from server.main import app
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.enterContext(mock.patch.dict(
            app.dependency_overrides,
            {security.require_admin: lambda: {'username': 'admin', 'role': 'admin'}},
        ))
        self.key = keysvc.create_key('media-admission')
        self.headers = {'Authorization': f'Bearer {self.key["key"]}'}
        self.sent = []
        self.respond = lambda req: httpx.Response(503, json={
            'error': {'code': 'credit_reserve', 'message': 'private-balance'},
            'id': 'private-task', 'status': 'completed', 'data': {'account': 'private-id'},
            'usage': {'credit': 123, 'input_tokens': 11, 'output_tokens': 22},
        }, headers={'X-WB-Group-Account': 'private-acct', 'X-Request-ID': 'private-id'})

        def upstream(req):
            self.sent.append(req)
            return self.respond(req)

        self.enterContext(mock.patch.object(
            config, 'http_client', side_effect=lambda *args, **kwargs:
            httpx.AsyncClient(transport=httpx.MockTransport(upstream), trust_env=False),
        ))

    def _assert_reserve(self, response, protocol):
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json()['error'], gateway._reserve_error_body()['error'])
        self.assertNotIn('private-', response.text + str(response.headers))
        row = db.query_one('SELECT * FROM request_logs ORDER BY id DESC LIMIT 1')
        self.assertEqual((row['status'], row['protocol']), (503, protocol))
        self.assertEqual(row['account_expected'], 0)
        self.assertIsNone(row['account'])
        self.assertFalse(row['task_id'])
        self.assertEqual(row['settled'], 1)
        self.assertEqual(row['prompt_tokens'] + row['completion_tokens'], 0)
        self.assertFalse(row['credit'])
        self.assertNotIn('private-', str(dict(row)))

    def test_public_media_reserve_skips_usage_account_and_task(self):
        for route, model, protocol in (
            ('/v1/images/generations', 'hunyuan-image-alpha', 'image'),
            ('/v1/images/edits', 'hunyuan-image-alpha-edit', 'image'),
            ('/v1/videos', 'minimax-video-h3', 'video'),
            ('/v1/videos/generations', 'minimax-video-h3', 'video'),
        ):
            with self.subTest(route=route):
                self._assert_reserve(self.client.post(
                    route, headers=self.headers, json={'model': model, 'prompt': 'x'},
                ), protocol)
        self.assertEqual(len(self.sent), 4)
        self.assertEqual(len(db.query('SELECT id FROM request_logs')), 4)
        self.assertEqual(db.query('SELECT id FROM video_task_reservations WHERE settled = 0'), [])
        for row in db.query('SELECT error FROM video_task_reservations'):
            self.assertNotIn('private-', row['error'] or '')
        key = db.query_one('SELECT * FROM api_keys WHERE id = ?', (self.key['id'],))
        self.assertEqual((key['reserved_video_tokens'], key['used_credit'], key['used_tokens']), (0, 0, 0))

    def test_studio_reserve_is_safe_and_never_enqueues_a_task(self):
        for route, model, protocol in (
            ('images', 'hunyuan-image-alpha', 'image'),
            ('videos', 'minimax-video-h3', 'video'),
            ('optimize-prompt', 'glm-5.2', 'chat'),
        ):
            with self.subTest(route=route):
                response = self.client.post('/api/studio/' + route, headers={'Origin': 'http://testserver'},
                                            json={'model': model, 'prompt': 'x'})
                self._assert_reserve(response, protocol)
                if route == 'optimize-prompt':
                    self.assertEqual(response.json()['detail'], response.json()['error']['message'])
        self.assertEqual(len(self.sent), 3)

    def test_unrelated_503_remains_an_upstream_error(self):
        error = {'error': {'code': 'busy', 'message': 'queue busy'}}
        self.respond = lambda req: httpx.Response(503, json=error, headers={'Retry-After': '7'})
        response = self.client.post('/v1/images/generations', headers=self.headers,
                                    json={'model': 'hunyuan-image-alpha', 'prompt': 'x'})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), error)
        self.assertEqual(response.headers['retry-after'], '7')
        self.assertEqual(db.query_one('SELECT account_expected FROM request_logs')['account_expected'], 1)

    def test_media_error_headers_are_validated_and_unrelated_details_preserved(self):
        from email.utils import formatdate

        regular = {'error': {'code': 'task_not_found', 'message': 'missing'}, 'custom': {'value': 7}}
        for status, raw, supplied, expected in (
            (429, False, '31', 31),
            (429, True, '123456789', None),
            (503, True, formatdate(time.time() + 420, usegmt=True), 420),
            (503, False, '1, 99', None),
            (404, False, '', None), (405, False, '', None),
        ):
            with self.subTest(status=status, supplied=supplied):
                self.respond = lambda req: httpx.Response(
                    status, headers={'Retry-After': supplied},
                    **({'text': 'maintenance'} if raw else {'json': regular}))
                response = self.client.post('/v1/images/generations', headers=self.headers,
                                            json={'model': 'hunyuan-image-alpha', 'prompt': 'x'})
                self.assertEqual(response.status_code, status)
                if not raw:
                    self.assertEqual(response.json(), regular)
                if expected:
                    self.assertTrue(expected - 3 <= int(response.headers['retry-after']) <= expected)
                else:
                    self.assertNotIn('retry-after', response.headers)

    def test_account_refusal_never_binds_video_or_charges_usage(self):
        for route, model in (('/v1/images/generations', 'hunyuan-image-alpha'),
                             ('/v1/videos', 'minimax-video-h3')):
            self.respond = lambda req: httpx.Response(503, json={
                'error': {'code': 'token_revoked', 'message': 'private-details'},
                'usage': {'credit': 27}, 'id': 'private-task', 'status': 'completed'},
                headers={'X-Request-ID': 'private-trace'})
            response = self.client.post(route, headers=self.headers, json={'model': model, 'prompt': 'x'})
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()['error']['code'], 'token_revoked')
            self.assertNotIn('private-', response.text + str(response.headers))
            row = db.query_one('SELECT * FROM request_logs ORDER BY id DESC LIMIT 1')
            self.assertFalse(row['task_id'])
            self.assertFalse(row['credit'])
            self.assertNotIn('private-', row['error'])
        self.assertFalse(db.query('SELECT id FROM video_task_reservations WHERE settled = 0'))

    def test_read_error_cannot_replace_or_settle_an_existing_video(self):
        rejected = self.respond
        self.respond = lambda req: httpx.Response(200, json={'id': 'pending', 'status': 'queued'})
        submitted = self.client.post('/v1/videos', headers=self.headers,
                                     json={'model': 'minimax-video-h3', 'prompt': 'x'})
        self.assertEqual(submitted.status_code, 200)
        self.respond = rejected
        response = self.client.get('/v1/videos/pending', headers=self.headers)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), gateway._reserve_error_body())
        rows = db.query('SELECT task_id, settled, error FROM request_logs')
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['task_id'], rows[0]['settled']), ('pending', 0))
        self.assertNotIn('private-', rows[0]['error'] or '')

    def _bind(self, base_url):
        group = upstreamsvc.create_upstream('group', base_url, auth_dir=str(self.root / 'group-auths'))
        keysvc.update_key(self.key['id'], {'upstream_id': group['id']})
        return group

    def _assert_unsupported(self, response):
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json()['error']['code'], 'local_media_unavailable')
        self.assertNotIn(config.WB2API_BASE, response.text)

    def test_local_group_refuses_media_before_submission_without_fallback(self):
        group = self._bind(config.WB2API_BASE)
        self.assertTrue(upstreamsvc.uses_local_group_pool(group))
        with mock.patch.object(grouppool, 'upstream_client') as upstream:
            for path in ('/v1/images/generations', '/v1/images/edits', '/v1/videos', '/v1/videos/generations'):
                self._assert_unsupported(self.client.post(
                    path, headers=self.headers, json={'model': 'example', 'prompt': 'x'}))
            upstream.assert_not_called()
        self.assertEqual(self.sent, [])
        self.assertEqual(db.query('SELECT id FROM video_task_reservations'), [])
        rows = db.query('SELECT account_expected, status FROM request_logs')
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(row['account_expected'] == 0 and row['status'] == 503 for row in rows))

    def test_group_sharing_the_default_directory_still_forwards_media(self):
        group = upstreamsvc.create_upstream('shared', config.WB2API_BASE, auth_dir=str(config.AUTH_DIR))
        keysvc.update_key(self.key['id'], {'upstream_id': group['id']})
        self.respond = lambda req: httpx.Response(200, json={'data': []})
        response = self.client.post('/v1/images/generations', headers=self.headers,
                                    json={'model': 'hunyuan-image-alpha', 'prompt': 'x'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([req.url.host for req in self.sent], ['default.example'])

    def test_task_snapshot_changed_to_local_waits_for_original_group(self):
        group = self._bind('http://original.example:7863')
        self.respond = lambda req: httpx.Response(200, json={'id': 'bound', 'status': 'queued'})
        response = self.client.post('/v1/videos', headers=self.headers,
                                    json={'model': 'minimax-video-h3', 'prompt': 'x'})
        self.assertEqual(response.status_code, 200, response.text)
        upstreamsvc.update_upstream(group['id'], {'base_url': config.WB2API_BASE})
        with mock.patch.object(grouppool, 'upstream_client') as upstream:
            self._assert_unsupported(self.client.get('/v1/videos/bound', headers=self.headers))
            self._assert_unsupported(self.client.get('/v1/videos/bound/content', headers=self.headers))
            self._assert_unsupported(self.client.post('/v1/videos/tasks', headers=self.headers,
                                                      json={'task_id': 'bound'}))
            asyncio.run(media.reconcile_video_tasks_once(now=int(time.time()) + 45))
            upstream.assert_not_called()
        self.assertFalse(db.video_task_settled(self.key['id'], 'bound'))
        upstreamsvc.update_upstream(group['id'], {'base_url': group['base_url']})
        self.assertEqual(self.client.get('/v1/videos/bound', headers=self.headers).status_code, 200)
        self.assertEqual([req.url.host for req in self.sent], ['original.example'] * 2)

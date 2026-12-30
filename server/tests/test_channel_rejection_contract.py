"""#628 / #629 用独立数据库与内存 HTTP 传输验证公开错误和管理日志的边界。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from server import config, db, keysvc, logsafe, security
from server.routers import gateway
from server.services import spendguard, upstreamerrors
from server.tests.test_proxy_errors_followup import DONE, OUTPUT, PATHS, frame, multiline


CHANNEL = {
    'code': 11128, 'msg': 'Illegal API invocation from an unapproved channel',
    'displayTips': {'zh': '这次调用没通过渠道校验', 'en': 'This call failed channel verification.'},
    'requestId': 'private-id', 'retry_policy': {'retry': False}, 'debug': 'private-debug',
}
ROUTES = (*PATHS, '/api/playground/chat')


class Parts(httpx.AsyncByteStream):
    def __init__(self, *parts):
        self.parts = parts

    async def __aiter__(self):
        for part in self.parts:
            yield part


class RejectionContractTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(
            config, DB_PATH=root / 'manager.db', USERS_FILE=root / 'users.json',
            AUTH_DIR=root / 'auths', UPSTREAM_CONFIG=root / 'config.json',
            WB2API_BASE='http://default.example:7863', upstream_api_key=lambda: '',
        ))
        self.enterContext(patch.object(db, '_conn', None))
        self.addCleanup(lambda: db._conn and db._conn.close())
        self.enterContext(patch.dict(gateway._rate, clear=True))
        security.save_users({'secret': 'T' * 64, 'users': [], 'api_keys': []})
        from server.main import app
        self.enterContext(patch.dict(app.dependency_overrides, {
            security.require_admin: lambda: {'username': 'admin', 'role': 'admin'},
        }))
        self.api = TestClient(app)
        self.addCleanup(self.api.close)
        self.key = keysvc.create_key('rejections')['key']
        self.calls = []
        self.enterContext(patch.object(config, 'http_client', side_effect=lambda *args, **kwargs:
                                       httpx.AsyncClient(transport=httpx.MockTransport(self.handler))))

    async def handler(self, req):
        self.calls.append(req.url.path)
        return self.reply

    def request(self, path, reply, status, stream=False, body=None):
        self.calls.clear()
        self.reply = reply
        if body is None:
            body = {'model': 'cn:glm-5.2', 'stream': stream, 'max_tokens': 4}
            if path == '/v1/responses':
                body['input'] = 'hi'
            else:
                body['messages'] = [{'role': 'user', 'content': 'hi'}]
        count = db.query_one('SELECT COUNT(*) FROM request_logs')[0]
        with patch.object(gateway.tap_svc, 'capture') as tap:
            response = self.api.post(path, json=body, headers={
                'Authorization': 'Bearer ' + self.key, 'Origin': 'http://testserver',
            })
        self.assertEqual(len(self.calls), 1, response.text[:300])
        self.assertEqual(db.query_one('SELECT COUNT(*) FROM request_logs')[0], count + 1)
        row = db.query_one('SELECT * FROM request_logs ORDER BY id DESC LIMIT 1')
        self.assertEqual(row['status'], status, response.text[:300])
        self.assertNotIn('retry-after', response.headers)
        self.assertNotIn('private-', response.text + str(dict(row)) + repr(tap.call_args))
        return response, row

    def test_channel_requires_code_and_evidence_from_the_same_error(self):
        for obj in (
            CHANNEL, {'code': '11-128', 'displayTips': {'zh-hant': '本次呼叫未通過通路驗證'}},
            {'error': {'code': 'channel_check_rejected', 'message': 'private-original'}},
            {'error': {'code': None, 'message': json.dumps(CHANNEL)}},
            {'error': {'message': json.dumps({**CHANNEL, 'requestId': 'token revoked'})}},
            {'error': {'errCode': 11128, 'message': 'CHANNEL VERIFICATION'}},
            {'error_code': 11128, 'displayMsg': {'en': 'Please use an official client.'}},
        ):
            with self.subTest(obj=obj):
                result = upstreamerrors.channel_error(400, obj)
                self.assertEqual(result['code'], 'channel_check_rejected')
                self.assertNotIn('private-', str(result))
        for obj in (
            {'code': 11128, 'msg': 'blocked by security policy', 'requestId': 'official client'},
            {'code': 11128, 'debug': CHANNEL, 'displayTips': {'id': 'channel verification'}},
            {'code': 11128, 'message': 'request illegal', 'data': {'msg': '渠道校验'}},
            {'code': 11128, 'error': {'message': '渠道校验'}},
            {'code': 11128, 'errCode': 12153, 'msg': '渠道校验'},
            {'code': 111280, 'msg': '渠道校验'}, {'msg': 'channel verification'},
            {'error': {'code': 'auth_rejected', 'message': json.dumps(CHANNEL)}},
            {'error': {'code': 'content_blocked', 'message': json.dumps(CHANNEL)}},
            {'code': 12153, 'error': CHANNEL}, {'error': {'message': json.dumps({'data': CHANNEL})}},
            {**CHANNEL, 'externalRevocation': True}, {**CHANNEL, 'data': {'code': 12153}},
            {'error': {'externalRevocation': True, 'message': json.dumps(CHANNEL)}},
            {'error': {'success': True, 'message': json.dumps(CHANNEL)}},
            {**CHANNEL, 'choices': [{'delta': {'content': 'answer'}}]}, {**CHANNEL, 'success': True},
        ):
            with self.subTest(obj=obj):
                self.assertIsNone(upstreamerrors.channel_error(400, obj))
        for status in (401, 429, 503):
            self.assertIsNone(upstreamerrors.channel_error(status, CHANNEL))
        sanitized = logsafe.redacted_message(json.dumps({'error': {
            'code': 'channel_check_rejected', 'accessToken': 'private-token'}}))
        self.assertEqual(json.loads(sanitized)['error']['code'], 'channel_check_rejected')
        self.assertNotIn('private-', sanitized)

    def test_before_stream_preserve_channel_rejection_and_ignore_unsafe_hint(self):
        for path in ROUTES:
            for stream in (False, True):
                for status, obj in (
                    (400, CHANNEL), (403, CHANNEL),
                    (400, {'error': {'code': 'channel_check_rejected', 'gateway_hint': 'private-hint',
                                     'message': json.dumps(CHANNEL)}}),
                    (200, {'error': {'message': json.dumps(CHANNEL)}}),
                ):
                    with self.subTest(path=path, stream=stream, status=status):
                        reply = httpx.Response(status, json=obj, headers={
                            'content-type': 'application/problem+json', 'retry-after': '43'})
                        response, row = self.request(path, reply, 400, stream)
                        self.assertEqual(response.status_code, 400)
                        error = response.json()['error']
                        self.assertEqual(error['code'], 'channel_check_rejected')
                        self.assertEqual(error['message'], upstreamerrors.CHANNEL_MESSAGE)
                        self.assertEqual(json.loads(row['error'])['error']['code'], error['code'])

    def test_shared_code_distinguishes_explicit_content_and_generic_refusals(self):
        for obj in (
            {'code': 11128}, {'code': '11-128', 'msg': 'unrelated'},
            {'code': 11128, 'requestId': 'Request blocked'}, {'message': 'Request blocked'},
            {'code': 11128, 'msg': 'Request blockedness'}, {'code': '12153', 'msg': 'Request rejected'},
            {'code': 11128, 'msg': 'Request blocked', 'success': True},
        ):
            with self.subTest(obj=obj):
                self.assertIsNone(upstreamerrors.request_error(200, obj))
        for status in (400, 403):
            for body in ({'code': 11128}, {'error': {'code': '11-128', 'message': 'private-detail'}}):
                refusal = gateway._http_failure(httpx.Response(status, json=body), body)
                self.assertEqual(refusal.status, 400)
                self.assertEqual(refusal.body['error']['code'], 'request_rejected')
                self.assertNotIn('private-', refusal.text)
        cases = (
            ({'code': '11-128', 'msg': 'Request blocked. Please send it again'}, 'request_rejected'),
            ({'code': 11128, 'msg': 'blocked by security policy',
              'displayMsg': {'zh': '请求已被拦截'}}, 'content_blocked'),
            ({**CHANNEL, 'displayMsg': {'en': 'Request rejected.'}}, 'channel_check_rejected'),
        )
        for raw, expected in cases:
            obj = {'error': {'message': json.dumps({**raw, 'requestId': 'private-hidden'})}}
            for path in PATHS:
                for stream in (False, True):
                    with self.subTest(path=path, expected=expected, stream=stream):
                        if stream:
                            reply = httpx.Response(200, content=OUTPUT + frame(obj) + DONE,
                                                   headers={'content-type': 'text/event-stream'})
                        else:
                            reply = httpx.Response(400, json=obj)
                        response, row = self.request(path, reply, 400, stream)
                        self.assertEqual(response.status_code, 200 if stream else 400)
                        self.assertEqual(json.loads(row['error'])['error']['code'], expected)
                        self.assertIn(expected, response.text)
                        for marker in ('[DONE]', 'response.completed', 'message_stop', 'end_turn'):
                            self.assertNotIn(marker, response.text)

    def test_partial_output_ends_only_with_sanitized_failure(self):
        event = b'id: private-id\r\nevent: error\r\n' + multiline(CHANNEL)
        usage = frame({'usage': {'prompt_tokens': 8, 'completion_tokens': 3}})
        prefix = OUTPUT + usage
        for path in ROUTES:
            for parts in ((prefix + event + DONE + b'private-tail',),
                          (prefix, *(bytes([b]) for b in event.rstrip())),
                          (prefix + event[:13], event[13:] + DONE)):
                with self.subTest(path=path, chunks=len(parts)):
                    reply = httpx.Response(200, stream=Parts(*parts), headers={'content-type': 'text/event-stream'})
                    response, row = self.request(path, reply, 400, True)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual((row['prompt_tokens'], row['completion_tokens']), (8, 3))
                    detail = json.loads(row['error'])
                    self.assertEqual(detail['http_status'], 200)
                    self.assertEqual(detail['error']['code'], 'channel_check_rejected')
                    self.assertIn('partial', response.text)
                    for marker in ('[DONE]', 'response.completed', 'message_stop', 'end_turn'):
                        self.assertNotIn(marker, response.text)
                    last = json.loads([s[5:] for s in response.text.splitlines() if s.startswith('data:')][-1])
                    if path == '/v1/responses':
                        self.assertEqual(last['type'], 'response.failed')
                        last = last['response']
                    elif path == '/v1/messages':
                        self.assertEqual(last['type'], 'error')
                    else:
                        self.assertTrue(response.content.startswith(prefix))
                    self.assertEqual(last['error']['code'], 'channel_check_rejected')

    def test_ordinary_frames_pass_through_verbatim(self):
        sample = multiline({'choices': [{'delta': {'content': '11128 渠道校验'}}]})
        content = b': ping\r\n\r\n' + sample + OUTPUT + DONE
        for path in ('/v1/chat/completions', '/api/playground/chat'):
            with self.subTest(path=path):
                reply = httpx.Response(200, stream=Parts(*(bytes([b]) for b in content)),
                                       headers={'content-type': 'text/event-stream'})
                response, _ = self.request(path, reply, 200, True)
                self.assertEqual(response.content, content)

    @staticmethod
    def search_body(stream):
        return {
            'model': 'glm-5.2', 'max_tokens': 16, 'stream': stream,
            'tools': [{'type': 'web_search_20250305', 'name': 'web_search'}],
            'messages': [{'role': 'user', 'content': 'Perform a web search for the query: test'}],
        }

    def test_search_uses_the_same_request_error_without_exposing_raw_data(self):
        for path, body in (('/v1/tools/search', {'query': 'test'}),
                           ('/v1/messages', self.search_body(False)),
                           ('/v1/messages', self.search_body(True))):
            with self.subTest(path=path, stream=body.get('stream')):
                reply = httpx.Response(403, json=CHANNEL)
                response, row = self.request(path, reply, 400, body=body)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()['error']['code'], 'channel_check_rejected')
                self.assertEqual(json.loads(row['error'])['error']['code'], 'channel_check_rejected')

    def test_reserve_diagnostics_only_in_management_logs(self):
        extra = (
            ('/v1/tools/search', {'query': 'test'}),
            ('/v1/messages', self.search_body(True)),
            ('/v1/messages', self.search_body(False)),
            ('/v1/images/generations', {'model': 'hunyuan-image-alpha', 'prompt': 'x'}),
            ('/v1/videos', {'model': 'minimax-video-h3', 'prompt': 'x'}),
            ('/api/studio/optimize-prompt', {'model': 'glm-5.2', 'prompt': 'x'}),
            ('/api/studio/images', {'model': 'hunyuan-image-alpha', 'prompt': 'x'}),
        )
        requests = [(p, s, None) for p in ROUTES for s in (False, True)]
        requests.extend((p, False, body) for p, body in extra)
        for path, stream, body in requests:
            for source, reason in (('gateway', 'group_mismatch'), ('panel', 'insufficient')):
                with self.subTest(path=path, stream=stream, source=source):
                    diag = {'reserve_source': source, 'reserve_reason': reason}
                    reply = httpx.Response(503, json={
                        'error': {'code': 'credit_reserve', 'message': 'private-balance', **diag,
                                  'account': 'private-account', 'gateway_hint': 'private-hint'},
                        'usage': {'prompt_tokens': 99, 'credit': 90}, 'task_id': 'private-task',
                    }, headers={'retry-after': '9'})
                    response, row = self.request(path, reply, 503, stream, body)
                    self.assertEqual(response.status_code, 503)
                    self.assertIn('credit_reserve', response.text)
                    self.assertIn(spendguard.MESSAGE, response.text)
                    self.assertNotIn('reserve_source', response.text)
                    self.assertNotIn('reserve_reason', response.text)
                    self.assertEqual((row['account_expected'], row['account'], row['prompt_tokens']), (0, None, 0))
                    self.assertEqual(json.loads(row['error'])['error'], {**gateway._reserve_error_body()['error'], **diag})

    def test_old_or_malformed_reserve_has_no_invented_diagnosis(self):
        for reason in ('schema', 'group_mismatch', 'identity', 'incomplete', 'amount', 'unverified',
                       'timeout', 'unavailable', 'stale', 'insufficient', 'busy'):
            fields = {'reserve_source': 'gateway', 'reserve_reason': reason}
            body = {'error': {'code': 'credit_reserve', **fields}}
            failure = gateway._http_failure(httpx.Response(503, json=body), body)
            self.assertEqual(json.loads(failure.text)['error'], {**gateway._reserve_error_body()['error'], **fields})
        for source, reason in (('', ''), ('gateway', ''), ('private-origin', 'schema'),
                               ('panel', 'private-reason'), ('gateway', {}), (['gateway'], 'timeout')):
            body = {'error': {'code': 'credit_reserve', 'reserve_source': source, 'reserve_reason': reason}}
            failure = gateway._http_failure(httpx.Response(503, json=body), body)
            self.assertEqual(failure.text, spendguard.MESSAGE)
            self.assertEqual(failure.body, gateway._reserve_error_body())

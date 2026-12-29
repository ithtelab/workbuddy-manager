"""#617 / #440 只用隔离数据库、模拟 HTTP 传输和合成凭据。"""
from __future__ import annotations

import asyncio
import json
import unittest
from collections import OrderedDict
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from server import config, db, keysvc, upstreamsvc
from server.routers import gateway
from server.services import grouppool, streamdecode, tencent
from server.tests.test_local_single_account import SingleGroupFixture
from server.tests.test_model_busy import busy


def frame(data):
    return b'data: ' + json.dumps(data, ensure_ascii=False).encode() + b'\n\n'


def multiline(data):
    raw = json.dumps(data, ensure_ascii=False, indent=2)
    return ('data: ' + raw.replace('\n', '\r\ndata: ') + '\r\n\r\n').encode()


OUTPUT = frame({'choices': [{'index': 0, 'delta': {'content': 'partial'}}]})
DONE = b'data: [DONE]\n\n'
PATHS = ('/v1/chat/completions', '/v1/messages', '/v1/responses')


class ProxyErrorTest(SingleGroupFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        from server.main import app

        self.enterContext(patch.object(gateway, '_rate', OrderedDict()))
        config.USERS_FILE.write_text(json.dumps({
            'secret': 'S' * 64, 'users': [{'username': 'admin', 'role': 'admin', 'pwd_hash': 'x'}],
            'api_keys': [],
        }), encoding='utf-8')
        self.key = keysvc.create_key(name='proxy-fixture')['key']
        self.api = TestClient(app)
        self.addCleanup(self.api.close)

    async def handler(self, request):
        self.calls.append(request.url.path)
        return self.reply

    def request(self, path, stream, reply, status):
        self.reply = reply
        self.calls.clear()
        body = {'model': 'cn:glm-5.2', 'stream': stream, 'max_tokens': 4}
        if path == '/v1/responses':
            body['input'] = 'hi'
        else:
            body['messages'] = [{'role': 'user', 'content': 'hi'}]
        before = db.query_one('SELECT COUNT(*) FROM request_logs')[0]
        r = self.api.post(path, json=body, headers={'Authorization': 'Bearer ' + self.key})
        self.assertEqual(self.calls, ['/v1/chat/completions'])
        self.assertEqual(db.query_one('SELECT COUNT(*) FROM request_logs')[0], before + 1)
        row = db.query_one('SELECT status, error FROM request_logs ORDER BY id DESC LIMIT 1')
        self.assertEqual(row['status'], status, (row['error'], r.text))
        self.assertNotIn('private-', row['error'])
        detail = json.loads(row['error'])
        if r.headers.get('content-type', '').startswith('text/event-stream'):
            if path == '/v1/chat/completions':
                # 原生流另外逐字节核对，上游 JSON 可能跨多行。
                return r, None, detail
            events = [json.loads(s[5:]) for s in r.text.splitlines()
                      if s.startswith('data:') and s[5:].strip() != '[DONE]']
            if path == '/v1/responses':
                self.assertEqual(events[-1].get('type'), 'response.failed')
                events = [events[-1]['response']]
            if path == '/v1/messages':
                self.assertLess(r.text.index('event: error'), r.text.index('event: message_stop'))
            error, = [event['error'] for event in events if event.get('error')]
        else:
            error = r.json()['error']
        return r, error, detail

    def test_429_and_model_or_queue_rate_keep_wait_at_handshake_and_in_logs(self):
        cases = [(429, {'code': 'rate_limit_exceeded', 'message': 'private-message'}, '429:', '23', 23),
                 (429, {'code': 'rate_limit_exceeded', 'message': '{"code":6004,"retry_after":31}'}, '6004:', '', 31),
                 (200, {'code': 6004, 'retry_policy': {'retry_after': 32}}, '6004:', 'bad', 32),
                 (200, {'code': '6020', 'message': 'private-queue', 'retry_after': 33}, '6020:', '', 33)]
        for path in PATHS:
            for stream in (False, True):
                for status, error, prefix, header, wait in cases:
                    with self.subTest(path=path, stream=stream, error=error):
                        reply = httpx.Response(status, json={'error': error}, headers={'Retry-After': header})
                        response, client, detail = self.request(path, stream, reply, 429)
                        self.assertEqual(response.status_code, 429)
                        self.assertEqual(response.headers['retry-after'], str(wait))
                        self.assertEqual(client['code'], 'rate_limit_exceeded')
                        self.assertNotIn('reason', client)
                        self.assertTrue(client['message'].startswith(prefix))
                        self.assertEqual(client['retry_after'], wait)
                        self.assertEqual(detail['error'], client)
                        self.assertNotIn('private-', response.text)

    def test_midstream_wait_and_fixed_pool_diagnostics(self):
        cases = [({'code': 6004, 'retry_after': 21, 'retry_policy': {'retry_after': 50}},
                  429, 'rate_limit_exceeded', None, 21),
                 ({'code': '429', 'retry_after': 90001}, 429, 'rate_limit_exceeded', None, None),
                 ({'code': 6020, 'retry_after': 22}, 429, 'rate_limit_exceeded', None, 22),
                 ({'code': 'account_restricted'}, 503, 'account_restricted', None, None)]
        for reason in ('restricted', 'busy', 'unavailable'):
            cases.append(({'code': 'no_healthy_account', 'reason': reason, 'retry_after': 24},
                          503, 'no_healthy_account', reason, 24 if reason == 'busy' else None))
        for path in PATHS:
            for event, status, code, reason, wait in cases:
                with self.subTest(path=path, event=event):
                    raw = OUTPUT + frame({'error': event}) + DONE
                    reply = httpx.Response(200, content=raw, headers={'Content-Type': 'text/event-stream'})
                    response, client, detail = self.request(path, True, reply, status)
                    self.assertEqual((response.status_code, detail['http_status']), (200, 200))
                    self.assertNotIn('retry-after', response.headers)
                    if path == '/v1/chat/completions':
                        self.assertEqual(response.content, raw)
                    for obj in [detail['error']] + ([] if path == '/v1/chat/completions' else [client]):
                        self.assertEqual((obj['code'], obj.get('reason'), obj.get('retry_after')),
                                         (code, reason, wait))
                        if event['code'] == 6004:
                            self.assertTrue(obj['message'].startswith('6004:'))

    def test_rate_diagnostics_match_across_http_first_and_late_events(self):
        for event in ({'code': 429}, {'code': 6004}, {'code': 6020},
                      {'code': 14003}, {'code': 14003, 'reason': 'model_busy'},
                      {'code': 'rate_limit_exceeded', 'reason': 'model_cooling'}):
            # 429 响应的头，在已开流的上游中由经验证的 error.retry_after 替代。
            source = {**event, 'message': 'private-message', 'gateway_hint': 'private-hint',
                      'requestId': 'private-id'}
            expected = None
            for path in PATHS:
                for phase in ('http', 'handshake', 'first', 'late'):
                    with self.subTest(path=path, phase=phase, event=event):
                        if phase in ('http', 'handshake'):
                            reply = httpx.Response(429, json={'error': source}, headers={'Retry-After': '21'})
                        else:
                            # OpenAI 的原生 SSE 透传上游字节，转换协议另验证脱敏。
                            payload = event if path == '/v1/chat/completions' else source
                            raw = frame({'error': {**payload, 'retry_after': 21}})
                            reply = httpx.Response(200, content=(OUTPUT if phase == 'late' else b'') + raw + DONE,
                                                   headers={'Content-Type': 'text/event-stream'})
                        response, error, diagnostic = self.request(path, phase != 'http', reply, 429)
                        self.assertNotIn('private-', response.text)
                        summary = {k: v for k, v in diagnostic['error'].items() if k != 'type'}
                        if expected is None:
                            expected = summary
                        self.assertEqual(summary, expected)
                        self.assertEqual(summary.get('retry_after'), 21)
                        self.assertEqual(summary.get('reason'), event.get('reason'))
                        if path != '/v1/chat/completions' or response.status_code == 429:
                            self.assertEqual({k: v for k, v in error.items() if k != 'type'}, expected)

    def test_restricted_pool_cannot_turn_into_an_empty_success_or_a_busy_model(self):
        for path in PATHS:
            for stream in (True, False):
                for status in (200, 503):
                    with self.subTest(path=path, stream=stream, status=status):
                        error = {'code': 'no_healthy_account', 'reason': 'restricted',
                                 'message': json.dumps(busy()), 'gateway_hint': 'private-help'}
                        r, client, detail = self.request(path, stream, httpx.Response(status, json={'error': error}), 503)
                        self.assertEqual(r.status_code, 503)
                        self.assertNotIn('retry-after', r.headers)
                        self.assertEqual(client['reason'], 'restricted')
                        self.assertEqual(detail['error'], client)
                        self.assertNotIn('private-', r.text)

    def test_success_output_and_unrelated_fields_are_never_failure_evidence(self):
        for event in ({'choices': [{'delta': {'content': json.dumps(busy())}}]},
                      {'success': True, 'code': 6020}, {'metadata': busy()},
                      {'choices': [{'delta': {'content': 'ok'}}], 'error': {'code': 12153}},
                      {'success': True, 'errCode': 12153}, {'code': 0, 'data': {'errCode': 12153}},
                      {'message': '{"code":401}'}, {'error_code': '0', 'message': '12153'},
                      {'code': '0', 'data': {'code': 6004, 'retry_after': 30}}):
            self.assertIsNone(gateway._stream_event_error(event))
            self.assertIsNone(gateway._http_failure(httpx.Response(200, json=event), event))

    def test_split_multiline_terminal_error_does_not_complete_as_success(self):
        for source, status, code in (({'code': 6004, 'retry_after': 70}, 429, 'rate_limit_exceeded'),
                                     ({'code': 'no_healthy_account', 'reason': 'restricted'},
                                      503, 'no_healthy_account'),
                                     ({'errCode': 12153}, 503, 'session_dead')):
            raw = OUTPUT + multiline({'error': {**source, 'message': '分片 } { "'}}) + DONE
            for path in PATHS:
                async def split():
                    for byte in raw:
                        yield bytes([byte])

                with self.subTest(path=path, source=source):
                    reply = httpx.Response(200, content=split(), headers={'content-type': 'text/event-stream'})
                    r, error, detail = self.request(path, True, reply, status)
                    self.assertEqual((r.status_code, detail['http_status']), (200, 200))
                    expected = detail['error']
                    self.assertEqual(expected['code'], code)
                    self.assertEqual(expected.get('retry_after'), source.get('retry_after'))
                    self.assertEqual(expected.get('reason'), source.get('reason'))
                    if path == '/v1/chat/completions':
                        self.assertEqual(r.content, raw)
                    else:
                        self.assertEqual({k: v for k, v in error.items() if k != 'type'}, expected)

    def test_explicit_embedded_auth_failure_matches_stream_summary(self):
        for payload, code in (({'error': {'code': 12153}}, 'session_dead'),
                              ({'code': 401}, 'auth_rejected'),
                              ({'errCode': '12153'}, 'session_dead'),
                              ({'error': {'error_code': '401'}}, 'auth_rejected')):
            payload['requestId'] = 'private-id'
            payload['msg'] = 'private-message'
            event = gateway._stream_event_error(payload)
            self.assertEqual(event['code'], code)
            for path in PATHS:
                for stream in (False, True):
                    with self.subTest(path=path, stream=stream, payload=payload):
                        r, client, detail = self.request(path, stream, httpx.Response(200, json=payload), 503)
                        self.assertEqual(r.status_code, 503)
                        self.assertEqual(client, event)
                        self.assertEqual(detail['error'], event)
                        self.assertNotIn('private-', r.text)


class LocalProbeAndGroupTest(SingleGroupFixture, unittest.IsolatedAsyncioTestCase):
    async def test_group_first_multiline_error_preserves_http_status_across_chunk_boundaries(self):
        event = multiline({'error': {'code': 6004, 'retry_after': 25}}) + DONE
        for i, chunks in enumerate(((event,), event.splitlines(keepends=True), [bytes([b]) for b in event])):
            async def source():
                for chunk in chunks:
                    yield chunk
                self.fail('完整错误事件之后不能继续预读')

            async def reply(request):
                return httpx.Response(200, content=source(), headers={'content-type': 'text/event-stream'})

            with self.subTest(i=i):
                self.calls.clear()
                self.behavior = reply
                req = self.client.build_request('POST', '/v1/chat/completions', json={'model': f'chat-{i}'})
                resp = await self.client.send(req, stream=True)
                try:
                    self.assertEqual(resp.status_code, 429)
                    self.assertEqual(resp.json()['error']['code'], 'rate_limit_exceeded')
                    self.assertIn(int(resp.headers['retry-after']), (24, 25))
                finally:
                    await resp.aclose()
                uid, = self.calls
                self.assertEqual(grouppool._runtime_for(self.gkey, uid).in_flight, 0)

    async def test_group_first_event_stops_at_complete_line_and_preserves_trailing_bytes(self):
        complete = multiline({'choices': [{'delta': {'content': '正常'}}]}).rstrip() + b'\r\n'
        for chunks in ((OUTPUT.rstrip() + b'\n',), (b': heartbeat\n',), (b'event: message\n',),
                       (complete[:9], complete[9:]), (complete[:9], complete[9:] + DONE),
                       (b'data: {\n', b'data: ' + b'x' * 65536)):
            async def source():
                for chunk in chunks:
                    yield chunk
                self.fail('首个事件已完成或超限，不应等待新数据')

            self.assertEqual(await grouppool._read_initial_data(source()), b''.join(chunks))

    async def test_group_truncated_multiline_first_event_is_not_replayed_or_counted_as_success(self):
        upstreamsvc.update_upstream(self.group['id'], {'local_single_account': False})
        client = grouppool.GroupPoolClient(upstreamsvc.get_upstream(self.group['id']))
        for mode in ('eof', 'blank', 'done', 'disconnect', 'cancel'):
            async def source():
                yield b'data: {\n'
                yield b'data: "choices": [\n'
                if mode == 'blank':
                    yield b'\n'
                if mode == 'done':
                    yield DONE
                if mode == 'disconnect':
                    raise httpx.ReadError('truncated')
                if mode == 'cancel':
                    raise asyncio.CancelledError

            async def reply(request):
                return httpx.Response(200, content=source(), headers={'content-type': 'text/event-stream'})

            with self.subTest(mode=mode):
                self.calls.clear()
                self.behavior = reply
                req = client.build_request('POST', '/v1/chat/completions', json={'model': 'chat'})
                if mode == 'cancel':
                    with self.assertRaises(asyncio.CancelledError):
                        await client.send(req, stream=True)
                else:
                    resp = await client.send(req, stream=True)
                    await resp.aclose()
                    self.assertEqual(resp.status_code, 502)
                    self.assertEqual(resp.json()['error']['code'], 'upstream_stream_error')
                uid, = self.calls
                rt = grouppool._runtime_for(self.gkey, uid)
                self.assertEqual((rt.in_flight, rt.success_count), (0, 0))

    async def test_group_stream_success_at_done_or_natural_eof_only_once(self):
        # Messages / Responses 在 [DONE] 所在块就停止迭代，OpenAI 透传会读到 EOF。
        # 用同一条真实分组调用链检验这两种消费方式，客户端提前关闭不能算成功。
        large = multiline({'choices': [{'delta': {'reasoning_content': 'r' * 36000, 'content': 'c' * 36000}}]})
        cases = (
            ((OUTPUT + DONE,), True, 1),
            ((OUTPUT, DONE[:9], DONE[9:]), True, 1),
            ((large, DONE), True, 1),
            ((OUTPUT, DONE, b': keepalive\n\n'), False, 1),
            ((OUTPUT,), False, 1),
            ((OUTPUT,), True, 0),
            ((OUTPUT, DONE[:9]), True, 0),
            ((OUTPUT + frame({'error': {'code': 6004}}) + DONE,), True, 0),
            ((large, frame({'error': {'code': 6004}}) + DONE), False, 0),
        )
        for i, (chunks, stop_early, successes) in enumerate(cases):
            async def source():
                for chunk in chunks:
                    yield chunk
                if stop_early:
                    self.fail('客户端已关闭，不能再读取上游')

            async def reply(request):
                return httpx.Response(200, content=source(), headers={'content-type': 'text/event-stream'})

            with self.subTest(i=i):
                self.calls.clear()
                self.behavior = reply
                req = self.client.build_request('POST', '/v1/chat/completions', json={'model': f'chat-{i}'})
                resp = await self.client.send(req, stream=True)
                self.assertEqual(resp.status_code, 200)
                uid, = self.calls
                rt = grouppool._runtime_for(self.gkey, uid)
                before = rt.success_count
                rt.consecutive_fails = 1
                rt.last_success = None
                try:
                    if stop_early:
                        iterator = resp.aiter_bytes()
                        for expected in chunks:
                            self.assertEqual(await anext(iterator), expected)
                        await iterator.aclose()
                    else:
                        self.assertEqual(await resp.aread(), b''.join(chunks))
                finally:
                    await resp.aclose()
                self.assertEqual(rt.in_flight, 0)
                self.assertEqual(rt.success_count, before + successes)
                self.assertEqual(bool(rt.last_success), bool(successes))
                self.assertEqual(rt.consecutive_fails == 0, bool(successes))

    async def test_partial_output_followed_by_a_refusal_is_never_replayed(self):
        # 两个候选账号，关闭固定绑定，确保没有发生隐藏的重派。
        upstreamsvc.update_upstream(self.group['id'], {'local_single_account': False})
        self.client = grouppool.GroupPoolClient(upstreamsvc.get_upstream(self.group['id']))
        for event, expected, code in (
                ({'code': 6004, 'retry_after': 16}, 429, 'rate_limit_exceeded'),
                ({'code': 6020, 'retry_after': 16}, 429, 'upstream_queue'),
                ({'code': 'no_healthy_account', 'reason': 'restricted'}, 503, 'no_healthy_account'),
                ({'code': 'account_restricted'}, 503, 'account_restricted'),
                ({'code': 'unknown', 'message': 'private-error'}, 502, 'upstream_stream_error')):
            async def partial(request):
                return httpx.Response(200, content=OUTPUT + frame({'error': event}) + DONE)

            with self.subTest(event=event):
                grouppool.reset_state()
                self.calls.clear()
                self.behavior = partial
                result = await self.chat()
                self.assertEqual(len(self.calls), 1)
                self.assertEqual((result.status_code, result.json()['error']['code']), (expected, code))
                self.assertNotIn('partial', result.text)
                self.assertNotIn('private-', result.text)
                if expected == 429:
                    self.assertIn(int(result.headers['retry-after']), (15, 16))

    async def probe(self, content, status=200):
        async def reply(request):
            return httpx.Response(status, content=content)
        self.calls.clear()
        self.behavior = reply
        result = await tencent.probe_model({'access_token': 'test', 'uid': 'u', 'realm': 'cn'}, 'chat')
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn('private-', str(result))
        return result

    async def test_probe_checks_complete_events_and_immediate_errors_after_output(self):
        multiline = json.dumps(busy(), ensure_ascii=False, indent=2).encode()
        sse = b'data: ' + multiline.replace(b'\n', b'\r\ndata: ') + b'\r\n\r\n'
        for content in (multiline, sse, OUTPUT + frame(busy()) + DONE, OUTPUT + sse):
            async def split():
                for byte in content:
                    yield bytes([byte])
            result = await self.probe(split())
            self.assertEqual((result['status'], result['code'], result['reason'], result['retry_after']),
                             ('rate', '14003', 'model_busy', 30))
        document = {'error': {'code': 'no_healthy_account', 'reason': 'restricted', 'message': 'private-error'}}
        for status in (200, 503):
            result = await self.probe(json.dumps(document).encode(), status)
            self.assertEqual((result['status'], result['code']), ('error', '503'))
            self.assertIn('访问受限', result['message'])

    async def test_probe_is_bounded_and_does_not_parse_text_as_errors(self):
        async def pending():
            yield frame({'choices': [{'delta': {'content': json.dumps(busy())}}]}).rstrip() + b'\n'
            await asyncio.Event().wait()

        with patch.object(tencent, '_PROBE_TAIL_SECONDS', 0.02):
            result = await asyncio.wait_for(self.probe(pending()), timeout=2)
            self.assertEqual(result['status'], 'ok')
        result = await self.probe(OUTPUT.rstrip() + b'\ndata: [DONE]\n')
        self.assertEqual(result['status'], 'ok')
        with patch.object(tencent, '_PROBE_MAX_BYTES', 80):
            self.assertEqual((await self.probe(b'data: ' + b'x' * 90))['status'], 'error')

    async def test_probe_terminal_code_aliases_take_precedence_over_earlier_output(self):
        for payload, category, code in (({'error_code': 6004}, 'rate', '6004'),
                                        ({'errCode': 12153}, 'auth', '12153'),
                                        ({'error': {'errCode': 6020}}, 'rate', '6020'),
                                        ({'error': {'error_code': 401}}, 'auth', '401')):
            with self.subTest(payload=payload):
                result = await self.probe(OUTPUT + frame(payload) + DONE)
                self.assertEqual((result['status'], result['code']), (category, code))
        for payload in ({'success': True, 'errCode': 12153},
                        {'error_code': 0, 'data': {'errCode': 12153}},
                        {'choices': [{'delta': {'content': '{"errCode":12153}'}}], 'error_code': 6004}):
            result = await self.probe(OUTPUT + frame(payload) + DONE)
            self.assertEqual(result['status'], 'ok')

    async def test_multiline_group_stream_and_aggregate_use_the_same_error(self):
        for source, code in (({'error_code': 6004, 'retry_after': 70}, '6004'),
                             ({'errCode': 12153}, '12153'),
                             ({'code': 'no_healthy_account', 'reason': 'restricted'}, 'no_healthy_account')):
            event = multiline({'error': source})
            raw = OUTPUT + event + DONE
            self.assertEqual(str(grouppool._detect_first_chunk_error(event.decode())[0]), code)
            observer = grouppool._StreamErrorObserver()
            results = [seen for byte in raw if (seen := observer.feed(bytes([byte])))]
            self.assertEqual([str(item[0]) for item in results], [code])
            answer, error = tencent.aggregate_chat_sse(raw)
            self.assertIsNone(answer)
            self.assertEqual((str(error['code']), error['partial']), (code, True))
            self.assertEqual(json.loads(error['raw'])['error'], source)

    async def test_no_false_positive_for_success_or_mixed_output_in_any_reader(self):
        for obj in ({'success': True, 'code': 6020}, {'code': '0', 'data': {'code': 12153}},
                    {'choices': [{'delta': {'content': '{"code": 6004}'}}], 'error': {'code': 401}}):
            raw = OUTPUT + multiline(obj) + DONE
            self.assertIsNone(grouppool._StreamErrorObserver().feed(raw))
            self.assertIsNone(grouppool._detect_first_chunk_error(multiline(obj).decode()))
            self.assertIsNone(tencent.aggregate_chat_sse(raw)[1])
            errors = []
            gateway._scan_sse(raw.decode(), {}, errors)
            self.assertEqual(errors, [])
            self.assertEqual((await self.probe(raw))['status'], 'ok')


class EventBoundaryTest(unittest.TestCase):
    def test_single_line_is_immediate_and_multiline_is_bounded(self):
        reader = streamdecode.SSEEvents(40)
        self.assertEqual(reader.line('data: {"code":6004}')[0], {'code': 6004})
        self.assertIsNone(reader.line('data: {'))
        self.assertIsNone(reader.line(''))
        self.assertIsNone(reader.line('data: "error":{"code":12153}}'))
        for line in ('data: {', 'data: "error": {', 'data: "message":"long diagnostic text"'):
            self.assertIsNone(reader.line(line))
        self.assertTrue(reader.overflow)
        self.assertFalse(reader.parts)

    def test_scan_sse_carries_partial_events_and_skips_comments(self):
        pending = ''
        errors = []
        for line in ('data: {', ': heartbeat', 'data: "error": {"code":6004, "retry_after":70}', 'data: }'):
            pending, _ = gateway._scan_sse(pending + line + '\n', {}, errors)
        self.assertEqual(pending, '')
        self.assertEqual(errors[0]['retry_after'], 70)

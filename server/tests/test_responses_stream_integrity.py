"""Responses must not report EOF, partial actions, or empty upstream data as a completed turn."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient

from server import config, db, keysvc, security
from server.routers import gateway, responses


DONE = b'data: [DONE]\n\n'
SSE = 'text/event-stream'


def frame(value):
    return b'data: ' + json.dumps(value, ensure_ascii=False).encode() + b'\n\n'


def chunk(reason=None, **delta):
    return frame({'choices': [{'index': 0, 'delta': delta, 'finish_reason': reason}]})


def tool(args, name='lookup', index=0):
    return {'index': index, 'id': f'call_{index}', 'type': 'function',
            'function': {'name': name, 'arguments': args}}


class Parts(httpx.AsyncByteStream):
    def __init__(self, parts):
        self.parts = parts

    async def __aiter__(self):
        for part in self.parts:
            if isinstance(part, Exception):
                raise part
            yield part


class ResponsesIntegrityTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(
            config, DB_PATH=root / 'manager.db', USERS_FILE=root / 'users.json',
            AUTH_DIR=root / 'auths', UPSTREAM_CONFIG=root / 'config.json',
            WB2API_BASE='http://upstream.invalid', upstream_api_key=lambda: '',
        ))
        self.enterContext(patch.object(db, '_conn', None))
        self.addCleanup(lambda: db._conn and db._conn.close())
        self.enterContext(patch.dict(gateway._rate, clear=True))
        security.save_users({'secret': 'T' * 64, 'users': [], 'api_keys': []})
        from server.main import app
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.headers = {'Authorization': 'Bearer ' + keysvc.create_key('integrity')['key']}

    def request(self, *parts, mime=SSE, path='/v1/responses', status=200, stream=True):
        reply = httpx.Response(200, headers={'content-type': mime}, stream=Parts(parts))
        upstream = AsyncMock(return_value=reply)
        before = db.query_one('SELECT COUNT(*) FROM request_logs')[0]
        with patch.object(config, 'http_client', side_effect=lambda *_a, **_k:
                          httpx.AsyncClient(transport=httpx.MockTransport(upstream))):
            response = self.client.post(path, headers=self.headers, json={
                'input': 'hi', 'model': 'cn:glm-5.2', 'stream': stream,
                'tools': [{'type': 'function', 'name': 'lookup', 'parameters': {'type': 'object'}}],
            })
        upstream.assert_awaited_once()
        self.assertTrue(reply.is_closed)
        self.assertEqual(db.query_one('SELECT COUNT(*) FROM request_logs')[0], before + 1)
        self.row = db.query_one('SELECT status, error FROM request_logs ORDER BY id DESC LIMIT 1')
        self.assertEqual(response.status_code, 200 if stream else status)
        self.assertEqual(self.row['status'], status, response.text[:450])
        self.assertNotIn('private-detail', response.text + str(self.row['error']))
        if not stream:
            return response.json()
        self.events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
        self.types = [e['type'] for e in self.events]

    def terminal(self, kind):
        self.assertEqual(self.types[0], 'response.created')
        self.assertEqual(self.types[-1], 'response.' + kind)
        self.assertEqual(sum(t in {'response.failed', 'response.completed', 'response.incomplete'}
                             for t in self.types), 1)
        return self.events[-1]['response']

    def failed(self, *parts, code='upstream_truncated', status=502, **kwargs):
        self.request(*parts, status=status, **kwargs)
        result = self.terminal('failed')
        self.assertEqual(result['error']['code'], code)
        detail = json.loads(self.row['error'])
        self.assertEqual(detail['http_status'], 200)
        self.assertEqual(detail['error']['code'], code)
        self.assertNotIn('response.function_call_arguments.done', self.types)
        self.assertFalse(any('call' in item['type'] for item in result['output']))

    def test_eof_is_not_an_implicit_success_even_with_valid_tool_json(self):
        for raw in (b'', b': heartbeat\n\n', chunk(content='half'), chunk('other', content='half'),
                    chunk(tool_calls=[tool('{"n":')]), chunk(tool_calls=[tool('{"n":1}')]),
                    chunk(content='half') + b'data: {"error":'):
            with self.subTest(raw=raw):
                self.failed(raw)
                self.assertNotIn('response.output_item.done', self.types)

    def test_no_answer_in_role_only_and_usage_only_streams(self):
        for raw in (b'', chunk(role='assistant'), frame({'choices': [], 'usage': {'total_tokens': 2}}),
                    chunk('stop', content='  \n'), chunk('tool_calls', content='preamble')):
            with self.subTest(raw=raw):
                self.failed(raw + DONE, code='upstream_empty')

    def test_short_read_overrides_finish_but_not_a_completed_done_marker(self):
        text = chunk('stop', content='hello')
        for part in (b'', text, chunk(tool_calls=[tool('{"n":')])):
            for exception in (httpx.RemoteProtocolError('private-detail'), OSError('private-detail')):
                with self.subTest(part=part, exception=exception):
                    self.failed(part, exception)
        self.request(text, DONE, AssertionError('read after DONE'))
        self.assertEqual(self.terminal('completed')['output'][0]['content'][0]['text'], 'hello')

    def test_explicit_gateway_failure_beats_pending_finish(self):
        self.failed(chunk('stop', content='half'), frame({'error': {
            'code': 'upstream_truncated', 'message': 'private-detail'}}), DONE)
        self.failed(chunk('stop', content='half'), frame({
            'code': 11128, 'msg': 'Illegal API invocation from an unapproved channel',
            'requestId': 'private-detail'}), DONE, code='channel_check_rejected', status=400)

    def test_done_cannot_override_an_error_event_or_abnormal_finish(self):
        for raw in (b'event: error\ndata: private-detail\n\n',
                    b'event:error\ndata: {"message":"private-detail"}\n\n'):
            self.failed(chunk('stop', content='partial'), raw, DONE)
        self.failed(chunk('error', tool_calls=[tool('{}')]), DONE)
        self.assertNotIn('response.output_item.added', self.types)

    def test_late_failure_prevents_delivery_even_following_a_stop(self):
        first = chunk('stop', tool_calls=[tool('{}')])
        self.failed(first, chunk('error'), chunk('stop'), DONE)
        self.failed(first, frame({'type': 'error', 'message': 'private-detail'}),
                    DONE, code='upstream_error')
        self.failed(first, chunk(refusal='private-detail'), DONE, code='upstream_refusal')
        self.request(first, chunk('content_filter'), chunk('stop'), DONE)
        result = self.terminal('incomplete')
        self.assertEqual(result['incomplete_details']['reason'], 'content_filter')
        self.assertEqual(result['output'], [])
        self.assertNotIn('response.output_item.added', self.types)

    def test_refusal_does_not_become_a_reasoning_answer(self):
        obj = {'choices': [{'message': {'refusal': 'private-detail',
                                       'reasoning_content': 'private-detail',
                                       'tool_calls': [tool('{}')]}, 'finish_reason': 'stop'}]}
        self.failed(frame(obj), DONE, code='upstream_refusal')
        body = self.request(json.dumps(obj).encode(), mime='application/json', stream=False, status=502)
        self.assertEqual(body['error']['code'], 'upstream_refusal')

    def test_message_after_a_tool_has_the_same_index_as_in_the_final_array(self):
        first = chunk(tool_calls=[tool('{}')])
        for finish in ('tool_calls', 'length', 'content_filter'):
            with self.subTest(finish=finish):
                self.request(first, chunk(content='a'), chunk(finish, content='b'), DONE)
                complete = finish == 'tool_calls'
                result = self.terminal('completed' if complete else 'incomplete')
                self.assertEqual(len(result['output']), 2 if complete else 1)
                self.assertEqual(result['output'][-1]['content'][0]['text'], 'ab')
                added = [e['output_index'] for e in self.events if e['type'] == 'response.output_item.added']
                self.assertEqual(added, list(range(len(result['output']))))
                for event in self.events:
                    if 'output_index' in event:
                        item = result['output'][event['output_index']]
                        self.assertEqual(item['id'], event.get('item_id') or event['item']['id'])

    def test_message_snapshots_do_not_repeat_text_or_tools(self):
        snapshot = frame({'choices': [{'message': {
            'content': 'check', 'tool_calls': [tool('{"n":1}')]}}]})
        for prefix in (b'', chunk(role='assistant'), chunk(content=' \n'),
                       chunk(content='check'), chunk(tool_calls=[tool('{"n":1}')])):
            with self.subTest(prefix=prefix):
                self.request(prefix, snapshot, snapshot, chunk('tool_calls'), DONE)
                items = self.terminal('completed')['output']
                self.assertEqual(len(items), 2)
                self.assertEqual([i['arguments'] for i in items if i['type'] == 'function_call'],
                                 ['{"n":1}'])
                self.assertEqual([i['content'][0]['text'].strip() for i in items if i['type'] == 'message'],
                                 ['check'])
                self.assertEqual(self.types.count('response.function_call_arguments.done'), 1)

    def test_json_and_stream_reject_ambiguous_or_partial_batches_together(self):
        too_many = [tool('{}', index=i) for i in range(responses.MAX_OUTPUT_ITEMS + 1)]
        for calls in (too_many, [tool('{}'), tool('{"n":', index=1)], [tool('{"a":1,"a":2}')],
                      [tool('{"n":NaN}')], [tool('{"n":Infinity}')]):
            with self.subTest(size=len(calls), first=calls[0]):
                self.failed(chunk('tool_calls', tool_calls=calls), DONE, code='invalid_tool_arguments')
                self.assertNotIn('response.output_item.added', self.types)
                doc = {'choices': [{'message': {'tool_calls': calls}, 'finish_reason': 'tool_calls'}]}
                body = self.request(json.dumps(doc).encode(), mime='application/json', stream=False,
                                    status=502)
                self.assertEqual(body['error']['code'], 'invalid_tool_arguments')
                self.assertNotIn('output', body)

    def test_nonstream_invalid_reply_logs_one_failure_without_raw_body(self):
        for raw, code in (
            (b'<html>private-detail</html>', 'upstream_invalid_body'),
            (b'{"choices":[null]}', 'upstream_invalid_body'),
            (b'{}', 'upstream_empty'),
            (b'{"choices":[{"message":{"content":" "}}]}', 'upstream_empty'),
            (b'{"choices":[{"message":{"content":"private-detail"},"finish_reason":"error"}]}',
             'upstream_truncated'),
        ):
            with self.subTest(raw=raw):
                body = self.request(raw, mime='application/json', stream=False, status=502)
                self.assertEqual(body['error']['code'], code)
                self.assertEqual(json.loads(self.row['error'])['error']['code'], code)

    def test_damaged_final_event_cannot_be_hidden_by_a_stop_reason(self):
        first = chunk('stop', content='half')
        for broken in (b'data: {"error":', b'data: {"error":{"code":"part'):
            with self.subTest(broken=broken):
                self.failed(first, broken)
                self.failed(first, broken + b'\n\n', DONE)
        multi = b'data: {"choices":\ndata: [{"delta":{"content":"yes"},"finish_reason":"stop"}]}\n\n'
        self.request(multi + DONE + b'data: {"trailing":')
        self.assertEqual(self.terminal('completed')['output'][0]['content'][0]['text'], 'yes')

    def test_interrupted_tool_batch_never_reaches_the_client(self):
        for call in (tool('{"n":', index=1), tool('{}', name='', index=1), tool('[]', index=1),
                     {'function': 'invalid'}, tool(123, index=1), tool('{}', index=-1)):
            with self.subTest(call=call):
                self.failed(chunk('tool_calls', tool_calls=[tool('{}'), call]), DONE,
                            code='invalid_tool_arguments')
                self.assertNotIn('response.output_item.added', self.types)
                self.assertNotIn('response.output_item.done', self.types)

    def test_incomplete_tool_turn_does_not_emit_calls_in_either_format(self):
        for reason in ('length', 'content_filter'):
            for args in ('{"n":', '{"n":1}'):
                with self.subTest(reason=reason, args=args):
                    calls = [tool(args)]
                    self.request(chunk(reason, tool_calls=calls), DONE)
                    self.assertEqual(self.terminal('incomplete')['output'], [])
                    self.assertNotIn('response.output_item.done', self.types)
                    obj = responses.to_responses_object({
                        'choices': [{'finish_reason': reason, 'message': {'tool_calls': calls}}],
                    }, 'm', 'resp_x')
                    self.assertEqual((obj['status'], obj['output']), ('incomplete', []))

    def test_normal_eof_and_explicit_done_keep_text_usage_and_tools(self):
        usage = frame({'choices': [], 'usage': {'prompt_tokens': 20, 'completion_tokens': 3}})
        self.request(chunk('stop', content='yes') + usage.rstrip())
        result = self.terminal('completed')
        self.assertEqual(result['usage']['total_tokens'], 23)
        self.assertEqual(result['output'][0]['content'][0]['text'], 'yes')
        raw = chunk(tool_calls=[tool('{"n":')]) + chunk(tool_calls=[tool('1}', name='')]) + DONE
        self.request(*(bytes([b]) for b in raw), path='/responses')
        result = self.terminal('completed')
        self.assertEqual(len(result['output']), 1)
        self.assertEqual(result['output'][0]['arguments'], '{"n":1}')
        self.assertEqual(self.types.count('response.function_call_arguments.done'), 1)

    def test_stream_request_can_receive_a_complete_chat_message(self):
        msg = {'choices': [{'message': {'role': 'assistant', 'content': '你好'}, 'finish_reason': 'stop'}]}
        plain = json.dumps(msg, indent=2, ensure_ascii=False).encode()
        for mime, raw in (('application/json; charset=utf-8', plain), ('application/vendor+json', plain),
                          ('application/json', frame(msg) + DONE), (SSE, frame(msg) + DONE)):
            with self.subTest(mime=mime, wire=raw[:7]):
                self.request(*(bytes([b]) for b in raw), mime=mime)
                self.assertEqual(self.terminal('completed')['output'][0]['content'][0]['text'], '你好')
        self.failed(plain[:-1], mime='application/json')
        self.failed(b'{"choices":[{"delta":{"content":"half"}}]}', mime='application/json')

    def test_complete_parallel_calls_have_no_delta_indices(self):
        calls = [tool('{"n":1}'), tool('{"n":2}', index=1)]
        for c in calls:
            del c['index']
        doc = {'choices': [{'message': {'role': 'assistant', 'tool_calls': calls}}]}
        self.request(json.dumps(doc).encode(), mime='application/json')
        items = self.terminal('completed')['output']
        self.assertEqual([i['arguments'] for i in items], ['{"n":1}', '{"n":2}'])
        self.assertEqual([i['call_id'] for i in items], ['call_0', 'call_1'])

    def test_client_disconnect_does_not_generate_an_upstream_failure(self):
        self.failed(frame({'error': {'message': gateway.CLIENT_DISCONNECTED}}), code='upstream_error')
        with patch.object(responses.Request, 'is_disconnected', AsyncMock(return_value=True)):
            self.request(chunk(content='half'))
        self.assertEqual(self.types, [])
        self.assertEqual(self.row['error'], gateway.CLIENT_DISCONNECTED)

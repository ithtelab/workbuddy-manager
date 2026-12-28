"""#600 内置搜索协议、版本隔离与审计。只用内存中的上游响应。"""
from __future__ import annotations

import asyncio
import json
import unittest
from collections import OrderedDict
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import Request

from server import keysvc, upstreamsvc
from server.routers import anthropic, gateway
from server.services import grouppool, spendguard, tap

_TOOL = {'type': 'web_search_20250305', 'name': 'web_search'}
_QUERY = '天气 "test"'
_PROMPT = 'Perform a web search for the query: ' + _QUERY
_BASE = 'http://127.0.0.1:9876'
_RESULT = {'title': '真实网页', 'url': 'https://docs.example.org/one', 'snippet': '真实摘要'}


def _messages(content=_PROMPT, **changes):
    return {'model': 'test', 'max_tokens': 100, 'tools': [_TOOL],
            'messages': [{'role': 'user', 'content': content}], **changes}


def _request(body, path='/v1/messages'):
    async def receive():
        return {'type': 'http.request', 'body': json.dumps(body).encode(), 'more_body': False}
    return Request({'type': 'http', 'path': path, 'method': 'POST', 'scheme': 'http',
                    'client': ('127.0.0.1', 8080), 'query_string': b'',
                    'headers': [(b'x-anthropic-api-key', b'wbk_client_private'),
                                (b'authorization', b'Bearer wbk_client_private')]}, receive)


def _events(response):
    assert response.media_type == 'text/event-stream'
    events = []
    for frame in response.body.decode().rstrip().split('\n\n'):
        name, data = frame.split('\n')
        event = json.loads(data.removeprefix('data: '))
        assert name == 'event: ' + event['type']
        events.append(event)
    return events


class SearchTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.key = {'id': 1, 'enabled': True, 'expires_at': 0, 'quota': 0, 'used_tokens': 0,
                    'quota_credit': 0, 'ip_allowlist': [], 'max_ips': 0, 'models': [],
                    'upstream_id': 4, 'rpm_limit': 100}
        self.enterContext(patch.object(keysvc, 'resolve', return_value=self.key))
        self.enterContext(patch.object(anthropic, 'get_security_config', return_value={}))
        self.enterContext(patch.object(gateway, 'get_security_config', return_value={}))
        self.enterContext(patch.object(gateway, '_rate', OrderedDict()))
        self.enterContext(patch.object(gateway, '_log_ip'))
        self.mapped = self.enterContext(patch.object(gateway, '_map_model', return_value=None))
        self.resolve = self.enterContext(patch.object(upstreamsvc, 'resolve_for_key',
            return_value={'base_url': _BASE, 'api_key': 'up_private'}))
        self.enterContext(patch.object(tap, 'enabled', return_value=True))
        self.capture = self.enterContext(patch.object(tap, 'capture'))
        self.real_record = gateway._record
        self.record = self.enterContext(patch.object(gateway, '_record'))
        self.client = AsyncMock()
        self.client.post.return_value = httpx.Response(
            200, json={'code': 0, 'results': [_RESULT]}, headers={'X-WB-Group-Account': 'uid12345'})
        self.pool = self.enterContext(patch.object(grouppool, 'upstream_client'))
        self.pool.return_value.__aenter__.return_value = self.client

    async def test_search_uses_only_query_and_bound_account(self):
        body = _messages([{'type': 'text', 'text': _PROMPT + '\n\nprivate instructions'}],
                         tool_choice={'type': 'tool', 'name': 'web_search'}, system='private system',
                         type='other', realm='cn', max_results=123)
        response = await anthropic.messages(_request(body))
        self.assertEqual(response.status_code, 200)
        self.resolve.assert_called_once_with(self.key)
        self.client.post.assert_awaited_once()
        args, kwargs = self.client.post.await_args
        self.assertEqual(args, (_BASE + '/v1/tools/search',))
        self.assertEqual(kwargs['json'], {'query': _QUERY, 'max_results': 8, 'type': 'text2text'})
        headers = kwargs['headers']
        self.assertEqual(headers['Authorization'], 'Bearer up_private')
        self.assertEqual(headers['X-WB-Want-Account'], '1')
        self.assertEqual(headers['X-WB-Search-Attempts'], '1')
        self.assertNotIn('wbk_client_private', str(headers))
        self.assertNotIn('X-WB-Group-Account', response.headers)
        doc = json.loads(response.body)
        call, result, text = doc['content']
        self.assertEqual(call['type'], 'server_tool_use')
        self.assertTrue(call['id'].startswith('srvtoolu_'))
        self.assertEqual(call['input'], {'query': _QUERY})
        self.assertEqual(result, {'type': 'web_search_tool_result', 'tool_use_id': call['id'],
                                   'content': [{'type': 'web_search_result', 'url': _RESULT['url'],
                                                'title': _RESULT['title']}]})
        self.assertIn(_RESULT['snippet'], text['text'])
        self.assertEqual(doc['usage'], {'input_tokens': 0, 'output_tokens': 0,
                                        'server_tool_use': {'web_search_requests': 1}})
        self.record.assert_called_once()
        self.assertEqual(self.record.call_args.args[4:7], (200, 0, 0))
        self.assertEqual(self.record.call_args.kwargs['protocol'], 'anthropic')
        self.assertEqual(self.record.call_args.kwargs['account'], 'uid12345')
        self.assertFalse(self.record.call_args.kwargs['account_expected'])
        self.capture.assert_called_once()
        captured = self.capture.call_args.kwargs
        self.assertEqual(captured['trace_id'], headers['X-Trace-ID'])
        self.assertEqual(captured['client_response'], doc)
        self.assertEqual(captured['upstream_body'], kwargs['json'])

    async def test_sse_block_order_and_single_request(self):
        response = await anthropic.messages(_request(_messages(stream=True)))
        events = _events(response)
        self.assertEqual([e['type'] for e in events], [
            'message_start', 'content_block_start', 'content_block_delta', 'content_block_stop',
            'content_block_start', 'content_block_stop', 'content_block_start',
            'content_block_delta', 'content_block_stop', 'message_delta', 'message_stop'])
        self.assertEqual([e['index'] for e in events[1:9]], [0, 0, 0, 1, 1, 2, 2, 2])
        self.assertEqual(events[0]['message']['content'], [])
        self.assertEqual(json.loads(events[2]['delta']['partial_json']), {'query': _QUERY})
        self.assertEqual(events[4]['content_block']['tool_use_id'], events[1]['content_block']['id'])
        self.assertEqual(events[4]['content_block']['content'][0]['url'], _RESULT['url'])
        self.assertIn(_RESULT['title'], events[7]['delta']['text'])
        self.assertEqual(events[-2]['delta']['stop_reason'], 'end_turn')
        self.assertEqual(events[-2]['usage']['server_tool_use']['web_search_requests'], 1)
        self.assertEqual(response.body.count(b'web_search_requests'), 1)
        self.client.post.assert_awaited_once()
        self.record.assert_called_once()
        self.assertEqual(self.capture.call_args.kwargs['client_response'], response.body.decode())

    async def test_normal_chat_custom_tool_history_and_tool_choice(self):
        for body in (
            _messages('ordinary text'), _messages('Explain: ' + _PROMPT),
            _messages([{'type': 'tool_result', 'content': _PROMPT}]),
            _messages(tools=[{'name': 'web_search', 'input_schema': {'type': 'object'}}]),
            _messages(tools=[{**_TOOL, 'name': 'custom'}]),
            _messages(tools=[{**_TOOL, 'allowed_callers': ['code_execution_20250825']}]),
            _messages(tool_choice={'type': 'none'}),
            _messages(tool_choice={'type': 'tool', 'name': 'custom'}),
            _messages(messages=[{'role': 'user', 'content': _PROMPT},
                                {'role': 'assistant', 'content': 'done'},
                                {'role': 'user', 'content': 'continue'}]),
        ):
            self.assertIsNone(anthropic._extract_web_search_query(body))
        # 真实走到原转换入口，不能把普通对话拦成搜索。
        with patch.object(anthropic, 'to_openai_request', side_effect=ValueError('chat')) as convert:
            await anthropic.messages(_request(_messages('ordinary text')))
            convert.assert_called_once()
        self.client.post.assert_not_called()

    async def test_real_key_constraints_and_rpm(self):
        for field, value, status in [('quota', 1, 429), ('models', ['other'], 400),
                                     ('ip_allowlist', ['192.0.2.1'], 400), ('realm', 'global', 400)]:
            with patch.dict(self.key, {field: value, 'used_tokens': 1}):
                response = await anthropic.messages(_request(_messages()))
                self.assertEqual(response.status_code, status)
        self.resolve.assert_not_called()
        self.key['rpm_limit'] = 1
        self.assertEqual((await anthropic.messages(_request(_messages()))).status_code, 200)
        denied = await anthropic.messages(_request(_messages()))
        self.assertEqual(denied.status_code, 429)
        self.assertIn('Retry-After', denied.headers)
        self.client.post.assert_awaited_once()

    async def test_error_mapping_does_not_expose_upstream_secrets_or_fake_results(self):
        for value, expected in (
            (httpx.Response(429, headers={'Retry-After': '15'}, text='sensitive'), 429),
            (httpx.Response(503, text='sensitive'), 503),
            (httpx.Response(401, text='sensitive'), 502),
            (httpx.Response(403, text='sensitive'), 502),
            (httpx.Response(200, json={'code': 15001, 'msg': 'sensitive'}), 502),
            (httpx.Response(200, json={'code': 9, 'msg': 'sensitive', 'results': [_RESULT]}), 502),
            (httpx.Response(200, json={'results': []}), 502),
            (httpx.Response(200, json={'code': 0, 'results': ['sensitive']}), 502),
            (httpx.Response(200, json={'code': 0, 'error': 'sensitive', 'results': []}), 502),
            (httpx.Response(200, json={'code': 0, 'results': 'sensitive'}), 502),
            (httpx.Response(200, text='sensitive'), 502),
            (httpx.ConnectError('sensitive'), 502),
        ):
            for stream in (False, True):
                self.record.reset_mock()
                self.capture.reset_mock()
                self.client.post.reset_mock()
                self.client.post.side_effect = [value]
                response = await anthropic.messages(_request(_messages(stream=stream)))
                self.assertEqual(response.status_code, expected)
                if stream:
                    events = _events(response)
                    self.assertEqual([e['type'] for e in events], ['error', 'message_stop'])
                    error = events[0]['error']
                else:
                    error = json.loads(response.body)['error']
                self.assertEqual(error['type'], 'rate_limit_error' if expected == 429 else 'api_error')
                if expected == 429:
                    self.assertEqual(response.headers['retry-after'], '15')
                self.assertNotIn(b'sensitive', response.body)
                self.assertNotIn('sensitive', str(self.record.call_args))
                self.assertNotIn('sensitive', str(self.capture.call_args))
                self.assertNotIn(b'web_search_tool_result', response.body)
                self.client.post.assert_awaited_once()
                self.record.assert_called_once()
                self.assertEqual(self.record.call_args.args[4], expected)
                self.capture.assert_called_once()

    async def test_search_cooling_keeps_wait_and_safe_reason(self):
        for stream in (False, True):
            self.client.post.return_value = httpx.Response(503, headers={'Retry-After': '312'},
                json={'error': 'private diagnostic', 'code': 'no_healthy_account', 'reason': 'cooling'})
            response = await anthropic.messages(_request(_messages(stream=stream)))
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.headers['retry-after'], '312')
            error = (_events(response)[0] if stream else json.loads(response.body))['error']
            self.assertEqual(error['code'], 'no_healthy_account')
            self.assertEqual(error['reason'], 'cooling')
            self.assertNotIn('private diagnostic', str(self.capture.call_args))

    async def test_binding_unavailable_and_cancelled(self):
        self.resolve.side_effect = upstreamsvc.UpstreamUnavailable('private group name')
        response = await anthropic.messages(_request(_messages(stream=True)))
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(b'private group', response.body)
        self.client.post.assert_not_called()
        self.record.reset_mock()
        self.capture.reset_mock()
        self.resolve.side_effect = None
        self.client.post.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await anthropic.messages(_request(_messages(stream=True)))
        self.pool.return_value.__aexit__.assert_awaited_once()
        self.record.assert_called_once()
        self.assertEqual(self.record.call_args.args[9], gateway.CLIENT_DISCONNECTED)
        self.capture.assert_called_once()

    async def test_credit_reserve_keeps_safe_code_for_chat_and_search(self):
        self.enterContext(patch.object(anthropic.imagebudget, 'apply'))
        for search in (False, True):
            for stream in (False, True):
                with self.subTest(search=search, stream=stream):
                    self.record.reset_mock()
                    self.capture.reset_mock()
                    failure = httpx.Response(503, json={
                        'error': {'code': 'credit_reserve', 'message': 'private balance and account'},
                        'usage': {'prompt_tokens': 77, 'credit': 5}})
                    self.client.post.return_value = failure
                    self.pool.return_value.send = AsyncMock(return_value=failure)
                    self.pool.return_value.aclose = AsyncMock()
                    body = _messages(stream=stream, tools=[_TOOL] if search else [])
                    response = await anthropic.messages(_request(body))
                    self.assertEqual(response.status_code, 503)
                    if stream:
                        events = _events(response)
                        self.assertEqual([e['type'] for e in events], ['error', 'message_stop'])
                        doc = events[0]
                    else:
                        doc = json.loads(response.body)
                    self.assertEqual(doc['type'], 'error')
                    self.assertEqual(doc['error']['code'], spendguard.CODE)
                    self.assertEqual(doc['error']['message'], spendguard.MESSAGE)
                    self.assertNotIn(b'private balance', response.body)
                    self.record.assert_called_once()
                    self.assertEqual(self.record.call_args.args[4:7], (503, 0, 0))
                    self.assertFalse(self.record.call_args.kwargs['account_expected'])
                    self.assertNotIn('private balance', str(self.record.call_args))
                    self.capture.assert_called_once()
                    self.assertNotIn('private balance', str(self.capture.call_args))

    async def test_mapped_model_or_key_scopes_search_and_never_retries_old_server(self):
        for realm, mapped, target in (('', 'global:real', 'global'), ('cn', None, 'cn'),
                                      ('global', 'global:real', 'global'), ('', 'cn:real', 'cn')):
            self.key['realm'] = realm
            self.mapped.return_value = mapped
            response = await anthropic.messages(_request(_messages()))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(json.loads(response.body)['model'], 'test')
            args, kwargs = self.client.post.await_args
            self.assertEqual(args, (_BASE + '/v1/tools/search/' + target,))
            self.assertEqual(kwargs['json']['realm'], target)
        self.client.post.reset_mock()
        self.client.post.return_value = httpx.Response(404)
        response = await anthropic.messages(_request(_messages()))
        self.assertEqual(response.status_code, 503)
        self.assertIn('升级', response.body.decode())
        self.client.post.assert_awaited_once()

    async def test_direct_search_scoped_and_conflicts_rejected(self):
        self.key['realm'] = 'global'
        for changes in ({'realm': 'cn'}, {'realm': None}, {'Realm': 'cn'}, {'TYPE': 'other'}):
            response = await gateway.tools_search(_request({'query': 'q', **changes}, '/v1/tools/search'))
            self.assertEqual(response.status_code, 400)
        self.client.post.assert_not_called()
        self.record.side_effect = self.real_record
        with patch.object(gateway.db, 'add_request_log') as log, patch.object(keysvc, 'touch') as touch:
            response = await gateway.tools_search(_request({'query': 'q'}, '/v1/tools/search'))
            log.assert_called_once()
            self.assertEqual(log.call_args.kwargs['realm'], 'global')
            self.assertEqual(log.call_args.kwargs['model'], '')
            touch.assert_called_once_with(self.key, '127.0.0.1', 0, None)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('x-wb-group-account', response.headers)
        self.assertEqual(self.client.post.await_args.args[0], _BASE + '/v1/tools/search/global')
        self.assertEqual(self.client.post.await_args.kwargs['json'], {'query': 'q', 'realm': 'global'})

    async def test_direct_search_not_supported_or_cancelled_logs_once(self):
        self.key['realm'] = 'cn'
        self.client.post.side_effect = [httpx.Response(405), asyncio.CancelledError()]
        response = await gateway.tools_search(_request({'query': 'q'}, '/v1/tools/search'))
        self.assertEqual(response.status_code, 503)
        self.record.assert_called_once()
        self.client.post.assert_awaited_once()
        self.record.reset_mock()
        with self.assertRaises(asyncio.CancelledError):
            await gateway.tools_search(_request({'query': 'q'}, '/v1/tools/search'))
        self.record.assert_called_once()
        self.assertEqual(self.record.call_args.args[9], gateway.CLIENT_DISCONNECTED)

    async def test_arguments_checked_without_upstream_request(self):
        for changes in ({'max_uses': 0}, {'max_uses': True}, {'blocked_domains': 'example.com'},
                        {'allowed_domains': ['https://example.org']}, {'allowed_domains': ['*.example.org']},
                        {'allowed_domains': ['x.org'], 'blocked_domains': ['y.org']}):
            response = await anthropic.messages(_request(_messages(tools=[{**_TOOL, **changes}])))
            self.assertEqual(response.status_code, 400)
        for invalid in ('Perform a web search for the query: \n\nprivate', _PROMPT + '\ud800'):
            response = await anthropic.messages(_request(_messages(invalid)))
            self.assertEqual(response.status_code, 400)
        self.resolve.assert_not_called()

    async def test_filters_are_enforced_on_results_and_non_web_urls_are_removed(self):
        rows = [_RESULT, _RESULT, *[{'url': u} for u in (
            'javascript:alert(1)', 'https://user:pw@example.org/one', 'https://notexample.org/one',
            'https://example.org/other', 'https://example.org/one/../private', 'https://[invalid/one')],
            {'url': 'https://example.org/one/two', 'title': '<img src=x>', 'snippet': '![x](invalid)'}]
        self.client.post.return_value = httpx.Response(200, json={'code': 0, 'results': rows})
        tool = {'type': 'web_search_20260209', 'name': 'web_search', 'allowed_domains': ['example.org/one']}
        response = await anthropic.messages(_request(_messages(tools=[tool])))
        results, text = json.loads(response.body)['content'][1:]
        self.assertEqual(self.client.post.await_args.kwargs['json']['allowed_domains'], ['example.org/one'])
        self.assertEqual([r['url'] for r in results['content']], [_RESULT['url'], 'https://example.org/one/two'])
        self.assertNotIn('<img', text['text'])
        self.assertNotIn('![', text['text'])
        body = _messages(tools=[{**_TOOL, 'blocked_domains': ['example.org']}])
        results = json.loads((await anthropic.messages(_request(body))).body)['content'][1]
        self.assertEqual([r['url'] for r in results['content']], ['https://notexample.org/one'])

    async def test_idna_paths_and_subdomains_use_the_same_filter_on_both_sides(self):
        urls = ['https://faß.example/a/docs/', 'https://m.xn--fa-hia.example/b/docs/path',
                'https://fass.example/b/docs/path', 'https://faß.example/b/other/']
        self.client.post.return_value = httpx.Response(
            200, json={'code': 0, 'results': [{'url': url} for url in urls]})
        body = _messages(tools=[{**_TOOL, 'allowed_domains': ['Faß.example/*/docs/']}])
        response = await anthropic.messages(_request(body))
        self.assertEqual(self.client.post.await_args.kwargs['json']['allowed_domains'],
                         ['xn--fa-hia.example/*/docs/'])
        self.assertEqual([r['url'] for r in json.loads(response.body)['content'][1]['content']], urls[:2])

    async def test_null_go_results_and_max_results(self):
        for results, count in ((None, 0), ([{'url': f'https://example.org/{i}'} for i in range(20)], 8)):
            self.client.post.return_value = httpx.Response(200, json={'code': 0, 'results': results})
            response = await anthropic.messages(_request(_messages()))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(json.loads(response.body)['content'][1]['content']), count)

    async def test_local_group_never_falls_back_to_other_realm_or_chat(self):
        client = grouppool.GroupPoolClient({'auth_dir': 'offline', 'id': 91})
        self.enterContext(patch.object(grouppool, '_load_group_accounts', return_value=[{}]))
        select = self.enterContext(patch.object(grouppool, '_select_next_account', return_value=None))
        chat = self.enterContext(patch.object(client, '_handle_chat'))
        url = _BASE + '/v1/tools/search/global'
        for body in ({'query': 'q'}, {'query': 'q', 'realm': 'cn'}):
            self.assertEqual((await client.post(url, json=body)).status_code, 400)
        select.assert_not_called()
        req = client.build_request('POST', url, json={'query': 'q', 'realm': 'global'})
        self.assertEqual((await client.send(req)).status_code, 503)
        select.assert_called_once()
        self.assertEqual(select.call_args.kwargs['target_realm'], 'global')
        chat.assert_not_called()

    async def test_local_group_search_sends_at_most_once(self):
        group = grouppool.GroupPoolClient({'auth_dir': 'offline', 'id': 92})
        self.pool.return_value.__aenter__.return_value = group
        accounts = [{'uid': r + '12345678', 'realm': r, 'pick_weight': 1, 'expires_at': 0,
                     'access_token': 'mock-token', 'refresh_token': ''}
                    for r in ['cn', 'global']]
        self.enterContext(patch.object(grouppool, '_load_group_accounts', return_value=accounts))
        self.enterContext(patch.object(grouppool, '_account_paused', return_value=False))
        self.enterContext(patch.object(grouppool.tencent, 'build_chat_headers_for_account',
                                       side_effect=lambda acct: (acct['realm'], None, {})))
        account_client = self.enterContext(patch.object(group, '_open_account_client'))
        account_client.return_value.__aenter__.return_value = self.client
        for outcome, status in (
            (httpx.Response(401), 503), (httpx.Response(403), 503), (httpx.Response(429), 429),
            (httpx.Response(200, json={'code': 15001}), 429), (httpx.ConnectError('offline'), 502),
            (httpx.Response(200, text='invalid'), 502), (httpx.Response(200, json={'code': 0, 'results': []}), 200)
        ):
            self.client.post.reset_mock()
            self.client.post.side_effect = [outcome]
            with patch.object(grouppool, '_runtime_by_group', {}):
                response = await anthropic.messages(_request(_messages()))
            self.assertEqual(response.status_code, status, outcome)
            if isinstance(outcome, httpx.Response) and outcome.status_code == 403:
                # An unclassified denial pauses this account without declaring the login dead.
                self.assertEqual(json.loads(response.body)['error']['reason'], 'cooling')
                self.assertGreater(int(response.headers['retry-after']), 0)
            self.client.post.assert_awaited_once()
            self.assertEqual(self.client.post.await_args.kwargs['headers'], {'Accept': 'application/json'})
        self.client.post.side_effect = [httpx.Response(200, json={'code': 0, 'results': []})]
        with patch.object(grouppool, '_runtime_by_group', {}):
            response = await anthropic.messages(_request(_messages(model='global:test')))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.post.await_args.args[0],
                         grouppool.AGENTTOOL_BASE_GLOBAL + grouppool.AGENTTOOL_SEARCH_PATH)
        self.assertEqual(self.record.call_args.kwargs['account'], 'global12')


class HeaderRedactionTest(unittest.TestCase):
    def test_anthropic_alt_api_key_is_masked_in_taps(self):
        headers = tap.redact_headers([('X-Anthropic-Api-Key', 'wbk_client_private')])
        self.assertNotIn('wbk_client_private', str(headers))
        self.assertIn('***', headers['X-Anthropic-Api-Key'])

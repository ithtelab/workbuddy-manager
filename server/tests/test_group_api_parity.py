"""独立账号组直连时的模型能力、工具限制和消息协议。"""
from __future__ import annotations

import copy
import json
import unittest
from unittest import mock

import httpx
from starlette.requests import Request

from server.routers import anthropic, gateway, responses
from server.services import grouppool, tencent
from server.tests.test_anthropic_search import _messages, _request
from server.tests.test_issue510_group_key_routing import _sse_chat_bytes
from server.tests.test_local_single_account import SingleGroupFixture


def _function(name):
    return {'type': 'function', 'function': {'name': name}}


class GroupRequestTests(SingleGroupFixture, unittest.IsolatedAsyncioTestCase):
    async def test_named_tool_from_each_protocol_and_serial_calls(self):
        sent = []

        async def capture(request):
            sent.append(json.loads(request.content))
            return httpx.Response(200, content=_sse_chat_bytes())

        self.behavior = capture
        anthropic_body = anthropic.to_openai_request({
            'model': 'm', 'messages': [{'role': 'user', 'content': 'Hello'}], 'max_tokens': 200,
            'tools': [{'name': 'read_doc', 'input_schema': {'type': 'object'}}],
            'tool_choice': {'type': 'tool', 'name': 'read_doc', 'disable_parallel_tool_use': True},
        })
        responses_body = responses.to_chat_request({
            'model': 'm', 'input': 'Hello', 'parallel_tool_calls': False,
            'tools': [{'type': 'function', 'name': 'read_doc', 'parameters': {'type': 'object'}}],
            'tool_choice': {'type': 'function', 'name': 'read_doc'},
        })
        chat_body = {'model': 'm', 'tools': [_function('read_doc')],
                     'tool_choice': _function('read_doc'), 'parallel_tool_calls': False}
        for body in (anthropic_body, responses_body, chat_body):
            original = copy.deepcopy(body)
            result = await self.client.post('/v1/chat/completions', json=body)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(body, original)
            self.assertEqual(sent[-1]['tool_choice'], 'read_doc')
            self.assertIs(sent[-1]['parallel_tool_calls'], False)
        self.assertEqual(len(sent), 3)

    def test_allowed_tools_restricts_declarations_and_keeps_schema(self):
        read = _function('read_doc')
        read['function']['parameters'] = {'enum': ['red', 'blue']}
        for choice in (
            {'type': 'allowed_tools', 'allowed_tools': {'mode': 'required', 'tools': [_function('read_doc')]}},
            {'type': 'allowed_tools', 'mode': 'auto', 'tools': [{'type': 'function', 'name': 'read_doc'}]},
            {'type': 'allowed_tools', 'tools': [_function('read_doc')]},
        ):
            body = {'tools': [_function('delete_doc'), read], 'tool_choice': choice,
                    'functions': [{'name': 'delete_doc'}], 'function_call': {'name': 'delete_doc'}}
            original = copy.deepcopy(body)
            payload = grouppool._prepare_outbound_body(body, 'm')
            self.assertEqual(body, original)
            self.assertEqual(payload['tool_choice'], choice.get('allowed_tools', choice).get('mode', 'auto'))
            tool, = payload['tools']
            self.assertEqual(tool['function']['name'], 'read_doc')
            self.assertEqual(tool['function']['parameters'], {'enum': ['red', 'blue'], 'type': 'string'})
            self.assertNotIn('functions', payload)
            self.assertNotIn('function_call', payload)

    async def test_unsupported_choices_never_expand_permissions_or_pin_account(self):
        load = self.enterContext(mock.patch.object(grouppool, '_load_group_accounts'))
        valid = _function('read_doc')
        for choice in (
            {'type': 'function', 'function': {}}, _function('auto'), {'type': 'unknown'},
            {**valid, 'name': 'other'}, {'type': 'auto', 'disable_parallel_tool_use': 'true'},
            {'type': 'allowed_tools', 'mode': 'required', 'tools': []},
            {'type': 'allowed_tools', 'mode': 'auto', 'tools': [valid, _function('missing')]},
            {'type': 'allowed_tools', 'mode': 'any', 'tools': [valid]},
            {'type': 'allowed_tools', 'mode': None, 'tools': [valid]},
            {'type': 'allowed_tools', 'mode': 'required', 'tools': [valid],
             'allowed_tools': {'mode': 'auto', 'tools': [valid]}},
            {'type': 'allowed_tools', 'allowed_tools': {'mode': 'required', 'tools': [{'type': 'unknown'}]}},
            [], 1, '',
        ):
            with self.subTest(choice=choice):
                body = {'model': 'm', 'tool_choice': choice, 'tools': [valid]}
                response = await self.client.post('/v1/chat/completions', json=body)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()['error']['code'], 'invalid_tool_choice')
        duplicate = {'model': 'm', 'tools': [valid, valid],
                     'tool_choice': {'type': 'allowed_tools', 'mode': 'auto', 'tools': [valid]}}
        self.assertEqual((await self.client.post('/v1/chat/completions', json=duplicate)).status_code, 400)
        load.assert_not_called()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.raw(), '{}')

    def test_tool_modes_and_completion_budget(self):
        for choice in ('none', {'type': 'none'}):
            body = {'tools': [_function('f')], 'functions': [{'name': 'f'}], 'function_call': 'auto',
                    'tool_choice': choice, 'max_tokens': 250, 'max_completion_tokens': 500}
            payload = grouppool._prepare_outbound_body(body, 'm')
            for field in body.keys() - {'max_tokens'}:
                self.assertNotIn(field, payload)
            self.assertEqual(payload['max_tokens'], 250)
        body = {'tool_choice': {'type': 'any', 'disable_parallel_tool_use': True}, 'tools': [_function('f')],
                'max_completion_tokens': 100, 'stream_options': {'include_usage': False}}
        payload = grouppool._prepare_outbound_body(body, 'm')
        self.assertEqual(payload['tool_choice'], 'required')
        self.assertIs(payload['parallel_tool_calls'], False)
        self.assertIs(payload['stream_options']['include_usage'], False)
        self.assertEqual(payload['max_tokens'], 100)
        self.assertNotIn('max_completion_tokens', payload)


class ProtocolChoiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_conversion_errors_return_400_without_network_or_search(self):
        self.enterContext(mock.patch.object(gateway.tap_svc, 'enabled', return_value=False))
        self.enterContext(mock.patch.object(gateway, '_map_model', return_value=None))
        self.enterContext(mock.patch.object(gateway, '_record'))
        for router in (gateway, anthropic):
            self.enterContext(mock.patch.object(router, '_authorize', return_value=({}, '', None)))
        upstream = self.enterContext(mock.patch.object(gateway, '_upstream_for'))
        search = self.enterContext(mock.patch.object(anthropic, '_serve_web_search'))
        read = {'type': 'function', 'name': 'read'}
        for choice in (
            {'type': 'unsupported'}, {'type': 'custom'}, {'type': 'tool_search'},
            {'type': 'auto', 'disable_parallel_tool_use': 'true'},
            {**read, 'function': {'name': 'private'}}, {**read, 'namespace': 'other'},
            {'type': 'allowed_tools', 'tools': [read], 'mode': 'private'},
            {'type': 'allowed_tools', 'tools': [read], 'mode': None},
            {'type': 'allowed_tools', 'tools': [read, _function('private')]},
            {'type': 'allowed_tools', 'tools': [read, {'type': 'unknown'}]},
            {'type': 'allowed_tools', 'tools': None},
        ):
            with self.subTest(choice=choice):
                body = {'model': 'm', 'input': 'hello', 'tools': [read], 'tool_choice': choice}
                response = await responses.responses_v1(_request(body, '/v1/responses'))
                self.assertEqual(response.status_code, 400)
                self.assertEqual(json.loads(response.body)['error']['code'], 'invalid_tool_choice')
                self.assertNotIn(b'private', response.body)
        for choice in (
            {'type': 'tool'}, {'type': 'tool', 'name': 'auto'}, {'type': 'private'},
            {'type': 'tool', 'name': 'web_search', 'disable_parallel_tool_use': 'true'},
        ):
            with self.subTest(choice=choice):
                response = await anthropic.messages(_request(_messages(tool_choice=choice)))
                self.assertEqual(response.status_code, 400)
                self.assertEqual(json.loads(response.body)['error']['type'], 'invalid_request_error')
                self.assertNotIn(b'private', response.body)
        upstream.assert_not_called()
        search.assert_not_called()

    def test_default_mode_aliases_and_search_restriction(self):
        read = {'type': 'function', 'name': 'read'}
        tools = [read, {'type': 'tool_search', 'execution': 'client'}]
        for choice in (
            {'type': 'allowed_tools', 'tools': [read]},
            {'type': 'allowed_tools', 'allowed_tools': {'mode': 'auto', 'tools': [_function('read')]}},
        ):
            bridge = responses._ToolBridge(tools)
            payload = responses.to_chat_request({'input': 'hello', 'tools': tools, 'tool_choice': choice},
                                                bridge=bridge)
            self.assertEqual(payload['tool_choice'], 'auto')
            self.assertFalse(bridge.search_names)
            self.assertEqual([t['function']['name'] for t in payload['tools']], ['read'])
        body = {'model': 'm', 'messages': [], 'max_tokens': 1}
        serial = responses.to_chat_request({'input': 'hello', 'tools': tools, 'parallel_tool_calls': True,
                                            'tool_choice': {**read, 'disable_parallel_tool_use': True}})
        self.assertIs(serial['parallel_tool_calls'], False)
        self.assertEqual(anthropic.to_openai_request({**body, 'tool_choice': 'none'})['tool_choice'], 'none')
        self.assertEqual(anthropic.to_openai_request({**body, 'tool_choice': _function('read')})['tool_choice'],
                         _function('read'))


class GroupModelTests(SingleGroupFixture, unittest.IsolatedAsyncioTestCase):
    async def test_unknown_catalogue_values_are_not_exposed_as_capabilities(self):
        internal = {'unrelated': 'private'}
        self.assertIsNone(tencent._model_entry({'id': internal}, 'cn'))
        model = tencent._model_entry({
            'id': 'm', 'name': internal, 'vendor': internal, 'descriptionZh': internal, 'credits': internal,
            'maxInputTokens': True, 'maxOutputTokens': float('inf'), 'isDefault': 'false', 'onlyReasoning': 'false',
            'reasoning': {'supportedEfforts': [internal, ' ', 1], 'defaultEffort': internal, 'summary': internal},
            'tags': [internal, 'chat'],
        }, 'cn')
        with mock.patch.object(tencent, 'fetch_models', return_value=(True, [model])):
            response = await self.client.get('/v1/models', realm='cn')
        item, = gateway._listing_compat_models(response.json())['data']
        self.assertEqual(item['tags'], ['chat'])
        self.assertEqual(set(item), {'id', 'object', 'created', 'owned_by', 'tags', 'modalities'})

    async def test_global_key_capabilities_in_both_listing_formats(self):
        self.put('world-uid', zone='global')
        model = tencent._model_entry({
            'id': 'global:m', 'name': 'Chat model', 'maxInputTokens': 12345, 'maxOutputTokens': 1234,
            'supportsImages': True, 'supportsToolCall': True, 'onlyReasoning': True,
            'reasoning': {'supportedEfforts': ['low', 'high', 'high'], 'defaultEffort': 'high', 'summary': 'auto'},
            'vendor': 'test', 'credits': 'x0.5', 'tags': ['test'], 'isDefault': True,
        }, 'global')
        self.assertIsNone(model['supports_reasoning'])
        models = [{**model, 'private': 'hidden'}, {'id': 'cn:foreign'}, {'id': 'global:cn:nested'},
                  {'id': 'm'}, {'id': 'disabled', 'disabled': True}, {'id': '   '}, None]
        self.enterContext(mock.patch.object(gateway, '_authorize', return_value=({'realm': 'global'}, '', None)))
        self.enterContext(mock.patch.object(gateway, '_upstream_for', return_value=(self.group, None)))
        self.enterContext(mock.patch.object(gateway, '_record'))
        with mock.patch.object(tencent, 'fetch_models', return_value=(True, models)) as fetch:
            for headers in ([], [(b'anthropic-version', b'2023-06-01')]):
                response = await gateway.list_models(Request({'type': 'http', 'headers': headers}))
                self.assertEqual(response.status_code, 200)
                item, = json.loads(response.body)['data']
                self.assertEqual(item['id'], 'global:m')
                self.assertEqual(item['reasoning_default_effort'], 'high')
                self.assertEqual(item['supported_reasoning_levels'], [{'effort': 'low'}, {'effort': 'high'}])
                self.assertIs(item['supports_reasoning'], True)
                self.assertEqual(item['modalities']['input'], ['text', 'image'])
                self.assertNotIn('private', item)
                if headers:
                    self.assertEqual((item['max_input_tokens'], item['max_tokens']), (12345, 1234))
                    self.assertIs(item['capabilities']['effort']['high']['supported'], True)
                else:
                    self.assertIs(item['supports_tool_call'], True)
                    self.assertEqual(item['reasoning_summary'], 'auto')
                    self.assertIs(item['only_reasoning'], True)
                    self.assertEqual((item['vendor'], item['credits'], item['tags']), ('test', 'x0.5', ['test']))
            self.assertEqual([call.args[0]['uid'] for call in fetch.await_args_list], ['world-uid'] * 2)
        self.assertEqual(self.status()['single_account']['cn']['state'], 'idle')

    async def test_explicit_false_wins_and_unknown_is_not_false(self):
        off = tencent._model_entry({
            'id': 'cn:off', 'supportsReasoning': False, 'supportsToolCall': False, 'supportsImages': False,
            'onlyReasoning': True, 'reasoning': {'supportedEfforts': ['high'], 'defaultEffort': 'high'},
        }, 'cn')
        unknown = tencent._model_entry({'id': 'unknown', 'supportsReasoning': 'false', 'supportsToolCall': 1}, 'cn')
        other = {'id': 'm', 'supports_reasoning': True, 'efforts': ['low'], 'default_effort': 'high'}
        with mock.patch.object(tencent, 'fetch_models', return_value=(True, [off, unknown, other])):
            response = await self.client.get('/v1/models', realm='cn')
        off, unknown, other = gateway._listing_compat_models(response.json())['data']
        self.assertEqual(off['id'], 'off')
        for key in ('supports_reasoning', 'supports_images', 'supports_tool_call'):
            self.assertIs(off[key], False)
            self.assertNotIn(key, unknown)
        for key in ('only_reasoning', 'reasoning_supported_efforts', 'supported_reasoning_levels',
                    'reasoning_default_effort'):
            self.assertNotIn(key, off)
        self.assertNotIn('reasoning_default_effort', other)
        self.assertEqual(other['reasoning_supported_efforts'], ['low'])

"""#617 实际 14003 信封。只用合成凭证和本地模拟传输。"""
from __future__ import annotations

import json
import unittest
from unittest import mock

import httpx

from server import upstreamsvc
from server.routers import accounts, gateway
from server.services import grouppool, tencent, upstreamerrors
from server.tests.test_local_single_account import SingleGroupFixture


def busy() -> dict:
    # #617 记录中可见的字段，去掉真实请求 ID 和截断的文案。
    return {'code': 14003, 'msg': 'too many requests', 'requestId': 'private-request',
            'retry_policy': {'retry': True, 'retry_after': 30},
            'displayMsg': {'en': 'Model busy. Please switch models or retry later',
                           'zh': '模型繁忙，请换模型或稍后重试'}}


def legacy() -> dict:
    return {'error': {'code': 'rate_limit_exceeded', 'message': json.dumps(busy()),
                      'gateway_hint': 'rate limited by upstream; retry after reset'}}


class ModelBusyEnvelopeTest(unittest.TestCase):
    def test_legacy_gateway_and_probe_preserve_wait_without_echoing_identifiers(self):
        data = legacy()
        resp = httpx.Response(429, json=data)
        err = gateway._http_failure(resp, data)
        self.assertEqual(err.status, 429)
        self.assertEqual(err.headers.get('Retry-After'), '30')
        self.assertEqual(err.body['error']['reason'], 'model_busy')
        self.assertNotIn('private-', err.text)
        message = tencent._probe_failure(429, resp.text, {})
        self.assertEqual(tencent.classify_probe_result(False, message), ('rate', '14003'))
        self.assertIn('模型繁忙', message)
        self.assertIn('30 秒', message)

    def test_partial_stream_is_logged_as_rate_limit(self):
        event = gateway._stream_event_error(busy())
        status, raw = gateway._stream_log_result(200, None, event)
        self.assertEqual(status, 429)
        self.assertEqual(json.loads(raw)['error']['reason'], 'model_busy')
        self.assertEqual(json.loads(raw)['error']['retry_after'], 30)
        self.assertNotIn('private-', raw)

    def test_wait_requires_a_valid_number_in_the_error_node(self):
        for value in (True, False, 0, -1, '1.5', 86401, '45\r\nx-test: 1', {}, None):
            data = {**busy(), 'retry_policy': {'retry_after': value}, 'data': {'retry_after': 60},
                    'metadata': {'hint': 'reset at 2099-01-01 00:05:00 UTC'}}
            with self.subTest(value=value):
                error = gateway._http_failure(httpx.Response(429, json=data), data)
                self.assertEqual(error.body['error']['reason'], 'model_busy')
                self.assertNotIn('Retry-After', error.headers)
                self.assertNotIn('retry_after', error.body['error'])
        for key in ('code', 'errCode', 'error_code'):
            data = {key: '14003', 'displayTips': {'en': 'This model is currently saturated.'},
                    'retry_after': '12', 'retry_policy': {'retry_after': '17'}}
            for item in (data, {'error': data}):
                for status in (200, 400, 429):
                    with self.subTest(key=key, status=status):
                        failure = gateway._http_failure(httpx.Response(status, json=item), item)
                        self.assertEqual(failure.status, 429)
                        self.assertEqual(failure.body['error']['reason'], 'model_busy')
                        self.assertEqual(failure.headers.get('Retry-After'), '17')
        outer_wait = {'code': 429, 'error': busy(), 'retry_policy': {'retry_after': 50}}
        self.assertEqual(upstreamerrors.retry_seconds({}, json.dumps(outer_wait)), 50)

    def test_evidence_must_be_explicit_and_local_to_the_same_error(self):
        for data in (
            {'code': 14003, 'msg': 'Too many requests'},
            {'code': 14003, 'msg': 'Model busywork limit exceeded'},
            {'code': 14003, 'error': {'message': '模型繁忙。'}},
            {'code': 14003, 'data': busy()},
            {'code': 14003, 'displayMsg': {'en': 'client asked if model busy'}},
            {'code': 14003, 'msg': 'request illegal', 'displayMsg': {'zh': '模型繁忙'}},
            {'code': 14003, 'msg': '模型繁忙', 'error': {'code': 6004}},
            {**busy(), 'reason': 'restricted'},
            {**busy(), 'error_code': 6020},
            {**busy(), 'extError': {'code': 6004}},
            {'error': {**legacy()['error'], 'reason': 'restricted'}},
            {'code': 14018, 'msg': '模型繁忙'},
            {'code': 0, 'data': busy()}, {'choices': [{'message': busy()}]},
            {'requestId': 14003, 'msg': '模型繁忙'},
            {'metadata': busy()}, {'message': json.dumps(busy())},
            {'error': {'code': 'auth_rejected', 'message': json.dumps(busy())}},
        ):
            with self.subTest(data=data):
                self.assertNotEqual(upstreamerrors.provider_rate(data), 'model_busy')
        self.assertIsNone(gateway._stream_event_error({'choices': [{'delta': busy()}]}))
        for status in (401, 402, 403, 503):
            with self.subTest(status=status):
                self.assertEqual(gateway._http_failure(httpx.Response(status, json=busy()), busy()).status,
                                 status)
        restricted = {'error': {'code': 'no_healthy_account', 'reason': 'restricted',
                                'message': json.dumps(busy())}}
        result = gateway._http_failure(httpx.Response(503, json=restricted), restricted)
        self.assertEqual((result.status, result.body['error']['reason']), (503, 'restricted'))
        self.assertNotIn('Retry-After', result.headers)

    def test_model_wait_survives_overlapping_responses_and_is_bounded(self):
        table = self.enterContext(mock.patch.object(grouppool, '_model_busy_until', {}))
        with mock.patch.object(grouppool, '_model_clock', return_value=1000) as clock:
            receive = grouppool._model_busy
            receive('one', 'cn', 'm', received=True, wait=30)
            clock.return_value += 5
            self.assertEqual(receive('one', 'cn', 'm', received=True, wait=10).headers['retry-after'], '25')
            self.assertIsNone(receive('two', 'cn', 'm'))
            self.assertIsNone(receive('one', 'global', 'm'))
            for i in range(1050):
                receive('one', 'cn', str(i), received=True, wait=2)
            self.assertEqual(len(table), 1024)
            self.assertEqual(receive('one', 'cn', 'm').headers['retry-after'], '25')
            clock.return_value += 3
            receive('one', 'cn', 'new', received=True, wait=1)
            self.assertEqual(len(table), 2)
            self.assertEqual(receive('one', 'cn', 'm').headers['retry-after'], '22')


class LocalModelBusyTest(SingleGroupFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(grouppool, '_model_busy_until', {}))

    async def test_manual_probes_observe_the_same_group_realm_and_model_wait(self):
        group_id = self.group['id']
        model = 'glm-5.2'
        secondary = self.root / 'other'
        secondary.mkdir()
        self.put('aaa-long-uid', directory=secondary)
        other = upstreamsvc.create_upstream('其他分组', self.group['base_url'], auth_dir=str(secondary))
        foreign = self.put('global-user', zone='global')

        async def reject(request):
            return httpx.Response(429, json=busy())

        async def probe(filename, name, group=group_id):
            body = {'accounts': [filename], 'models': [name]}
            return (await accounts.probe_models(body, group))['results'][0]

        with mock.patch.object(grouppool, '_model_clock', return_value=1000) as clock:
            self.behavior = reject
            self.assertEqual((await self.chat(model)).status_code, 429)
            self.behavior = None
            clock.return_value += 5
            batch = await probe(self.b.name, 'cn:' + model)
            single = await accounts.account_test(self.a.name, group_id)
            self.assertEqual(self.calls, ['aaa-long-uid'])
            self.assertFalse(single['ok'])
            for item in (batch, single):
                self.assertEqual((item['status'], item['code']), ('rate', '14003'))
                self.assertIn('25 秒', item['message'])
                self.assertIn('跳过', item['message'])
                self.assertNotIn('gateway_synced', item)
            self.assertEqual((await probe(self.a.name, 'other'))['status'], 'ok')
            self.assertEqual((await probe(foreign.name, model))['status'], 'ok')
            self.assertEqual((await probe(self.a.name, model, other['id']))['status'], 'ok')
            clock.return_value += 25
            self.assertTrue((await accounts.account_test(self.a.name, group_id))['ok'])
            self.assertEqual((await probe(self.b.name, model))['status'], 'ok')
            self.assertEqual(len(self.calls), 6)

    async def test_model_busy_is_not_an_account_failure(self):
        async def reject(request):
            return httpx.Response(429, json=busy())
        self.behavior = reject
        self.put('global-user', zone='global')
        start = 1000
        with mock.patch.object(grouppool, '_model_clock', return_value=start) as clock:
            first = await self.chat('cn:m')
            self.assertEqual(first.status_code, 429)
            self.assertEqual(first.json()['error'].get('reason'), 'model_busy')
            self.assertEqual(first.headers.get('retry-after'), '30')
            self.assertNotIn('private-', first.text)
            self.behavior = None
            clock.return_value += 9.5
            again = await self.chat('m', 'fresh')
            self.assertEqual(again.status_code, 429)
            self.assertEqual(again.headers.get('retry-after'), '21')
            self.assertEqual(self.calls, ['aaa-long-uid'])
            rt = grouppool._runtime_for(self.gkey, 'aaa-long-uid')
            self.assertFalse(rt.disabled or rt.cool_until or rt.auth_failure or rt.model_blocks)
            self.assertEqual((rt.in_flight, rt.err_total, rt.consecutive_fails), (0, 0, 0))
            self.assertEqual((await self.chat('other')).status_code, 200)
            self.assertEqual((await self.chat('global:m')).status_code, 200)
            clock.return_value = start + 30
            self.assertEqual((await self.chat('cn:m')).status_code, 200)
            self.assertEqual(self.calls, ['aaa-long-uid', 'aaa-long-uid', 'global-user', 'aaa-long-uid'])

    async def test_confirmed_manual_probe_wait_is_shared_with_chat_and_other_probes(self):
        model = tencent.DEFAULT_PROBE_MODEL
        group_id = self.group['id']

        async def batch():
            body = {'accounts': [self.b.name], 'models': ['cn:' + model]}
            return (await accounts.probe_models(body, group_id))['results'][0]

        for single in (True, False):
            async def reject(request):
                if single:
                    return httpx.Response(429, json=busy(), headers={'Retry-After': '30'})
                return httpx.Response(200, content=('data: ' + json.dumps(busy()) + '\n\n').encode())

            with self.subTest(single=single), mock.patch.object(grouppool, '_model_clock', return_value=1000) as clock:
                grouppool.reset_state()
                self.calls.clear()
                self.behavior = reject
                first = await accounts.account_test(self.a.name, group_id) if single else await batch()
                self.assertEqual(grouppool.local_model_busy_wait(self.group, 'cn', model), 30)
                self.assertEqual((first['status'], first['reason'], first['retry_after']), ('rate', 'model_busy', 30))
                self.assertNotIn('private-', first['message'])
                self.behavior = None
                clock.return_value += 11
                result = await self.chat(model)
                self.assertEqual((result.status_code, result.headers.get('retry-after')), (429, '19'))
                second = await batch() if single else await accounts.account_test(self.a.name, group_id)
                self.assertEqual(second['retry_after'], 19)
                self.assertIn('跳过', second['message'])
                self.assertEqual(len(self.calls), 1)
                clock.return_value += 19
                self.assertEqual((await self.chat(model)).status_code, 200)
                self.assertEqual(len(self.calls), 2)

    async def test_probe_text_plain_frequency_and_remote_group_do_not_set_a_local_wait(self):
        body = {'accounts': [self.b.name], 'models': ['m']}
        for local, event in ((True, {'code': 14003, 'msg': 'Too many requests.', 'retry_after': 30}),
                             (True, {'code': 14003, 'msg': '模型繁忙，请 30 秒后再试。'}),
                             (False, busy())):
            async def reject(request):
                return httpx.Response(429, json=event)

            with self.subTest(local=local, event=event), mock.patch.object(
                    upstreamsvc, 'uses_local_group_pool', return_value=local):
                self.behavior = reject
                await accounts.probe_models(body, self.group['id'])
                self.assertFalse(grouppool._model_busy_until)
        synthetic = {'status': 'rate', 'code': '14003', 'message': '模型繁忙，请 30 秒后再试。'}
        with mock.patch.object(tencent, 'probe_model', return_value=synthetic):
            await accounts.probe_models(body, self.group['id'])
            self.assertFalse(grouppool._model_busy_until)

    async def test_no_replay_or_failover_on_early_stream_rejection(self):
        upstreamsvc.update_upstream(self.group['id'], {'local_single_account': False})
        self.client = grouppool.GroupPoolClient(upstreamsvc.get_upstream(self.group['id']))

        async def reject(request):
            return httpx.Response(200, content=('data: ' + json.dumps(busy()) + '\n\n').encode())

        self.behavior = reject
        for stream in (False, True):
            with self.subTest(stream=stream):
                self.calls.clear()
                first = await self.client.send({'json': {'model': f'm-{stream}'}}, stream=stream)
                self.assertEqual((first.status_code, len(self.calls)), (429, 1))
                self.assertEqual(first.headers.get('retry-after'), '30')
                second = await self.chat(f'm-{stream}')
                self.assertEqual((second.status_code, len(self.calls)), (429, 1))
                self.assertEqual(second.json()['error'].get('reason'), 'model_busy')

    async def test_http_200_json_and_sse_after_output_never_change_the_pinned_account(self):
        async def split():
            for byte in json.dumps({'error_code': '14003', 'displayMsg': {'zh': '模型繁忙。'},
                                    'retry_after': 10}, ensure_ascii=False).encode():
                yield bytes([byte])

        async def reject(request):
            return httpx.Response(200, content=split())

        self.behavior = reject
        first = await self.client.send({'json': {'model': 'm'}}, stream=True)
        self.assertEqual((first.status_code, first.headers.get('retry-after')), (429, '10'))
        original = self.raw()
        event = {'error': {'code': 14003, 'reason': 'model_busy', 'retry_after': 30}}
        content = (b'data: {"choices":[{"delta":{"content":"part"}}]}\n\n'
                   + b'data: ' + json.dumps(event).encode() + b'\n\ndata: [DONE]\n\n')

        async def partial(request):
            return httpx.Response(200, content=content)

        self.behavior = partial
        result = await self.client.send({'json': {'model': 'n'}}, stream=True)
        self.assertEqual((result.status_code, await result.aread()), (200, content))
        self.assertEqual((await self.chat('n')).status_code, 429)
        self.assertEqual(self.calls, ['aaa-long-uid', 'aaa-long-uid'])
        self.assertEqual(self.raw(), original)
        self.assertFalse(grouppool._runtime_for(self.gkey, 'aaa-long-uid').in_flight)

    async def test_absent_wait_does_not_invent_a_model_deadline_or_replay(self):
        async def reject(request):
            return httpx.Response(400, json={'errCode': '14003', 'msg': 'Model busy.'})

        self.behavior = reject
        self.assertNotIn('retry-after', (await self.chat()).headers)
        self.assertEqual(self.calls, ['aaa-long-uid'])
        self.behavior = None
        self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual(self.calls, ['aaa-long-uid', 'aaa-long-uid'])

    async def test_aggregated_partial_output_scopes_only_explicit_busy_to_model(self):
        upstreamsvc.update_upstream(self.group['id'], {'local_single_account': False})
        self.client = grouppool.GroupPoolClient(upstreamsvc.get_upstream(self.group['id']))
        for event, wait in (
                (busy(), 30),
                ({'error': {'code': '14003', 'reason': 'model_busy', 'retry_after': 17}}, 17),
                ({'code': 14003, 'msg': 'Too many requests.', 'retry_after': 15}, None)):
            async def partial(request):
                raw = (b'data: {"choices":[{"delta":{"content":"private-partial"}}]}\n\n'
                       + b'data: ' + json.dumps(event).encode() + b'\n\ndata: [DONE]\n\n')
                return httpx.Response(200, content=raw)

            with self.subTest(wait=wait), mock.patch.object(grouppool, '_model_clock', return_value=1000):
                grouppool.reset_state()
                self.calls.clear()
                self.behavior = partial
                result = await self.client.send({'json': {'model': 'm'}}, stream=False)
                self.assertEqual(len(self.calls), 1)
                self.assertNotIn('private-', result.text)
                error = result.json()['error']
                if wait is None:
                    self.assertEqual((result.status_code, error['code']), (429, 'rate_limit_exceeded'))
                    self.assertNotIn('reason', error)
                    self.assertIn(int(result.headers['retry-after']), (14, 15))
                    self.assertFalse(grouppool._model_busy_until)
                    continue
                self.assertEqual(result.status_code, 429)
                self.assertEqual(error['reason'], 'model_busy')
                self.assertEqual(error['retry_after'], wait)
                self.assertEqual(result.headers.get('retry-after'), str(wait))
                again = await self.chat('m')
                self.assertEqual((again.status_code, again.json()), (429, result.json()))
                self.assertEqual(len(self.calls), 1)

    async def test_plain_14003_and_truncated_legacy_message_do_not_imply_a_model_issue(self):
        upstreamsvc.update_upstream(self.group['id'], {'local_single_account': False})
        self.client = grouppool.GroupPoolClient(upstreamsvc.get_upstream(self.group['id']))
        for data in ({'code': 14003, 'msg': 'Too many requests.'},
                     {'error': {'code': 'rate_limit_exceeded', 'message': '{"code":14003,"msg":"too'}}):
            async def reject(request):
                return httpx.Response(200, content=('data: ' + json.dumps(data) + '\n\n').encode())

            grouppool.reset_state()
            self.calls.clear()
            self.behavior = reject
            response = await self.chat()
            self.assertEqual((response.status_code, len(self.calls)), (429, 1))
            self.assertNotIn('model_busy', response.text)
            self.assertFalse(grouppool._model_busy_until)

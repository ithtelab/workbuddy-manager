"""#628 / #629 同址组的账单核验与渠道拒绝。沿用内存 HTTP 和临时账号目录。"""
from __future__ import annotations

import json
import unittest
from unittest import mock

import httpx

from server.services import grouppool, spendguard, tencent, upstreamerrors
from server.tests import test_local_spend_guard as fixtures
from server.tests.test_local_single_account import SingleGroupFixture


_CHANNEL = {
    'code': 11128, 'msg': 'Illegal API invocation from an unapproved channel',
    'retry_policy': {'retry': False}, 'debug': 'private-marker',
}
_DELTA = b'data: {"choices":[{"delta":{"content":"ok"}}]}\r\n\r\n'
_EVENT = b'data: {"error":\r\ndata: ' + json.dumps(_CHANNEL).encode() + b'}\r\n\r\n'


class _Chunks(httpx.AsyncByteStream):
    def __init__(self, *parts: bytes):
        self.parts = parts
        self.sent = 0

    async def __aiter__(self):
        for part in self.parts:
            self.sent += 1
            yield part


class PanelGuardDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # 复用临时账号与 HTTP 装置，清理工作留在当前测试的事件循环内。
        self.f = fixtures.LocalSpendGuardTests()
        self.f.addCleanup = self.addCleanup
        self.f.setUp()

    def _reserve(self, response, expected):
        self.f._blocked(response)
        self.assertEqual(response.json(), {'error': {
            'message': spendguard.MESSAGE, 'type': 'api_error', 'code': 'credit_reserve',
            'reserve_source': 'panel', 'reserve_reason': expected,
        }})

    def _channel(self, response):
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json(), {'error': {
            'type': 'invalid_request_error', 'code': 'channel_check_rejected',
            'message': upstreamerrors.CHANNEL_MESSAGE,
        }})
        self.assertNotIn('retry-after', response.headers)
        self._healthy()

    def _healthy(self):
        for uid in ('a', 'b'):
            state = grouppool._runtime_for(grouppool._group_key(self.f.pool.upstream), uid)
            self.assertEqual((state.err_total, state.in_flight, state.cool_until), (0, 0, 0))
            self.assertFalse(state.disabled or state.auth_failure or state.model_blocks)

    async def test_billing_fields_reach_strict_admission_and_failures_do_not_claim_low_balance(self):
        page = {
            **fixtures._summary_with_groups(), 'SubscriptionPackageCode': 'test-plan',
            'SubscriptionPackageName': '测试套餐', 'IsPaidUser': True,
            'IsProtectedPriceUser': False, 'ProTrialStatus': 0,
        }
        original = self.f._handle

        async def serve(request):
            if request.url.path.endswith('/get-user-resource-summary'):
                return fixtures._ok(page)
            return await original(request)

        with mock.patch.object(self.f, '_handle', side_effect=serve):
            self.assertEqual((await self.f._chat()).status_code, 200)
        self.assertEqual(len(self.f.calls), 1)
        self.assertTrue(self.f.calls[0].url.path.endswith('/chat/completions'))
        for overrides, reason in (
            ({'UnsupportedPrivateField': 'private-marker'}, 'schema'),
            ({'CreditGroups': [{'GroupName': 'personal', 'Credits': 1}]}, 'group_mismatch'),
            ({'UserId': 'private-marker'}, 'identity'),
            ({'TotalCount': 2}, 'incomplete'),
            ({'TotalCredits': 'private-marker'}, 'amount'),
        ):
            with self.subTest(reason=reason), mock.patch.object(
                self.f, '_handle', return_value=fixtures._ok({**page, **overrides}),
            ) as request:
                self._reserve(await self.f._chat(stream=True), reason)
                request.assert_awaited_once()
        stale = fixtures._ok(page)
        stale.headers['Age'] = '60'
        with mock.patch.object(self.f, '_handle', return_value=stale) as request:
            self._reserve(await self.f._search(), 'stale')
            request.assert_awaited_once()
        self._healthy()

    async def test_enterprise_preflight_checks_returned_principals_before_spending(self):
        self.f._write(reserve=50, enterprise='org')
        usage = {'limitNum': 120, 'credit': 20}
        identities = {'UserId': 'a', 'enterpriseId': 'org', 'tenantId': 'org'}
        original = self.f._handle

        async def serve(request):
            if request.url.path.endswith('/get-enterprise-user-usage'):
                self.f.calls.append(request)
                return httpx.Response(200, json=body)
            return await original(request)

        with mock.patch.object(self.f, '_handle', side_effect=serve):
            for fields in ({}, identities):
                body = {'code': 0, 'data': {**usage, **fields}}
                self.assertEqual((await self.f._chat()).status_code, 200)
            self.assertEqual(len(self.f.calls), 4)
            for field in identities:
                for nested in (True, False):
                    with self.subTest(field=field, nested=nested):
                        self.f.calls.clear()
                        body = {'code': 0, 'data': {**usage, **identities}}
                        node = body['data'] if nested else body
                        node[field] = 'private-marker'
                        self._reserve(await self.f._chat(), 'identity')
                        self.assertEqual(len(self.f.calls), 1)
                        self.assertEqual(self.f.calls[0].headers['X-User-Id'], 'a')
                        self.assertEqual(self.f.calls[0].headers['X-Enterprise-Id'], 'org')
        self._healthy()

    async def test_only_verified_insufficiency_busy_and_changed_source(self):
        self._reserve(await self.f._chat(), 'insufficient')
        self._reserve(await self.f._search(), 'insufficient')
        self.f.balance['a'] = 101
        stream = await self.f._chat(stream=True)
        try:
            self.assertEqual(stream.status_code, 200)
            before = len(self.f.calls)
            self._reserve(await self.f._search(), 'busy')
            self.assertEqual(len(self.f.calls), before)
        finally:
            await stream.aclose()

        async def changed(auth):
            self.f._write(reserve=120)
            return True, 101, '', []

        with mock.patch.object(tencent, 'fetch_credits', side_effect=changed):
            self._reserve(await self.f._chat(), 'stale')
        self.f._write(filename='workbuddy-copy.json', reserve=0)
        self._reserve(await self.f._search(), 'identity')
        self._healthy()

    async def test_query_exceptions_and_untrusted_diagnostics(self):
        for failure, reason in (
            (httpx.ReadTimeout('private-marker'), 'timeout'),
            (httpx.ConnectError('private-marker'), 'unavailable'),
            (ValueError('private-marker'), 'unverified'),
        ):
            with self.subTest(reason=reason), mock.patch.object(tencent, 'fetch_credits', side_effect=failure):
                self._reserve(await self.f._chat(), reason)
        for untrusted in ('insufficient', 'busy', 'private-marker', ['amount']):
            async def unknown(auth):
                auth['_credit_verification']['reason'] = untrusted
                return False, 0, 'private-marker', []

            with self.subTest(untrusted=untrusted), mock.patch.object(tencent, 'fetch_credits', side_effect=unknown):
                self._reserve(await self.f._search(), 'unverified')
        self.assertFalse(self.f.calls)

    async def test_only_consistent_reasons_disclosed_for_multiple_local_candidates(self):
        self.f._write(uid='b')
        for same, reason in ((True, 'schema'), (False, 'unverified')):
            async def verify(auth):
                if auth['uid'] == 'a' or same:
                    auth['_credit_verification']['reason'] = 'schema'
                    return False, None, 'private-marker', []
                return True, 0, '', []

            for path in (self.f._chat, self.f._search):
                with self.subTest(same=same, path=path.__name__), mock.patch.object(
                    tencent, 'fetch_credits', side_effect=verify,
                ) as fetch:
                    self._reserve(await path(), reason)
                    self.assertEqual(fetch.await_count, 2)
        self._healthy()

    async def test_channel_rejected_on_chat_search_and_preflight_never_replays(self):
        for protected in (False, True):
            for uid in ('a', 'b'):
                self.f._write(uid=uid, reserve=50 if protected else 0)
            for status in (400, 403, 200):
                for path in (self.f._chat, self.f._search):
                    with self.subTest(protected=protected, status=status, path=path.__name__), mock.patch.object(
                        self.f, '_handle', return_value=httpx.Response(status, json=_CHANNEL),
                    ) as request:
                        self._channel(await path())
                        request.assert_awaited_once()
                        url = request.await_args.args[0].url
                        self.assertEqual(url.path.endswith('/get-user-resource-summary'), protected)

    async def test_catalog_refusal_keeps_both_queries_on_the_same_account(self):
        self.f._write(uid='b')

        async def refuse(request):
            self.f.calls.append(request)
            return httpx.Response(400, json=_CHANNEL)

        with mock.patch.object(self.f, '_handle', side_effect=refuse):
            self._channel(await self.f.pool.get('/v1/models', realm='cn'))
        self.assertEqual({r.url.path for r in self.f.calls}, {'/v3/config', '/console/enterprises/personal/models'})
        self.assertEqual(len(self.f.calls), 2)
        self.assertEqual(len({r.headers['authorization'] for r in self.f.calls}), 1)

    async def test_preflight_preserves_content_and_unspecified_refusal(self):
        self.f._write(uid='b')
        for text, expected in (('Request blocked', 'request_rejected'),
                               ('blocked by security policy', 'content_blocked')):
            payload = {'code': '11-128', 'msg': text, 'debug': 'official client'}
            with self.subTest(expected=expected), mock.patch.object(
                self.f, '_handle', return_value=httpx.Response(400, json=payload),
            ) as request:
                response = await self.f._chat()
                self.assertEqual((response.status_code, response.json()['error']['code']), (400, expected))
                self.assertEqual(response.json()['error']['message'], upstreamerrors.REQUEST_MESSAGES[expected])
                request.assert_awaited_once()
        self._healthy()

    async def test_shared_code_needs_channel_semantics_on_the_error_node(self):
        self.f._write(reserve=0)
        for status, payload, expected in (
            (400, {'error': {'code': '11-128', 'displayTips': {'zh': '渠道校验未通过'}}}, 'channel_check_rejected'),
            (200, {'error': {'message': json.dumps(_CHANNEL)}}, 'channel_check_rejected'),
            (403, {'code': 11128, 'msg': 'blocked by security policy', 'debug': 'official client'}, 'content_blocked'),
            (200, {'code': '11-128', 'msg': 'Request blocked', 'debug': 'official client'}, 'request_rejected'),
            (400, {'code': 11128, 'debug': 'official client'}, 'request_rejected'),
            (403, {'code': 11128}, 'request_rejected'),
        ):
            with self.subTest(status=status, expected=expected), mock.patch.object(
                self.f, '_handle', return_value=httpx.Response(status, json=payload),
            ) as request:
                response = await self.f._chat(stream=True)
                self.assertEqual((response.status_code, response.json()['error']['code']), (400, expected))
                self.assertEqual(response.json()['error']['message'], upstreamerrors.REQUEST_MESSAGES[expected])
                self.assertNotIn('debug', response.text)
                request.assert_awaited_once()
        self._healthy()

    async def test_channel_examples_in_normal_content_are_not_rejections(self):
        self.f._write(reserve=0)
        sample = json.dumps(_CHANNEL)
        event = {'choices': [{'delta': {'content': sample}}], **_CHANNEL}
        wire = b'data: ' + json.dumps(event).encode() + b'\n\ndata: [DONE]\n\n'
        with mock.patch.object(self.f, '_handle', return_value=httpx.Response(200, content=wire)) as req:
            response = await self.f._chat()
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['choices'][0]['message']['content'], sample)
            req.assert_awaited_once()
        self._healthy()

    async def test_fragmented_plain_json_rejection_is_not_opened_as_a_successful_stream(self):
        self.f._write(reserve=0)
        parts = json.dumps({'error': _CHANNEL}, indent=2).encode().splitlines(keepends=True)
        with mock.patch.object(self.f, '_handle', return_value=httpx.Response(200, stream=_Chunks(*parts))) as req:
            response = await self.f._chat(stream=True)
            try:
                self._channel(response)
            finally:
                await response.aclose()
            req.assert_awaited_once()

    async def test_fragmented_channel_event_before_or_after_output_terminates(self):
        for uid in ('a', 'b'):
            self.f._write(uid=uid, reserve=0)
        for partial in (False, True):
            for streaming in (False, True):
                chunks = _Chunks(*([_DELTA] if partial else []), _EVENT[:11], _EVENT[11:39], _EVENT[39:],
                                 b'data: [DONE]\n\n')
                with self.subTest(partial=partial, streaming=streaming), mock.patch.object(
                    self.f, '_handle', return_value=httpx.Response(200, stream=chunks),
                ) as request:
                    response = await self.f._chat(stream=streaming)
                    try:
                        if partial and streaming:
                            self.assertEqual(response.status_code, 200)
                            # 组适配器把拒绝事件交给外层协议脱敏，终止后不再读取上游。
                            self.assertEqual(await response.aread(), _DELTA + _EVENT)
                            self.assertEqual(response.wb_stream_error, 'channel_check_rejected')
                        else:
                            self._channel(response)
                    finally:
                        await response.aclose()
                    if streaming:
                        self.assertEqual(chunks.sent, len(chunks.parts) - 1)
                    request.assert_awaited_once()
                    self._healthy()


class FixedAccountDiagnosticsTests(SingleGroupFixture, unittest.IsolatedAsyncioTestCase):
    async def test_missing_verification_and_channel_refusal_leave_owner_intact(self):
        doc = json.loads(self.a.read_text(encoding='utf-8'))
        doc['credit_reserve'] = 50
        self.a.write_text(json.dumps(doc), encoding='utf-8')

        async def unavailable(auth):
            auth['_credit_verification']['reason'] = 'identity'
            return False, None, 'private-marker', []

        with mock.patch.object(tencent, 'fetch_credits', side_effect=unavailable) as fetch:
            result = await self.chat()
            self.assertEqual(result.json()['error']['reserve_reason'], 'identity')
            fetch.assert_awaited_once()
            self.assertEqual(fetch.await_args.args[0]['uid'], 'aaa-long-uid')
            self.assertFalse(self.calls)
        stored = self.raw()
        self.assertIn('cn', json.loads(stored))
        grouppool.reset_state()

        async def refuse(request):
            return httpx.Response(400, json=_CHANNEL)

        self.behavior = refuse
        self.assertEqual((await self.chat()).json()['error']['code'], 'channel_check_rejected')
        self.assertEqual(self.calls, ['aaa-long-uid'])
        self.assertEqual(stored, self.raw())

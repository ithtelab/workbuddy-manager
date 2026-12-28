"""分组账号池的失败分类、出站体与 URL 归一化回归（#510 后续加固）。"""
from __future__ import annotations

import json
import unittest
from unittest import mock

from server.services import grouppool, tencent
from server import upstreamsvc


class FailureClassificationTest(unittest.TestCase):
    def setUp(self) -> None:
        grouppool.reset_state()
        self.addCleanup(grouppool.reset_state)

    def test_channel_check_is_request_level_not_ban(self) -> None:
        verdict = grouppool._classify_failure(
            'g', 'u', 'm', 400, '11-128',
            '{"code":"11-128","msg":"request illegal"}')
        self.assertEqual(verdict, 'request_rejected')
        rt = grouppool._runtime_for('g', 'u')
        self.assertFalse(rt.disabled, '渠道校验不能永久禁用账号')
        self.assertEqual(rt.err_total, 0)

    def test_request_id_is_not_a_model_error(self) -> None:
        raw = '{"code":11133,"msg":"invalid schema","requestId":"a11102b"}'
        verdict = grouppool._classify_failure('g', 'u', 'm', 400, 11133, raw)
        self.assertEqual(verdict, 'client_error')
        rt = grouppool._runtime_for('g', 'u')
        self.assertEqual(rt.err_total, 0)
        self.assertEqual(rt.model_blocks, {})

    def test_structured_credit_code_takes_precedence_over_http_429(self) -> None:
        raw = json.dumps({'error': {'message': json.dumps({'code': 14018, 'msg': 'credit exhausted'})}})
        code, message = tencent._parse_error_body(raw, 429)
        self.assertEqual((code, message), (14018, 'credit exhausted'))
        verdict = grouppool._classify_failure('g', 'u', 'm', 429, code, raw)
        self.assertEqual(verdict, 'credit_exhausted')
        rt = grouppool._runtime_for('g', 'u')
        self.assertIn('14018', rt.cool_reason)
        self.assertEqual(rt.model_blocks, {})

    def test_console_11102_does_not_poison_model(self) -> None:
        verdict = grouppool._classify_failure(
            'g', 'u', 'm', 400, '11102', 'service info not found',
            path='/console/chat/completions')
        self.assertEqual(verdict, 'model_missing')
        rt = grouppool._runtime_for('g', 'u')
        self.assertNotIn('m', rt.model_blocks, 'console 路径的 11102 只说明该路径没有模型')

        grouppool._classify_failure(
            'g', 'u', 'm', 400, '11102', 'service info not found',
            path='/v2/chat/completions')
        self.assertIn('m', rt.model_blocks, '主路径的 11102 才写模型负缓存')


class OutboundBodyTest(unittest.TestCase):
    def test_stream_options_and_token_alias(self) -> None:
        out = grouppool._prepare_outbound_body(
            {'model': 'x', 'messages': [{'role': 'user', 'content': 'hi'}],
             'max_completion_tokens': 128},
            'x')
        self.assertTrue(out['stream'])
        self.assertEqual(out['stream_options'], {'include_usage': True})
        self.assertEqual(out['max_tokens'], 128)
        self.assertNotIn('max_completion_tokens', out)
        # 不凭空插 system：passthrough 语义下没有 system 是合法请求。
        self.assertEqual([m['role'] for m in out['messages']], ['user'])

    def test_explicit_stream_options_is_not_overwritten(self) -> None:
        out = grouppool._prepare_outbound_body(
            {'model': 'x', 'messages': [], 'stream_options': {'include_usage': False}},
            'x')
        self.assertEqual(out['stream_options'], {'include_usage': False})


class BaseUrlNormalizationTest(unittest.TestCase):
    def test_loopback_and_default_port_aliases(self) -> None:
        self.assertTrue(upstreamsvc._same_base(
            'http://localhost:7863', 'http://127.0.0.1:7863'))
        self.assertTrue(upstreamsvc._same_base(
            'HTTP://Example.COM:80/', 'http://example.com'))
        self.assertFalse(upstreamsvc._same_base(
            'http://127.0.0.1:7863', 'http://127.0.0.1:7864'))


class StickyCapacityTest(unittest.TestCase):
    def test_sticky_table_has_hard_cap(self) -> None:
        acct = {
            'uid': 'u', 'realm': 'cn', 'expires_at': 0, 'refresh_token': 'r',
            'pick_weight': 1.0, 'nickname': 'n',
        }
        with mock.patch.object(grouppool, '_MAX_STICKY_PER_GROUP', 5):
            for i in range(20):
                grouppool._select_next_account(
                    'g', [acct], target_realm='cn', bare_model='',
                    tried=set(), sticky_key=f'conv:{i}')
        self.assertLessEqual(len(grouppool._sticky_by_group['g']), 5)


class ToolCallAggregationTest(unittest.TestCase):
    def test_tool_calls_without_index_are_not_merged(self) -> None:
        def frame(tc: dict) -> bytes:
            return ('data: ' + json.dumps({
                'id': 'r', 'choices': [{'delta': {'tool_calls': [tc]}}],
            }) + '\n\n').encode()

        raw = (
            frame({'id': 'a', 'function': {'name': 'alpha', 'arguments': '{"x":1}'}})
            + frame({'id': 'b', 'function': {'name': 'beta', 'arguments': '{"y":2}'}})
            + b'data: [DONE]\n\n'
        )
        completion, err = tencent.aggregate_chat_sse(raw, 'm')
        self.assertIsNone(err)
        calls = completion['choices'][0]['message']['tool_calls']
        self.assertEqual([c['function']['name'] for c in calls], ['alpha', 'beta'])

    def test_partial_stream_error_is_marked_for_no_retry(self) -> None:
        content = ('data: ' + json.dumps({
            'id': 'r', 'choices': [{'delta': {'content': 'hello'}}],
        }) + '\n\n').encode()
        error = ('data: ' + json.dumps({
            'code': 6004, 'msg': 'quota reached',
        }) + '\n\n').encode()
        completion, err = tencent.aggregate_chat_sse(content + error, 'm')
        self.assertIsNone(completion)
        self.assertTrue(err['partial'])


if __name__ == '__main__':
    unittest.main()

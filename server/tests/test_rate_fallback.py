"""请求级 6004 / model_cooling 自动回退单元测试。"""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import db  # noqa: E402
from server.routers import gateway, settings  # noqa: E402
from server.services import grouppool, pgsync, ratefallback  # noqa: E402


class _FakeResp:
    def __init__(self, status_code: int, payload: dict | None = None, text: str = '', headers: dict | None = None):
        self.status_code = status_code
        self._payload = payload
        self.text = text or (json.dumps(payload, ensure_ascii=False) if payload is not None else '')
        self.headers = headers or {}
        self.closed = False

    def json(self):
        if self._payload is None:
            raise ValueError('not json')
        return self._payload

    async def aclose(self):
        self.closed = True


class _FakeClient:
    def __init__(self, responses: list[_FakeResp], seen_models: list[str]):
        self._responses = responses
        self._seen = seen_models
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.aclose()

    async def post(self, url: str, json: dict, headers: dict):
        self._seen.append(json.get('model'))
        return self._responses.pop(0)

    def build_request(self, method: str, url: str, json: dict, headers: dict):
        return {'method': method, 'url': url, 'json': dict(json), 'headers': dict(headers)}

    async def send(self, req: dict, stream: bool = False):
        self._seen.append(req['json'].get('model'))
        return self._responses.pop(0)

    async def aclose(self):
        self.closed = True


class RateFallbackConfigTest(unittest.TestCase):
    def _with_setting(self, val):
        return mock.patch.object(
            db,
            'get_setting',
            side_effect=lambda k, d=None: val if k == ratefallback.SETTING_KEY else d,
        )

    def test_opt_in_empty_default(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False), self._with_setting(None):
            os.environ.pop('WB_RATE_FALLBACK_ENABLED', None)
            os.environ.pop('WB_RATE_FALLBACK_MAP', None)
            self.assertEqual(ratefallback.load_map(), {})
            self.assertIsNone(ratefallback.target_for('deepseek-v4.1-flash', {'realm': ''}))
            self.assertIsNone(ratefallback.target_for('cn:deepseek-v4.1-flash', {'realm': 'cn'}))

    def test_validate_rules(self) -> None:
        self.assertEqual(
            ratefallback.validate({
                ' cn:deepseek-v4.1-flash ': ' cn:deepseek-v4.1-flash-paid ',
                'deepseek-v4.1-flash': 'deepseek-v4.1-flash-paid',
                'global:deepseek-v4.1-flash': 'global:deepseek-v4.1-flash-sg',
                '': 'ignored',
                'ignored': '',
            }),
            {
                'cn:deepseek-v4.1-flash': 'cn:deepseek-v4.1-flash-paid',
                'deepseek-v4.1-flash': 'deepseek-v4.1-flash-paid',
                'global:deepseek-v4.1-flash': 'global:deepseek-v4.1-flash-sg',
            },
        )
        for bad in (
            ['not', 'a', 'dict'],
            {'*': 'deepseek-v4.1-flash-paid'},
            {'deepseek-v4.1-flash': '*'},
            {'deepseek-v4.1-flash': 'deepseek-v4.1-flash'},
            {'cn:deepseek-v4.1-flash': 'deepseek-v4.1-flash'},
            {'cn:deepseek-v4.1-flash': 'global:deepseek-v4.1-flash-sg'},
            {'global:deepseek-v4.1-flash': 'cn:deepseek-v4.1-flash-paid'},
        ):
            with self.assertRaises(ValueError, msg=f'expected ValueError for {bad!r}'):
                ratefallback.validate(bad)

    def test_target_for_with_configured_map(self) -> None:
        cfg = {'cn:deepseek-v4.1-flash': 'cn:deepseek-v4.1-flash-paid'}
        with mock.patch.dict(os.environ, {}, clear=False), self._with_setting(cfg):
            os.environ.pop('WB_RATE_FALLBACK_ENABLED', None)
            os.environ.pop('WB_RATE_FALLBACK_MAP', None)
            self.assertEqual(ratefallback.target_for('deepseek-v4.1-flash', {'realm': ''}), 'deepseek-v4.1-flash-paid')
            self.assertEqual(ratefallback.target_for('deepseek-v4.1-flash', {'realm': 'cn'}), 'cn:deepseek-v4.1-flash-paid')
            self.assertEqual(ratefallback.target_for('cn:deepseek-v4.1-flash', {'realm': 'cn'}), 'cn:deepseek-v4.1-flash-paid')
            self.assertEqual(ratefallback.target_for('cn:deepseek-v4.1-flash', {'realm': ''}), 'cn:deepseek-v4.1-flash-paid')
            self.assertIsNone(ratefallback.target_for('global:deepseek-v4.1-flash', {'realm': 'global'}))
            self.assertIsNone(ratefallback.target_for('deepseek-v4.1-flash-paid', {'realm': 'cn'}))
            self.assertIsNone(ratefallback.target_for('glm-5.2', {'realm': 'cn'}))

    def test_disabled_by_env_and_empty_db_override(self) -> None:
        cfg = {'cn:deepseek-v4.1-flash': 'cn:deepseek-v4.1-flash-paid'}
        with mock.patch.dict(os.environ, {'WB_RATE_FALLBACK_ENABLED': '0'}, clear=False), self._with_setting(cfg):
            self.assertIsNone(ratefallback.target_for('cn:deepseek-v4.1-flash', {'realm': 'cn'}))

        env = {'WB_RATE_FALLBACK_MAP': json.dumps(cfg)}
        with mock.patch.dict(os.environ, env, clear=False), self._with_setting({}):
            os.environ.pop('WB_RATE_FALLBACK_ENABLED', None)
            self.assertIsNone(ratefallback.target_for('cn:deepseek-v4.1-flash', {'realm': 'cn'}))

    def test_env_map_override_and_cross_realm_guard(self) -> None:
        env = {'WB_RATE_FALLBACK_MAP': json.dumps({
            'global:deepseek-v4.1-flash': 'global:deepseek-v4.1-flash-sg',
            'cn:a': 'global:b',
            'global:x': 'cn:y',
        })}
        with mock.patch.dict(os.environ, env, clear=False), self._with_setting(None):
            os.environ.pop('WB_RATE_FALLBACK_ENABLED', None)
            self.assertEqual(
                ratefallback.target_for('global:deepseek-v4.1-flash', {'realm': 'global'}),
                'global:deepseek-v4.1-flash-sg',
            )
            self.assertIsNone(ratefallback.target_for('global:deepseek-v4.1-flash', {'realm': 'cn'}))
            self.assertIsNone(ratefallback.target_for('cn:a', {'realm': 'cn'}))
            self.assertIsNone(ratefallback.target_for('global:x', {'realm': 'global'}))

    def test_settings_endpoints_and_pgsync_allowlist(self) -> None:
        self.assertIn(ratefallback.SETTING_KEY, pgsync._SETTING_ALLOWLIST)
        stored: dict[str, object] = {}
        with (
            mock.patch.object(db, 'get_setting', side_effect=lambda k, d=None: stored.get(k, d)),
            mock.patch.object(db, 'set_setting', side_effect=lambda k, v: stored.__setitem__(k, v)),
        ):
            self.assertEqual(settings.get_rate_fallback(user={'role': 'viewer'}), {})
            saved = settings.save_rate_fallback(
                {'cn:deepseek-v4.1-flash': 'cn:deepseek-v4.1-flash-paid'},
                user={'role': 'admin'},
            )
            self.assertEqual(saved, {'cn:deepseek-v4.1-flash': 'cn:deepseek-v4.1-flash-paid'})
            self.assertEqual(settings.get_rate_fallback(user={'role': 'viewer'}), saved)
            with self.assertRaises(HTTPException) as ctx:
                settings.save_rate_fallback({'*': 'deepseek-v4.1-flash-paid'}, user={'role': 'admin'})
            self.assertEqual(ctx.exception.status_code, 400)


class RateFallbackPredicateTest(unittest.TestCase):
    def _fail(self, status, body, text='', *, headers=None, provider_rate=False, request_rejected=False):
        return gateway._UpstreamFailure(
            status, body, text or json.dumps(body, ensure_ascii=False), headers or {},
            provider_rate=provider_rate, request_rejected=request_rejected,
        )

    def test_should_fallback_true_cases(self) -> None:
        cases = [
            self._fail(429, {'error': {'code': 'rate_limit_exceeded', 'message': '{"code":"6004","msg":"limit"}'}}),
            self._fail(429, {'error': {'type': 'rate_limit_error', 'code': 'rate_limit_exceeded', 'message': '6004: 当前模型已达到请求频率限制，请 100 秒后再试。', 'retry_after': 100}}, provider_rate=True),
            self._fail(429, {'error': {'code': 'rate_limit_exceeded', 'reason': 'model_cooling', 'message': 'cooling'}}, provider_rate=True),
            self._fail(503, {'error': {'code': 'no_healthy_account', 'reason': 'model_cooling', 'message': 'cooling'}}),
            self._fail(503, {'error': {'code': 'no_healthy_account', 'reason': 'unavailable', 'message': 'unavail'}}, headers={'Retry-After': '120'}),
        ]
        for f in cases:
            self.assertTrue(ratefallback.should_fallback(f), f)

    def test_should_fallback_false_cases(self) -> None:
        cases = [
            self._fail(429, {'error': {'code': 'rate_limit_exceeded', 'reason': 'model_busy'}}, provider_rate=True),
            self._fail(429, {'error': {'code': 'rate_limit_exceeded', 'message': 'generic slow down'}}),
            self._fail(503, {'error': {'code': 'no_healthy_account', 'reason': 'unavailable', 'message': 'unavail'}}),
            self._fail(503, {'error': {'code': 'no_healthy_account', 'reason': 'unavailable', 'message': 'unavail'}}, headers={'Retry-After': '0'}),
            self._fail(503, {'error': {'code': 'token_revoked', 'message': 'revoked'}}),
            self._fail(400, {'error': {'code': 'channel_check_rejected', 'message': 'nope'}}, request_rejected=True),
            self._fail(404, {'error': {'code': 'model_not_found', 'message': 'missing'}}),
            self._fail(502, {'error': {'code': 'bad_gateway', 'message': 'bad'}}),
        ]
        for reason in ('reauth', 'paused', 'restricted', 'credit_exhausted', 'empty', 'busy', 'cooling'):
            cases.append(self._fail(503, {'error': {'code': 'no_healthy_account', 'reason': reason}}))
        for f in cases:
            self.assertFalse(ratefallback.should_fallback(f), f)


class RateFallbackAsyncTest(unittest.IsolatedAsyncioTestCase):
    def _patch_cfg(self):
        cfg = {'cn:deepseek-v4.1-flash': 'cn:deepseek-v4.1-flash-paid'}
        return (
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch.object(db, 'get_setting', side_effect=lambda k, d=None: cfg if k == ratefallback.SETTING_KEY else d),
        )

    async def test_post_retries_once_on_6004(self) -> None:
        seen: list[str] = []
        r1 = _FakeResp(429, {'error': {'code': 'rate_limit_exceeded', 'message': '{"code":"6004","msg":"limit"}'}}, headers={'retry-after': '60'})
        r2 = _FakeResp(200, {'id': 'ok', 'choices': [{'message': {'content': 'OK'}}], 'usage': {'prompt_tokens': 1}})
        client = _FakeClient([r1, r2], seen)
        body = {'model': 'cn:deepseek-v4.1-flash', 'messages': []}
        e_patch, db_patch = self._patch_cfg()
        with e_patch, db_patch, mock.patch.object(grouppool, 'upstream_client', return_value=client):
            os.environ.pop('WB_RATE_FALLBACK_ENABLED', None)
            os.environ.pop('WB_RATE_FALLBACK_MAP', None)
            resp, data, failure, mapped = await ratefallback.post_with_fallback(
                {}, 'http://up/v1/chat/completions', body, {},
                key={'realm': 'cn'}, mapped='cn:deepseek-v4.1-flash',
                http_failure_fn=gateway._http_failure, timeout_fn=lambda: 10.0,
            )
        self.assertEqual(seen, ['cn:deepseek-v4.1-flash', 'cn:deepseek-v4.1-flash-paid'])
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(failure)
        self.assertEqual(mapped, 'cn:deepseek-v4.1-flash-paid')
        self.assertEqual(body['model'], 'cn:deepseek-v4.1-flash-paid')

    async def test_post_retries_on_503_unavailable_only_with_retry_after(self) -> None:
        seen: list[str] = []
        r1 = _FakeResp(503, {'error': {'code': 'no_healthy_account', 'reason': 'unavailable'}}, headers={'Retry-After': '100'})
        r2 = _FakeResp(200, {'id': 'ok', 'choices': []})
        client = _FakeClient([r1, r2], seen)
        body = {'model': 'cn:deepseek-v4.1-flash', 'messages': []}
        e_patch, db_patch = self._patch_cfg()
        with e_patch, db_patch, mock.patch.object(grouppool, 'upstream_client', return_value=client):
            os.environ.pop('WB_RATE_FALLBACK_ENABLED', None)
            os.environ.pop('WB_RATE_FALLBACK_MAP', None)
            resp, _, failure, mapped = await ratefallback.post_with_fallback(
                {}, 'http://up/v1/chat/completions', body, {},
                key={'realm': 'cn'}, mapped='cn:deepseek-v4.1-flash',
                http_failure_fn=gateway._http_failure, timeout_fn=lambda: 10.0,
            )
        self.assertEqual(seen, ['cn:deepseek-v4.1-flash', 'cn:deepseek-v4.1-flash-paid'])
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(failure)
        self.assertEqual(mapped, 'cn:deepseek-v4.1-flash-paid')

        seen2: list[str] = []
        r3 = _FakeResp(503, {'error': {'code': 'no_healthy_account', 'reason': 'unavailable'}})
        client2 = _FakeClient([r3], seen2)
        body2 = {'model': 'cn:deepseek-v4.1-flash', 'messages': []}
        e_patch2, db_patch2 = self._patch_cfg()
        with e_patch2, db_patch2, mock.patch.object(grouppool, 'upstream_client', return_value=client2):
            os.environ.pop('WB_RATE_FALLBACK_ENABLED', None)
            os.environ.pop('WB_RATE_FALLBACK_MAP', None)
            _, _, failure2, mapped2 = await ratefallback.post_with_fallback(
                {}, 'http://up/v1/chat/completions', body2, {},
                key={'realm': 'cn'}, mapped='cn:deepseek-v4.1-flash',
                http_failure_fn=gateway._http_failure, timeout_fn=lambda: 10.0,
            )
        self.assertEqual(seen2, ['cn:deepseek-v4.1-flash'])
        self.assertIsNotNone(failure2)
        self.assertEqual(failure2.status, 503)
        self.assertEqual(mapped2, 'cn:deepseek-v4.1-flash')

    async def test_post_does_not_retry_on_reauth_or_loop_on_paid(self) -> None:
        seen: list[str] = []
        r1 = _FakeResp(503, {'error': {'code': 'no_healthy_account', 'reason': 'reauth'}})
        client = _FakeClient([r1], seen)
        body = {'model': 'cn:deepseek-v4.1-flash', 'messages': []}
        e_patch, db_patch = self._patch_cfg()
        with e_patch, db_patch, mock.patch.object(grouppool, 'upstream_client', return_value=client):
            os.environ.pop('WB_RATE_FALLBACK_ENABLED', None)
            os.environ.pop('WB_RATE_FALLBACK_MAP', None)
            _, _, failure, mapped = await ratefallback.post_with_fallback(
                {}, 'http://up/v1/chat/completions', body, {},
                key={'realm': 'cn'}, mapped='cn:deepseek-v4.1-flash',
                http_failure_fn=gateway._http_failure, timeout_fn=lambda: 10.0,
            )
        self.assertEqual(seen, ['cn:deepseek-v4.1-flash'])
        self.assertEqual(failure.status, 503)
        self.assertEqual(mapped, 'cn:deepseek-v4.1-flash')

        seen2: list[str] = []
        r2 = _FakeResp(429, {'error': {'code': 'rate_limit_exceeded', 'message': '{"code":"6004","msg":"limit"}'}})
        client2 = _FakeClient([r2], seen2)
        body2 = {'model': 'cn:deepseek-v4.1-flash-paid', 'messages': []}
        e_patch2, db_patch2 = self._patch_cfg()
        with e_patch2, db_patch2, mock.patch.object(grouppool, 'upstream_client', return_value=client2):
            os.environ.pop('WB_RATE_FALLBACK_ENABLED', None)
            os.environ.pop('WB_RATE_FALLBACK_MAP', None)
            _, _, failure2, _ = await ratefallback.post_with_fallback(
                {}, 'http://up/v1/chat/completions', body2, {},
                key={'realm': 'cn'}, mapped='cn:deepseek-v4.1-flash-paid',
                http_failure_fn=gateway._http_failure, timeout_fn=lambda: 10.0,
            )
        self.assertEqual(seen2, ['cn:deepseek-v4.1-flash-paid'])
        self.assertEqual(failure2.status, 429)

    async def test_post_retries_at_most_once_when_both_fail(self) -> None:
        seen: list[str] = []
        r1 = _FakeResp(429, {'error': {'code': 'rate_limit_exceeded', 'message': '{"code":"6004","msg":"limit"}'}})
        r2 = _FakeResp(503, {'error': {'code': 'token_revoked', 'message': 'revoked'}})
        client = _FakeClient([r1, r2], seen)
        body = {'model': 'cn:deepseek-v4.1-flash', 'messages': []}
        e_patch, db_patch = self._patch_cfg()
        with e_patch, db_patch, mock.patch.object(grouppool, 'upstream_client', return_value=client):
            os.environ.pop('WB_RATE_FALLBACK_ENABLED', None)
            os.environ.pop('WB_RATE_FALLBACK_MAP', None)
            _, _, failure, mapped = await ratefallback.post_with_fallback(
                {}, 'http://up/v1/chat/completions', body, {},
                key={'realm': 'cn'}, mapped='cn:deepseek-v4.1-flash',
                http_failure_fn=gateway._http_failure, timeout_fn=lambda: 10.0,
            )
        self.assertEqual(seen, ['cn:deepseek-v4.1-flash', 'cn:deepseek-v4.1-flash-paid'])
        self.assertEqual(failure.status, 503)
        self.assertEqual(mapped, 'cn:deepseek-v4.1-flash-paid')

    async def test_stream_retries_once_on_6004(self) -> None:
        seen: list[str] = []
        r1 = _FakeResp(429, {'error': {'code': 'rate_limit_exceeded', 'message': '{"code":"6004","msg":"limit"}'}})
        r2 = _FakeResp(200, None, text='data: {}\n\ndata: [DONE]\n\n', headers={'content-type': 'text/event-stream'})
        clients = [_FakeClient([r1], seen), _FakeClient([r2], seen)]

        async def _fake_handshake(resp, client, limit=1 << 20):
            if resp.status_code >= 400:
                await resp.aclose()
                await client.aclose()
                return gateway._http_failure(resp, resp.json()), None
            async def _gen():
                yield b'data: [DONE]\n\n'
            return None, _gen()

        body = {'model': 'cn:deepseek-v4.1-flash', 'messages': [], 'stream': True}
        e_patch, db_patch = self._patch_cfg()
        with e_patch, db_patch, mock.patch.object(grouppool, 'upstream_client', side_effect=lambda *a, **kw: clients.pop(0)):
            os.environ.pop('WB_RATE_FALLBACK_ENABLED', None)
            os.environ.pop('WB_RATE_FALLBACK_MAP', None)
            _, resp, failure, _, mapped = await ratefallback.stream_with_fallback(
                {}, 'http://up/v1/chat/completions', body, {},
                key={'realm': 'cn'}, mapped='cn:deepseek-v4.1-flash',
                handshake_fn=_fake_handshake, timeout_fn=lambda: 10.0,
            )
        self.assertEqual(seen, ['cn:deepseek-v4.1-flash', 'cn:deepseek-v4.1-flash-paid'])
        self.assertIsNone(failure)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(mapped, 'cn:deepseek-v4.1-flash-paid')


if __name__ == '__main__':
    unittest.main()

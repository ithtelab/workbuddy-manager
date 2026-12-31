"""聊天走 SOCKS5 开关：读写、校验、写 config 保留其它键（离线可跑部分）。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server import config
from server.services import chatproxy, wb2api


class _FakeAtomic:
    class AuthFileChangedError(Exception):
        pass

    @staticmethod
    def _atomic_write_json(path, payload, expected=None):
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')


class ChatProxyStateTest(unittest.TestCase):
    def test_upstream_inference_direct_env_runtime_config_precedence(self):
        config.set_runtime_inference_direct(None)
        self.addCleanup(config.set_runtime_inference_direct, None)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            path.write_text(json.dumps({'upstream': {'inference_direct': True}}), encoding='utf-8')
            with mock.patch.object(config, 'UPSTREAM_CONFIG', path), \
                    mock.patch.dict('os.environ', {'WB2A_INFERENCE_DIRECT': ''}, clear=False):
                self.assertTrue(config.upstream_inference_direct())
                # /status observed runtime wins over config.json.
                config.set_runtime_inference_direct(False)
                self.assertFalse(config.upstream_inference_direct())
                # Environment variable wins over observed runtime.
                with mock.patch.dict('os.environ', {'WB2A_INFERENCE_DIRECT': 'true'}, clear=False):
                    self.assertTrue(config.upstream_inference_direct())
                with mock.patch.dict('os.environ', {'WB2A_INFERENCE_DIRECT': 'not-a-bool'}, clear=False):
                    self.assertFalse(config.upstream_inference_direct())
                # 与 Go strconv.ParseBool 同口径：yes/on 等不识别，回落。
                with mock.patch.dict('os.environ', {'WB2A_INFERENCE_DIRECT': 'yes'}, clear=False):
                    self.assertFalse(config.upstream_inference_direct())
                with mock.patch.dict('os.environ', {'WB2A_INFERENCE_DIRECT': 'True'}, clear=False):
                    self.assertTrue(config.upstream_inference_direct())
                path.write_text(json.dumps({'upstream': {}}), encoding='utf-8')
                config.set_runtime_inference_direct(None)
                with mock.patch.dict('os.environ', {'WB2A_INFERENCE_DIRECT': ''}, clear=False):
                    self.assertFalse(config.upstream_inference_direct())

    def test_state_from_config_maps_inverse_of_inference_direct(self):
        on = chatproxy._state_from_config({'available': True, 'upstream': {'inference_direct': False}})
        self.assertTrue(on['chat_uses_socks'])
        self.assertFalse(on['inference_direct'])
        off = chatproxy._state_from_config({'available': True, 'upstream': {'inference_direct': True}})
        self.assertFalse(off['chat_uses_socks'])
        self.assertTrue(off['inference_direct'])

    def test_missing_key_defaults_to_socks_on(self):
        state = chatproxy._state_from_config({'available': True, 'upstream': {}})
        self.assertFalse(state['inference_direct'])
        self.assertTrue(state['chat_uses_socks'])

    def test_effective_state_after_save_reports_env_override(self):
        import asyncio
        saved = {'available': True, 'inference_direct': False, 'chat_uses_socks': True,
                 'effective_source': 'config', 'config_inference_direct': False}
        config.set_runtime_inference_direct(None)
        self.addCleanup(config.set_runtime_inference_direct, None)
        with mock.patch.object(wb2api, 'get_status', mock.AsyncMock(
                return_value={'connected': True, 'inference_direct': True})):
            state = asyncio.run(chatproxy.effective_state_after_save(saved))
        self.assertTrue(state['inference_direct'])
        self.assertFalse(state['chat_uses_socks'])
        self.assertEqual(state['effective_source'], 'upstream')
        self.assertIs(state['config_inference_direct'], False)
        self.assertTrue(state.get('pending_reload'))
        # 热重载完成后再次 GET，运行期仍与配置不同才提示 env override（非 pending）。
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            path.write_text(json.dumps({'upstream': {'inference_direct': False}}), encoding='utf-8')
            with mock.patch.object(config, 'UPSTREAM_CONFIG', path), \
                    mock.patch.object(wb2api, 'get_status', mock.AsyncMock(
                        return_value={'connected': True, 'inference_direct': True})):
                eff = asyncio.run(chatproxy.read_effective_state())
        self.assertFalse(eff.get('pending_reload', False))
        self.assertIs(eff['config_inference_direct'], False)
        self.assertIs(eff['inference_direct'], True)
        # 保存后的配置值/运行期一致时不应标记 pending_reload。
        with mock.patch.object(wb2api, 'get_status', mock.AsyncMock(
                return_value={'connected': True, 'inference_direct': False})):
            same = asyncio.run(chatproxy.effective_state_after_save(saved))
        self.assertFalse(same.get('pending_reload', False))
        self.assertIs(same['inference_direct'], False)
        self.assertIs(same['config_inference_direct'], False)
        # 显式传入探测结果时不再发网络探测。
        with mock.patch.object(wb2api, 'get_status', mock.AsyncMock(side_effect=AssertionError('probed'))):
            state2 = asyncio.run(chatproxy.effective_state_after_save(
                saved, probe={'connected': True, 'inference_direct': False}))
        self.assertFalse(state2['inference_direct'])
        self.assertEqual(state2['effective_source'], 'upstream')
        self.assertIs(state2['config_inference_direct'], False)

    def test_get_keeps_pending_during_reload_then_clears(self):
        import asyncio
        chatproxy.clear_pending()
        self.addCleanup(chatproxy.clear_pending)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            path.write_text(json.dumps({'upstream': {'inference_direct': True}}), encoding='utf-8')
            # 保存后运行期仍是旧值（False），配置已是 True。
            with mock.patch.object(config, 'UPSTREAM_CONFIG', path), \
                    mock.patch.object(wb2api, 'get_status', mock.AsyncMock(
                        return_value={'connected': True, 'inference_direct': False})):
                saved = chatproxy._state_from_config({'available': True, 'upstream': {'inference_direct': True}})
                eff = asyncio.run(chatproxy.effective_state_after_save(
                    saved, probe={'connected': True, 'inference_direct': False}))
                self.assertTrue(eff.get('pending_reload'))
                chatproxy.note_saved_state(eff)
                mid = asyncio.run(chatproxy.read_effective_state())
                self.assertTrue(mid.get('pending_reload'), 'GET 在热重载窗口内应继续返回 pending')
                self.assertFalse(mid['inference_direct'], '运行期仍旧值，目标由 config_inference_direct 表达')
                self.assertIs(mid['config_inference_direct'], True)
                # 运行期追上配置后 pending 清除。
                with mock.patch.object(wb2api, 'get_status', mock.AsyncMock(
                        return_value={'connected': True, 'inference_direct': True})):
                    done = asyncio.run(chatproxy.read_effective_state())
                self.assertFalse(done.get('pending_reload', False))
                # 标记已清除：再次 GET 不会复活 pending。
                with mock.patch.object(wb2api, 'get_status', mock.AsyncMock(
                        return_value={'connected': True, 'inference_direct': False})):
                    after = asyncio.run(chatproxy.read_effective_state())
                self.assertFalse(after.get('pending_reload', False))
            # 超过等待窗口仍未追上（如环境变量覆盖）→ 不再 pending，交由 env override 提示。
            with mock.patch.object(config, 'UPSTREAM_CONFIG', path), \
                    mock.patch.object(wb2api, 'get_status', mock.AsyncMock(
                        return_value={'connected': True, 'inference_direct': False})):
                chatproxy.note_saved_state({'pending_reload': True, 'config_inference_direct': True})
                chatproxy._pending_until = 1.0
                expired = asyncio.run(chatproxy.read_effective_state())
            self.assertFalse(expired.get('pending_reload', False))
            self.assertFalse(chatproxy._pending_until > 0)

    def test_save_updates_runtime_cache_when_probe_unavailable(self):
        import asyncio
        config.set_runtime_inference_direct(True)
        self.addCleanup(config.set_runtime_inference_direct, None)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            path.write_text(json.dumps({'upstream': {'inference_direct': True}}), encoding='utf-8')
            import sys, types
            fake = _FakeAtomic
            fake_tencent = types.ModuleType('server.services.tencent')
            fake_tencent._atomic_write_json = fake._atomic_write_json
            fake_tencent.AuthFileChangedError = fake.AuthFileChangedError
            old = sys.modules.get('server.services.tencent')
            sys.modules['server.services.tencent'] = fake_tencent
            try:
                with mock.patch.object(config, 'UPSTREAM_CONFIG', path), \
                        mock.patch.object(wb2api, '_realm'):
                    saved = chatproxy.save_state(True)  # chat_uses_socks=True -> direct=False
            finally:
                if old is not None:
                    sys.modules['server.services.tencent'] = old
                else:
                    sys.modules.pop('server.services.tencent', None)
            self.assertFalse(saved['inference_direct'])
            self.assertIs(config._RUNTIME_INFERENCE_DIRECT, False,
                          '保存配置后本地运行期缓存必须跟随新值，不能保留旧值')
            with mock.patch.object(config, 'UPSTREAM_CONFIG', path), \
                    mock.patch.object(wb2api, 'get_status', mock.AsyncMock(
                        return_value={'connected': False, 'error': 'down'})):
                state = asyncio.run(chatproxy.read_effective_state())
            self.assertFalse(state['inference_direct'])
            self.assertTrue(state['chat_uses_socks'])

    def test_pending_window_survives_probe_failure_after_save(self):
        import asyncio
        chatproxy.clear_pending()
        self.addCleanup(chatproxy.clear_pending)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            path.write_text(json.dumps({'upstream': {'inference_direct': True}}), encoding='utf-8')
            saved = chatproxy._state_from_config({'available': True, 'upstream': {'inference_direct': True}})
            # probe returns connected=False (upstream restarting)
            with mock.patch.object(wb2api, 'get_status', mock.AsyncMock(
                    return_value={'connected': False, 'error': 'down'})):
                eff = asyncio.run(chatproxy.effective_state_after_save(saved, probe={'connected': False}))
            self.assertEqual(eff.get('effective_source'), 'config')
            chatproxy.note_saved_state(eff)
            with mock.patch.object(config, 'UPSTREAM_CONFIG', path), \
                    mock.patch.object(wb2api, 'get_status', mock.AsyncMock(
                        return_value={'connected': False, 'error': 'down'})):
                mid = asyncio.run(chatproxy.read_effective_state())
            self.assertTrue(mid.get('pending_reload'), '探测失败保存后窗口内应保持 pending')
            self.assertIs(mid['inference_direct'], True)
            with mock.patch.object(config, 'UPSTREAM_CONFIG', path), \
                    mock.patch.object(wb2api, 'get_status', mock.AsyncMock(
                        return_value={'connected': True, 'inference_direct': True})):
                done = asyncio.run(chatproxy.read_effective_state())
            self.assertFalse(done.get('pending_reload', False))
            self.assertEqual(done.get('effective_source'), 'upstream')

        state = chatproxy._state_from_config({'available': False, 'error': 'missing'})
        self.assertFalse(state['available'])
        self.assertIsNone(state['chat_uses_socks'])
        self.assertEqual(state['error'], 'missing')

    def test_status_probe_for_named_group_does_not_poison_default_cache(self):
        import asyncio
        from server import config as cfg
        cfg.set_runtime_inference_direct(None)
        self.addCleanup(cfg.set_runtime_inference_direct, None)
        class _Resp:
            status_code = 200

            def json(self):
                return {'connected': True, 'inference_direct': True}
        class _Client:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *a):
                return False
            async def get(self, *a, **k):
                return _Resp()
        with mock.patch.object(cfg, 'http_client', return_value=_Client()):
            asyncio.run(wb2api.get_status(base_url='https://group-b.example'))
        self.assertIsNone(cfg._RUNTIME_INFERENCE_DIRECT)
        with mock.patch.object(cfg, 'http_client', return_value=_Client()):
            asyncio.run(wb2api.get_status())
        self.assertIs(cfg._RUNTIME_INFERENCE_DIRECT, True)

    def test_effective_state_uses_upstream_status_over_config(self):
        import asyncio
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            path.write_text(json.dumps({'upstream': {'inference_direct': False}}), encoding='utf-8')
            with mock.patch.object(config, 'UPSTREAM_CONFIG', path), \
                    mock.patch.object(wb2api, 'get_status', mock.AsyncMock(
                        return_value={'connected': True, 'inference_direct': True})):
                state = asyncio.run(chatproxy.read_effective_state())
                self.assertTrue(state['inference_direct'])
                self.assertFalse(state['chat_uses_socks'])
                self.assertEqual(state['effective_source'], 'upstream')
                self.assertIs(state['config_inference_direct'], False)
            with mock.patch.object(config, 'UPSTREAM_CONFIG', path), \
                    mock.patch.object(wb2api, 'get_status', mock.AsyncMock(
                        return_value={'connected': False, 'error': 'down'})):
                state = asyncio.run(chatproxy.read_effective_state())
                self.assertFalse(state['inference_direct'])
                self.assertTrue(state['chat_uses_socks'])
                self.assertEqual(state['effective_source'], 'config')
            with mock.patch.object(config, 'UPSTREAM_CONFIG', path), \
                    mock.patch.object(wb2api, 'get_status', mock.AsyncMock(
                        return_value={'connected': True, 'inference_direct': False})):
                state = asyncio.run(chatproxy.read_effective_state())
                self.assertEqual(state['effective_source'], 'upstream')
                self.assertIs(state['config_inference_direct'], False)

    def test_load_upstream_config_exposes_effective_inference_direct(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            path.write_text(json.dumps({'upstream': {'gzip_body': True}}), encoding='utf-8')
            with mock.patch.object(config, 'UPSTREAM_CONFIG', path):
                view = wb2api.load_upstream_config()
                self.assertIs(view['upstream']['inference_direct'], False)
            path.write_text(json.dumps({'upstream': {'inference_direct': True}}), encoding='utf-8')
            with mock.patch.object(config, 'UPSTREAM_CONFIG', path):
                view = wb2api.load_upstream_config()
                self.assertIs(view['upstream']['inference_direct'], True)

    def test_save_rejects_non_bool_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            original = {'api_key': 'keep', 'proxies': {'px': 'socks5://h:1'}, 'upstream': {'gzip_body': True}}
            path.write_text(json.dumps(original), encoding='utf-8')
            with mock.patch.object(config, 'UPSTREAM_CONFIG', path):
                for bad in ('true', 'false', 1, 0, None, [], {}):
                    with self.subTest(bad=bad), self.assertRaises(ValueError):
                        chatproxy.save_state(bad)
                self.assertEqual(json.loads(path.read_text()), original)

    def test_save_roundtrip_preserves_other_keys_and_maps_opposite(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            path.write_text(json.dumps({
                'api_key': 'keep', 'proxies': {'px': 'socks5://h:1'},
                'upstream': {'gzip_body': True, 'inference_direct': True},
            }), encoding='utf-8')
            import sys, types
            fake = _FakeAtomic
            fake_tencent = types.ModuleType('server.services.tencent')
            fake_tencent._atomic_write_json = fake._atomic_write_json
            fake_tencent.AuthFileChangedError = fake.AuthFileChangedError
            old = sys.modules.get('server.services.tencent')
            sys.modules['server.services.tencent'] = fake_tencent
            self.addCleanup(lambda: (sys.modules.__setitem__('server.services.tencent', old)
                                     if old is not None else sys.modules.pop('server.services.tencent', None)))
            with mock.patch.object(config, 'UPSTREAM_CONFIG', path), \
                    mock.patch.object(wb2api, '_realm') as realm:
                realm.invalidate = mock.Mock()
                on = chatproxy.save_state(True)
                self.assertTrue(on['chat_uses_socks'])
                self.assertFalse(on['inference_direct'])
                saved = json.loads(path.read_text())
                self.assertIs(saved['upstream']['inference_direct'], False)
                self.assertIs(saved['upstream']['gzip_body'], True)
                self.assertEqual(saved['api_key'], 'keep')
                self.assertEqual(saved['proxies'], {'px': 'socks5://h:1'})

                off = chatproxy.save_state(False)
                self.assertFalse(off['chat_uses_socks'])
                self.assertTrue(off['inference_direct'])
                saved2 = json.loads(path.read_text())
                self.assertIs(saved2['upstream']['inference_direct'], True)


class ChatProxyFailureTest(unittest.TestCase):
    def test_save_state_oserror_propagates_without_partial_state(self):
        import sys, types
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            original = {'proxies': {'px': 'socks5://h:1'}}
            path.write_text(json.dumps(original), encoding='utf-8')
            fake_tencent = types.ModuleType('server.services.tencent')
            def fail_write(_p, _payload, expected=None):
                raise OSError('read-only filesystem')
            fake_tencent._atomic_write_json = fail_write
            fake_tencent.AuthFileChangedError = _FakeAtomic.AuthFileChangedError
            old = sys.modules.get('server.services.tencent')
            sys.modules['server.services.tencent'] = fake_tencent
            self.addCleanup(lambda: (sys.modules.__setitem__('server.services.tencent', old)
                                     if old is not None else sys.modules.pop('server.services.tencent', None)))
            with mock.patch.object(config, 'UPSTREAM_CONFIG', path), \
                    mock.patch.object(wb2api, '_realm'):
                with self.assertRaises(OSError):
                    chatproxy.save_state(True)
            self.assertEqual(json.loads(path.read_text()), original)


class ChatProxyApiTest(unittest.TestCase):
    def setUp(self):
        try:
            from fastapi import FastAPI
            from fastapi.testclient import TestClient
        except ImportError:
            self.skipTest('fastapi/httpx not installed in this environment')
        from server import security
        from server.routers import proxies
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = Path(self.tmp.name) / 'config.json'
        self.cfg.write_text(json.dumps({'api_key': 'keep', 'proxies': {'px-a': 'socks5://u:p@a:1'}}))
        p = mock.patch.object(config, 'UPSTREAM_CONFIG', self.cfg)
        p.start(); self.addCleanup(p.stop)
        import sys, types
        fake_tencent = types.ModuleType('server.services.tencent')
        fake_tencent._atomic_write_json = _FakeAtomic._atomic_write_json
        fake_tencent.AuthFileChangedError = _FakeAtomic.AuthFileChangedError
        self._old_tencent = sys.modules.get('server.services.tencent')
        sys.modules['server.services.tencent'] = fake_tencent
        self.addCleanup(lambda: (sys.modules.__setitem__('server.services.tencent', self._old_tencent)
                                 if self._old_tencent is not None else sys.modules.pop('server.services.tencent', None)))
        p = mock.patch('server.services.wb2api._realm')
        realm = p.start(); realm.invalidate = mock.Mock(); self.addCleanup(p.stop)
        self.client = TestClient(self._app(proxies, security))

    def _app(self, proxies, security):
        from fastapi import FastAPI
        app = FastAPI()
        app.include_router(proxies.router)
        app.dependency_overrides[security.current_user] = lambda: {'username': 'admin', 'role': 'admin'}
        app.dependency_overrides[security.require_session_admin] = lambda: {'username': 'admin', 'role': 'admin'}
        return app

    def test_get_put_and_validation(self):
        reload_mock = mock.AsyncMock(return_value={'reload_scheduled': False})
        with mock.patch('server.routers.proxies._chat_proxy_reload', new=reload_mock):
            initial = self.client.get('/api/settings/chat-proxy').json()
            self.assertTrue(initial['available'])
            self.assertFalse(initial['inference_direct'])
            self.assertTrue(initial['chat_uses_socks'])

            bad = self.client.put('/api/settings/chat-proxy', json={'chat_uses_socks': 'yes'})
            self.assertEqual(bad.status_code, 400)
            self.assertTrue(self.client.get('/api/settings/chat-proxy').json()['chat_uses_socks'])

            off = self.client.put('/api/settings/chat-proxy', json={'chat_uses_socks': False})
            self.assertEqual(off.status_code, 200, off.text)
            self.assertFalse(off.json()['chat_uses_socks'])
            self.assertTrue(off.json()['inference_direct'])
            self.assertIs(json.loads(self.cfg.read_text())['upstream']['inference_direct'], True)
            self.assertIn('proxies', json.loads(self.cfg.read_text()))

            on = self.client.put('/api/settings/chat-proxy', json={'chat_uses_socks': True}).json()
            self.assertTrue(on['chat_uses_socks'])
            self.assertIs(json.loads(self.cfg.read_text())['upstream']['inference_direct'], False)
            self.assertEqual(reload_mock.await_count, 2)
            self.assertIs(on['reload_scheduled'], False)

    def test_put_only_reports_pending_when_runtime_differs(self):
        reload_mock = mock.AsyncMock(return_value={'reload_scheduled': True})
        with mock.patch('server.routers.proxies.reload.proxy_routes_changed', new=reload_mock), \
                mock.patch.object(wb2api, 'get_status', mock.AsyncMock(
                    return_value={'connected': True, 'inference_direct': True})):
            # 运行期仍为旧值（走 socks），配置刚改为直连 → pending。
            pending = self.client.put('/api/settings/chat-proxy',
                                      json={'chat_uses_socks': False}).json()
            self.assertTrue(pending.get('pending_reload'))
            self.assertIs(pending['config_inference_direct'], True)
            self.assertFalse(pending['chat_uses_socks'])
        with mock.patch('server.routers.proxies.reload.proxy_routes_changed', new=reload_mock), \
                mock.patch.object(wb2api, 'get_status', mock.AsyncMock(
                    return_value={'connected': True, 'inference_direct': False})):
            # 运行期已与刚写入配置一致 → 不应强制 pending。
            same = self.client.put('/api/settings/chat-proxy',
                                   json={'chat_uses_socks': True}).json()
            self.assertFalse(same.get('pending_reload', False))
            self.assertTrue(same['chat_uses_socks'])
            self.assertFalse(same['config_inference_direct'])


if __name__ == '__main__':
    unittest.main()

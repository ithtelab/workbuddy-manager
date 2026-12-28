"""原生配置只读导出。使用虚构密钥与目录，不访问客户端、账号或网络。"""
from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import config, keysvc, security, upstreamsvc
from server.routers import keys
from server.services import grouppool, keyimport, modelcatalog

TOKEN = 'wbk_only_a_synthetic_export_fixture'
NATIVE_CLIENTS = ('opencode', 'claude-code')
ENDPOINT = '/api/keys/export'


class NativeExportTests(unittest.TestCase):

    def setUp(self):
        self.user = {'role': 'admin', 'username': 'export-test'}
        self.key = {
            'id': 42, 'prefix': TOKEN[:12], 'name': 'demo', 'enabled': True,
            'expires_at': None, 'models': [], 'realm': '', 'upstream_id': None,
        }
        app = FastAPI()
        app.include_router(keys.router)
        app.dependency_overrides[security.current_user] = lambda: self.user
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

        self.resolve = self._mock(keysvc, 'resolve', return_value=self.key)
        self.audit = self._mock(security, 'audit')
        self.mapping = self._mock(keys.db, 'get_setting', return_value={})
        self.enabled = self._mock(keys, 'global_enabled', return_value=True)
        self.cache = self._mock(modelcatalog, 'cached_ids', return_value={'chat'})
        self.fetch = self._mock(modelcatalog, 'fetch_ids_blocking',
                                side_effect=AssertionError('不应访问默认上游'))
        self.group = self._mock(upstreamsvc, 'resolve_for_key')
        self.group_client = self._mock(grouppool, 'upstream_client')
        self.group_auth = self._mock(upstreamsvc, 'forward_api_key', return_value='fixture-service')

    def _mock(self, target, name, **options):
        patcher = patch.object(target, name, **options)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _post(self, client='opencode', **fields):
        return self.client.post(ENDPOINT, json={
            'token': TOKEN, 'client': client, 'base_url': 'https://panel.invalid/team/v1/', **fields,
        })

    def _success(self, *args, **kwargs):
        result = self._post(*args, **kwargs)
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    def _error(self, status, *args, **kwargs):
        result = self._post(*args, **kwargs)
        self.assertEqual(result.status_code, status, result.text)
        self.assertNotIn(TOKEN, result.text)
        return result.json()['detail']

    def test_admin_is_required_before_key_lookup(self):
        self.user['role'] = 'viewer'
        for client in NATIVE_CLIENTS:
            self._error(403, client)
        self.resolve.assert_not_called()
        self.audit.assert_not_called()

    def test_unknown_expired_disabled_keys_are_rejected(self):
        for key in (None, {**self.key, 'enabled': False}, {**self.key, 'expires_at': 1}):
            self.resolve.return_value = key
            for client in NATIVE_CLIENTS:
                self._error(403, client, models=['chat'])
        self.audit.assert_not_called()
        self.cache.assert_not_called()

    def test_opencode_uses_current_schema_and_isolates_each_key_and_realm(self):
        self.key['models'] = ['global:solo', 'cn:other', 'chat', 'chat']
        result = self._success(realm='global', default_model='chat')
        self.assertEqual(result['filename'], 'opencode.json')
        self.assertEqual(result['realm'], 'global')
        self.assertEqual(result['models'], ['chat', 'global:solo'])
        self.assertEqual(result['base_url'], 'https://panel.invalid/team/v1')
        cfg = result['settings_config']
        self.assertEqual(cfg['$schema'], 'https://opencode.ai/config.json')
        self.assertEqual(cfg['model'], 'workbuddy-global-42/global:chat')
        provider = cfg['providers']['workbuddy-global-42']
        self.assertEqual(provider['name'], 'WorkBuddy demo')
        self.assertEqual(provider['package'], '@opencode/ai/providers/openai-compatible')
        self.assertEqual(provider['settings'], {'baseURL': result['base_url'], 'apiKey': TOKEN})
        self.assertEqual(provider['models'], {
            'global:chat': {'name': 'global:chat'}, 'global:solo': {'name': 'global:solo'},
        })
        self.assertEqual(str(result).count(TOKEN), 1)
        self.assertNotIn(TOKEN[:12], repr(self.audit.call_args))
        self.assertEqual(self.audit.call_args.args[2], '42')
        self.assertEqual(self._success(realm='cn')['settings_config']['model'],
                         'workbuddy-cn-42/cn:other')
        self.key['id'] = 43
        self.assertEqual(self._success(realm='global')['settings_config']['model'],
                         'workbuddy-global-43/global:solo')
        self.cache.assert_not_called()

    def test_claude_preserves_subpath_and_uses_chat_for_every_slot(self):
        self.key['models'] = ['kling-v3-t2v', 'hunyuan-image-v3.0', 'movie', 'chat']
        self.mapping.return_value = {'movie': 'cn:kling-v3-i2v'}
        result = self._success('claude-code')
        self.assertEqual(result['filename'], 'settings.json')
        self.assertEqual(result['models'], ['chat'])
        cfg = result['settings_config']
        self.assertEqual(cfg['model'], 'cn:chat')
        env = cfg['env']
        self.assertEqual(env['ANTHROPIC_AUTH_TOKEN'], TOKEN)
        self.assertEqual(env['ANTHROPIC_BASE_URL'], 'https://panel.invalid/team/')
        self.assertEqual(env['ANTHROPIC_MODEL'], 'cn:chat')
        for slot in ('SONNET', 'HAIKU', 'OPUS', 'FABLE'):
            self.assertEqual(env[f'ANTHROPIC_DEFAULT_{slot}_MODEL'], 'cn:chat')
        self.assertEqual(str(result).count(TOKEN), 1)
        self.assertNotIn(TOKEN[:12], repr(self.audit.call_args))
        self._error(409, 'claude-code', models=['movie'])

    def test_whitelist_limits_both_explicit_and_default_models(self):
        self.key['models'] = ['cn:allowed']
        for client in NATIVE_CLIENTS:
            self._error(400, client, models=['allowed', 'denied'])
            self._error(400, client, default_model='denied')
            self._error(400, client, realm='global', models=['allowed'])
            self._error(409, client, realm='global')
        self.audit.assert_not_called()
        self.cache.assert_not_called()
        self.fetch.assert_not_called()

    def test_realms_follow_alias_target_but_whitelist_uses_requested_name(self):
        self.key.update(realm='global', models=['my-alias', 'domestic', 'glob'])
        self.mapping.return_value = {'my-alias': 'global:chat', 'domestic': 'cn:chat'}
        result = self._success()
        self.assertEqual(result['models'], ['my-alias', 'glob'])
        self.assertEqual(result['settings_config']['model'], 'workbuddy-global-42/my-alias')
        self.assertEqual(self._success('claude-code')['settings_config']['model'], 'my-alias')
        self._error(400, models=['global:chat'])
        self._error(400, realm='cn')
        self._error(400, realm='invalid')
        self._error(409, models=['domestic'])
        self.mapping.return_value = {'*': 'cn:chat'}
        self._error(409, models=['glob'])

    def test_legacy_targets_keep_shapes_and_exact_aliases(self):
        self.mapping.return_value = {'alias': 'cn:chat'}
        self.key['models'] = ['alias']
        zcode = self._success('zcode')['provider']['providerRule']['config']
        self.assertEqual(zcode['personalModelIds'], ['alias'])
        claude = self._success('ccswitch', app='claude')['settings_config']
        self.assertEqual(claude['env']['ANTHROPIC_MODEL'], 'alias')
        codex = self._success('ccswitch', app='codex')['settings_config']
        self.assertIn('model = "alias"', codex['config'])
        self._error(400, 'zcode', models=['other'])
        self._error(400, 'ccswitch', app='codex', models=['other'])

    def test_default_catalog_is_chat_only_for_selected_realm(self):
        result = self._success('claude-code', realm='global')
        self.assertEqual(result['settings_config']['model'], 'global:chat')
        self.cache.assert_called_once_with('global', chat_only=True)
        self.group.assert_not_called()
        self.group_client.assert_not_called()
        self.enabled.return_value = False
        self._error(409, realm='global', models=['chat'])
        self.fetch.assert_not_called()

    def test_disabled_global_also_covers_same_server_groups(self):
        self.key['upstream_id'] = 9
        self.group.return_value = {'id': 9, 'base_url': 'http://localhost:7863/'}
        self.enabled.return_value = False
        with patch.object(config, 'WB2API_BASE', 'http://127.0.0.1:7863'):
            self._error(409, realm='global', models=['chat'])
        self.group_client.assert_not_called()
        self.cache.assert_not_called()

    def test_derived_url_preserves_mount_path_while_default_model_needs_no_lookup(self):
        with patch.object(config, 'BASE_PATH', '/console'):
            result = self._success('claude-code', base_url='', default_model='chat')
        self.assertEqual(result['base_url'], 'http://testserver/console/v1')
        cfg = result['settings_config']
        self.assertEqual(cfg['env']['ANTHROPIC_BASE_URL'], 'http://testserver/console/')
        self.assertEqual(cfg['model'], 'cn:chat')
        self.cache.assert_not_called()
        self.fetch.assert_not_called()

    def _prepare_group(self, *, local):
        self.key['upstream_id'] = 9
        self.group.return_value = {'id': 9, 'base_url': 'https://group.invalid'}
        self._mock(upstreamsvc, 'uses_local_group_pool', return_value=local)
        client = MagicMock()
        client.get = AsyncMock(return_value=httpx.Response(200, json={'data': [
            {'id': 'global:chat'}, {'id': 'cn:other'}, {'id': 'global:hidden', 'disabled': True},
            {'id': 'global:art', 'modalities': {'output': ['image']}},
            {'id': 'global:film', 'video_generation': True},
        ]}))
        self.group_client.return_value.__aenter__.return_value = client
        return client.get

    def test_bound_group_only_uses_its_own_catalog_and_auth(self):
        for local in (False, True):
            get = self._prepare_group(local=local)
            self.enabled.return_value = local
            result = self._success(realm='global')
            self.assertEqual(result['models'], ['global:chat'])
            get.assert_awaited_once_with(
                'https://group.invalid/v1/models',
                headers={} if local else {'Content-Type': 'application/json',
                                          'Authorization': 'Bearer fixture-service'},
                **({'realm': 'global'} if local else {'follow_redirects': False}))
            self.assertNotIn('fixture-service', str(result))
            self.assertNotIn(TOKEN, repr(get.call_args))
        self.group_auth.assert_called_once_with(self.group.return_value)
        self.cache.assert_not_called()
        self.fetch.assert_not_called()

    def test_bound_group_failures_do_not_leak_or_fall_back(self):
        get = self._prepare_group(local=False)
        get.side_effect = [httpx.Response(403), RuntimeError(TOKEN),
                           httpx.Response(200, json={'code': 401, 'data': [{'id': 'stale'}]}),
                           httpx.Response(200, json={'data': [{'id': 'global:only'}]})]
        for _ in range(4):
            self._error(409, realm='cn')
        self.group.side_effect = upstreamsvc.UpstreamUnavailable(TOKEN)
        self._error(409, models=['manual'])
        self.group.assert_called_with(self.key)
        self.cache.assert_not_called()
        self.fetch.assert_not_called()
        self.audit.assert_not_called()

    def test_unsafe_endpoint_and_interpolated_settings_are_rejected(self):
        for base in ('file:///local', 'https://user:pass@panel.invalid', 'https://panel.invalid?a=b',
                     'https://panel.invalid/#frag', 'https://panel.invalid/' + TOKEN,
                     'https://panel.invalid/{env:PATH}'):
            self._error(400, models=['chat'], base_url=base)
        self._error(400, provider_name='{file:fixture}', models=['chat'])
        self._error(400, models=['{env:DUMMY}'])
        self._error(400, models=['fake#variant'])
        self._error(400, models=[TOKEN])
        self.audit.assert_not_called()

    def test_native_targets_are_never_local_install_or_detection_targets(self):
        with patch.object(config, 'LOCAL_IMPORT_ENABLED', True), \
                patch.object(keys, '_is_loopback', return_value=True), \
                patch.object(keyimport, 'detect') as detect, \
                patch.object(keyimport, 'client_closed') as close, \
                patch.object(keyimport, 'import_zcode') as write:
            path = '/api/keys/import-local'
            for client in NATIVE_CLIENTS:
                result = self.client.get(path + '/detect', params={'client': client})
                self.assertEqual(result.status_code, 400)
                result = self.client.post(path, json={'client': client, 'token': TOKEN})
                self.assertEqual(result.status_code, 400)
                self.assertNotIn(TOKEN, result.text)
            detect.assert_not_called()
            close.assert_not_called()
            write.assert_not_called()
            self.resolve.assert_not_called()


if __name__ == '__main__':
    unittest.main()

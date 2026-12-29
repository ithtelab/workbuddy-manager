"""固定账号开关的读写、热加载、权限和旧上游兼容性。"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from server import config, security
from server.routers import accounts, settings
from server.services import wb2api


_SETTINGS = '/api/settings/upstream'
_STATUS = '/api/upstream/status'


class SingleAccountSettingsTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(tmp) / 'config.json'
        self.enterContext(patch.multiple(
            config, UPSTREAM_CONFIG=self.path, WB2API_MODE='native',
            WB2API_CONFIG_MOUNT='auto', WB2API_BASE='http://default.test', WB2API_KEY=''))
        self.write({'api_key': 'private', 'pool': {'max_in_flight': 2, 'extra': 1}})
        self.audit = self.enterContext(patch.object(security, 'audit'))
        self.restart = self.enterContext(patch.object(settings.reload, 'request_restart', return_value=True))
        self.control = self.enterContext(patch.object(settings.updater, 'can_control_docker', return_value=False))
        self.mount = self.enterContext(patch.object(settings.reload, '_proxy_config_mount', return_value='unknown'))
        self.calls = []
        self.upstream = {'single_account': {
            'enabled': False, 'cn': {'state': 'idle'}, 'global': {'state': 'idle'},
        }}

        def respond(request: httpx.Request) -> httpx.Response:
            self.calls.append((str(request.url), request.headers.get('Authorization')))
            return httpx.Response(200, json=self.upstream)

        def client(*args, **kwargs) -> httpx.AsyncClient:
            return httpx.AsyncClient(transport=httpx.MockTransport(respond))

        self.enterContext(patch.object(config, 'http_client', client))
        self.user = {'username': 'operator', 'role': 'admin'}
        self.token = False

        def current(request: Request) -> dict:
            if self.token:
                request.state.token_id = 10
            return self.user

        app = FastAPI()
        app.include_router(settings.router)
        app.include_router(accounts.router)
        app.dependency_overrides[security.current_user] = current
        self.client = self.enterContext(TestClient(app))

    def write(self, data: dict) -> None:
        self.path.write_text(json.dumps(data), encoding='utf-8')

    def read(self) -> dict:
        return json.loads(self.path.read_text(encoding='utf-8'))

    def save(self, value: object, **extra) -> httpx.Response:
        return self.client.post(_SETTINGS, json={'pool': {'single_account': value}, **extra})

    def test_default_is_off_without_materializing_or_contacting_upstream(self) -> None:
        for cfg in ({}, {'pool': {'max_in_flight': 1}}):
            self.write(cfg)
            response = self.client.get(_SETTINGS)
            self.assertIs(response.json()['pool']['single_account'], False)
            self.assertEqual(self.read(), cfg)
        self.assertEqual(self.calls, [])

    def test_expiring_first_is_opt_in_and_needs_a_gateway_restart(self) -> None:
        original = self.read()
        settings_pool = self.client.get(_SETTINGS).json()['pool']
        self.assertIs(settings_pool['expiring_first'], False)
        self.assertEqual(self.read(), original)
        self.assertFalse(self.calls)
        # 回显补出的 false 不应把仅修改单账号的操作变成整机重启。
        settings_pool['single_account'] = True
        self.assertFalse(self.client.post(_SETTINGS, json={'pool': settings_pool}).json()['reload_scheduled'])
        self.restart.assert_not_called()
        body = {'pool': {'expiring_first': True, 'expiring_soon': '168 H'},
                'expected_expiring_first': False}
        response = self.client.post(_SETTINGS, json=body)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['reload_scheduled'])
        self.restart.assert_called_once()
        saved = self.client.get(_SETTINGS).json()['pool']
        self.assertEqual(saved, {**original['pool'], 'expiring_first': True, 'expiring_soon': '168h',
                                 'single_account': True, 'active_account_limit': 0})
        self.assertIn('pool.expiring_first=True', self.audit.call_args.args[-1])
        self.assertNotIn('expected_expiring_first', self.audit.call_args.args[-1])
        before = self.path.read_bytes()
        body['pool']['expiring_soon'] = '0'
        self.assertEqual(self.client.post(_SETTINGS, json=body).status_code, 409)
        self.user['role'] = 'viewer'
        self.assertEqual(self.client.post(_SETTINGS, json=body).status_code, 403)
        self.assertEqual(self.path.read_bytes(), before)
        self.restart.assert_called_once()

    def test_expiry_options_reject_bad_values_and_case_collisions(self) -> None:
        for field, bad_values in (
                ('expiring_first', [None, 0, 1, [], 'false']),
                ('EXPIRING_FIRST', [True]), ('Expiring_Soon', ['1h']),
                ('expiring_soon', [False, None, [], '7d', '2562048h', '9.9h', '９s'])):
            for bad in bad_values:
                with self.subTest(field=field, bad=bad):
                    self.assertEqual(self.client.post(_SETTINGS, json={'pool': {field: bad}}).status_code, 400)
        self.write({'pool': {'Expiring_First': False}})
        original = self.path.read_bytes()
        self.assertEqual(self.client.post(_SETTINGS, json={'pool': {'expiring_first': True}}).status_code, 400)
        self.assertEqual(self.path.read_bytes(), original)
        self.audit.assert_not_called()
        self.restart.assert_not_called()

    def test_session_admin_roundtrip_preserves_unrelated_fields_without_restart(self) -> None:
        for value in (True, False):
            result = self.save(value, expected_single_account=not value)
            self.assertEqual(result.status_code, 200)
            self.assertIs(result.json()['pool']['single_account'], value)
            self.assertIs(self.client.get(_SETTINGS).json()['pool']['single_account'], value)
            self.assertFalse(result.json()['reload_scheduled'])
            self.assertNotIn('reload_hint', result.json())
            self.assertNotIn('_single_account_only', result.json())
            self.assertNotIn('private', result.text)
            audit = self.audit.call_args.args[-1]
            self.assertIn(f'pool.single_account={value}', audit)
            self.assertNotIn('expected_single_account', audit)
            self.assertEqual(self.read(), {'api_key': 'private', 'pool': {
                'max_in_flight': 2, 'extra': 1, 'single_account': value}})
            self.upstream['single_account']['enabled'] = value
        self.assertEqual(self.calls, [('http://default.test/status', 'Bearer private')] * 2)
        self.restart.assert_not_called()
        self.control.assert_not_called()
        self.audit.assert_called()

    def test_invalid_patch_does_not_write_reload_or_audit(self) -> None:
        before = self.path.read_bytes()
        for bad in (None, 0, 1, -1, 1.0, 'true', 'false', [], {}):
            for resp in (self.save(bad), self.save(True, expected_single_account=bad)):
                with self.subTest(value=bad):
                    self.assertEqual(resp.status_code, 400)
                    self.assertIn('single_account', resp.text)
        for body in ({'pool': []}, {'pool': {'SINGLE_ACCOUNT': 1}},
                     {'pool': {'single_ACCOUNT': True, 'single_account': False}},
                     {'expected_single_account': False}):
            self.assertEqual(self.client.post(_SETTINGS, json=body).status_code, 400)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.calls, [])
        self.audit.assert_not_called()
        self.restart.assert_not_called()

    def test_old_editor_conflict_keeps_current_config(self) -> None:
        self.assertEqual(self.save(True).status_code, 200)
        self.audit.reset_mock()
        self.calls.clear()
        before = self.path.read_bytes()
        conflict = self.save(False, expected_single_account=False, schedule={'checkin_hours': [9]})
        self.assertEqual(conflict.status_code, 409)
        self.assertIn('刷新', conflict.text)
        self.assertEqual(self.path.read_bytes(), before)
        self.audit.assert_not_called()
        self.assertEqual(self.calls, [])
        self.restart.assert_not_called()

    def test_optimistic_check_is_in_same_lock_as_write(self) -> None:
        def update(_: int) -> str:
            try:
                wb2api.save_upstream_config({
                    'pool': {'single_account': True}, 'expected_single_account': False})
            except wb2api.UpstreamConfigConflict:
                return 'stale'
            return 'ok'

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(update, range(2)), ['stale', 'ok'])
        self.assertIs(self.read()['pool']['single_account'], True)

    def test_fixed_limit_defaults_and_joint_hot_reload(self) -> None:
        original = self.read()
        default = self.client.get(_SETTINGS).json()['pool']['active_account_limit']
        self.assertIs(type(default), int)
        self.assertEqual(default, 0)
        self.assertEqual(self.read(), original)
        self.assertEqual(self.calls, [])
        self.upstream['active_accounts'] = {'limit': 0, 'cn': 0, 'global': 0}
        body = {'pool': {'single_account': True, 'active_account_limit': 2},
                'expected_single_account': False, 'expected_active_account_limit': 0}
        saved = self.client.post(_SETTINGS, json=body)
        self.assertEqual(saved.status_code, 200)
        self.assertFalse(saved.json()['reload_scheduled'])
        self.assertNotIn('reload_hint', saved.json())
        self.assertNotIn('_watched_only', saved.json())
        self.assertNotIn('private', saved.text)
        self.assertEqual(self.read(), {**original, 'pool': {**original['pool'], **body['pool']}})
        self.assertEqual(len(self.calls), 1)
        details = self.audit.call_args.args[-1]
        self.assertIn('pool.single_account=True', details)
        self.assertIn('pool.active_account_limit=2', details)
        self.assertNotIn('expected_', details)
        # 旧客户端只改开关，不能抹掉上限。
        response = self.save(False).json()
        self.assertEqual(response['pool']['active_account_limit'], 2)
        for value in (100, 1, 0):
            response = self.client.post(_SETTINGS, json={'pool': {'active_account_limit': value}})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.client.get(_SETTINGS).json()['pool']['active_account_limit'], value)
            self.assertFalse(response.json()['reload_scheduled'])
        self.restart.assert_not_called()
        self.control.assert_not_called()

    def test_limit_and_other_changes_restart_once(self) -> None:
        self.upstream['active_accounts'] = {'limit': 0, 'cn': 0, 'global': 0}
        pool = {'active_account_limit': 2, 'max_in_flight': 3}
        result = self.client.post(_SETTINGS, json={'pool': pool}).json()
        self.assertTrue(result['reload_scheduled'])
        self.restart.assert_called_once()
        self.assertEqual(len(self.calls), 1)

    def test_fixed_limit_validation_rejects_aliases_and_invalid_cas_without_changes(self) -> None:
        before = self.path.read_bytes()
        for bad in (None, -1, 101, 2.0, True, False, '2', [], {}):
            for body in ({'pool': {'active_account_limit': bad}},
                         {'pool': {'active_account_limit': 2}, 'expected_active_account_limit': bad}):
                with self.subTest(body=body):
                    result = self.client.post(_SETTINGS, json=body)
                    self.assertEqual(result.status_code, 400)
                    self.assertIn('active_account_limit', result.text)
        for body in ({'pool': {'Active_Account_Limit': 1}},
                     {'pool': {'ACTIVE_ACCOUNT_LIMIT': 2, 'active_account_limit': 1}},
                     {'Pool': {'active_account_limit': 1}},
                     {'pool': {'active_account_limit': 1}, 'EXPECTED_ACTIVE_ACCOUNT_LIMIT': 2},
                     {'expected_active_account_limit': 0},
                     {'pool': {'single_account': True}, 'expected_active_account_limit': 1}):
            self.assertEqual(self.client.post(_SETTINGS, json=body).status_code, 400)
        self.assertEqual(self.path.read_bytes(), before)
        for current in ('{"pool":{"Active_Account_Limit":3}}',
                        '{"Pool":{"active_account_limit":3}}',
                        '{"pool":{"active_account_limit":2,"active_account_limit":3}}',
                        '{"pool":{"active_account_limit":2},"pool":{}}'):
            self.path.write_text(current, encoding='utf-8')
            result = self.client.post(_SETTINGS, json={'pool': {'active_account_limit': 1}})
            self.assertEqual(result.status_code, 400)
            self.assertEqual(self.path.read_text(encoding='utf-8'), current)
        self.assertEqual(self.calls, [])
        self.audit.assert_not_called()
        self.restart.assert_not_called()

    def test_fixed_limit_conflict_and_disk_readback(self) -> None:
        body = {'pool': {'active_account_limit': 2}, 'expected_active_account_limit': 0,
                'schedule': {'checkin_hours': [11]}}
        for value in (3, False, 0.0):
            self.write({'pool': {'active_account_limit': value}})
            before = self.path.read_bytes()
            result = self.client.post(_SETTINGS, json=body)
            self.assertEqual(result.status_code, 409)
            self.assertEqual(self.path.read_bytes(), before)
        self.write({})
        with patch.object(wb2api, 'load_upstream_config', return_value={'pool': {'active_account_limit': 1}}):
            self.assertEqual(self.client.post(_SETTINGS, json=body).status_code, 409)
        self.audit.assert_not_called()
        self.restart.assert_not_called()
        self.assertFalse(self.calls)

    def test_fixed_limit_race_has_only_one_winner(self) -> None:
        def save(value: int) -> str:
            try:
                wb2api.save_upstream_config({'pool': {'active_account_limit': value},
                                             'expected_active_account_limit': 0})
            except wb2api.UpstreamConfigConflict:
                return 'stale'
            return 'saved'

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(save, (2, 3)), ['stale', 'saved'])
        self.assertIn(self.read()['pool']['active_account_limit'], (2, 3))

    def test_limit_status_uses_only_runtime_and_valid_count_fields(self) -> None:
        self.write({'pool': {'active_account_limit': 4}})
        self.upstream['active_accounts'] = {'limit': 2, 'cn': 1, 'global': 2, 'uid': 'test-private'}
        self.user['role'] = 'viewer'
        runtime = self.client.get(_STATUS)
        self.assertEqual(runtime.json()['active_accounts'], {'limit': 2, 'cn': 1, 'global': 2})
        self.assertNotIn('test-private', runtime.text)
        self.upstream['single_account']['enabled'] = True
        self.upstream['active_accounts'] = {'limit': 0, 'cn': 1, 'global': 1}
        self.assertEqual(self.client.get(_STATUS).json()['active_accounts'], self.upstream['active_accounts'])
        self.assertEqual(self.client.get(_SETTINGS).json()['pool']['active_account_limit'], 4)
        body = {'pool': {'active_account_limit': 1}}
        self.assertEqual(self.client.post(_SETTINGS, json=body).status_code, 403)
        self.user['role'] = 'admin'
        self.token = True
        self.assertEqual(self.client.post(_SETTINGS, json=body).status_code, 403)
        self.assertEqual(self.read()['pool']['active_account_limit'], 4)
        self.assertEqual(len(self.calls), 2)
        self.audit.assert_not_called()
        self.restart.assert_not_called()

    def test_unverified_limit_support_not_reported_as_applied(self) -> None:
        body = {'pool': {'active_account_limit': 2}}
        for state in (None, {}, False, {'limit': 1}, {'limit': -1, 'cn': 0, 'global': 0},
                      {'limit': 2, 'cn': 0, 'global': 3},
                      {'limit': True, 'cn': 0, 'global': 0}, {'limit': 2, 'cn': '2', 'global': 0}):
            with self.subTest(state=state):
                if state is not None:
                    self.upstream['active_accounts'] = state
                saved = self.client.post(_SETTINGS, json=body).json()
                self.assertEqual(saved['pool']['active_account_limit'], 2)
                self.assertFalse(saved['reload_scheduled'])
                self.assertIn('升级', saved['reload_hint'])
                self.assertNotIn('active_accounts', self.client.get(_STATUS).json())
        with patch.object(wb2api, 'get_status', side_effect=asyncio.TimeoutError):
            result = self.client.post(_SETTINGS, json=body).json()
            self.assertIn('连接', result['reload_hint'])
        self.restart.assert_not_called()

    def test_full_section_edit_uses_actual_change_for_reload(self) -> None:
        config.WB2API_MODE = 'docker'
        config.WB2API_CONFIG_MOUNT = 'directory'
        body = {'pool': {'single_account': True, 'max_in_flight': 2, 'extra': 1}}
        self.assertFalse(self.client.post(_SETTINGS, json=body).json()['reload_scheduled'])
        self.control.assert_not_called()
        self.mount.assert_not_called()
        self.restart.assert_not_called()
        self.control.return_value = True
        body['pool']['max_in_flight'] = 3
        self.assertTrue(self.client.post(_SETTINGS, json=body).json()['reload_scheduled'])
        self.restart.assert_called_once()
        self.assertEqual(self.read()['pool']['max_in_flight'], 3)
        response = self.client.post(_SETTINGS, json={'pool': {'max_in_flight': 4}})
        self.assertIs(response.json()['pool']['single_account'], True)

    def test_single_file_mount_reports_manual_or_schedules_restart(self) -> None:
        config.WB2API_MODE = 'docker'
        config.WB2API_CONFIG_MOUNT = 'file'
        result = self.save(True).json()
        self.assertFalse(result['reload_scheduled'])
        self.assertIn('重启', result['reload_hint'])
        self.restart.assert_not_called()
        self.control.return_value = True
        result = self.save(False).json()
        self.assertTrue(result['reload_scheduled'])
        self.assertNotIn('reload_hint', result)
        self.restart.assert_called_once()

    def test_unknown_mount_never_claims_success_or_restarts(self) -> None:
        config.WB2API_MODE = 'docker'
        saved = self.save(True).json()
        self.assertFalse(saved['reload_scheduled'])
        self.assertIn('挂载', saved['reload_hint'])
        self.mount.assert_called_once()
        self.restart.assert_not_called()

    def test_legacy_or_unreachable_upstream_never_claims_success(self) -> None:
        for old in ({}, {'single_account': {}}, {'single_account': {'enabled': 1}}):
            self.upstream = old
            response = self.save(True).json()
            self.assertTrue(response['pool']['single_account'])
            self.assertIn('升级', response['reload_hint'])
            self.assertFalse(response['reload_scheduled'])
        with patch.object(wb2api, 'get_status', side_effect=asyncio.TimeoutError):
            response = self.save(False).json()
            self.assertIn('连接', response['reload_hint'])
            self.assertFalse(response['reload_scheduled'])
        self.restart.assert_not_called()

    def test_viewer_reads_runtime_independently_of_disk_and_cannot_save(self) -> None:
        self.user['role'] = 'viewer'
        self.upstream = {'single_account': {
            'enabled': True, 'cn': {'uid': '12345678', 'state': 'cooling',
                                   'until': '2026-12-28T06:00:00Z'},
            'global': {'state': 'reauth', 'uid': 'abcdefgh'}}}
        self.assertIs(self.client.get(_SETTINGS).json()['pool']['single_account'], False)
        self.assertEqual(self.client.get(_STATUS).json()['single_account'], self.upstream['single_account'])
        self.upstream = {'accounts': []}
        self.assertNotIn('single_account', self.client.get(_STATUS).json())
        self.assertEqual(self.save(True).status_code, 403)
        self.user['role'] = 'admin'
        self.token = True
        self.assertEqual(self.save(True).status_code, 403)
        self.assertNotIn('single_account', self.read()['pool'])
        self.restart.assert_not_called()
        self.audit.assert_not_called()

    def test_runtime_status_uses_only_selected_group(self) -> None:
        other = {'id': 2, 'base_url': 'https://other.test', 'api_key': 'other-key'}
        with patch.object(accounts.upstreamsvc, 'get_upstream', return_value=other):
            response = self.client.get(_STATUS, params={'upstream_id': 2})
        self.assertEqual(response.json()['single_account'], self.upstream['single_account'])
        self.assertEqual(self.calls, [('https://other.test/status', 'Bearer other-key')])
        local = {'id': 3, 'base_url': config.WB2API_BASE, 'auth_dir': str(self.path.parent / 'other')}
        with patch.object(accounts.upstreamsvc, 'get_upstream', return_value=local), \
                patch.object(accounts.grouppool, 'group_pool_status', return_value={'healthy': 1}):
            self.assertEqual(self.client.get(_STATUS, params={'upstream_id': 3}).json(), {'healthy': 1})
        self.assertEqual(len(self.calls), 1)

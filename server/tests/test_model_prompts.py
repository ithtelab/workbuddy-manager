"""Model prompt round trip through the existing settings route and file lock."""
import asyncio
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

from server import config, security
from server.routers import settings
from server.services import tencent, wb2api

_SETTINGS = '/api/settings/upstream'


class ModelPromptsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'config.json'
        self.path.write_text(json.dumps({'prompt': {'mode': 'append', 'file': 'keep.txt'},
                                         'other': 123}), encoding='utf-8')
        self.enterContext(patch.object(config, 'UPSTREAM_CONFIG', self.path))
        self.enterContext(patch.object(config, 'WB2API_MODE', 'docker'))
        self.enterContext(patch.object(config, 'WB2API_CONFIG_MOUNT', 'directory'))
        self.status = self.enterContext(patch.object(wb2api, 'get_status', return_value={
            'connected': True, 'prompt_reload': True, 'single_account': {'enabled': False},
        }))

    def test_roundtrip(self):
        rules = {'a': {'mode': 'custom', 'text': '第一行\n第二行'}, 'b': {'mode': 'passthrough'}}
        req = Request({'type': 'http', 'headers': [], 'client': ('127.0.0.1', 1)})
        user = {'role': 'admin'}
        with patch.object(settings.security, 'audit') as audit, patch.object(settings.reload, 'request_restart') as restart:
            res = asyncio.run(settings.save_upstream({'prompt': {'models': rules}}, req, user))
            self.assertFalse(res['reload_scheduled'])
            restart.assert_not_called()
            self.assertNotIn('第一行', str(audit.call_args))
        self.assertEqual(settings.get_upstream(req, user)['prompt']['models'], rules)
        self.assertNotIn('models', settings.get_upstream(req, {'role': 'viewer'})['prompt'])
        req.state.token_id = 2
        self.assertNotIn('models', settings.get_upstream(req, user)['prompt'])
        wb2api.save_upstream_config({'prompt': {'mode': 'passthrough'}})
        data = json.loads(self.path.read_text('utf-8'))
        self.assertEqual(data['prompt']['models'], rules)
        self.assertEqual(data['other'], 123)
        self.assertEqual(data['prompt']['file'], 'keep.txt')
        wb2api.save_upstream_config({'prompt': {'models': {}}})
        self.assertEqual(json.loads(self.path.read_text('utf-8'))['prompt']['models'], {})

    def test_global_and_combined_saves_use_file_watcher(self):
        req = Request({'type': 'http', 'headers': [], 'client': ('127.0.0.1', 1)})
        with (patch.object(settings.security, 'audit'),
              patch.object(settings.reload, 'request_restart', return_value=True) as restart,
              patch.object(settings.updater, 'can_control_docker', return_value=True) as docker):
            for fields in ({'file': 'new.txt'}, {'mode': 'custom'}, {'mode': 'passthrough'},
                           {'mode': 'append', 'file': 'both.txt', 'models': {'a': {'mode': 'passthrough'}}}):
                res = asyncio.run(settings.save_upstream({'prompt': fields}, req, {'role': 'admin'}))
                self.assertFalse(res['reload_scheduled'])
                self.assertNotIn('reload_hint', res)
                saved = json.loads(self.path.read_text('utf-8'))['prompt']
                for key, value in fields.items():
                    self.assertEqual(saved[key], value)
            restart.assert_not_called()
            docker.assert_not_called()
            res = asyncio.run(settings.save_upstream(
                {'prompt': {'mode': 'passthrough'}, 'reasoning_as_content': False}, req, {'role': 'admin'}))
            self.assertTrue(res['reload_scheduled'])
            restart.assert_called_once()

    def test_file_mount_needs_remount(self):
        req = Request({'type': 'http', 'headers': [], 'client': ('127.0.0.1', 1)})
        with (patch.object(settings.security, 'audit'),
              patch.object(config, 'WB2API_CONFIG_MOUNT', 'file'),
              patch.object(settings.reload, 'request_restart', return_value=True) as restart,
              patch.object(settings.updater, 'can_control_docker', side_effect=[True, False])):
            for scheduled in (True, False):
                res = asyncio.run(settings.save_upstream(
                    {'prompt': {'models': {}}}, req, {'role': 'admin'}))
                self.assertEqual(res['reload_scheduled'], scheduled)
                self.assertEqual('reload_hint' in res, not scheduled)
            restart.assert_called_once()

    def test_invalid_never_written(self):
        before = self.path.read_bytes()
        for value in [[], None, {'x': {}}, {'x': {'mode': 'append', 'text': ' '}},
                      {'x': {'mode': 'custom', 'text': '中' * 22000}},
                      {'x': {'mode': 'custom', 'text': 'abc\x00def'}},
                      {'x': {'mode': 'custom', 'text': 'ok', 'extra': True}},
                      {'bad\x07id': {'mode': 'passthrough'}}, {'bad\x9fid': {'mode': 'passthrough'}},
                      {'bad id': {'mode': 'passthrough'}}, {'x': {'mode': 'passthrough', 'text': 'oops'}}]:
            with self.subTest(value=type(value)), self.assertRaises(ValueError):
                wb2api.save_upstream_config({'prompt': {'models': value}})
            self.assertEqual(self.path.read_bytes(), before)

    def test_rule_limits_are_utf8_bytes(self):
        rule = {'mode': 'append', 'text': '例' * 21845 + '!'}
        exact = {str(i): rule for i in range(16)}
        tiny = {str(i): {'mode': 'passthrough'} for i in range(256)}
        for valid in (exact, tiny, {'例' * 85 + '!': rule}):
            self.assertEqual(wb2api._model_prompts(valid), valid)
        for bad in ({**exact, 'more': {'mode': 'append', 'text': '!'}},
                    {**tiny, 'more': {'mode': 'passthrough'}}, {'例' * 86: rule},
                    {'a': {**rule, 'text': rule['text'] + '!'}}):
            with self.assertRaises(ValueError):
                wb2api._model_prompts(bad)

    def api(self):
        self.user = {'username': 'operator', 'role': 'admin'}
        self.token = False

        def current(request: Request):
            if self.token:
                request.state.token_id = 2
            return self.user

        self.audit = self.enterContext(patch.object(security, 'audit'))
        self.restart = self.enterContext(patch.object(settings.reload, 'request_restart', return_value=True))
        self.docker = self.enterContext(patch.object(settings.updater, 'can_control_docker', return_value=True))
        app = FastAPI()
        app.include_router(settings.router)
        app.dependency_overrides[security.current_user] = current
        return self.enterContext(TestClient(app))

    def test_session_only_readback_even_after_an_unrelated_save(self):
        api = self.api()
        self.path.write_text('{}', encoding='utf-8')
        empty = api.get(_SETTINGS).json()
        self.assertRegex(empty['prompt_revision'], r'^[0-9a-f]{64}$')
        self.assertNotIn('prompt', empty)
        self.assertEqual(self.path.read_text('utf-8'), '{}')
        rules = {'a': {'mode': 'append', 'text': 'private-content'}}
        saved = api.post(_SETTINGS, json={'prompt': {'models': rules},
                                          'expected_prompt_revision': empty['prompt_revision']}).json()
        self.assertNotIn('_watched_only', saved)
        self.assertNotEqual(empty['prompt_revision'], saved['prompt_revision'])
        self.assertEqual(saved['prompt']['models'], rules)
        result = api.post(_SETTINGS, json={'pool': {'single_account': True}}).json()
        self.assertEqual(result['prompt_revision'], saved['prompt_revision'])
        self.assertEqual(result['prompt']['models'], rules)
        self.assertEqual(api.get(_SETTINGS).json()['prompt_revision'], saved['prompt_revision'])
        self.assertNotIn('private-content', str(self.audit.call_args_list))
        self.assertNotIn('expected_prompt_revision', str(self.audit.call_args_list))
        self.assertNotIn('private-content', str(wb2api.load_upstream_config()))
        for role, token in [('viewer', False), ('admin', True)]:
            self.user['role'], self.token = role, token
            response = api.get(_SETTINGS)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn('private-content', response.text)
            self.assertNotIn('prompt_revision', response.json())
            self.assertNotIn('models', response.json()['prompt'])
            self.assertEqual(api.post(_SETTINGS, json={'prompt': {'models': {}}}).status_code, 403)
        self.assertEqual(json.loads(self.path.read_text('utf-8'))['prompt']['models'], rules)

    def test_stale_global_and_model_edit_are_atomic(self):
        api = self.api()
        original = api.get(_SETTINGS).json()['prompt_revision']
        # 改变键顺序和独立字段不应阻塞本次保存。
        self.path.write_text('{"prompt":{"file":"keep.txt","mode":"append"},"other":456}', encoding='utf-8')
        saved = api.post(_SETTINGS, json={'expected_prompt_revision': original,
                                          'prompt': {'file': 'new.txt'}}).json()
        self.assertNotEqual(saved['prompt_revision'], original)
        self.status.reset_mock()
        self.audit.reset_mock()
        before = self.path.read_bytes()
        response = api.post(_SETTINGS, json={'expected_prompt_revision': original,
                                             'pool': {'single_account': True}, 'expected_single_account': False,
                                             'prompt': {'models': {'a': {'mode': 'passthrough'}}}})
        self.assertEqual(response.status_code, 409)
        self.assertIn('刷新', response.json()['detail'])
        self.assertEqual(before, self.path.read_bytes())
        self.audit.assert_not_called()
        self.status.assert_not_called()
        self.restart.assert_not_called()

    def test_revision_check_and_write_share_one_lock(self):
        revision = wb2api.load_upstream_config(include_model_prompts=True)['prompt_revision']

        def save(model):
            try:
                return wb2api.save_upstream_config({
                    'expected_prompt_revision': revision,
                    'prompt': {'models': {model: {'mode': 'passthrough'}}},
                }, include_model_prompts=True)['prompt_revision']
            except wb2api.UpstreamConfigConflict:
                return 'stale'

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(save, ['a', 'b']))
        actual = wb2api.load_upstream_config(include_model_prompts=True)
        self.assertCountEqual(results, ['stale', actual['prompt_revision']])
        self.assertNotEqual(revision, actual['prompt_revision'])

    def test_external_replacement_cannot_be_mistaken_for_own_receipt(self):
        api = self.api()
        # 另一个进程在原子替换之后、锁内回读之前写了其他内容。
        write = tencent._atomic_write_json

        def external(path, cfg, **kwargs):
            write(path, cfg, **kwargs)
            write(path, {'prompt': {'mode': 'passthrough'}})

        with patch.object(tencent, '_atomic_write_json', side_effect=external):
            response = api.post(_SETTINGS, json={'prompt': {'mode': 'custom'}})
        self.assertEqual(response.status_code, 409)
        self.assertNotIn('prompt_revision', response.json())
        self.status.assert_not_called()

    def test_external_write_before_replace_preserves_newer_config(self):
        api = self.api()
        write = tencent._atomic_write_json

        def external(path, cfg, **kwargs):
            write(path, {'other': 'external edit'})
            write(path, cfg, **kwargs)

        with patch.object(tencent, '_atomic_write_json', side_effect=external):
            response = api.post(_SETTINGS, json={'prompt': {'mode': 'custom'}})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(json.loads(self.path.read_text('utf-8')), {'other': 'external edit'})
        self.status.assert_not_called()

    def test_disk_error_never_returns_a_receipt_or_schedules_reload(self):
        api = self.api()
        before = self.path.read_bytes()
        with patch.object(tencent, '_atomic_write_json', side_effect=OSError('private-path')):
            response = api.post(_SETTINGS, json={'prompt': {'mode': 'custom'}})
        self.assertEqual(response.status_code, 503)
        self.assertNotIn('private-path', response.text)
        self.assertEqual(before, self.path.read_bytes())
        self.status.assert_not_called()
        self.restart.assert_not_called()

    def test_malformed_config_is_hidden_and_does_not_clear_rules(self):
        api = self.api()
        for doc in [{'Prompt': {}}, {'prompt': None}, {'prompt': []}, {'prompt': {'mode': []}},
                    {'prompt': {'models': {'a': None}}}, {'prompt': {'File': 'private-content'}},
                    {'prompt': {'models': {}, 'Models': {'x': {'mode': 'append', 'text': 'private-content'}}}},
                    {'prompt': {'models': {'x': {'mode': 'custom', 'Text': 'private-content'}}}}]:
            self.path.write_text(json.dumps(doc), encoding='utf-8')
            before = self.path.read_bytes()
            for include in (True, False):
                view = wb2api.load_upstream_config(include_model_prompts=include)
                self.assertTrue(view['prompt_invalid'])
                self.assertNotIn('prompt', view)
                self.assertNotIn('private-content', str(view))
            self.assertEqual(api.post(_SETTINGS, json={'prompt': {'models': {}}}).status_code, 400)
            self.assertEqual(before, self.path.read_bytes())
            wb2api.save_upstream_config({'pool': {'single_account': True}})
            self.assertEqual(json.loads(self.path.read_text('utf-8')), {**doc, 'pool': {'single_account': True}})
        self.status.assert_not_called()
        self.audit.assert_not_called()

    def test_ambiguous_config_is_not_flattened_during_rewrite(self):
        for doc in ('{"prompt":{},"prompt":{}}', '{"prompt":{"models":{},"models":{}}}',
                    '{"prompt":{"models":{"a":{},"a":{"mode":"passthrough"}}}}',
                    '{"prompt":{"models":{"a":{"mode":"custom","mode":"passthrough"}}}}'):
            self.path.write_text(doc, encoding='utf-8')
            self.assertTrue(wb2api.load_upstream_config(include_model_prompts=True)['prompt_invalid'])
            with self.assertRaises(ValueError):
                wb2api.save_upstream_config({'pool': {'single_account': True}})
            self.assertEqual(self.path.read_text('utf-8'), doc)

    def test_invalid_request_causes_no_reload_audit_or_write(self):
        api = self.api()
        before = self.path.read_bytes()
        for doc in [{'Prompt': {}}, {'prompt': []}, {'prompt': None}, {'prompt': {'file': 123}},
                    {'prompt': {'Models': {}}}, {'prompt': {'MODE': 'custom'}},
                    {'expected_prompt_revision': 'orphan'}, {'expected_prompt_revision': False, 'prompt': {}}]:
            response = api.post(_SETTINGS, json=doc)
            self.assertEqual(response.status_code, 400)
        self.assertEqual(before, self.path.read_bytes())
        self.status.assert_not_called()
        self.restart.assert_not_called()
        self.audit.assert_not_called()

    def test_joint_save_only_checks_mount_once(self):
        api = self.api()
        body = {'pool': {'single_account': True}, 'prompt': {'models': {}}}
        config.WB2API_CONFIG_MOUNT = 'file'
        result = api.post(_SETTINGS, json=body).json()
        self.assertTrue(result['reload_scheduled'])
        self.status.assert_awaited_once()
        self.docker.assert_called_once()
        self.restart.assert_called_once()
        config.WB2API_CONFIG_MOUNT = 'directory'
        body['pool']['single_account'] = False
        self.assertFalse(api.post(_SETTINGS, json=body).json()['reload_scheduled'])
        body['pool']['max_in_flight'] = 6
        self.assertTrue(api.post(_SETTINGS, json=body).json()['reload_scheduled'])
        self.assertEqual(self.restart.call_count, 2)

    def test_old_upstream_restarts_for_global_but_does_not_claim_model_support(self):
        api = self.api()
        config.WB2API_MODE = 'native'
        self.status.return_value = {'connected': True}
        legacy = api.post(_SETTINGS, json={'prompt': {'mode': 'passthrough'}}).json()
        self.assertTrue(legacy['reload_scheduled'])
        result = api.post(_SETTINGS, json={'prompt': {'models': {}}}).json()
        self.assertFalse(result['reload_scheduled'])
        self.assertIn('升级', result['reload_hint'])
        self.restart.assert_called_once()
        self.docker.assert_not_called()

    def test_read_failure_and_unavailable_status_are_distinct(self):
        api = self.api()
        config.WB2API_MODE = 'native'
        doc = {'prompt': {'models': {}}}
        self.assertNotIn('reload_hint', api.post(_SETTINGS, json=doc).json())
        self.status.return_value['prompt_reload_error'] = True
        self.assertIn('热更新失败', api.post(_SETTINGS, json=doc).json()['reload_hint'])
        self.status.side_effect = asyncio.TimeoutError
        self.assertIn('连接', api.post(_SETTINGS, json=doc).json()['reload_hint'])
        self.restart.assert_not_called()
        self.docker.assert_not_called()

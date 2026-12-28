"""Model prompt round trip through the existing settings route and file lock."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from starlette.requests import Request

from server import config
from server.routers import settings
from server.services import wb2api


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
                      {'bad id': {'mode': 'passthrough'}}, {'x': {'mode': 'passthrough', 'text': 'oops'}}]:
            with self.subTest(value=type(value)), self.assertRaises(ValueError):
                wb2api.save_upstream_config({'prompt': {'models': value}})
            self.assertEqual(self.path.read_bytes(), before)

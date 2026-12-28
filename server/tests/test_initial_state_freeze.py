"""#598 首次冻结只能修改上游已生成的有效快照。"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from server import config
from server.services import wb2api


class InitialStateFreezeTest(unittest.TestCase):
    until = '2099-01-01T00:00:00Z'

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name) / 'WorkBuddy 测试'
        self.state = root / 'data' / 'state.json'
        self.state.parent.mkdir(parents=True)
        self.cfg = root / 'config.json'
        self.cfg.write_text('{}', encoding='utf-8')
        settings = mock.patch.multiple(
            config, UPSTREAM_DIR=root, UPSTREAM_CONFIG=self.cfg, WB2API_MODE='native',
        )
        settings.start()
        self.addCleanup(settings.stop)
        upstream_env = mock.patch.dict(os.environ, {'WB2A_STATE_FILE': ''})
        upstream_env.start()
        self.addCleanup(upstream_env.stop)
        self.control = mock.AsyncMock(return_value=(True, 'ok'))
        status = {'connected': True, 'accounts': [
            {'uid': 'target', 'cooling': True, 'until': self.until},
        ]}
        services = mock.patch.multiple(
            wb2api, _set_upstream_running=self.control,
            _wait_for_upstream=mock.AsyncMock(return_value=status),
        )
        services.start()
        self.addCleanup(services.stop)

    def freeze(self):
        return asyncio.run(wb2api.force_set_account_cooling('target', self.until))

    def test_missing_snapshot_never_stops_or_fabricates_state(self) -> None:
        ok, message, _ = self.freeze()
        self.assertFalse(ok)
        self.assertIn('未找到上游状态文件', message)
        self.assertIn('升级', message)
        self.control.assert_not_awaited()
        self.assertEqual(list(self.state.parent.iterdir()), [])

    def test_disabled_or_invalid_path_never_uses_stale_default_file(self) -> None:
        original = b'{"accounts":{"target":{"credits":42}}}'
        for value in ('', ' ', False, 123):
            with self.subTest(value=value):
                self.state.write_bytes(original)
                self.cfg.write_text(json.dumps({'state_file': value}), encoding='utf-8')
                ok, message, _ = self.freeze()
                self.assertFalse(ok)
                self.assertIn('state_file', message)
                self.control.assert_not_awaited()
                self.assertEqual(self.state.read_bytes(), original)

    def test_only_native_script_inherits_state_file_override(self) -> None:
        original = b'{"accounts":{"target":{"credits":42}}}'
        self.state.write_bytes(original)
        active = self.state.with_name('实际状态.json')
        active.write_bytes(b'{"accounts":{"other":{"credits":9}}}')
        os.environ['WB2A_STATE_FILE'] = './data/' + active.name
        ok, message, _ = self.freeze()
        self.assertTrue(ok, message)
        self.assertEqual(self.state.read_bytes(), original)
        accounts = json.loads(active.read_text(encoding='utf-8'))['accounts']
        self.assertEqual(accounts['other'], {'credits': 9})
        self.assertTrue(accounts['target']['manual_disabled'])
        self.assertNotIn('credits', accounts['target'])
        self.assertNotIn('disabled', accounts['target'])
        for mode in ('docker', 'systemd'):
            with mock.patch.object(config, 'WB2API_MODE', mode):
                self.assertEqual(wb2api.upstream_state_file(), self.state.resolve())

    def test_freeze_does_not_convert_manual_disable_to_temporary_hold(self) -> None:
        original = {
            'manual_disabled': True, 'manual_reason': '长期停用',
            'disabled': True, 'reason': '凭证失效',
        }
        self.state.write_text(json.dumps({'accounts': {'target': original}}), encoding='utf-8')
        wb2api.set_account_cooling_state('target', self.until)
        wb2api.clear_account_cooling_state('target')
        target = json.loads(self.state.read_text(encoding='utf-8'))['accounts']['target']
        self.assertTrue(target['manual_disabled'])
        self.assertEqual(target['manual_reason'], original['manual_reason'])
        self.assertTrue(target['disabled'])
        self.assertEqual(target['reason'], original['reason'])

    def test_unrelated_disable_after_restart_does_not_confirm_freeze(self) -> None:
        self.state.write_text('{"accounts":{"target":{}}}', encoding='utf-8')
        for attrs in (
            {'manual_disabled': True, 'manual_reason': '长期停用'},
            {'cooling': True, 'until': '2098-01-01T00:00:00Z'},
        ):
            with self.subTest(attrs=attrs):
                status = {'connected': True, 'accounts': [{'uid': 'target', **attrs}]}
                ready = mock.AsyncMock(return_value=status)
                with mock.patch.object(wb2api, '_wait_for_upstream', new=ready):
                    ok, message, _ = self.freeze()
                self.assertFalse(ok, message)
                self.assertIn('冷却状态未生效', message)

    def test_checkin_after_restart_can_leave_only_the_manual_marker(self) -> None:
        self.state.write_text('{"accounts":{"target":{}}}', encoding='utf-8')
        marker = wb2api._manual_cooling_reason('2099-01-01T08:00:00+08:00', '手动设置冷却')
        status = {'connected': True, 'accounts': [
            {'uid': 'target', 'manual_disabled': True, 'manual_reason': marker},
        ]}
        ready = mock.AsyncMock(return_value=status)
        with mock.patch.object(wb2api, '_wait_for_upstream', new=ready):
            ok, message, _ = self.freeze()
        self.assertTrue(ok, message)

    def test_malformed_snapshot_is_rejected_without_backup_or_restart(self) -> None:
        for original in ('{', '[]', '{"other":1}', '{"accounts":[]}',
                         '{"accounts":{"target":null}}', '{"accounts":{"other":[]}}'):
            with self.subTest(snapshot=original):
                self.state.write_text(original, encoding='utf-8')
                ok, message, _ = self.freeze()
                self.assertFalse(ok, message)
                self.control.assert_not_awaited()
                with self.assertRaises(ValueError):
                    wb2api.set_account_cooling_state('target', self.until)
                with self.assertRaises(ValueError):
                    wb2api.clear_account_cooling_state('target')
                self.assertEqual(self.state.read_text(encoding='utf-8'), original)
                self.assertEqual(list(self.state.parent.iterdir()), [self.state])

    def test_reads_final_snapshot_again_after_upstream_stops(self) -> None:
        self.state.write_text('{"accounts":{}}', encoding='utf-8')
        latest = {'accounts': {
            'target': {'credits': 74},
            'other': {'manual_disabled': True, 'manual_reason': '保持停用'},
        }, 'version': 1}

        def control(running):
            if not running:
                self.state.write_text(json.dumps(latest), encoding='utf-8')
            return True, 'ok'

        self.control.side_effect = control
        ok, message, detail = self.freeze()
        self.assertTrue(ok, message)
        self.assertEqual(self.control.await_args_list, [mock.call(False), mock.call(True)])
        result = json.loads(self.state.read_text(encoding='utf-8'))
        self.assertEqual(result['version'], 1)
        self.assertEqual(result['accounts']['other'], latest['accounts']['other'])
        self.assertEqual(result['accounts']['target']['credits'], 74)
        self.assertTrue(result['accounts']['target']['manual_disabled'])
        self.assertEqual(json.loads(Path(detail['backup']).read_text(encoding='utf-8')), latest)

    def test_snapshot_disappears_during_stop_and_restart_fails(self) -> None:
        self.state.write_text('{"accounts":{}}', encoding='utf-8')

        def control(running):
            if running:
                return False, '启动脚本失败'
            self.state.unlink()
            return True, 'ok'

        self.control.side_effect = control
        ok, message, _ = self.freeze()
        self.assertFalse(ok)
        self.assertIn('未找到上游状态文件', message)
        self.assertIn('启动脚本失败', message)
        self.assertEqual(self.control.await_args_list, [mock.call(False), mock.call(True)])
        self.assertFalse(self.state.exists())

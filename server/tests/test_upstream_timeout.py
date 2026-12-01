"""上游首帧等待上限（issue #505）的回归测试。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server import config
from server.services import upstreamtimeout as ut
from server.services import wb2api


class UpstreamTimeoutTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'config.json'
        self.path.write_text('{}', encoding='utf-8')
        self.addCleanup(ut.reset_cache)
        self.env = mock.patch.object(config, 'UPSTREAM_TIMEOUT', 120)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.cfg = mock.patch.object(config, 'UPSTREAM_CONFIG', self.path)
        self.cfg.start()
        self.addCleanup(self.cfg.stop)
        ut.reset_cache()

    def _write(self, cfg: dict) -> None:
        self.path.write_text(json.dumps(cfg), encoding='utf-8')
        ut.reset_cache()

    def test_defaults_to_env_when_key_missing(self) -> None:
        self.assertEqual(ut.header_timeout_seconds(), 120)
        # 没显式配置时保持旧行为：read timeout 就是 WB_UPSTREAM_TIMEOUT。
        self.assertEqual(ut.read_timeout_seconds(), 120)

    def test_explicit_value_raises_read_timeout_with_margin(self) -> None:
        self._write({'upstream': {'header_timeout_seconds': 300}})
        self.assertEqual(ut.header_timeout_seconds(), 300)
        self.assertEqual(ut.read_timeout_seconds(), 330)

    def test_env_is_a_floor_not_overwritten(self) -> None:
        config.UPSTREAM_TIMEOUT = 400
        self._write({'upstream': {'header_timeout_seconds': 300}})
        self.assertEqual(ut.read_timeout_seconds(), 400)

    def test_invalid_values_fall_back(self) -> None:
        for bad in (0, -1, '300', 300.5, True, None, 3601):
            with self.subTest(bad=bad):
                self._write({'upstream': {'header_timeout_seconds': bad}})
                self.assertEqual(ut.header_timeout_seconds(), 120)
                self.assertEqual(ut.read_timeout_seconds(), 120)

    def test_missing_or_broken_config_falls_back(self) -> None:
        self.path.unlink()
        ut.reset_cache()
        self.assertEqual(ut.read_timeout_seconds(), 120)
        self.path.write_text('{not json', encoding='utf-8')
        ut.reset_cache()
        self.assertEqual(ut.read_timeout_seconds(), 120)

    def test_cache_refreshes_when_file_changes(self) -> None:
        self._write({'upstream': {'header_timeout_seconds': 300}})
        self.assertEqual(ut.header_timeout_seconds(), 300)
        # size 变化保证缓存键一定变（部分文件系统 mtime 精度较粗）。
        self._write({'upstream': {'header_timeout_seconds': 240, 'x': 1}})
        self.assertEqual(ut.header_timeout_seconds(), 240)

    def test_panel_save_round_trip_and_range(self) -> None:
        wb2api.save_upstream_config({'upstream': {'header_timeout_seconds': 300}})
        self.assertEqual(
            json.loads(self.path.read_text(encoding='utf-8'))['upstream']['header_timeout_seconds'],
            300,
        )
        for bad in (29, 601, 0, -1, True, '300', 300.5):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    wb2api.save_upstream_config({'upstream': {'header_timeout_seconds': bad}})


if __name__ == '__main__':
    unittest.main()

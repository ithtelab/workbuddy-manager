"""#594 回归：在 PR 的 Linux runner 上验证 Docker 文件和目录挂载的实际可见性。"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import Request

from server import config
from server.routers import proxies
from server.services import reload

# 复用 web-tests.yml 的 PostgreSQL 服务镜像，只运行 Alpine 的 sleep，禁止拉取新镜像。
_IMAGE = 'postgres:16-alpine@sha256:e7642ac3e515e24afb33f63eb6a21f3326e4c0ae6110129f5ef206ee48502c93'


def _docker(*args: str) -> str:
    return subprocess.run(['docker', *args], check=True, stdout=subprocess.PIPE,
                          text=True, timeout=20).stdout.strip()


@unittest.skipUnless(sys.platform == 'linux' and os.getenv('GITHUB_ACTIONS') == 'true'
                     and os.getenv('GITHUB_EVENT_NAME') == 'pull_request'
                     and os.getenv('WB_TEST_DOCKER_MOUNTS') == '1',
                     '仅在 GitHub PR 的 Linux Docker 环境中测试挂载')
class ProxyMountDockerTest(unittest.TestCase):
    def test_file_requires_one_restart(self) -> None:
        self._check_mount(single_file=True)

    def test_directory_sees_new_file_without_restart(self) -> None:
        self._check_mount(single_file=False)

    def _check_mount(self, *, single_file: bool) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        conf = root / 'conf'
        conf.mkdir()
        conf.chmod(0o755)
        cfg = conf / 'config.json'
        cfg.write_text('{}', encoding='utf-8')
        cfg.chmod(0o644)
        empty = root / 'empty'
        empty.mkdir()  # 遮住镜像声明的数据库卷，不生成可写匿名卷。
        source, target = (cfg, '/app/config.json') if single_file else (conf, '/conf')
        cid = _docker(
            'create', '--pull=never', '--read-only', '--network=none', '--user=10001:10001',
            '--cap-drop=ALL', '--security-opt=no-new-privileges', '--stop-timeout=1',
            '--mount', f'type=bind,src={source},dst={target},readonly',
            '--mount', f'type=bind,src={empty},dst=/var/lib/postgresql/data,readonly',
            '--entrypoint=/bin/sleep', _IMAGE, '180',
        )
        # 创建、检查、重启、清理全程只使用本次创建返回的完整 ID。
        self.assertRegex(cid, '^[a-f0-9]{64}$')
        self.addCleanup(_docker, 'rm', '--force', cid)
        self.assertEqual(_docker('inspect', '--format={{.Id}}', cid), cid)
        _docker('start', cid)
        path = '/app/config.json' if single_file else '/conf/config.json'

        def visible() -> dict:
            return json.loads(_docker('exec', cid, 'cat', path))

        async def change_routes() -> None:
            # 固定合并窗口，避免用 sleep 猜测 CI 上两次写入和首次重启之间的时序。
            request = Request({'type': 'http', 'client': ('127.0.0.1', 12345), 'headers': []})
            async with reload._lock:
                for name in ('a', 'b'):
                    result = await proxies.create_proxy_route(
                        request, {'name': name, 'url': f'http://{name}.invalid:8080'},
                        {'role': 'admin', 'username': 'test'})
                    self.assertIs(result['reload_scheduled'], single_file)
                    self.assertNotIn('reload_hint', result)
                saved = json.loads(cfg.read_text(encoding='utf-8'))
                self.assertEqual(set(saved['proxies']), {'a', 'b'})
                self.assertEqual(visible(), {} if single_file else saved)
            if single_file:
                self.assertIsNotNone(reload._worker)
                await asyncio.wait_for(reload._worker, timeout=25)
                self.assertTrue(reload.state()['last_ok'], reload.state()['last_message'])
            else:
                self.assertIsNone(reload._worker)
            self.assertEqual(reload.state()['restart_count'], int(single_file))
            self.assertEqual(visible(), saved)

        with patch.multiple(config, UPSTREAM_CONFIG=cfg, WB2API_MODE='docker',
                            WB2API_CONFIG_MOUNT='auto', WB2API_CONTAINER=cid), \
                patch.multiple(reload, _lock=asyncio.Lock(), _worker=None, _pending=False,
                               _state=dict(reload._state, restart_count=0)), \
                patch.object(proxies.security, 'audit'):
            asyncio.run(change_routes())

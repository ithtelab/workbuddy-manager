"""#623 上游安装和更新必须使用相同的宿主端口，不能改掉容器 listen。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


DEPLOY = Path(__file__).resolve().parents[2] / 'deploy'
TEMPLATE = 'services:\n  wb2api:\n    ports:\n      - "7863:7863"\n'
BASH = shutil.which('bash')


def updater(port: str):
    with patch.dict(os.environ, WB_UPSTREAM_PORT=port):
        return runpy.run_path(str(DEPLOY / 'update.py'))


class TestUpgradePorts(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, WB_UPSTREAM_BIND='127.0.0.1')
        env.start()
        self.addCleanup(env.stop)

    def test_package_and_existing_local_mapping_converge_once(self):
        worker = updater('7980')
        publish = '127.0.0.1:7980:7863'
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / 'packaged'
            dst = Path(td) / 'installed'
            src.write_bytes(TEMPLATE.encode())
            sync = worker['_upstream_compose']
            for current in (None, TEMPLATE, TEMPLATE.replace('7863:7863', '127.0.0.1:7863:7863'),
                            TEMPLATE.replace('7863:7863', '7980:7863')):
                with self.subTest(current=current):
                    if current:
                        dst.write_bytes(current.encode())
                    payload, mode_from = sync(src, dst, Mock())
                    self.assertEqual(payload.decode(), TEMPLATE.replace('7863:7863', publish))
                    self.assertEqual(mode_from, src)
                    dst.write_bytes(payload)
                    self.assertEqual(sync(src, dst, Mock()), (payload, src))

    def test_other_services_networks_and_nonstandard_ports_stay_intact(self):
        convert = updater('7980')['_port_converged']
        custom = (
            '    command: |\n      ports: ["7863:7863"]\n    labels:\n      - "7863:7863"\n'
            '    networks:\n      - 1panel-network\n'
            '  web:\n    ports: ["7863:7863"]\n'
            'networks:\n  1panel-network:\n    external: true\n'
        )
        self.assertEqual(convert(TEMPLATE + custom),
                         TEMPLATE.replace('7863:7863', '127.0.0.1:7980:7863') + custom)
        for line in ('127.0.0.1:8020:7863', '192.168.1.1:7863:7863', '7980:8020',
                     '7863:7863/udp', '${PORT}:7863'):
            sample = TEMPLATE.replace('7863:7863', line)
            self.assertEqual(convert(sample), sample)
        host = TEMPLATE + '    network_mode: "host"\n'
        self.assertEqual(convert(host), host)
        inline = "services:\r\n  workbuddy2api:\r\n    ports: ['0.0.0.0:7863:7863/tcp'] # keep\r\n"
        self.assertEqual(convert(inline), inline.replace('0.0.0.0:7863:', '127.0.0.1:7980:'))

    def test_invalid_port_is_rejected(self):
        for value in ('0', '65536', '-1', '7863:80', ' 7863', '7#900'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                updater(value)


@unittest.skipUnless(BASH, '需要 Bash 运行安装脚本')
class TestInstallPorts(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 'deploy').mkdir()
        for name in ('update.py', 'workbuddy-web.service'):
            shutil.copyfile(DEPLOY / name, self.root / 'deploy' / name)
        self.compose = self.root / 'docker-compose.yml'
        self.compose.write_bytes(TEMPLATE.encode())
        self.cfg = self.root / 'config.json'
        (self.root / 'config.example.json').write_bytes(b'{"listen":":7863"}')
        # 执行真实的参数校验、上游安装分支和单元生成。跳过预检、chown、构建和系统写入。
        script = (DEPLOY / 'install.sh').read_text(encoding='utf-8')
        params = script[script.index('APP_DIR="'):script.index('SRC_DIR="$(cd ')]
        install = script[script.index('if [ "$SKIP_UPSTREAM"'):script.index('  # 容器内以 uid')]
        unit = script[script.index('sed -e "s#/opt/workbuddy-manager#'):
                      script.index(' > /etc/systemd/system/workbuddy-web.service')]
        self.sh = ('set -euo pipefail\n' + params + '\n'
                   'SRC_DIR=.\nHAVE_DOCKER=1\nCOMPOSE=true\n' + install + 'fi\n' +
                   unit + ' > generated.service\n')

    def run_install(self, port=None):
        env = {key: value for key, value in os.environ.items()
               if key.upper() in ('SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'COMSPEC', 'PATH')}
        env.update(APP_DIR='.', UPSTREAM_DIR='.', UPSTREAM_SRC='.', PY=Path(sys.executable).as_posix())
        if port is not None:
            env['UPSTREAM_PORT'] = str(port)
        return subprocess.run([BASH, '--noprofile', '--norc', '-c', self.sh], cwd=self.root,
                              env=env, capture_output=True, encoding='utf-8', timeout=20)

    def test_default_and_custom_systemd_install(self):
        for port in (None, 7980):
            with self.subTest(port=port):
                self.cfg.unlink(missing_ok=True)
                self.compose.write_bytes(TEMPLATE.encode())
                result = self.run_install(port)
                self.assertEqual(result.returncode, 0, result.stderr)
                published = port or 7863
                self.assertIn(f'"127.0.0.1:{published}:7863"', self.compose.read_text('utf-8'))
                self.assertEqual(json.loads(self.cfg.read_bytes())['listen'], ':7863')
                unit = (self.root / 'generated.service').read_text('utf-8').splitlines()
                self.assertIn(f'Environment=WB2API_BASE=http://127.0.0.1:{published}', unit)
                self.assertIn(f'Environment=WB_UPSTREAM_PORT={published}', unit)

    def test_existing_installation_is_preserved(self):
        raw = b'{"listen":":8123"}'
        self.cfg.write_bytes(raw)
        custom = TEMPLATE.replace('7863:7863', '127.0.0.1:7980:8123')
        self.compose.write_bytes(custom.encode())
        result = self.run_install(7980)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.cfg.read_bytes(), raw)
        self.assertEqual(self.compose.read_bytes(), custom.encode())

    def test_host_network_is_preserved(self):
        custom = b'services:\n  wb2api:\n    network_mode: host\n'
        self.compose.write_bytes(custom)
        result = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.compose.read_bytes(), custom)

    def test_reject_invalid_port_before_installation(self):
        for port in ('0', '65536', '7863:7863', '1#x'):
            with self.subTest(port=port):
                self.assertNotEqual(self.run_install(port).returncode, 0)
                self.assertEqual(self.compose.read_bytes(), TEMPLATE.encode())
                self.assertFalse(self.cfg.exists())

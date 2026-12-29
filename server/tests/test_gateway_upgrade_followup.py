"""#623 旧 systemd 部署的升级、重试与网关启动确认。只使用临时目录和回环服务。"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import httpx

from server import upstreamsvc
from server.routers import gateway
from server.services import updater


DEPLOY = Path(__file__).resolve().parents[2] / 'deploy'
TEMPLATE = b'services:\n  wb2api:\n    ports:\n      - "7863:7863"\n'
BASE = 'http://127.0.0.1:7980'


def worker(**env):
    spec = importlib.util.spec_from_file_location('upgrade_623', DEPLOY / 'update.py')
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(os.environ, env, clear=True):
        spec.loader.exec_module(mod)
    return mod


class LegacySystemdPort(unittest.TestCase):
    def test_old_unit_and_1panel_compose(self):
        # 旧安装器生成的 unit 没有 WB_UPSTREAM_PORT，且未修改模板的 7863:7863。
        env = {'WB2API_BASE': BASE, 'INVOCATION_ID': 'a' * 32}
        mod = worker(**env)
        custom = '    networks:\n      - 1panel-network\n'
        text = TEMPLATE.decode() + custom
        with patch.dict(os.environ, env, clear=True):
            fixed = mod._port_converged(text)
            self.assertEqual(fixed, text.replace('7863:7863', '127.0.0.1:7980:7863'))
            self.assertEqual(mod.upstream_health_url(), BASE + '/healthz')
            self.assertEqual(mod._port_converged(fixed), fixed)
            private = text.replace('7863:7863', '127.0.0.1:8130:7863')
            self.assertEqual(mod._port_converged(private), private)

    def test_no_port_inference_for_proxy_container_or_custom_endpoints(self):
        for base in ('http://workbuddy2api:7980', 'https://127.0.0.1:7980',
                     BASE + '/gateway', BASE + '?key=value', 'http://127.0.0.1:99999'):
            with self.subTest(base=base):
                self.assertEqual(worker(WB_RUN_MODE='systemd', WB2API_BASE=base).UPSTREAM_PORT, 7863)
        self.assertEqual(worker(WB2API_BASE=BASE).UPSTREAM_PORT, 7863)
        self.assertEqual(worker(WB2API_BASE=BASE, INVOCATION_ID='a' * 32,
                                WB_RUN_MODE='container').UPSTREAM_PORT, 7863)
        env = dict(WB_RUN_MODE='systemd', WB2API_BASE=BASE)
        self.assertEqual(worker(**env, WB_UPSTREAM_PORT='8123').UPSTREAM_PORT, 8123)
        self.assertEqual(worker(**env, WB_UPSTREAM_BIND='192.168.1.2').UPSTREAM_PORT, 7863)
        self.assertEqual(worker(**env, WB_UPSTREAM_HEALTH_URL=BASE + '/hz').UPSTREAM_PORT, 7863)


class PanelGatewayHealth(unittest.IsolatedAsyncioTestCase):
    async def test_public_health_and_admin_probe_reject_unconfirmed_gateway(self):
        live = b'{"service":"workbuddy2api","healthy":1,"total":2}'
        empty = b'{"service":"workbuddy2api","healthy":0,"total":0}'
        for status, identity, body, ok in (
            (200, 'workbuddy2api', live, True),
            (200, '', b'{"healthy":1,"total":2}', True),
            (503, '', empty, False),
            (503, 'workbuddy2api', live, False),
            (503, '', b'<html>private-text</html>', False),
            (200, '', b'<html>private-text</html>', False),
            (200, '', b'{"service":"workbuddy-manager","ok":true}', False),
            (200, 'other', live, False),
            (200, '', live.replace(b'workbuddy2api', b'other'), False),
            (200, '', b'{"healthy":2,"total":1}', False),
            (200, '', b'{"healthy":true,"total":1}', False),
            (200, '', b'{"healthy":0,"healthy":1,"total":2}', False),
            (200, '', live + b' ' * 4096, False),
            (302, '', live, False),
        ):
            calls = []

            def reply(req):
                calls.append((req.url.path, req.headers.get('authorization')))
                headers = {'Location': '/login'}
                if identity:
                    headers['X-Service'] = identity
                return httpx.Response(status, headers=headers, content=body)

            def mock_client(*_args, **_kwargs):
                return httpx.AsyncClient(transport=httpx.MockTransport(reply))

            with (self.subTest(status=status, identity=identity, body=body[:70]),
                  patch.object(upstreamsvc.config, 'WB2API_BASE', BASE),
                  patch.object(upstreamsvc.config, 'http_client', mock_client)):
                public = await gateway.gateway_health()
                success, message = await upstreamsvc.probe({'base_url': BASE, 'api_key': 'test-only'})
                self.assertEqual(calls, [('/healthz', None), ('/healthz', None)])
                self.assertEqual(public, {'service': 'workbuddy-manager', 'upstream_ok': ok})
                self.assertIs(success, ok)
                self.assertNotIn('private-text', message)
                if status == 503 and body in (empty, live):
                    self.assertIn('503', message)
                    self.assertIn('暂时', message)


class GatewayUpgrade(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.app, self.gateway, self.pkg = root / 'manager', root / 'gateway', root / 'package'
        for app, gateway, ver in ((self.app, self.gateway, b'0'),
                                  (self.pkg, self.pkg / 'upstream', b'1')):
            (app / 'server').mkdir(parents=True)
            (app / 'web/out').mkdir(parents=True)
            (app / 'server/main.py').write_bytes(b'version = 1' + ver)
            (app / 'web/out/index.html').write_bytes(b'web' + ver)
            (app / '.version').write_bytes(b'v2.19.' + ver)
            gateway.mkdir()
            (gateway / 'docker-compose.yml').write_bytes(TEMPLATE)
            (gateway / '.upstream-id').write_bytes(ver * 64)
        (self.gateway / 'config.json').write_bytes(b'{"listen":":7863"}')
        env = dict(WB_RUN_MODE='systemd', WB2API_BASE=BASE, WB_INSTALL_DIR=str(self.app),
                   WB_UPSTREAM_DIR=str(self.gateway), WB2API_MODE='docker')
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.mod = m = worker(**env)
        m.os = Mock(wraps=os)
        m.os.environ = os.environ
        m.os.name = 'posix'
        info = {'tag': 'v2.19.1', 'pkg_name': 'fake.tar.gz', 'pkg_url': 'unused'}
        m._fetch_release_info = Mock(return_value=info)
        m._release_root = Mock(return_value=(self.pkg, info))
        m.rebuild_upstream = Mock(return_value=False)
        m.run = Mock(side_effect=AssertionError('不应运行外部命令'))
        m.restart_service = Mock(return_value=True)
        self.enterContext(patch.object(updater, 'STATUS_FILE', m.STATUS_FILE))
        self.enterContext(patch.object(updater, 'LOCK_FILE', root / 'lock'))
        self.enterContext(patch.object(updater, 'LOG_FILE', root / 'worker.log'))
        self.enterContext(patch.object(updater.config, 'UPSTREAM_DIR', self.gateway))
        self.enterContext(patch.object(updater.config, 'WB2API_MODE', 'docker'))
        self.enterContext(patch.object(updater, '_app_version', return_value='2.19.1'))
        self.enterContext(patch.object(updater, 'current_version', return_value='v2.19.1'))
        self.enterContext(patch.object(updater, '_running_upstream_id', return_value='0' * 64))
        self.enterContext(patch.object(updater, 'can_control_docker', return_value=True))
        self.enterContext(patch.object(updater, '_LOADED_AT', 10_000_000_000))

    def run_target(self, target):
        with patch.object(sys, 'argv', ['update.py', '--target', target]):
            return self.mod.main()

    def test_skipped_rebuild_stays_incomplete_after_restart_and_retries_same_version(self):
        self.assertEqual(self.run_target('both'), 1)
        self.mod.rebuild_upstream.assert_called_once()
        self.assertEqual((self.app / '.version').read_bytes(), b'v2.19.1')
        self.assertEqual((self.app / 'web/out/index.html').read_bytes(), b'web1')
        self.assertEqual((self.gateway / '.upstream-id').read_bytes(), b'0' * 64)
        self.assertEqual((self.gateway / 'config.json').read_bytes(), b'{"listen":":7863"}')
        status = updater.read_status()
        self.assertFalse(status['ok'])
        self.assertTrue(status['upstream_pending'])
        self.assertFalse(status['restart_required'])
        self.assertIn('全部更新', status['step'])
        self.mod.rebuild_upstream.return_value = True
        self.assertEqual(self.run_target('both'), 0)
        self.assertEqual(self.mod.rebuild_upstream.call_count, 2)
        self.mod.restart_service.assert_called_once()
        self.assertEqual((self.gateway / '.upstream-id').read_bytes().strip(), b'1' * 64)
        self.assertTrue(updater.read_status()['ok'])

    def test_marker_write_failure_is_not_success(self):
        self.mod.rebuild_upstream.return_value = True
        self.mod._write_upstream_marker = Mock(return_value=False)
        self.assertEqual(self.run_target('upstream'), 1)
        self.assertTrue(updater.read_status()['upstream_pending'])
        self.mod.restart_service.assert_not_called()

    def test_same_gateway_id_still_retries_unapplied_port_change(self):
        (self.gateway / '.upstream-id').write_bytes(b'1' * 64)
        self.assertEqual(self.run_target('both'), 1)
        self.mod.rebuild_upstream.assert_called_once()
        self.mod.rebuild_upstream.return_value = True
        self.assertEqual(self.run_target('both'), 0)
        self.assertEqual(self.mod.rebuild_upstream.call_count, 2)
        self.assertEqual(self.run_target('both'), 0)
        self.assertEqual(self.mod.rebuild_upstream.call_count, 2)

    def test_cannot_record_retry_preserves_first_change(self):
        (self.gateway / '.upstream-id').write_bytes(b'1' * 64)
        with patch.object(Path, 'touch', side_effect=OSError('read-only')):
            self.assertEqual(self.run_target('both'), 1)
        self.assertEqual((self.gateway / 'docker-compose.yml').read_bytes(), TEMPLATE)
        self.mod.rebuild_upstream.assert_not_called()
        self.mod.rebuild_upstream.return_value = True
        self.assertEqual(self.run_target('both'), 0)
        self.mod.rebuild_upstream.assert_called_once()

    def test_rebuild_timeout_and_log_cleanup_keep_pending_until_retry(self):
        (self.gateway / '.upstream-id').write_bytes(b'1' * 64)
        self.mod.rebuild_upstream.side_effect = RuntimeError('启动超时')
        self.assertEqual(self.run_target('both'), 1)
        status = updater.read_status()
        self.assertTrue(status['upstream_pending'])
        self.assertFalse(status['ok'])
        self.assertTrue(any('启动超时' in row['text'] for row in status['logs']))
        self.assertTrue(updater.clear_status()[0])
        status = updater.read_status()
        self.assertTrue(status['upstream_pending'])
        self.assertFalse(status['ok'])
        self.assertIn('全部更新', status['step'])
        self.mod.rebuild_upstream.side_effect = None
        self.mod.rebuild_upstream.return_value = True
        self.assertEqual(self.run_target('both'), 0)
        self.assertFalse(updater.read_status().get('upstream_pending'))

    def test_persistent_marker_requires_regular_file_and_idle_docker(self):
        marker = self.gateway / '.wb-rebuild-required'
        marker.mkdir()
        self.assertFalse(updater.read_status().get('upstream_pending'))
        marker.rmdir()
        with patch.object(Path, 'lstat', return_value=Mock(st_mode=stat.S_IFLNK)):
            self.assertFalse(updater.read_status().get('upstream_pending'))
        marker.touch()
        with patch.object(updater.config, 'WB2API_MODE', 'systemd'):
            self.assertFalse(updater.read_status().get('upstream_pending'))
        with patch.object(updater, '_lock_active', return_value=True):
            self.assertFalse(updater.read_status().get('upstream_pending'))
        self.mod.DATA_DIR.mkdir(exist_ok=True)
        for state in (dict(ok=True, restart_required=True, step='等待重启'),
                      dict(ok=False, step='具体错误')):
            self.mod.STATUS_FILE.write_text(json.dumps(state), encoding='utf-8')
            status = updater.read_status()
            self.assertTrue(status['upstream_pending'])
            self.assertFalse(status['ok'])
            self.assertEqual(status['step'], state['step'])

    def test_rollback_rebuilds_requested_package_and_clears_retry(self):
        (self.gateway / '.upstream-id').write_bytes(b'1' * 64)
        self.assertEqual(self.run_target('upstream'), 1)
        (self.pkg / 'upstream/.upstream-id').write_bytes(b'0' * 64)
        self.mod.rebuild_upstream.return_value = True
        self.assertEqual(self.run_target('upstream'), 0)
        self.assertEqual((self.gateway / '.upstream-id').read_bytes().strip(), b'0' * 64)
        self.assertEqual(self.run_target('upstream'), 0)
        self.assertEqual(self.mod.rebuild_upstream.call_count, 2)

    def test_explicit_manager_only_still_works(self):
        with patch.dict(os.environ, WB_SYNC_UPSTREAM='0'):
            self.assertEqual(self.run_target('manager'), 0)
        self.mod.rebuild_upstream.assert_not_called()
        self.assertTrue(updater.read_status()['ok'])
        self.assertEqual((self.gateway / 'docker-compose.yml').read_bytes(), TEMPLATE)

    def test_manager_implicit_sync_failure_survives_restart_without_port_change(self):
        # 默认会一并同步不同版本的网关，端口一致时也必须记住重建结果。
        compose = TEMPLATE.replace(b'"7863:7863"', b'"127.0.0.1:7980:7863"')
        (self.gateway / 'docker-compose.yml').write_bytes(compose)
        self.assertEqual(self.run_target('manager'), 1)
        self.mod.rebuild_upstream.assert_called_once()
        self.mod.restart_service.assert_called_once()
        self.assertEqual((self.app / '.version').read_bytes(), b'v2.19.1')
        self.assertEqual((self.gateway / '.upstream-id').read_bytes(), b'0' * 64)
        raw = json.loads(self.mod.STATUS_FILE.read_text(encoding='utf-8'))
        self.assertFalse((self.gateway / '.wb-rebuild-required').exists())
        self.assertEqual((self.gateway / 'docker-compose.yml').read_bytes(), compose)
        self.assertFalse(raw['ok'])
        self.assertTrue(raw['upstream_pending'])
        self.assertFalse(raw['running'])
        status = updater.read_status()
        self.assertFalse(status['ok'])
        self.assertTrue(status['upstream_pending'])
        self.assertIn('全部更新', status['step'])
        self.mod.rebuild_upstream.return_value = True
        self.assertEqual(self.run_target('both'), 0)
        self.assertTrue(updater.read_status()['ok'])
        self.mod.restart_service.assert_called_once()

    def test_manager_implicit_sync_success_is_not_pending(self):
        self.mod.rebuild_upstream.return_value = True
        self.assertEqual(self.run_target('manager'), 0)
        self.mod.rebuild_upstream.assert_called_once()
        self.assertEqual((self.gateway / '.upstream-id').read_bytes().strip(), b'1' * 64)
        self.assertFalse(updater.read_status().get('upstream_pending'))
        self.assertTrue(updater.read_status()['ok'])

    def test_first_upgrade_with_old_worker_uses_last_confirmed_outcome(self):
        failed = {'level': 'warn', 'text': '上游容器未重建，上游标识保持旧值（面板会继续提示…）'}
        done = {'level': 'info', 'text': '上游标识已同步：12345678'}
        start = {'level': 'warn', 'text': '本次发布包含上游更新（abcdef123456），先同步上游并重建容器…'}
        for rows, target, ok in (([failed], 'both', False), ([failed, done], 'both', True),
                                 ([start, failed], 'manager', False), ([start, failed, done], 'manager', True),
                                 ([failed, start], 'manager', True),
                                 ([failed], 'manager', True), ([done, failed], 'upstream', False)):
            with self.subTest(rows=rows, target=target):
                state = dict(target=target, running=False, ok=True, target_version='2.19.1',
                             restart_requested_at=1, restart_required=True, logs=rows)
                self.mod.DATA_DIR.mkdir(exist_ok=True)
                self.mod.STATUS_FILE.write_text(json.dumps(state), encoding='utf-8')
                status = updater.read_status()
                self.assertIs(status['ok'], ok)
                self.assertIs(bool(status.get('upstream_pending')), not ok)


@unittest.skipUnless(shutil.which('bash'), '安装脚本需要 Bash')
class Installer(unittest.TestCase):
    def run_bash(self, root, script, **settings):
        env = {k: v for k, v in os.environ.items()
               if k.upper() in ('SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'COMSPEC', 'PATH')}
        env.update(PY=Path(sys.executable).as_posix(), **settings)
        helpers = ('set -euo pipefail\ninfo() { echo "$*"; }\nok() { echo "$*"; }\n'
                   'warn() { echo "$*"; }\ndie() { echo "$*" >&2; exit 1; }\n'
                   'systemctl() { echo "$*" >> system.calls; }\n'
                   'fake_compose() { echo "$*" >> compose.calls; }\n')
        return subprocess.run([shutil.which('bash'), '--noprofile', '--norc', '-c', helpers + script],
                              cwd=root, env=env, capture_output=True, encoding='utf-8', timeout=15)

    def test_full_reinstall_reuses_only_verified_ports_from_same_systemd_unit(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for folder in ('deploy', 'web/out', 'gateway', 'home/.local/share/CodeBuddyExtension/Data/Public/auth'):
            (root / folder).mkdir(parents=True)
        (root / 'web/out/index.html').write_bytes(b'panel')
        (root / 'gateway/config.json').write_bytes(b'{}')
        compose = root / 'gateway/docker-compose.yml'
        mapping = TEMPLATE.replace(b'7863:7863', b'127.0.0.1:7980:7863')
        compose.write_bytes(mapping)
        shutil.copyfile(DEPLOY / 'workbuddy-web.service', root / 'deploy/workbuddy-web.service')
        # 保留完整脚本及参数解析，重定向系统文件到测试目录。用户、权限、服务、
        # 网络和安装依赖的命令均使用替身。使用空的桌面目录模拟启用切换。
        script = (DEPLOY / 'install.sh').read_text('utf-8')
        script = script.replace('/etc/systemd/system/workbuddy-web.service', './sandbox.service')
        script = script.replace('/etc/polkit-1/rules.d', './no-polkit')
        (root / 'deploy/isolated.sh').write_bytes(script.encode())
        unit = root / 'sandbox.service'
        helpers = """
export APP_DIR="$PWD" UPSTREAM_DIR="$PWD/gateway" ADMIN_PWD_WAIT=0 WBM_NO_DOCKER_GROUP=1
export REAL_PY="$PY" PY=fake_python
fake_python() { if [[ "$1" != -m ]]; then "$REAL_PY" "$@"; fi; }
id() { case "$1" in -u) echo 0;; -un) echo sandbox;; esac; }
getent() { echo "sandbox:x:1:1::$PWD/home:/bin/false"; }
uname() { echo Linux; }
chown() { :; }
setfacl() { :; }
usermod() { return 77; }
useradd() { return 78; }
docker() { echo "$*" >> "$APP_DIR/docker.calls"; echo "Docker version sandbox, fake"; }
curl() { :; }
journalctl() { return 1; }
ss() { return 1; }
sleep() { :; }
source ./deploy/isolated.sh"""

        def install(gateway_port, manager_port, option='', **params):
            result = self.run_bash(root, helpers + ' ' + option, **params)
            self.assertEqual(result.returncode, 0, result.stderr)
            lines = unit.read_text('utf-8').splitlines()
            self.assertIn(f'Environment=WB_MANAGER_PORT={manager_port}', lines)
            self.assertIn(f'Environment=WB2API_BASE=http://127.0.0.1:{gateway_port}', lines)
            self.assertIn(f'Environment=WB_UPSTREAM_PORT={gateway_port}', lines)
            self.assertTrue(any(s.startswith('ExecStart=') and s.endswith(f' --port {manager_port}')
                                for s in lines))
            self.assertEqual(compose.read_bytes(), mapping)
            return result.stdout

        install(7980, 7981, UPSTREAM_PORT='7980', MANAGER_PORT='7981')
        original = unit.read_text('utf-8')
        install(7980, 7981)
        # v2.19.0 的安装器仅写 WB2API_BASE，使用 venv 时命令前缀也不同。
        app = next(s.split('=', 1)[1] for s in original.splitlines() if s.startswith('WorkingDirectory='))
        legacy = original.replace('Environment=WB_UPSTREAM_PORT=7980\n', '')
        unit.write_bytes(legacy.replace('/usr/bin/python3', f'{app}/venv/bin/python').encode())
        install(7980, 7981, '--enable-desktop-switch')
        self.assertIn('WB_DESKTOP_AUTH_DIR=', (root / '.env').read_text('utf-8'))
        install(7980, 8081, MANAGER_PORT='8081')
        warned = install(8080, 8081, UPSTREAM_PORT='8080')
        self.assertIn('不会重建已有上游', warned)
        self.assertIn('UPSTREAM_PORT=7980', warned)
        for key, old, new, expected in (
            ('other site', 'WorkingDirectory=', 'WorkingDirectory=/elsewhere', (7863, 7864)),
            ('custom exec', 'ExecStart=', 'ExecStart=/custom ', (7863, 7864)),
            ('bad port', 'WB_MANAGER_PORT=7981', 'WB_MANAGER_PORT=99999', (7863, 7864)),
            ('proxy', 'http://127.0.0.1:7980', 'https://proxy.invalid:7980', (7863, 7981)),
            ('inconsistent', 'WB_UPSTREAM_PORT=7980', 'WB_UPSTREAM_PORT=7982', (7863, 7981)),
        ):
            with self.subTest(key=key):
                unit.write_bytes(original.replace(old, new).encode())
                install(*expected)
        self.assertNotIn('--build', (root / 'docker.calls').read_text())

    def test_reinstall_replaces_panel_assets_and_restarts_only_manager(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, ver in (('package', b'new'), ('existing', b'old')):
            app = root / name
            for folder in ('server', 'deploy', 'web/out', 'data'):
                (app / folder).mkdir(parents=True)
            shutil.copyfile(DEPLOY / 'update.py', app / 'deploy/update.py')
            for path in ('server/main.py', 'web/out/index.html', '.version'):
                (app / path).write_bytes(ver)
        existing, package = root / 'existing', root / 'package'
        (existing / 'web/out/stale.js').write_bytes(b'old')
        (existing / 'web/out.old').mkdir()
        (existing / 'web/out.old/backup').write_bytes(b'backup')
        (existing / 'data/keep').write_bytes(b'private')
        (existing / '.env').write_bytes(b'keep')
        (root / 'gateway').mkdir()
        (root / 'gateway/config.json').write_bytes(b'{}')
        script = (DEPLOY / 'install.sh').read_text('utf-8')
        # 只执行已有上游分支、复制产物及服务命令。系统调用均由 Shell 函数记录。
        start = script.index('if [ "$SKIP_UPSTREAM"')
        keep = script[start:script.index('else\n  info "未检测到上游部署', start)] + 'fi\n'
        sync = script[script.index('if [ ! "${SRC_DIR}" -ef'):script.index('info "安装 Python 依赖"')]
        service = script[script.index('\nsystemctl daemon-reload'):script.index('# 等初始密码')]
        result = self.run_bash(root, keep + sync + service, SRC_DIR='package', APP_DIR='existing',
                               SKIP_UPSTREAM='0', HAVE_DOCKER='1', COMPOSE='fake_compose', UPSTREAM_DIR='gateway')
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in ('server/main.py', 'web/out/index.html', '.version'):
            self.assertEqual((existing / path).read_bytes(), b'new')
        self.assertFalse((existing / 'web/out/stale.js').exists())
        self.assertEqual((existing / 'web/out.old/backup').read_bytes(), b'backup')
        self.assertEqual((existing / 'data/keep').read_bytes(), b'private')
        self.assertEqual((existing / '.env').read_bytes(), b'keep')
        self.assertEqual((root / 'gateway/compose.calls').read_text().strip(), 'up -d --no-recreate')
        self.assertEqual((root / 'system.calls').read_text().splitlines(),
                         ['daemon-reload', 'enable workbuddy-web', 'restart workbuddy-web'])
        result = self.run_bash(root, sync, SRC_DIR='existing', APP_DIR='existing/.')
        self.assertEqual(result.returncode, 0, result.stderr)
        (package / 'web/out/index.html').unlink()
        (package / 'server/main.py').write_bytes(b'broken')
        result = self.run_bash(root, sync, SRC_DIR='package', APP_DIR='existing')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((existing / 'server/main.py').read_bytes(), b'new')

    def test_bundled_install_keeps_retry_on_failure_and_waits_for_real_gateway(self):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.path)
                html = len(seen) == 1
                self.send_response(200 if html else 503)
                self.end_headers()
                self.wfile.write(b'<html>login</html>' if html else
                                 b'{"service":"workbuddy2api","healthy":0,"total":0}')

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / 'deploy').mkdir()
        shutil.copyfile(DEPLOY / 'update.py', root / 'deploy/update.py')
        (root / 'upstream').mkdir()
        (root / 'upstream/.upstream-id').write_bytes(b'a' * 64)
        (root / 'upstream/docker-compose.yml').write_bytes(TEMPLATE)
        (root / 'upstream/config.example.json').write_bytes(b'{"listen":":7863"}')
        script = (DEPLOY / 'install.sh').read_text('utf-8')
        install = script[script.index('if [ "$SKIP_UPSTREAM"'):script.index('# ── 2. 安装管理端')]
        install = ('SRC_DIR="$PWD"\nUPSTREAM_DIR="$PWD/$DEST"\nchown() { :; }\n'
                   'fake_compose() { return "$BUILD_RC"; }\n' + install)
        settings = dict(SKIP_UPSTREAM='0', HAVE_DOCKER='1', COMPOSE='fake_compose',
                        UPSTREAM_SRC='', UPSTREAM_PORT=str(server.server_port))
        failed = self.run_bash(root, install, DEST='failed', BUILD_RC='11', **settings)
        self.assertEqual(failed.returncode, 11, failed.stderr)
        self.assertFalse((root / 'failed/.upstream-id').exists())
        self.assertTrue((root / 'failed/.wb-rebuild-required').is_file())
        self.assertEqual(seen, [])
        result = self.run_bash(root, install, DEST='ready', BUILD_RC='0', **settings)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('上游已启动，账号池暂时无法接单', result.stdout)
        self.assertEqual((root / 'ready/.upstream-id').read_bytes(), b'a' * 64)
        self.assertFalse((root / 'ready/.wb-rebuild-required').exists())
        self.assertEqual((root / 'upstream/.upstream-id').read_bytes(), b'a' * 64)
        self.assertEqual(seen, ['/healthz', '/healthz'])

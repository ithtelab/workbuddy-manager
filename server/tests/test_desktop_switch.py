"""桌面端切换 service 的单元测试。

所有路径都指向临时目录，绝不碰真实的桌面端登录态目录（macOS / Windows / Linux）。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from server import config, security  # noqa: E402
from server.routers import accounts  # noqa: E402
from server.services import desktopswitch  # noqa: E402


def _account(realm: str = 'cn') -> dict:
    return {
        'account': {'uid': 'uid-1', 'nickname': '测试号', 'enterpriseId': ''},
        'auth': {
            'accessToken': 'a.b.c',
            'refreshToken': 'd.e.f',
            'expiresAt': int(time.time()) + 3600,
            'domain': 'www.codebuddy.cn' if realm == 'cn' else 'www.workbuddy.ai',
            'realm': realm,
        },
    }


class DesktopSwitchTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env = {
            'WB_DESKTOP_AUTH_DIR': str(self.root),
            'WB_DESKTOP_CONFIG_DIR': str(self.root),
            'WB_DESKTOP_CDP_PORT': '59999',
        }
        self._old = {k: os.environ.get(k) for k in self.env}
        for k, v in self.env.items():
            os.environ[k] = v

    def tearDown(self) -> None:
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def test_cn_switch_writes_session(self) -> None:
        result = desktopswitch.switch_account(_account(), do_reload=False)
        self.assertEqual(result['product'], 'cn')
        self.assertTrue(result['ok'] if 'ok' in result else True)
        info = self.root / 'workbuddy-desktop.info'
        self.assertTrue(info.exists())
        data = json.loads(info.read_text(encoding='utf-8'))
        self.assertEqual(data['account']['uid'], 'uid-1')
        self.assertEqual(data['account']['uniqueUserId'], 'personal_uid-1')
        self.assertGreater(data['auth']['expiresAt'], 10_000_000_000)  # 毫秒
        self.assertEqual(data['auth']['tokenType'], 'Bearer')

    def test_global_switch(self) -> None:
        result = desktopswitch.switch_account(_account('global'), do_reload=False)
        self.assertEqual(result['product'], 'global')
        self.assertTrue((self.root / 'workbuddy-desktop-ai.info').exists())

    def test_snapshot_written(self) -> None:
        desktopswitch.switch_account(_account(), do_reload=False)
        snap = self.root / '.workbuddy' / 'storage/skeleton/account-snapshot.json'
        self.assertTrue(snap.exists())
        data = json.loads(snap.read_text(encoding='utf-8'))
        self.assertEqual(data['primary']['nickname'], '测试号')
        self.assertEqual(data['primary']['uid'], 'uid-1')

    def test_logout_marker_removed(self) -> None:
        marker = self.root / 'workbuddy-desktop.info.logged-out'
        marker.write_text('')
        desktopswitch.switch_account(_account(), do_reload=False)
        self.assertFalse(marker.exists())

    def test_snake_case_fields(self) -> None:
        acc = {
            'account': {'uid': 'uid-s', 'nick_name': '蛇形'},
            'auth': {'access_token': 't', 'refresh_token': 'r', 'expires_at': int(time.time()) + 60,
                     'domain': 'www.codebuddy.cn', 'realm': 'cn'},
        }
        desktopswitch.switch_account(acc, do_reload=False)
        data = json.loads((self.root / 'workbuddy-desktop.info').read_text(encoding='utf-8'))
        self.assertEqual(data['account']['nickname'], '蛇形')
        self.assertEqual(data['auth']['accessToken'], 't')

    def test_missing_fields_rejected(self) -> None:
        with self.assertRaises(desktopswitch.DesktopSwitchError):
            desktopswitch.switch_account({'account': {'uid': 'x'}, 'auth': {}}, do_reload=False)

    def test_auth_dir_missing(self) -> None:
        with mock.patch.dict(os.environ, {'WB_DESKTOP_AUTH_DIR': str(self.root / 'nope')}):
            with self.assertRaises(desktopswitch.DesktopSwitchError):
                desktopswitch.switch_account(_account(), do_reload=False)

    def test_check_writable(self) -> None:
        ok, _ = desktopswitch.check_writable()
        self.assertTrue(ok)


class DesktopSwitchPlatformPathTest(unittest.TestCase):
    """三平台默认登录态目录（来自 WorkBuddy resolveExtensionDataBasePath）。"""

    def _reset_env(self) -> None:
        for k in ('WB_DESKTOP_AUTH_DIR', 'WB_DESKTOP_CONFIG_DIR', 'WB_DESKTOP_CDP_PORT',
                  'WB_DESKTOP_MOUNT_DIR', 'LOCALAPPDATA', 'APPDATA'):
            if k in os.environ:
                self.addCleanup(os.environ.__setitem__, k, os.environ[k])
                os.environ.pop(k, None)

    def test_macos_path(self) -> None:
        self._reset_env()
        fake_home = Path('/Users/tester')
        with mock.patch.object(desktopswitch, 'HOME', fake_home), \
             mock.patch.object(desktopswitch.platform, 'system', return_value='Darwin'):
            self.assertEqual(
                desktopswitch.auth_dir(),
                fake_home / 'Library/Application Support/CodeBuddyExtension/Data/Public/auth')

    def test_windows_path(self) -> None:
        self._reset_env()
        fake_home = Path('C:/Users/tester')
        with mock.patch.object(desktopswitch, 'HOME', fake_home), \
             mock.patch.object(desktopswitch.platform, 'system', return_value='Windows'):
            self.assertEqual(
                desktopswitch.auth_dir(),
                fake_home / 'AppData/Local/CodeBuddyExtension/Data/Public/auth')

    def test_linux_path(self) -> None:
        self._reset_env()
        fake_home = Path('/home/tester')
        with mock.patch.object(desktopswitch, 'HOME', fake_home), \
             mock.patch.object(desktopswitch.platform, 'system', return_value='Linux'):
            self.assertEqual(
                desktopswitch.auth_dir(),
                fake_home / '.local/share/CodeBuddyExtension/Data/Public/auth')

    def test_explicit_env_overrides_platform(self) -> None:
        with mock.patch.dict(os.environ, {'WB_DESKTOP_AUTH_DIR': '/custom/auth'}):
            self.assertEqual(desktopswitch.auth_dir(), Path('/custom/auth'))

    def test_existing_candidate_wins(self) -> None:
        """平台默认目录不存在、但另一平台残留目录存在时，探测到存在的那个。"""
        self._reset_env()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            win_auth = root / 'AppData/Local/CodeBuddyExtension/Data/Public/auth'
            win_auth.mkdir(parents=True)
            with mock.patch.object(desktopswitch, 'HOME', root), \
                 mock.patch.object(desktopswitch.platform, 'system', return_value='Darwin'):
                self.assertEqual(desktopswitch.auth_dir(), win_auth)

    def test_container_mount_preferred(self) -> None:
        """容器挂载点存在且有 .info 时，优先用它（容器形态写宿主桌面态）。"""
        self._reset_env()
        with tempfile.TemporaryDirectory() as tmp:
            mount = Path(tmp) / 'host-workbuddy-auth'
            mount.mkdir()
            (mount / 'workbuddy-desktop.info').write_text('{}')
            with mock.patch.dict(os.environ, {'WB_DESKTOP_MOUNT_DIR': str(mount)}), \
                 mock.patch.object(desktopswitch.platform, 'system', return_value='Linux'):
                self.assertEqual(desktopswitch.auth_dir(), mount)

    def test_switch_creates_backup_and_restore(self) -> None:
        """切换前整份备份原账号，切回后 uid 与 token 都恢复。"""
        self._reset_env()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.dict(os.environ, {
                'WB_DESKTOP_AUTH_DIR': str(root),
                'WB_DESKTOP_CONFIG_DIR': str(root),
                'WB_DESKTOP_CDP_PORT': '59999',
            }):
                # 先切到账号 A
                acc_a = _account()
                acc_a['account']['uid'] = 'uid-A'
                acc_a['account']['nickname'] = '甲'
                acc_a['auth']['accessToken'] = 'token-A'
                desktopswitch.switch_account(acc_a, do_reload=False)
                info = root / 'workbuddy-desktop.info'
                before = json.loads(info.read_text(encoding='utf-8'))
                self.assertEqual(before['account']['uid'], 'uid-A')

                # 再切到账号 B，应备份 A
                acc_b = _account()
                acc_b['account']['uid'] = 'uid-B'
                acc_b['account']['nickname'] = '乙'
                acc_b['auth']['accessToken'] = 'token-B'
                desktopswitch.switch_account(acc_b, do_reload=False)
                after = json.loads(info.read_text(encoding='utf-8'))
                self.assertEqual(after['account']['uid'], 'uid-B')
                st = desktopswitch.desktop_status()
                self.assertEqual(st['products']['cn']['current_uid'], 'uid-B')
                self.assertTrue(st['products']['cn']['can_restore'])
                self.assertEqual(st['products']['cn']['restore_uid'], 'uid-A')

                # 再切到账号 C：备份不能被覆盖，仍应是最初的 A（而非上一个 B）
                acc_c = _account()
                acc_c['account']['uid'] = 'uid-C'
                acc_c['account']['nickname'] = '丙'
                acc_c['auth']['accessToken'] = 'token-C'
                desktopswitch.switch_account(acc_c, do_reload=False)
                st2 = desktopswitch.desktop_status()
                self.assertEqual(st2['products']['cn']['current_uid'], 'uid-C')
                self.assertEqual(st2['products']['cn']['restore_uid'], 'uid-A',
                                 '连续切换后备份应仍是最初账号')

                # 切回：uid 与 token 都应恢复成最初的 A（不是 B/C）
                r = desktopswitch.restore_account('cn', do_reload=False)
                self.assertEqual(r['uid'], 'uid-A')
                restored = json.loads(info.read_text(encoding='utf-8'))
                self.assertEqual(restored['account']['uid'], 'uid-A')
                self.assertEqual(restored['auth']['accessToken'], 'token-A')
                self.assertFalse(desktopswitch.desktop_status()['products']['cn']['can_restore'])

    def test_writes_both_new_and_legacy_paths(self) -> None:
        """5.13.1+ 读 ~/.workbuddy/auth，旧版读 CodeBuddyExtension/...；两个都要写。"""
        self._reset_env()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / 'cfg'
            legacy = root / 'legacy'
            (cfg / '.workbuddy' / 'auth').mkdir(parents=True)
            legacy.mkdir()
            with mock.patch.dict(os.environ, {
                'WB_DESKTOP_AUTH_DIR': str(legacy),
                'WB_DESKTOP_CONFIG_DIR': str(cfg),
                'WB_DESKTOP_CDP_PORT': '59999',
            }):
                acc = _account()
                r = desktopswitch.switch_account(acc, do_reload=False)
                new_info = cfg / '.workbuddy/auth/workbuddy-desktop.info'
                old_info = legacy / 'workbuddy-desktop.info'
                self.assertTrue(new_info.is_file(), '新路径未写入')
                self.assertTrue(old_info.is_file(), '老路径未写入')
                self.assertEqual(len(r.get('auth_files', [])), 2)
                for p in (new_info, old_info):
                    d = json.loads(p.read_text(encoding='utf-8'))
                    self.assertEqual(d['account']['uid'], 'uid-1')

    def test_status_finds_backup_on_any_path(self) -> None:
        """备份写在老路径、uid 从新路径读到时，can_restore 仍须为 True。"""
        self._reset_env()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / 'cfg'
            legacy = root / 'legacy'
            new_auth = cfg / '.workbuddy' / 'auth'
            new_auth.mkdir(parents=True)
            legacy.mkdir()
            # 新路径有 .info（uid=X），老路径没有 .info 但有备份（uid=orig）
            (new_auth / 'workbuddy-desktop.info').write_text(
                json.dumps({'account': {'uid': 'X', 'nickname': '当前'}, 'auth': {}}))
            (legacy / 'workbuddy-desktop.info.wbmgr-restore.json').write_text(
                json.dumps({'uid': 'orig', 'nickname': '最初', 'session': {'account': {'uid': 'orig'}}}))
            with mock.patch.dict(os.environ, {
                'WB_DESKTOP_AUTH_DIR': str(legacy),
                'WB_DESKTOP_CONFIG_DIR': str(cfg),
                'WB_DESKTOP_CDP_PORT': '59999',
            }):
                st = desktopswitch.desktop_status()
                cn = st['products']['cn']
                self.assertEqual(cn['current_uid'], 'X')
                self.assertTrue(cn['can_restore'], '跨路径备份未被探测到')
                self.assertEqual(cn['restore_uid'], 'orig')

    def test_restore_without_backup_rejected(self) -> None:
        self._reset_env()
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {
                'WB_DESKTOP_AUTH_DIR': tmp, 'WB_DESKTOP_CONFIG_DIR': tmp,
                'WB_DESKTOP_CDP_PORT': '59999',
            }):
                with self.assertRaises(desktopswitch.DesktopSwitchError):
                    desktopswitch.restore_account('cn', do_reload=False)

    def test_status_not_mounted(self) -> None:
        self._reset_env()
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {
                'WB_DESKTOP_AUTH_DIR': str(Path(tmp) / 'nope'),
                'WB_DESKTOP_CONFIG_DIR': str(Path(tmp) / 'nope-config'),
            }):
                st = desktopswitch.desktop_status()
                self.assertFalse(st['mounted'])
                self.assertFalse(st['writable'])
                self.assertTrue(st['hint'])


class DesktopSwitchApiTest(unittest.TestCase):
    """POST /api/accounts/{filename}/switch-desktop 的路由级测试。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.auth_dir = self.root / 'pool'
        self.auth_dir.mkdir()
        self.desktop_dir = self.root / 'desktop'
        self.desktop_dir.mkdir()
        self.group = {'id': 1, 'name': '默认', 'is_default': True,
                      'auth_dir': str(self.auth_dir)}

        self.config_patch = mock.patch.object(config, 'AUTH_DIR', self.auth_dir)
        self.config_patch.start()
        self.addCleanup(self.config_patch.stop)
        self.group_patch = mock.patch.object(accounts.upstreamsvc, 'default_upstream',
                                             return_value=self.group)
        self.group_patch.start()
        self.addCleanup(self.group_patch.stop)
        self.env = {
            'WB_DESKTOP_AUTH_DIR': str(self.desktop_dir),
            'WB_DESKTOP_CONFIG_DIR': str(self.root),
            'WB_DESKTOP_CDP_PORT': '59999',
        }
        self._old = {k: os.environ.get(k) for k in self.env}
        for k, v in self.env.items():
            os.environ[k] = v
        self.addCleanup(self._restore_env)

        app = FastAPI()
        app.include_router(accounts.router)
        app.dependency_overrides[security.require_session_admin] = lambda: {
            'username': 'test', 'role': 'admin'}
        self.client = TestClient(app)

    def _restore_env(self) -> None:
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def test_switch_ok(self) -> None:
        raw = _account()
        (self.auth_dir / 'workbuddy-uid-1.json').write_text(
            json.dumps(raw, ensure_ascii=False), encoding='utf-8')
        resp = self.client.post('/api/accounts/workbuddy-uid-1.json/switch-desktop', json={})
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body['ok'])
        self.assertEqual(body['uid'], 'uid-1')
        self.assertEqual(body['product'], 'cn')
        self.assertTrue((self.desktop_dir / 'workbuddy-desktop.info').exists())

    def test_switch_explicit_product(self) -> None:
        raw = _account()
        (self.auth_dir / 'workbuddy-uid-1.json').write_text(
            json.dumps(raw, ensure_ascii=False), encoding='utf-8')
        resp = self.client.post('/api/accounts/workbuddy-uid-1.json/switch-desktop',
                                json={'product': 'global'})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()['product'], 'global')
        self.assertTrue((self.desktop_dir / 'workbuddy-desktop-ai.info').exists())

    def test_missing_file_404(self) -> None:
        resp = self.client.post('/api/accounts/workbuddy-nope.json/switch-desktop', json={})
        self.assertEqual(resp.status_code, 404)

    def test_bad_product_400(self) -> None:
        raw = _account()
        (self.auth_dir / 'workbuddy-uid-1.json').write_text(
            json.dumps(raw, ensure_ascii=False), encoding='utf-8')
        resp = self.client.post('/api/accounts/workbuddy-uid-1.json/switch-desktop',
                                json={'product': 'mars'})
        self.assertEqual(resp.status_code, 400)


if __name__ == '__main__':
    unittest.main()

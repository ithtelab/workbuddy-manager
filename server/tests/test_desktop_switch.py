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
from server.services import desktopswitch, filelock  # noqa: E402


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

    def test_switch_preserves_seconds_milliseconds_and_refresh_evidence(self) -> None:
        now = 1_800_000_000
        for expiry, expected in ((now + 3600, (now + 3600) * 1000),
                                 (str(now * 1000 + 3600123), now * 1000 + 3600123)):
            with self.subTest(expiry=expiry), mock.patch.object(desktopswitch.time, 'time', return_value=now):
                raw = _account()
                raw['refresh_succeeded_at'] = now - 60
                raw['auth'].update(expiresAt=expiry, refreshExpiresAt=(now + 7200) * 1000 + 99)
                desktopswitch.switch_account(raw, do_reload=False)
                out = json.loads((self.root / 'workbuddy-desktop.info').read_bytes())['auth']
                self.assertEqual(out['expiresAt'], expected)
                self.assertEqual(out['expiresIn'], 3600)
                self.assertEqual(out['refreshExpiresAt'], (now + 7200) * 1000 + 99)
                self.assertEqual(out['refreshExpiresIn'], 7200)
                self.assertEqual(out['lastRefreshTime'], (now - 60) * 1000)

    def test_switch_does_not_invent_refresh_or_expiration_times(self) -> None:
        raw = _account()
        raw['auth']['expiresAt'] = 0
        desktopswitch.switch_account(raw, do_reload=False)
        out = json.loads((self.root / 'workbuddy-desktop.info').read_bytes())['auth']
        for key in ('lastRefreshTime', 'expiresAt', 'refreshExpiresAt', 'expiresIn', 'refreshExpiresIn'):
            self.assertNotIn(key, out)

    def test_switch_uses_source_refresh_time_and_ignores_future_stamp(self) -> None:
        raw = _account()
        raw['auth']['lastRefreshTime'] = '1700000000123'
        raw['auth']['refresh_expires_at'] = int(time.time()) + 7200
        auth = desktopswitch.build_session(desktopswitch._normalize_account(raw))['auth']
        self.assertEqual(auth['lastRefreshTime'], 1_700_000_000_123)
        raw['auth']['lastRefreshTime'] = int(time.time()) + 600
        auth = desktopswitch.build_session(desktopswitch._normalize_account(raw))['auth']
        self.assertEqual(auth['refreshExpiresAt'], raw['auth']['refresh_expires_at'] * 1000)
        self.assertNotIn('lastRefreshTime', auth)

    def test_malformed_time_and_conflicting_domains_never_write(self) -> None:
        for fields in ({'expiresAt': True}, {'expiresAt': -1}, {'expiresAt': 10 ** 24},
                       {'refreshExpiresAt': 'invalid'}, {'domain': 'https://www.codebuddy.cn'},
                       {'domain': 'www.workbuddy.ai'}, {'domain': 'www.codebuddy.cn', 'realm': 'global'}):
            with self.subTest(fields=fields):
                raw = _account()
                raw['auth'].update(fields)
                with self.assertRaises(desktopswitch.DesktopSwitchError):
                    desktopswitch.switch_account(raw, do_reload=False)
                self.assertFalse(list(self.root.glob('*.info*')))

    def test_legacy_domains_must_agree_even_without_realm(self) -> None:
        raw = {'auth': {'domain': 'www.codebuddy.ai'}}
        self.assertEqual(desktopswitch.choose_product(raw), 'global')
        raw['domain'] = 'www.workbuddy.cn'
        with self.assertRaises(desktopswitch.DesktopSwitchError):
            desktopswitch.choose_product(raw)

    def test_busy_or_changed_source_cannot_overwrite_desktop(self) -> None:
        pool = self.root / 'pool'
        pool.mkdir()
        path = pool / 'workbuddy-test.json'
        disabled = path.with_name(path.name + '.disabled')
        raw = _account()
        disabled.write_text(json.dumps(raw), encoding='utf8')
        with filelock.refresh_lock(disabled), self.assertRaisesRegex(desktopswitch.DesktopSwitchError, '续期'):
            desktopswitch.switch_account(raw, source_path=path, do_reload=False)
        changed = _account()
        changed['auth']['accessToken'] = 'rotated-in-another-process'
        disabled.write_text(json.dumps(changed), encoding='utf8')
        with self.assertRaisesRegex(desktopswitch.DesktopSwitchError, '变化'):
            desktopswitch.switch_account(raw, source_path=path, do_reload=False)
        self.assertFalse(list(self.root.glob('*.info*')))
        desktopswitch.switch_account(changed, source_path=path, do_reload=False)
        self.assertTrue((self.root / 'workbuddy-desktop.info').is_file())
        self.assertFalse(path.exists())
        self.assertEqual(json.loads(disabled.read_bytes()), changed)
        path.write_text(json.dumps(changed), encoding='utf8')
        with self.assertRaises(desktopswitch.DesktopSwitchError):
            desktopswitch.switch_account(changed, source_path=path, do_reload=False)

    def test_source_lock_covers_desktop_write_but_not_optional_reload(self) -> None:
        path = self.root / 'workbuddy-test.json'
        raw = _account()
        path.write_text(json.dumps(raw), encoding='utf8')
        original = desktopswitch._write_sessions

        def check_write(*args):
            with self.assertRaises(filelock.RefreshLockBusy), filelock.refresh_lock(path):
                self.fail('切换写入时必须保持续期互斥')
            original(*args)

        def check_reload(_port):
            with filelock.refresh_lock(path):
                return True

        with mock.patch.object(desktopswitch, '_write_sessions', side_effect=check_write), \
             mock.patch.object(desktopswitch, '_cdp_reload', side_effect=check_reload):
            result = desktopswitch.switch_account(raw, source_path=path)
        self.assertTrue(result['reload_triggered'])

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


class DesktopOptInTest(unittest.TestCase):
    """默认的无桌面服务器、普通桌面安装和 /dev/null 占位都不应触发读写。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.mount = self.root / 'host-workbuddy-auth'
        self.cn = self.root / '.workbuddy' / 'auth'
        self.enterContext(mock.patch.object(desktopswitch, 'HOME', self.root))
        self.enterContext(mock.patch.object(desktopswitch, 'DEFAULT_CONTAINER_AUTH_DIR', self.mount))
        self.enterContext(mock.patch.object(desktopswitch.platform, 'system', return_value='Linux'))
        self.enterContext(mock.patch.dict(os.environ, {'WB_RUN_MODE': 'host'}))
        for key in list(os.environ):
            if key.startswith('WB_DESKTOP_') or key in ('LOCALAPPDATA', 'APPDATA'):
                os.environ.pop(key)

    def assert_disabled(self) -> None:
        with mock.patch.object(desktopswitch, 'auth_paths', side_effect=AssertionError), \
             mock.patch.object(desktopswitch, '_session_identity', side_effect=AssertionError), \
             mock.patch.object(desktopswitch, 'check_writable', side_effect=AssertionError):
            status = desktopswitch.desktop_status()
            self.assertFalse(status['configured'])
            self.assertFalse(status['mounted'])
            self.assertFalse(status['writable'])
            self.assertEqual(status['hint'], '')
            self.assertEqual(status['auth_dir'], '')
            self.assertFalse(status['products']['cn']['can_restore'])
            with self.assertRaisesRegex(desktopswitch.DesktopSwitchError, '未启用'):
                desktopswitch.switch_account(_account(), do_reload=False)
            with self.assertRaisesRegex(desktopswitch.DesktopSwitchError, '未启用'):
                desktopswitch.restore_account('cn', do_reload=False)

    def test_native_default_never_touches_desktop(self) -> None:
        self.assert_disabled()
        self.cn.mkdir(parents=True)
        os.environ.update(WB_RUN_MODE='openrc', WB_DESKTOP_AUTH_DIR='   ',
                          WB_DESKTOP_CDP_PORT='9351')
        self.assert_disabled()

    def test_compose_dev_null_is_not_a_mount(self) -> None:
        os.environ.update(WB_RUN_MODE='docker', WB_DESKTOP_AUTH_HOST='/dev/null')
        self.mount.touch()
        self.cn.parent.mkdir()
        self.cn.touch()
        self.assert_disabled()

    def test_native_failure_shows_script_and_disable(self) -> None:
        os.environ.update(WB_RUN_MODE='openrc', WB_DESKTOP_AUTH_DIR=str(self.mount))
        st = desktopswitch.desktop_status()
        self.assertTrue(st['configured'])
        self.assertEqual(st['deployment'], 'native')
        self.assertIn('enable-desktop-switch.sh', st['hint'])
        self.assertIn('--disable', st['hint'])
        self.assertNotIn('docker', st['hint'].lower())

    def test_windows_failure_shows_env_setting(self) -> None:
        os.environ.update(WB_DESKTOP_AUTH_DIR=str(self.mount))
        with mock.patch.object(desktopswitch.platform, 'system', return_value='Windows'):
            st = desktopswitch.desktop_status()
        self.assertTrue(st['configured'])
        self.assertEqual(st['deployment'], 'windows')
        self.assertIn('WB_DESKTOP_AUTH_DIR', st['hint'])
        self.assertNotIn('docker', st['hint'].lower())

    def test_restricted_service_cannot_stat_directory(self) -> None:
        os.environ.update(WB_RUN_MODE='openrc', WB_DESKTOP_CONFIG_DIR=str(self.root))
        with mock.patch.object(desktopswitch, 'auth_paths', side_effect=PermissionError('private')):
            st = desktopswitch.desktop_status()
        self.assertTrue(st['configured'])
        self.assertFalse(st['writable'])
        self.assertIn('enable-desktop-switch.sh', st['hint'])
        self.assertNotIn('private', st['hint'])

    def test_profile_path_does_not_use_service_users_desktop(self) -> None:
        service_dir = self.root / '.local/share/CodeBuddyExtension/Data/Public/auth'
        service_dir.mkdir(parents=True)
        profile = self.root / 'other-user'
        os.environ.update(WB_DESKTOP_CONFIG_DIR=str(profile))
        self.assertFalse(desktopswitch.desktop_status()['mounted'])
        expected = profile / '.workbuddy-ai/auth'
        expected.mkdir(parents=True)
        st = desktopswitch.desktop_status()
        self.assertEqual(st['auth_dir'], str(expected))
        self.assertTrue(st['writable'])
        desktopswitch.switch_account(_account('global'), do_reload=False)
        self.assertTrue((expected / 'workbuddy-desktop-ai.info').is_file())
        self.assertFalse(list(service_dir.iterdir()))

    def test_docker_missing_mount_and_read_only(self) -> None:
        os.environ.update(WB_RUN_MODE='docker', WB_DESKTOP_MOUNT_DIR=str(self.mount))
        st = desktopswitch.desktop_status()
        self.assertTrue(st['configured'])
        self.assertEqual(st['deployment'], 'docker')
        self.assertFalse(st['mounted'])
        self.assertIn('Compose', st['hint'])
        self.assertNotIn('enable-desktop-switch.sh', st['hint'])
        self.mount.mkdir()
        with mock.patch.object(desktopswitch, 'check_writable', return_value=(False, 'detail')):
            st = desktopswitch.desktop_status()
        self.assertTrue(st['mounted'])
        self.assertFalse(st['writable'])
        self.assertIn('不可写', st['hint'])
        self.assertIn('Compose', st['hint'])

    def test_container_default_mount_and_both_new_products(self) -> None:
        os.environ.update(WB_RUN_MODE='docker')
        self.mount.mkdir()
        old = self.mount / 'workbuddy-desktop.info'
        old.write_text('{"account":{"uid":"desktop-test"}}', encoding='utf8')
        st = desktopswitch.desktop_status()
        self.assertTrue(st['configured'])
        self.assertTrue(st['writable'])
        self.assertEqual(st['products']['cn']['current_uid'], 'desktop-test')
        old.unlink()
        self.mount.rmdir()
        for directory in (self.cn, self.root / '.workbuddy-ai' / 'auth'):
            with self.subTest(directory=directory):
                directory.mkdir(parents=True)
                st = desktopswitch.desktop_status()
                self.assertTrue(st['configured'])
                self.assertTrue(st['mounted'])
                self.assertTrue(st['writable'])
                self.assertEqual(st['hint'], '')
                directory.rmdir()

    def test_explicit_directory_probe_preserves_existing_files(self) -> None:
        os.environ.update(WB_DESKTOP_CONFIG_DIR=str(self.root))
        self.cn.mkdir(parents=True)
        old_probe = self.cn / '.wb-manager-write-test'
        old_probe.write_bytes(b'existing file')
        self.assertTrue(desktopswitch.desktop_status()['writable'])
        self.assertEqual(old_probe.read_bytes(), b'existing file')
        self.assertEqual([old_probe], list(self.cn.iterdir()))


class DesktopProductIsolationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.root / 'service'
        self.profile = self.root / 'desktop-user'
        self.legacy = self.root / 'legacy'
        self.cn = self.profile / '.workbuddy/auth'
        self.global_dir = self.profile / '.workbuddy-ai/auth'
        self.enterContext(mock.patch.object(desktopswitch, 'HOME', self.home))
        self.enterContext(mock.patch.object(desktopswitch, 'DEFAULT_CONTAINER_AUTH_DIR', self.legacy))
        self.enterContext(mock.patch.object(desktopswitch, '_cdp_reload', side_effect=AssertionError))
        self.enterContext(mock.patch.dict(os.environ, {'WB_RUN_MODE': 'host'}))
        for key in list(os.environ):
            if key.startswith('WB_DESKTOP_'):
                os.environ.pop(key)

    @staticmethod
    def _uid(path: Path) -> str:
        return json.loads(path.read_text(encoding='utf8'))['account']['uid']

    def test_explicit_old_dir_never_uses_service_home(self) -> None:
        unrelated = self.home / '.workbuddy-ai/auth'
        unrelated.mkdir(parents=True)
        hidden = unrelated / 'workbuddy-desktop-ai.info'
        hidden.write_text('{"account":{"uid":"unrelated"}}', encoding='utf8')
        os.environ.update(WB_DESKTOP_AUTH_DIR=str(self.legacy))
        st = desktopswitch.desktop_status()
        self.assertFalse(st['mounted'])
        self.assertEqual(st['products']['global']['current_uid'], '')
        with self.assertRaises(desktopswitch.DesktopSwitchError):
            desktopswitch.switch_account(_account('global'), do_reload=False)
        self.legacy.mkdir()
        self.assertTrue(desktopswitch.desktop_status()['writable'])
        desktopswitch.switch_account(_account('global'), do_reload=False)
        self.assertEqual(self._uid(self.legacy / hidden.name), 'uid-1')
        self.assertEqual(self._uid(hidden), 'unrelated')
        self.assertEqual(list(unrelated.iterdir()), [hidden])
        self.assertFalse((unrelated.parent / 'storage').exists())

    def test_old_script_modern_auth_dir_selects_correct_profile(self) -> None:
        self.cn.mkdir(parents=True)
        self.global_dir.mkdir(parents=True)
        os.environ.update(WB_DESKTOP_AUTH_DIR=str(self.cn), WB_DESKTOP_NEW_AUTH_HOST=str(self.cn),
                          WB_DESKTOP_NEW_AUTH_GLOBAL_HOST=str(self.global_dir))
        desktopswitch.switch_account(_account('global'), do_reload=False)
        self.assertEqual(self._uid(self.global_dir / 'workbuddy-desktop-ai.info'), 'uid-1')
        self.assertTrue((self.global_dir.parent / 'storage/skeleton/account-snapshot.json').is_file())
        self.assertFalse(list(self.cn.iterdir()))
        self.assertFalse(self.home.exists())

    def test_empty_legacy_container_mount_accepts_first_switch(self) -> None:
        os.environ.update(WB_RUN_MODE='docker')
        self.legacy.mkdir()
        st = desktopswitch.desktop_status()
        self.assertTrue(st['writable'])
        self.assertTrue(all(p['writable'] for p in st['products'].values()))
        self.assertEqual(st['auth_dir'], str(self.legacy))
        desktopswitch.switch_account(_account(), do_reload=False)
        self.assertEqual(self._uid(self.legacy / 'workbuddy-desktop.info'), 'uid-1')
        self.assertFalse(self.home.exists())

    def test_product_status_matches_individual_mount(self) -> None:
        os.environ.update(WB_RUN_MODE='docker')
        self.legacy.touch()  # Compose 未配置旧目录时的非目录占位
        for product, folder, other in [('cn', '.workbuddy', 'global'), ('global', '.workbuddy-ai', 'cn')]:
            with self.subTest(product=product):
                auth = self.home / folder / 'auth'
                auth.mkdir(parents=True)
                st = desktopswitch.desktop_status()
                self.assertTrue(st['writable'])
                self.assertTrue(st['products'][product]['writable'])
                self.assertFalse(st['products'][other]['mounted'])
                self.assertFalse(st['products'][other]['writable'])
                with self.assertRaises(desktopswitch.DesktopSwitchError):
                    desktopswitch.switch_account(_account(other), do_reload=False)
                with self.assertRaises(desktopswitch.DesktopSwitchError):
                    desktopswitch.restore_account(other, do_reload=False)
                self.assertFalse(list(auth.iterdir()))
                auth.rmdir()

    def _dual(self) -> tuple[Path, Path]:
        os.environ.update(WB_DESKTOP_CONFIG_DIR=str(self.profile), WB_DESKTOP_AUTH_DIR=str(self.legacy))
        self.legacy.mkdir()
        self.cn.mkdir(parents=True)
        new, old = self.cn / 'workbuddy-desktop.info', self.legacy / 'workbuddy-desktop.info'
        for path, uid in ((new, 'new-original'), (old, 'old-original')):
            path.write_text(json.dumps({'account': {'uid': uid}, 'auth': {'accessToken': uid}}), encoding='utf8')
        return new, old

    def test_read_only_primary_cannot_fall_back_to_writable_legacy(self) -> None:
        new, old = self._dual()
        create = tempfile.NamedTemporaryFile

        def probe(*args, **kwargs):
            if kwargs['dir'] == self.cn:
                raise PermissionError()
            return create(*args, **kwargs)

        with mock.patch.object(tempfile, 'NamedTemporaryFile', side_effect=probe):
            st = desktopswitch.desktop_status()
            self.assertTrue(st['products']['global']['writable'])
            self.assertFalse(st['products']['cn']['writable'])
            with self.assertRaises(desktopswitch.DesktopSwitchError):
                desktopswitch.switch_account(_account(), do_reload=False)
        self.assertEqual((self._uid(new), self._uid(old)), ('new-original', 'old-original'))

    def test_invalid_session_or_backup_never_overwritten(self) -> None:
        new, old = self._dual()
        original = new.read_bytes()
        for path, content in ((new, b'invalid'),
                              (desktopswitch._restore_path(new),
                               b'{"uid":"x","session":{"account":{"uid":"y"}}}')):
            with self.subTest(path=path):
                path.write_bytes(content)
                st = desktopswitch.desktop_status()['products']['cn']
                self.assertFalse(st['writable'])
                self.assertTrue(st['invalid'])
                with self.assertRaises(desktopswitch.DesktopSwitchError):
                    desktopswitch.switch_account(_account(), do_reload=False)
                self.assertEqual(path.read_bytes(), content)
                self.assertEqual(self._uid(old), 'old-original')
                new.write_bytes(original)

    def test_backup_failure_aborts_before_mutation(self) -> None:
        new, old = self._dual()
        marker = Path(str(new) + '.logged-out')
        marker.touch()
        write = desktopswitch._atomic_write

        def fail_second_backup(path, data):
            if path == desktopswitch._restore_path(old):
                raise PermissionError()
            write(path, data)

        with mock.patch.object(desktopswitch, '_atomic_write', side_effect=fail_second_backup):
            with self.assertRaisesRegex(desktopswitch.DesktopSwitchError, '备份'):
                desktopswitch.switch_account(_account(), do_reload=False)
        self.assertTrue(marker.is_file())
        self.assertEqual((self._uid(new), self._uid(old)), ('new-original', 'old-original'))
        self.assertFalse(desktopswitch._restore_path(new).exists())

    def test_partial_write_fails_and_keeps_originals_for_retry(self) -> None:
        new, old = self._dual()
        marker = Path(str(new) + '.logged-out')
        marker.touch()
        write = desktopswitch._atomic_write

        def fail_secondary(path, data):
            if path == old:
                raise PermissionError()
            write(path, data)

        with mock.patch.object(desktopswitch, '_atomic_write', side_effect=fail_secondary):
            with self.assertRaises(desktopswitch.DesktopSwitchError):
                desktopswitch.switch_account(_account(), do_reload=False)
        self.assertTrue(marker.is_file())
        self.assertEqual((self._uid(new), self._uid(old)), ('new-original', 'old-original'))
        desktopswitch.switch_account(_account(), do_reload=False)
        self.assertFalse(marker.exists())
        for failed in (new, old):
            def fail_write(path, data):
                if path == failed:
                    raise PermissionError()
                write(path, data)

            with mock.patch.object(desktopswitch, '_atomic_write', side_effect=fail_write):
                with self.assertRaises(desktopswitch.DesktopSwitchError):
                    desktopswitch.restore_account('cn', do_reload=False)
            self.assertEqual((self._uid(new), self._uid(old)), ('uid-1', 'uid-1'))
            self.assertTrue(all(desktopswitch._restore_path(p).is_file() for p in (new, old)))
        desktopswitch.restore_account('cn', do_reload=False)
        self.assertEqual((self._uid(new), self._uid(old)), ('new-original', 'old-original'))
        self.assertFalse(any(desktopswitch._restore_path(p).exists() for p in (new, old)))

    def test_incomplete_backup_cannot_overwrite_other_original(self) -> None:
        new, old = self._dual()
        desktopswitch.switch_account(_account(), do_reload=False)
        unlink = Path.unlink

        def fail_cleanup(path, *args, **kwargs):
            if path == desktopswitch._restore_path(old):
                raise PermissionError()
            return unlink(path, *args, **kwargs)

        with mock.patch.object(Path, 'unlink', fail_cleanup):
            with self.assertRaisesRegex(desktopswitch.DesktopSwitchError, '清除备份'):
                desktopswitch.restore_account('cn', do_reload=False)
        self.assertFalse(desktopswitch.desktop_status()['products']['cn']['can_restore'])
        with self.assertRaisesRegex(desktopswitch.DesktopSwitchError, '不完整'):
            desktopswitch.restore_account('cn', do_reload=False)
        self.assertEqual((self._uid(new), self._uid(old)), ('new-original', 'old-original'))

    def test_logout_marker_partial_failure_restores_both(self) -> None:
        new, old = self._dual()
        first, second = (Path(str(path) + '.logged-out') for path in (new, old))
        first.write_bytes(b'first')
        second.write_bytes(b'second')
        unlink = Path.unlink

        def fail_second_marker(path, *args, **kwargs):
            if path == second:
                raise PermissionError()
            return unlink(path, *args, **kwargs)

        with mock.patch.object(Path, 'unlink', fail_second_marker):
            with self.assertRaises(desktopswitch.DesktopSwitchError):
                desktopswitch.switch_account(_account(), do_reload=False)
        self.assertEqual((first.read_bytes(), second.read_bytes()), (b'first', b'second'))
        self.assertEqual((self._uid(new), self._uid(old)), ('new-original', 'old-original'))


class DesktopSwitchApiTest(unittest.TestCase):
    """POST /api/accounts/{filename}/switch-desktop 的路由级测试。"""

    def setUp(self) -> None:
        self.enterContext(mock.patch.object(desktopswitch, '_cdp_reload', return_value=False))
        self.audit = self.enterContext(mock.patch.object(security, 'audit'))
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
        self.addCleanup(self.client.close)

    def _restore_env(self) -> None:
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def test_disabled_api_no_switch_or_restore(self) -> None:
        self.enterContext(mock.patch.object(accounts.wb2api, 'read_account_file_any',
                                            side_effect=AssertionError))
        with mock.patch.dict(os.environ, {'WB_RUN_MODE': 'host'}):
            for key in list(os.environ):
                if key.startswith('WB_DESKTOP_'):
                    os.environ.pop(key)
            resp = self.client.get('/api/desktop-status')
            self.assertEqual(resp.status_code, 200)
            self.assertFalse(resp.json()['configured'])
            self.assertEqual(resp.json()['hint'], '')
            for suffix in ('', '/restore'):
                resp = self.client.post('/api/accounts/workbuddy-uid-1.json/switch-desktop' + suffix,
                                        json={'product': 'cn'})
                self.assertEqual(resp.status_code, 409)
                self.assertIn('未启用', resp.json()['detail'])
            self.assertFalse(list(self.desktop_dir.iterdir()))
            self.audit.assert_not_called()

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
        self.audit.assert_called_once()
        self.assertTrue((self.desktop_dir / 'workbuddy-desktop.info').exists())

    def test_switch_explicit_product(self) -> None:
        raw = _account('global')
        (self.auth_dir / 'workbuddy-uid-1.json').write_text(
            json.dumps(raw, ensure_ascii=False), encoding='utf-8')
        resp = self.client.post('/api/accounts/workbuddy-uid-1.json/switch-desktop',
                                json={'product': 'global'})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()['product'], 'global')
        self.assertTrue((self.desktop_dir / 'workbuddy-desktop-ai.info').exists())

    def test_explicit_product_never_crosses_edition_on_switch_or_restore(self) -> None:
        path = self.auth_dir / 'workbuddy-product.json'
        for src, dest in (('cn', 'global'), ('global', 'cn')):
            path.write_text(json.dumps(_account(src)), encoding='utf8')
            for suffix in ('', '/restore'):
                with self.subTest(src=src, suffix=suffix), \
                     mock.patch.object(desktopswitch, '_action_paths', side_effect=AssertionError):
                    resp = self.client.post('/api/accounts/workbuddy-product.json/switch-desktop' + suffix,
                                            json={'product': dest})
                    self.assertEqual(resp.status_code, 409)
                    self.assertIn('版本', resp.json()['detail'])
                    self.assertNotIn('a.b.c', resp.text)
        self.audit.assert_not_called()

    def test_source_refresh_returns_conflict_before_desktop_access(self) -> None:
        path = self.auth_dir / 'workbuddy-refresh.json'
        path.write_text(json.dumps(_account()), encoding='utf8')
        with filelock.refresh_lock(path), \
             mock.patch.object(desktopswitch, '_action_paths', side_effect=AssertionError):
            resp = self.client.post('/api/accounts/workbuddy-refresh.json/switch-desktop', json={})
            self.assertEqual(resp.status_code, 409)
            self.assertIn('续期', resp.json()['detail'])
            self.assertNotIn('a.b.c', resp.text)
        self.audit.assert_not_called()

    def test_flat_and_nested_account_global_product(self) -> None:
        nested = _account('global')
        nested['realm'] = 'global'
        flat = {**nested['account'], **nested['auth'], 'realm': 'global'}
        old = _account('global')
        old['realm'] = old['auth'].pop('realm')
        for raw in (flat, nested, old):
            (self.auth_dir / 'workbuddy-flat.json').write_text(json.dumps(raw), encoding='utf8')
            resp = self.client.post('/api/accounts/workbuddy-flat.json/switch-desktop', json={})
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertEqual(resp.json()['product'], 'global')
        self.assertTrue((self.desktop_dir / 'workbuddy-desktop-ai.info').is_file())
        self.assertFalse((self.desktop_dir / 'workbuddy-desktop.info').exists())

    def test_conflicting_realm_does_not_write_either_desktop_session(self) -> None:
        for edition, conflicting in [('cn', 'global'), ('global', 'cn')]:
            data = dict(_account(edition), realm=conflicting)
            (self.auth_dir / 'workbuddy-conflict.json').write_text(json.dumps(data), encoding='utf8')
            resp = self.client.post('/api/accounts/workbuddy-conflict.json/switch-desktop', json={})
            self.assertEqual(resp.status_code, 400)
            self.assertNotIn('a.b.c', resp.text)
            self.assertFalse((self.desktop_dir / 'workbuddy-desktop-ai.info').exists())
            self.assertFalse((self.desktop_dir / 'workbuddy-desktop.info').exists())

    def test_restore_conflict_retains_backup_and_current_session(self) -> None:
        def route(uid: str) -> str:
            return f'/api/accounts/workbuddy-{uid}.json/switch-desktop'

        for uid in ('first', 'second', 'third'):
            raw = _account()
            raw['account']['uid'] = uid
            (self.auth_dir / f'workbuddy-{uid}.json').write_text(json.dumps(raw), encoding='utf8')
            self.assertEqual(self.client.post(route(uid), json={}).status_code, 200)
        current = self.desktop_dir / 'workbuddy-desktop.info'
        backup = desktopswitch._restore_path(current)
        unchanged = (current.read_bytes(), backup.read_bytes())
        for file, body in (('second', {'product': 'cn'}),
                           ('third', {'product': 'cn', 'current_uid': 'second'})):
            resp = self.client.post(route(file) + '/restore', json=body)
            self.assertEqual(resp.status_code, 409)
            self.assertIn('已变化', resp.json()['detail'])
            self.assertEqual((current.read_bytes(), backup.read_bytes()), unchanged)
        # 旧客户端未携带 current_uid 时，账号文件与当前 uid 一致仍可恢复。
        resp = self.client.post(route('third') + '/restore', json={'product': 'cn'})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['uid'], 'first')
        self.assertFalse(backup.exists())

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

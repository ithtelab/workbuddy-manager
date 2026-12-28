"""桌面切换在"所有部署/安装入口"都可选开启（默认关闭）。

覆盖：
  · docker-compose.yml 与 docker-compose.full.yml 都有 /host-workbuddy-auth 挂载，
    且都用 ${WB_DESKTOP_AUTH_HOST:-/dev/null}（默认关闭）；
  · .env.example 有 WB_DESKTOP_AUTH_HOST / WB_DESKTOP_AUTH_DIR 模板说明（默认注释）；
  · Windows 图形安装器有勾选项 + EnvConfig.WriteDesktopAuthDir；
  · README / deploy README 说明了各入口的开启方式。

静态检查：这些是部署期文件，不能在单测里真的起容器/装系统；但"每个入口都接上了"
必须钉住，否则发版漏带某一条路径，用户按文档操作会无效。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

_ROOT = Path(__file__).resolve().parents[2]


def _text(rel: str) -> str:
    return (_ROOT / rel).read_text(encoding='utf-8')


class AllEntrypointsDesktopSwitchTest(unittest.TestCase):
    def test_auto_setup_script_exists(self) -> None:
        """一键脚本：检测系统自动写 WB_DESKTOP_AUTH_HOST/DIR，默认关闭。"""
        p = _ROOT / 'deploy' / 'enable-desktop-switch.sh'
        self.assertTrue(p.is_file())
        src = p.read_text(encoding='utf-8')
        self.assertIn('uname -s', src)
        self.assertIn('SUDO_USER', src)
        self.assertIn('WB_DESKTOP_AUTH_HOST', src)
        self.assertIn('WB_DESKTOP_AUTH_DIR', src)
        self.assertIn('--disable', src)
        self.assertIn('--path', src)
        # 老路径 + 新路径（5.13+ ~/.workbuddy/auth）
        self.assertIn('Library/Application Support/CodeBuddyExtension', src)
        self.assertIn('AppData/Local', src)
        self.assertIn('.local/share/CodeBuddyExtension', src)
        self.assertIn('.workbuddy/auth', src)
        self.assertIn('WB_DESKTOP_NEW_AUTH_HOST', src)
        self.assertIn('WB_DESKTOP_NEW_AUTH_GLOBAL_HOST', src)

    def test_enable_disable_desktop_script(self) -> None:
        """无 getent 的主机上，单独安装国际版也能启用。所有目录和配置都在临时目录中。"""
        bash = shutil.which('bash')
        if os.name == 'nt':
            bash = shutil.which('bash', path=str(Path(os.environ.get('ProgramFiles', '')) / 'Git/bin'))
        if not bash:
            self.skipTest('未安装 Bash')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _ROOT / 'deploy' / 'enable-desktop-switch.sh'
            shutil.copyfile(script, root / 'setup.sh')
            envfile = root / '.env'
            home = root / 'Test User'
            home.mkdir()
            envfile.write_text('KEEP=sample\n# WB_DESKTOP_AUTH_DIR=example\n', encoding='utf8')

            def run(*args: str, code: int = 0) -> None:
                result = subprocess.run(
                    [bash, '--noprofile', '--norc', '-c', '''
                    uname() { echo Linux; }
                    getent() { return 127; }
                    unset SUDO_USER
                    export HOME="$PWD/Test User" ENV_FILE="$PWD/.env"
                    source ./setup.sh "$@"
                    ''', 'desktop-test', *args], cwd=root, capture_output=True, timeout=15,
                    env={k: v for k, v in os.environ.items() if k.upper() in
                         ('PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'TMPDIR')},
                )
                self.assertEqual(result.returncode, code, result.stderr.decode('utf8', 'replace'))

            original = envfile.read_bytes()
            run(code=1)
            self.assertEqual(envfile.read_bytes(), original)
            (home / '.workbuddy-ai/auth').mkdir(parents=True)
            run()
            enabled = envfile.read_text(encoding='utf8')
            self.assertIn('WB_DESKTOP_NEW_AUTH_GLOBAL_HOST=', enabled)
            self.assertIn('WB_DESKTOP_CONFIG_DIR=', enabled)
            self.assertNotIn('WB_DESKTOP_NEW_AUTH_HOST=', enabled)
            self.assertNotIn('\nWB_DESKTOP_AUTH_DIR=', enabled)
            run()
            run('--path', 'bad\nOTHER=1', code=2)
            self.assertEqual(envfile.read_text(encoding='utf8'), enabled)
            (home / '.workbuddy/auth').mkdir(parents=True)
            (home / '.local/share/CodeBuddyExtension/Data/Public/auth').mkdir(parents=True)
            run()
            enabled = envfile.read_text(encoding='utf8')
            self.assertIn('WB_DESKTOP_NEW_AUTH_HOST=', enabled)
            self.assertIn('\nWB_DESKTOP_AUTH_DIR=', enabled)
            self.assertIn('WB_DESKTOP_AUTH_HOST=', enabled)
            other = root / 'other-user'
            legacy = other / 'legacy'
            legacy.mkdir(parents=True)
            run('--path', legacy.as_posix())
            manual = envfile.read_text(encoding='utf8')
            self.assertIn(f'WB_DESKTOP_AUTH_DIR={legacy.as_posix()}', manual)
            self.assertNotIn('WB_DESKTOP_CONFIG_DIR=', manual)
            self.assertNotIn('WB_DESKTOP_NEW_AUTH', manual)
            global_dir = other / '.workbuddy-ai/auth'
            global_dir.mkdir(parents=True)
            run('--path', global_dir.as_posix())
            manual = envfile.read_text(encoding='utf8')
            self.assertIn(f'WB_DESKTOP_CONFIG_DIR={other.as_posix()}', manual)
            self.assertIn(f'WB_DESKTOP_NEW_AUTH_GLOBAL_HOST={global_dir.as_posix()}', manual)
            self.assertNotIn('\nWB_DESKTOP_AUTH_DIR=', manual)
            self.assertNotIn('WB_DESKTOP_NEW_AUTH_HOST=', manual)
            with envfile.open('a', encoding='utf8') as fh:
                fh.write('export WB_DESKTOP_MOUNT_DIR = /example\n')
            run('--disable')
            self.assertEqual(envfile.read_text(encoding='utf8'), 'KEEP=sample\n# WB_DESKTOP_AUTH_DIR=example\n')
            self.assertFalse(list(root.glob('.env.wb-desktop.*')))

    def test_composes_are_valid_yaml(self) -> None:
        """挂载行缩进必须合法——曾出现 7 空格导致 compose 解析失败。"""
        try:
            import yaml
        except ImportError:
            self.skipTest('PyYAML 未安装')
        for rel in ('docker-compose.yml', 'docker-compose.full.yml'):
            with self.subTest(rel=rel):
                data = yaml.safe_load(_text(rel))
                self.assertIn('workbuddy-manager', data.get('services', {}))

    def test_both_composes_mount_auth(self) -> None:
        for rel in ('docker-compose.yml', 'docker-compose.full.yml'):
            src = _text(rel)
            self.assertIn('${WB_DESKTOP_AUTH_HOST:-/dev/null}', src, rel)
            self.assertIn('/host-workbuddy-auth', src, rel)
            # 5.13+ 新路径也必须挂（新 CN + new global）
            self.assertIn('${WB_DESKTOP_NEW_AUTH_HOST:-/dev/null}', src, rel)
            self.assertIn('${WB_DESKTOP_NEW_AUTH_GLOBAL_HOST:-/dev/null}', src, rel)
            self.assertIn('/app/.workbuddy/auth', src, rel)
            # 三条平台路径注释至少出现两条（Docker 单容器有完整三条）
            self.assertIn('CodeBuddyExtension', src, rel)

    def test_env_example_has_templates(self) -> None:
        src = _text('.env.example')
        self.assertIn('# WB_DESKTOP_AUTH_HOST=', src)  # 注释掉 = 默认关闭
        self.assertIn('# WB_DESKTOP_AUTH_DIR=', src)
        self.assertIn('/host-workbuddy-auth', src)

    def test_windows_installer_has_checkbox(self) -> None:
        src = _text('windows/launcher/src/InstallerForm.cs')
        self.assertIn('_chkDesktopSwitch', src)
        self.assertIn('启用 WorkBuddy 桌面端账号切换', src)
        self.assertIn('_chkDesktopSwitch.Checked = false', src)  # 默认不勾
        self.assertIn('bool enableDesktopSwitch = _chkDesktopSwitch.Checked;', src)
        guard = src.index('if (enableDesktopSwitch)')
        self.assertGreater(src.index('EnvConfig.WriteDesktopAuthDir('), guard)
        self.assertGreater(src.index('Environment.SpecialFolder.UserProfile'), guard)
        self.assertGreater(src.index('Environment.SpecialFolder.LocalApplicationData'), guard)

    def test_windows_envconfig_has_writer(self) -> None:
        src = _text('windows/launcher/src/EnvConfig.cs')
        self.assertIn('WriteDesktopAuthDir', src)
        self.assertIn('WB_DESKTOP_AUTH_DIR=', src)
        self.assertIn('WB_DESKTOP_CONFIG_DIR=', src)
        self.assertIn('Path.Combine(profile, ".workbuddy", "auth")', src)
        self.assertIn('Path.Combine(profile, ".workbuddy-ai", "auth")', src)
        self.assertIn('DesktopPathLine.Match', src)
        self.assertIn('IsLocalDesktopRoot', src)
        self.assertIn('DefaultDesktopAuthDir', src)
        self.assertIn('CodeBuddyExtension', src)

    def test_readmes_document_entrypoints(self) -> None:
        readme = _text('README.md')
        self.assertIn('/host-workbuddy-auth', readme)
        deploy = _text('deploy/README.md')
        self.assertIn('WB_DESKTOP_AUTH_HOST', deploy)
        self.assertIn('WB_DESKTOP_AUTH_DIR', deploy)


if __name__ == '__main__':
    unittest.main()

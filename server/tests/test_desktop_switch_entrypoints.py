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

import sys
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
        self.assertIn('WriteDesktopAuthDir', src)

    def test_windows_envconfig_has_writer(self) -> None:
        src = _text('windows/launcher/src/EnvConfig.cs')
        self.assertIn('WriteDesktopAuthDir', src)
        self.assertIn('WB_DESKTOP_AUTH_DIR=', src)
        self.assertIn('DefaultDesktopAuthDir', src)
        self.assertIn('CodeBuddyExtension', src)

    def test_readmes_document_entrypoints(self) -> None:
        readme = _text('README.md')
        self.assertIn('/host-workbuddy-auth', readme)
        deploy = _text('deploy/README.md')
        self.assertIn('WB_DESKTOP_AUTH_HOST', deploy)
        self.assertIn('WB_DESKTOP_AUTH_DIR', deploy)

    def test_doc_lists_all_entrypoints(self) -> None:
        doc = _text('docs/fork-desktop-switch.md')
        for marker in ('deploy/install.sh', 'docker-compose.yml',
                       'docker-compose.full.yml', 'InstallerForm.cs',
                       'windows/prepare.ps1'):
            self.assertIn(marker, doc)


if __name__ == '__main__':
    unittest.main()

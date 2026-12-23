"""install.sh 的桌面端账号切换安装逻辑（fork 新增）。

钉住：
  · 有 --enable/--skip-desktop-switch 与 WBM_DESKTOP_SWITCH 开关；
  · 检测系统算出各平台 auth 路径（Darwin / Linux / Windows shell）；
  · 启用时把 WB_DESKTOP_AUTH_DIR 幂等写进 .env；
  · 放宽 systemd 的 ProtectHome 并用 ReadWritePaths 精确放行；
  · 给服务账号加 ACL 权限（不破坏桌面端自己的访问）；
  · 未启用时不动这些配置（默认安全）。

这些是静态检查：install.sh 是给 root 在目标机上跑的，不能在单测里真跑；
但"新逻辑确实在脚本里、且关键片段齐全"必须钉住，否则发版时容易漏带。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

_ROOT = Path(__file__).resolve().parents[2]
_INSTALL = _ROOT / 'deploy' / 'install.sh'


class InstallDesktopSwitchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.src = _INSTALL.read_text(encoding='utf-8')

    def test_switches_declared(self) -> None:
        self.assertIn('--enable-desktop-switch', self.src)
        self.assertIn('--skip-desktop-switch', self.src)
        self.assertIn('WBM_DESKTOP_SWITCH', self.src)
        # 默认关闭
        self.assertIn('DESKTOP_SWITCH="${WBM_DESKTOP_SWITCH:-0}"', self.src)

    def test_platform_detection(self) -> None:
        self.assertIn('uname -s', self.src)
        self.assertIn('Darwin)', self.src)
        self.assertIn('Linux)', self.src)
        self.assertIn('MINGW*', self.src)
        # 三条平台的权威路径后缀
        self.assertIn('Library/Application Support/CodeBuddyExtension/Data/Public/auth', self.src)
        self.assertIn('.local/share/CodeBuddyExtension/Data/Public/auth', self.src)
        self.assertIn('AppData/Local', self.src)

    def test_uses_invoking_user_home_not_root(self) -> None:
        """桌面端属于 sudo 调用者，不能用 root 的 $HOME 探测。"""
        self.assertIn('SUDO_USER', self.src)
        self.assertIn('getent passwd', self.src)
        self.assertIn('_DESKTOP_HOME', self.src)
        self.assertIn('${_DESKTOP_HOME}/Library/Application Support', self.src)
        self.assertIn('${_DESKTOP_HOME}/.local/share', self.src)

    def test_env_written_idempotently(self) -> None:
        self.assertIn('WB_DESKTOP_AUTH_DIR=', self.src)
        self.assertIn("grep -q '^WB_DESKTOP_AUTH_DIR='", self.src)  # 幂等替换
        self.assertIn('>> "${APP_DIR}/.env"', self.src)  # 没有则追加
        self.assertIn('[ -f "${APP_DIR}/.env" ] || touch', self.src)  # 原地安装兜底

    def test_systemd_relaxed(self) -> None:
        self.assertIn('ProtectHome=read-only', self.src)
        self.assertIn('ReadWritePaths=', self.src)
        # 必须判断目录存在才启用
        self.assertIn('[ -d "$DESKTOP_AUTH_DIR" ]', self.src)

    def test_acl_for_service_user(self) -> None:
        self.assertIn('setfacl', self.src)
        self.assertIn('u:${RUN_USER}:rwx', self.src)
        # 没有 setfacl 时给可照做的提示，而不是静默
        self.assertIn('宿主没有 setfacl', self.src)

    def test_help_mentions_switch(self) -> None:
        # 帮助只 sed 前 18 行，用法说明必须在其中
        head = '\n'.join(self.src.split('\n')[:18])
        self.assertIn('--enable-desktop-switch', head)


if __name__ == '__main__':
    unittest.main()

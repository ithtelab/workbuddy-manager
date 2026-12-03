"""每日任务按版本显示（#511）与「只保留面板」不关活跃上报（#513）的界面守卫。"""
from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COMPONENT = ROOT / 'web' / 'components' / 'common' / 'accounts' / 'RefreshPlanCard.tsx'


class DailyTasksRealmUiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.src = COMPONENT.read_text(encoding='utf-8')

    def test_component_follows_current_realm(self) -> None:
        self.assertIn("from '@/lib/realm-context'", self.src)
        self.assertIn('useRealm()', self.src)
        # 国内版专属任务（签到 / 旅行 / 开学季 / 夜猫 / 面板原生任务）必须被 realm 守卫。
        self.assertGreaterEqual(self.src.count("realm === 'cn'"), 4)
        # 国际版视图要有明确说明，而不是一片空白。
        self.assertIn("realm === 'global'", self.src)
        self.assertIn('tasks.globalNoTasks', self.src)
        self.assertIn('tasks.globalKeepalive', self.src)

    def test_activity_off_warning_is_visible(self) -> None:
        # #513：活跃上报被关闭时，面板没有等价任务，必须显式提示后果。
        self.assertIn('tasks.activityOffTitle', self.src)
        self.assertIn('tasks.activityOffDesc', self.src)
        self.assertIn("sched.upstream.activity === false", self.src)


if __name__ == '__main__':
    unittest.main()

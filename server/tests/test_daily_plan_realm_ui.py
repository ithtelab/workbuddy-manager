"""每日任务按版本显示与「只保留面板」不关活跃上报的界面守卫。

2026-12-16 起国际版支持每日签到：签到行对 CN / global 都显示，冲突提示也对
两边显示；旅行 / 开学季 / 夜猫 / 面板领奖等仍只对国内版显示。
"""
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
        # 仍为国内版专属的任务（旅行 / 开学季 / 夜猫 / 面板领奖等）必须被 realm 守卫。
        self.assertGreaterEqual(self.src.count("realm === 'cn'"), 3)
        # 签到不再被 realm 守卫：checked={checkinEnabled} 前面不能出现 realm === 'cn'。
        idx = self.src.index('checked={checkinEnabled}')
        self.assertNotIn("realm === 'cn'", self.src[max(0, idx - 260):idx],
                         '国际版视图也必须显示每日签到行')
        # 国际版视图要有明确说明，而不是一片空白。
        self.assertIn("realm === 'global'", self.src)
        self.assertIn('tasks.globalNoTasks', self.src)
        self.assertIn('tasks.globalKeepalive', self.src)
        # 签到归属冲突提示同样适用于国际版（两套调度都已支持国际版签到）。
        conflict_idx = self.src.index('sched.conflicts.length > 0')
        self.assertNotIn("realm === 'cn'", self.src[max(0, conflict_idx - 80):conflict_idx])

    def test_activity_off_warning_is_visible(self) -> None:
        # #513：活跃上报被关闭时，面板没有等价任务，必须显式提示后果。
        self.assertIn('tasks.activityOffTitle', self.src)
        self.assertIn('tasks.activityOffDesc', self.src)
        self.assertIn("sched.upstream.activity === false", self.src)


if __name__ == '__main__':
    unittest.main()

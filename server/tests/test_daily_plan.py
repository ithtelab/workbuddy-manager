"""每日任务计划（签到 / 领奖 / 做任务）的调度与配置。

需求：把管理端的「一键签到 / 一键领奖 / 做任务」做成每天到点的计划任务。
这里钉住几件事：

  1. 配置存 db（`daily_tasks_plan`），脏值要能收敛；**三个任务默认全关**
     （full 会伪造活跃上报，绝不能默认开）。
  2. `set_plan` 校验类型/范围，且**保留 `last_run`**（改时刻不该导致当天重跑）。
  3. 到点判定：未启用 / 整点没对上 / **这一小时已跑过** → 不跑。
  4. 分发：checkin → `accounts.checkin_all`；claim/full → `taskrun.start_async`。
  5. 手动「立即执行」也记「本小时已跑」，避免刚跑完到点又跑一次。
"""
from __future__ import annotations

import asyncio
import datetime
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server.routers import accounts as accounts_router  # noqa: E402
from server.services import dailyplan  # noqa: E402


def _ts(y: int, m: int, d: int, h: int) -> int:
    return int(datetime.datetime(y, m, d, h).timestamp())


class _Store:
    def __init__(self, initial: dict | None = None) -> None:
        self.store: dict = dict(initial or {})

    def get_setting(self, key: str, default=None):
        return self.store.get(key, default)

    def set_setting(self, key: str, value) -> None:
        self.store[key] = value


def _patch_db(initial: dict | None = None):
    store = _Store(initial)
    return mock.patch.multiple(dailyplan.db, get_setting=store.get_setting,
                               set_setting=store.set_setting), store


def _body(checkin=(False, 9), claim=(False, 10), full=(False, 10),
          compensation=(False, 10)) -> dict:
    # 四个任务默认全关（compensation 也一样：日常自动由上游活跃上报负责，
    # 面板这条主打「立即执行」手动补一次 —— 见 dailyplan._DEFAULTS 的注释）。
    return {
        'checkin': {'enabled': checkin[0], 'hour': checkin[1]},
        'claim': {'enabled': claim[0], 'hour': claim[1]},
        'full': {'enabled': full[0], 'hour': full[1]},
        'compensation': {'enabled': compensation[0], 'hour': compensation[1]},
    }


class PlanConfigTest(unittest.TestCase):
    def test_defaults(self) -> None:
        """四个任务默认全关——尤其 full（伪造活跃上报）绝不能默认开。

        compensation（领取活动补偿）也默认关，尽管它本身很安全：**上游的活跃上报
        每天已经在领同一笔**，面板这条是「马上领一次」的手动兜底（公告带截止日期），
        默认开只会让每个账号每天多一次注定「无可领」的写请求。
        """
        patcher, _ = _patch_db()
        with patcher:
            plan = dailyplan.get_plan()
        for task in dailyplan.TASKS:
            self.assertFalse(plan[task]['enabled'], f'{task} 不该默认开')
        self.assertEqual(plan['claim']['hour'], 10)
        self.assertEqual(plan['compensation']['hour'], 10)

    def test_corrupt_values_are_normalised(self) -> None:
        patcher, _ = _patch_db({'daily_tasks_plan': {
            'checkin': {'enabled': 'yes', 'hour': 99},
            'claim': 'not-a-dict',
            'full': {'enabled': True, 'hour': 25},
            'compensation': {'enabled': 'yes', 'hour': -1},
        }})
        with patcher:
            plan = dailyplan.get_plan()
        self.assertFalse(plan['compensation']['enabled'], '非法值应回落到默认（关）')
        self.assertEqual(plan['compensation']['hour'], 10)
        self.assertFalse(plan['checkin']['enabled'])
        self.assertEqual(plan['checkin']['hour'], 9)
        self.assertEqual(plan['claim']['hour'], 10)
        self.assertFalse(plan['full']['enabled'], '损坏的计划不得在未指定的时刻启动写入')
        self.assertEqual(plan['full']['hour'], 10, '越界小时应用默认值兜底')

    def test_set_plan_validates_types(self) -> None:
        patcher, _ = _patch_db()
        with patcher:
            for bad in ({'checkin': {'enabled': 1, 'hour': 9},
                         'claim': {'enabled': False, 'hour': 10},
                         'full': {'enabled': False, 'hour': 10},
                         'compensation': {'enabled': False, 'hour': 10}},
                        'nope'):
                with self.subTest(bad=bad), self.assertRaises(TypeError):
                    dailyplan.set_plan(bad)

    def test_set_plan_validates_range(self) -> None:
        patcher, _ = _patch_db()
        with patcher:
            with self.assertRaises(ValueError):
                dailyplan.set_plan(_body(checkin=(True, 24)))

    def test_set_plan_preserves_last_run(self) -> None:
        patcher, _ = _patch_db()
        with patcher:
            dailyplan.mark_ran('claim', now=_ts(2026, 10, 13, 10))
            plan = dailyplan.set_plan(_body(claim=(True, 11)))
        self.assertEqual(plan['claim']['last_run'], '2026-10-13-10')


class IsDueTest(unittest.TestCase):
    def _plan(self, **kw) -> dict:
        base = {'checkin': {'enabled': False, 'hour': 9, 'last_run': ''},
                'claim': {'enabled': True, 'hour': 10, 'last_run': ''},
                'full': {'enabled': False, 'hour': 10, 'last_run': ''}}
        base.update(kw)
        return base

    def test_disabled_never_due(self) -> None:
        self.assertFalse(dailyplan.is_due('checkin', self._plan(), now=_ts(2026, 10, 13, 9)))

    def test_only_at_configured_hour(self) -> None:
        p = self._plan()
        self.assertFalse(dailyplan.is_due('claim', p, now=_ts(2026, 10, 13, 9)))
        self.assertTrue(dailyplan.is_due('claim', p, now=_ts(2026, 10, 13, 10)))

    def test_same_hour_does_not_rerun(self) -> None:
        """同一小时已经跑过就不该再跑（巡检是每分钟一跳，否则会跑 60 次）。"""
        p = self._plan(claim={'enabled': True, 'hour': 10, 'last_run': '2026-10-13-10'})
        self.assertFalse(dailyplan.is_due('claim', p, now=_ts(2026, 10, 13, 10)))

    def test_next_day_runs_again(self) -> None:
        p = self._plan(claim={'enabled': True, 'hour': 10, 'last_run': '2026-10-13-10'})
        self.assertTrue(dailyplan.is_due('claim', p, now=_ts(2026, 10, 14, 10)))


class TaskGroupsTest(unittest.TestCase):
    """定时任务的分组遍历：跳过只做转发的分组、按目录去重（issue #274）。"""

    def test_skips_groups_without_auth_dir_and_dedupes(self) -> None:
        groups = [
            {'id': None, 'name': '默认', 'auth_dir': '/tmp/x', 'is_default': True},
            {'id': 1, 'name': '空目录', 'auth_dir': '', 'is_default': False},
            {'id': 2, 'name': '同一目录', 'auth_dir': '/tmp/x', 'is_default': False},
            {'id': 4, 'name': '停用', 'auth_dir': '/tmp/y', 'enabled': False},
            {'id': 5, 'name': '非法标记', 'auth_dir': '/tmp/z', 'enabled': 'false'},
            {'id': 3, 'name': 'B', 'auth_dir': '/tmp/y', 'is_default': False},
        ]
        with mock.patch.object(dailyplan.upstreamsvc, 'list_upstreams',
                               lambda **kw: groups):
            out = dailyplan._task_groups()
        self.assertEqual([g['name'] for g in out], ['默认', 'B'])


class RunTaskTest(unittest.TestCase):
    def setUp(self):
        self.lookup = self.enterContext(mock.patch.object(
            dailyplan.upstreamsvc, 'get_upstream', return_value=self._groups()[1]))

    def _groups(self):
        return [
            {'id': None, 'name': '默认上游', 'auth_dir': '/tmp/a', 'is_default': True},
            {'id': 7, 'name': '分组B', 'auth_dir': '/tmp/b', 'is_default': False, 'enabled': True},
        ]

    def test_checkin_dispatches_to_checkin_all(self) -> None:
        seen: list = []

        async def fake(upstream_id=None, user=None):
            seen.append(upstream_id)
            return {'total': 3, 'succeeded': 3, 'already': 1}
        with mock.patch.object(dailyplan, '_task_groups', self._groups), \
             mock.patch.object(accounts_router, 'checkin_all', fake):
            ok, msg = asyncio.run(dailyplan.run_task('checkin'))
        self.assertTrue(ok)
        self.assertIn('6/6', msg, '两个分组各 3 个 → 合计 6/6')
        self.assertEqual(seen, [None, 7], '两个分组都要签到（issue #274）')
        self.assertIn('组B', msg, '多分组时结果里要能看出各组情况')

    def test_claim_and_full_dispatch_to_taskrun(self) -> None:
        calls: list = []

        async def fake_start(mode, target='ALL', auth_dir=None, group_name='', current=None):
            self.assertTrue(current())
            calls.append((mode, target, str(auth_dir), group_name))
            return True, 'started'

        async def fake_wait():
            return True, '已完成'

        with mock.patch.object(dailyplan, '_task_groups', self._groups), \
             mock.patch.object(dailyplan.taskrun, 'start_async', fake_start), \
             mock.patch.object(dailyplan.taskrun, 'wait_result', fake_wait):
            self.assertTrue(asyncio.run(dailyplan.run_task('claim'))[0])
            self.assertTrue(asyncio.run(dailyplan.run_task('full'))[0])
        self.assertEqual(calls, [
            ('claim', 'ALL', '/tmp/a', '默认上游'),
            ('claim', 'ALL', '/tmp/b', '分组B'),
            ('full', 'ALL', '/tmp/a', '默认上游'),
            ('full', 'ALL', '/tmp/b', '分组B'),
        ])

    def test_disabled_or_replaced_group_cannot_run_after_queue_delay(self):
        for replacement in [None, {'enabled': False}, {'enabled': True, 'auth_dir': '/tmp/new'}]:
            self.lookup.return_value = replacement
            with self.subTest(replacement=replacement), \
                    mock.patch.object(dailyplan, '_task_groups', return_value=self._groups()[1:]), \
                    mock.patch.object(dailyplan.taskrun, 'start_async') as start, \
                    mock.patch.object(accounts_router, 'checkin_all') as checkin, \
                    mock.patch.object(accounts_router, 'claim_compensation_all') as compensation:
                for task in dailyplan.TASKS:
                    ok, message = asyncio.run(dailyplan.run_task(task))
                    self.assertFalse(ok)
                    self.assertIn('已跳过', message)
                start.assert_not_called()
                checkin.assert_not_called()
                compensation.assert_not_called()

    def test_disabled_scheduled_full_never_runs(self):
        for value in ({}, {'enabled': 'false', 'hour': 10}, {'enabled': True},
                      {'enabled': 1, 'hour': 10}, {'enabled': True, 'hour': 99}):
            patch, _ = _patch_db({'daily_tasks_plan': {'full': value}})
            with self.subTest(value=value), patch, dailyplan.taskpacing.scheduled_execution(), \
                    mock.patch.object(dailyplan, '_task_groups', return_value=self._groups()[:1]), \
                    mock.patch.object(dailyplan.taskrun, 'start_async') as start:
                self.assertFalse(asyncio.run(dailyplan.run_task('full'))[0])
                start.assert_not_called()

    def test_group_result_is_taken_from_its_own_job(self):
        with mock.patch.object(dailyplan, '_task_groups', self._groups), \
             mock.patch.object(dailyplan.taskrun, 'start_async', return_value=(True, 'started')), \
             mock.patch.object(dailyplan.taskrun, 'wait_result',
                               side_effect=[(False, '执行超时'), (True, '已完成')]):
            ok, message = asyncio.run(dailyplan.run_task('claim'))
        self.assertFalse(ok)
        self.assertIn('默认上游：执行超时', message)
        self.assertIn('分组B：已完成', message)

    def test_hour_change_keeps_later_group_but_disabling_cancels_it(self):
        patch, store = _patch_db({'daily_tasks_plan': _body(claim=(True, 10))})
        async def finished():
            dailyplan.set_plan(_body(claim=(enabled, 11)))
            return True, '已完成'

        with patch, dailyplan.taskpacing.scheduled_execution(), \
             mock.patch.object(dailyplan, '_task_groups', self._groups), \
             mock.patch.object(dailyplan.taskpacing.AccountPacer, 'wait'), \
             mock.patch.object(dailyplan.taskrun, 'start_async', return_value=(True, 'started')) as start, \
             mock.patch.object(dailyplan.taskrun, 'wait_result', finished):
            for enabled in (True, False):
                with self.subTest(enabled=enabled):
                    store.set_setting('daily_tasks_plan', _body(claim=(True, 10)))
                    start.reset_mock()
                    ok, message = asyncio.run(dailyplan.run_task('claim'))
                    self.assertEqual(ok, enabled)
                    self.assertEqual('分组B：已跳过' in message, not enabled)
                    self.assertEqual(start.await_count, 2 if enabled else 1)

    def test_manual_stop_does_not_launch_later_groups(self):
        with mock.patch.object(dailyplan, '_task_groups', self._groups), \
             mock.patch.object(dailyplan.taskrun, 'start_async', return_value=(True, 'started')) as start, \
             mock.patch.object(dailyplan.taskrun, 'wait_result', side_effect=dailyplan.taskrun.TaskStopped):
            ok, message = asyncio.run(dailyplan.run_task('claim'))
        self.assertFalse(ok)
        self.assertIn('已停止', message)
        start.assert_awaited_once()

    def test_unknown_task_rejected(self) -> None:
        with self.assertRaises(ValueError):
            asyncio.run(dailyplan.run_task('nope'))


class RunNowEndpointTest(unittest.TestCase):
    """「立即执行」：跑对应任务，并把本小时标记为已跑。"""

    def test_run_now_marks_ran(self) -> None:
        seen: dict = {}

        async def fake_run(task):
            seen['task'] = task
            return True, 'ok'

        def fake_mark(task, now=None):
            seen['marked'] = task
            return {'checkin': {'enabled': True, 'hour': 9, 'last_run': 'x'},
                    'claim': {}, 'full': {}}

        with mock.patch.object(accounts_router.dailyplan, 'run_task', fake_run), \
             mock.patch.object(accounts_router.dailyplan, 'mark_ran', fake_mark):
            out = asyncio.run(accounts_router.run_daily_task_now(
                body={'task': 'claim'}, user={'role': 'admin'}))

        self.assertEqual(seen.get('task'), 'claim')
        self.assertEqual(seen.get('marked'), 'claim')
        self.assertTrue(out['ok'])
        self.assertEqual(out['task'], 'claim')

    def test_manual_full_requires_exact_confirmation(self):
        from fastapi import HTTPException
        with mock.patch.object(dailyplan, 'run_task', return_value=(True, 'ok')) as run, \
             mock.patch.object(dailyplan, 'mark_ran', return_value={}) as mark:
            for extra in ({}, {'confirm': False}, {'confirm': 'true'}, {'confirm': 1}):
                with self.subTest(extra=extra), self.assertRaises(HTTPException) as exc:
                    asyncio.run(accounts_router.run_daily_task_now(
                        body={'task': 'full', **extra}, user={'role': 'admin'}))
                self.assertEqual(exc.exception.status_code, 400)
            run.assert_not_called()
            mark.assert_not_called()
            asyncio.run(accounts_router.run_daily_task_now(
                body={'task': 'full', 'confirm': True}, user={'role': 'admin'}))
            run.assert_awaited_once_with('full')
            mark.assert_called_once_with('full')

    def test_bad_task_rejected(self) -> None:
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(accounts_router.run_daily_task_now(
                body={'task': 'nope'}, user={'role': 'admin'}))
        self.assertEqual(ctx.exception.status_code, 400)


if __name__ == '__main__':
    unittest.main()


class SchedulerOwnershipTest(unittest.TestCase):
    """两套调度重叠时只保留一套（issue #375）。"""

    def test_overlap_toggle_only_touches_checkin_and_compensation(self) -> None:
        patcher, _ = _patch_db()
        with patcher:
            dailyplan.set_plan(_body(checkin=(False, 9), claim=(True, 11),
                                     full=(False, 12), compensation=(False, 15)))
            plan = dailyplan.set_overlap_enabled(True)
            self.assertTrue(plan['checkin']['enabled'])
            self.assertTrue(plan['compensation']['enabled'])
            self.assertTrue(plan['claim']['enabled'], '领奖是面板独占，不能被统一开关带走')
            self.assertFalse(plan['full']['enabled'])
            self.assertEqual(plan['claim']['hour'], 11, '时刻不应被改写')
            self.assertEqual(plan['compensation']['hour'], 15)

            plan = dailyplan.set_overlap_enabled(False)
            self.assertFalse(plan['checkin']['enabled'])
            self.assertFalse(plan['compensation']['enabled'])
            self.assertTrue(plan['claim']['enabled'])

    def test_overlap_toggle_rejects_non_bool(self) -> None:
        patcher, _ = _patch_db()
        with patcher, self.assertRaises(TypeError):
            dailyplan.set_overlap_enabled('false')  # type: ignore[arg-type]

    def test_conflicts_are_reported(self) -> None:
        patcher, _ = _patch_db({'daily_tasks_plan': _body(
            checkin=(True, 9), compensation=(True, 10))})
        with patcher, mock.patch.object(
                accounts_router.wb2api, 'load_upstream_config',
                return_value={'available': True,
                              'schedule': {'checkin_enabled': True,
                                           'activity_enabled': True}}):
            status = accounts_router._task_scheduler_status()
        # 补偿重叠是幂等兜底，不再算冲突：为它关 activity 会停掉国际版每日积分
        # 与国内版成长奖励（issue #513）。
        self.assertEqual(status['conflicts'], ['checkin'])
        self.assertTrue(status['upstream']['available'])

    def test_upstream_unavailable_is_not_a_crash(self) -> None:
        patcher, _ = _patch_db({'daily_tasks_plan': _body(checkin=(True, 9))})
        with patcher, mock.patch.object(
                accounts_router.wb2api, 'load_upstream_config',
                side_effect=RuntimeError('docker down')):
            status = accounts_router._task_scheduler_status()
        self.assertFalse(status['upstream']['available'])
        self.assertEqual(status['conflicts'], ['checkin'],
                         '上游状态未知时按默认开启 conservatively 提示冲突')


class KeepSchedulerEndpointTest(unittest.TestCase):
    """一键统一两套调度：只改重叠任务，并写上游配置（issue #375）。"""

    def test_keep_upstream_disables_only_overlap(self) -> None:
        patcher, _ = _patch_db({'daily_tasks_plan': _body(
            checkin=(True, 9), compensation=(True, 10), claim=(True, 11))})
        with patcher,                 mock.patch.object(accounts_router.security, 'audit'),                 mock.patch.object(accounts_router.wb2api, 'save_upstream_config',
                                  return_value={'available': True}) as save,                 mock.patch.object(accounts_router.wb2api, 'load_upstream_config',
                                  return_value={'available': True, 'schedule': {
                                      'checkin_enabled': False,
                                      'activity_enabled': False}}),                 mock.patch.object(accounts_router.reload, 'request_restart',
                                  return_value=True):
            out = asyncio.run(accounts_router.keep_task_scheduler(
                {'keep': 'upstream'}, user={'role': 'admin'}))
        save.assert_called_once_with({'schedule': {'checkin_enabled': True}})
        self.assertFalse(out['plan']['checkin']['enabled'])
        self.assertFalse(out['plan']['compensation']['enabled'])
        self.assertTrue(out['plan']['claim']['enabled'])

    def test_keep_panel_writes_upstream_and_enables_overlap(self) -> None:
        patcher, _ = _patch_db({'daily_tasks_plan': _body(checkin=(False, 9))})
        with patcher,                 mock.patch.object(accounts_router.security, 'audit'),                 mock.patch.object(accounts_router.wb2api, 'save_upstream_config',
                                  return_value={'available': True}) as save,                 mock.patch.object(accounts_router.wb2api, 'load_upstream_config',
                                  return_value={'available': True, 'schedule': {
                                      'activity_enabled': False}}),                 mock.patch.object(accounts_router.reload, 'request_restart',
                                  return_value=True):
            out = asyncio.run(accounts_router.keep_task_scheduler(
                {'keep': 'panel'}, user={'role': 'admin'}))
        save.assert_called_once_with({'schedule': {'checkin_enabled': False}})
        self.assertTrue(out['plan']['checkin']['enabled'])
        self.assertTrue(out['plan']['compensation']['enabled'])
        self.assertTrue(out['reload_scheduled'])

    def test_keep_upstream_already_on_does_not_restart(self) -> None:
        patcher, _ = _patch_db({'daily_tasks_plan': _body(checkin=(True, 9))})
        with patcher,                 mock.patch.object(accounts_router.security, 'audit'),                 mock.patch.object(accounts_router.wb2api, 'save_upstream_config') as save,                 mock.patch.object(accounts_router.wb2api, 'load_upstream_config',
                                  return_value={'available': True, 'schedule': {
                                      'checkin_enabled': True,
                                      'activity_enabled': True}}),                 mock.patch.object(accounts_router.reload, 'request_restart') as restart:
            out = asyncio.run(accounts_router.keep_task_scheduler(
                {'keep': 'upstream'}, user={'role': 'admin'}))
        save.assert_not_called()
        restart.assert_not_called()
        self.assertIsNone(out['reload_scheduled'])
        self.assertNotIn('reload_hint', out)

    def test_bad_keep_value_is_400(self) -> None:
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(accounts_router.keep_task_scheduler(
                {'keep': 'both'}, user={'role': 'admin'}))
        self.assertEqual(ctx.exception.status_code, 400)


class ReloadPendingGuardTest(unittest.TestCase):
    """没有事件循环时 request_restart 不能留下 pending 脏状态（issue #419）。"""

    def test_no_loop_leaves_pending_clean(self) -> None:
        reload_mod = accounts_router.reload
        reload_mod._pending = False
        reload_mod._state['pending'] = False
        try:
            self.assertFalse(reload_mod.request_restart())
            self.assertFalse(reload_mod._pending)
            self.assertFalse(reload_mod._state['pending'])
        finally:
            reload_mod._pending = False
            reload_mod._state['pending'] = False

    def test_state_clears_pending_without_worker(self) -> None:
        reload_mod = accounts_router.reload
        reload_mod._pending = True
        reload_mod._state['pending'] = True
        reload_mod._worker = None
        try:
            self.assertFalse(reload_mod.state()['pending'])
            self.assertFalse(reload_mod._pending)
        finally:
            reload_mod._pending = False
            reload_mod._state['pending'] = False


class UnifiedScheduleUiTest(unittest.TestCase):
    """上游定时任务与防风控错峰已用统一的每日任务行组件整合至 RefreshPlanCard，底部高级设置独立承载全局间隔。"""

    def setUp(self) -> None:
        self.root = Path(__file__).resolve().parents[2]

    def test_upstream_tasks_use_unified_task_row_and_bottom_advanced_pacing(self) -> None:
        card = (self.root / 'web/components/common/accounts/RefreshPlanCard.tsx').read_text(encoding='utf-8')
        sched_lib = (self.root / 'web/lib/upstream-schedule.ts').read_text(encoding='utf-8')
        settings_layout = (self.root / 'web/app/(main)/settings/layout.tsx').read_text(encoding='utf-8')
        self.assertIn('function UnifiedTaskRow(', card)
        self.assertGreaterEqual(card.count('<UnifiedTaskRow'), 7,
                                '原生任务与上游任务必须统一复用同一个 UnifiedTaskRow 组件')
        self.assertNotIn('bg-background/60', card,
                         '不应在每日任务卡片内嵌套独立深色背景块造成视觉割裂')
        self.assertIn("t('tasks.advancedPacingTitle')", card,
                      '防风控随机延迟与账号间隔应作为底部独立高级设置区域')
        self.assertEqual(card.count('onClick={saveAll}'), 1,
                         '每日任务与高级设置应合并为同一个保存按钮')
        for key in ('checkin_enabled', 'travel_enabled', 'activity_enabled',
                    'keepalive_enabled', 'school_enabled', 'cat_enabled'):
            self.assertIn(key, sched_lib)
        # 多时刻不能被相邻层的「单时刻下拉」写法截断：6 个时刻字段全部走可增删控件，
        # 且不允许再出现只取第一个时刻的兜底赋值（真正的行为守卫在
        # test_upstream_schedule.py 里跑真实实现）。
        self.assertGreaterEqual(card.count('<HoursMultiSelect'), 6,
                                '每个时刻字段都必须用可增删的多时刻控件')
        self.assertNotIn('DualHoursSelect', card)
        self.assertNotIn('_hours[0] ??', card,
                         '不得只渲染/写回第一个时刻，否则多时刻排程会被静默丢弃')
        # 上报条数上限与后端 _INT_RANGES 对齐（1..50），越界值不能静默回落 5。
        self.assertIn('ACTIVITY_REPORT_COUNT_MAX = 50', sched_lib)
        self.assertIn('keepInt(source.activity_report_count', sched_lib)
        self.assertIn('ACTIVITY_REPORT_COUNT_MAX', card)
        # 两套调度的冲突横幅与一键收敛入口必须还在（task-scheduler 接口不是死代码）。
        self.assertIn('schedulerConflictTitle', card)
        self.assertIn('keepTaskScheduler', card)
        self.assertNotIn("id: 'schedule'", settings_layout,
                         '设置页不应再保留第二套可视化定时任务卡片')
        self.assertIn('tasks.upstreamMovedAction', settings_layout)
        self.assertIn("saveJson('schedule', schedText)", settings_layout,
                      '设置页高级 JSON 模式仍保留原始 schedule 段编辑能力')

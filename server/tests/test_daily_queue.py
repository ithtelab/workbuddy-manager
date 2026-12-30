"""#634 保存配置及重启期间，用临时账号文件和 SQLite 验证分账号排期。"""
import asyncio
import datetime
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

from fastapi import HTTPException

from server import config, db, upstreamsvc
from server.routers import accounts
from server.services import dailyplan, dailyqueue, pgsync, renew, taskrun, wb2api


class DailyQueueTest(unittest.IsolatedAsyncioTestCase):
    def patch(self, obj, name, *args, **kwargs):
        return self.enterContext(mock.patch.object(obj, name, *args, **kwargs))

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.patch(config, 'UPSTREAM_CONFIG', self.root / 'config.json')
        self.configure(30, 30)
        self.patch(db, '_conn', None)
        self.addCleanup(db._close_connection_locked)
        self.reopen()
        self.clock = self.patch(dailyplan, 'time', new=mock.Mock(wraps=time))
        self.start = int(datetime.datetime(2026, 12, 20, 9).timestamp())
        self.clock.time.return_value = self.start
        self.group = {'id': 7, 'name': 'group', 'enabled': True, 'auth_dir': str(self.root),
                      'base_url': 'https://invalid.example', 'api_key': 'never-persist-this'}
        self.patch(upstreamsvc, 'list_upstreams', side_effect=lambda: [self.group.copy()])
        self.patch(upstreamsvc, 'get_upstream', side_effect=lambda gid: self.group.copy()
                   if self.group.get('id') == gid else None)
        self.patch(accounts, '_merge_checkin_status', new=mock.AsyncMock())
        self.patch(accounts, '_checkin_done', return_value={})
        self.patch(db, 'checkin_done_since', return_value={})
        self.patch(db, 'add_checkin_log')
        self.checkin = self.patch(accounts, '_checkin_with_retry', return_value=(0, 'ok'))
        self.status = self.patch(accounts.tencent, 'compensation_status', return_value=(True, {'claimed': True}, ''))
        self.claim = self.patch(accounts.tencent, 'claim_compensation', return_value=('claimed', 5, 'ok'))
        for name in ('a', 'b', 'c'):
            self.account(name)
        self.enable('compensation')

    def reopen(self):
        db._close_connection_locked()
        db._conn = sqlite3.connect(self.root / 'settings.db')
        db._conn.row_factory = sqlite3.Row
        db._conn.execute('CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)')
        self.cache = {}

    def configure(self, lo, hi):
        config.UPSTREAM_CONFIG.write_text(json.dumps({'schedule': {
            'account_delay_min_seconds': lo, 'account_delay_max_seconds': hi}}))

    def account(self, name, token='secret-token', **extra):
        path = self.root / f'workbuddy-{name}.json'
        path.write_text(json.dumps({'account': {'uid': name, 'nickname': 'private-name'},
                                    'auth': {'accessToken': token, 'realm': 'cn'}, **extra}))
        return path

    def enable(self, *tasks, hour=9):
        return dailyplan.set_plan({t: {'enabled': t in tasks, 'hour': hour} for t in dailyplan.TASKS})

    async def tick(self, elapsed):
        self.clock.time.return_value = self.start + elapsed
        return await dailyplan._tick(self.cache)

    @property
    def called(self):
        return [call.args[0]['uid'] for call in self.status.await_args_list]

    def pending(self, task='compensation'):
        return db.get_setting(dailyplan._KEY).get('_queues', {}).get(task, {}).get('items', [])

    async def test_edit_and_restart_preserve_times_and_ignore_new_accounts(self):
        self.configure(10, 50)
        draw = self.patch(dailyqueue.random, 'randint', side_effect=[17, 37])
        await self.tick(0)
        self.assertEqual(self.called, ['a'])
        self.assertEqual([i['at'] - self.start for i in self.pending()], [17, 54])
        self.assertEqual(draw.call_count, 2)
        state = json.dumps(db.get_setting(dailyplan._KEY))
        for secret in ('never-persist-this', 'secret-token', 'private-name', 'workbuddy-', 'invalid.example'):
            self.assertNotIn(secret, state)

        self.configure(600, 600)
        plan = self.enable('compensation', hour=10)
        self.assertEqual(plan['compensation']['last_run'], '2026-12-20-09')
        self.assertNotIn('_queues', plan)
        self.assertNotIn('_queues', dailyplan.get_plan())
        self.account('added-after-start')
        self.reopen()
        self.assertEqual(await self.tick(16), 1)
        await self.tick(17)
        self.assertEqual(self.called, ['a', 'b'])
        self.assertEqual(await self.tick(20), 34)
        await self.tick(54)
        self.reopen()
        await self.tick(3600)
        self.assertEqual(self.called, ['a', 'b', 'c'])
        self.assertEqual(draw.call_count, 2)
        self.assertFalse(self.pending())

    async def test_interrupted_request_is_not_replayed_or_caught_up_in_a_burst(self):
        self.status.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await self.tick(0)
        self.status.side_effect = None
        self.reopen()
        await self.tick(500)
        self.assertEqual(self.called, ['a', 'b'])
        self.reopen()
        self.assertEqual(await self.tick(501), 29)
        await self.tick(530)
        self.assertEqual(self.called, ['a', 'b', 'c'])

    async def test_slow_request_crossing_hour_and_concurrent_save_keep_original_slot(self):
        async def slow(*_):
            self.clock.time.return_value += 3600
            self.enable('compensation', hour=10)
            self.configure(1, 1)
            return True, {'claimed': True}, ''
        self.status.side_effect = slow
        await self.tick(0)
        self.status.side_effect = None
        self.reopen()
        self.assertEqual(dailyplan.get_plan()['compensation']['last_run'], '2026-12-20-09')
        self.assertEqual(await self.tick(3601), 29)
        await self.tick(3630)
        self.assertEqual(await self.tick(3631), 29)
        await self.tick(3660)
        self.assertEqual(self.called, ['a', 'b', 'c'])

    async def test_pg_export_and_old_mirror_restore_do_not_replay_local_queue(self):
        await self.tick(0)
        self.enable('compensation', hour=10)
        snapshot = json.dumps(db.get_setting(dailyplan._KEY))
        exported = pgsync._filter_rows('settings', ['key', 'value'], [(dailyplan._KEY, snapshot)])[0][1]
        self.assertNotIn('items', exported)
        self.assertEqual(len(self.pending()), 2)
        await self.tick(30)
        await self.tick(60)
        for mirror in (snapshot, exported):
            restored = pgsync._filter_rows('settings', ['value', 'key'], [(mirror, dailyplan._KEY)])[0][0]
            data = json.loads(restored)
            self.assertEqual(data['_queues']['compensation'], {'stamp': '2026-12-20-09'})
            self.assertEqual(data['compensation'], {'enabled': True, 'hour': 10, 'last_run': '2026-12-20-09'})
            db.set_setting(dailyplan._KEY, data)
            self.reopen()
            await self.tick(90)
            await self.tick(3600)
            self.assertFalse(dailyplan.queued('compensation'))
            self.assertEqual(self.called, ['a', 'b', 'c'])

    async def test_disable_then_reenable_does_not_restore_cancelled_accounts(self):
        await self.tick(0)
        self.enable()
        self.assertFalse(self.pending())
        self.enable('compensation')
        self.reopen()
        await self.tick(31)
        self.enable('compensation', hour=10)
        await self.tick(3600)
        self.assertEqual(self.called, ['a'])

    async def test_manual_run_only_suppresses_its_own_hour(self):
        dailyplan.mark_ran('compensation', self.start - 3600)
        await self.tick(0)
        self.assertEqual(self.called, ['a'])
        self.enable('claim', hour=10)
        dailyplan.mark_ran('claim', self.start + 3600)
        with mock.patch.object(taskrun, 'start_async') as start:
            await self.tick(3600)
            start.assert_not_called()

    async def test_manual_run_during_gap_is_rejected_without_losing_the_queue(self):
        await self.tick(0)
        original = self.pending()
        with self.assertRaises(HTTPException) as ctx:
            await accounts.run_daily_task_now({'task': 'compensation'}, {})
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(self.pending(), original)
        await self.tick(30)
        await self.tick(60)
        self.assertEqual(self.called, ['a', 'b', 'c'])
        self.assertFalse(dailyplan.queued('compensation'))

    async def test_manual_run_started_first_excludes_same_hour_scheduler(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def hold(*_):
            entered.set()
            await release.wait()
            return True, {'claimed': True}, ''
        self.status.side_effect = hold
        manual = asyncio.create_task(accounts.run_daily_task_now({'task': 'compensation'}, {}))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await asyncio.wait_for(self.tick(0), 2)
            self.assertFalse(self.pending())
            with self.assertRaises(HTTPException) as ctx:
                await accounts.run_daily_task_now({'task': 'compensation'}, {})
            self.assertEqual(ctx.exception.status_code, 409)
        finally:
            release.set()
            await manual
        await self.tick(30)
        self.assertCountEqual(self.called, ['a', 'b', 'c'])

    async def test_unmounted_group_waits_across_restart_without_blocking_another_group(self):
        mounted = self.root / 'mounted'
        mounted.mkdir()
        (self.root / 'workbuddy-b.json').rename(mounted / 'workbuddy-b.json')
        (self.root / 'workbuddy-a.json').rename(mounted / 'workbuddy-a.json')
        first = {**self.group, 'id': 8, 'auth_dir': str(mounted)}
        self.patch(upstreamsvc, 'list_upstreams', return_value=[first, self.group])
        self.patch(upstreamsvc, 'get_upstream', side_effect={7: self.group, 8: first}.get)
        await self.tick(0)
        self.reopen()
        detached = mounted.rename(self.root / 'offline')
        await self.tick(30)
        self.assertEqual(self.called, ['a'])
        await self.tick(60)
        self.assertEqual(self.called, ['a', 'c'])
        detached.rename(mounted)
        self.assertEqual(await self.tick(61), 29)
        await self.tick(90)
        self.assertEqual(self.called, ['a', 'c', 'b'])

    async def test_first_scan_retries_when_all_directories_are_unmounted(self):
        self.group['auth_dir'] = str(self.root / 'not-mounted')
        await self.tick(0)
        self.assertEqual(dailyplan.get_plan()['compensation']['last_run'], '')
        self.group['auth_dir'] = str(self.root)
        await self.tick(60)
        self.assertEqual(self.called, ['a'])

    async def test_overlap_switch_during_status_cancels_write_and_remaining_jobs(self):
        async def status(*_):
            dailyplan.set_overlap_enabled(False)
            dailyplan.set_overlap_enabled(True)
            return True, {'claimed': False}, ''
        self.status.side_effect = status
        await self.tick(0)
        self.assertFalse(self.pending())
        self.claim.assert_not_called()

    async def test_new_day_drops_old_queue_and_honours_new_hour(self):
        await self.tick(0)
        self.enable('compensation', hour=11)
        self.reopen()
        await self.tick(86400)
        self.assertEqual(self.called, ['a'])
        self.assertFalse(self.pending())
        await self.tick(86400 + 7200)
        self.assertEqual(self.called, ['a', 'a'])

    async def test_deleted_disabled_relogged_and_skipped_accounts_do_not_run(self):
        for name in ('d', 'e', 'f'):
            self.account(name)
        await self.tick(0)
        (self.root / 'workbuddy-b.json').unlink()
        (self.root / 'workbuddy-c.json').rename(self.root / 'workbuddy-c.json.disabled')
        self.account('d', token='different-login-same-uid')
        self.account('e', skip_tasks=True)
        for elapsed in (30, 60, 90, 120, 150):
            await self.tick(elapsed)
        self.assertEqual(self.called, ['a', 'f'])

    async def test_same_uid_relogin_on_restart_is_not_the_old_target(self):
        await self.tick(0)
        self.account('b', token='fresh-login')
        self.reopen()
        await self.tick(30)
        await self.tick(60)
        self.assertEqual(self.called, ['a', 'c'])

    async def test_weight_edit_keeps_session_but_enterprise_switch_does_not(self):
        await self.tick(0)
        self.account('b', weight=50)
        path = self.account('c')
        raw = json.loads(path.read_text())
        raw['account']['enterpriseId'] = 'other'
        path.write_text(json.dumps(raw))
        await self.tick(30)
        self.reopen()
        await self.tick(60)
        self.assertEqual(self.called, ['a', 'b'])

    async def refresh_b(self):
        filename = 'workbuddy-b.json'
        auth = renew._account_payload(wb2api.read_account_file(filename, self.root), self.root)
        self.patch(renew.accountrisk, 'note_refresh_success')
        self.patch(renew.creditsvc, 'credentials_changed')
        refresh = self.patch(renew.tencent, 'refresh_token', return_value=(
            True, 'ok', {'access_token': 'rotated-token', 'refresh_token': 'rotated-refresh'}))
        self.assertTrue((await renew.refresh_and_save(filename, self.root, auth))[0])
        refresh.assert_awaited_once()

    async def test_verified_refresh_migrates_only_the_original_session(self):
        self.account('b', refreshToken='previous-refresh')
        await self.tick(0)
        before = self.pending()
        await self.refresh_b()
        after = self.pending()
        self.assertNotEqual(before[0]['target'], after[0]['target'])
        self.assertEqual(before[0]['at'], after[0]['at'])
        self.assertEqual(before[1], after[1])
        self.assertNotIn('rotated-', json.dumps(after))
        self.reopen()
        await self.tick(30)
        self.assertEqual(self.called, ['a', 'b'])
        self.assertEqual(self.status.await_args.args[0]['access_token'], 'rotated-token')

    async def test_refresh_of_a_new_login_cannot_inherit_the_old_queue(self):
        await self.tick(0)
        self.account('b', token='new-login', refreshToken='previous-refresh')
        await self.refresh_b()
        await self.tick(30)
        self.assertEqual(self.called, ['a'])

    async def test_queue_notification_failure_never_retries_successful_refresh(self):
        self.account('b', refreshToken='previous-refresh')
        self.patch(dailyplan, 'note_refresh', side_effect=OSError)
        with self.assertLogs(renew.logger, 'WARNING'):
            await self.refresh_b()
        self.assertEqual(wb2api.read_account_file('workbuddy-b.json', self.root)['auth']['accessToken'],
                         'rotated-token')

    async def test_group_redirect_and_deletion_do_not_resolve_to_other_targets(self):
        await self.tick(0)
        self.group['base_url'] = 'https://different.invalid'
        await self.tick(30)
        self.group['id'] = 8
        await self.tick(60)
        self.assertEqual(self.called, ['a'])

    async def test_checkin_login_change_while_waiting_for_status(self):
        self.enable('checkin')
        async def status(group, rows):
            if rows[0]['uid'] == 'b':
                self.account('b', token='changed-during-status')
        self.patch(accounts, '_merge_checkin_status', side_effect=status)
        await self.tick(0)
        self.enable('checkin', hour=11)
        await self.tick(30)
        await self.tick(60)
        self.assertEqual([c.args[0]['uid'] for c in self.checkin.await_args_list], ['a', 'c'])

    async def test_script_receives_only_exact_filename_and_stop_cancels_remainder(self):
        self.enable('full')
        self.account('0-global', realm='global', auth={'realm': 'global', 'accessToken': 'global-token'})
        self.patch(taskrun, '_target_paused', return_value=False)
        self.patch(taskrun, 'available', return_value=(True, ''))
        self.patch(taskrun, '_script_path', return_value=self.root / 'runner.py')
        self.enterContext(mock.patch.dict(taskrun._state, {'running': False}))
        launch = self.patch(taskrun, '_launch', return_value=(True, 'started'))
        self.patch(taskrun, 'wait_result', side_effect=[(True, 'ok'), taskrun.TaskStopped])
        await self.tick(0)
        self.reopen()
        await self.tick(30)
        await self.tick(60)
        self.assertEqual([c.args[0]['argv'][3] for c in launch.call_args_list],
                         ['workbuddy-a.json', 'workbuddy-b.json'])
        self.assertEqual([c.args[2] for c in launch.call_args_list], ['a', 'b'])
        for call in launch.call_args_list:
            self.assertEqual(call.args[0]['realm'], 'cn')
            self.assertNotIn('--account-delay-min', call.args[0]['argv'])
        self.assertFalse(self.pending('full'))

    async def test_busy_script_is_deferred_but_started_failure_is_not_retried(self):
        self.enable('claim')
        self.enterContext(mock.patch.dict(taskrun._state, {'running': True}))
        self.patch(taskrun, '_target_paused', return_value=False)
        self.patch(taskrun, 'available', return_value=(True, ''))
        self.patch(taskrun, '_script_path', return_value=self.root / 'runner.py')
        launch = self.patch(taskrun, '_launch', side_effect=[(False, 'busy'), (True, 'ok'), (True, 'ok')])
        self.patch(taskrun, 'wait_result', return_value=(False, 'failed'))
        self.assertEqual(await self.tick(0), 5)
        launch.assert_not_called()
        taskrun._state['running'] = False
        await self.tick(5)
        self.assertEqual(len(self.pending('claim')), 3)
        self.reopen()
        await self.tick(10)
        self.assertEqual(await self.tick(11), 29)
        await self.tick(40)
        self.assertEqual([c.args[2] for c in launch.call_args_list], ['a', 'a', 'b'])

    async def test_checkin_unconfirmed_is_not_success_or_an_unsupported_account(self):
        self.patch(accounts, 'checkin_all', return_value={'total': 1, 'succeeded': 1, 'unconfirmed': 2})
        ok, message = await dailyplan.run_task('checkin')
        self.assertFalse(ok)
        self.assertEqual(message, '签到 1/1 成功（2 个未确认，未提交签到）')
        self.patch(accounts, '_checkin_batch', return_value={'skipped': True, 'unconfirmed': True})
        self.assertFalse(await dailyqueue.dispatch('checkin', self.group, {}, lambda: True))

    async def test_same_hour_tasks_are_planned_before_first_request(self):
        self.enable('checkin', 'compensation')
        await self.tick(0)
        self.assertEqual(len(self.pending('checkin')), 2)
        self.assertEqual(len(self.pending()), 3)
        await self.tick(0)
        self.assertEqual(self.called, ['a'])
        self.assertEqual(await self.tick(1), 29)

    async def test_zero_gap_keeps_original_bulk_path(self):
        self.configure(0, 0)
        run = self.patch(dailyplan, 'run_task', return_value=(True, 'ok'))
        await self.tick(0)
        self.reopen()
        await self.tick(10)
        run.assert_awaited_once_with('compensation')
        self.assertFalse(self.pending())

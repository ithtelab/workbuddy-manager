"""每日代理检测只查启用线路，在临时数据库验证跨轮次行为，不接触真实代理。"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server import config, db
from server.services import proxyrefresh, proxyroutes


class ProxyRefreshTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / 'routes.json'
        self.enterContext(mock.patch.object(config, 'UPSTREAM_CONFIG', self.path))
        self.database = root / 'settings.db'
        self.enterContext(mock.patch.object(db, '_conn', self._connect()))
        db.execute('CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        self.now = 1_800_000_000
        self.enterContext(mock.patch('time.time', side_effect=lambda: self.now))
        self.probe = self.enterContext(mock.patch.object(
            proxyroutes, 'probe_url', return_value={'ok': True, 'ms': 42, 'country': 'JP',
                                                  'exit_ip': '192.0.2.11'}))
        self.one = 'http://test:dummysecret@example.invalid:8090'
        self.two = 'socks5://second.invalid:9900'
        self._write({'one': self.one})

    def _connect(self):
        conn = sqlite3.connect(self.database, check_same_thread=False)
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        return conn

    def _write(self, table):
        self.path.write_text(json.dumps({'proxies': table}), encoding='utf-8')

    async def test_default_off_invalid_booleans_and_disabled_routes_have_no_traffic(self):
        self.assertFalse(proxyrefresh.get_enabled())
        with mock.patch.object(config, 'proxy_route_enabled', side_effect=AssertionError):
            for raw in (False, 1, 'true', 'false', [], None):
                db.set_setting('proxy_probe_daily', raw)
                self.assertFalse(await proxyrefresh.run_once())
                if type(raw) is not bool:
                    with self.assertRaises(ValueError):
                        proxyrefresh.set_enabled(raw)
        self.assertTrue(proxyrefresh.set_enabled(True))
        self._write({'one': {'enabled': False, 'url': self.one},
                     '__direct__': self.two, 'x y': self.one})
        self.assertFalse(await proxyrefresh.run_once())
        self.probe.assert_not_awaited()

    async def test_manual_success_and_failure_skip_until_next_day(self):
        proxyrefresh.set_enabled(True)
        self._write({'one': self.one, 'two': self.two})
        proxyroutes.record_probe('one', {'ok': True})
        proxyroutes.record_probe('two', {'ok': False})
        self.now += 86_399
        self.assertFalse(await proxyrefresh.run_once())
        self.now += 1
        self.assertTrue(await proxyrefresh.run_once())
        self.probe.assert_awaited_once()
        self.assertEqual(self.probe.await_args.args, (self.one,))
        self.assertEqual(proxyroutes.health()['one']['country'], 'JP')

    async def test_simultaneous_ticks_failure_restart_and_fairness(self):
        proxyrefresh.set_enabled(True)
        self._write({'two': self.two, 'one': self.one, 'off': {'enabled': False, 'url': self.two}})
        raw = self.path.read_bytes()
        self.probe.return_value = {'ok': False, 'ms': 2}
        results = await asyncio.gather(*(proxyrefresh.run_once() for _ in range(12)))
        self.assertEqual(sum(results), 1)
        self.probe.assert_awaited_once()
        self.assertFalse(proxyroutes.health()['one']['ok'])
        self.assertFalse(proxyrefresh.set_enabled(False))
        # 模拟重启、手动关开和历史状态被淘汰。仍按尝试时间限速，故障线路不能抢占下一轮。
        db._conn = self._connect()
        db.set_setting('proxy_health', {})
        proxyrefresh.set_enabled(True)
        self.now += 19
        self.assertFalse(await proxyrefresh.run_once())
        self.now += 1
        self.assertTrue(await proxyrefresh.run_once())
        self.now += 86_379
        self.assertFalse(await proxyrefresh.run_once())
        self.now += 1
        self.assertTrue(await proxyrefresh.run_once())
        self.assertEqual([call.args[0] for call in self.probe.await_args_list],
                         [self.one, self.two, self.one])
        self.assertEqual(raw, self.path.read_bytes())
        self.assertNotIn('dummysecret', str(db.get_setting('proxy_probe_daily_attempts')))

    async def test_manual_inflight_protected(self):
        proxyrefresh.set_enabled(True)
        started = asyncio.Event()
        complete = asyncio.Event()

        async def pending(*args, **kwargs):
            started.set()
            await complete.wait()
            return {'ok': True, 'country': 'CN', 'exit_ip': '192.0.2.2'}

        self.probe.side_effect = pending
        manual = asyncio.create_task(proxyroutes.probe_route('one'))
        try:
            await asyncio.wait_for(started.wait(), timeout=3)
            await proxyrefresh.run_once()
            self.probe.assert_awaited_once()
        finally:
            complete.set()
            await manual
        self.assertEqual(proxyroutes.health()['one']['country'], 'CN')

    async def test_newer_manual_result_wins(self):
        proxyrefresh.set_enabled(True)

        async def replace(*args, **kwargs):
            self.probe.side_effect = None
            await proxyroutes.probe_route('one')
            return {'ok': True, 'country': 'CN', 'exit_ip': '192.0.2.2'}

        self.probe.side_effect = replace
        self.assertTrue(await proxyrefresh.run_once())
        self.assertEqual(proxyroutes.health()['one']['country'], 'JP')

    async def test_start_stop_cancels_pending_without_restart_burst(self):
        proxyrefresh.set_enabled(True)
        entered, stopped = asyncio.Event(), asyncio.Event()

        async def wait(*args, **kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        self.probe.side_effect = wait
        with mock.patch.object(proxyrefresh, '_task', None):
            proxyrefresh.start_scheduler()
            task = proxyrefresh._task
            try:
                proxyrefresh.start_scheduler()
                self.assertIs(proxyrefresh._task, task)
                await asyncio.wait_for(entered.wait(), timeout=3)
            finally:
                await asyncio.wait_for(proxyrefresh.stop_scheduler(), timeout=3)
            self.assertTrue(stopped.is_set())
            self.assertTrue(task.done())
            self.assertFalse(await proxyrefresh.run_once())
            self.probe.assert_awaited_once()

    async def test_error_does_not_leak_or_retry(self):
        proxyrefresh.set_enabled(True)
        self.probe.side_effect = RuntimeError(self.one)
        with self.assertLogs(proxyrefresh.logger, 'WARNING') as logged, \
                mock.patch.object(asyncio, 'sleep', side_effect=asyncio.CancelledError), \
                self.assertRaises(asyncio.CancelledError):
            await proxyrefresh._loop()
        self.assertNotIn('dummysecret', str(logged.output))
        self.now += 3600
        self.assertFalse(await proxyrefresh.run_once())
        self.probe.assert_awaited_once()

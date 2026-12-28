"""回填停滞按实际采集轮数诊断。刷新页面、切换来源或空闲不能积累故障。"""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from server.services import accountlog
from server.tests.test_accountlog import LINE_CN, TS_CN


class BackfillDiagnosticsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = TS_CN + 80
        self.tick = 10.0
        clock = SimpleNamespace(time=lambda: self.now)
        self.enterContext(mock.patch.object(accountlog, 'time', clock))
        self.enterContext(mock.patch.object(accountlog, 'monotonic', lambda: self.tick))
        self.enterContext(mock.patch.object(accountlog, '_last', {}))
        self.enterContext(mock.patch.multiple(
            accountlog.config, WB2API_MODE='docker', WB2API_CONTAINER='gateway-a',
            WB2API_CHAT_LOG_FILE=self.root / 'chat.log', DB_PATH=self.root / 'logs.db',
        ))
        self.enterContext(mock.patch.object(accountlog.db, '_conn', None))
        self.addCleanup(accountlog.db.connect().close)
        self.enterContext(mock.patch.object(accountlog.updater, 'can_control_docker', return_value=True))
        self.read = self.enterContext(mock.patch.object(accountlog.wb2api, 'read_container_logs',
                                                        return_value=([], None)))

    def log(self, *, model='deepseek-v4.1-flash', ts=TS_CN, expected=1):
        accountlog.db.add_request_log(ts=ts, model=model, mapped_model=model, account_expected=expected,
                                      status=200, stream=1, latency_ms=1300, completion_tokens=20)

    def poll(self, lines=None, mtime=None):
        self.read.return_value = (lines or [], mtime)
        accountlog._collect_once()
        return accountlog.status()

    def test_empty_docker_reads_count_polls_not_page_views_and_recover(self):
        self.log()
        for n in range(1, 4):
            info = self.poll()
            self.assertIn('60 秒', info['hint'])
            self.assertEqual(info['reason'], 'docker_empty')
            self.assertEqual(info['consecutive_failures'], n)
            self.assertEqual(info['last_filled_at'], 0)
            self.assertEqual(accountlog.status(), info)
        self.assertEqual(self.read.call_count, 3)
        filled = self.poll([LINE_CN])
        self.assertEqual((filled['hint'], filled['reason'], filled['consecutive_failures']), ('', '', 0))
        self.assertEqual((filled['filled'], filled['last_filled_at']), (1, self.now))
        self.now += 15
        again = self.poll([LINE_CN])
        self.assertEqual((again['filled'], again['last_filled_at']), (0, self.now - 15))
        self.assertEqual((again['hint'], again['consecutive_failures']), ('', 0))

    def test_no_request_traffic_or_only_new_or_ineligible_rows_is_not_a_failure(self):
        self.log(expected=0)
        self.log(ts=self.now - 59)
        self.log(model='')
        self.log(ts=self.now - 301)
        for sample in ([], ['2026-09-23T06:58:13.2Z [watch] enabled'], ['warning: no logs']):
            with self.subTest(sample=sample):
                info = self.poll(sample)
                self.assertEqual(info['hint'], '')
                self.assertEqual(info['consecutive_failures'], 0)

    def test_stderr_is_not_container_output_and_no_sensitive_details_are_published(self):
        self.log()
        details = 'permission denied password=test-only-secret'
        info = self.poll([details])
        self.assertEqual(info['reason'], 'docker_empty')
        self.assertNotIn('test-only-secret', str(info))
        self.assertNotIn(str(self.root), str(info))
        info = self.poll(['2026-09-23T06:58:13.2Z [watch] enabled'])
        self.assertEqual(info['reason'], 'format_missing')
        self.assertEqual(info['consecutive_failures'], 2)

    def test_idle_repeated_tail_does_not_hide_stalled_collector(self):
        self.poll([LINE_CN])
        self.now += 420
        self.tick += 420
        self.assertEqual(accountlog.status()['hint'], '')
        self.log(ts=self.now - 90)
        stalled = accountlog.status()
        self.assertIn('60 秒', stalled['hint'])
        self.assertEqual(stalled['reason'], 'collector_stalled')
        self.assertEqual(stalled['consecutive_failures'], 0)
        self.assertEqual(self.poll([LINE_CN])['reason'], 'unmatched')

    def test_first_poll_that_never_finishes_also_reports_overdue_requests(self):
        self.log()
        snapshots = []

        async def blocked(*_args):
            snapshots.append(accountlog.status())
            self.tick += 61
            self.now += 61
            snapshots.append(accountlog.status())
            raise asyncio.CancelledError

        with mock.patch.object(accountlog.asyncio, 'to_thread', blocked), \
                mock.patch.object(accountlog.asyncio, 'sleep', side_effect=asyncio.CancelledError), \
                self.assertRaises(asyncio.CancelledError):
            asyncio.run(accountlog._loop())
        before, stalled = snapshots
        self.assertEqual(before['reason'], 'starting')
        self.assertEqual(stalled['reason'], 'collector_stalled')
        self.assertEqual((stalled['checked_at'], stalled['consecutive_failures']), (0, 0))
        self.assertEqual(self.poll([LINE_CN])['hint'], '')

    def test_wall_clock_jump_does_not_prove_the_worker_stalled(self):
        self.poll([LINE_CN])
        self.now += 420
        self.log(ts=self.now - 90)
        self.assertEqual(accountlog.status()['hint'], '')

    def test_counts_reset_after_clear_and_source_switch(self):
        self.log()
        self.poll([LINE_CN])
        self.log(model='not-present')
        self.poll([LINE_CN])
        accountlog.config.WB2API_CONTAINER = 'gateway-b'
        changed = accountlog.status()
        self.assertEqual((changed['checked_at'], changed['last_filled_at']), (0, 0))
        self.assertEqual((changed['parsed'], changed['consecutive_failures']), (0, 0))
        self.assertEqual(self.poll()['consecutive_failures'], 1)
        accountlog.db.execute('DELETE FROM request_logs')
        cleared = accountlog.status()
        self.assertEqual((cleared['hint'], cleared['consecutive_failures']), ('', 0))
        self.assertEqual(self.poll()['consecutive_failures'], 0)

    def test_switch_mid_read_cannot_match_rows_under_another_source(self):
        self.log()

        def switch(*args, **kwargs):
            accountlog.config.WB2API_CONTAINER = 'gateway-b'
            return [LINE_CN], None

        self.read.side_effect = switch
        self.assertEqual(accountlog._collect_once(), 0)
        self.assertIsNone(accountlog.db.query_one('SELECT account FROM request_logs')['account'])

    def test_partial_progress_breaks_streak_but_keeps_unmatched_notice(self):
        self.log()
        self.log(model='another')
        self.poll()
        info = self.poll([LINE_CN])
        self.assertEqual((info['reason'], info['filled']), ('unmatched', 1))
        self.assertEqual((info['consecutive_failures'], info['last_filled_at']), (0, self.now))
        self.assertEqual(self.poll([LINE_CN])['consecutive_failures'], 1)
        self.now += 301
        self.assertEqual(accountlog.status()['hint'], '')

    def test_native_missing_lines_and_systemd_redirects_are_separate(self):
        self.log()
        accountlog.config.WB2API_MODE = 'native'
        accountlog.config.WB2API_CHAT_LOG_FILE.write_text('  ', encoding='utf-8')
        self.assertEqual(self.poll(mtime=self.now)['reason'], 'native_empty')
        accountlog.config.WB2API_MODE = 'systemd'
        self.assertEqual(self.poll(mtime=self.now)['consecutive_failures'], 1)
        self.assertEqual(self.poll(mtime=self.now)['consecutive_failures'], 2)
        journal = self.poll()
        self.assertEqual(journal['source'], accountlog.config.WB2API_SERVICE)
        self.assertEqual(journal['consecutive_failures'], 1)

    def test_redirect_maintains_history_during_an_exception(self):
        self.log()
        accountlog.config.WB2API_MODE = 'systemd'
        path = accountlog.config.WB2API_CHAT_LOG_FILE
        path.write_text(LINE_CN, encoding='utf-8')
        self.assertEqual(self.poll([LINE_CN], self.now)['filled'], 1)
        self.read.side_effect = OSError('sensitive')
        with mock.patch.object(accountlog.asyncio, 'sleep', side_effect=asyncio.CancelledError), \
                self.assertLogs(accountlog.logger, 'WARNING'), self.assertRaises(asyncio.CancelledError):
            asyncio.run(accountlog._loop())
        info = accountlog.status()
        self.assertEqual((info['source'], info['last_filled_at']), (str(path), self.now))
        self.assertEqual((info['reason'], info['consecutive_failures']), ('collector_error', 1))
        self.assertNotIn('sensitive', str(info))

    def test_worker_exception_streak_reveals_only_type_then_clears(self):
        self.log()
        self.poll([LINE_CN])
        self.read.side_effect = RuntimeError('sensitive-credential-example')
        for n in (1, 2):
            with mock.patch.object(accountlog.asyncio, 'sleep', side_effect=asyncio.CancelledError), \
                    self.assertLogs(accountlog.logger, 'WARNING') as logs, \
                    self.assertRaises(asyncio.CancelledError):
                asyncio.run(accountlog._loop())
            info = accountlog.status()
            self.assertEqual((info['reason'], info['consecutive_failures']), ('collector_error', n))
            self.assertEqual(info['last_filled_at'], self.now)
            self.assertNotIn('sensitive-credential-example', str([info, logs.output]))
        self.read.side_effect = None
        self.assertEqual(self.poll()['consecutive_failures'], 0)

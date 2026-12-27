"""实际模型、缓存字段缺失与主动重建时的费用口径。"""
from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from fastapi import HTTPException

from server import config, db
from server.routers import gateway, media, stats
from server.services import pricing
from server.tests.usage_db import UsageDatabaseTestCase

CST = timezone(timedelta(hours=8))
PEAK = int(datetime(2026, 10, 8, 11, 59, tzinfo=CST).timestamp())
LUNCH = PEAK + 60
FLASH = 'deepseek-flash'
PRO = 'deepseek-v4-pro'


class UsagePricingTest(UsageDatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        db.connect()
        pricing.invalidate()
        self.addCleanup(pricing.invalidate)
        touch = patch.object(gateway.keysvc, 'touch')
        self.touch = touch.start()
        self.addCleanup(touch.stop)

    def _record(self, model=FLASH, mapped='', *, ts=PEAK, pt=1_000_000, usage=None) -> None:
        with patch.object(gateway.time, 'time', return_value=ts):
            gateway._record({'id': 1}, '127.0.0.1', model, mapped, 200, pt, 0, 10,
                            'observer', None, False, usage=usage, credit=0.25)

    def _check(self, model, cost, requests=1, realm='cn') -> None:
        for table in ('usage_daily', 'usage_hourly'):
            rows = db.query(f'SELECT * FROM {table} WHERE model = ? AND realm = ?', (model, realm))
            self.assertEqual(len(rows), 1, table)
            self.assertEqual(rows[0]['requests'], requests, table)
            self.assertEqual(rows[0]['credit'], 0.25 * requests, table)
            self.assertEqual(rows[0]['cost'], cost, table)

    def test_charge_the_resolved_model_without_changing_groups(self) -> None:
        self._record('alias', 'global:' + FLASH)
        self._record('alias', 'global:' + PRO)
        self._record(FLASH, 'cn:' + PRO)
        self._record(PRO, 'unpriced')
        self.assertEqual([r['cost'] for r in db.query('SELECT cost FROM request_logs ORDER BY id')],
                         [2.0, 9.0, 9.0, None])
        for rebuild in (False, True):
            if rebuild:
                db.rebuild_usage_from_logs()
            self._check('alias', 11.0, 2, 'global')
            self._check(FLASH, 9.0)
            self._check(PRO, None)

    def test_rebuild_prices_missing_cache_per_request_without_inventing_counts(self) -> None:
        self._record()
        self._record(usage={'prompt_cache_hit_tokens': 500_000})
        self._record(usage={'prompt_cache_hit_tokens': 250_000,
                            'prompt_cache_miss_tokens': 750_000})
        for rebuild in (False, True, True):
            if rebuild:
                db.rebuild_usage_from_logs()
            self._check(FLASH, 4.53, 3)
            row = db.query_one('SELECT cache_hit_tokens, cache_miss_tokens FROM usage_daily')
            self.assertEqual(tuple(row), (750_000, 750_000))

    def test_peak_boundary_inside_non_integral_timezone_hour(self) -> None:
        # 模拟 UTC+05:30：北京时间 11:59 和 12:00 在当地同一个 09 点桶里。
        for when in (PEAK, LUNCH):
            self._record(ts=when, usage={'prompt_cache_hit_tokens': 0,
                                         'prompt_cache_miss_tokens': 1_000_000})
        hour = "strftime('%Y-%m-%d %H', ts, 'unixepoch', '+330 minutes')"
        with patch.object(db, 'hour_sql', return_value=hour):
            db.rebuild_usage_from_logs()
        self._check(FLASH, 3.0, 2)
        self.assertEqual(db.query_one('SELECT hour FROM usage_hourly')['hour'], 9)

    def test_old_kimi_logs_rebuild_only_after_reference_date(self) -> None:
        # 升级前请求的费用没有落库。新价目只能用于有参考价的调用。
        start = int(datetime(2026, 12, 22, tzinfo=CST).timestamp())
        for name, ts in [('early', start - 1), ('current', start)]:
            db.add_request_log(ts=ts, key_id=1, model=name, mapped_model='global:kimi-k3.2-flash',
                               realm='global', prompt_tokens=1_000_000, cache_hit_tokens=500_000,
                               completion_tokens=0, credit=0.25, status=200, cost=None)
        db.rebuild_usage_from_logs()
        self._check('early', None, realm='global')
        self._check('current', 1.02, realm='global')
        self.assertEqual(db.query_one('SELECT count(cost) FROM request_logs')[0], 0)

    def test_only_explicit_rebuild_reprices_and_leaves_original_log_intact(self) -> None:
        self._record()
        pricing.set_override({'versions': [{'effective_from': '2026-10-01', 'models': {
            FLASH: {'cache_miss': {'peak': 3.0}, 'output': {'peak': 4.0}},
        }}]})
        db.backfill_usage_from_logs()
        self._check(FLASH, 2.0)
        db.rebuild_usage_from_logs()
        self._check(FLASH, 3.0)
        self.assertEqual(db.query_one('SELECT cost FROM request_logs')['cost'], 2.0)
        db.backfill_usage_from_logs()
        self._check(FLASH, 3.0)

    def test_repair_uses_recorded_cost_and_cache_even_on_old_partial_rows(self) -> None:
        self._record(usage={'prompt_cache_hit_tokens': 500_000, 'prompt_cache_miss_tokens': 500_000})
        db.execute('DELETE FROM usage_hourly')
        db.execute('UPDATE usage_daily SET cost=NULL, cache_hit_tokens=0, cache_miss_tokens=0')
        for name, cost in [('unknown', None), ('free', 0.0)]:
            db.add_request_log(ts=PEAK, key_id=1, model=name, cost=cost, credit=0.25)
        with patch.object(pricing, 'unit_prices', side_effect=AssertionError('回填不应重新查价')):
            db.backfill_usage_from_logs()
            self.assertEqual(db.backfill_usage_from_logs(),
                             {'repaired': 0, 'repaired_hourly': 0, 'requests': 0, 'tokens': 0})
        self._check(FLASH, 1.02)
        self._check('unknown', None)
        self._check('free', 0.0)
        for table in ('usage_daily', 'usage_hourly'):
            cache = db.query_one(f'SELECT cache_hit_tokens, cache_miss_tokens FROM {table} '
                                 'WHERE model=?', (FLASH,))
            self.assertEqual(tuple(cache), (500_000, 500_000))

    def test_rebuild_rescans_after_concurrent_gateway_write(self) -> None:
        self._record()
        scan = db._rebuilt_hours
        with ThreadPoolExecutor(max_workers=1) as pool:
            def write_after_scan(conn):
                rows = scan(conn)
                if rebuild.call_count == 1:
                    # 写入必须能在扫描期间完成，重建不能以旧结果覆盖新增调用。
                    pool.submit(self._record, pt=250_000).result(timeout=5)
                return rows

            with patch.object(db, '_rebuilt_hours', side_effect=write_after_scan) as rebuild:
                result = db.rebuild_usage_from_logs()
        self.assertEqual(rebuild.call_count, 2)
        self.assertEqual(result['requests_delta'], 0)
        self._check(FLASH, 2.5, requests=2)

    def test_late_video_usage_adds_only_missing_fields_to_the_original_bucket(self) -> None:
        key = {'id': 1}
        ip = '127.0.0.1'

        def settle(ts, **usage):
            with patch.object(media.time, 'time', return_value=ts):
                media._settle_video(
                    key=key, ip=ip, model='video-alias', mapped='global:minimax-video-h3',
                    task_id='task-partial', task_status='completed', status=200,
                    latency=10, ua=None, usage=usage,
                )

        settle(PEAK, credit=0.25)
        settle(PEAK + 86400, output_video_tokens=99, credit=0.25)
        settle(PEAK + 86401, input_tokens=5, output_video_tokens=99, credit=0.25)
        settle(PEAK + 86402, input_tokens=5, output_video_tokens=99, credit=0.25)
        self.assertEqual([call.args for call in self.touch.call_args_list],
                         [(key, ip, 0, 0.25), (key, ip, 99, None), (key, ip, 5, None)])
        for action in (None, db.backfill_usage_from_logs, db.rebuild_usage_from_logs):
            if action:
                action()
            self._check('video-alias', None, realm='global')
            for table in ('usage_daily', 'usage_hourly'):
                rows = db.query(f'SELECT day, prompt_tokens, completion_tokens FROM {table}')
                self.assertEqual([tuple(row) for row in rows], [(db.day_of(PEAK), 5, 99)])

    def test_rebuild_never_samples_between_log_and_usage(self) -> None:
        # touch 发生在日志已经写入、bump_usage 尚未运行时。其他线程在此刻
        # 不能取得采样锁，否则会把这一笔先算进重建、后又实时累计。
        def can_sample() -> bool:
            if db._usage_lock.acquire(blocking=False):
                db._usage_lock.release()
                return True
            return False

        with ThreadPoolExecutor(max_workers=1) as pool:
            sampled = []
            self.touch.side_effect = lambda *_: sampled.append(pool.submit(can_sample).result(timeout=5))
            self._record()
        self.assertEqual(sampled, [False])
        db.rebuild_usage_from_logs()
        self._check(FLASH, 2.0)

    def test_continuous_external_changes_abort_without_overwriting_stats(self) -> None:
        self._record()
        scan = db._rebuilt_hours
        other = sqlite3.connect(str(config.DB_PATH))
        self.addCleanup(other.close)

        def concurrent_write(conn):
            rows = scan(conn)
            with other:
                other.execute('INSERT INTO request_logs(ts, key_id, model, prompt_tokens) '
                              'VALUES (?, 1, ?, 1000)', (PEAK, FLASH))
            return rows

        with patch.object(db, '_rebuilt_hours', side_effect=concurrent_write) as rebuild, \
                self.assertRaises(HTTPException) as error:
            stats.rebuild_usage({'role': 'admin'})
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(rebuild.call_count, 2)
        self.assertFalse(db.connect().in_transaction)
        self._check(FLASH, 2.0)

    def test_reuse_rates_but_round_each_request_separately(self) -> None:
        # 10 个命中 token 记账时为 0.0000004 元，按单次精度舍入为 0。
        for index in range(3):
            self._record(ts=PEAK + index, pt=10, usage={'prompt_cache_hit_tokens': 10})
        self._check(FLASH, 0.0, 3)
        with patch.object(pricing, 'unit_prices', wraps=pricing.unit_prices) as rates:
            db.rebuild_usage_from_logs()
        self.assertEqual(rates.call_count, 1)
        self._check(FLASH, 0.0, 3)

    def test_batches_preserve_boundaries_and_ignore_pending_or_unkeyed_calls(self) -> None:
        db.executemany(
            'INSERT INTO request_logs(ts, key_id, model, prompt_tokens, credit) VALUES(?, ?, ?, ?, ?)',
            [(PEAK, 1, FLASH, 1_000_000, 0.25)] * 1024
            + [(LUNCH, 1, FLASH, 1_000_000, 0.25), (PEAK, None, FLASH, 2_000_000, 1)],
        )
        db.add_request_log(ts=PEAK, key_id=1, model=FLASH, protocol='video', settled=False,
                           prompt_tokens=1_000_000, credit=1)
        db.rebuild_usage_from_logs()
        for table in ('usage_hourly', 'usage_daily'):
            row = db.query_one(f'SELECT SUM(requests), SUM(prompt_tokens), SUM(credit), SUM(cost) '
                               f'FROM {table}')
            self.assertEqual(tuple(row), (1025, 1_025_000_000, 256.25, 2049.0))

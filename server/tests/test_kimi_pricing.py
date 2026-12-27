"""Kimi 估算价目（kimi-k3.2-flash）的回归测试。

钉住三件事：
  1. 型号归一：剥离 `cn:` / `global:` 前缀后命中 `kimi-k3.2-flash`；
  2. 全天平价：高峰、午休、周末、节假日单价一致（cache_hit=0.04 / cache_miss=2.0 / output=8.0）；
  3. 费用公式：普通输入输出与缓存命中分档计算精确，早于生效日期返回 None。
"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server.services import pricing  # noqa: E402

CST = timezone(timedelta(hours=8))


def ts_of(y: int, m: int, d: int, hour: int = 0, minute: int = 0) -> float:
    return datetime(y, m, d, hour, minute, tzinfo=CST).timestamp()


PEAK_WEEKDAY = ts_of(2026, 12, 22, 10)
OFFPEAK_LUNCH = ts_of(2026, 12, 22, 12, 30)
WEEKEND = ts_of(2026, 12, 26, 10)


class KimiPricingTest(unittest.TestCase):
    def setUp(self) -> None:
        overrides = patch.object(pricing, '_read_override', return_value=None)
        overrides.start()
        self.addCleanup(overrides.stop)

    def test_model_name_normalisation(self) -> None:
        self.assertEqual(pricing.normalize_model('kimi-k3.2-flash'), 'kimi-k3.2-flash')
        self.assertEqual(pricing.normalize_model('cn:kimi-k3.2-flash'), 'kimi-k3.2-flash')
        self.assertEqual(pricing.normalize_model('global:kimi-k3.2-flash'), 'kimi-k3.2-flash')
        self.assertTrue(pricing.is_priced('kimi-k3.2-flash', PEAK_WEEKDAY))

    def test_flat_rates_across_all_periods(self) -> None:
        self.assertTrue(pricing.is_peak(PEAK_WEEKDAY))
        self.assertFalse(pricing.is_peak(OFFPEAK_LUNCH))
        for ts in (PEAK_WEEKDAY, OFFPEAK_LUNCH, WEEKEND):
            with self.subTest(ts=ts):
                rates = pricing.unit_prices('kimi-k3.2-flash', ts)
                self.assertIsNotNone(rates)
                self.assertEqual(rates['cache_hit'], 0.04)
                self.assertEqual(rates['cache_miss'], 2.0)
                self.assertEqual(rates['output'], 8.0)
        with patch.object(pricing, '_holidays_of', return_value={'2026-12-22'}):
            holiday = pricing.unit_prices('kimi-k3.2-flash', PEAK_WEEKDAY)
        self.assertFalse(holiday['peak'])
        self.assertEqual(holiday['cache_hit'], 0.04)
        self.assertEqual(holiday['cache_miss'], 2.0)
        self.assertEqual(holiday['output'], 8.0)

    def test_cost_formula_and_cache_hit(self) -> None:
        # 1M 未命中输入（2 元）+ 1M 输出（8 元）= 10 元（全天一致）
        for ts in (PEAK_WEEKDAY, OFFPEAK_LUNCH):
            self.assertAlmostEqual(
                pricing.cost_of('kimi-k3.2-flash', 1_000_000, 1_000_000, ts=ts),
                10.0, places=6)
        # 0.5M 命中（0.04 元/M）+ 0.5M 未命中（2 元/M）+ 0 输出 = 1.02 元
        got = pricing.cost_of('kimi-k3.2-flash', 1_000_000, 0,
                              cache_hit=500_000, ts=OFFPEAK_LUNCH)
        self.assertAlmostEqual(got, 1.02, places=6)

    def test_before_first_version_is_unknown(self) -> None:
        self.assertIsNone(pricing.unit_prices('kimi-k3.2-flash', ts_of(2026, 8, 1, 10, 0)))

    def test_reference_date_is_per_model_and_beijing_local(self) -> None:
        start = ts_of(2026, 12, 22)
        name = 'kimi-k3.2-flash'
        self.assertIsNone(pricing.unit_prices(name, start - 1))
        self.assertTrue(pricing.is_priced('deepseek-flash', start - 1))
        self.assertEqual(pricing.unit_prices(name, start)['version'], '2026-12-22')
        self.assertNotIn(name, pricing.describe(start - 1)['priced_models'])
        self.assertIn(name, pricing.describe(start)['active']['models'])

    def test_future_user_rate_does_not_change_active_snapshot(self) -> None:
        price = {'cache_miss': {'peak': 10}, 'output': {'peak': 11}}
        custom = {'versions': [{'effective_from': '2026-12-23', 'models': {'custom': price}}]}
        with patch.object(pricing, '_read_override', return_value=custom):
            before = pricing.describe(PEAK_WEEKDAY)
            after = pricing.describe(WEEKEND)
        self.assertFalse(before['active']['overridden'])
        self.assertIn('kimi-k3.2-flash', before['active']['models'])
        self.assertNotIn('custom', before['priced_models'])
        self.assertEqual(after['priced_models'], ['custom'])
        self.assertTrue(after['active']['overridden'])
        self.assertIsNone(after['active']['age_days'])


if __name__ == '__main__':
    unittest.main()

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

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server.services import pricing  # noqa: E402

CST = timezone(timedelta(hours=8))


def ts_of(y: int, m: int, d: int, hour: int = 0, minute: int = 0) -> float:
    return datetime(y, m, d, hour, minute, tzinfo=CST).timestamp()


PEAK_WEEKDAY = ts_of(2026, 10, 8, 10, 0)
OFFPEAK_LUNCH = ts_of(2026, 10, 8, 12, 30)
HOLIDAY_WEEKDAY = ts_of(2026, 10, 6, 10, 0)
WEEKEND = ts_of(2026, 10, 10, 10, 0)


class KimiPricingTest(unittest.TestCase):
    def test_model_name_normalisation(self) -> None:
        self.assertEqual(pricing.normalize_model('kimi-k3.2-flash'), 'kimi-k3.2-flash')
        self.assertEqual(pricing.normalize_model('cn:kimi-k3.2-flash'), 'kimi-k3.2-flash')
        self.assertEqual(pricing.normalize_model('global:kimi-k3.2-flash'), 'kimi-k3.2-flash')
        self.assertTrue(pricing.is_priced('kimi-k3.2-flash', PEAK_WEEKDAY))

    def test_flat_rates_across_all_periods(self) -> None:
        for ts in (PEAK_WEEKDAY, OFFPEAK_LUNCH, HOLIDAY_WEEKDAY, WEEKEND):
            with self.subTest(ts=ts):
                rates = pricing.unit_prices('kimi-k3.2-flash', ts)
                self.assertIsNotNone(rates)
                self.assertEqual(rates['cache_hit'], 0.04)
                self.assertEqual(rates['cache_miss'], 2.0)
                self.assertEqual(rates['output'], 8.0)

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


if __name__ == '__main__':
    unittest.main()

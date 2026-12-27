"""模型价目覆盖的输入校验和旧配置恢复。"""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from fastapi import HTTPException

from server import db
from server.routers import settings
from server.services import pricing

AT = datetime(2026, 12, 22, 10, tzinfo=timezone(timedelta(hours=8))).timestamp()


def rates(**changes: object) -> dict:
    return {'versions': [{
        'effective_from': '2026-12-1',
        'models': {'custom': {'cache_miss': {'peak': 12, 'off_peak': 6},
                              'output': {'peak': 18, 'off_peak': 9}}},
        **changes,
    }]}


class PricingOverrideTest(unittest.TestCase):
    def setUp(self) -> None:
        pricing.invalidate()
        self.addCleanup(pricing.invalidate)

    def test_rejects_invalid_rules_before_writing(self) -> None:
        cases = [
            rates(holidays=['2026-12-22']), rates(holidays={'2026': ['2026-02-30']}),
            rates(holidays={'2026': ['2027-01-01']}), rates(peak_days=1), rates(peak_days=[True]),
            rates(peak_days=[8]), rates(peak_windows=[{'start': 9, 'end': 12}]),
            rates(peak_windows=[[0, 25]]), rates(peak_windows=[[12, 9]]),
            {**rates(), 'model_aliases': {'a': ['custom']}},
        ]
        for bad in ({'effective_from': '2026-02-29'}, {'output': {}}, {'label': {}},
                    {'output': {'peak': float('inf')}}, {'cache_miss': {'peak': -1}}):
            record = rates()
            record['versions'][0]['models']['custom'].update(bad)
            cases.append(record)
        with patch.object(db, 'set_setting') as write:
            for case in cases:
                with self.subTest(case=case), self.assertRaises(HTTPException) as failure:
                    settings.save_pricing(case, user={'role': 'admin'})
                self.assertEqual(failure.exception.status_code, 400)
            write.assert_not_called()

    def test_valid_override_normalizes_dates_and_uses_its_own_holiday(self) -> None:
        value = settings._validate_pricing(rates(
            peak_days=[2], peak_windows=[[9, 12]], holidays={'2026': ['2026-12-22']}))
        self.assertEqual(value['versions'][0]['effective_from'], '2026-12-01')
        with patch.object(db, 'get_setting', return_value=value):
            self.assertEqual(pricing.cost_of('custom', 1_000_000, 0, ts=AT), 6)
            self.assertTrue(pricing.describe(AT)['active']['overridden'])

    def test_legacy_invalid_rules_keep_editable_source_and_working_prices(self) -> None:
        old = rates(peak_days=1)
        with patch.object(db, 'get_setting', return_value=old) as read:
            self.assertEqual(pricing.cost_of('kimi-k3.2-flash', 1_000_000, 0, ts=AT), 2.0)
            info = pricing.describe(AT)
            self.assertTrue(info['override_invalid'])
            self.assertTrue(info['has_override'])
            self.assertEqual(info['override'], old)
            self.assertFalse(info['active']['overridden'])
            read.assert_called_once()

    def test_cold_read_cannot_restore_an_invalidated_price(self) -> None:
        stale = rates()
        def concurrent_change(key: str) -> dict | None:
            if not getattr(concurrent_change, 'started', False):
                concurrent_change.started = True
                pricing.invalidate()
                return stale
            return None

        with patch.object(db, 'get_setting', side_effect=concurrent_change) as read:
            self.assertFalse(pricing.describe(AT)['has_override'])
            self.assertEqual(read.call_count, 2)

"""签到收入被同日到期抵消时的记账口径（issue #393）。

余额净增会把「签到 +100、同日旧包到期 -100」记成 0；实际收入是**新出现的积分包**。
这里钉住：新包记收入、旧包不重复、拿不到到期列表时仍回退余额净增。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config, db  # noqa: E402
from server.services import credits  # noqa: E402


class PackageIncomeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        config.DB_PATH = Path(self._tmp.name) / 'c.db'
        db._conn = None
        db.connect()
        credits.invalidate()
        db.set_setting(credits._SNAP_KEY, '{}')
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        self._tmp.cleanup()

    def _logs(self) -> list[dict]:
        return db.query('SELECT ts, uid, scope, credits, message, dedup_key FROM task_logs ORDER BY id')

    def test_new_package_counts_even_when_balance_flat(self) -> None:
        # 基线：3910，包 A 到期
        credits.record_balance('u1', '一号', 3910, [{'at': 1000, 'amount': 100}])
        # 签到 +100（新包 B），同日包 A 到期 → 余额仍是 3910
        income = credits.record_balance(
            'u1', '一号', 3910,
            [{'at': 1000, 'amount': 100}, {'at': 2000, 'amount': 100}])
        self.assertEqual(income, 100, '新积分包应记为收入')
        logs = self._logs()
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]['credits'], 100)
        self.assertIn('积分包', logs[0]['message'])

    def test_same_package_not_double_counted(self) -> None:
        credits.record_balance('u2', '二号', 100, [{'at': 1, 'amount': 50}])
        credits.record_balance('u2', '二号', 100, [{'at': 1, 'amount': 50}])
        credits.record_balance('u2', '二号', 100, [{'at': 1, 'amount': 50}])
        self.assertEqual(self._logs(), [], '同一积分包不重复记账')

    def test_falls_back_to_balance_delta_without_expiries(self) -> None:
        credits.record_balance('u3', '三号', 100)
        income = credits.record_balance('u3', '三号', 130)
        self.assertEqual(income, 30, '拿不到到期列表时仍按余额净增记账')

    def test_no_income_when_nothing_changed(self) -> None:
        credits.record_balance('u4', '四号', 500, [{'at': 9, 'amount': 10}])
        self.assertIsNone(credits.record_balance('u4', '四号', 500, [{'at': 9, 'amount': 10}]))
        self.assertEqual(self._logs(), [])

    def test_consuming_package_does_not_count_remaining_balance_as_income(self) -> None:
        credits.record_balance('u5', '', 1367, [{'at': 3000, 'amount': 1367}])
        self.assertIsNone(credits.record_balance('u5', '', 1366, [{'at': 3000, 'amount': 1366}]))
        self.assertIsNone(credits.record_balance('u5', '', 1365, [{'at': 3000, 'amount': 1365}]))
        self.assertEqual(self._logs(), [])

    def test_same_expiry_topup_only_counts_positive_difference(self) -> None:
        credits.record_balance('u6', '', 90, [{'at': 3000, 'amount': 90}])
        self.assertEqual(credits.record_balance('u6', '', 100, [{'at': 3000, 'amount': 100}]), 10)
        self.assertEqual([row['credits'] for row in self._logs()], [10])

    def test_new_package_and_consumed_old_package_are_separate(self) -> None:
        credits.record_balance('u7', '', 1000, [{'at': 3000, 'amount': 1000}])
        income = credits.record_balance('u7', '', 1000,
            [{'at': 3000, 'amount': 900}, {'at': 4000, 'amount': 100}])
        self.assertEqual(income, 100)

    def test_multiple_packages_at_same_expiry_are_aggregated(self) -> None:
        credits.record_balance('u8', '', 100,
            [{'at': 3000, 'amount': 50}, {'at': 3000, 'amount': 50}])
        self.assertIsNone(credits.record_balance('u8', '', 90,
            [{'at': 3000, 'amount': 40}, {'at': 3000, 'amount': 50}]))
        self.assertEqual(credits.record_balance('u8', '', 120,
            [{'at': 3000, 'amount': 50}, {'at': 3000, 'amount': 70}]), 30)
        self.assertEqual([row['credits'] for row in self._logs()], [30])

    def test_missing_expiries_does_not_create_an_empty_package_baseline(self) -> None:
        credits.record_balance('u9', '', 1000, [{'at': 3000, 'amount': 1000}])
        credits.record_balance('u9', '', 900, [])
        self.assertIsNone(credits.record_balance('u9', '', 899, [{'at': 3000, 'amount': 899}]))
        self.assertEqual(self._logs(), [])

    def test_legacy_empty_package_snapshot_only_establishes_package_baseline(self) -> None:
        db.set_setting(credits._SNAP_KEY, {'old': {'credits': 1000, 'at': 123, 'packages': []}})
        self.assertIsNone(credits.record_balance('old', '', 999, [{'at': 3000, 'amount': 999}]))
        self.assertEqual(self._logs(), [])

    def test_zero_balance_empty_packages_can_receive_real_income(self) -> None:
        credits.record_balance('empty', '', 0, [])
        self.assertEqual(credits.record_balance('empty', '', 20, [{'at': 3000, 'amount': 20}]), 20)

    def test_package_income_uses_created_timestamp(self) -> None:
        credits.record_balance('u10', '', 100, [{'at': 3000, 'amount': 100,
                                                  'created': 1000}])
        with mock.patch.object(credits.time, 'time', return_value=5000):
            income = credits.record_balance(
                'u10', '', 200,
                [{'at': 3000, 'amount': 100, 'created': 1000},
                 {'at': 4000, 'amount': 100, 'created': 2000}])
        self.assertEqual(income, 100)
        self.assertEqual(self._logs()[0]['ts'], 2000,
                         '流水时间用上游 CreateTime，而不是采集时刻')

    def test_missing_created_falls_back_to_collection_time(self) -> None:
        credits.record_balance('u11', '', 100, [{'at': 3000, 'amount': 100}])
        with mock.patch.object(credits.time, 'time', return_value=5000):
            credits.record_balance('u11', '', 200,
                                   [{'at': 4000, 'amount': 100}])
        self.assertEqual(self._logs()[0]['ts'], 5000)

    def test_legacy_two_tuple_snapshot_is_readable(self) -> None:
        db.set_setting(credits._SNAP_KEY, {'old2': {
            'credits': 100, 'at': 123, 'packages': [[3000, 100]]}})
        self.assertIsNone(credits.record_balance(
            'old2', '', 100, [{'at': 3000, 'amount': 100, 'created': 1000}]))
        self.assertEqual(self._logs(), [])

    def test_repeat_topups_in_same_second_are_not_lost(self) -> None:
        with mock.patch.object(credits.time, 'time', return_value=123):
            for value in (90, 100, 90, 100):
                credits.record_balance('repeat', '', value, [{'at': 3000, 'amount': value}])
        self.assertEqual([row['credits'] for row in self._logs()], [10, 10])

    def test_restoring_missing_expiries_does_not_credit_existing_balance(self) -> None:
        packages = [{'at': 86400 * i, 'amount': 30} for i in range(1, 19)]
        # #615 升级前只列 15 笔，但总余额始终包含 18 笔。兼容两列的旧包快照。
        db.set_setting(credits._SNAP_KEY, {'same': {
            'credits': 540, 'at': 123, 'billing_scope': 'A',
            'packages': [[p['at'], p['amount']] for p in packages[3:]],
        }})
        for items in (packages, packages[3:], packages, packages[3:], packages[2:], packages[1:], packages):
            self.assertIsNone(credits.record_balance('same', '', 540, items, scope='A'))
        self.assertEqual(self._logs(), [])

    def test_restore_still_credits_new_package_and_replacement(self) -> None:
        old = [{'at': 86400 * i, 'amount': 30} for i in range(1, 19)]
        with mock.patch.object(credits.time, 'time', return_value=500):
            credits.record_balance('same', '', 540, old[3:])
        # 丢失的 90 已补齐、一个旧 30 到期，另有到账时间明确的 30 同时新增。
        new = [{'at': 1000, 'amount': 30, 'created': 550}]
        with mock.patch.object(credits.time, 'time', return_value=600):
            self.assertEqual(credits.record_balance('same', '', 540, old[:-1] + new), 30)
        self.assertEqual([(r['ts'], r['credits']) for r in self._logs()], [(550, 30)])

    def test_unlisted_permanent_balance_does_not_cancel_normal_income(self) -> None:
        credits.record_balance('same', '', 0, [])
        credits.record_balance('same', '', 3910, [{'at': 1000, 'amount': 100}])
        self.assertEqual(credits.record_balance(
            'same', '', 3910, [{'at': 1000, 'amount': 100}, {'at': 2000, 'amount': 100}]), 100)

    def test_reclassifying_an_old_monthly_package_and_splitting_year_end_is_not_income(self):
        dec, jan = 1798732799, 1798819199
        db.set_setting(credits._SNAP_KEY, {
            'cn': {'credits': 500, 'at': 100, 'packages': [[jan, 500, 0]]},
            'global': {'credits': 60, 'at': 100, 'packages': [[jan, 60]]},
        })
        for uid, amount, rows in (
            ('cn', 500, [{'at': dec, 'amount': 500}]),
            ('global', 60, [{'at': dec, 'amount': 30}, {'at': jan, 'amount': 30}]),
        ):
            old = [{'at': jan, 'amount': amount}]
            self.assertIsNone(credits.record_balance(uid, '', amount, rows, previous_expiries=old))
            self.assertIsNone(credits.record_balance(uid, '', amount, rows, previous_expiries=old))
            self.assertEqual(credits._load_snapshot()[uid]['packages'], credits._package_keys(rows))
        self.assertEqual(self._logs(), [])

    def test_shift_only_suppresses_credits_that_already_existed(self):
        db.set_setting(credits._SNAP_KEY, {uid: {'credits': 100, 'at': 100, 'packages': [[3000, 100]]}
                                         for uid in ('consumed', 'increased', 'replacement', 'unrelated')})
        for uid, total, expected in (('consumed', 92, None), ('increased', 107, 7)):
            self.assertEqual(credits.record_balance(
                uid, '', total, [{'at': 2000, 'amount': total}],
                previous_expiries=[{'at': 3000, 'amount': total}]), expected)
        # 新旧两笔落在同一到期时刻，新一笔的到账时间可以证明它是收入。
        with mock.patch.object(credits.time, 'time', return_value=200):
            self.assertEqual(credits.record_balance(
                'replacement', '', 100,
                [{'at': 2000, 'amount': 85, 'created': 50}, {'at': 2000, 'amount': 15, 'created': 150}],
                previous_expiries=[{'at': 3000, 'amount': 100}]), 15)
        # 新旧算法都报告了另一笔新增，只对日期发生变化的金额去重。
        new = {'at': 1500, 'amount': 30}
        self.assertEqual(credits.record_balance(
            'unrelated', '', 100, [new, {'at': 2000, 'amount': 70}],
            previous_expiries=[new, {'at': 3000, 'amount': 70}]), 30)
        self.assertEqual([(r['uid'], r['credits']) for r in self._logs()],
                         [('increased', 7), ('replacement', 15), ('unrelated', 30)])
        self.assertEqual(self._logs()[1]['ts'], 150)

    def test_partial_old_bills_restore_only_verified_missing_amount_once(self):
        db.set_setting(credits._SNAP_KEY, {
            'user': {'credits': 100, 'at': 100, 'packages': [[3000, 30]], 'billing_scope': 'A',
                     'other_bills': [{'credits': 100, 'at': 100, 'packages': [[3000, 30]], 'billing_scope': 'B'}]},
        })
        for scope in ('A', 'B'):
            old = [{'at': 3000, 'amount': 30}]
            current = [{'at': 2000, 'amount': 30}, {'at': 3000, 'amount': 30}]
            self.assertIsNone(credits.record_balance(
                'user', '', 100, current, scope=scope, previous_expiries=old))
            # 新快照只按新规则比较。下一轮消费 10 并新增 10 的差额仍然可见。
            self.assertEqual(credits.record_balance(
                'user', '', 100, [{'at': 2000, 'amount': 40}, {'at': 3000, 'amount': 20}],
                scope=scope, previous_expiries=old), 10)
        self.assertEqual([(r['scope'], r['credits']) for r in self._logs()], [('A', 10), ('B', 10)])

    def test_recovered_missing_and_shifted_buckets_do_not_hide_unrelated_income(self):
        db.set_setting(credits._SNAP_KEY, {'user': {'credits': 500, 'at': 100, 'packages': [[4000, 400]]}})
        gift = {'at': 1000, 'amount': 25}
        self.assertEqual(credits.record_balance(
            'user', '', 500, [gift, {'at': 2000, 'amount': 100}, {'at': 3000, 'amount': 375}],
            previous_expiries=[gift, {'at': 4000, 'amount': 375}]), 25)
        self.assertEqual([r['credits'] for r in self._logs()], [25])

    def test_new_package_at_displaced_expiry_keeps_its_own_delivery_date(self):
        db.set_setting(credits._SNAP_KEY, {uid: {'credits': 500, 'at': 100, 'packages': [[3000, 500]]}
                                         for uid in ('spent', 'extra')})
        with mock.patch.object(credits.time, 'time', return_value=200):
            for uid, prior in (('spent', 490), ('extra', 500)):
                self.assertEqual(credits.record_balance(
                    uid, '', prior + 10,
                    [{'at': 2000, 'amount': prior, 'created': 40}, {'at': 3000, 'amount': 10, 'created': 180}],
                    previous_expiries=[{'at': 3000, 'amount': prior + 10}]), 10)
        self.assertEqual([(r['uid'], r['credits'], r['ts']) for r in self._logs()],
                         [('spent', 10, 180), ('extra', 10, 180)])

    def test_temporary_missing_cycle_does_not_merge_with_permanent_undated_balance(self):
        far, month, day = 2033562418, 1798732799, 1798712345
        db.set_setting(credits._SNAP_KEY, {'u': {
            'credits': 600, 'at': 100, 'packages': [[far, 500], [day, 70]],
        }})
        other = {'at': day, 'amount': 70}
        prior = [{'at': far, 'amount': 500, 'created': 60}, other]
        corrected = [{'at': month, 'amount': 500, 'created': 60}, other]
        # 30 分原本就无日期。连续查询或重启后，只抵扣暂时缺失的 500 分。
        for projection in (prior, None, prior):
            self.assertIsNone(credits.record_balance('u', '', 600, [other], previous_expiries=projection))
            self.assertEqual(credits._load_snapshot()['u']['missing_expiry_credits'], 500)
        self.assertIsNone(credits.record_balance('u', '', 600, corrected, previous_expiries=prior))
        self.assertNotIn('missing_expiry_credits', credits._load_snapshot()['u'])
        self.assertEqual(self._logs(), [])
        # 临时缺失已补齐。之后永久余额减少、新包增加仍按原有规则记账。
        self.assertEqual(credits.record_balance(
            'u', '', 600, corrected + [{'at': month + 1, 'amount': 15}]), 15)

    def test_missing_monthly_credits_return_in_parts_alongside_new_deposits(self):
        other = {'at': 2000, 'amount': 70}
        earlier = [{'at': 5000, 'amount': 500}, other]
        with mock.patch.object(credits.time, 'time', return_value=100):
            self.assertIsNone(credits.record_balance('u', '', 600, [other], previous_expiries=earlier))
        first = [other, {'at': 3000, 'amount': 200, 'created': 33}]
        with mock.patch.object(credits.time, 'time', return_value=200):
            self.assertIsNone(credits.record_balance('u', '', 600, first))
            self.assertEqual(credits._load_snapshot()['u']['missing_expiry_credits'], 300)
        with mock.patch.object(credits.time, 'time', return_value=300):
            # 同一时刻到期的 300 分是旧月包，20 分有本轮新到账凭据。
            current = first + [{'at': 4000, 'amount': 300, 'created': 25},
                               {'at': 4000, 'amount': 20, 'created': 250}]
            self.assertEqual(credits.record_balance('u', '', 620, current), 20)
            self.assertIsNone(credits.record_balance('u', '', 620, current))
        self.assertEqual([(r['ts'], r['credits']) for r in self._logs()], [(250, 20)])

    def test_restore_takes_precedence_at_corrected_date_and_preserves_undated_gift(self):
        other = {'at': 2000, 'amount': 70}
        prior = [{'at': 5000, 'amount': 500}, other]
        self.assertIsNone(credits.record_balance('u', '', 600, prior))
        self.assertIsNone(credits.record_balance('u', '', 600, [other], previous_expiries=prior))
        gift = {'at': 1000, 'amount': 20}
        with mock.patch.object(credits.time, 'time', return_value=500):
            self.assertEqual(credits.record_balance(
                'u', '', 620, [gift, other, {'at': 3000, 'amount': 500, 'created': 25}],
                previous_expiries=[gift, *prior]), 20)
        self.assertEqual([(r['ts'], r['credits']) for r in self._logs()], [(500, 20)])

    def test_registered_precision_is_independent_from_integer_income(self):
        db.set_setting(credits._SNAP_KEY, {'u': {'credits': 1, 'at': 100, 'packages': [[5000, 1]]}})
        old = [{'at': 5000, 'amount': 1}]
        for amount in (0.999, 0.99999999, 0.99999999):
            self.assertIsNone(credits.record_balance(
                'u', '', amount, [{'at': 2000, 'amount': amount}], previous_expiries=old))
            self.assertEqual(credits.snapshot_entries()['accounts'][0]['credits'], amount)
        self.assertEqual(self._logs(), [])
        self.assertEqual(credits.record_balance('u', '', 20.99999999,
                                                [{'at': 2000, 'amount': 20.99999999}]), 20)
        self.assertEqual(credits.snapshot_entries()['accounts'][0]['credits'], 20.99999999)
        self.assertEqual([r['credits'] for r in self._logs()], [20])


if __name__ == '__main__':
    unittest.main()

"""账号回填：上游日志带 cn:/global: 域前缀时要能与 request_logs 的裸模型名对齐。

背景（v2.12.7，issue #542）：`gateway.pin_key_realm_model()` 对限定国内版密钥的
裸模型名补 `cn:` 再发上游，上游日志因此记 `cn:deepseek-v4.1-flash`，而
`request_logs` 仍记客户端传入的 `deepseek-v4.1-flash`。旧匹配按模型名精确相等，
候选恒为 0，账号列一直为空。

放宽只针对「带前缀 ↔ 裸名」，不能把 `cn:x` 与 `global:x` 当成同一个模型。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from server import config, db

TS = 1797462000
MODEL = 'deepseek-v4.1-flash'


class RealmPrefixMatchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls._orig = config.DB_PATH
        config.DB_PATH = Path(cls._tmp.name) / 'acct.db'
        db._conn = None
        db.connect()

    @classmethod
    def tearDownClass(cls) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = cls._orig
        try:
            cls._tmp.cleanup()
        except PermissionError:
            pass

    def setUp(self) -> None:
        db.execute('DELETE FROM request_logs')
        db.execute('DELETE FROM request_account_matches')

    def _log(self, ts: int, model: str = MODEL, status: int = 200,
             account: str | None = None) -> int:
        db.add_request_log(ts=ts, model=model, mapped_model=model, status=status,
                           stream=1, latency_ms=1000, account=account)
        return db.query_one('SELECT id FROM request_logs ORDER BY id DESC')['id']

    def _row(self, row_id: int) -> dict:
        return dict(db.query_one('SELECT account, account_expected FROM request_logs WHERE id = ?',
                                 (row_id,)))

    def test_cn_prefixed_log_matches_bare_request_log(self) -> None:
        rid = self._log(TS)
        n = db.attach_request_accounts(
            [{'ts': TS, 'model': f'cn:{MODEL}', 'account': 'A(11111111)'}])
        self.assertEqual(n, 1)
        self.assertEqual(self._row(rid)['account'], 'A(11111111)')

    def test_global_prefixed_log_matches_bare_request_log(self) -> None:
        rid = self._log(TS)
        n = db.attach_request_accounts(
            [{'ts': TS, 'model': f'global:{MODEL}', 'account': 'B(22222222)'}])
        self.assertEqual(n, 1)
        self.assertEqual(self._row(rid)['account'], 'B(22222222)')

    def test_prefixed_log_still_matches_exact_prefixed_row(self) -> None:
        rid = self._log(TS, model=f'cn:{MODEL}')
        n = db.attach_request_accounts(
            [{'ts': TS, 'model': f'cn:{MODEL}', 'account': 'C(33333333)'}])
        self.assertEqual(n, 1)
        self.assertEqual(self._row(rid)['account'], 'C(33333333)')

    def test_different_realms_do_not_cross_match(self) -> None:
        rid = self._log(TS, model=f'global:{MODEL}')
        n = db.attach_request_accounts(
            [{'ts': TS, 'model': f'cn:{MODEL}', 'account': 'D(44444444)'}])
        self.assertEqual(n, 0)
        self.assertIsNone(self._row(rid)['account'])

    def test_lagging_row_matches_prefixed_log(self) -> None:
        # 面板收尾比上游晚 6 秒：落在 ±3 秒窗口之外，靠 token 数与开始时刻对号。
        rid = self._log(TS + 6)
        db.execute('UPDATE request_logs SET completion_tokens = ?, latency_ms = ? WHERE id = ?',
                   (2129, 17978, rid))
        n = db.attach_request_accounts([{
            'ts': TS, 'model': f'cn:{MODEL}', 'account': 'E(55555555)',
            'total_ms': 11800, 'tok': 2129,
        }])
        self.assertEqual(n, 1)
        self.assertEqual(self._row(rid)['account'], 'E(55555555)')

    def test_no_account_marking_matches_prefixed_log(self) -> None:
        rid = self._log(TS, status=503)
        n = db.mark_no_account_requests(
            [{'ts': TS, 'model': f'cn:{MODEL}', 'total_ms': 1000}])
        self.assertEqual(n, 1)
        self.assertEqual(self._row(rid)['account_expected'], 0)

    def test_exact_prefixed_row_wins_over_bare_row(self) -> None:
        # 同一秒同时有精确带前缀行和裸名行：裸名行的耗时更接近事件，也不能被选中。
        exact = self._log(TS, model=f'global:{MODEL}')
        bare = self._log(TS, model=MODEL)
        db.execute('UPDATE request_logs SET latency_ms = ?, completion_tokens = ? WHERE id = ?',
                   (5000, 100, exact))
        db.execute('UPDATE request_logs SET latency_ms = ?, completion_tokens = ? WHERE id = ?',
                   (3000, 100, bare))
        n = db.attach_request_accounts([{
            'ts': TS, 'model': f'global:{MODEL}', 'account': 'G(11111111)',
            'total_ms': 3000, 'tok': 100,
        }])
        self.assertEqual(n, 1)
        self.assertEqual(self._row(exact)['account'], 'G(11111111)')
        self.assertIsNone(self._row(bare)['account'])

    def test_lagging_row_exact_prefixed_wins_over_bare(self) -> None:
        # 窗口外回退同样 exact-first：精确行存在时不能被裸名行抢走。
        exact = self._log(TS + 6, model=f'global:{MODEL}')
        bare = self._log(TS + 6, model=MODEL)
        db.execute('UPDATE request_logs SET completion_tokens = ?, latency_ms = ? WHERE id = ?',
                   (2129, 17978, exact))
        db.execute('UPDATE request_logs SET completion_tokens = ?, latency_ms = ? WHERE id = ?',
                   (2129, 17978, bare))
        n = db.attach_request_accounts([{
            'ts': TS, 'model': f'global:{MODEL}', 'account': 'H(22222222)',
            'total_ms': 11800, 'tok': 2129,
        }])
        self.assertEqual(n, 1)
        self.assertEqual(self._row(exact)['account'], 'H(22222222)')
        self.assertIsNone(self._row(bare)['account'])

    def test_mapped_realm_beats_original_alias(self) -> None:
        # 网关按映射后名字路由。即便别名与事件的裸名或全名一致，也不能串域。
        for i, (requested, target, event) in enumerate((
            (MODEL, f'global:{MODEL}', f'cn:{MODEL}'),
            (MODEL, f'cn:{MODEL}', f'global:{MODEL}'),
            (f'cn:{MODEL}', f'global:{MODEL}', f'cn:{MODEL}'),
        )):
            with self.subTest(requested=requested, target=target):
                ts = TS + i * 20
                rid = self._log(ts, model=requested, status=503)
                db.execute('UPDATE request_logs SET mapped_model = ? WHERE id = ?', (target, rid))
                entry = {'ts': ts, 'model': event, 'account': 'A(11111111)'}
                self.assertEqual(db.attach_request_accounts([entry]), 0)
                self.assertEqual(db.mark_no_account_requests([entry]), 0)
                self.assertEqual(db.attach_request_accounts([{**entry, 'model': target}]), 1)
                self.assertEqual(self._row(rid)['account'], 'A(11111111)')

    def test_lagging_row_respects_mapped_realm(self) -> None:
        rid = self._log(TS + 6)
        db.execute('UPDATE request_logs SET mapped_model = ?, completion_tokens = 2129, '
                   'latency_ms = 17978 WHERE id = ?', (f'global:{MODEL}', rid))
        n = db.attach_request_accounts([{
            'ts': TS, 'model': f'cn:{MODEL}', 'account': 'E(55555555)',
            'total_ms': 11800, 'tok': 2129,
        }])
        self.assertEqual(n, 0)
        self.assertIsNone(self._row(rid)['account'])

    def test_bare_fallback_uses_target_or_unmapped_original(self) -> None:
        for i, (requested, target) in enumerate((('alias', MODEL), (MODEL, ''), (MODEL, None))):
            with self.subTest(target=target):
                ts = TS + i * 20
                rid = self._log(ts, model=requested)
                db.execute('UPDATE request_logs SET mapped_model = ? WHERE id = ?', (target, rid))
                self.assertEqual(db.attach_request_accounts(
                    [{'ts': ts, 'model': f'cn:{MODEL}', 'account': 'A(11111111)'}]), 1)
                self.assertEqual(self._row(rid)['account'], 'A(11111111)')

    def test_empty_and_nested_realm_prefixes_never_fall_back(self) -> None:
        for i, (event, target) in enumerate((('cn:', ''), ('global:   ', '   '),
                                             (f'cn:global:{MODEL}', f'global:{MODEL}'))):
            with self.subTest(event=event):
                ts = TS + i * 20
                rid = self._log(ts, model='other', status=503)
                db.execute('UPDATE request_logs SET mapped_model = ? WHERE id = ?', (target, rid))
                entry = {'ts': ts, 'model': event, 'account': 'A(11111111)'}
                self.assertEqual(db.attach_request_accounts([entry]), 0)
                self.assertEqual(db.mark_no_account_requests([entry]), 0)

    def test_replayed_no_account_event_does_not_consume_bare_neighbour(self) -> None:
        exact = self._log(TS, model=f'cn:{MODEL}', status=503)
        bare = self._log(TS, status=503)
        event = {'ts': TS, 'model': f'cn:{MODEL}', 'event_id': 'line-1'}
        self.assertEqual(db.mark_no_account_requests([event]), 1)
        self.assertEqual(self._row(exact)['account_expected'], 0)
        self.assertEqual(db.mark_no_account_requests([event]), 0)
        self.assertNotEqual(self._row(bare)['account_expected'], 0)
        self.assertEqual(db.mark_no_account_requests([{**event, 'event_id': 'line-2'}]), 1)

    def test_failed_no_account_consumption_rolls_back_and_can_retry(self) -> None:
        rid = self._log(TS, status=503)
        event = {'ts': TS, 'model': f'cn:{MODEL}', 'event_id': 'line-1'}
        db.execute("CREATE TRIGGER reject_no_account BEFORE INSERT ON request_account_matches "
                   "BEGIN SELECT RAISE(ABORT, 'test failure'); END")
        try:
            self.assertEqual(db.mark_no_account_requests([event]), 0)
            self.assertNotEqual(self._row(rid)['account_expected'], 0)
        finally:
            db.execute('DROP TRIGGER reject_no_account')
        self.assertEqual(db.mark_no_account_requests([event]), 1)

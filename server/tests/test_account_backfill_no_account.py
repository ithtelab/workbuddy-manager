"""账号回填：上游没选出账号的请求不该一直挂着「未回填」。

背景（2026-12-05 现场）：池里没有健康账号时，上游没把请求发出去就回 503
no_healthy_account，照样落一行表格日志，只是账号列是 `-`。旧解析直接丢掉这种行，
对应的请求行因此永远等不到账号——顶部提示常驻「存在超过 60 秒仍未回填账号的近期
请求」。这一行还以「未回填」的身份参与就近匹配：它比邻行早一秒，把别人那次请求的
账号抢了过来，真正用了账号的那一行反而留空。

修复后采集器把 `-` 行当作「无账号」事件，用与回填相同的规则找到对应的请求行，
标成 `account_expected = 0`，并且先于账号事件处理。

同一批数据里的第二个问题：只按「结束秒就近 + 耗时消歧」配对，并发请求前后脚
结束时会互换账号（实测 10 分钟 179 条里 22 条配错），面板这边流收尾晚几秒时
窗口还够不着真正的那一行。上游行 `tok=` 与本端 `completion_tokens` 是同一个数，
回填改为优先按它对号（TokenMatchTest）。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server import config, db
from server.services import accountlog

MODEL = 'global:deepseek-v4.1-flash'
TS = 1796468480  # 2026-12-05 11:01:20 UTC

# 上游日志原样：同一秒里一次成功、一次被池子拒绝。
LINE_OK = ('2026-12-05T11:01:20.999004832Z | #691 | 19:01:20 | global:deepseek-v4.1-flash'
           '       | stream | 200 | demo-user-01(0a1b2c3d) | TTFB=785ms    | tok=144    '
           '| 120.4tok/s  | total=1.2s |')
LINE_REJECTED = ('2026-12-05T11:01:20.748698562Z | #690 | 19:01:20 | global:deepseek-v4.1-flash'
                '       | stream | 503 | -                      | TTFB=-        | tok=-      '
                '| -           | total=0.1s |')


class NoAccountParseTest(unittest.TestCase):
    """账号列是 `-` 的行解析成无账号事件；带账号的行照旧，两者互不混入。"""

    def test_rejected_line_is_a_no_account_event(self) -> None:
        got = accountlog.parse_no_account_lines([LINE_REJECTED])
        self.assertEqual(len(got), 1)
        self.assertEqual((got[0]['ts'], got[0]['model'], got[0]['account']),
                         (TS, MODEL, '-'))
        self.assertEqual(got[0]['total_ms'], 100, '耗时同样要带上：并列时靠它消歧')
        self.assertNotIn('tok', got[0], 'usage 缺失时没有 token 数')
        self.assertEqual(got[0]['status'], 503)

    def test_rejected_only_prefixed_log_keeps_its_own_date(self) -> None:
        row, = accountlog.parse_no_account_lines([LINE_REJECTED], TS + 3 * 86400)
        self.assertEqual(row['ts'], TS)

    def test_account_line_carries_completion_tokens(self) -> None:
        from server.services import accountlog
        self.assertEqual(accountlog.parse_request_lines([LINE_OK])[0]['tok'], 144)
        self.assertEqual(accountlog._tok('| 120.4tok/s | tok=7 | total=1.0s |'), 7,
                         '速率字段 tok/s 不能被当成 token 数')
        self.assertIsNone(accountlog._tok('| tok=-      | - | total=0.1s |'))

    def test_account_and_no_account_lines_are_split(self) -> None:
        lines = [LINE_REJECTED, LINE_OK]
        accounts = accountlog.parse_request_lines(lines)
        no_account = accountlog.parse_no_account_lines(lines)
        self.assertEqual([e['account'] for e in accounts], ['demo-user-01(0a1b2c3d)'])
        self.assertEqual(len(no_account), 1)
        with_mtime = accountlog.parse_request_lines_with_mtime(lines, None)
        self.assertEqual(with_mtime, accounts)

    def test_native_rejected_line_needs_mtime(self) -> None:
        """与带账号的原生行同一口径：没有 mtime 锚定日期就不猜。

        mtime 只提供**日期**，行内时钟按本机时区还原；所以锚点不能直接用 UTC
        的 TS——CI 跑在 UTC 时 19:01:20 会被算成 8 小时之后（2026-12-09 实踩，
        本地 UTC+8 全绿、CI 单项红）。这里按本机时区造锚点与期望值。
        """
        import time

        bare = LINE_REJECTED.split(' ', 1)[1]
        self.assertEqual(accountlog.parse_no_account_lines([bare]), [])
        anchor = time.mktime((2026, 12, 5, 12, 0, 0, 0, 0, -1))
        want = int(time.mktime((2026, 12, 5, 19, 1, 20, 0, 0, -1)))
        got = accountlog.parse_no_account_lines([bare], anchor)
        self.assertEqual([(e['ts'], e['account']) for e in got], [(want, '-')])


class _TempRequestLogs(unittest.TestCase):
    """真实库结构（request_logs + request_account_matches）落到临时文件。"""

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

    def _log(self, ts: int, status: int, latency_ms: int, expected: int = 1,
             account: str | None = None, tokens: int | None = None) -> int:
        db.add_request_log(ts=ts, model=MODEL, mapped_model=MODEL, status=status,
                           stream=1, latency_ms=latency_ms, account_expected=expected,
                           account=account, completion_tokens=tokens)
        return db.query_one('SELECT id FROM request_logs ORDER BY id DESC')['id']

    def _row(self, row_id: int) -> dict:
        return dict(db.query_one(
            'SELECT status, account, account_expected FROM request_logs WHERE id = ?',
            (row_id,)))


class MarkNoAccountTest(_TempRequestLogs):
    """db 层：无账号事件只把「没回填的失败行」标成不需要回填。"""

    def test_marks_the_rejected_row_and_clears_the_backlog(self) -> None:
        rejected = self._log(TS, 503, 76)
        self.assertTrue(accountlog._has_pending_accounts(TS, TS))
        n = db.mark_no_account_requests([{'ts': TS, 'model': MODEL, 'total_ms': 100}])
        self.assertEqual(n, 1)
        self.assertEqual(self._row(rejected), {'status': 503, 'account': None,
                                              'account_expected': 0})
        self.assertFalse(accountlog._has_pending_accounts(TS, TS))

    def test_never_touches_a_successful_row(self) -> None:
        """200 行即使更近也不碰：成功的请求一定经过了账号，不该被标成「无账号」。"""
        ok = self._log(TS, 200, 76)
        rejected = self._log(TS + 1, 503, 100)
        n = db.mark_no_account_requests([{'ts': TS, 'model': MODEL, 'total_ms': 100}])
        self.assertEqual(n, 1)
        self.assertEqual(self._row(ok)['account_expected'], 1)
        self.assertIsNone(self._row(ok)['account'])
        self.assertEqual(self._row(rejected)['account_expected'], 0)

    def test_successful_row_alone_stays_pending(self) -> None:
        """只有 200 行时什么也不标：它还没回填是真问题，提示必须继续亮着。"""
        self._log(TS, 200, 1205)
        self.assertEqual(db.mark_no_account_requests(
            [{'ts': TS, 'model': MODEL, 'total_ms': 1200}]), 0)
        self.assertTrue(accountlog._has_pending_accounts(TS, TS))

    def test_leaves_filled_and_local_rows_alone(self) -> None:
        self._log(TS, 503, 76, account='A(11111111)')
        self._log(TS, 503, 76, expected=0)
        self.assertEqual(db.mark_no_account_requests([{'ts': TS, 'model': MODEL}]), 0)
        self.assertEqual([r['account_expected'] for r in db.query(
            'SELECT account_expected FROM request_logs ORDER BY id')], [1, 0])

    def test_nearest_row_wins_regardless_of_latency(self) -> None:
        """挑行规则与回填一致：不等距取最近，耗时只在并列时才参与。"""
        self._log(TS, 503, 300)
        self._log(TS + 1, 503, 100)
        db.mark_no_account_requests([{'ts': TS, 'model': MODEL, 'total_ms': 100}])
        self.assertEqual([r['account_expected'] for r in db.query(
            'SELECT account_expected FROM request_logs ORDER BY id')], [0, 1])

    def test_equidistant_rows_are_disambiguated_by_total(self) -> None:
        """两行等距时取耗时与本端 latency_ms 最接近的那条，不是 id 靠前的那条。"""
        self._log(TS - 1, 503, 300)
        quick = self._log(TS + 1, 503, 100)
        db.mark_no_account_requests([{'ts': TS, 'model': MODEL, 'total_ms': 100}])
        self.assertEqual([r['account_expected'] for r in db.query(
            'SELECT account_expected FROM request_logs ORDER BY id')], [1, 0])
        self.assertEqual(self._row(quick)['account_expected'], 0)

    def test_unresolvable_tie_is_left_alone(self) -> None:
        """并列且耗时也分不开就不标：与回填一样，宁可漏掉也不猜。"""
        self._log(TS + 1, 503, 100)
        self._log(TS - 1, 503, 100)
        self.assertEqual(db.mark_no_account_requests(
            [{'ts': TS, 'model': MODEL, 'total_ms': 100}]), 0)

    def test_requires_model_and_is_idempotent(self) -> None:
        rejected = self._log(TS, 503, 76)
        self.assertEqual(db.mark_no_account_requests([{'ts': TS, 'model': ''}]), 0)
        self.assertEqual(db.mark_no_account_requests([{'model': MODEL}]), 0)
        db.mark_no_account_requests([{'ts': TS, 'model': MODEL}])
        self.assertEqual(db.mark_no_account_requests([{'ts': TS, 'model': MODEL}]), 0)
        self.assertEqual(self._row(rejected)['account_expected'], 0)


class TokenMatchTest(_TempRequestLogs):
    """并发请求前后脚结束时，按上游行的 token 数认请求，而不是只看结束秒的远近。

    上游行 `tok=` 与本端 `completion_tokens` 是同一个数（都取自上游 usage）。
    只看结束秒时，同一秒附近结束的两条会互换账号，被挤掉的那条永远留空；
    面板这边流收尾晚于上游几秒时，±3 秒窗口还够不着真正的那一行。
    """

    @staticmethod
    def _event(ts: int, tok: int, acct: str, total_s: float) -> dict:
        return {'ts': ts, 'model': MODEL, 'account': acct, 'event_id': f'{ts}:{tok}',
                'total_ms': int(total_s * 1000), 'tok': tok}

    def test_same_second_pair_goes_to_the_right_rows(self) -> None:
        """结束秒、耗时都相同的两条：旧判据分不开，token 数分得开。"""
        a = self._log(TS, 200, 2900, tokens=2145)
        b = self._log(TS, 200, 2900, tokens=3856)
        filled = db.attach_request_accounts([
            self._event(TS, 3856, 'B(22222222)', 2.9),
            self._event(TS, 2145, 'A(11111111)', 2.9)])
        self.assertEqual(filled, 2)
        self.assertEqual((self._row(a)['account'], self._row(b)['account']),
                         ('A(11111111)', 'B(22222222)'))

    def test_row_with_other_token_count_is_left_for_its_own_event(self) -> None:
        """窗口里唯一的一条 token 数对不上：它是别的请求，事件留到下一轮。"""
        other = self._log(TS, 200, 1200, tokens=808)
        event = self._event(TS, 2129, 'A(11111111)', 11.8)
        self.assertEqual(db.attach_request_accounts([event]), 0)
        self.assertIsNone(self._row(other)['account'])
        self.assertEqual(db.query_one('SELECT COUNT(*) AS n FROM request_account_matches')['n'], 0,
                         '事件不该被消费：真正的那一行还没写进库')
        true_row = self._log(TS + 6, 200, 17978, tokens=2129)
        self.assertEqual(db.attach_request_accounts([event]), 1)
        self.assertEqual(self._row(true_row)['account'], 'A(11111111)')
        self.assertIsNone(self._row(other)['account'])

    def test_lagging_row_is_found_by_token_and_start_time(self) -> None:
        """面板这边收尾晚 6 秒：窗口内只有别的请求，真正的那一行在窗口之外。"""
        other = self._log(TS + 1, 200, 1500, tokens=808)
        lagging = self._log(TS + 6, 200, 17978, tokens=2129)
        self.assertEqual(db.attach_request_accounts(
            [self._event(TS, 2129, 'A(11111111)', 11.8)]), 1)
        self.assertEqual(self._row(lagging)['account'], 'A(11111111)')
        self.assertIsNone(self._row(other)['account'])

    def test_lagging_row_needs_a_consistent_start_time(self) -> None:
        """token 数撞巧、开始时刻却对不上的行不能要。"""
        self._log(TS + 6, 200, 3000, tokens=2129)
        self.assertEqual(db.attach_request_accounts(
            [self._event(TS, 2129, 'A(11111111)', 11.8)]), 0)

    def test_ambiguous_lagging_rows_are_left_alone(self) -> None:
        self._log(TS + 6, 200, 17978, tokens=2129)
        self._log(TS + 7, 200, 18700, tokens=2129)
        self.assertEqual(db.attach_request_accounts(
            [self._event(TS, 2129, 'A(11111111)', 11.8)]), 0)

    def test_lagging_search_stays_within_the_window(self) -> None:
        """开始时刻对得上、但收尾晚到窗口之外（超过 2 分钟）的行不能要。"""
        self._log(TS + 200, 200, 211978, tokens=2129)
        self.assertEqual(db.attach_request_accounts(
            [self._event(TS, 2129, 'A(11111111)', 11.8)]), 0)

    def test_unknown_usage_rows_still_use_time_and_total(self) -> None:
        """用量缺失（completion_tokens 为空）的行照旧按就近 + 耗时去猜。"""
        row = self._log(TS + 1, 200, 1200)
        self.assertEqual(db.attach_request_accounts(
            [self._event(TS, 144, 'A(11111111)', 1.2)]), 1)
        self.assertEqual(self._row(row)['account'], 'A(11111111)')


class CollectOrderTest(_TempRequestLogs):
    """一轮采集：无账号事件先于账号事件，被拒绝的那行不再抢邻行的账号。"""

    def _collect(self, lines: list[str]) -> int:
        with mock.patch.object(accountlog.wb2api, 'read_container_logs',
                               return_value=(lines, None)):
            return accountlog._collect_once()

    def test_rejected_row_no_longer_steals_neighbours_account(self) -> None:
        """复现 2026-12-05 的现场：503 行早一秒结束，旧逻辑把账号填给了它。"""
        rejected = self._log(TS, 503, 76)
        ok = self._log(TS + 1, 200, 1205, tokens=144)
        self.assertEqual(self._collect([LINE_REJECTED, LINE_OK]), 1)
        self.assertEqual(self._row(rejected),
                         {'status': 503, 'account': None, 'account_expected': 0})
        self.assertEqual(self._row(ok), {'status': 200,
                                         'account': 'demo-user-01(0a1b2c3d)',
                                         'account_expected': 1})
        self.assertFalse(accountlog._has_pending_accounts(TS, TS + 1),
                         '采集正常跑过之后不该再报积压')

    def test_rejected_row_alone_is_marked(self) -> None:
        rejected = self._log(TS, 503, 76)
        self.assertEqual(self._collect([LINE_REJECTED]), 0)
        self.assertEqual(self._row(rejected)['account_expected'], 0)
        self.assertEqual(accountlog._last['parsed'], 0, '无账号行不算账号事件')

    def test_no_account_503_does_not_consume_a_nearer_401(self) -> None:
        auth = self._log(TS, 401, 100)
        unavailable = self._log(TS + 1, 503, 100)
        refused = LINE_OK.replace('| 200 |', '| 401 |').replace('tok=144', 'tok=-')
        self.assertEqual(self._collect([LINE_REJECTED, refused]), 1)
        self.assertEqual(self._row(auth)['account'], 'demo-user-01(0a1b2c3d)')
        self.assertEqual(self._row(unavailable)['account_expected'], 0)
        self.assertEqual(self._collect([LINE_REJECTED, refused]), 0)

    def test_no_account_leaves_other_codes_and_successes_alone(self) -> None:
        rows = [self._log(TS, status, 100) for status in (202, 401, 429)]
        self._collect([LINE_REJECTED, LINE_REJECTED.replace('| 503 |', '| 202 |')])
        self.assertTrue(all(self._row(rid)['account_expected'] for rid in rows))

    def test_account_lines_alone_unchanged(self) -> None:
        ok = self._log(TS + 1, 200, 1205, tokens=144)
        with mock.patch.object(db, 'mark_no_account_requests') as mark:
            self.assertEqual(self._collect([LINE_OK]), 1)
        mark.assert_not_called()
        self.assertEqual(self._row(ok)['account'], 'demo-user-01(0a1b2c3d)')


if __name__ == '__main__':
    unittest.main()

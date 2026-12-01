"""请求日志按账号筛选（筛选项的值是 uid8 或 `none`）。

背景：绑了十来个账号的用户遇到限流，想看**某一个号**的请求日志（它被打了几次
429、什么时候打的），此前页面上筛不了，只能在列表里找。

本文件锁住四件事：
  1. 按 uid8 能筛出这个账号的行；
  2. 昵称里带括号**不影响**匹配（只认括号里那一段，不认昵称）；
  3. 「未采集」只含 `account_expected = 1` 的空行——与顶部「账号回填」提示在
     account_expected 这一维度上同口径（但不限时间窗，见 FilterNoneTest）；
  4. 非法 uid8 被拒（400），不会落进 SQL。

**测试分两层，各有各的用处**：
  · 纯函数层（大多数用例）：把 `logs.account_filter_clause` 吐出的 SQL 片段原样拿到
    一张内存表上执行，验证的是真实 SQL 行为而不是「字符串长得像」。这一层不依赖
    HTTP，也不碰数据库文件。
    · 接口层（EndpointOverHttpTest）：真的发 HTTP 请求，锁住纯函数层看不到的东西——
    条件与其它筛选项的 AND 拼接、参数顺序（account 的三个参数夹在别的参数与
    LIMIT/OFFSET 之间）、以及非法值经框架之后确实是 400 而不是 500。

"""
from __future__ import annotations

import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from fastapi import HTTPException  # noqa: E402

from server.routers import logs  # noqa: E402


def _run(account: str | None, rows: list[tuple]) -> list[int]:
    """把 `account_filter_clause` 给出的条件原样套在一张临时表上，返回命中的行 id。

    表结构只保留筛选真正会碰到的三列；`id` 用来核对命中的**是哪几行**，
    而不只是「命中了几行」——两者错位时（比如把别的号也捞进来）只有前者能发现。
    """
    sql_frag, args = logs.account_filter_clause(account)
    conn = sqlite3.connect(':memory:')
    conn.execute('CREATE TABLE l (id INTEGER, account TEXT, account_expected INTEGER)')
    conn.executemany('INSERT INTO l VALUES(?, ?, ?)', rows)
    try:
        if not sql_frag:
            return [r[0] for r in conn.execute('SELECT id FROM l ORDER BY id')]
        out = [r[0] for r in conn.execute(
            f'SELECT id FROM l WHERE {sql_frag} ORDER BY id', tuple(args))]
        return out
    finally:
        conn.close()


# 一组有代表性的行。`account` 列的值形如 `昵称(uid8)`。
#
#   1. 目标账号的正常行
#   2. **昵称里带括号**的目标账号行——昵称部分出现了 `(...)`，筛 uid8 仍应命中
#   3. 昵称里恰好含有另一个账号 uid8 文本的行——**不该**被那个账号的筛选捞到
#   4. 另一个账号的行
#   5. 本该有账号但没采集到（account_expected = 1）→ 属于「未采集」
#   6. 本来就没有账号（account_expected = 0，如 IP 拦截 / 鉴权失败）→ **不**属于「未采集」
#   7. 旧行（account_expected 为 NULL，按 1 归类）且账号为空 → 属于「未采集」
#   8. 空串账号（而不是 NULL）且 account_expected = 1 → 属于「未采集」
#   9. uid8 是目标 uid8 **前缀**的另一个账号——`(…)` 锚定行尾，不该被误命中
_ROWS: list[tuple] = [
    (1, '6509授(3a3a19b1)', 1),
    (2, '张三(备用)(3a3a19b1)', 1),
    (3, '闲鱼3a3a19b1(a1b2c3d4)', 1),
    (4, '闲鱼7021(a1b2c3d4)', 1),
    (5, None, 1),
    (6, None, 0),
    (7, None, None),
    (8, '', 1),
    (9, '别人(3a3a19)', 1),
]


class AccountFilterSqlTest(unittest.TestCase):
    """筛选项 → SQL 片段与参数。"""

    def test_no_filter_returns_empty(self) -> None:
        """不传 / 空 / all 都等于「全部账号」：不加任何条件。"""
        for value in (None, '', 'all'):
            self.assertEqual(logs.account_filter_clause(value), ('', []), repr(value))

    def test_uid8_is_bound_not_interpolated(self) -> None:
        """值必须走参数绑定：SQL 文本里不能出现用户输入，否则就是注入面。"""
        sql, args = logs.account_filter_clause('3a3a19b1')
        self.assertNotIn('3a3a19b1', sql)
        self.assertEqual(args, ['3a3a19b1', '(3a3a19b1)', '(3a3a19b1)'])
        self.assertEqual(sql.count('?'), len(args), '占位符个数要与参数个数一致')

    def test_none_has_no_bound_parameter(self) -> None:
        """`none` 是固定条件，不带任何用户输入。"""
        sql, args = logs.account_filter_clause('none')
        self.assertEqual(args, [])
        self.assertIn('account IS NULL', sql)
        self.assertIn('account_expected', sql)


class FilterByUid8Test(unittest.TestCase):
    """按 uid8 筛选：命中且只命中这个账号的行。"""

    def test_matches_the_account(self) -> None:
        self.assertIn(1, _run('3a3a19b1', _ROWS))

    def test_nickname_with_parens_does_not_break_match(self) -> None:
        """昵称本身带括号时仍按括号里**最后一段**（真正的 uid8）匹配。"""
        self.assertEqual(_run('3a3a19b1', _ROWS), [1, 2])

    def test_other_account_isolated(self) -> None:
        # 行 3 `闲鱼3a3a19b1(a1b2c3d4)` 的**真实** uid8 就是 a1b2c3d4，理应命中；
        # 它同时是「昵称里含另一个账号的 uid8 文本」那个用例的主角（见下）。
        self.assertEqual(_run('a1b2c3d4', _ROWS), [3, 4])

    def test_uid8_text_inside_nickname_is_not_matched(self) -> None:
        """昵称里恰好出现了别的账号的 uid8 文本——那不是账号标识，不该被捞到。

        行 3 的昵称是 `闲鱼3a3a19b1`，紧跟着的是 `(a1b2c3d4)`。按 `3a3a19b1`
        筛选时它必须**不**出现：条件锚定的是行尾的 `(uid8)`，不是任意位置的子串。
        """
        self.assertNotIn(3, _run('3a3a19b1', _ROWS))

    def test_shorter_prefix_of_uid8_is_not_matched(self) -> None:
        """uid8 的前缀（`3a3a19`）是另一个合法值，但不能命中 8 位的那一行。

        `(…)` 锚定行尾：`%(3a3a19)` 要求 `)` 紧跟在 `3a3a19` 之后，而
        `6509授(3a3a19b1)` 在 `3a3a19` 后面还有 `b1`，所以不命中。
        """
        self.assertEqual(_run('3a3a19', _ROWS), [9])

    def test_rows_without_account_are_excluded(self) -> None:
        """按具体账号筛选时，账号为空的行一律不出现。"""
        for uid8 in ('3a3a19b1', 'a1b2c3d4'):
            for row in (5, 6, 7, 8):
                self.assertNotIn(row, _run(uid8, _ROWS), f'uid8={uid8} 不该捞出空账号行 {row}')

    def test_matches_bare_uid8_and_case_variants(self) -> None:
        """兼容上游打出的裸 uid8，以及括号 / 裸值的大小写变体。"""
        rows = [
            (1, '3a3a19b1', 1),
            (2, '3A3A19B1', 1),
            (3, '甲(3A3A19B1)', 1),
            (4, '乙(3a3a19b1)', 1),
            (5, '3a3a19bX', 1),
            (6, '丙(3a3a19bX)', 1),
        ]
        self.assertEqual(_run('3a3a19b1', rows), [1, 2, 3, 4])

    def test_bare_uid8_match_is_exact(self) -> None:
        """裸值必须整列相等，不能因昵称 / 前缀里含 uid8 而误命中。"""
        rows = [
            (1, '3a3a19b1', 1),
            (2, 'prefix-3a3a19b1', 1),
            (3, '3a3a19b1-suffix', 1),
            (4, '甲(3a3a19b1)', 1),
        ]
        self.assertEqual(_run('3a3a19b1', rows), [1, 4])


class FilterNoneTest(unittest.TestCase):
    """「未采集」：只含**本该有账号但没有**的行。"""

    def test_only_expected_rows(self) -> None:
        """account_expected = 1（含旧行的 NULL 归类）的空行才算未采集。"""
        self.assertEqual(_run('none', _ROWS), [5, 7, 8])

    def test_locally_rejected_rows_are_not_none(self) -> None:
        """account_expected = 0 的行（IP 拦截 / 鉴权失败）本来就没有账号，不算未采集。

        在 account_expected 这一维度上与顶部「账号回填」提示一致
        （accountlog._has_pending_accounts 同样带 `COALESCE(account_expected, 1) = 1`）：
        把它混进来，用户会以为采集坏了一大片，而其实每一行都是正常的。
        """
        self.assertNotIn(6, _run('none', _ROWS))

    def test_none_excludes_rows_with_account(self) -> None:
        for row in (1, 2, 3, 4, 9):
            self.assertNotIn(row, _run('none', _ROWS))

    def test_none_has_no_time_window_unlike_the_banner(self) -> None:
        """「未采集」与顶部提示**不等价**：提示只回看最近 300 秒，这里不限时间。

        钉住这个差异，免得后人看到两处都写着「口径一致」就以为可以互相替代。
        提示（accountlog._has_pending_accounts）回答的是「现在是否异常」，所以带
        时间窗；筛选是给用户翻积压用的，更早的未回填记录也该看得到。

        直接断言生成的 SQL 片段：不引用 ts、也不引用 model —— 正是提示那侧多出来
        的两个条件。（不能靠「插一行旧时间戳看它命中不命中」来测：筛选片段本身
        没有时间列，那样的用例无论对错都会通过。）
        """
        sql, args = logs.account_filter_clause('none')
        lowered = sql.lower()
        self.assertNotIn('ts', lowered)
        self.assertNotIn('model', lowered)
        self.assertIn('account_expected', lowered, 'account_expected 维度必须与提示一致')
        self.assertEqual(args, [], 'none 是固定条件，不应带参数')

    def test_none_also_counts_empty_string_unlike_the_banner(self) -> None:
        """第三处差异：这里把 `account = ''` 也算未采集，提示只认 `IS NULL`。

        提示（accountlog._has_pending_accounts）只写 `account IS NULL`，回填的 UPDATE
        也带 `AND account IS NULL`（db.attach_request_accounts）——所以空串行永远
        填不上、提示也永远不为它亮。筛选把它算进来是对的（它确实「本该有账号却没有」），
        但这是又一处「筛选 ⊇ 提示」，钉在这里免得文档只提前两处差异。
        """
        sql, _ = logs.account_filter_clause('none')
        self.assertRegex(sql, r"account\s*=\s*''", '筛选应把空串账号也算作未采集')
        self.assertIn('IS NULL', sql)
        # 行为层面：空串行确实被捞出（行 8 是 `(8, '', 1)`）
        self.assertIn(8, _run('none', _ROWS))


class RejectsInvalidUid8Test(unittest.TestCase):
    """非法 uid8 必须被拒，不能落进 SQL。"""

    def test_percent_rejected(self) -> None:
        """`%` 不在 uid 的字符集里——放行等于让用户做任意通配匹配。"""
        for bad in ('%', '%3a3a19b1', '3a3a19b%', '%%'):
            with self.subTest(value=bad):
                with self.assertRaises(HTTPException) as ctx:
                    logs.account_filter_clause(bad)
                self.assertEqual(ctx.exception.status_code, 400)

    def test_too_short_rejected(self) -> None:
        with self.assertRaises(HTTPException) as ctx:
            logs.account_filter_clause('abc')
        self.assertEqual(ctx.exception.status_code, 400)

    def test_too_long_rejected(self) -> None:
        with self.assertRaises(HTTPException) as ctx:
            logs.account_filter_clause('3a3a19b13a3a19b13')
        self.assertEqual(ctx.exception.status_code, 400)

    def test_length_boundaries(self) -> None:
        """长度范围是 4–16（沿用解析侧），两端边界都要钉住。

        下界：4 位放行、3 位拒。上界：16 位放行、17 位拒——上界此前没有任何用例约束，
        把正则收紧到 15 位全套照样绿。
        """
        for ok in ('a' * 4, 'a' * 16):
            with self.subTest(value=ok):
                sql, args = logs.account_filter_clause(ok)
                self.assertEqual(args, [ok, f'({ok})', f'({ok})'])
        for bad in ('a' * 3, 'a' * 17):
            with self.subTest(value=bad):
                with self.assertRaises(HTTPException) as ctx:
                    logs.account_filter_clause(bad)
                self.assertEqual(ctx.exception.status_code, 400)

    def test_trailing_newline_is_rejected(self) -> None:
        """末尾带换行的值必须 400，不能带着换行进 SQL 参数。

        Python 的 `$` 匹配「末尾**或末尾换行符之前**」，所以 `^…$` 会放行 `3a3a19b1\\n`：
        值通过校验、原样绑进参数，结果是一次本该 400 的静默空查询。结尾改用 `\\Z` 封住。
        这里连带 `none\\n` 一起钉——它同样会过 `$`，然后掉进 uid8 分支而不是「未采集」。
        """
        for bad in ('3a3a19b1\n', '3a3a19b1\r\n', '3a3a19b1\r', '3a3a19b1\t',
                    '\n3a3a19b1', 'none\n', 'none\r\n'):
            with self.subTest(value=bad):
                with self.assertRaises(HTTPException) as ctx:
                    logs.account_filter_clause(bad)
                self.assertEqual(ctx.exception.status_code, 400)
        # 干净的值不受影响
        self.assertEqual(logs.account_filter_clause('3a3a19b1')[1],
                         ['3a3a19b1', '(3a3a19b1)', '(3a3a19b1)'])

    def test_anchor_is_Z_not_dollar(self) -> None:
        """源码级守卫：正则结尾必须是 `\\Z`。改回 `$` 上面那条会红，这条把原因钉在脸上。"""
        pattern = logs._UID8_RE.pattern
        self.assertTrue(pattern.endswith(r'\Z'), f'白名单应以 \\Z 结尾，实际是 {pattern!r}')
        self.assertFalse(pattern.endswith('$'), '结尾是 `$`，会放行末尾换行')

    def test_none_is_case_sensitive_and_exact(self) -> None:
        """保留值只认小写 `none`。大小写变体不是 uid8 语义也不是 400——是「当作 uid8 去查」。

        `None` / `NONE` 过得了白名单（4 位、字母），于是被当成一个叫 `None` 的账号去查，
        得到 200 空列表。这是可接受的（没有歧义：界面的下拉只发字面量 `none`），
        但要钉住它**不会**被当成「未采集」——否则大小写一变口径就悄悄换了。
        """
        sql_none, _ = logs.account_filter_clause('none')
        for variant in ('None', 'NONE', 'nOne'):
            with self.subTest(value=variant):
                sql, args = logs.account_filter_clause(variant)
                self.assertNotEqual(sql, sql_none, f'{variant!r} 不该走「未采集」分支')
                self.assertEqual(args, [variant, f'({variant})', f'({variant})'])

    def test_whitespace_padded_values_are_rejected(self) -> None:
        """带空格 / 制表的变体一律 400（空格与制表不在字符集里）。"""
        for bad in (' none', 'none ', '3a3a19b1 ', ' 3a3a19b1', '3a3a 19b1'):
            with self.subTest(value=bad):
                with self.assertRaises(HTTPException):
                    logs.account_filter_clause(bad)

    def test_sql_injection_shaped_input_rejected(self) -> None:
        """拼 SQL 的输入整体被白名单挡下（括号、引号、空格、分号都不在字符集里）。"""
        for bad in ("') OR 1=1 --", '3a3a19b1) OR 1=1', '3a3a 19b1', '3a3a19b1;',
                    "(3a3a19b1)"):
            with self.subTest(value=bad):
                with self.assertRaises(HTTPException):
                    logs.account_filter_clause(bad)

    def test_whole_uid_is_rejected(self) -> None:
        """传完整 uid（远长于 8 位）不会悄悄变成「前缀匹配」——直接 400。"""
        with self.assertRaises(HTTPException):
            logs.account_filter_clause('3a3a19b1-1111-2222-3333-444455556666')

    def test_error_is_400_not_500(self) -> None:
        """与 key_id 同一做法：非法输入显式拦成 400，避免用非法输入探测。"""
        with self.assertRaises(HTTPException) as ctx:
            logs.account_filter_clause('not a uid')
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn('account', ctx.exception.detail)


class UnderscoreIsMatchedLiterallyTest(unittest.TestCase):
    """uid8 里的 `_` 必须按**字面**匹配，不能被当成 LIKE 的单字符通配符。

    这是一条回归用例。第一版实现写的是 `account LIKE '%(' || ? || ')'`，而白名单
    **允许** `_`（沿用 stats.by_account 解析侧的字符集）。于是筛 `3a3a19b_` 会把
    `3a3a19b1`、`3a3a19bX` 一起捞出来——测试当场抓到，改为取行尾子串做相等比较。
    这里把它钉死，免得后人觉得 LIKE 更「顺眼」又改回去。
    """

    def test_underscore_does_not_match_any_char(self) -> None:
        rows = [
            (1, '甲(3a3a19b_)', 1),
            (2, '乙(3a3a19bX)', 1),
            (3, '丙(3a3a19b1)', 1),
        ]
        self.assertEqual(_run('3a3a19b_', rows), [1])
        self.assertEqual(_run('3a3a19b1', rows), [3])

    def test_underscore_in_the_middle(self) -> None:
        rows = [
            (1, '甲(3a3a_9b1)', 1),
            (2, '乙(3a3aX9b1)', 1),
        ]
        self.assertEqual(_run('3a3a_9b1', rows), [1])

    def test_underscore_only_value_is_valid_and_literal(self) -> None:
        """`____` 能过白名单（4 个合法字符），但只匹配字面上就是 `____` 的账号。"""
        rows = [(1, '甲(____)', 1), (2, '乙(abcd)', 1)]
        self.assertEqual(_run('____', rows), [1])

    def test_no_like_operator_in_generated_sql(self) -> None:
        """源码级守卫：生成的条件里不该再出现 LIKE（通配符语义正是这次的坑）。"""
        sql, _ = logs.account_filter_clause('3a3a19b_')
        self.assertNotIn('LIKE', sql.upper())

    def test_case_insensitive_comparison_is_explicit(self) -> None:
        sql, _ = logs.account_filter_clause('3a3a19b1')
        self.assertEqual(sql.upper().count('COLLATE NOCASE'), 2,
                         '裸值和括号尾部都必须显式按大小写不敏感比较')
        self.assertTrue(sql.startswith('(') and sql.endswith(')'),
                        '裸值与括号值的 OR 条件必须整体括起，不能泄漏其它筛选条件')


class EndpointOverHttpTest(unittest.TestCase):
    """接口层：真的发 HTTP，锁住纯函数层看不到的三件事。

    纯函数层只把片段套在一张三列的内存表上，看不到 `list_logs` 自己的拼接。
    而那里出错的后果很实在：条件加进去了但参数没跟上 → 500；LIMIT/OFFSET 写反 →
    翻页错乱；用 OR 拼接 → 其它筛选被绕过；条件压根没加 → 筛选静默失效。这些
    用源码字符串断言是查不出来的，所以这里走完整的请求路径。
    """

    def setUp(self) -> None:
        import tempfile
        import time

        import server.security as sec
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from server import db

        self._db = db
        self._app = FastAPI()
        self._app.include_router(logs.router)
        self._dir = Path(tempfile.mkdtemp())
        self._orig = (db.config.DB_PATH, db._conn)
        # 先注册恢复、再改全局：unittest 不跑 setUp 抛错之后才注册的 addCleanup。
        # 若等到末尾才注册，下面任何一句 INSERT 失败都会把全局 db 连接留在临时库上，
        # 同一进程里后续的测试（discover 按文件名排序，本文件之后还有很多）就会拿到
        # 一个指向已删除临时目录的连接。写法同 test_account_cache_444。
        self.addCleanup(self._restore)
        self.addCleanup(self._app.dependency_overrides.clear)
        db.config.DB_PATH = self._dir / 'logs_http.db'
        db._conn = None
        db.connect()
        now = int(time.time())
        db.execute("INSERT INTO api_keys(name, key_hash, prefix, enabled, created_at) "
                   "VALUES('k','h','p',1,?)", (now,))
        db.execute("INSERT INTO api_keys(name, key_hash, prefix, enabled, created_at) "
                   "VALUES('k2','h2','p2',1,?)", (now,))

        def log(account, *, status=200, key_id=1, ip='10.0.0.1', model='glm-5.2',
                expected=1):
            db.add_request_log(ts=now, key_id=key_id, ip=ip, model=model,
                               mapped_model=model, status=status, prompt_tokens=1,
                               completion_tokens=1, latency_ms=10, ua='ua', stream=1,
                               credit=0.0, realm='cn', account=account,
                               account_expected=expected)

        # 8 行，覆盖账号 × 状态 × 密钥 × IP 的组合，让「只按账号筛」与
        # 「账号叠加别的条件」得到不同的行集合。
        log('甲(3a3a19b1)', status=200)                     # id 1
        log('甲(3a3a19b1)', status=429, ip='10.0.0.2')      # id 2  ← 限流那次
        log('乙(a1b2c3d4)', status=200)                     # id 3
        log('乙(a1b2c3d4)', status=429, key_id=2)           # id 4
        log(None, expected=1)                               # id 5  未采集
        log(None, expected=0)                               # id 6  本地拒绝，不算未采集
        log('甲(3a3a19b1)', status=200, key_id=2)           # id 7
        log('丙(ffff0000)', status=500)                     # id 8
        self._app.dependency_overrides[sec.current_user] = lambda: {'username': 't', 'role': 'admin'}
        self.c = TestClient(self._app)

    def _restore(self) -> None:
        db = self._db
        if db._conn is not None:
            db._conn.close()
        db._conn = self._orig[1]
        db.config.DB_PATH = self._orig[0]

    def _ids(self, **params) -> list[int]:
        r = self.c.get('/api/logs', params={'size': 50, **params})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        # 接口按 id 倒序返回；排序后与写入顺序对齐，便于读断言
        return sorted(i['id'] for i in body['items'])

    def test_account_alone(self) -> None:
        self.assertEqual(self._ids(account='3a3a19b1'), [1, 2, 7])

    def test_account_none(self) -> None:
        self.assertEqual(self._ids(account='none'), [5])

    def test_account_stacks_with_status(self) -> None:
        """account 的条件必须和 status 用 AND 拼接——用 OR 会让别的账号也漏进来。"""
        # 甲 的全部：1/2/7；其中报错的只有 2。若拼成 OR，会多出 4、6、8 等报错行
        self.assertEqual(self._ids(account='3a3a19b1', status='error'), [2])
        self.assertEqual(self._ids(account='3a3a19b1', status='ok'), [1, 7])

    def test_account_stacks_with_key_and_ip(self) -> None:
        """account 的两个参数夹在 ip 的参数与 LIMIT/OFFSET 之间，顺序错位会整体错。"""
        self.assertEqual(self._ids(account='3a3a19b1', key_id='2'), [7])
        self.assertEqual(self._ids(account='3a3a19b1', ip='10.0.0.2'), [2])
        # 三者叠加：甲 + 报错 + key 1 → 只有 2
        self.assertEqual(self._ids(account='3a3a19b1', status='error', key_id='1'), [2])

    def test_account_stacks_with_model_and_days(self) -> None:
        """model 也用 LIKE 且带两个参数；再叠上 days，占位符最容易在这里错位。"""
        self.assertEqual(self._ids(account='a1b2c3d4', model='glm'), [3, 4])
        self.assertEqual(self._ids(account='a1b2c3d4', days='7'), [3, 4])

    def test_pagination_over_account_filter(self) -> None:
        """LIMIT/OFFSET 必须在 account 的参数**之后**，且二者不能写反。"""
        got = []
        for page in (1, 2, 3):
            r = self.c.get('/api/logs', params={'account': '3a3a19b1', 'size': 1, 'page': page})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()['total'], 3, 'total 应是筛选后的总数，不是全表')
            got += [i['id'] for i in r.json()['items']]
        # 接口按 id 倒序；每页 1 条，三页正好不重不漏
        self.assertEqual(sorted(got), [1, 2, 7])
        self.assertEqual(len(got), 3, '分页有重复或遗漏（LIMIT/OFFSET 可能写反了）')

    def test_total_reflects_the_filter(self) -> None:
        """count 与列表必须用同一份条件——否则会出现「共 8 条」却只列出 3 条。"""
        r = self.c.get('/api/logs', params={'account': '3a3a19b1'})
        body = r.json()
        self.assertEqual(body['total'], 3)
        self.assertEqual(len(body['items']), 3)

    def test_invalid_uid8_is_http_400_not_500(self) -> None:
        """非法值经框架之后必须是 400，且不能落到 SQL（否则会 500）。"""
        for bad in ('%', 'abc', '3a3a19b13a3a19b13', "') OR 1=1 --", '3a3a19b1)'):
            with self.subTest(value=bad):
                r = self.c.get('/api/logs', params={'account': bad})
                self.assertEqual(r.status_code, 400, r.text)
                self.assertIn('account', r.json().get('detail', ''))

    def test_invalid_uid8_stacked_with_other_filters_is_still_400(self) -> None:
        r = self.c.get('/api/logs', params={
            'account': '%', 'status': 'ok', 'key_id': '1', 'days': '7',
            'realm': 'cn', 'ip': '10.', 'model': 'glm'})
        self.assertEqual(r.status_code, 400, r.text)

    def test_omitted_or_all_means_no_filter(self) -> None:
        """不传 / all / none 以外的默认值都保持全量，不破坏旧的调用方。"""
        everything = [1, 2, 3, 4, 5, 6, 7, 8]
        self.assertEqual(self._ids(), everything)
        self.assertEqual(self._ids(account='all'), everything)
        self.assertEqual(self._ids(account=''), everything)

    def test_response_rows_carry_account(self) -> None:
        """接口照旧带出 account 列（界面账号列与筛选用同一个来源）。"""
        r = self.c.get('/api/logs', params={'account': '3a3a19b1'})
        self.assertTrue(all(i['account'] == '甲(3a3a19b1)' for i in r.json()['items']))

    def test_trailing_newline_is_400_over_http(self) -> None:
        """HTTP 层确认：末尾换行的值是 400，而不是带着换行去查、回 200 空列表。

        这条走完整的请求路径（query 解析 → 白名单 → SQL），因为纯函数层过 `$` 的值
        到这里同样会过——封住它靠的是正则结尾的 `\\Z`，那一层已单独钉住。
        """
        for raw in ('3a3a19b1%0A', '3a3a19b1%0D%0A', 'none%0A'):
            with self.subTest(value=raw):
                r = self.c.get(f'/api/logs?account={raw}&size=50')
                self.assertEqual(r.status_code, 400, r.text)
                self.assertIn('account', r.json().get('detail', ''))


class FrontendBackendConstantsTest(unittest.TestCase):
    """前端与后端各写了一份「未采集」字面量和 uid8 白名单，这里钉住两端一致。

    没有这条守卫时，任何一端单独改动都不会被发现：后端改了字符集、前端继续发旧
    形状的值；或前端换了「未采集」的写法、后端不再认——两边都静默失败（筛选变成
    空列表或不过滤），界面不报错。
    """

    def _page(self) -> str:
        return (Path(__file__).resolve().parents[2] / 'web' / 'app' / '(main)' / 'logs'
                / 'page.tsx').read_text(encoding='utf-8')

    def test_none_literal_matches(self) -> None:
        import re
        m = re.search(r"const ACCOUNT_NONE = '([^']*)';", self._page())
        self.assertIsNotNone(m, 'page.tsx 里没找到 ACCOUNT_NONE 常量')
        self.assertEqual(m.group(1), logs.ACCOUNT_NONE)

    def test_none_uid_is_not_rendered_as_an_account_option(self) -> None:
        page = self._page()
        self.assertIn(
            'if (!UID8_RE.test(uid8) || uid8 === ACCOUNT_NONE) continue;', page,
            'uid 恰好为 none 时会与「未采集」选项撞值')

    def test_uid8_is_normalized_before_grouping(self) -> None:
        page = self._page()
        self.assertIn(
            'const uid8 = a.uid.slice(0, 8).toLowerCase();', page,
            '前端 uid8 必须统一小写，否则大小写变体会生成两个无法分开的选项')

    def test_none_selection_is_not_reset_as_missing_account(self) -> None:
        page = self._page()
        self.assertIn(
            "account !== ACCOUNT_NONE",
            page,
            '静态「未采集」选项不能被账号列表缺失检查复位')

    def test_account_options_refresh_on_heartbeat(self) -> None:
        page = self._page()
        self.assertIn(
            'void reloadAccounts();',
            page,
            '日志页心跳必须刷新账号筛选选项')

    def test_uid8_charclass_and_length_match(self) -> None:
        """字符集与长度范围必须一致；结尾的锚点**允许**不同（Python `\\Z` vs JS `$`）。

        只比较 `^[…]…` 这一段、剥掉末尾锚点：两端语言的正则语义不一样，要求逐字相等
        会逼着一端写出错的那一种（Python 的 `$` 放行末尾换行）。
        """
        import re
        fe = re.search(r'const UID8_RE = /(.*)/;', self._page())
        self.assertIsNotNone(fe, 'page.tsx 里没找到 UID8_RE 常量')
        fe_body = re.sub(r'(\\Z|\$)$', '', fe.group(1))
        be_body = re.sub(r'(\\Z|\$)$', '', logs._UID8_RE.pattern)
        self.assertEqual(fe_body, be_body,
                         f'两端白名单不一致：前端 {fe_body!r} / 后端 {be_body!r}')

    def test_both_anchors_reject_trailing_newline_in_their_language(self) -> None:
        """两端各自的写法，在自己语言里都必须挡住末尾换行。

        JS 的 `$`（无 m 标志）不在末尾换行前匹配，所以前端不必写 `\\Z`；这里用
        一段 node 脚本实测，而不是假设。没装 node 时跳过（后端那一侧另有纯 re 用例）。
        """
        import json
        import re
        import shutil
        import subprocess
        node = shutil.which('node')
        if node is None:
            self.skipTest('本机没有 node，跳过前端正则的实测')
        fe = re.search(r'const UID8_RE = /(.*)/;', self._page())
        assert fe is not None
        script = (
            "const re = /%s/;\n"
            "const cases = ['3a3a19b1\\n', '3a3a19b1', 'abcd', 'a'.repeat(17), 'a'.repeat(16)];\n"
            "process.stdout.write(JSON.stringify(cases.map((v) => re.test(v))));\n" % fe.group(1)
        )
        out = subprocess.run([node, '-e', script], capture_output=True, text=True,
                             check=True).stdout
        self.assertEqual(json.loads(out), [False, True, True, False, True])


if __name__ == '__main__':
    unittest.main()

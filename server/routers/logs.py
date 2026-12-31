"""请求日志查询。"""
from __future__ import annotations

import re
import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query

from .. import db, keysvc, security
from ..logsafe import redact_log_error
from ..services import accountlog

router = APIRouter(prefix='/api/logs', tags=['logs'])

# 「未采集」筛选项的值。不能是空串：前端下拉控件（Radix Select）把空串当作「未选中」。
ACCOUNT_NONE = 'none'

# uid8 的白名单：与 stats.by_account 拆 `昵称(uid8)` 时认的字符集**与长度范围**一致。
# 注意长度是 4–16 而不是恰好 8——这是沿用解析侧的范围，所以 4–7 位或 9–16 位的值
# 也能通过校验，只是对不上任何真实标签（真实标签括号里固定是 8 位），查出来是空列表。
# 主要作用是把字符集之外的输入拦成 400，而不是当作「没有这个账号」静默返回空列表。
# 保留值 `none` 在上面单独分支处理，走不到这里。
#
# 结尾用 `\Z` 而不是 `$`：Python 的 `$` 匹配「末尾**或末尾换行符之前**」，所以
# `3a3a19b1\n` 能过 `$` 的校验、带着换行进 SQL 参数——本该 400 的输入变成静默空列表。
# 前端那份用的是 JS 正则，JS 的 `$` 没有这个行为，两端在这一点上不必对齐。
_UID8_RE = re.compile(r'^[A-Za-z0-9_-]{4,16}\Z')


def account_filter_clause(account: str | None) -> tuple[str, list[object]]:
    """把 `account` 筛选参数翻成一段 WHERE 条件；不筛时返回 `('', [])`。

    account 列通常存的是 `昵称(uid8)`，例如 `6509授(3a3a19b1)`；兼容旧格式时也可能
    是裸的 `uid8`。这里**只认括号里的 uid8 或完整的裸 uid8，不看昵称**：昵称可以
    随时改、本身也可能带括号，拿它匹配迟早对不上；uid8 是账号完整 uid 的前 8 位，
    稳定且与账号页对得上。两种形态都按大小写不敏感比较，兼容上游日志格式的大小写
    变体。

    为什么不用 `LIKE '%(' || ? || ')'`：白名单允许 `_`，而 `_` 在 LIKE 里是**单字符
    通配符**——筛 `3a3a19b_` 会把 `3a3a19b1`、`3a3a19bX` 一起捞出来，正好破坏
    「精确匹配」。加 ESCAPE 又要连带转义参数值、还得用括号把模式括住（否则 ESCAPE
    会绑定到整个 `||` 表达式上而报错）。直接取行尾等长子串做相等比较，没有通配符
    也没有转义，最省心也最不容易被后人改坏。

    做成不碰数据库的纯函数，是为了能脱离 HTTP 单独测这段 SQL——接口层只做薄包装。
    （接口层的接线另有走 HTTP 的用例，见 test_logs_account_filter 的 EndpointOverHttpTest。）

    旧版本可能把长昵称后面的 uid8 一起截掉，这类历史记录无法按 uid8 筛选。
    新记录在清理账号标签时为末尾的 uid8 预留长度。

    `none` = 「未采集」：只含**本该有账号却没有**的行，即 COALESCE(account_expected, 1) = 1。
    被 IP 拦截、鉴权失败这类 account_expected = 0 的行本来就没有账号，不算「未采集」；
    把它们混进来会让用户以为采集坏了一大片。

    与顶部「账号回填」提示的口径关系：**只在 account_expected 这一个维度上一致**
    （提示的判据见 accountlog._has_pending_accounts，同样带 COALESCE(account_expected, 1) = 1）。
    但提示还额外要求模型名非空、且只看最近 300 秒（留 60 秒宽限）；这里不限时间窗。
    另外这里把 `account = ''` 也算作空（提示只认 `IS NULL`）——空串行同样「本该有
    账号却没有」，且回填只会写 `IS NULL` 的行，它们永远填不上，理应让用户看到。
    正常写入路径不会产生空串（写入侧空值一律落 NULL），所以这一条目前只是防御。
    综上这里是提示的**超集**：一条十分钟前仍未回填的记录这里筛得出来，提示却不会亮
    ——这是刻意的（筛选用来看全量积压，提示只管「现在是否异常」），别把两者当成等价。

    非法 uid8 抛 400（参照同函数里 key_id 的做法），而不是让它落进 SQL。
    """
    if not account or account == 'all':
        return '', []
    if account == ACCOUNT_NONE:
        return ("(l.account IS NULL OR l.account = '') "
                'AND COALESCE(l.account_expected, 1) = 1'), []
    if not _UID8_RE.match(account):
        raise HTTPException(
            status_code=400,
            detail='account 必须是账号 uid 的前 8 位（字母、数字、- _，4~16 个字符）或 none')
    # 兼容两种落库形态：完整裸 uid8，或行尾的 `(uid8)` 标签。两边都用等号而不是
    # LIKE，避免白名单允许的 `_` 被当成单字符通配符；COLLATE NOCASE 只影响 ASCII
    # uid 字符，不会把昵称里的相似子串误当成账号。
    tail = f'({account})'
    return ('(l.account = ? COLLATE NOCASE OR '
            'substr(l.account, -length(?)) = ? COLLATE NOCASE)'), [account, tail, tail]


@router.get('/account-backfill')
def account_backfill(user: dict = Depends(security.require_admin)) -> dict:
    """账号列的来源自诊断（issue #232）。

    请求日志的「账号」是从**上游运行日志**回填的，面板转发时并不知道用了哪个号。
    这一列空的时候有四种完全不同的原因（模式配错 / 日志路径错 / 上游改了行格式 /
    时间对不上），靠猜只能来回要现场信息。这里把事实直接给出来。
    """
    return accountlog.status()


@router.get('')
def list_logs(
    page: int = 1,
    size: int = 20,
    key_id: str | None = None,
    model: str | None = None,
    status: str | None = None,
    ip: str | None = None,
    days: int | None = None,
    from_ts: Annotated[int | None, Query(alias='from')] = None,
    to_ts: Annotated[int | None, Query(alias='to')] = None,
    realm: str | None = None,
    account: str | None = None,
    user: dict = Depends(security.current_user),
) -> dict:
    # 分页参数钳制（审计 2026-10-18）：`page` 无上限时，超大整数会在 SQLite
    # 绑定期溢出抛 500；`size` 无上限则可以一次拉走整张表（内存与响应体都不受控）。
    page = max(1, min(int(page), 100_000))
    size = max(1, min(int(size), 500))
    where: list[str] = []
    args: list[object] = []

    # 版本过滤（cn / global）。历史记录该列为 NULL —— 按 cn 归类，
    # 与 db.realm_of_model 的口径一致（无前缀即国内版）。
    if realm in ('cn', 'global'):
        if realm == 'cn':
            where.append('(l.realm = ? OR l.realm IS NULL)')
        else:
            where.append('l.realm = ?')
        args.append(realm)

    if days:
        # 钳到 [1, 3650]：超大值会在 SQLite 绑定时溢出（曾 500），
        # 负值则会把过滤条件变成「未来之后」，语义上无意义
        d = min(3650, max(1, int(days)))
        where.append('l.ts >= ?')
        args.append(int(time.time()) - d * 86400)
    # 显式时间窗（issue #531，epoch 秒，闭区间）：与 days 可叠加，最终取交集。
    if from_ts is not None:
        where.append('l.ts >= ?')
        args.append(int(from_ts))
    if to_ts is not None:
        where.append('l.ts <= ?')
        args.append(int(to_ts))
    if key_id and key_id not in ('all', ''):
        # 非数字会 int() 抛错 → 500。这里显式拦成 400，避免用非法输入探测
        try:
            kid = int(key_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail='key_id 必须是数字或 all') from None
        where.append('l.key_id = ?')
        args.append(kid)
    if model:
        where.append('(l.model LIKE ? OR l.mapped_model LIKE ?)')
        args.extend([f'%{model}%', f'%{model}%'])
    if ip:
        where.append('l.ip LIKE ?')
        args.append(f'%{ip}%')
    if status == 'ok':
        where.append('l.status >= 200 AND l.status < 300')
    elif status == 'error':
        where.append('(l.status < 200 OR l.status >= 300)')
    # 按账号筛选（uid8 或 none）。校验与 SQL 都在 account_filter_clause 里，
    # 这里只负责把条件接进查询——那是个纯函数，测试不经过 HTTP 就能覆盖到。
    account_sql, account_args = account_filter_clause(account)
    if account_sql:
        where.append(account_sql)
        args.extend(account_args)

    clause = ('WHERE ' + ' AND '.join(where)) if where else ''
    total = db.query_one(f'SELECT COUNT(*) AS c FROM request_logs l {clause}', args)['c']

    page = max(1, page)
    size = min(200, max(1, size))
    rows = db.query(
        f'SELECT l.*, k.name AS key_name FROM request_logs l '
        f'LEFT JOIN api_keys k ON k.id = l.key_id {clause} '
        f'ORDER BY l.id DESC LIMIT ? OFFSET ?',
        (*args, size, (page - 1) * size),
    )
    items = [
        {
            'id': r['id'],
            'ts': r['ts'],
            'key_id': r['key_id'],
            'key_name': r['key_name'],
            'ip': r['ip'],
            'model': r['model'],
            'mapped_model': r['mapped_model'],
            'status': r['status'],
            'realm': r['realm'] or 'cn',
            'prompt_tokens': r['prompt_tokens'],
            'completion_tokens': r['completion_tokens'],
            'latency_ms': r['latency_ms'],
            # 首字延迟：NULL 表示未采集（非流式请求或旧记录）
            'first_token_ms': r['first_token_ms'],
            # 首帧延迟：上游第一个带负载的 `data:` 帧到达时刻（issue #493）。
            # 与首字不同口径（不区分 role/推理/正文），所以单独给读端一列；
            # 同样是 NULL = 未采集（非流式、纯保活+[DONE] 的空流、旧记录）。
            'first_frame_ms': r['first_frame_ms'],
            # 首字节/建连延迟（ms）：流式首个原始块、非流式响应头到达时刻。
            # 与 first_frame_ms 对比用于判断慢在建连/SOCKS5 还是在流式输出。
            'first_byte_ms': r['first_byte_ms'],
            # 本次请求实际使用的出口标签（线路名 / direct / global / internal）。
            # NULL = 未采集（远端上游内部路由不可见）或旧记录。
            'egress_route': r['egress_route'],
            # 提示词缓存三段（issue #69）：NULL = 上游没给这三个字段（老上游），
            # 与「给了 0」不同 —— 界面据此显示「—」而不是 0%。
            'cache_hit_tokens': r['cache_hit_tokens'],
            'cache_miss_tokens': r['cache_miss_tokens'],
            'cache_write_tokens': r['cache_write_tokens'],
            'ua': r['ua'],
            # 历史行可能含有旧版本存下的上游原文，读取时也要保护。
            'error': redact_log_error(r['error']),
            'stream': bool(r['stream']),
            'credit': r['credit'],
            # 本次实际用了哪个上游账号（issue #69）。NULL = 尚未回填 ——
            # 账号是采集上游日志后按时间对回来的，比请求本身晚几秒，
            # 所以刚打完的请求这一列可能是空的（界面显示「—」，刷新即可）。
            'account': db.clean_account_label(r['account']) if r['account'] is not None else None,
            # 旧记录为 NULL，沿用未采集筛选的口径。明确未选号的行不会自动回填。
            'account_expected': r['account_expected'] != 0,
            # 思考强度（reasoning_effort）：客户端显式传的档位；NULL=没传/旧记录。
            'effort': r['effort'],
            # 客户端渠道（issue #233）：UA 归类；NULL=该列上线前的旧记录。
            'channel': r['channel'],
            # 输入侧命中缓存的 token 数。NULL 与 0 含义不同：
            # NULL = 上游没给这个字段，0 = 这次确实没命中（见 db 的列说明）。
            'cache_hit_tokens': r['cache_hit_tokens'],
            # 按 DeepSeek 官方价估算的费用（元，issue #380）。
            # NULL = 这个模型没收录价目（glm / kimi / minimax …）或该行在功能上线前
            # 写入 —— 界面显示「—」。绝不能兜成 0：那会被读成「这次调用免费」。
            'cost': r['cost'],
        }
        for r in rows
    ]
    return {'total': total, 'items': items}


@router.post('/clear')
def clear_logs(user: dict = Depends(security.require_session_admin)) -> dict:
    db.execute('DELETE FROM request_logs')
    return {'ok': True}

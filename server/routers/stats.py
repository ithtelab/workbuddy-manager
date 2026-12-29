"""用量统计聚合。"""
from __future__ import annotations

import datetime
import json
import sqlite3
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException

from .. import config, db, inflight, security, upstreamsvc
from ..services import credits, pricing, wb2api

router = APIRouter(prefix='/api/stats', tags=['stats'])


# days 的取值范围。**必须有上限**：超大整数在 SQLite 绑定时溢出抛错
# （实测 /api/logs?days=999999999999999 返回 500）。
# 10 年足够覆盖任何正常查询，同时避免溢出与全表扫描。
_DAYS_MAX = 3650


def _notes_by_uid8() -> dict[str, str]:
    """账号备注按 uid 前 8 位建索引，供用量表按日志里的 uid8 反查。

    备注存的是完整 uid（`db.account_notes`）；日志里的账号列只有 `昵称(uid8)`，
    所以这里按前 8 位截断。uid8 理论碰撞时保留第一条非空备注（与日志筛选项
    把同 uid8 合并的口径一致）。
    """
    out: dict[str, str] = {}
    try:
        notes = db.account_notes()
    except Exception:  # noqa: BLE001 - 备注是展示增强，读失败不能拖垮统计
        return out
    for uid, note in notes.items():
        note = str(note or '').strip()
        if not note:
            continue
        out.setdefault(str(uid)[:8].lower(), note)
    return out


def _clamp_days(days: int | None, default: int) -> int:
    """把 days 钳到 [1, _DAYS_MAX]；非法值退回默认。"""
    try:
        d = int(days) if days is not None else default
    except (TypeError, ValueError):
        return default
    return min(_DAYS_MAX, max(1, d))


def _since(days: int) -> str:
    """这段时间范围的**起始日期**（本地时区，含首日）。

    语义是「近 N 天」且**含今天**：`days=1` 正好就是「今天一天」（起始日 = 今天），
    `days=7` 是今天与前 6 天。所以界面上的「今日」传 1 就够，不必另开参数——
    趋势图、按模型、按密钥三处与时段选择器因此天然同一口径（issue #53）。
    """
    d = _clamp_days(days, 30)
    return time.strftime('%Y-%m-%d', time.localtime(time.time() - (d - 1) * 86400))


def _epoch_since(days: int) -> int:
    """与 `_since` 同一口径（本地时区、含今天）的起始时刻（epoch 秒）。"""
    return int(time.mktime(time.strptime(_since(days), '%Y-%m-%d')))


def _range_bounds(days: int | None, start: str | None = None,
                  end: str | None = None) -> tuple[str, str, int]:
    """把「近 N 天」或「start~end」统一成 (起日, 止日, 跨度天数)。

    自定义范围（issue #257）两端都含；span 上限沿用 _DAYS_MAX，防止误填 100 年
    导致全表扫描。日期格式非法时静默退回 days 口径（界面上仍能出数）。
    """
    if start and end:
        try:
            s = datetime.date.fromisoformat(str(start).strip())
            e = datetime.date.fromisoformat(str(end).strip())
        except ValueError:
            pass
        else:
            if s > e:
                s, e = e, s
            span = (e - s).days + 1
            if span > _DAYS_MAX:
                s = e - datetime.timedelta(days=_DAYS_MAX - 1)
                span = _DAYS_MAX
            return s.isoformat(), e.isoformat(), span
    d = _clamp_days(days, 30)
    return _since(d), time.strftime('%Y-%m-%d'), d


def _throughput_by_model(days: int, realm: str | None,
                         start: str | None = None,
                         end: str | None = None) -> dict[str, dict]:
    """按模型算**输出速率**（tokens/秒，issue #214）。

    数据源必须是 `request_logs`：`usage_daily` 只累计请求数与 token 数，没有耗时。

    口径（写清楚是因为「tok/s」很容易被算成好看但没意义的数）：

      · 生成耗时 = `latency_ms − first_token_ms`。流式请求的 first_token 是首字
        延迟，两者相减正好是「开始吐字到结束」；非流式没有中间过程，first_token
        为 NULL，用整个 latency（略低估，但不会凭空造数）；
      · 只统计成功（2xx）、有输出 token、耗时为正的记录 —— 失败请求的 latency
        含重试/排队，算进去会把速率压低成噪声；
      · 只覆盖**请求日志保留期**内的数据，返回 `throughput_samples` 让界面如实
        标注样本量（统计页的时间范围可能比日志保留期长）。
    """
    lo, hi, _span = _range_bounds(days, start, end)
    since = int(time.mktime(time.strptime(lo, '%Y-%m-%d')))
    until = int(time.mktime(time.strptime(hi, '%Y-%m-%d'))) + 86400
    rf = ' AND realm = ?' if realm in ('cn', 'global') else ''
    args: tuple = (since, until) + ((realm,) if rf else ())
    rows = db.query(
        'SELECT model AS name, COUNT(*) AS samples, '
        'SUM(completion_tokens) AS ct, '
        'SUM(CASE WHEN latency_ms > COALESCE(first_token_ms, 0) '
        '         THEN latency_ms - COALESCE(first_token_ms, 0) ELSE 0 END) AS gen_ms '
        'FROM request_logs '
        'WHERE ts >= ? AND ts < ? AND status >= 200 AND status < 300 AND completion_tokens > 0 '
        # 生成耗时必须为正：latency=0 或 latency<=first_token 的记录算不出速率，
        # 留在分母外也不该把它们的 token 计进分子（否则速率会虚高一倍）。
        'AND latency_ms > COALESCE(first_token_ms, 0)'
        f'{rf} GROUP BY model',
        args,
    )
    out: dict[str, dict] = {}
    for r in rows:
        name = r['name'] or '未知'
        gen_ms = float(r['gen_ms'] or 0)
        ct = float(r['ct'] or 0)
        out[name] = {
            'tokens_per_sec': round(ct / (gen_ms / 1000.0), 2) if gen_ms > 0 and ct > 0 else None,
            'throughput_samples': int(r['samples'] or 0),
        }
    return out


@router.get('/summary')
def summary(realm: str | None = None,
            user: dict = Depends(security.current_user)) -> dict:
    """总览。

    realm（cn / global）非空时只统计该版本——界面按版本切换时用。

    附带的 `usage_health` 用于暴露「统计根本没在累计」这种情况：曾经有个缺陷
    （issue #9）让存量库上一行都写不进 usage_daily，而表现是完全静默的
    （页面照常轮询、数字只是不动），拖了几个版本才被发现。判据是**今天的
    请求日志有内容但今天的统计为 0**——正常部署不该出现这种组合。

    另外附带 `failures`（失败请求数，按 4xx / 5xx 分档）。**它单独取自
    request_logs，不能从 usage_daily 算**——后者只累计有 token 或有扣费的请求，
    被拒绝的调用与全池不可用（503，零 token）在里面**根本不存在**。实测线上
    一次凌晨的全池中断：31 次请求全部失败，而趋势图上显示为「没有请求」，
    用户只能去翻日志才知道出过事。详见 `_failures`。
    """
    today = time.strftime('%Y-%m-%d')
    week = _since(7)
    # 过滤片段：realm 为空不过滤（保持既有行为），非空则按列匹配
    rf = ' AND realm = ?' if realm in ('cn', 'global') else ''
    rargs: tuple = (realm,) if rf else ()

    def agg(where: str, args: tuple) -> tuple[int, int, float, float | None, int]:
        # 费用（issue #380）：SUM(cost) 在整段都没价时是 NULL —— 不能兜成 0，
        # 那会让「算不出」看起来像「不要钱」。同时数一遍没价的请求量，
        # 界面才能说清「¥1.23，另有 12 次未计价」，而不是给出一个悄悄缩水的数。
        row = db.query_one(
            f'SELECT COALESCE(SUM(requests),0) AS r, '
            f'COALESCE(SUM(prompt_tokens + completion_tokens),0) AS t, '
            f'COALESCE(SUM(credit),0) AS c, '
            f'SUM(cost) AS cost, '
            f'COALESCE(SUM(CASE WHEN cost IS NULL THEN requests ELSE 0 END),0) AS unpriced '
            f'FROM usage_daily WHERE {where}{rf}',
            args + rargs,
        )
        return (int(row['r']), int(row['t']), float(row['c'] or 0),
                None if row['cost'] is None else float(row['cost']),
                int(row['unpriced'] or 0))

    t_req, t_tok, t_credit, t_cost, t_unpriced = agg('day = ?', (today,))
    w_req, w_tok, w_credit, w_cost, w_unpriced = agg('day >= ?', (week,))
    a_req, a_tok, a_credit, a_cost, a_unpriced = agg('1=1', ())

    # 活跃密钥：密钥本身**不分版本**（同一把密钥可调两个版本，由模型名决定路由），
    # 所以按版本时应统计「**该版本有调用**的密钥数」，而不是「属于该版本的密钥数」
    # ——后者在架构上不存在。如实标注口径，避免让人以为密钥是隔离的。
    if realm in ('cn', 'global'):
        active_keys = db.query_one(
            'SELECT COUNT(DISTINCT key_id) AS c FROM usage_daily WHERE realm = ?',
            (realm,),
        )['c']
    else:
        active_keys = db.query_one('SELECT COUNT(*) AS c FROM api_keys WHERE enabled = 1')['c']
    top = db.query_one(
        'SELECT model, SUM(requests + prompt_tokens + completion_tokens) AS score '
        f'FROM usage_daily WHERE 1=1{rf} GROUP BY model ORDER BY score DESC LIMIT 1',
        rargs,
    )
    return {
        'today_requests': t_req,
        'today_tokens': t_tok,
        # 实际扣费（上游 usage.credit 合计）；上游未返回该字段时恒为 0
        'today_credit': t_credit,
        'week_credit': w_credit,
        'total_credit': a_credit,
        # 按 DeepSeek 官方价估算的费用（元，issue #380）。
        # None = 该区间内没有任何可计价的调用（模型没收录价目 / 全在本列上线前），
        # 与「0 元」不同，界面显示「—」。`*_unpriced` 是同一区间内没算进费用的
        # 请求数——有它才能说清「这个金额只覆盖了其中一部分调用」。
        'today_cost': t_cost,
        'week_cost': w_cost,
        'total_cost': a_cost,
        'today_unpriced': t_unpriced,
        'week_unpriced': w_unpriced,
        'total_unpriced': a_unpriced,
        'cost_currency': pricing.currency(),
        'week_requests': w_req,
        'week_tokens': w_tok,
        'total_requests': a_req,
        'total_tokens': a_tok,
        'active_keys': int(active_keys),
        'top_model': top['model'] if top else None,
        'usage_health': _usage_health(today, t_req, realm),
        'failures': _failures(realm),
    }


def _failures(realm: str | None = None) -> dict:
    """今天 / 近 7 天的失败请求数，按 4xx 与 5xx 分档。

    为什么必须单独算：`usage_daily` 只累计**有 token 或有扣费**的请求
    （`bump_usage` 的调用条件是 `if total or credit`，刻意如此——否则「只有被
    拒绝的调用」的部署会被 `_usage_health` 误报成「统计没在累计」）。代价是
    失败请求在用量表里**完全不存在**：

      · 403 / 429（密钥被拒、配额用尽、限流）→ 零 token，不累计；
      · 503（池里没有可用账号）→ 零 token，不累计；
      · 502（上游不可用）→ 同样。

    于是界面上「请求数」只反映成功的量，趋势图里失败的那段是**空白**——用户
    看不到"出过事"，只能去翻日志。实测线上凌晨一次全池中断：31 次请求全部
    失败，趋势图上却显示为没有请求。

    `request_logs` 是**无条件**记录每一笔的（见 `gateway._record`），所以它是
    失败数的唯一可靠来源。这里不做任何「是否该累计」的过滤：凡是被拒或被
    上游打回的都是失败，正是用户想看到的。

    口径说明：只统计**带了密钥**的请求（`key_id IS NOT NULL`）。没有密钥的
    401 是扫描器/配置错误打进来的噪声，混进来会让失败数失去信号价值。
    """
    out: dict = {
        'today_4xx': 0, 'today_5xx': 0,
        'week_4xx': 0, 'week_5xx': 0,
    }
    try:
        today = time.strftime('%Y-%m-%d')
        week = _since(7)
        # realm 过滤：日志表的 realm 列可能是历史 NULL（该列是后加的），按 cn 归类
        # ——**必须写成 `COALESCE(realm,'cn') = ?`，不能写成 `COALESCE(realm,?) = ?`**：
        # 后者会把 NULL 兜成「当前查询的那个版本」，于是看国际版时历史 NULL 行
        # 也被算进来（实测：只看 global 却统计到 cn 的历史记录）。
        rf = " AND COALESCE(realm, 'cn') = ?" if realm in ('cn', 'global') else ''
        for label, since in (('today', today), ('week', week)):
            # 用 `ts >= 当地零点` 而不是 `day_sql(ts) >= 日期串`：两者逐行等价
            # （见 test_day_filter_equivalence.py 的边界样本），但后者把 ts 包在
            # 函数里，查询计划退化成 SCAN（扫整个索引），前者是 SEARCH（按范围
            # 定位）。本接口在总览页被 30 秒轮询，是热路径。
            args = (db.day_start_ts(since),) + ((realm,) if rf else ())
            row = db.query_one(
                f"SELECT SUM(CASE WHEN status >= 400 AND status < 500 THEN 1 ELSE 0 END) AS c4, "
                f"SUM(CASE WHEN status >= 500 THEN 1 ELSE 0 END) AS c5 "
                f"FROM request_logs WHERE ts >= ? AND key_id IS NOT NULL{rf}",
                args,
            )
            if row:
                out[f'{label}_4xx'] = int(row['c4'] or 0)
                out[f'{label}_5xx'] = int(row['c5'] or 0)
    except Exception:  # noqa: BLE001
        # 统计属旁路：任何一个数算不出来都不该让总览接口失败（失败计数只是
        # 锦上添花，总览本身有更多关键数字）。返回全 0，前端按「无失败」显示。
        pass
    return out


def _usage_health(today: str, today_requests: int, realm: str | None = None) -> dict:
    """检测「用量统计没有在累计」——本该累计的请求有日志、但统计为 0。

    为什么值得单独做：统计写入是旁路（失败只记 warning，不影响转发），
    所以一旦写入路径坏了，**用户侧完全看不出异常**：页面照常刷新、数字只是
    停着不动。issue #9 就是这个形态，拖了几个版本才有人发现。

    **判据必须与「什么请求才会累计用量」完全对齐**，否则会误报。这是被两次
    真实误报教会的：

      1. **版本口径**：日志按全版本数、用量按当前版本过滤 → 只有国内版流量时
         切到国际版必然触发（实测报告过 605 次那个数字）；
      2. **请求类型**：`_record` 里 `request_logs` 是**无条件**写的，而
         `bump_usage` 只在 `key 且 (tokens 或 credit)` 时调用。于是「今天只有
         被拒绝的调用」（403 / 429 / 无 key）或「只调了 /v1/models」（0 token）
         会留下日志却没有用量行 —— 那种部署**完全健康**，却被报「统计可能没有
         正常写入」（实测复现过）。

    所以这里只数**本该产生用量行**的那部分日志：有 key、且 token 或扣费非 0。
    这与 gateway._record 的判断条件是同一份口径；那边改了这里也要跟着改。

    返回里带上结构化数字，**不要让前端去正则解析这句中文**（曾经这么做，
    改文案时前端静默失效、译文形同虚设）。
    """
    try:
        # 与用量同一口径：看某版本时只看该版本（COALESCE 把历史 NULL 归 cn）
        rgt = ' AND COALESCE(realm, ?) = ?' if realm in ('cn', 'global') else ''
        # 只数「本该累计」的：与 _record 的 `if key:` 且 `if total or credit:` 对齐
        should = (
            'key_id IS NOT NULL'
            " AND (COALESCE(prompt_tokens,0) + COALESCE(completion_tokens,0) > 0"
            '      OR COALESCE(credit,0) > 0)'
        )
        # 用 ts 的半开区间 [当地零点, 次日零点) 代替 `day_sql(ts) = 日期串`：
        # 逐行等价（见 test_day_filter_equivalence.py），但前者走索引。
        #
        # **等值必须给上下界**：只写 `ts >= 零点` 会把次日、下月、明年的记录
        # 全算成今天 —— 那比慢更糟（数字直接错）。所以这里明确写 `< 次日零点`。
        logs_today = db.query_one(
            f'SELECT COUNT(*) AS c FROM request_logs '
            f'WHERE ts >= ? AND ts < ? AND {should}{rgt}',
            (db.day_start_ts(today), db.day_start_ts(today) + 86400)
            + (('cn', realm) if rgt else ()),
        )
        n = int(logs_today['c']) if logs_today else 0
    except Exception:  # noqa: BLE001
        return {'ok': True, 'detail': '', 'logs_today': 0}
    if n > 0 and today_requests == 0:
        scope = {'cn': '国内版', 'global': '国际版'}.get(str(realm or ''), '')
        return {
            'ok': False,
            'logs_today': n,
            'detail': (f'今天{scope}已有 {n} 次调用记录，但用量统计为 0——统计可能没有 '
                       f'正常写入。可尝试「修复统计」；若仍为 0，请查看服务端日志。'),
        }
    return {'ok': True, 'detail': '', 'logs_today': 0}


@router.post('/repair-usage')
def repair_usage(user: dict = Depends(security.require_admin)) -> dict:
    """按请求日志回填用量统计的缺口（幂等，可重复执行）。

    用于修复历史缺陷导致的部分调用未计入统计。
    """
    return db.backfill_usage_from_logs()


@router.post('/rebuild-usage')
def rebuild_usage(user: dict = Depends(security.require_admin)) -> dict:
    """以请求日志为准重建用量统计（清理时区口径不一致造成的重复计数）。

    与 /repair-usage 的区别：repair 只补缺口（增量、幂等），
    本接口是**重建**——会替换 usage_daily 的内容，能删除此前多出来的行。
    """
    try:
        return db.rebuild_usage_from_logs()
    except db.UsageRebuildBusy as exc:
        raise HTTPException(status_code=409, detail='重建期间数据发生变化，已保留原统计。请稍后重试。') from exc


@router.get('/daily')
def daily(days: int = 30, realm: str | None = None,
          start: str | None = None, end: str | None = None,
          user: dict = Depends(security.current_user)) -> list[dict]:
    """按天聚合。realm 非空时只统计该版本。

    `failed` 是当天的失败请求数（4xx / 5xx 合计），**来自 request_logs 而不是
    usage_daily**：后者不含被拒绝与零 token 的失败请求，失败数在其中恒为 0
    （详见 `_failures`）。趋势图用它把「失败」画出来——否则全池中断那天的
    曲线是空的，看不出出过事。
    """
    lo, hi, _span = _range_bounds(days, start, end)
    rf = ' AND realm = ?' if realm in ('cn', 'global') else ''
    args = (lo, hi) + ((realm,) if rf else ())
    rows = db.query(
        'SELECT day, SUM(requests) AS requests, '
        'SUM(prompt_tokens) AS prompt_tokens, SUM(completion_tokens) AS completion_tokens, '
        'COALESCE(SUM(credit),0) AS credit, SUM(cost) AS cost, '
        'COALESCE(SUM(CASE WHEN cost IS NULL THEN requests ELSE 0 END),0) AS unpriced '
        f'FROM usage_daily WHERE day BETWEEN ? AND ?{rf} GROUP BY day ORDER BY day ASC',
        args,
    )
    failures = _daily_failures(days, realm, start=start, end=end)
    successes = _daily_success(days, realm, start=start, end=end)
    days_seen = {r['day'] for r in rows}
    out = [
        {
            'day': r['day'],
            'requests': int(r['requests'] or 0),
            'prompt_tokens': int(r['prompt_tokens'] or 0),
            'completion_tokens': int(r['completion_tokens'] or 0),
            'credit': float(r['credit'] or 0),
            # 费用：None = 这天没有可计价的调用（界面画成断点，不画成 0）
            'cost': None if r['cost'] is None else float(r['cost']),
            'unpriced_requests': int(r['unpriced'] or 0),
            'failed': failures.get(r['day'], 0),
            'success': successes.get(r['day'], 0),
        }
        for r in rows
    ]
    # **只有失败、没有成功**的日子也要出现：那一天正是最该被看到的。
    # 只按 usage_daily 出行的话，全池中断日会整条缺失（它没有任何成功请求），
    # 趋势图上等于那天不存在——比画成 0 更糟。
    for day, n in sorted(failures.items()):
        if day not in days_seen and n > 0:
            out.append({
                'day': day, 'requests': 0, 'prompt_tokens': 0,
                'completion_tokens': 0, 'credit': 0.0, 'cost': None,
                'unpriced_requests': 0, 'failed': n, 'success': 0,
            })
    out.sort(key=lambda d: d['day'])
    return out


def _daily_failures(days: int, realm: str | None = None,
                    start: str | None = None, end: str | None = None) -> dict[str, int]:
    """按天统计失败请求数（4xx + 5xx）。口径与 `_failures` 一致。"""
    try:
        # 同 `_failures`：NULL 固定归 cn，不能把 NULL 兜成查询目标版本
        rf = " AND COALESCE(realm, 'cn') = ?" if realm in ('cn', 'global') else ''
        # 过滤用 ts 范围（走索引），**分组**仍必须用日期表达式（要按天聚合，
        # 这个没法避免）。两者分开：过滤是热路径上的大头，分组只作用于过滤后的行。
        lo, hi, _span = _range_bounds(days, start, end)
        args = (db.day_start_ts(lo), db.day_start_ts(hi) + 86400) + ((realm,) if rf else ())
        rows = db.query(
            f"SELECT {db.day_sql('ts')} AS day, COUNT(*) AS n FROM request_logs "
            f"WHERE ts >= ? AND ts < ? AND status >= 400 AND key_id IS NOT NULL{rf} "
            f'GROUP BY day',
            args,
        )
        return {str(r['day']): int(r['n']) for r in rows if r['day']}
    except Exception:  # noqa: BLE001
        return {}


def _daily_success(days: int, realm: str | None = None,
                   start: str | None = None, end: str | None = None) -> dict[str, int]:
    """按天统计成功请求数（2xx）。与 `_daily_failures` 同源（request_logs），口径对称。"""
    try:
        rf = " AND COALESCE(realm, 'cn') = ?" if realm in ('cn', 'global') else ''
        lo, hi, _span = _range_bounds(days, start, end)
        args = (db.day_start_ts(lo), db.day_start_ts(hi) + 86400) + ((realm,) if rf else ())
        rows = db.query(
            f"SELECT {db.day_sql('ts')} AS day, COUNT(*) AS n FROM request_logs "
            f"WHERE ts >= ? AND ts < ? AND status >= 200 AND status < 300 "
            f'AND key_id IS NOT NULL{rf} GROUP BY day',
            args,
        )
        return {str(r['day']): int(r['n']) for r in rows if r['day']}
    except Exception:  # noqa: BLE001
        return {}


@router.get('/hourly')
def hourly(day: str | None = None, realm: str | None = None,
           user: dict = Depends(security.current_user)) -> list[dict]:
    """某天**按小时**聚合（默认今天）。「今日」趋势图用它 —— 范围只有一天时
    按天聚合只会得到一根柱子，看不出「今天什么时候忙」。

    与 `/daily` 同一套口径：
      · 用量取自 `usage_hourly`，它与 `usage_daily` 由**同一处写入**累计，
        所以这里的合计与页头卡片天然一致（清日志、日志保留期裁剪都不影响）；
      · `failed` 仍来自 `request_logs`（`usage_*` 只累计有 token 或有扣费的请求，
        被拒绝与零 token 的失败在里面根本不存在）。

    **固定返回 24 个桶（补零）**：X 轴长度不随「今天走到几点」变化，图上不会
    因为还没到的时段而抖动；没数据的时段就是 0，读起来也清楚。
    """
    d = (day or '').strip() or time.strftime('%Y-%m-%d')
    # 只接受 YYYY-MM-DD：这是个查询参数，写错形态就回落到今天，而不是抛错
    # （趋势图不该因为一个手改的 URL 变成红色错误态）。
    if len(d) != 10 or d[4] != '-' or d[7] != '-':
        d = time.strftime('%Y-%m-%d')
    rf = ' AND realm = ?' if realm in ('cn', 'global') else ''
    rargs: tuple = (realm,) if rf else ()
    rows = db.query(
        'SELECT hour, SUM(requests) AS requests, '
        'SUM(prompt_tokens) AS prompt_tokens, '
        'SUM(completion_tokens) AS completion_tokens, '
        'COALESCE(SUM(credit),0) AS credit, SUM(cost) AS cost, '
        'COALESCE(SUM(CASE WHEN cost IS NULL THEN requests ELSE 0 END),0) AS unpriced '
        f'FROM usage_hourly WHERE day = ?{rf} GROUP BY hour ORDER BY hour ASC',
        (d,) + rargs,
    )
    by_hour = {int(r['hour']): r for r in rows}
    failures = _hourly_failures(d, realm)
    successes = _hourly_success(d, realm)
    out: list[dict] = []
    for h in range(24):
        r = by_hour.get(h)
        out.append({
            'day': d,
            'hour': h,
            'requests': int(r['requests'] or 0) if r else 0,
            'prompt_tokens': int(r['prompt_tokens'] or 0) if r else 0,
            'completion_tokens': int(r['completion_tokens'] or 0) if r else 0,
            'credit': float(r['credit'] or 0) if r else 0.0,
            # 小时费用：这个桶没有可计价调用时是 None（不是 0），
            # 图上据此画断点而不是把「没算」画成「免费」
            'cost': (None if (not r or r['cost'] is None) else float(r['cost'])),
            'unpriced_requests': int(r['unpriced'] or 0) if r else 0,
            'failed': failures.get(h, 0),
            'success': successes.get(h, 0),
        })
    return out


def _hourly_success(day: str, realm: str | None = None) -> dict[int, int]:
    """某天**按小时**的成功请求数（2xx）。与 `_hourly_failures` 对称。"""
    try:
        rf = " AND COALESCE(realm, 'cn') = ?" if realm in ('cn', 'global') else ''
        args = (db.day_start_ts(day), db.day_start_ts(day) + 86400) + ((realm,) if rf else ())
        rows = db.query(
            f"SELECT {db.hour_sql('ts')} AS bucket, COUNT(*) AS n FROM request_logs "
            f"WHERE ts >= ? AND ts < ? AND status >= 200 AND status < 300 "
            f'AND key_id IS NOT NULL{rf} GROUP BY bucket',
            args,
        )
        out: dict[int, int] = {}
        for r in rows:
            bucket = str(r['bucket'] or '')
            if len(bucket) >= 13:
                out[int(bucket[11:13])] = int(r['n'])
        return out
    except Exception:  # noqa: BLE001
        return {}


def _hourly_failures(day: str, realm: str | None = None) -> dict[int, int]:
    """某天**按小时**的失败请求数（4xx + 5xx）。口径与 `_failures` 一致。"""
    try:
        rf = " AND COALESCE(realm, 'cn') = ?" if realm in ('cn', 'global') else ''
        # 过滤用 ts 范围（走索引），分组用小时表达式（要聚合，躲不开）
        args = (db.day_start_ts(day), db.day_start_ts(day) + 86400) + ((realm,) if rf else ())
        rows = db.query(
            f"SELECT {db.hour_sql('ts')} AS bucket, COUNT(*) AS n FROM request_logs "
            f"WHERE ts >= ? AND ts < ? AND status >= 400 AND key_id IS NOT NULL{rf} "
            f'GROUP BY bucket',
            args,
        )
        out: dict[int, int] = {}
        for r in rows:
            bucket = str(r['bucket'] or '')
            if len(bucket) >= 13:
                out[int(bucket[11:13])] = int(r['n'])
        return out
    except Exception:  # noqa: BLE001
        return {}


# ── 积分收支（收入 / 支出）───────────────────────────────
#
# 两个数字来自**两套不同口径**：
#   · 收入 = task_logs 里 kind='credit' 的余额增加流水；
#   · 支出 = usage_daily.credit（每次调用的真实扣费合计）。
#
# 为什么收入不把 task_logs 的全部 kind 加起来：那条流里混着「令牌保活成功」
# 这类把 credits 当布尔标记写的行（renew.py 的 `_record(acct, 1, ...)`），
# 直接求和会把续期次数当成积分收入。只用 kind='credit' 才是真正的余额增加。


def _realm_uids(realm: str | None) -> dict[str, set[str]] | None:
    """每个完整 UID 在当前版本内可确定归属的账单来源，None 表示不按版本筛选。"""
    if realm not in ('cn', 'global'):
        return None
    scopes: dict[str, set[str]] = {}
    other: set[str] = set()
    visited: set[Path] = set()
    # 已停用的分组仍有历史收入。相同目录的别名只读一次，不查询任何远端账号。
    for group in upstreamsvc.list_upstreams():
        if not group.get('auth_dir'):
            continue
        try:
            directory = Path(group['auth_dir']).resolve()
            if directory in visited:
                continue
            visited.add(directory)
            accounts = wb2api.list_auth_accounts(directory)
        except (OSError, RuntimeError, ValueError):
            continue
        for account in accounts:
            uid = str(account.get('uid') or '')
            if not uid:
                continue
            if (account.get('realm') or 'cn') == realm:
                # 与 ledger_scope 的归一化一致。目录已按组 resolve，避免逐账号重复访问磁盘。
                scopes.setdefault(uid, set()).add(credits._billing_scope(account, directory))
            else:
                other.add(uid)
    # 升级前的流水只有 UID。同版本多组共用时仍能确认版本，跨版本重名则不能猜。
    for uid, sources in scopes.items():
        if uid not in other:
            sources.add('')
    return scopes


def _credit_income(since: str, through: str, realm: str | None, *, hourly: bool) -> dict[str, float]:
    """单次读取本地日或小时收入，按 #611 单号流水相同的完整 UID 和账单来源归属。"""
    sources = _realm_uids(realm)
    if sources is not None and not sources:
        return {}
    bucket = db.hour_sql('ts') if hourly else db.day_sql('ts')
    name = 'bucket' if hourly else 'day'
    window = "FROM task_logs WHERE kind = 'credit' AND ts >= ?"
    args: list = [db.day_start_ts(since)]
    last = datetime.date.fromisoformat(through)
    if last < datetime.date.max:
        # 按次日零点截断，适配夏令时长日和短日。
        window += ' AND ts < ?'
        args.append(db.day_start_ts((last + datetime.timedelta(days=1)).isoformat()))
    # 小名单先按完整 UID 粗筛。大号池只绑定一份来源表，避免超过 SQLite 参数上限。
    if sources is not None and len(sources) <= 500:
        window += f' AND uid IN ({",".join("?" * len(sources))})'
        args.extend(sorted(sources))
    matches = ''
    if sources is not None:
        matches = (' AND (uid, scope) IN (SELECT u.key, s.value '
                   'FROM json_each(?) AS u, json_each(u.value) AS s)')
        args.append(json.dumps(sources, default=list))
    sql = (f"SELECT {bucket} AS {name}, COALESCE(SUM(credits),0) AS income "
           f"{window}{matches} GROUP BY {name}")
    try:
        rows = db.query(sql, tuple(args))
    except sqlite3.OperationalError as exc:
        if sources is None or 'no such table: json_each' not in str(exc):
            raise
        # 兼容精简 SQLite。逐条筛相同的来源，不能因缺少 JSON 扩展退回未过滤统计。
        out: dict[str, float] = {}
        with db._lock:
            for row in db.connect().execute(f"SELECT {bucket}, uid, scope, credits {window}", args[:-1]):
                if row[0] and row[2] in sources.get(row[1], ()):
                    out[row[0]] = out.get(row[0], 0.0) + float(row[3] or 0)
        return out
    return {str(row[name]): float(row['income'] or 0) for row in rows if row[name]}


def _credits_hourly(day: str, realm: str | None) -> list[dict]:
    """积分收支按小时（固定 24 桶补零，issue #285）。

    支出取 `usage_hourly.credit`：它与 `usage_daily` 由同一处写入累计，
    所以按小时求和与按天求和天然一致；收入按余额查询发生的小时归档。
    """
    rf = ' AND realm = ?' if realm in ('cn', 'global') else ''
    rargs: tuple = (realm,) if rf else ()
    expense: dict[int, float] = {}
    for r in db.query(
        'SELECT hour, COALESCE(SUM(credit),0) AS credit FROM usage_hourly '
        f'WHERE day = ?{rf} GROUP BY hour',
        (day,) + rargs,
    ):
        expense[int(r['hour'])] = float(r['credit'] or 0)
    income = _credit_income(day, day, realm, hourly=True)
    out: list[dict] = []
    for h in range(24):
        inc = income.get(f'{day} {h:02d}', 0.0)
        exp = expense.get(h, 0.0)
        out.append({'day': day, 'hour': h, 'income': inc, 'expense': exp, 'net': inc - exp})
    return out


@router.get('/credits')
def credits_flow(days: int = 30, realm: str | None = None,
                 start: str | None = None, end: str | None = None,
                 user: dict = Depends(security.current_user)) -> dict:
    """积分收支：按天给出收入与支出，并给出今日 / 近 7 天 / 区间合计。

    ## 收入口径（近似值，界面须如实说明，不要假装是精确账本）

    收入是 `credits.record_balance` 在**真的向腾讯查了一次余额、且比上次查询
    增加**时写下的流水。它覆盖签到 / 活跃 / 旅行等所有渠道（这些渠道大多不在
    上游日志里打数额），但有两个已知近似：

      · 两次查询之间「先增后耗」、净额不为正时，那笔增加不会被记下；
      · 长时间无人打开面板 / 无人刷新积分时，期间的多次增加会**合并**记到
        下一次查询那一刻所在的日期。

    ## 支出口径

    `usage_daily.credit` 是每次调用上游返回的真实扣费（`usage.credit`）当日合计，
    精确到每次请求。两个口径精度不同，所以不把「净额」当作唯一结论，而是收入 /
    支出 / 净额三项都列。
    """
    lo, hi, d = _range_bounds(days, start, end)
    since = lo
    today = time.strftime('%Y-%m-%d')

    # 支出：usage_daily 带 realm 列，可直接筛
    rf = ' AND realm = ?' if realm in ('cn', 'global') else ''
    rargs: tuple = (realm,) if rf else ()
    expense = {
        str(r['day']): float(r['credit'] or 0)
        for r in db.query(
            'SELECT day, COALESCE(SUM(credit),0) AS credit FROM usage_daily '
            f'WHERE day BETWEEN ? AND ?{rf} GROUP BY day',
            (lo, hi) + rargs,
        )
    }
    # 今天的单日视图只查一次收入，让图表与合计使用相同的目录、账单和日界。
    hourly = (_credits_hourly(today, realm)
              if d == 1 and lo == hi == today else None)
    income = ({today: sum(point['income'] for point in hourly)} if hourly is not None
              else _credit_income(since, hi, realm, hourly=False))

    # 补齐每一天（含无数据的日子），折线才不会断成两截
    first = datetime.date.fromisoformat(lo)
    daily: list[dict] = []
    for i in range(d):
        day = (first + datetime.timedelta(days=i)).isoformat()
        inc = income.get(day, 0.0)
        exp = expense.get(day, 0.0)
        daily.append({'day': day, 'income': inc, 'expense': exp, 'net': inc - exp})

    week_from = _since(7)

    def _sum(rows: list[dict]) -> dict:
        inc = sum(r['income'] for r in rows)
        exp = sum(r['expense'] for r in rows)
        return {'income': inc, 'expense': exp, 'net': inc - exp}

    # 范围只有一天时按小时下探（issue #285）：`daily` 只有今天一行，折线图只会
    # 剩一个孤点，看不出「今天什么时候进、什么时候花」。沿用用量趋势图已确立的
    # 粒度规则（days=1 → hour，固定 24 桶补零，见 /stats/hourly）。
    # 多日范围不返回 hourly —— 响应形态与升级前逐字段一致。
    return {
        'days': d,
        'from': daily[0]['day'] if daily else lo,
        'to': hi,
        'today': _sum([r for r in daily if r['day'] == today]),
        'week': _sum([r for r in daily if r['day'] >= week_from]),
        'total': _sum(daily),
        'daily': daily,
        'granularity': 'hour' if hourly is not None else 'day',
        **({'hourly': hourly} if hourly is not None else {}),
    }


@router.get('/by-model')
def by_model(days: int = 30, realm: str | None = None,
             start: str | None = None, end: str | None = None,
             user: dict = Depends(security.current_user)) -> list[dict]:
    """按模型聚合。realm 非空时只统计该版本。"""
    lo, hi, _span = _range_bounds(days, start, end)
    rf = ' AND realm = ?' if realm in ('cn', 'global') else ''
    args = (lo, hi) + ((realm,) if rf else ())
    rows = db.query(
        'SELECT model AS name, SUM(requests) AS requests, '
        'SUM(prompt_tokens) AS prompt_tokens, SUM(completion_tokens) AS completion_tokens, '
        'COALESCE(SUM(credit),0) AS credit, SUM(cost) AS cost, '
        'COALESCE(SUM(CASE WHEN cost IS NULL THEN requests ELSE 0 END),0) AS unpriced '
        f'FROM usage_daily WHERE day BETWEEN ? AND ?{rf} GROUP BY model '
        'ORDER BY SUM(prompt_tokens + completion_tokens) DESC',
        args,
    )
    # 输出速率来自请求日志（issue #214）：与上面的用量表**同区间不同源**，
    # 所以只给「两边都有」的模型补字段；日志里完全没有的模型给 null（显示 —）。
    tmap = _throughput_by_model(days, realm, start, end)
    out = []
    for r in rows:
        name = r['name'] or '未知'
        out.append({
            'name': name,
            'requests': int(r['requests'] or 0),
            'prompt_tokens': int(r['prompt_tokens'] or 0),
            'completion_tokens': int(r['completion_tokens'] or 0),
            'credit': float(r['credit'] or 0),
            # 费用（元）；None = 这个模型没收录价目（如 glm / kimi），显示「—」
            'cost': None if r['cost'] is None else float(r['cost']),
            'unpriced_requests': int(r['unpriced'] or 0),
            **tmap.get(name, {'tokens_per_sec': None, 'throughput_samples': 0}),
        })
    return out


@router.get('/by-account')
def by_account(days: int = 30, realm: str | None = None,
               start: str | None = None, end: str | None = None,
               limit: int = 1000, user: dict = Depends(security.current_user)) -> dict:
    """按「日期 × 账号」聚合请求数、token 与积分（issue #402）。

    数据源是请求日志：`usage_daily` 没有账号维度，补也不该在汇总表里做（账号可由
    回填晚到）。账号列形如 `昵称(uid8)`，这里拆出 `nickname` / `uid8` 方便外部消费；
    未回填的行（account 为空）不计入——宁可少一行，也不把「不知道是谁」摊到某个号上。

    自定义日期与 `days` 同一套范围解析（issue #257）；`limit` 默认 1000 行，
    超出时 `truncated=true`，按日期倒序、当天积分从高到低取。
    """
    import re as _re
    lo, hi, _span = _range_bounds(days, start, end)
    rf = " AND COALESCE(realm, 'cn') = ?" if realm in ('cn', 'global') else ''
    capped = max(1, min(int(limit or 1000), 5000))
    args: tuple = (db.day_start_ts(lo), db.day_start_ts(hi) + 86400)
    if rf:
        args += (realm,)
    rows = db.query(
        f"SELECT {db.day_sql('ts')} AS day, account, COUNT(*) AS requests, "
        'SUM(COALESCE(prompt_tokens,0) + COALESCE(completion_tokens,0)) AS tokens, '
        'COALESCE(SUM(credit),0) AS credit, SUM(cost) AS cost '
        'FROM request_logs '
        "WHERE ts >= ? AND ts < ? AND account IS NOT NULL AND account <> ''"
        f'{rf} GROUP BY day, account ORDER BY day DESC, credit DESC LIMIT ?',
        args + (capped + 1,),
    )
    notes = _notes_by_uid8()
    items: list[dict] = []
    for r in rows[:capped]:
        label = db.clean_account_label(r['account'])
        m = _re.match(r'^(.*)\(([A-Za-z0-9_-]{4,16})\)$', label)
        uid8 = m.group(2) if m else ''
        items.append({
            'day': str(r['day'] or ''),
            'account': label,
            'nickname': (m.group(1).strip() if m else label),
            'uid8': uid8,
            'note': notes.get(uid8.lower(), ''),
            'requests': int(r['requests'] or 0),
            'tokens': int(r['tokens'] or 0),
            'credit': float(r['credit'] or 0),
            'cost': None if r['cost'] is None else float(r['cost']),
        })
    return {'items': items, 'total': len(rows), 'truncated': len(rows) > capped,
            'from': lo, 'to': hi}


@router.get('/by-account-model')
def by_account_model(days: int = 30, realm: str | None = None,
                     start: str | None = None, end: str | None = None,
                     limit: int = 2000, user: dict = Depends(security.current_user)) -> dict:
    """按「账号 × 模型」聚合（issue #369 第 2 点）。

    回答「哪个号在跑哪些模型、各花了多少」——排障与成本分摊都用得上。数据源是
    请求日志（账号是异步回填的，汇总表没有这个维度）；模型取映射后的名字，
    映射为空时回退请求名。未回填账号的行不计。
    """
    import re as _re
    lo, hi, _span = _range_bounds(days, start, end)
    rf = " AND COALESCE(realm, 'cn') = ?" if realm in ('cn', 'global') else ''
    capped = max(1, min(int(limit or 2000), 10000))
    args: tuple = (db.day_start_ts(lo), db.day_start_ts(hi) + 86400)
    if rf:
        args += (realm,)
    rows = db.query(
        "SELECT account, COALESCE(NULLIF(TRIM(mapped_model), ''), model) AS model_name, "
        'COUNT(*) AS requests, '
        'SUM(COALESCE(prompt_tokens,0) + COALESCE(completion_tokens,0)) AS tokens, '
        'COALESCE(SUM(credit),0) AS credit, SUM(cost) AS cost '
        'FROM request_logs '
        "WHERE ts >= ? AND ts < ? AND account IS NOT NULL AND account <> ''"
        f'{rf} GROUP BY account, model_name ORDER BY tokens DESC LIMIT ?',
        args + (capped + 1,),
    )
    notes = _notes_by_uid8()
    items: list[dict] = []
    for r in rows[:capped]:
        label = db.clean_account_label(r['account'])
        m = _re.match(r'^(.*)\(([A-Za-z0-9_-]{4,16})\)$', label)
        uid8 = m.group(2) if m else ''
        items.append({
            'account': label,
            'nickname': (m.group(1).strip() if m else label),
            'uid8': uid8,
            'note': notes.get(uid8.lower(), ''),
            'model': str(r['model_name'] or '未知'),
            'requests': int(r['requests'] or 0),
            'tokens': int(r['tokens'] or 0),
            'credit': float(r['credit'] or 0),
            'cost': None if r['cost'] is None else float(r['cost']),
        })
    return {'items': items, 'total': len(rows), 'truncated': len(rows) > capped,
            'from': lo, 'to': hi}


@router.get('/by-key')
def by_key(days: int = 30, realm: str | None = None,
           start: str | None = None, end: str | None = None,
           user: dict = Depends(security.current_user)) -> list[dict]:
    """按密钥聚合。realm 非空时只统计该版本。

    密钥本身不分版本（同一把密钥可调两个版本），这里筛的是「该密钥在该版本上
    的调用量」——所以同一把密钥在两个版本下都会出现，数字各是各的。这是如实
    反映架构，不是重复计数。
    """
    lo, hi, _span = _range_bounds(days, start, end)
    rf = ' AND u.realm = ?' if realm in ('cn', 'global') else ''
    args = (lo, hi) + ((realm,) if rf else ())
    rows = db.query(
        'SELECT COALESCE(k.name, u.key_id || "") AS name, SUM(u.requests) AS requests, '
        'SUM(u.prompt_tokens) AS prompt_tokens, SUM(u.completion_tokens) AS completion_tokens, '
        'COALESCE(SUM(u.credit),0) AS credit, SUM(u.cost) AS cost, '
        'COALESCE(SUM(CASE WHEN u.cost IS NULL THEN u.requests ELSE 0 END),0) AS unpriced '
        'FROM usage_daily u LEFT JOIN api_keys k ON k.id = u.key_id '
        f'WHERE u.day BETWEEN ? AND ?{rf} GROUP BY u.key_id '
        'ORDER BY SUM(u.prompt_tokens + u.completion_tokens) DESC',
        args,
    )
    return [
        {
            'name': r['name'] or '未知',
            'requests': int(r['requests'] or 0),
            'prompt_tokens': int(r['prompt_tokens'] or 0),
            'completion_tokens': int(r['completion_tokens'] or 0),
            'credit': float(r['credit'] or 0),
            'cost': None if r['cost'] is None else float(r['cost']),
            'unpriced_requests': int(r['unpriced'] or 0),
        }
        for r in rows
    ]


@router.get('/upstream')
async def upstream_stats(user: dict = Depends(security.current_user)) -> dict:
    """上游自己那份统计（`/v1/stats`，issue #59）。

    **口径与这一页其它数字不同，界面上必须分开摆**：本页的汇总 / 趋势 / 按模型 /
    按密钥都来自本网关的库、只含经过本网关的调用、且跟时段选择器走；这里返回的是
    上游进程自己的累计（含**直连 7863** 的调用），并且是从上游启动算起，没有时段
    可言。用户要看「原有那把密钥用了多少」只能从这里看——那把密钥直连上游，
    本网关看不见它。

    取不到时返回 `available=False` 与原因（上游没起来 / 版本太旧没这个端点 /
    api_key 不一致），界面据此说明，而不是显示一片空白让人以为「用量是 0」。
    """
    return await wb2api.get_upstream_stats()


# ── 实时指标：当前并发 / RPM / 近 3 分钟走势 ──────────────────────────
#
# 这里的几个数字**各有口径**，混读会得出错误结论，所以先写清：
#
#   * `inflight` 来自上游 `/status` 的 `accounts[].in_flight`，是**此刻**的瞬时值，
#     包含仍在途、还没落库的请求；
#   * `rpm_*` / `peaks` / `series` 全部来自本库 `request_logs`，只含**已完成**的
#     请求（`ts` 是开始时刻，`latency_ms` 是耗时）。所以这里算出来的峰值天然略低
#     于真实瞬时峰值——正在跑的那几个还没写进库。
#   * 与同页「今日 / 本周」那类累计值更是两回事：那些跟时段选择器走，这些永远只
#     看「刚才」。

# 峰值要扫整个时段的 `request_logs`，窗口越长越贵；同一时段的界面每 5 秒刷一次，
# 不缓存就变成每 5 秒一次全窗口扫描。缓存 60 秒足够——峰值本来就是分钟级指标。
_PEAK_CACHE: dict[int, tuple[float, dict]] = {}


def _per_account_limit() -> dict[str, int]:
    """上游「每个账号的在途上限」，按 realm 取不同的键。

    * `pool.max_in_flight` —— 国内版（`cn`）单账号上限；
    * `pool.max_in_flight_global` —— **国际版账号**的上限。名字里的 global 指的是
      realm（国际版），不是「整个池子」，与全池并发总数无关。

    ⚠️ 两个键的 0 **语义不同**（见 `server/services/wb2api.py` 的 `_INT_RANGES`
    注释与上游 `cmd/server/config.go`）：
      · `max_in_flight` 的 0 = **不限**（上游池子层 `if limit <= 0` 直接不限制）；
      · 只有 `max_in_flight_global` 的 0/负数会被上游归一化成 2。
    这里对 `cn` 用 0 表示「不限」——调用方据此把 capacity 视为未知；对 global
    仍按 2 归一化。缺省（配置里没有该键）按上游默认：cn=3、global=2。
    """
    default = {'cn': 3, 'global': 2}          # 上游 config.go 的默认值
    try:
        raw = json.loads(config.UPSTREAM_CONFIG.read_text(encoding='utf-8'))
        # 类型兜底：`pool` 被手改成字符串/数组时 `.get()` 会抛 AttributeError，
        # 而它在 try 之外会让 /api/stats/realtime 变 500（实时条每秒轮询一次）。
        pool = raw.get('pool') if isinstance(raw, dict) else None
        if not isinstance(pool, dict):
            pool = {}
    except Exception:  # noqa: BLE001 - 配置缺失 / 损坏都不该让整页 500
        pool = {}

    def pick(name: str, fallback: int, *, zero_means_unlimited: bool) -> int:
        try:
            n = int(pool.get(name, fallback))
        except (TypeError, ValueError):
            return fallback
        if n > 0:
            return n
        return 0 if zero_means_unlimited else 2

    return {'cn': pick('max_in_flight', default['cn'], zero_means_unlimited=True),
            'global': pick('max_in_flight_global', default['global'],
                           zero_means_unlimited=False)}

    def pick(name: str) -> int:
        try:
            n = int(pool.get(name) or 2)
        except (TypeError, ValueError):
            n = 2
        return n if n > 0 else 2

    return {'cn': pick('max_in_flight'), 'global': pick('max_in_flight_global')}


def _request_spans(rows) -> list[tuple[float, float]]:
    """把日志行还原成请求**真正占用的时间区间** `[ts - latency, ts)`。

    `request_logs.ts` 是写完日志那一刻（≈请求结束），`latency_ms` 是从请求进来
    到结束的耗时——`gateway._record()` 里这两行挨着算。方向搞反的代价不是「差
    一点」：一条 30 秒的流式请求会被画到它结束之后的两个桶里。
    """
    spans: list[tuple[float, float]] = []
    for row in rows:
        ts = float(row['ts'] or 0)
        dur = max(0.0, float(row['latency_ms'] or 0) / 1000.0)
        # 零时长（`latency_ms` 为 0 或 NULL）按 1 毫秒处理，与 `_peaks` 同口径。
        # 现实命中面不小：403 拦截、429、400、`/v1/models` 这些早退路径记的
        # latency 就是 0。不补这一毫秒的话，同一批数据会出现「峰值卡显示 2、
        # 曲线那一格显示 0」的自相矛盾。
        spans.append((ts - max(dur, 0.001), ts))
    return spans


def _max_overlap(spans) -> int:
    """区间最大重叠数（半开区间：同一时刻先结束后开始，首尾相接不算并发）。"""
    events: list[tuple[float, int]] = []
    for begin, end in spans:
        events.append((begin, 1))
        events.append((end, -1))
    events.sort(key=lambda e: (e[0], e[1]))
    current = 0
    peak = 0
    for _t, delta in events:
        current += delta
        if current > peak:
            peak = current
    return peak


def _peaks(days: int) -> dict:
    """窗口内的并发峰值与 RPM 峰值，结果缓存 60 秒。

    并发用区间重叠扫描：每个请求占 `[ts - latency, ts)`，求最大重叠数。同一时刻
    先结束后开始（事件排序里 -1 在 +1 之前），半开区间不会把首尾相接的两个请求
    重复计成一个并发。方向见下面 SQL 里的注释——`ts` 是结束时刻。

    **为什么不用 Python 排序事件**：第一版是把整段窗口的 `(ts, latency_ms)` 全拉进
    内存再拼 2N 个事件排序。20 万行日志时实测 90 天窗口要 **1.8 秒 / 74 MB**，而
    日志表只增不减 —— 这是随数据量线性恶化、最终把面板拖死的写法。

    改成让 SQLite 做排序与扫描：`UNION ALL` 出「开始 +1 / 结束 -1」两类事件，按
    `(t, delta)` 排序（`-1` 排在 `+1` 前，正是半开区间要的次序），再用窗口函数求
    前缀和的最大值。全程不把行搬进 Python，内存只取决于聚合结果行数。
    """
    key = max(1, min(90, int(days)))
    hit = _PEAK_CACHE.get(key)
    now = time.time()
    if hit and now - hit[0] < 60:
        return hit[1]

    since = _epoch_since(key)
    # 并发峰值：开始 +1 / 结束 -1，按时刻排序后求前缀和的最大值（区间最大重叠）。
    #
    # 区间是 `[ts - latency, ts)`：`ts` 是请求**结束**的时刻（见 `gateway._record()`
    # 里 `log_ts` 与 `latency` 那两行），所以开始端要往前推 latency，而不是往后——按
    # `[ts, ts + latency)` 铺会把每条请求推到它结束之后，一条 30 秒的流式请求会在图上
    # 「再忙半分钟」。
    #
    # 三个坑都在下面这条 SQL 里，改之前先读：
    #   1. `COALESCE(latency_ms, 0)`：历史记录与非流式请求的 latency_ms 可能是
    #      NULL，`ts - NULL` 是 NULL，那行就永远不会开始。
    #   2. `ts * 1.0`：`ts` 是整数、`ts - ms/1000.0` 是浮点，而 SQLite 的
    #      `ORDER BY` **先按类型再按值**（整数整体排在浮点之前）。不统一类型的话
    #      同一时刻的「开始」会排到「结束」之后，前缀和先减后加、峰值恒为 0。
    #   3. 零时长请求（latency_ms 为 NULL / 0）的开始与结束是**同一时刻**。此时
    #      `ORDER BY t, d` 让 -1 排在 +1 之前，前缀和先减后加、峰值看不到它。
    #      所以零时长按「极小但非零」的时长处理（1 毫秒）：并发峰值是「同一时刻
    #      最多几条请求在处理」，一条已经在跑的请求至少要算 1。
    row = db.query_one(
        """
        WITH ev AS (
            SELECT ts * 1.0 - MAX(COALESCE(latency_ms, 0), 1) / 1000.0 AS t, 1 AS d
              FROM request_logs WHERE ts >= ?
            UNION ALL
            SELECT ts * 1.0 AS t, -1 FROM request_logs WHERE ts >= ?
        ),
        running AS (
            SELECT d, SUM(d) OVER (ORDER BY t, d) AS cur FROM ev
        )
        SELECT COALESCE(MAX(cur), 0) AS peak FROM running
        """, (since, since))
    peak = int((row or {'peak': 0})['peak'] or 0)

    # RPM 峰值：某一分钟最多几条（按开始时刻分桶）
    row = db.query_one(
        'SELECT COUNT(*) AS n FROM request_logs WHERE ts >= ? '
        'GROUP BY ts / 60 ORDER BY n DESC LIMIT 1', (since,))
    rpm_peak = int((row or {'n': 0})['n'] or 0)
    row = db.query_one('SELECT COUNT(*) AS n FROM request_logs WHERE ts >= ?', (since,))
    samples = int((row or {'n': 0})['n'] or 0)

    out = {'concurrency': peak, 'rpm': rpm_peak, 'samples': samples}
    _PEAK_CACHE[key] = (now, out)
    return out


# `_series` 的结果缓存。实时条每 1 秒刷一次，而这段是同步 CPU + 同步 sqlite
# （持全局 `db._lock`），高流量下单次可达几十毫秒 —— 每秒重算会与同进程的
# `/v1` 转发抢锁。缓存 1 秒：前端本来就 1 秒一取，等于同一秒内的重复调用免费。
#
# 键里带 (window, step)：将来若别处用不同参数调，不会互相串味。
_SERIES_TTL = 1.0
_series_cache: dict[tuple[int, int], tuple[float, dict]] = {}


def _series(window: int = 180, step: int = 15) -> dict:
    """近 `window` 秒的「每分钟完成数」与**并发**序列，每 `step` 秒一个桶。

    三处刻意的算法选择：

    1. 桶边界对齐到**绝对时间**（`step` 的整数倍）。若用 `now - window` 当起点，
       每次刷新 `now` 都在变，整条窗口跟着平移，同一批请求被切进不同桶——画出来
       的曲线每一轮都不一样，看起来像「数据在乱跳」。
    2. 并发取**桶内最大重叠**（同时最多几条），不是「有几条请求碰过这一格」。后者
       会把同一格里先后完成的两条算成 2，哪怕它们从不同时在跑。
    3. `rpm` 按**完成时刻**落桶：它回答的是「这一格完成了多少条」，与并发不是同一
       量纲，别把它当「请求数」和并发相加。
    """
    cache_key = (window, step)
    cached = _series_cache.get(cache_key)
    if cached is not None and time.time() - cached[0] < _SERIES_TTL:
        return cached[1]

    now = int(time.time())
    end = (now // step + 1) * step
    start = end - window
    nb = max(1, window // step)
    # 多取一个窗口：长请求可能早于 start 开始（它的 ts 是结束时刻）
    rows = db.query('SELECT ts, latency_ms FROM request_logs WHERE ts >= ?',
                    (start - max(60, window),))
    spans = _request_spans(rows)

    rpm = [0] * nb
    for row in rows:
        ts = float(row['ts'] or 0)
        if ts >= start:
            rpm[min(nb - 1, int((ts - start) // step))] += 1

    # 并发：每个桶取「桶内区间最大重叠」（同一格里先后完成的两条不算并发）。
    #
    # 旧写法对**每个桶**都把全部 spans 裁剪一遍再重新排序 —— O(桶数 × N log N)，
    # 而 N 是「整个取数窗口的请求数」。12 个桶、100 rps 时实测 95 ms/秒；这段是
    # 同步 CPU + 同步 sqlite（持全局 `db._lock`），跑在 async 端点里会卡住事件
    # 循环、连带拖慢同进程的 /v1 转发。
    #
    # 优化：**先按桶归拢**（每条 span 只进入它真正覆盖的那些桶），再在每桶内部
    # 排序求最大重叠。桶内条数远小于全局 N，总代价 ≈ O(N + Σ nᵢ log nᵢ)。
    # 跨桶的长请求会被放进多个桶，但那是它真实占用的时间，不是重复计算。
    buckets: list[list[tuple[float, float]]] = [[] for _ in range(nb)]
    for begin, finish in spans:
        if finish <= start or begin >= end:
            continue
        lo = max(0, int((begin - start) // step))
        # `finish` 落在桶边界上时，那个桶不含它（半开区间）
        hi = min(nb - 1, int((finish - start - 1e-9) // step))
        for i in range(lo, hi + 1):
            b0 = float(start + i * step)
            buckets[i].append((max(begin, b0), min(finish, b0 + step)))
    conc = [_max_overlap(b) if b else 0 for b in buckets]
    out = {'window': window, 'step': step, 'start': start, 'end': end,
           'rpm': rpm, 'concurrency': conc}
    _series_cache[cache_key] = (time.time(), out)
    return out


# 上游 `/status` 的短缓存（只给实时指标用）。
#
# 为什么必须缓存：前端每 **1 秒**拉一次这个接口，而 `wb2api.get_status()` 每次都
# 新建一次 HTTP 往返（连接超时 3 秒 / 读超时 10 秒）。上游挂掉时，每一次轮询都要
# 等满超时才返回 —— 实测 30 个并发请求耗时 3.7 秒，期间 worker 全被占住，面板其他
# 操作也跟着卡。上游正常时这个往返只有几毫秒，缓存同样省下不必要的连接。
#
# 取值取舍：
#   · **成功**缓存 2 秒：`in_flight` 是「此刻」的量，缓存太久会让数字明显滞后；
#     1 秒轮询 + 2 秒缓存，最坏滞后 2 秒，肉眼无感。
#   · **失败**缓存 15 秒：上游挂掉时最该避免的是「每个轮询都等满超时」。15 秒足够
#     挡住轮询风暴，又能在上游恢复后及时反映出来（用户也会看到它自己恢复）。
#
# 注意只在这个端点内用：其它调用点（账号页、多分组查询）需要各自口径的实时值，
# 不能被这里的缓存影响。
_STATUS_OK_TTL = 2.0
_STATUS_FAIL_TTL = 15.0
_status_cache: tuple[float, dict] | None = None


async def _upstream_status_cached() -> dict:
    """带短缓存的上游 `/status`（失败缓存更久）。"""
    global _status_cache
    now = time.time()
    if _status_cache is not None:
        at, payload = _status_cache
        ttl = _STATUS_OK_TTL if payload.get('connected') else _STATUS_FAIL_TTL
        if now - at < ttl:
            return payload
    payload = await wb2api.get_status()
    _status_cache = (now, payload)
    return payload


@router.get('/realtime')
async def realtime(days: int | None = None,
                   user: dict = Depends(security.current_user)) -> dict:
    """实时并发 / RPM / 峰值 / 近 3 分钟走势。

    取上游 `/status` 失败时**不抛错**：`rpm_*` / `peaks` / `series` 只依赖本库，
    上游挂了它们照样有效。这时返回 `available=False` 与原因，界面把「在途」和
    「容量」标成未知，其余照常显示——比整块空白更有用（上游挂掉的时候，用户正是
    最想知道「刚才还在处理多少请求」的时候）。
    """
    span = max(1, min(90, int(days or 1)))
    now = int(time.time())
    minute = db.query_one('SELECT COUNT(*) AS n FROM request_logs WHERE ts > ?',
                          (now - 60,))
    five = db.query_one('SELECT COUNT(*) AS n FROM request_logs WHERE ts > ?',
                        (now - 300,))
    three = db.query_one('SELECT COUNT(*) AS n FROM request_logs WHERE ts > ?',
                         (now - 180,))
    out: dict = {
        'available': False,
        'days': span,
        'updated_at': now,
        # 客户端在途：面板正在处理、还没把响应写完的条数（含流式全过程、含排队）。
        # 与下面 available 时的 `inflight`（上游槽位占用）是两个视角，界面上分开展示。
        'client_inflight': inflight.current(),
        'rpm_60': int((minute or {'n': 0})['n'] or 0),
        'rpm_5m': round(int((five or {'n': 0})['n'] or 0) / 5.0, 1),
        'rpm_3m': round(int((three or {'n': 0})['n'] or 0) / 3.0, 1),
        'peaks': _peaks(span),
        'series': _series(),
    }
    status = await _upstream_status_cached()
    if not status.get('connected'):
        out['error'] = str(status.get('error') or '上游不可达')
        return out

    accounts = status.get('accounts') or []
    limits = _per_account_limit()
    # 配置刚保存时可能还没生效。只采用上游回报的上限，避免把尚未分配的名额扣掉。
    single = status.get('single_account')
    active = wb2api.active_account_state(status)
    per_realm = active['limit'] if active else 0
    if isinstance(single, dict) and single.get('enabled') is True:
        per_realm = 1
    counted_realms = {'cn': 0, 'global': 0}
    upstream = 0
    busy = 0
    # 上限按 realm 算：国际版账号走 `max_in_flight_global`，国内版走 `max_in_flight`。
    # 用「账号数 × 单一上限」在混合池里会多算——本项目的默认池就是 cn + global 混合。
    capacity = 0
    # `cn` 上限为 0 = 上游「不限」：只要有 cn 账号，总容量就是未知，不能用
    # 「账号数 × 0 = 0」报出去（那会显示「上限 0」而实际不限）。
    unbounded = False
    for account in accounts:
        try:
            n = int(account.get('in_flight') or 0)
        except (TypeError, ValueError):
            n = 0
        upstream += n
        if n > 0:
            busy += 1
        # 切换模式之前已开始的请求仍在运行，只有上限需要按版本去重。
        realm = 'global' if account.get('realm') == 'global' else 'cn'
        if per_realm:
            if counted_realms[realm] >= per_realm:
                continue
            counted_realms[realm] += 1
        limit = limits[realm]
        if realm == 'cn' and limit <= 0:
            unbounded = True
        capacity += limit
    out.update({
        'available': True,
        'inflight': upstream,
        'busy_accounts': busy,
        'accounts_total': len(accounts),
        'per_account_limit': limits['cn'],
        'per_account_limit_global': limits['global'],
        # None = 不限（cn 的 max_in_flight 为 0）。前端据此显示「不限」而不是数字。
        'capacity': None if unbounded else capacity,
        'full_accounts': int(status.get('in_flight_full') or 0),
        'healthy': int(status.get('healthy') or 0),
        'sticky': int(status.get('sticky_sessions') or 0),
    })
    return out

"""Typed, account-scoped refresh backoff and durable warnings."""
from __future__ import annotations

import asyncio
from collections import Counter
import hashlib
import logging
import math
from pathlib import Path
import re
import threading
import time
import weakref

from .. import config, db, upstreamsvc
from ..logsafe import redact_log_text
from . import accountcache, wb2api

_task: asyncio.Task | None = None
MIN_WAIT, MAX_WAIT = 300, 21600
# 与随包上游的 0045 保护策略一致。独立目录组没有自己的上游进程。
_REPEAT_WINDOW, _REVIEW_THRESHOLD = 300, 3
# 页面每 30 秒心跳一次，后台采集循环也是 30 秒。缓存略短于心跳，既能让同一
# 时间窗内的多个标签页共享一次分组状态拉取，又不会把暂停/恢复状态压太久。
WARNINGS_CACHE_TTL = 20.0
_WARNINGS_LIMIT = 200
_RISK_TASK_KINDS = (
    'keepalive', 'checkin', 'travel', 'activity', 'user-resource', 'school', 'cat', 'taskrun',
)

# warnings() 的短 TTL 缓存。缓存的是「所有 realm」的完整快照（缓存键不含
# realm），这样后台 all_groups 循环与不同版本页面可以共享同一次计算；realm
# 只是在返回前做一次内存投影。缓存写入/读取由线程锁保护，单次计算由
# 每个事件循环各自的 asyncio.Lock 串行化，避免多标签页同时打满上游。
_warnings_cache: dict[tuple, tuple[float, dict]] = {}
_warnings_locks: 'weakref.WeakKeyDictionary[object, asyncio.Lock]' = weakref.WeakKeyDictionary()
_warnings_state_lock = threading.Lock()


def _clear_warnings_cache() -> None:
    """作废所有预警快照；任何会改变 account_risk_events 的写操作都必须调用。"""
    with _warnings_state_lock:
        _warnings_cache.clear()


def _cached_warnings(key: tuple) -> dict | None:
    now = time.time()
    with _warnings_state_lock:
        entry = _warnings_cache.get(key)
        if entry is None:
            return None
        expires_at, payload = entry
        if expires_at <= now:
            _warnings_cache.pop(key, None)
            return None
        return payload


def _store_warnings(key: tuple, payload: dict) -> None:
    with _warnings_state_lock:
        _warnings_cache[key] = (time.time() + WARNINGS_CACHE_TTL, payload)


def _warnings_lock() -> asyncio.Lock:
    """为当前事件循环取一把锁。

    unittest 会在同一个进程里反复 ``asyncio.run``，全局 asyncio.Lock 一旦
    在旧循环上等待过就会拒绝跨循环使用；按循环分桶可以同时服务测试与线上
    单循环。WeakKeyDictionary 让测试创建的循环可以正常回收。
    """
    loop = asyncio.get_running_loop()
    with _warnings_state_lock:
        lock = _warnings_locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            _warnings_locks[loop] = lock
        return lock


def initialize() -> int:
    db.execute('''CREATE TABLE IF NOT EXISTS account_risk_events (
        id TEXT PRIMARY KEY, scope TEXT NOT NULL, uid TEXT NOT NULL,
        nickname TEXT NOT NULL, realm TEXT NOT NULL, operation TEXT NOT NULL,
        http_status INTEGER NOT NULL, ts INTEGER NOT NULL, historical INTEGER NOT NULL,
        acknowledged INTEGER NOT NULL DEFAULT 0, action_error TEXT NOT NULL DEFAULT '',
        protection_active INTEGER NOT NULL DEFAULT 0, detail TEXT NOT NULL DEFAULT '')''')
    with db._lock:
        columns = {row['name'] for row in db.query('PRAGMA table_info(account_risk_events)')}
        for name in ('pause_until', 'needs_review', 'failures', 'last_failure_at'):
            if name not in columns:
                db.execute(f'ALTER TABLE account_risk_events ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0')
        if 'detail' not in columns:
            db.execute("ALTER TABLE account_risk_events ADD COLUMN detail TEXT NOT NULL DEFAULT ''")
        db.execute('CREATE INDEX IF NOT EXISTS idx_risk_scope_realm_ts '
                   'ON account_risk_events(scope, realm, ts DESC, id)')
        db.execute("CREATE INDEX IF NOT EXISTS idx_refresh_pause ON account_risk_events(scope, uid, last_failure_at) "
                   "WHERE operation='token_refresh' AND http_status=429")
        enabled = db.get_setting('account_risk_enabled_at')
        if not isinstance(enabled, int) or enabled <= 0:
            enabled = int(time.time())
            db.set_setting('account_risk_enabled_at', enabled)
    return enabled


def scope_of(directory: Path | str | None) -> str:
    return str(Path(directory or config.AUTH_DIR).resolve())


def _groups() -> list[dict]:
    return [g for g in upstreamsvc.list_upstreams() if g.get('auth_dir')]


def _group(directory: Path | str | None) -> dict | None:
    return next((g for g in _groups() if scope_of(g['auth_dir']) == scope_of(directory)), None)


def is_risk_pause(account: dict) -> bool:
    risk = account.get('refresh_risk') or {}
    return bool(risk.get('needs_review') or int(risk.get('until') or 0) > time.time())


def record(directory: Path | str | None, account: dict, operation: str, status: int,
           ts: int, *, historical: bool = False, detail: str = '') -> tuple[str, bool]:
    initialize()
    scope, uid = scope_of(directory), str(account.get('uid') or '')
    clean_detail = redact_log_text(detail, 300)
    ident = hashlib.sha256(f'{scope}\0{uid}\0{operation}\0{status}\0{ts}'.encode()).hexdigest()[:32]
    with db._lock:
        conn = db.connect()
        cursor = conn.execute('''INSERT OR IGNORE INTO account_risk_events
            (id,scope,uid,nickname,realm,operation,http_status,ts,historical,detail)
            VALUES (?,?,?,?,?,?,?,?,?,?)''',
            (ident, scope, uid, str(account.get('nickname') or uid), account.get('realm') or 'cn',
             operation, status, ts, int(historical), clean_detail))
        inserted = cursor.rowcount == 1
        if not inserted and clean_detail:
            conn.execute("UPDATE account_risk_events SET detail=? WHERE id=? AND detail=''",
                         (clean_detail, ident))
        conn.commit()
    _clear_warnings_cache()
    return ident, inserted


def observe_pause(directory: Path | str | None, account: dict) -> None:
    """Import structured metadata, including expired warnings; never parse reasons."""
    risk = account.get('refresh_risk') or {}
    ts = int(risk.get('last_failure_at') or 0)
    if ts <= 0:
        return
    scope, uid = scope_of(directory), str(account['uid'])
    record(scope, account, 'token_refresh', 429, ts)
    # 迟到的失败仍可查阅，但不能覆盖之后的保护或复核结果。
    with db._lock:
        if db.query_one('''SELECT 1 FROM account_risk_events WHERE scope=? AND uid=? AND
                operation='token_refresh' AND http_status=429 AND last_failure_at>? LIMIT 1''', (scope, uid, ts)):
            return
        db.execute('''UPDATE account_risk_events SET pause_until=?,needs_review=?,failures=?,last_failure_at=?,
            protection_active=? WHERE scope=? AND uid=? AND operation='token_refresh' AND http_status=429''',
            (int(risk.get('until') or 0), int(bool(risk.get('needs_review'))), int(risk.get('failures') or 0),
             ts, int(is_risk_pause(account)), scope, uid))
    _clear_warnings_cache()


def _ordered_pause(account: dict, before: dict | None, current: dict | None, *, incomplete: bool = False) -> dict:
    """网络等待期间可能发生暂停或复核。只对有冲突的账号保留更新的结果。"""
    if current is None:
        return account
    risk = account.get('refresh_risk') or {}
    incoming, last = int(risk.get('last_failure_at') or 0), current['last_failure_at']
    # 残缺名单可补充暂停，但无法确认原有等待或人工复核已经解除。
    # 在这里合并，让批量任务、预警和历史日志重放读取同一份保护状态。
    preserve = incomplete and current['paused']
    if not preserve and (incoming > last or (before == current and (not incoming or incoming == last))):
        return account
    if incoming >= last and current['paused'] and is_risk_pause(account):
        # 同秒可收到不同的等待时间。无论哪个回执先到，都必须满足较长的等待和人工复核。
        until = max(current['until'], int(risk.get('until') or 0))
        current = {**current, 'until': until, 'last_failure_at': incoming,
                   'retry_after_sec': max(0, until - incoming),
                   'needs_review': current['needs_review'] or bool(risk.get('needs_review')),
                   'failures': max(current['failures'], int(risk.get('failures') or 0))}
    return {**account, 'refresh_risk': current}


async def _remote_status(group: dict, scope: str) -> dict:
    before = _recorded_pauses(scope)
    status = await wb2api.get_status(base_url=group['base_url'], api_key=upstreamsvc.forward_api_key(group))
    if not status.get('connected'):
        return {**status, 'accounts': []}
    after = _recorded_pauses(scope)
    accounts = []
    for account in status.get('accounts') or []:
        uid = str(account.get('uid') or '')
        accounts.append(_ordered_pause(account, before.get(uid), after.get(uid),
                                       incomplete=status.get('status_error') == 'incomplete'))
    return {**status, 'accounts': accounts}


async def paused_targets(directory: Path | str | None) -> set[str]:
    initialize()
    scope = scope_of(directory)
    group = _group(directory)
    status = {} if group is None or upstreamsvc.uses_local_group_pool(group) else await _remote_status(group, scope)
    return _sync_pauses(scope, status)


async def batch_status(group: dict) -> dict:
    """同批检查共享一次网关状态。复用暂停同步的时序校验，出站前仍核对本地最新暂停。"""
    initialize()
    scope = scope_of(group['auth_dir'])
    status = await _remote_status(group, scope)
    _sync_pauses(scope, status)
    return status


def _sync_pauses(scope: str, status: dict) -> set[str]:
    # Cached deadlines expire during outages too. Old protection_active flags
    # and reason prefixes cannot create permanent automatic stops.
    protected = {r['uid'] for r in db.query('''SELECT DISTINCT uid FROM account_risk_events
        WHERE scope=? AND (pause_until>? OR needs_review=1)''', (scope, int(time.time())))}
    if status.get('connected'):
        for account in status.get('accounts') or []:
            uid = str(account.get('uid') or '')
            # 残缺响应可能重复同一个 UID。后续缺失保护字段的行不能撤销本批刚确认的暂停。
            active = is_risk_pause(account)
            if status.get('status_error') == 'incomplete' and uid in protected and not active:
                continue
            observe_pause(scope, account)
            if active:
                protected.add(uid)
            else:
                protected.discard(uid)
                db.execute('''UPDATE account_risk_events SET protection_active=0,pause_until=0,needs_review=0
                    WHERE scope=? AND uid=?''', (scope, uid))
                _clear_warnings_cache()
    return protected


async def paused(uid: str, directory: Path | str | None) -> bool:
    return uid in await paused_targets(directory)


def paused_cached(uid: str, directory: Path | str | None) -> bool:
    """只读本端风险表判断暂停，不向上游拉状态。

    分组账号池（issue #510）直连前只需按目录和 uid 查询，不必枚举全部分组。
    """
    if not uid:
        return False
    initialize()
    scope = scope_of(directory)
    row = db.query_one(
        'SELECT 1 FROM account_risk_events WHERE scope=? AND uid=? '
        'AND (pause_until>? OR needs_review=1) LIMIT 1',
        (scope, uid, int(time.time())))
    return row is not None


def local_pauses(directory: Path | str) -> dict[str, dict]:
    """同址分组的 /status 一次读出本目录所有生效中的暂停。"""
    initialize()
    return _recorded_pauses(scope_of(directory), active_only=True)


def _recorded_pauses(scope: str, *, active_only: bool = False, uid: str | None = None) -> dict[str, dict]:
    """每个账号只取最后一次确认的暂停。复核后保留同一事件的解除状态。"""
    now = int(time.time())
    sql = '''SELECT uid,pause_until,needs_review,failures,last_failure_at
        FROM account_risk_events WHERE scope=? AND operation='token_refresh' AND http_status=429
        AND ts=last_failure_at'''
    args = [scope]
    if uid is not None:
        sql += ' AND uid=?'
        args.append(uid)
    if active_only:
        sql += ' AND (pause_until>? OR needs_review=1)'
        args.append(now)
    rows = db.query(sql, args)
    return {row['uid']: {
        'paused': bool(row['needs_review'] or row['pause_until'] > now),
        'until': row['pause_until'], 'needs_review': bool(row['needs_review']),
        'failures': row['failures'], 'last_failure_at': row['last_failure_at'],
        'retry_after_sec': max(0, row['pause_until'] - row['last_failure_at']),
    } for row in rows}


def _pause_local(group: dict, account: dict, ident: str, ts: int, wait: int, *,
                 replay: bool, inserted: bool) -> bool:
    """管理端自己选号的分组在本目录内执行限时暂停，不向共享网关发送 UID。"""
    scope, uid = scope_of(group['auth_dir']), account['uid']
    with db._lock:
        row = db.query_one('''SELECT pause_until,needs_review,failures,last_failure_at
            FROM account_risk_events WHERE scope=? AND uid=? AND operation='token_refresh'
            AND http_status=429 ORDER BY last_failure_at DESC LIMIT 1''', (scope, uid))
        if row is None:
            return False
        until, review, failures, last = row
        now = int(time.time())
        # 已处理、过期或乱序的日志不能延长暂停，也不能撤销一次人工恢复。
        if replay and (not inserted or ts <= last or ts + wait <= now):
            return bool(review or until > now)
        if not review and ts >= until:
            # 只计到期后短时间内再次触发的轮次。并发收到的 429 仅延长截止时间。
            failures = failures + 1 if until and ts <= until + _REPEAT_WINDOW else 1
            review = failures >= _REVIEW_THRESHOLD
        # 与网关一致，整秒持久化时不能提前放行最后不足一秒的等待。
        until = max(until, (ts if replay else math.ceil(time.time())) + wait)
        db.execute('''UPDATE account_risk_events SET pause_until=?,needs_review=?,failures=?,
            last_failure_at=?,protection_active=1 WHERE scope=? AND uid=?
            AND operation='token_refresh' AND http_status=429''',
            (until, int(review), failures, max(last, ts), scope, uid))
        db.execute("UPDATE account_risk_events SET acknowledged=0,action_error='' WHERE id=?", (ident,))
    _clear_warnings_cache()
    accountcache.invalidate(group['id'])
    return True


async def pause_refresh(uid: str, directory: Path | str | None, *, ts: int | None = None,
                        retry_after: int = MIN_WAIT, detail: str = '') -> bool:
    now = int(time.time()) if ts is None else ts
    group = _group(directory)
    local_group = upstreamsvc.uses_local_group_pool(group)
    path = Path(scope_of(directory))
    account = next((a for a in wb2api.list_auth_accounts(path) if a.get('uid') == uid), None)
    if account is None and local_group:
        # 同址分组还兼容 uid 位于顶层的旧格式，保护范围要与本地选号一致。
        from . import grouppool
        account = next((a for a in grouppool._load_group_accounts(path) if a['uid'] == uid), None)
    if account is None:
        return False
    ident, inserted = record(directory, account, 'token_refresh', 429, now, detail=detail)
    if group is None:
        db.execute('UPDATE account_risk_events SET action_error=? WHERE id=?', ('group_unavailable', ident))
        return False
    wait = max(MIN_WAIT, min(MAX_WAIT, retry_after))
    if ts is not None and (ts + wait <= time.time()
                           or wb2api.account_expiry(account.get('refresh_succeeded_at')) > ts):
        # 启动会重放最近两天的任务。时限已过或后续已成功刷新时只留告警，
        # 不再从重放时刻开始新一轮等待，也不撤销任何已有的保护。
        return paused_cached(uid, directory)
    if local_group:
        return _pause_local(group, account, ident, now, wait, replay=ts is not None, inserted=inserted)
    if ts is not None:
        status = await _remote_status(group, str(path))
        live = next((a for a in status.get('accounts') or [] if str(a.get('uid')) == uid), {})
        observe_pause(directory, {**account, **live})
        # Native callbacks already applied these events. Replayed logs must not
        # extend holds or undo recovery, even when a deadline has already passed.
        if not inserted or ts + wait <= time.time() or wb2api.account_expiry(live.get('refresh_succeeded_at')) > ts:
            return is_risk_pause(live) if live else paused_cached(uid, directory)
    else:
        db.execute('UPDATE account_risk_events SET acknowledged=0 WHERE id=?', (ident,))
    before = _recorded_pauses(str(path), uid=uid).get(uid)
    if ts is not None and before and before['last_failure_at'] >= ts:
        return before['paused']
    ok, _, code, payload = await wb2api.set_refresh_risk(uid, wait,
        base_url=group['base_url'], api_key=upstreamsvc.forward_api_key(group))
    if ok and isinstance(payload.get('refresh_risk'), dict):
        payload = _ordered_pause(payload, before, _recorded_pauses(str(path), uid=uid).get(uid))
        observe_pause(directory, {**account, **payload})
        db.execute('UPDATE account_risk_events SET action_error=? WHERE id=?', ('', ident))
        return is_risk_pause(payload)
    # Older gateways remain warning-only: never rename files or set manual_disabled.
    db.execute('UPDATE account_risk_events SET action_error=? WHERE id=?', (code if not ok else 'pause_unconfirmed', ident))
    return False


def classify_task(event: dict) -> tuple[str, int] | None:
    message, kind = str(event.get('message') or ''), str(event.get('kind') or '')
    if kind not in _RISK_TASK_KINDS or event.get('level') in ('ok', 'credit', 'info'):
        return None
    # 重试中间态不是最终结果（issue #405）：上游偶发 5xx 时先记一条
    # 「— 5s 后重试(1/3)」，同一轮往往随后成功。这类行会长期留在容器日志
    # 末尾被反复重放，据此告警等于噪音。
    if '后重试' in message:
        return None
    # 此处可触发暂停，只认错误状态字段。任务号、积分、过期时间等也可能恰好为 429。
    http = re.search(r'\bhttp(?:/\d+(?:\.\d+)?)?(?:\s*[:=]\s*|\s+)(\d{3})\b', message, re.I)
    status = int(http.group(1)) if http else None
    if status == 429 or (status is None and re.match(r'^\s*(?:refresh:\s*)?429(?:\s|:|$)', message, re.I)):
        refresh = kind == 'keepalive' or message.lower().startswith('refresh:')
        return ('token_refresh' if refresh else kind, 429)
    if status is not None:
        return (kind, status) if 500 <= status < 600 else None
    if 'grant credits failed' in message:
        return kind, 500
    return None


def _backfill_details(rows, *, ambiguous_prefixes: set[str] | None = None) -> dict[str, str]:
    """一次性为多行历史预警补齐 detail。

    旧实现对每一行单独 ``SELECT ... LIMIT 1`` + ``UPDATE``；一次 200 行的 GET
    会放大成数百条 SQL。这里按 (ts, kind, uid/uid 前缀) 批量取候选日志，
    一次查询后在内存里匹配，再用一次 executemany 写回。找不到的行保留空串。
    """
    details: dict[str, str] = {}
    pending: list[tuple[str, int, str, str, str, int]] = []
    for row in rows:
        raw = str(row['detail'] or '') if 'detail' in row.keys() else ''
        if raw:
            details[str(row['id'])] = redact_log_text(raw, 300)
            continue
        uid = str(row['uid'] or '')
        if not uid or not row['scope'] or row['action_error'] in ('account_id_ambiguous', 'account_not_found'):
            details[str(row['id'])] = ''
            continue
        pending.append((str(row['id']), int(row['ts'] or 0), str(row['operation']), uid,
                        str(row['scope']), int(row['http_status'])))
    if not pending:
        return details

    ts_values = sorted({p[1] for p in pending})
    operations = {p[2] for p in pending}
    # 各种定时任务的 refresh 阶段都可能触发令牌预警，只按分类后的操作匹配。
    kind_values = list(_RISK_TASK_KINDS) if 'token_refresh' in operations else sorted(operations)
    uid_values = sorted({p[3] for p in pending} | {p[3][:8] for p in pending})
    scopes = sorted({p[4] for p in pending})
    def marks(values: list) -> str:
        return ','.join('?' for _ in values)

    logs = db.query(
        'SELECT scope,ts,kind,uid,level,message FROM task_logs '
        f'WHERE ts IN ({marks(ts_values)}) AND kind IN ({marks(kind_values)}) '
        f'AND scope IN ({marks(scopes)}) '
        f'AND uid IN ({marks(uid_values)}) AND message<>\'\' ORDER BY id ASC',
        (*ts_values, *kind_values, *scopes, *uid_values),
    )
    found: dict[tuple[str, int, str, str, int], set[str]] = {}
    for log in logs:
        classified = classify_task(dict(log))
        if not classified:
            continue
        key = (log['scope'], int(log['ts']), classified[0], log['uid'], classified[1])
        found.setdefault(key, set()).add(redact_log_text(log['message'], 300))

    updates: list[tuple[str, str]] = []
    for ident, ts, operation, uid, scope, status in pending:
        candidates = found.get((scope, ts, operation, uid, status))
        if not candidates and uid[:8] not in (ambiguous_prefixes or ()):
            candidates = found.get((scope, ts, operation, uid[:8], status))
        # 同一秒同状态的不同失败无法区分。宁可留空，不把别的失败原因写成事实。
        clean = next(iter(candidates)) if candidates and len(candidates) == 1 else ''
        details[ident] = clean
        if clean:
            updates.append((clean, ident))
    if updates:
        db.executemany("UPDATE account_risk_events SET detail=? WHERE id=? AND detail=''", updates)
    return details


async def handle_tasks(events: list[dict], directory: Path | str | None = None) -> None:
    enabled = initialize()
    if directory is not None:
        target = Path(scope_of(directory))
        dir_accounts = [(target, a) for a in wb2api.list_auth_accounts(target)]
    else:
        seen_scopes: set[str] = set()
        dir_accounts = []
        for raw_dir in [config.AUTH_DIR, *(g['auth_dir'] for g in _groups())]:
            sc = scope_of(raw_dir)
            if sc in seen_scopes:
                continue
            seen_scopes.add(sc)
            dir_accounts.extend((Path(sc), a) for a in wb2api.list_auth_accounts(Path(sc)))
    fallback_dir = directory or config.AUTH_DIR
    for event in events:
        classified = classify_task(event)
        if not classified or not event.get('uid'):
            continue
        uid_prefix = str(event['uid'])
        matches = [(d, a) for d, a in dir_accounts
                   if str(a.get('uid') or '').startswith(uid_prefix)]
        operation, status = classified
        ts = int(event.get('ts') or 0)
        if ts <= 0:
            continue
        detail = str(event.get('message') or '')
        if len(matches) != 1:
            ident, _ = record(fallback_dir, {'uid': uid_prefix}, operation, status, ts,
                              historical=ts < enabled, detail=detail)
            db.execute('UPDATE account_risk_events SET action_error=? WHERE id=?',
                       ('account_id_ambiguous' if matches else 'account_not_found', ident))
            continue
        matched_dir, matched_acct = matches[0]
        if operation == 'token_refresh' and status == 429 and ts >= enabled:
            await pause_refresh(matched_acct['uid'], matched_dir, ts=ts, detail=detail)
        else:
            record(matched_dir, matched_acct, operation, status, ts,
                   historical=ts < enabled, detail=detail)


def _warning_severity(operation: str, status: int, active: bool) -> str:
    """分级只用于页面降噪；保护性暂停仍是最高优先级。"""
    if active:
        return 'critical'
    if operation == 'taskrun' and int(status or 0) >= 500:
        # 面板发起的一键执行失败通常只影响一次批量任务，不应该在主页常驻。
        return 'info'
    return 'warning'


def _project_warnings(payload: dict, realm: str | None) -> dict:
    """把「全部 realm」的缓存快照投影成调用方要的版本。"""
    if realm in ('cn', 'global'):
        items = [item for item in payload['items'] if item['realm'] == realm]
        total = payload['realm_totals'].get(realm, 0)
    else:
        items = list(payload['items'])
        total = payload['total']
    return {'items': items, 'failed_groups': payload['failed_groups'], 'total': total}


def _warning_rows(scope: str, *, include_acknowledged: bool, active_only: bool):
    """保护中的账号不受历史条数限制。普通记录先过滤再按版本各取一页。"""
    now = int(time.time())
    # 同一账号的旧记录也可能带着当前暂停标志，只有最后一次失败对应本次暂停。
    current = ("operation='token_refresh' AND http_status=429 AND ts=last_failure_at "
               "AND (needs_review=1 OR pause_until>?)")
    queries = [f'SELECT * FROM account_risk_events WHERE scope=? AND {current}']
    args: list = [scope, now]
    filters = ''
    if active_only or not include_acknowledged:
        filters += ' AND acknowledged=0'
    if active_only:
        filters += ' AND historical=0'
    # 在同一条语句中读取，确认或恢复操作不会造成两次查询之间的漏项、重复。
    for realm in ('cn', 'global'):
        queries.append(
            'SELECT * FROM (SELECT * FROM account_risk_events WHERE scope=? AND realm=? '
            f'AND NOT ({current}){filters} ORDER BY ts DESC, id LIMIT ?)')
        args.extend((scope, realm, now, _WARNINGS_LIMIT))
    return db.query(' UNION ALL '.join(queries), args)


async def _collect_warnings(*, group_id: int | None, all_groups: bool,
                            include_acknowledged: bool, active_only: bool) -> dict:
    initialize()
    from . import tasklog
    notes = db.account_notes()
    groups = _groups() if all_groups else [upstreamsvc.default_upstream() if group_id is None else upstreamsvc.get_upstream(group_id)]
    items, failed_groups, total = [], [], 0
    realm_totals: dict[str, int] = {}
    for group in groups:
        if not group or not group.get('auth_dir'):
            continue
        scope = scope_of(group['auth_dir'])
        local_group = upstreamsvc.uses_local_group_pool(group)
        # 共享网关只加载默认账号目录，导入它的快照会把同 UID 的预警串到别组。
        status = {'connected': True} if local_group else await _remote_status(group, scope)
        connected = status.get('connected') is True
        complete = connected and status.get('status_error') != 'incomplete'
        if not complete:
            failed_groups.append(group['name'])
        pool = {str(a.get('uid')): a for a in status.get('accounts') or []}
        local = {a['uid']: a for a in wb2api.list_auth_accounts(Path(scope))}
        for uid, account in pool.items():
            observe_pause(scope, {**local.get(uid, {}), **account})
        rows = _warning_rows(scope, include_acknowledged=include_acknowledged, active_only=active_only)
        seen_paused: set[str] = set()
        visible = []
        for row in rows:
            known = complete or (connected and row['uid'] in pool)
            risk = (pool.get(row['uid'], {}).get('refresh_risk') or {}) if known and not local_group else {
                'until': row['pause_until'], 'needs_review': bool(row['needs_review']),
                'failures': row['failures'], 'last_failure_at': row['last_failure_at']}
            token_warning = row['operation'] == 'token_refresh' and row['http_status'] == 429
            active = is_risk_pause({'refresh_risk': risk}) and token_warning and row['ts'] == risk.get('last_failure_at')
            if active_only and not (active or (not row['acknowledged'] and not row['historical'])):
                # SQL 会带上「有暂停标记」的候选行；若上游状态已恢复且已确认，
                # 这里只做最后一道状态校验，不再承担全量筛选。
                continue
            if row['acknowledged'] and not active and not include_acknowledged:
                continue
            if active and row['uid'] in seen_paused:
                continue
            # 计数必须在**所有过滤之后**：issue #405 的现场是「确认后列表清空、
            # 但接口仍返回 total=4」，前端拿 total 做角标，于是怎么点都消不掉。
            # total / realm_totals 都只统计本次真正返回的条目。
            total += 1
            realm_totals[row['realm']] = realm_totals.get(row['realm'], 0) + 1
            if active:
                seen_paused.add(row['uid'])
            visible.append((row, active, risk, known))
        # 两个版本及全部暂停合并后可能超过一页，控制每批 SQL 参数数量。
        details = {}
        prefixes = Counter(uid[:8] for uid in local.keys() | pool.keys())
        ambiguous = {prefix for prefix, count in prefixes.items() if count > 1}
        for start in range(0, len(visible), _WARNINGS_LIMIT):
            batch = visible[start:start + _WARNINGS_LIMIT]
            details.update(_backfill_details([row for row, _, _, _ in batch], ambiguous_prefixes=ambiguous))
        for row, active, risk, known in visible:
            detail = details.get(str(row['id']), '')
            nickname = str(local.get(row['uid'], {}).get('nickname') or row['nickname'] or row['uid'])
            items.append({k: row[k] for k in ('id', 'uid', 'realm', 'operation', 'http_status', 'ts', 'action_error')} |
                         {'nickname': nickname, 'note': notes.get(str(row['uid'] or ''), ''),
                          'detail': detail, 'detail_cn': tasklog.translate_message(detail) if detail else '',
                          'paused': active if known else None, 'pause_until': risk.get('until', 0),
                          'needs_review': bool(risk.get('needs_review')), 'failures': risk.get('failures', 0),
                          'severity': _warning_severity(row['operation'], row['http_status'], active),
                          'group': group['name'], 'historical': bool(row['historical']), 'acknowledged': bool(row['acknowledged'])})
    return {'items': sorted(items, key=lambda x: x['ts'], reverse=True),
            'failed_groups': failed_groups, 'total': total, 'realm_totals': realm_totals}


async def warnings(*, group_id: int | None = None, all_groups: bool = False, realm: str | None = None,
                   include_acknowledged: bool = False, active_only: bool = False) -> dict:
    """读取预警快照。

    缓存键不包含 realm：缓存保存全 realm 结果，返回前只做内存投影。这样后台
    ``warnings(all_groups=True, active_only=True)`` 与仪表盘/账号页（带 realm）
    能命中同一条缓存；``active_only`` 仍由 SQL 过滤，缓存里不会存 200 行历史。
    """
    initialize()
    key = (group_id, bool(all_groups), bool(include_acknowledged), bool(active_only))
    cached = _cached_warnings(key)
    if cached is not None:
        return _project_warnings(cached, realm)
    async with _warnings_lock():
        cached = _cached_warnings(key)
        if cached is not None:
            return _project_warnings(cached, realm)
        payload = await _collect_warnings(group_id=group_id, all_groups=all_groups,
                                          include_acknowledged=include_acknowledged,
                                          active_only=active_only)
        _store_warnings(key, payload)
        return _project_warnings(payload, realm)


async def resume(ident: str) -> tuple[bool, str]:
    initialize()
    row = db.query_one('SELECT * FROM account_risk_events WHERE id=?', (ident,))
    if row is None:
        return False, '预警不存在'
    group = _group(row['scope'])
    if group is None:
        return False, '分组不可用'
    if row['operation'] != 'token_refresh' or row['http_status'] != 429:
        return False, '该预警不对应令牌刷新暂停'

    def newer_pause() -> bool:
        return db.query_one('''SELECT 1 FROM account_risk_events
            WHERE scope=? AND uid=? AND last_failure_at>? LIMIT 1''',
            (row['scope'], row['uid'], row['ts'])) is not None

    changed = '保护暂停记录已变化，请刷新后重新复核'
    if newer_pause():
        return False, changed
    if not upstreamsvc.uses_local_group_pool(group):
        ok, message, _, payload = await wb2api.clear_refresh_risk(row['uid'], base_url=group['base_url'],
            api_key=upstreamsvc.forward_api_key(group))
        if not ok:
            return False, message
        if is_risk_pause(payload):
            return False, '暂停尚未解除'
    # 等待上游期间可能又收到一次限流，旧的复核不能覆盖较新的暂停。
    with db._lock:
        if newer_pause():
            return False, changed
        db.execute('''UPDATE account_risk_events SET pause_until=0,needs_review=0,protection_active=0,failures=0
            WHERE scope=? AND uid=?''', (row['scope'], row['uid']))
    _clear_warnings_cache()
    accountcache.invalidate(group['id'])
    return True, ''


async def note_refresh_success(uid: str, directory: Path | str | None, *, local_only: bool = False) -> None:
    initialize()
    if not db.query_one('SELECT id FROM account_risk_events WHERE scope=? AND uid=? AND failures>0 LIMIT 1',
                        (scope_of(directory), uid)):
        return
    group = _group(directory)
    if group and upstreamsvc.uses_local_group_pool(group):
        # 旧请求的迟到成功不能冲掉另一请求刚设置的暂停或人工复核。
        db.execute('''UPDATE account_risk_events SET failures=0,pause_until=0,protection_active=0
            WHERE scope=? AND uid=? AND operation='token_refresh' AND http_status=429
            AND needs_review=0 AND pause_until<=?''', (scope_of(directory), uid, int(time.time())))
        _clear_warnings_cache()
        accountcache.invalidate(group['id'])
    elif group and not local_only:
        await wb2api._admin_account_call(uid, 'refresh-risk/success', base_url=group['base_url'],
            api_key=upstreamsvc.forward_api_key(group))


def acknowledge(ident: str) -> bool:
    initialize()
    with db._lock:
        conn = db.connect()
        cursor = conn.execute('UPDATE account_risk_events SET acknowledged=1 WHERE id=?', (ident,))
        conn.commit()
    if cursor.rowcount == 1:
        _clear_warnings_cache()
    return cursor.rowcount == 1


async def _replay_recent_tasks() -> None:
    # 只处理仍在配置中的目录。旧行、无目录容器和已删除分组不能在重启后
    # 按 uid 猜测来源，也不能根据数据库中保存的任意路径去读取账号文件。
    scopes = {scope_of(config.AUTH_DIR), *(scope_of(group['auth_dir']) for group in _groups())}
    placeholders = ','.join('?' for _ in _RISK_TASK_KINDS)
    rows = db.query(
        f"SELECT * FROM task_logs WHERE scope<>'' AND ts>=? AND kind IN ({placeholders}) "
        "AND level IN ('error','warn') "
        "AND (message LIKE '%429%' OR message LIKE '%http%' OR message LIKE '%grant credits failed%') "
        "ORDER BY ts DESC, id DESC LIMIT 500",
        (int(time.time()) - 48 * 3600, *_RISK_TASK_KINDS),
    )
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        if row['scope'] in scopes:
            grouped.setdefault(row['scope'], []).append(dict(row))
    for scope, events in grouped.items():
        await handle_tasks(events, directory=Path(scope))


async def _loop() -> None:
    initialize()
    try:
        await _replay_recent_tasks()
    except Exception as exc:
        logging.getLogger(__name__).warning('账号预警历史任务读取失败：%s', type(exc).__name__)
    while True:
        try:
            # 与页面顶栏使用同一份 active_only 快照：后台循环既是状态采集，
            # 也顺带为多标签页提供 20 秒缓存，避免每个标签页各自拉一遍分组状态。
            await warnings(all_groups=True, active_only=True)
        except Exception as exc:
            logging.getLogger(__name__).warning('账号保护预警采集失败：%s', type(exc).__name__)
        await asyncio.sleep(30)


def start() -> None:
    global _task
    if _task is None or _task.done():
        _task = asyncio.get_running_loop().create_task(_loop())


def stop() -> None:
    if _task:
        _task.cancel()

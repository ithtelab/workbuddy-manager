"""实时积分的短期缓存 + 积分变动留痕。

为什么要缓存：积分需要直接调腾讯接口。网关 /status 的 credits 只是调度估计，
会随请求扣减，不能当作实时账单。每次打开页面都全量查询会给腾讯带来
不必要的请求，账号多时更明显，也可能触发限流。

因此加一层 TTL 缓存：TTL 内的重复查询直接命中缓存，超过 TTL 才真正请求。
手动「刷新积分」可传 force=True 绕过缓存。命中缓存时会明确标记，
前端据此区分「实时」与「缓存」，不让滞后的数字伪装成刚查到的。

积分变动留痕：签到 / 活跃上报 / 猫猫旅行等都会让余额增加，但上游只在
旅行领奖时打印具体数额，签到与活跃都不打。因此常规查询成功后比对积分包和余额，
识别新增收入。队列的严格核验只读取实时汇总，不更新这份基线。
（只记增加：减少是消耗，不属于"积分获取"。）
"""
from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import time
import uuid
import weakref
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from .. import config, db, upstreamsvc
from . import accountcache, poolbalance, realm, tencent, upstreamerrors

# 同一 UID 可在不同分组使用个人和企业账单。凭证变化仅清除本目录的余额。
# 到期列表跟着积分一起缓存：两者出自同一次账单请求，分开放会出现「余额是刚查的、
# 到期时间还是上一分钟那次查询的」这种自相矛盾的展示。
class _CacheEntry(NamedTuple):
    at: float
    ok: bool
    credits: int | float | None
    message: str
    expiries: list[dict]
    owner: str
    # 仅驻留进程内。上游自行换发凭证后，同一账单也不能命中旧会话的余额。
    credential: bytes
    version: realm.Realm
    breakdown: dict[str, float] | None = None
    revision: str = ''
    started: float = 0

    def display(self) -> dict:
        if not self.ok or self.credits is None:
            return {}
        meta: dict = {'credit_checked_at': int(self.at)}
        if self.breakdown:
            meta['credit_breakdown'] = self.breakdown.copy()
        return meta


_cache: dict[str, dict[str, _CacheEntry]] = {}
TTL_SECONDS = 60


@dataclass
class _Checks:
    started: int = 0
    active: int = 0
    published: _CacheEntry | None = None


# 只让最后发起的查询修改登录标记和快照。重登/续期后忽略旧凭证的迟到结果，
# 避免并发打开多个页面的一批 401 被当成多次独立确认。
_pending_checks: dict[tuple[str, str], _Checks] = {}


class _CreditWait(NamedTuple):
    # 明确的服务端等待也约束管理员复核。普通失败只给页面心跳退避。
    retry_at: float = 0
    auto_at: float = 0
    restricted: bool = False


# 并发打开多个页面时，后一页等首个查询填入缓存或退避，不再同时发起相同请求。
# 不跨事件循环使用 asyncio.Lock；没人使用的锁自动释放。
_read_locks: weakref.WeakValueDictionary = weakref.WeakValueDictionary()
# 仅记录账单作用域、会话摘要和截止时间。账号目录、版本、企业或凭证变化后不复用。
_waits: dict[tuple[str, str, bytes], _CreditWait] = {}
_WAIT_LIMIT = 8192
_WAIT_PREFIX = 'credits-retry:'


def _wait_setting(scope: str, uid: str, credential: bytes) -> str:
    # settings 只存毫秒截止时间。二次摘要不暴露账号、路径或能和别处日志关联的会话指纹。
    return _WAIT_PREFIX + hashlib.sha256(json.dumps([scope, uid, credential.hex()]).encode()).hexdigest()


def _save_wait(key: str, until: float) -> None:
    """各面板进程合并服务端明确的等待，不依赖定时清理。只在收到等待时写库。"""
    now = int(time.time() * 1000)
    deadline = math.ceil(until * 1000)
    if not now < deadline <= now + 86_401_000:
        return
    try:
        with db._lock, db.connect() as conn:
            conn.execute("DELETE FROM settings WHERE key GLOB ? AND CAST(value AS INTEGER)<=?",
                         (_WAIT_PREFIX + '*', now))
            cur = conn.execute('''INSERT INTO settings(key, value)
                SELECT ?, ? WHERE EXISTS (SELECT 1 FROM settings WHERE key=?)
                   OR (SELECT COUNT(*) FROM settings WHERE key GLOB ?) < ?
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
                WHERE CAST(settings.value AS INTEGER) < CAST(excluded.value AS INTEGER)''',
                               (key, str(deadline), key, _WAIT_PREFIX + '*', _WAIT_LIMIT))
            if not cur.rowcount and not conn.execute('SELECT 1 FROM settings WHERE key=?', (key,)).fetchone():
                logging.getLogger(__name__).warning('账单等待记录已达上限，本次等待仅在当前进程生效')
    except (OSError, sqlite3.Error):
        logging.getLogger(__name__).warning('无法保存账单等待记录，本次等待仅在当前进程生效')


class _Restriction(NamedTuple):
    at: float
    identity: bytes
    filename: str
    session: str


# 余额查询明确返回政策限制时，/status 可能尚未同步。只短暂提示，不改上游停用位，
# 不写设置、日志、令牌或原始响应。允许继续实时核验，超时等其它失败不延长有效期。
_restrictions: dict[tuple[str, str], _Restriction] = {}
_RESTRICTED_RE = re.compile(r'^(?:企业额度)?查询失败 account_restricted\b')


def restricted_message(message: str) -> bool:
    return bool(_RESTRICTED_RE.match(str(message or '')))


def _clear_restriction(key: tuple[str, str]) -> None:
    if _restrictions.pop(key, None) is not None:
        accountcache.invalidate_billing()


# 余额快照持久化在 settings 表，重启后仍能继续比对
_SNAP_KEY = 'credits_snapshot'

# 单次余额增加的记录上限，避免异常值刷屏（正常任务收益都远小于此）
_MAX_DELTA = 1_000_000


def session_scope(auth_dir: str | Path | None = None) -> str:
    """登录态属于目录内的账号。分组重命名、重新绑定上游、切换账单均不改变归属。"""
    path = Path(auth_dir or config.AUTH_DIR)
    try:
        path = path.resolve()
    except (OSError, RuntimeError):
        path = path.absolute()
    # 设置表及企业微信事件中不写目录、线路、企业标识或凭证。
    return hashlib.sha256(os.fsencode(os.path.normcase(path))).hexdigest()


def _billing_realm(auth: dict) -> realm.Realm | None:
    return None if auth.get('realm_unavailable') else realm.routable_realm(auth)


def _billing_scope(auth: dict, auth_dir: str | Path | None = None) -> str:
    """只用账单身份和目录做来源标记，不将凭据或宿主机路径写入设置表。"""
    directory = auth_dir or auth.get('_risk_auth_dir') or config.AUTH_DIR
    domain = str(auth.get('domain') or '').strip()
    # 路由开关只决定当前能否查询，不改变已登记的版本和账单归属。
    version = realm.stored_realm(auth)
    stored = auth.get('_stored_realm', version)
    source = (str(Path(directory)), stored, version, realm.billing_base(version), domain,
              str(auth.get('enterprise_id') or '').strip())
    return hashlib.sha256(json.dumps(source).encode()).hexdigest()


def _cached_item(uid: str, scope: str | None) -> _CacheEntry | None:
    item = _cache.get(uid, {}).get(scope or _billing_scope({}))
    if item and item.version == realm.GLOBAL and not realm.global_enabled():
        return None
    return item


def cached_credits(uid: str, *, scope: str | None = None,
                   credential: bytes | None = None) -> tuple[bool, int | float | None, str, list[dict]] | None:
    """命中未过期的缓存则返回，否则 None。"""
    item = _cached_item(uid, scope)
    if not item or (credential is not None and item.credential != credential):
        return None
    if not 0 <= time.time() - item.at <= TTL_SECONDS:
        return None
    return item.ok, item.credits, item.message, item.expiries


def cached_display(account: dict, directory: Path) -> dict:
    """只给同一文件、同一版本且金额一致的网关快照补充账单元数据。"""
    uid = str(account.get('uid') or '')
    filename, revision = account.get('file'), account.get('account_revision')
    if (not uid or uid not in _cache or not filename or not revision
            or type(account.get('credits')) not in (int, float)
            or account.get('auth_status') or _billing_realm(account) is None or _locally_expired(account)):
        return {}
    scope = _billing_scope(account, directory)
    item = _cached_item(uid, scope)
    if (not item or item.revision != revision or item.credits != account['credits']
            or not 0 <= time.time() - item.at <= TTL_SECONDS):
        return {}
    # 同尺寸、同修改时间原位换证时文件版本可能相同。只对金额和版本均匹配的
    # 少量快照复核完整会话，不能让上一次登录的分类出现在新账号上。
    state = _file_state(filename, directory)
    with db._lock:
        if (state is not None and item.credential == state[1].encode()
                and item is _cached_item(uid, scope) and 0 <= time.time() - item.at <= TTL_SECONDS):
            return item.display()
    return {}


def _covers_checkin(item: _CacheEntry, done: int) -> bool:
    now = time.time()
    return bool(item.ok and item.credits is not None and item.started >= done
                and 0 <= now - item.at <= TTL_SECONDS
                and all(isinstance(row, dict) and type(row.get('at')) is int and row['at'] > now
                        for row in item.expiries))


def recent_for_checkin(account: dict, directory: Path, done: int) -> bool:
    """批量签到可跳过同一登录在签到之后已查过的余额。无需暴露会话摘要。"""
    uid, filename = str(account.get('uid') or ''), account.get('file')
    if not uid or not filename:
        return False
    scope = _billing_scope(account, directory)
    item = _cached_item(uid, scope)
    if not item or not _covers_checkin(item, done):
        return False
    state = _file_state(filename, directory)
    return bool(state and item.credential == state[1].encode() and item is _cached_item(uid, scope))


def cached_expiring_credits(account: dict) -> tuple[int | float, list[dict]] | None:
    """给本地分组排序。只核对已经解析的账号和内存账单，不触发查账或续期。"""
    uid, filename = str(account.get('uid') or ''), account.get('file')
    if (not uid or uid not in _cache or not isinstance(filename, str) or not filename or filename.endswith('.disabled')
            or not account.get('_risk_auth_dir') or not account.get('access_token')
            or _billing_realm(account) is None or _locally_expired(account)
            or any(account.get(k) for k in ('is_expired', 'needs_relogin', 'invalid_reason', 'auth_status',
                                            'disabled', 'manual_disabled', 'disabled_by_panel'))):
        return None
    scope = _billing_scope(account)
    credential = session_fingerprint(filename, account).encode()
    with db._lock:
        wait = _waits.get((scope, uid, credential))
        if wait and wait.auto_at > time.time():
            return None
        hit = cached_credits(uid, scope=scope, credential=credential)
        if not hit or not hit[0] or not hit[3]:
            return None
        # 来源拆分无法对应到具体批次，不能把模型专属余额计入通用临期排名。
        if (_cache[uid][scope].breakdown or {}).get('model_exclusive'):
            return None
        value = hit[1]
        if type(value) not in (int, float) or value <= 0 or (isinstance(value, float) and not math.isfinite(value)):
            return None
        return value, [entry.copy() for entry in hit[3] if isinstance(entry, dict)]


def cache_age(uid: str, *, scope: str | None = None) -> int | None:
    """缓存已存在多少秒（未命中返回 None），用于界面标注「x 秒前」。"""
    item = _cached_item(uid, scope)
    if not item:
        return None
    return max(0, int(time.time() - item.at))


# ── 余额快照与变动流水 ───────────────────────────────────
def _load_snapshot() -> dict:
    raw = db.get_setting(_SNAP_KEY, None)
    if not raw:
        return {}
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_snapshot(snap: dict) -> None:
    try:
        db.set_setting(_SNAP_KEY, json.dumps(snap, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        pass


def _package_keys(expiries: list[dict] | None) -> list[list[int]] | None:
    """把到期积分包列表转成可持久化的 `[到期时刻, 额度, 到账时刻]` 键。

    第三个字段是上游 CreateTime（epoch 秒）；缺失/旧补丁给 0，记账时回退采集
    时刻。拿不到到期列表返回 None（与「空列表」区分）。
    """
    if not isinstance(expiries, list):
        return None
    out: list[list[int]] = []
    for e in expiries:
        if not isinstance(e, dict):
            continue
        try:
            at = int(e.get('at'))
            amount = int(e.get('amount'))
        except (TypeError, ValueError, OverflowError):
            continue
        try:
            created = int(e.get('created') or 0)
        except (TypeError, ValueError, OverflowError):
            created = 0
        out.append([at, amount, created])
    return sorted(out, key=lambda item: (item[0], item[2]))


def _package_balances(packages: list[list[int]]) -> dict[int, int]:
    """按到期时刻汇总剩余额度；兼容旧快照的两元组。"""
    balances: dict[int, int] = {}
    for item in packages:
        at, amount = int(item[0]), int(item[1])
        balances[at] = balances.get(at, 0) + amount
    return balances


def _migrated_increases(
    before: dict[int, int], after: dict[int, int], legacy: dict[int, int],
    *, old_gap: int, gap: int, fresh: dict[int, int],
) -> tuple[dict[int, int], int]:
    """#622 旧快照只迁移一次。legacy 是用旧规则读取本次回执得到的明细。

    只核销既在旧快照又在旧规则下存在、现在改列其他日期的金额。不同到期日的
    正常消费和充值不能相互抵消。旧规则漏列的部分最多补回两次快照间缩小的缺口。
    """
    # 若有新包恰好沿用旧日期，留下的旧金额应先减掉这部分。移出额仍受
    # 同一份回执在新旧算法下的差值约束，不能把真实消费当作日期迁移。
    moved = sum(max(0, min(amount, before.get(at, 0) + fresh.get(at, 0)) - after.get(at, 0))
                for at, amount in legacy.items())
    missing = max(0, min(old_gap - gap, sum(after.values()) - sum(legacy.values())))
    remaining = moved + missing
    increases = {}
    for at, amount in after.items():
        original = legacy.get(at, 0)
        if amount == original:
            continue
        # 同一批可能同时含有旧包与新包。保留有明确到账时间的新包，即便总余额没变。
        known = fresh.get(at, 0)
        increase = max(known, amount - before.get(at, 0))
        recovered = min(remaining, increase - known, max(0, amount - original))
        increases[at] = increase - recovered
        remaining -= recovered
    return increases, missing


def _expiry_gap(
    previous: dict, old_gap: int, gap: int, dated_decrease: int, projected_decrease: int,
) -> tuple[int, int]:
    """分开记录暂缺日期的额度与原有无日期余额。返回本轮可恢复额和剩余缺失额。"""
    pending = previous.get('missing_expiry_credits', 0)
    if previous.get('partial_packages') is True:
        pending = old_gap  # 兼容 #615 的整份缺口标记。
    if type(pending) is not int or not 0 <= pending <= old_gap:
        pending = 0
    # 明细完全补齐时，旧快照即使没有标记也可按原先的缺口抵扣。
    restored = old_gap if not gap else min(pending, max(0, old_gap - gap))
    # 只有已列出的金额减少且缺口同步增大，或同一回执按旧规则仍有日期，才标记暂缺。
    # 例如 30 分长期无日期，另有 500 分暂缺周期截止，只跟踪这 500 分。
    lost = max(0, min(gap - old_gap, dated_decrease))
    pending = max(0, pending - restored + lost, projected_decrease)
    return restored, min(gap, pending)


def ledger_scope(auth: dict, directory: str | Path | None = None) -> str:
    """长期流水按实际账号目录归属，等价目录写法不能让历史入账消失。"""
    return _billing_scope(auth, Path(directory or auth.get('_risk_auth_dir') or config.AUTH_DIR).resolve())


def _snapshot_bills(raw: object) -> list[dict]:
    """最新一笔仍放在 UID 顶层。仅同 UID 有多份账单时才保留其余来源各自的基线。"""
    if not isinstance(raw, dict):
        return []
    latest = raw.copy()
    older = latest.pop('other_bills', None)
    rows = [latest]
    if isinstance(older, list):
        rows.extend(item.copy() for item in older if isinstance(item, dict)
                    and item.get('billing_scope') and 'other_bills' not in item)
    return rows


def _same_bill(row: dict, scope: str | None, ledger: str | None) -> bool:
    # 存量账单只有原始目录算出的 billing_scope。新增记录优先认规范化后的身份。
    if row.get('ledger_scope'):
        return row['ledger_scope'] == (ledger or scope)
    return row.get('billing_scope') in (scope, ledger or scope)


def _store_bills(snap: dict, uid: str, rows: list[dict]) -> None:
    if not rows:
        snap.pop(uid, None)
        return
    snap[uid] = rows[0]
    if len(rows) > 1:
        snap[uid]['other_bills'] = rows[1:]


def record_balance(uid: str, nickname: str, credits: int | float | None,
                   expiries: list[dict] | None = None, *, scope: str | None = None,
                   owner: str | None = None, ledger: str | None = None,
                   previous_expiries: list[dict] | None = None) -> int | None:
    """记录一次余额；写一条积分获取流水并返回本次入账额度。

    收入判据（issue #393）优先用**积分包出现**而不是余额净增：签到发 100、同一天
    有 100 的旧包到期时，余额净增为 0，只按净增记账会把这次签到收入完全吞掉。
    `expiries.amount` 是套餐剩余额度，会随消费减少。按到期时间汇总后，只记
    剩余额度的正向差额。新增到期桶仍能识别同日旧包到期抵消的签到收入。
    到期列表不可用时回退余额净增。

    首次见到的账号只建立基线、不记流水，否则会把历史余额误报成「刚获得」。
    """
    if not uid or credits is None:
        return None
    try:
        value = int(credits)
    except (TypeError, ValueError, OverflowError):
        return None

    now = int(time.time())
    scope = scope or ledger
    snap = _load_snapshot()
    prev_raw = snap.get(uid)
    bills = _snapshot_bills(prev_raw)
    if bills:
        # 旧版无来源的单笔快照仍可作首次比较，已有来源时绝不跨账单相减。
        prev_raw = next((b for b in bills if _same_bill(b, scope, ledger)), None)
        if prev_raw is None and len(bills) == 1 and not bills[0].get('billing_scope'):
            prev_raw = bills[0]
    previous_value = _snapshot_value(prev_raw)
    prev = int(previous_value) if previous_value is not None else None
    prev_packages = None
    if isinstance(prev_raw, dict):
        raw_packages = prev_raw.get('packages')
        if isinstance(raw_packages, list):
            prev_packages = []
            for item in raw_packages:
                if isinstance(item, list) and len(item) >= 2:
                    try:
                        prev_packages.append([int(item[0]), int(item[1]),
                                              int(item[2]) if len(item) >= 3 else 0])
                    except (TypeError, ValueError, OverflowError):
                        continue
    packages = _package_keys(expiries)
    # 正余额却没有到期数据，不代表已知的空包基线。
    if packages == [] and value > 0:
        packages = None
    if prev_packages == [] and prev is not None and prev > 0:
        prev_packages = None
    previous_observation = prev_raw.get('observation_id', prev_raw.get('at', 0)) if isinstance(prev_raw, dict) else 0
    # 登记余额供只读查询和本地组展示，保留查账精度。收入流水仍沿用整数积分。
    entry = {'credits': credits if type(credits) is float else value,
             'at': now, 'observation_id': uuid.uuid4().hex}
    if scope:
        entry['billing_scope'] = scope
    if ledger and ledger != scope:
        entry['ledger_scope'] = ledger
    if owner:
        entry['session_scope'] = owner
    if packages is not None:
        entry['packages'] = packages
        entry['cycle_expiries'] = True
    before = _package_balances(prev_packages) if prev_packages is not None else {}
    after = _package_balances(packages) if packages is not None else {}
    legacy = _package_balances(_package_keys(previous_expiries) or [])
    restored = 0
    migrated: dict[int, int] = {}
    previous_at = _snapshot_time(prev_raw)
    fresh: dict[int, int] = {}
    if previous_at and packages:
        for at, amount, created in packages:
            if previous_at < created <= now:
                fresh[at] = fresh.get(at, 0) + amount
    gap = max(0, value - sum(after.values()))
    projected_decrease = sum(legacy.values()) - sum(after.values())
    pending = min(gap, max(0, projected_decrease))
    if prev is not None and prev_packages is not None and packages is not None:
        old_gap = max(0, prev - sum(before.values()))
        restored, pending = _expiry_gap(
            prev_raw, old_gap, gap, sum(before.values()) - sum(after.values()), projected_decrease)
        if previous_expiries is not None and prev_raw.get('cycle_expiries') is not True:
            migrated, missing = _migrated_increases(
                before, after, legacy, old_gap=old_gap, gap=gap, fresh=fresh)
            # 已按新旧明细核对的漏列金额不再由 #615 的缺口恢复逻辑重复抵扣。
            restored = max(0, restored - missing)
    if pending and packages is not None:
        entry['missing_expiry_credits'] = pending
    _store_bills(snap, uid, [entry] + [b for b in bills if b.get('billing_scope') and b is not prev_raw])
    _save_snapshot(snap)

    if prev is None:
        return None

    # 1) 同一到期桶的余额下降是消费。补充额度只计增加的部分。
    income = 0
    logs: list[dict] = []
    # 流水与快照共用账单来源，不存路径或凭据。同一账号消费后再补到相同余额
    # 也应计入当天收入，只有从同一份旧快照并发观测到的相同变化需要去重。
    source = ledger or scope or ''
    observation = f'credit|{uid}|{source}|{previous_observation}'
    if packages is not None and prev_packages is not None:
        # 同一到期桶可能有多条包，额度先汇总；到账时刻取该桶里最晚的 CreateTime。
        created_by_at: dict[int, int] = {}
        for at, _amount, created in packages:
            created_by_at[at] = max(created_by_at.get(at, 0), created)
        items: Iterable[tuple[int, int]] = after.items()
        if restored and previous_expiries is not None:
            # 优先核对日期变化的部分，以免把另一笔没有 CreateTime 的新增包当成补回。
            items = sorted(items, key=lambda row: row[1] <= legacy.get(row[0], 0))
        for at, amount in items:
            increase = migrated.get(at, amount - before.get(at, 0))
            if increase <= 0 or increase > _MAX_DELTA:
                continue
            created = created_by_at.get(at, 0)
            if restored:
                # 一个到期日可同时包含旧月包和新到账。仅保护有到账时间证据的新增部分。
                recovered = min(restored, max(0, increase - fresh.get(at, 0)))
                restored -= recovered
                increase -= recovered
                if not increase:
                    continue
            income += increase
            # 用上游到账时刻，而不是采集时刻（issue #414）；异常/未来值回退 now。
            deliver_at = created if 0 < created <= now else now
            logs.append({
                'ts': deliver_at,
                'uid': uid,
                'kind': 'credit',
                'level': 'credit',
                'credits': increase,
                'message': f'积分包 +{increase}（{datetime.datetime.fromtimestamp(at).strftime("%m-%d %H:%M")} 到期）'
                           + (f' · {nickname}' if nickname else ''),
                'scope': source,
                'dedup_key': f'{observation}|pkg-delta|{at}|{amount}',
            })
    # 2) 到期列表拿不到/没有新包时，退回余额净增（存量行为）。
    if not logs:
        delta = value - prev
        if delta <= 0 or delta > _MAX_DELTA:
            return None
        income = delta
        logs.append({
            'ts': now,
            'uid': uid,
            'kind': 'credit',
            'level': 'credit',
            'credits': delta,
            'message': f'余额 +{delta}（{prev} → {value}）'
                       + (f' · {nickname}' if nickname else ''),
            'scope': source,
            'dedup_key': f'{observation}|balance|{value}',
        })
    db.add_task_logs(logs)
    return income or None


# ── 登录态失效标记（issue #490）────────────────────────────────────────
#
# 现场：账号的登录态被上游作废后，billing 接口返回 401（APISIX 拒在网关层，
# 响应体常常是一段 HTML），面板拿不到实时积分，只能回退展示 /status 里的旧
# 快照 —— 那个数字会误导用户以为账号还能用。
#
# 判定克制是这里最重要的部分：
#   · 只认明确的 401 或业务码 12153。其他失败一律不动标记，
#     否则一次超时就把有效告警抹掉了；
#   · 连续 `_SESSION_DEAD_MIN_FAILS` 次才置位。上游自己的分类里，纯 401 可能
#     是网关抖动或 token 轮换竞态（`internal/upstream/client.go` 的
#     `ErrAuthRejected` 注释），一次就判死太重；
#   · 本地 `expiresAt` 已过的账号不计数：那时的 401 是「令牌还没续期」的预期
#     结果，不能把只需刷新的账号说成被上游作废（issue #546）；
#   · 置位后 7 天有效；期间任一次查询 / 测活 / 刷新成功（或重登成功）立即清除。
_SESSION_DEAD_KEY = 'credits_session_dead'
_SESSION_DEAD_TTL = 7 * 86400
_SESSION_DEAD_MIN_FAILS = 2
_401_RE = re.compile(r'^(?:企业额度)?查询失败 code=(?:401|12153)\b')


def _is_upstream_401(message: str) -> bool:
    """错误文案是否是上游的 401（含业务信封覆盖 HTTP 状态的 12153）。

    `tencent.fetch_credits` 的失败文案有两种形态：
      · `查询失败 code=<业务码>` —— 拿到了响应，业务码来自信封或 HTTP 状态；
      · `查询异常: ...` —— 网络/代理层异常，不算登录态失效。

    代理认证失败通常以 `查询异常` 出现（httpx 的 ProxyError），不会命中这里；
    这里再排除文案里带「代理/proxy」的兜底形态。
    """
    text = str(message or '')
    if '查询异常' in text:
        return False
    if '代理' in text or 'proxy' in text.lower():
        return False
    return bool(_401_RE.search(text))


def _session_dead_raw() -> dict:
    return _read_session_dead() or {}


def _read_session_dead() -> dict | None:
    """原始标记表。at 在待确认时记首次失败时间，确认时改为首次置位时间。"""
    try:
        raw = db.get_setting(_SESSION_DEAD_KEY)
        if isinstance(raw, str):
            raw = json.loads(raw)
    except Exception:  # noqa: BLE001
        return None
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        return None
    out: dict = {}
    default = session_scope()
    for k, v in raw.items():
        # 旧版仅存 UID，无法反查当时是哪一组。只在默认目录承接，绝不复制到各组。
        key = str(k)
        if not re.match(r'^[0-9a-f]{64}:', key):
            key = f'{default}:{key}'
        if isinstance(v, dict):
            try:
                out[key] = {'n': int(v.get('n') or 0),
                            'at': float(v.get('at') or 0)}
            except (TypeError, ValueError, OverflowError):
                continue
            session = v.get('session')
            if isinstance(session, str) and re.fullmatch(r'[0-9a-f]{64}:[0-9a-f]{64}', session):
                out[key]['session'] = session
        else:
            # 兼容旧形态（uid -> 时间戳）：当作已置位 1 次。
            try:
                out[key] = {'n': _SESSION_DEAD_MIN_FAILS, 'at': float(v)}
            except (TypeError, ValueError, OverflowError):
                continue
    return out


def _file_key(filename: str) -> str:
    # 启停只是原地改名。设置表也不能留下可能包含账号信息的文件名。
    return hashlib.sha256(os.fsencode(os.path.normcase(filename.removesuffix('.disabled')))).hexdigest()


def session_fingerprint(filename: str, auth: dict) -> str:
    """同一 UID 的续期、重登或新账单不能继承另一次登录的失败次数。

    auth 是由 renew._account_payload 从磁盘快照解析的扁平凭证。只保存单向摘要，
    单独续长有效期、只换发刷新令牌或同秒换证也能区分。备注、权重等编辑不影响。
    """
    values = (_credit_identity(auth).hex(), str(auth.get('refresh_token') or ''),
              auth.get('refresh_succeeded_at') or 0)
    return _file_key(filename) + ':' + hashlib.sha256(json.dumps(values).encode()).hexdigest()


def _current_sessions(records: dict, auth_dir: str | Path | None, all_scopes: bool) -> set[tuple[str, str]]:
    """只复核有告警的文件。不能让设置表里的数据指定要打开的目录或文件。"""
    wanted: dict[str, set[str]] = {}
    for key, rec in records.items():
        if rec.get('session'):
            wanted.setdefault(key.split(':', 1)[0], set()).add(rec['session'].split(':', 1)[0])
    if not wanted:
        return set()
    directories = [Path(auth_dir or config.AUTH_DIR)]
    if all_scopes:
        directories.extend(Path(g['auth_dir']) for g in upstreamsvc.list_upstreams() if g.get('auth_dir'))
    matched = set()
    for directory in directories:
        owner = session_scope(directory)
        names = wanted.pop(owner, None)
        if not names:
            continue
        try:
            for path in directory.glob('workbuddy*.json*'):
                if _file_key(path.name) not in names:
                    continue
                state = _file_state(path.name, directory)
                if state is not None:
                    matched.add((owner, state[1]))
        except OSError:
            # 临时不可读时不发送未经核实的重登提醒，也不删除已有证据。
            continue
    return matched


def session_dead_since(auth_dir: str | Path | None = None, *, all_scopes: bool = False) -> dict[str, float]:
    """本目录确认失效的 UID 与首次确认时间。跨组提醒保留分组前缀以独立去重。"""
    now = time.time()
    prefix = session_scope(auth_dir) + ':'
    # 企业微信跨组发送重登提醒。明确受限期间暂缓旧告警，原来的确认记录仍保留。
    muted: dict[str, str] = {}
    if all_scopes:
        with db._lock:
            muted = {f'{owner}:{uid}': record.session for (owner, uid), record in _restrictions.items()
                     if 0 <= now - record.at <= TTL_SECONDS}
    records = {key: rec for key, rec in _session_dead_raw().items()
               if (all_scopes or key.startswith(prefix))
               and (key not in muted or (muted[key] and rec.get('session') and muted[key] != rec['session']))
               and rec['n'] >= _SESSION_DEAD_MIN_FAILS and rec['at'] > 0
               and 0 <= now - rec['at'] <= _SESSION_DEAD_TTL}
    current = _current_sessions(records, auth_dir, all_scopes)
    return {key.removeprefix(prefix): rec['at'] for key, rec in records.items()
            if not rec.get('session') or (key.split(':', 1)[0], rec['session']) in current}


def session_dead_uids(auth_dir: str | Path | None = None) -> set[str]:
    """已置位且未过期的「登录态失效」uid 集合。"""
    return set(session_dead_since(auth_dir))


def _locally_expired(auth: dict) -> bool:
    """本地记录的令牌是否已过期（`expires_at` 已过）。

    积分查询只带账号文件里的 accessToken，不会先刷新。令牌已过期时返回 401
    是预期结果（网关或续期巡检还没来得及续期），不能据此认定「登录态被上游
    作废」并让用户重新扫码 —— 列表本来就会把这种账号标成「已过期」。
    字段缺失或解不出时返回 False（保守：仍按原口径计数）。
    """
    from .wb2api import account_expiry
    exp = account_expiry(auth.get('expires_at'))
    return exp > 0 and time.time() >= exp


def _save_session_dead(marks: dict) -> None:
    try:
        db.set_setting(_SESSION_DEAD_KEY, json.dumps(marks, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        pass
    # 标记一变，两个缓存都得立刻失效：列表侧 30 秒的 uid 集合缓存，以及
    # 账号列表本身 4 秒的响应缓存 —— 否则用户刚恢复/刚置位看到的是旧状态。
    try:
        from .wb2api import invalidate_session_dead_cache
        invalidate_session_dead_cache()
    except Exception:  # noqa: BLE001
        pass
    try:
        accountcache.invalidate_billing()
    except Exception:  # noqa: BLE001
        pass


def note_session_failure(uid: str, auth_dir: str | Path | None = None, *, session: str = '') -> None:
    """过期后重新累计。已确认的告警保持首次置位时间，不因轮询而无限续期。"""
    if not uid:
        return
    key = f'{session_scope(auth_dir)}:{uid}'
    with db._lock:
        # 读取失败不能当作空表，避免一次临时故障抹掉其它账号的确认记录。
        marks = _read_session_dead()
        if marks is None:
            return
        rec = marks.get(key)
        now = time.time()
        n = 0
        if (rec and rec['at'] > 0 and 0 <= now - rec['at'] <= _SESSION_DEAD_TTL
                and (not session or not rec.get('session') or session == rec['session'])):
            n = max(0, rec['n'])
            session = session or rec.get('session', '')
        if n >= _SESSION_DEAD_MIN_FAILS:
            return
        marks[key] = {'n': n + 1, 'at': now}
        if session:
            marks[key]['session'] = session
        _save_session_dead(marks)


def clear_session_dead(uid: str, auth_dir: str | Path | None = None) -> None:
    """清除标记（查询 / 测活 / 刷新 / 重登成功，账号删除）。"""
    if not uid:
        return
    owner = session_scope(auth_dir)
    with db._lock:
        _pending_checks.pop((owner, str(uid)), None)
        _clear_mark(owner, uid)


def _clear_mark(owner: str, uid: str) -> None:
    key = f'{owner}:{uid}'
    with db._lock:
        marks = _session_dead_raw()
        if key not in marks:
            return
        marks.pop(key)
        _save_session_dead(marks)


def credentials_changed(uid: str, auth_dir: str | Path | None) -> None:
    """凭证已成功落盘。只丢弃此目录同号的旧余额、待确认请求和重登告警。"""
    if uid:
        with db._lock:
            _clear_restriction((session_scope(auth_dir), str(uid)))
            invalidate(uid, auth_dir=auth_dir or config.AUTH_DIR)
            clear_session_dead(uid, auth_dir)


def move_session(uid: str, source: Path, destination: Path, auth: dict) -> None:
    """移动文件没有产生新凭证，告警随文件转移，移动前的在途查询两边均作废。"""
    if not uid:
        return
    old, new = session_scope(source), session_scope(destination)
    if old == new:
        return
    with db._lock:
        invalidate(uid, auth_dir=source)
        invalidate(uid, auth_dir=destination)
        blocked = _restrictions.get((old, uid))
        if blocked and blocked.identity == _credit_identity(auth):
            _clear_restriction((old, uid))
            _restrictions[new, uid] = blocked
        marks = _session_dead_raw()
        record = marks.pop(f'{old}:{uid}', None)
        if record:
            marks.setdefault(f'{new}:{uid}', record)
            _save_session_dead(marks)
        # 快照只存每个 UID 最后一份账单，必须核对来源，不能迁走第三组的同号余额。
        snap = _load_snapshot()
        bills = _snapshot_bills(snap.get(uid))
        try:
            source_scope = _billing_scope(auth, source)
            source_ledger = ledger_scope(auth, source)
            target_scope = _billing_scope(auth, destination)
            target_ledger = ledger_scope(auth, destination)
        except (ValueError, OSError, RuntimeError):
            return  # 版本声明冲突，不能确认是同一份账单。
        entry = next((b for b in bills if _same_bill(b, source_scope, source_ledger)), None)
        if entry is not None:
            bills = [b for b in bills if b is entry or not _same_bill(b, target_scope, target_ledger)]
            entry.update(billing_scope=target_scope, session_scope=new)
            entry.pop('ledger_scope', None)
            if target_ledger != target_scope:
                entry['ledger_scope'] = target_ledger
            _store_bills(snap, uid, bills)
            _save_snapshot(snap)


def _credit_identity(auth: dict) -> bytes:
    from .wb2api import account_expiry
    fields = ('uid', 'access_token', 'enterprise_id', 'domain', 'device_token')
    values = [str(auth.get(k) or '') for k in fields]
    values.extend((realm.stored_realm(auth), str(account_expiry(auth.get('expires_at')))))
    return hashlib.sha256(json.dumps(values).encode()).digest()


def _file_state(filename: str, directory: str | Path | None) -> tuple[bytes, str] | None:
    from . import renew, wb2api
    try:
        base = Path(directory or config.AUTH_DIR)
        raw = wb2api.read_account_file_any(filename, base)
        if _billing_realm(raw) is None:
            return None
        # 与续期共用新旧文件格式、版本和秒/毫秒的解析规则。
        auth = renew._account_payload(raw, base)
        return _credit_identity(auth), session_fingerprint(filename, auth)
    except (ValueError, OSError, RecursionError):
        return None


def _credit_session(auth: dict) -> str | None:
    filename = auth.get('_credit_file')
    if not filename:
        return ''  # 兼容不关联账号文件的内部调用
    state = _file_state(filename, auth.get('_risk_auth_dir'))
    return state[1] if state is not None and state[0] == _credit_identity(auth) else None


def credit_file_current(auth: dict) -> bool:
    """上游也会轮换凭证，不能仅靠本进程重登时取消在途查询。"""
    return _credit_session(auth) is not None


def billing_restricted(account: dict, auth_dir: str | Path | None, *, owner: str = '') -> bool:
    """只读受限账号的文件，避免把凭证或摘要附在返回给前端的账号列表中。"""
    if not _restrictions:
        return False
    key = owner or session_scope(auth_dir), str(account.get('uid') or '')
    with db._lock:
        record = _restrictions.get(key)
        if not record:
            return False
        if not 0 <= time.time() - record.at <= TTL_SECONDS:
            _clear_restriction(key)
            return False
    filename = account.get('file') or record.filename
    if filename:
        state = _file_state(filename, auth_dir)
        return bool(state and state[0] == record.identity and (not record.session or state[1] == record.session))
    return 'access_token' not in account or _credit_identity(account) == record.identity


def _credit_hold(auth: dict, setting: str) -> str:
    """不在换证途中或已明确要求等待时用旧凭证查账。没有等待文件时不创建锁。"""
    filename = auth.get('_credit_file')
    if not filename:
        return ''
    from . import renew, wb2api
    from .filelock import RefreshLockBusy, refresh_lock, refresh_lock_path
    from .refreshwait import RefreshWait
    directory = Path(auth.get('_risk_auth_dir') or config.AUTH_DIR)
    try:
        retry_at = db.get_setting(setting, 0)
        if type(retry_at) is not int or not 0 <= retry_at <= int(time.time() * 1000) + 86_401_000:
            return '无法确认账单等待时间，已跳过积分查询'
        remaining = math.ceil(retry_at / 1000 - time.time())
        if remaining > 0:
            return f'账单服务暂不可用，请在 {remaining} 秒后再查积分'
        path = wb2api._safe_file(filename, directory)
        try:
            refresh_lock_path(path).with_suffix('.wait').lstat()
        except FileNotFoundError:
            return ''
        with refresh_lock(path):
            raw = wb2api.read_account_file_any(filename, directory)
            record = RefreshWait(path).read(renew._account_payload(raw, directory))
    except RefreshLockBusy:
        return '账号正在续期，请稍后再查积分'
    except (OSError, ValueError, RecursionError, sqlite3.Error):
        return '暂时无法确认续期状态，已跳过积分查询'
    if record.get('state') == 'unsaved':
        return '换发的凭证未能保存，请先检查账号目录'
    wait = math.ceil(record.get('until', 0) / 1000 - time.time())
    return f'正在等待续期，请在 {wait} 秒后再查积分' if wait > 0 else ''


async def get_credits(
    auth: dict,
    *,
    force: bool = False,
    nickname: str = '',
    record: bool = True,
) -> tuple[bool, int | float | None, str, bool, int | None, list[dict]]:
    """查询积分（带 TTL 缓存）。

    返回 (是否成功, 积分, 消息, 是否来自缓存, 缓存已存在秒数, 到期列表)。
    到期列表见 tencent.fetch_credits 的说明。
    真实查询成功且 record=True 时，顺带比对余额并记录积分变动流水。
    """
    tencent.credit_verification(auth)
    if isinstance(meta := auth.get('_credit_meta'), dict) and meta is not auth:
        meta.clear()
    if not force and auth.get('_auto_credits') and _billing_realm(auth) is not None:
        key = asyncio.get_running_loop(), _billing_scope(auth), str(auth.get('uid') or '')
        with db._lock:
            lock = _read_locks.setdefault(key, asyncio.Lock())
        async with lock:
            return await _query_credits(auth, force, nickname, record)
    return await _query_credits(auth, force, nickname, record)


async def _query_credits(
    auth: dict, force: bool, nickname: str, record: bool,
) -> tuple[bool, int | float | None, str, bool, int | None, list[dict]]:
    def rejected(reason: str, message: str):
        tencent.credit_verification(auth, reason)
        return False, None, message, False, None, []

    def publish(item: _CacheEntry):
        if isinstance(meta := auth.get('_credit_meta'), dict) and meta is not auth:
            meta.update(item.display())

    version = _billing_realm(auth)
    unavailable = upstreamerrors.AUTH_MESSAGES['auth_realm_unavailable']
    if version is None:
        return rejected('unavailable', unavailable)
    uid = str(auth.get('uid') or '')
    if not uid:
        ok, value, message, expiries = await tencent.fetch_credits(auth)
        if _billing_realm(auth) != version:
            return rejected('stale', unavailable)
        return ok, value, message, False, None, expiries

    directory = auth.get('_risk_auth_dir') or config.AUTH_DIR
    owner = session_scope(directory)
    key = (owner, uid)
    scope = _billing_scope(auth)
    # 开始前也要核对，避免旧队列取得旧缓存或向上游再次发送已轮换的令牌。
    changed = '账号凭证或账单已更新，请刷新列表后重试'
    session = _credit_session(auth)
    if session is None:
        return rejected('stale', changed)
    credential = session.encode() if session else _credit_identity(auth)
    request_key = scope, uid, credential
    strict = bool(auth.get('_strict_credits') or auth.get('_spend_check'))
    with db._lock:
        if not force:
            skip = auth.get('_skip_credits') or (auth.get('_auto_credits') and _locally_expired(auth))
            hit = None if strict else cached_credits(uid, scope=scope, credential=credential)
            after = auth.get('_credit_after')
            if hit is not None and (not after or _covers_checkin(_cache[uid][scope], after)):
                ok, credits, message, expiries = hit
                # 旧 API 仍可读本组原有快照。不可用账号不附上新分类和核对时间。
                if not skip:
                    publish(_cache[uid][scope])
                return ok, credits, f'{message}（缓存）', True, cache_age(uid, scope=scope), expiries
            if skip:
                return rejected('unavailable', '账号当前不可用，已跳过自动积分查询')
        wait = _waits.get(request_key)
        if wait:
            automatic = auth.get('_auto_credits') and not force
            remaining = math.ceil((wait.auto_at if automatic else wait.retry_at) - time.time())
            if remaining > 0:
                if automatic and wait.restricted:
                    return rejected('unavailable', '查询失败 account_restricted（上次查账受限，请先人工核实）')
                return rejected('unavailable', f'账单服务暂不可用，请在 {remaining} 秒后再查积分')
        checks = _pending_checks.setdefault(key, _Checks())
        checks.started += 1
        checks.active += 1
        checks.published = None
        ticket = checks.started
    try:
        setting = _wait_setting(*request_key) if session else ''
        if setting:
            hold = await asyncio.to_thread(_credit_hold, auth, setting)
            if hold:
                return rejected('unavailable', hold)
            if (_pending_checks.get(key) is not checks or _credit_session(auth) != session
                    or _billing_realm(auth) != version or _billing_scope(auth) != scope):
                return rejected('stale', changed)
        # 只在网络请求两端加锁。签到、导入等操作会摘掉原批次，后续请求另起一批。
        timing: dict[str, int] = {}
        projection: dict[str, list[dict]] = {}
        breakdown: dict[str, float] = {}
        started = time.time()
        # 只同步默认目录真实查账的原始精度结果。严格核验不参与，缓存命中不会续期。
        sync = session and not strict and owner == session_scope() and not _locally_expired(auth)
        observation = poolbalance.Observation(time.time_ns()) if sync else None
        ok, credits, message, expiries = await tencent.fetch_credits(
            dict(auth, _credit_timing=timing, _credit_projection=projection, _credit_breakdown=breakdown,
                 _pool_balance=observation))
        deadline = time.time() + timing.get('retry_after', 0)
        if setting and timing:
            await asyncio.to_thread(_save_wait, setting, deadline)
        if _billing_realm(auth) != version:
            return rejected('stale', unavailable)
        if (_credit_session(auth) != session or session_scope(directory) != owner
                or _billing_scope(auth) != scope):
            return rejected('stale', changed)
        with db._lock:
            # 乱序响应只能延长服务端明确的等待。旧会话及同会话较早的普通失败不能拦住新结果。
            current = _pending_checks.get(key) is checks and ticket == checks.started
            restricted = not ok and current and restricted_message(message)
            if not ok and (timing or restricted or (current and auth.get('_auto_credits'))):
                now = time.time()
                previous = _waits.get(request_key, _CreditWait())
                if previous.auto_at <= now:
                    previous = _CreditWait()
                retry_at = max(previous.retry_at, deadline)
                # 政策限制不靠后台反复探测。保留手动核验，自动暂停最长与本地重登告警一致。
                auto_at = max(previous.auto_at, retry_at, now + (_SESSION_DEAD_TTL if restricted else TTL_SECONDS))
                if request_key not in _waits and len(_waits) >= _WAIT_LIMIT:
                    for old, wait in list(_waits.items()):
                        if wait.auto_at <= now:
                            _waits.pop(old, None)
                    if len(_waits) >= _WAIT_LIMIT:
                        _waits.pop(next(iter(_waits)))
                _waits[request_key] = _CreditWait(retry_at, auto_at, restricted or previous.restricted)
            if _pending_checks.get(key) is not checks:
                return rejected('stale', '账号或余额已变更，请刷新列表后重试')
            if ticket != checks.started:
                # 迟到的响应不能盖掉新余额。只复用此批中已发布的同源新结果，
                # 并明确标为缓存，额度排队等要求实时值的操作不能拿它停用账号。
                latest = checks.published
                if (not strict and latest is not None and latest is _cache.get(uid, {}).get(scope)
                        and latest.credential == credential and 0 <= time.time() - latest.at <= TTL_SECONDS):
                    publish(latest)
                    return (latest.ok, latest.credits, f'{latest.message}（缓存）', True,
                            cache_age(uid, scope=scope), latest.expiries)
                return rejected('stale', '已有更新的余额查询，请稍后刷新')

            if not ok:
                # 只有明确拒绝才记一次。超时、5xx、代理异常与本地已过期均不记。
                if restricted_message(message):
                    now = time.time()
                    for old, record in list(_restrictions.items()):
                        if not 0 <= now - record.at <= TTL_SECONDS:
                            _restrictions.pop(old, None)
                    _restrictions[key] = _Restriction(now, _credit_identity(auth), auth.get('_credit_file') or '', session)
                    accountcache.invalidate_billing()
                elif _is_upstream_401(message) and not _locally_expired(auth):
                    note_session_failure(uid, directory, session=session)
                invalidate(uid, auth_dir=directory)
            else:
                if (prior := _waits.get(request_key)) and prior.retry_at > time.time():
                    _waits[request_key] = _CreditWait(prior.retry_at, prior.retry_at)
                else:
                    _waits.pop(request_key, None)
                _clear_restriction(key)
                _clear_mark(owner, uid)
                now = time.time()
                entries = {k: item for k, item in _cache.get(uid, {}).items()
                           if 0 <= now - item.at <= TTL_SECONDS}
                if strict:
                    # 队列仅核对汇总。没有请求到期明细，不能据此清空流水基线或给
                    # 展示缓存续期。新余额或凭证与展示结果不一致时，该条缓存立即失效。
                    existing = entries.get(scope)
                    if existing and (existing.credential != credential or
                                     (existing.breakdown or {}).get('general', existing.credits) != credits):
                        entries.pop(scope)
                    if entries:
                        _cache[uid] = entries
                    else:
                        _cache.pop(uid, None)
                    return ok, credits, message, False, None, expiries
                checks.published = _CacheEntry(now, ok, credits, message, expiries, owner, credential, version,
                                               breakdown or None, auth.get('_credit_revision', '') if session else '',
                                               started)
                publish(checks.published)
                entries[scope] = checks.published
                _cache[uid] = entries
                if record:
                    try:
                        record_balance(uid, nickname, credits, expiries, scope=scope, owner=owner,
                                       ledger=ledger_scope(auth, directory),
                                       previous_expiries=projection.get('previous'))
                    except Exception:  # noqa: BLE001
                        pass
        if ok and observation and observation.credits_e8 is not None:
            filename = auth['_credit_file']

            def still_current(account: dict) -> bool:
                if (_billing_realm(account) != version or _billing_scope(account) != scope
                        or session_scope() != owner or session_scope(directory) != owner
                        or session_fingerprint(filename, account) != session):
                    return False
                with db._lock:
                    return (_pending_checks.get(key) is checks and ticket == checks.started
                            and checks.published is _cache.get(uid, {}).get(scope))

            await asyncio.to_thread(poolbalance.publish, observation, Path(directory), filename, still_current)
            # 文件操作期间仍可能换证或新开查询。与网络请求返回时一样，不回显旧登录的金额。
            if (_pending_checks.get(key) is not checks or ticket != checks.started
                    or _credit_session(auth) != session or _billing_scope(auth) != scope
                    or _billing_realm(auth) != version or session_scope(directory) != owner):
                return rejected('stale', changed)
        return ok, credits, message, False, None, expiries
    finally:
        with db._lock:
            checks.active -= 1
            if not checks.active and _pending_checks.get(key) is checks:
                _pending_checks.pop(key, None)


def forget(uid: str, auth_dir: str | Path | None = None) -> None:
    """账号删除后把它的余额登记一并清掉（issue #404）。

    快照不是审计日志：它回答的是「这些账号现在还有多少积分」。账号都删了，
    留着这条登记只会让按 uid/按域汇总的外部调用方算出虚高的余额。历史留痕
    由 task_logs 负责，不靠这张设置表。
    """
    if not uid:
        return
    uid = str(uid)
    with db._lock:
        snap = _load_snapshot()
        bills = _snapshot_bills(snap.get(uid))
        owner, default = session_scope(auth_dir), session_scope()
        kept = [b for b in bills if auth_dir is not None and (b.get('session_scope') or default) != owner]
        if len(kept) != len(bills) or (not bills and uid in snap and owner == default):
            _store_bills(snap, uid, kept)
            _save_snapshot(snap)
        invalidate(uid, auth_dir=auth_dir)
        _clear_restriction((session_scope(auth_dir), uid))
        # 账号已经删了，登录态失效标记也一并清掉，避免 uid 被复用时误报。
        clear_session_dead(uid, auth_dir)


def invalidate(uid: str | None = None, *, auth_dir: str | Path | None = None) -> None:
    """使目标账号已有缓存及所有在途查询同时失效，不动同 UID 的其它分组。"""
    owner = session_scope(auth_dir) if auth_dir is not None else None
    with db._lock:
        if not uid and owner is None:
            _pending_checks.clear()
            _cache.clear()
            return
        if uid and owner is not None:
            _pending_checks.pop((owner, uid), None)
        else:
            for key in list(_pending_checks):
                if (not uid or key[1] == uid) and (owner is None or key[0] == owner):
                    _pending_checks.pop(key, None)
        for account in [uid] if uid else list(_cache):
            if owner is None:
                _cache.pop(account, None)
                continue
            entries = {scope: entry for scope, entry in _cache.get(account, {}).items()
                       if entry.owner != owner}
            if entries:
                _cache[account] = entries
            else:
                _cache.pop(account, None)


def _snapshot_value(raw: object) -> int | float | None:
    """快照条目的数值。新形态是 {'credits': n, 'at': ts}；升级前存的是纯数字。"""
    if isinstance(raw, dict):
        raw = raw.get('credits')
    if type(raw) is float:
        return raw if math.isfinite(raw) else None
    try:
        return int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _snapshot_time(raw: object) -> int | None:
    """快照条目的登记时刻（旧形态没有，返回 None）。"""
    if isinstance(raw, dict):
        try:
            return int(raw.get('at'))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
    return None


def snapshot_entries(*, accounts: Iterable[dict] | None = None,
                     auth_dir: str | Path | None = None) -> dict:
    """已登记的积分快照（**只读本地记录，不触发任何上游查询**）。

    给管理端的只读查询用：面板平时已经在记录余额（`record_balance`），这里只是把
    那份记录连同**登记时刻**一起交出来。数字可能是几分钟/几小时前的，调用方要如实
    标注为「已登记」而不是实时余额 —— 这也是它不查上游的原因：既省一次账单请求，
    也不会因为别人刷新页面就给上游加压。
    """
    # 分组调用只取归属已核对的账号。升级前的记录没有来源，仍按已有 UID 归属过滤。
    sources = None if accounts is None else {
        str(a['uid']): a
        for a in accounts if a.get('uid') and _billing_realm(a) is not None
    }
    snap = _load_snapshot()
    rows: list[dict] = []
    for uid, raw in snap.items():
        if sources is not None:
            if uid not in sources:
                continue
            if isinstance(raw, dict) and raw.get('billing_scope'):
                scope = _billing_scope(sources[uid], auth_dir)
                if raw.get('billing_scope') != scope or raw.get('ledger_scope'):
                    ledger = ledger_scope(sources[uid], auth_dir)
                    raw = next((b for b in _snapshot_bills(raw) if _same_bill(b, scope, ledger)), None)
        value = _snapshot_value(raw)
        if value is None:
            continue
        rows.append({'uid': str(uid), 'credits': value, 'registered_at': _snapshot_time(raw)})
    rows.sort(key=lambda r: r['uid'])
    newest = max((r['registered_at'] or 0 for r in rows), default=0)
    return {'snapshot_at': newest, 'count': len(rows), 'accounts': rows}

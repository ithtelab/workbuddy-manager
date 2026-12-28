"""实时积分的短期缓存 + 积分变动留痕。

为什么要缓存：积分需要直接调腾讯接口（上游 /status 的 credits 只在它自己的
定时任务里刷新，滞后可达数小时）。但每次打开页面都全量查询会给腾讯带来
不必要的请求，账号多时更明显，也可能触发限流。

因此加一层 TTL 缓存：TTL 内的重复查询直接命中缓存，超过 TTL 才真正请求。
手动「刷新积分」可传 force=True 绕过缓存。命中缓存时会明确标记，
前端据此区分「实时」与「缓存」，不让滞后的数字伪装成刚查到的。

积分变动留痕：签到 / 活跃上报 / 猫猫旅行等都会让余额增加，但上游只在
旅行领奖时打印具体数额，签到与活跃都不打。因此这里在**每次真实查询成功后**
比对上一次的余额，只要增加就记一条流水，从而覆盖所有获取渠道。
（只记增加：减少是消耗，不属于"积分获取"。）
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from .. import config, db, upstreamsvc
from . import accountcache, realm, tencent, upstreamerrors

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
        accountcache.clear()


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
        except (TypeError, ValueError):
            continue
        try:
            created = int(e.get('created') or 0)
        except (TypeError, ValueError):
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


def record_balance(uid: str, nickname: str, credits: int | float | None,
                   expiries: list[dict] | None = None, *, scope: str | None = None,
                   owner: str | None = None) -> int | None:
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
    except (TypeError, ValueError):
        return None

    now = int(time.time())
    snap = _load_snapshot()
    prev_raw = snap.get(uid)
    if isinstance(prev_raw, dict) and prev_raw.get('billing_scope', scope) != scope:
        # 个人余额与企业配额不能相减。保留旧快照的按 UID 汇总口径，
        # 账单来源切换时只重建基线，不把差额记成签到收益。
        prev_raw = None
    prev = _snapshot_value(prev_raw)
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
                    except (TypeError, ValueError):
                        continue
    packages = _package_keys(expiries)
    # 正余额却没有到期数据，不代表已知的空包基线。
    if packages == [] and value > 0:
        packages = None
    if prev_packages == [] and prev is not None and prev > 0:
        prev_packages = None
    previous_observation = prev_raw.get('observation_id', prev_raw.get('at', 0)) if isinstance(prev_raw, dict) else 0
    entry = {'credits': value, 'at': now, 'observation_id': uuid.uuid4().hex}
    if scope:
        entry['billing_scope'] = scope
    if owner:
        entry['session_scope'] = owner
    if packages is not None:
        entry['packages'] = packages
    snap[uid] = entry
    _save_snapshot(snap)

    if prev is None:
        return None

    # 1) 同一到期桶的余额下降是消费。补充额度只计增加的部分。
    income = 0
    logs: list[dict] = []
    if packages is not None and prev_packages is not None:
        before = _package_balances(prev_packages)
        # 同一到期桶可能有多条包，额度先汇总；到账时刻取该桶里最晚的 CreateTime。
        created_by_at: dict[int, int] = {}
        for at, _amount, created in packages:
            created_by_at[at] = max(created_by_at.get(at, 0), created)
        for at, amount in _package_balances(packages).items():
            increase = amount - before.get(at, 0)
            if increase <= 0 or increase > _MAX_DELTA:
                continue
            income += increase
            created = created_by_at.get(at, 0)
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
                # 同一快照的并发观察去重，消费后再次补充相同额度可再次入账。
                'dedup_key': f'credit|{uid}|pkg-delta|{previous_observation}|{at}|{amount}',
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
            # 用余额值做去重键：同一余额只会留下一条流水
            'dedup_key': f'credit|{uid}|{value}',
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
    """原始标记表。at 在待确认时记首次失败时间，确认时改为首次置位时间。"""
    try:
        raw = db.get_setting(_SESSION_DEAD_KEY)
    except Exception:  # noqa: BLE001
        return {}
    if isinstance(raw, str) and raw.strip():
        try:
            raw = json.loads(raw)
        except Exception:  # noqa: BLE001
            return {}
    if not isinstance(raw, dict):
        return {}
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
        accountcache.clear()
    except Exception:  # noqa: BLE001
        pass


def note_session_failure(uid: str, auth_dir: str | Path | None = None, *, session: str = '') -> None:
    """过期后重新累计。已确认的告警保持首次置位时间，不因轮询而无限续期。"""
    if not uid:
        return
    key = f'{session_scope(auth_dir)}:{uid}'
    with db._lock:
        marks = _session_dead_raw()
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
        entry = snap.get(uid)
        try:
            source_scope = _billing_scope(auth, source)
        except ValueError:
            return  # 版本声明冲突，不能确认是同一份账单。
        if isinstance(entry, dict) and entry.get('billing_scope') == source_scope:
            entry.update(billing_scope=_billing_scope(auth, destination), session_scope=new)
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
    version = _billing_realm(auth)
    unavailable = (False, None, upstreamerrors.AUTH_MESSAGES['auth_realm_unavailable'], False, None, [])
    if version is None:
        return unavailable
    uid = str(auth.get('uid') or '')
    if not uid:
        ok, value, message, expiries = await tencent.fetch_credits(auth)
        if _billing_realm(auth) != version:
            return unavailable
        return ok, value, message, False, None, expiries

    directory = auth.get('_risk_auth_dir') or config.AUTH_DIR
    owner = session_scope(directory)
    key = (owner, uid)
    scope = _billing_scope(auth)
    # 开始前也要核对，避免旧队列取得旧缓存或向上游再次发送已轮换的令牌。
    changed = (False, None, '账号凭证或账单已更新，请刷新列表后重试', False, None, [])
    session = _credit_session(auth)
    if session is None:
        return changed
    credential = session.encode() if session else _credit_identity(auth)
    with db._lock:
        if not force:
            hit = cached_credits(uid, scope=scope, credential=credential)
            if hit is not None:
                ok, credits, message, expiries = hit
                return ok, credits, f'{message}（缓存）', True, cache_age(uid, scope=scope), expiries
        checks = _pending_checks.setdefault(key, _Checks())
        checks.started += 1
        checks.active += 1
        checks.published = None
        ticket = checks.started
    try:
        # 只在网络请求两端加锁。签到、导入等操作会摘掉原批次，后续请求另起一批。
        ok, credits, message, expiries = await tencent.fetch_credits(auth)
        if _billing_realm(auth) != version:
            return unavailable
        if (_credit_session(auth) != session or session_scope(directory) != owner
                or _billing_scope(auth) != scope):
            return changed
        with db._lock:
            if _pending_checks.get(key) is not checks:
                return False, None, '账号或余额已变更，请刷新列表后重试', False, None, []
            if ticket != checks.started:
                # 迟到的响应不能盖掉新余额。只复用此批中已发布的同源新结果，
                # 并明确标为缓存，额度排队等要求实时值的操作不能拿它停用账号。
                latest = checks.published
                if (latest is not None and latest is _cache.get(uid, {}).get(scope)
                        and latest.credential == credential and 0 <= time.time() - latest.at <= TTL_SECONDS):
                    return (latest.ok, latest.credits, f'{latest.message}（缓存）', True,
                            cache_age(uid, scope=scope), latest.expiries)
                return False, None, '已有更新的余额查询，请稍后刷新', False, None, []

            if not ok:
                # 只有明确拒绝才记一次。超时、5xx、代理异常与本地已过期均不记。
                if restricted_message(message):
                    now = time.time()
                    for old, record in list(_restrictions.items()):
                        if not 0 <= now - record.at <= TTL_SECONDS:
                            _restrictions.pop(old, None)
                    _restrictions[key] = _Restriction(now, _credit_identity(auth), auth.get('_credit_file') or '', session)
                    accountcache.clear()
                elif _is_upstream_401(message) and not _locally_expired(auth):
                    note_session_failure(uid, directory, session=session)
                invalidate(uid, auth_dir=directory)
            else:
                _clear_restriction(key)
                _clear_mark(owner, uid)
                now = time.time()
                entries = {k: item for k, item in _cache.get(uid, {}).items()
                           if 0 <= now - item.at <= TTL_SECONDS}
                checks.published = _CacheEntry(now, ok, credits, message, expiries, owner, credential, version)
                entries[scope] = checks.published
                _cache[uid] = entries
                if record:
                    try:
                        record_balance(uid, nickname, credits, expiries, scope=scope, owner=owner)
                    except Exception:  # noqa: BLE001
                        pass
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
        previous = snap.get(uid)
        owner = previous.get('session_scope') if isinstance(previous, dict) else None
        if uid in snap and (auth_dir is None or owner == session_scope(auth_dir)
                            or (not owner and session_scope(auth_dir) == session_scope())):
            snap.pop(uid, None)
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


def _snapshot_value(raw: object) -> int | None:
    """快照条目的数值。新形态是 {'credits': n, 'at': ts}；升级前存的是纯数字。"""
    if isinstance(raw, dict):
        raw = raw.get('credits')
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
        str(a['uid']): _billing_scope(a, auth_dir)
        for a in accounts if a.get('uid') and _billing_realm(a) is not None
    }
    snap = _load_snapshot()
    rows: list[dict] = []
    for uid, raw in snap.items():
        if sources is not None:
            if uid not in sources:
                continue
            if isinstance(raw, dict) and raw.get('billing_scope', sources[uid]) != sources[uid]:
                continue
        value = _snapshot_value(raw)
        if value is None:
            continue
        rows.append({'uid': str(uid), 'credits': value, 'registered_at': _snapshot_time(raw)})
    rows.sort(key=lambda r: r['uid'])
    newest = max((r['registered_at'] or 0 for r in rows), default=0)
    return {'snapshot_at': newest, 'count': len(rows), 'accounts': rows}

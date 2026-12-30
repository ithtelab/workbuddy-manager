"""签到活动只读回执。内存只保留账号摘要与固定字段，不保留令牌或上游原文。"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date
import hashlib
import json
import time
from weakref import WeakValueDictionary


@dataclass(frozen=True)
class Status:
    code: int
    message: str
    active: bool | None = None
    today_checked_in: bool | None = None
    ttl: int = 30

    def public(self) -> dict:
        return {'ok': self.code == 0, 'code': self.code, 'message': self.message,
                'active': self.active, 'today_checked_in': self.today_checked_in}


UNKNOWN = Status(-1, '暂时无法确认签到状态，请稍后再试')
UNAVAILABLE = Status(-2, '该账号当前不可查询签到状态')
UNCONFIRMED = Status(-4, '未能确认签到活动，已跳过签到')
REJECTED = Status(-1, '上游拒绝查询签到活动，请检查账号状态')
SUBMITTED_UNKNOWN = Status(-1, '签到异常，未收到有效的业务回执')
ALREADY = Status(0, '今日已签到', True, True, 60)


def parse(body: object, *, international: bool) -> Status:
    """只有明确的布尔回执可以放行，不能把字段缺失、0 或 "false" 视为未签。"""
    if not isinstance(body, dict):
        return UNKNOWN
    code = str(body.get('code', '')).strip()
    if code in ('429', '6020', '14018'):
        return Status(429, '签到请求过于频繁，请稍后再试', ttl=300)
    data = body.get('data')
    for node in (body, data):
        if not isinstance(node, dict):
            return UNKNOWN
        # 明确拒绝与未收到可用回执分开记录。预查业务码 10001 也不能当成已签到。
        if node.get('error') or node.get('success') is False or node.get('ok') is False:
            return REJECTED
        for key in ('code', 'errcode', 'error_code'):
            if key not in node:
                continue
            value = node[key]
            if type(value) not in (int, str) or not str(value).strip():
                return UNKNOWN
            if str(value) not in ('0', '200'):
                return REJECTED
        if node.get('success', True) is not True or node.get('ok', True) is not True:
            return UNKNOWN
    if code not in ('0', '200'):
        return UNKNOWN
    active = data.get('active', None if international else True)
    if not isinstance(active, bool):
        return UNKNOWN
    # _login_object 会统一键名大小写，同时拒绝重复键。
    flags = [data[k] for k in ('today_checked_in', 'todaycheckedin') if k in data]
    if flags and (not isinstance(flags[0], bool) or any(v is not flags[0] for v in flags)):
        return UNKNOWN
    today = flags[0] if flags else None
    if not active:
        return Status(0, '签到活动未开放', False, today)
    if today is None:
        return UNKNOWN
    return ALREADY if today else Status(0, '今日未签到', True, False, 10)


def scope(account: str | dict, realm: str, base: str) -> bytes:
    auth = account if isinstance(account, dict) else {'access_token': account}
    fields = ('_risk_auth_dir', '_checkin_group', 'uid', 'enterprise_id', 'domain', 'access_token')
    values = [realm, base, *(str(auth.get(k) or '') for k in fields)]
    return hashlib.sha256(json.dumps(values, ensure_ascii=True).encode()).digest()


_cache: dict[bytes, tuple[float, date, Status]] = {}
_locks: WeakValueDictionary = WeakValueDictionary()


def lock(key: bytes) -> asyncio.Lock:
    # 同一服务循环内将「读状态 → 提交 → 更新回执」串行化，其他账号不受影响。
    return _locks.setdefault((asyncio.get_running_loop(), key), asyncio.Lock())


def cached(key: bytes) -> Status | None:
    entry = _cache.get(key)
    if entry and entry[0] > time.monotonic() and (entry[1] == date.today() or entry[2].code == 429):
        return entry[2]
    _cache.pop(key, None)
    return None


def remember(key: bytes, status: Status) -> None:
    if key not in _cache and len(_cache) >= 1024:
        _cache.pop(next(iter(_cache)), None)
    _cache[key] = time.monotonic() + status.ttl, date.today(), status

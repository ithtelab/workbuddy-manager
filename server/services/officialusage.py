"""点按查询单账号、单周期的官方用量。只保留汇总数字，不持久化明细。"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal, DecimalException
import hashlib
import json
import re
import time
from typing import Literal
from weakref import WeakValueDictionary

import httpx

from . import realm, tencent, upstreamerrors, wb2api

_ORIGINS = {'cn': 'https://www.workbuddy.cn', 'global': 'https://www.workbuddy.ai'}
_PATH = '/billing/meter/get-user-request-usage'
_PAGE_SIZE = 100
_MAX_BYTES = 1 << 20
_cache: dict[bytes, tuple[float, dict]] = {}
_locks: WeakValueDictionary = WeakValueDictionary()
Period = Literal['today', '7d', 'month']


def _start(day: date, period: Period) -> date:
    if period == 'today':
        return day
    if period == '7d':
        return day - timedelta(days=6)
    if period == 'month':
        return day.replace(day=1)
    raise ValueError


def _for_period(result: dict, period: Period) -> dict:
    # 保留既有今日响应的字段集合。所选周期回显便于前端识别忽略查询参数的旧版面板。
    if period == 'today':
        return result
    start = _start(date.fromisoformat(result['day']), period)
    return {**result, 'period': period, 'start_day': start.isoformat()}


def _result(code: int, *, total: int | None = None, sampled: int = 0,
            credits: int | float | None = None) -> dict:
    return {'ok': code == 0, 'code': code, 'day': date.today().isoformat(), 'total': total,
            'sampled': sampled, 'credits': credits, 'complete': code == 0 and total == sampled,
            'cached': False}


def unavailable(period: Period = 'today') -> dict:
    return _for_period(_result(-2), period)


def eligible(raw: dict, auth: dict) -> bool:
    """仅受支持的个人凭据可查询。账号文件不能决定访问地址，也不允许跨版。"""
    edition = realm.stored_realm(raw)
    if (realm.routable_realm(raw) != edition or realm.routable_realm(auth) != edition
            or any(raw.get(key) for key in ('disabled', 'manual_disabled', 'disabled_by_panel'))
            or not tencent._valid_refresh_token(auth.get('access_token'))
            or not isinstance(auth.get('uid'), (str, int)) or isinstance(auth['uid'], bool)
            or not re.fullmatch(r'[0-9A-Za-z_-]{1,80}', str(auth.get('uid') or ''))
            or 0 < auth['expires_at'] <= time.time()):
        return False
    if (realm.billing_base(edition).rstrip('/') not in {realm.origin_of(edition), _ORIGINS[edition]}
            or realm.chat_base(edition).rstrip('/') != (
                realm.DEFAULT_GLOBAL_BASE if edition == 'global' else 'https://copilot.tencent.com')):
        return False
    suffixes = ('workbuddy.ai', 'codebuddy.ai') if edition == 'global' else ('workbuddy.cn', 'codebuddy.cn')
    for source in (raw, raw.get('auth') or {}, raw.get('account') or {}):
        if any(source.get(k) not in (None, '') for k in ('enterpriseId', 'enterprise_id', 'tenantId', 'tenant_id')):
            return False
        if (any(k in source and str(source[k]) != str(auth['uid']) for k in ('uid', 'user_id'))
                or any(k in source and source[k] != auth['access_token'] for k in ('accessToken', 'access_token'))):
            return False
        for key in ('expiresAt', 'expires_at'):
            if key in source and source[key] not in ('', None, 0, '0'):
                if wb2api.account_expiry(source[key]) <= time.time():
                    return False
        host = str(source.get('domain') or '').strip().lower()
        if not host or (edition == 'cn' and host == 'copilot.tencent.com'):
            continue
        if (len(host) > 253 or not any(host == d or host.endswith('.' + d) for d in suffixes)
                or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', part)
                       for part in host.split('.'))):
            return False
    return True


def _day(value: object) -> date:
    raw = str(value)
    if re.fullmatch(r'[0-9]{10}(?:\.[0-9]{1,6})?|[0-9]{13}', raw):
        return datetime.fromtimestamp(float(raw) / (1000 if len(raw) == 13 and raw.isdigit() else 1)).date()
    stamp = datetime.fromisoformat(raw)
    return stamp.astimezone().date() if stamp.tzinfo else stamp.date()


def _validate(item: dict, uid: str) -> None:
    if (not isinstance(item, dict) or item.get('success', True) is not True
            or item.get('ok', True) is not True or item.get('error')
            or any(str(item[k]) not in ('0', '200') for k in ('code', 'errcode', 'error_code') if k in item)
            or any(item[k] != uid for k in ('uid', 'userid', 'user_id') if k in item)
            or any(item.get(k) not in (None, '') for k in ('enterpriseid', 'enterprise_id', 'tenantid', 'tenant_id'))):
        raise ValueError


def _summary(payload: dict, uid: str, start: date, end: date) -> dict:
    _validate(payload, uid)
    page = payload.get('data')
    _validate(page, uid)
    rows = page.get('data')
    if not isinstance(rows, list) or len(rows) > _PAGE_SIZE:
        raise ValueError
    total = page.get('total')
    if total is None and not rows:
        raise ValueError
    if total is not None:
        if not re.fullmatch(r'[0-9]{1,12}', str(total)):
            raise ValueError
        total = int(total)
        if total < len(rows) or (total and not rows):
            raise ValueError
    if (any(str(page[k]) != '1' for k in ('pagenum', 'page_num', 'pagenumber') if k in page)
            or any(type(page[k]) is not bool or (page[k] and total == len(rows))
                   for k in ('hasmore', 'has_more') if k in page)):
        raise ValueError
    amount = Decimal(0)
    seen = set()
    for row in rows:
        _validate(row, uid)
        credit = row.get('credit')
        if not re.fullmatch(r'[0-9]{1,11}(?:\.[0-9]{1,8})?', str(credit)):
            # JSON 小数可能由 Decimal 格式化为 1E-8，仅接受可无损表示的八位小数。
            if (not isinstance(credit, Decimal) or not credit.is_finite() or credit.is_signed()
                    or credit.as_tuple().exponent < -8 or credit.adjusted() > 10):
                raise ValueError
        if any(b in row and a in row and row[a] != row[b]
               for a, b in (('requesttime', 'request_time'), ('requestid', 'request_id'))):
            raise ValueError
        when = row.get('requesttime', row.get('request_time'))
        if not start <= _day(when) <= end:
            raise ValueError
        request_id = row.get('requestid', row.get('request_id'))
        if request_id is not None:
            if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 512:
                raise ValueError
            if request_id in seen:
                raise ValueError
            seen.add(request_id)
        amount += Decimal(credit)
    # 只在生成响应时转为 JSON 数值，不逐行使用二进制浮点累计。
    value = float(amount)
    if Decimal(str(value)) != amount:
        raise ValueError
    return _result(0, total=total, sampled=len(rows), credits=value)


async def _read(response: httpx.Response) -> bytes:
    # 要求恒等编码，拒绝服务端忽略请求头后返回的大体积解压结果。
    if (response.headers.get('Content-Encoding', 'identity').lower() != 'identity'
            or not 0 <= int(response.headers.get('Content-Length', '0')) <= _MAX_BYTES):
        raise ValueError
    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(body) + len(chunk) > _MAX_BYTES:
            raise ValueError
        body.extend(chunk)
    return bytes(body)


async def _query(auth: dict, edition: str, start: date, end: date,
                 current: Callable[[], bool]) -> tuple[dict, int, bool]:
    """只取第一页。第三个返回值标识应跨登录代次保留的限流或服务等待。"""
    origin = _ORIGINS[edition]
    headers = tencent._billing_hdr(edition, auth)
    headers.update({'Cache-Control': 'no-store', 'Accept-Encoding': 'identity', 'Origin': origin,
                    'Referer': origin + '/profile/plans-usage'})
    body = {'startTime': f'{start} 00:00:00', 'endTime': f'{end} 23:59:59',
            'pageNum': 1, 'pageSize': _PAGE_SIZE}
    async with tencent._account_http_client(auth, lane='official-usage') as client:
        if not current() or date.today() != end:
            return unavailable(), 0, False
        request = client.build_request('POST', origin + _PATH, json=body, headers=headers)
        # 连接池可能被其他账号使用，不能带上其 Cookie。
        request.headers.pop('cookie', None)
        response = await client.send(request, stream=True, follow_redirects=False)
        try:
            status = response.status_code
            wait = upstreamerrors.retry_seconds(response.headers)
            if status != 200:
                code = status if status in (401, 403, 404, 405, 429) else -1
                if status in (401, 403):
                    # 代理返回的登录页不代表账号失效。无法核验时也不提示重新登录。
                    try:
                        signal = upstreamerrors.auth_signal(status, await _read(response), response.headers)
                    except (ValueError, httpx.HTTPError):
                        signal = 'auth_gateway_unavailable'
                    if signal == 'auth_gateway_unavailable':
                        code = -1
                elif status in (429, 503) and not wait:
                    try:
                        wait = upstreamerrors.retry_seconds({}, (await _read(response)).decode('utf-8'))
                    except (ValueError, httpx.HTTPError):
                        pass
                return _result(code), wait or (300 if status == 429 else 60), status in (429, 503)
            if response.headers.get('age') not in (None, '0'):
                return _result(-1), wait or 60, False
            raw = await _read(response)
        finally:
            await response.aclose()
    try:
        result = json.loads(raw.decode('utf-8-sig'), parse_float=Decimal, object_pairs_hook=tencent._login_object)
    except (ValueError, DecimalException, RecursionError):
        return _result(-1), wait or 60, False
    if not isinstance(result, dict):
        raise ValueError
    code = str(result.get('code'))
    codes = {str(obj.get(k)) for obj in (result, result.get('error'), result.get('data'))
             if isinstance(obj, dict) for k in ('code', 'errcode', 'error_code')}
    if codes & {'429', '6020', '14018'}:
        return _result(429), wait or upstreamerrors.retry_seconds({}, raw.decode('utf-8-sig')) or 300, True
    if '503' in codes:
        return _result(-1), wait or upstreamerrors.retry_seconds({}, raw.decode('utf-8-sig')) or 60, True
    signal = upstreamerrors.auth_signal(200, raw)
    if codes & {'403', '11140'} or signal == 'account_restricted':
        return _result(403), wait or 60, False
    if codes & {'401', '12153'} or signal:
        return _result(401), wait or 60, False
    if code not in ('0', '200'):
        return _result(int(code) if code in ('404', '405') else -1), wait or 60, False
    try:
        return _summary(result, auth['uid'], start, end), max(60, wait or 0), False
    except (ValueError, DecimalException, OverflowError, OSError):
        return _result(-1), wait or 60, False


async def summary(auth: dict, group: dict, filename: str, current: Callable[[], bool], raw: dict,
                  *, period: Period, revision: str) -> dict:
    """按账号串行。换日后不复用昨天的汇总，切换时间范围也不能跳过等待。"""
    edition = realm.realm_of(auth)
    scope = (group.get('id'), group.get('base_url'), edition, auth['_risk_auth_dir'], auth['uid'])
    # 同组同一账号的服务端限流不能通过重登、重命名或调整线路消除。汇总则严格隔离。
    throttle = hashlib.sha256(json.dumps(scope).encode()).digest()
    token = raw.get('auth') or raw
    fields = (*scope, filename, revision, auth['domain'], auth['access_token'], auth['device_token'],
              token.get('refreshToken') or token.get('refresh_token'), auth['proxy'], auth['proxy_session'])
    session = hashlib.sha256(json.dumps(fields).encode()).digest()
    key = hashlib.sha256(session + period.encode('ascii')).digest()
    lock = _locks.setdefault((asyncio.get_running_loop(), throttle), asyncio.Lock())
    async with lock:
        day = date.today()
        if not current():
            return unavailable(period)
        for lookup in (throttle, session, key):
            entry = _cache.get(lookup)
            if entry and entry[0] > time.monotonic():
                result = entry[1]
                if result['day'] == str(day) or not result['ok']:
                    return _for_period({**result, 'day': str(day), 'cached': True}, period)
            _cache.pop(lookup, None)
        try:
            result, ttl, account_wait = await asyncio.wait_for(
                _query(auth, edition, _start(day, period), day, current), 20)
        except (RuntimeError, ValueError, TypeError, ArithmeticError, OSError, asyncio.TimeoutError, httpx.HTTPError):
            # 不记录响应、线路、凭据或异常原文。身份拒绝也不会触发凭证刷新。
            result, ttl, account_wait = _result(-1), 60, False
        valid = current() and (not result['ok'] or date.today() == day)
        if ttl and (valid or account_wait):
            storage = throttle if account_wait else key if result['ok'] else session
            if storage not in _cache and len(_cache) >= 1024:
                _cache.pop(next(iter(_cache)), None)
            _cache[storage] = time.monotonic() + ttl, dict(result)
        return _for_period(result, period) if valid else unavailable(period)

"""消费准入专用的账单校验，不改变面板展示和自动签到的兼容口径。"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx


_SCALE = 1_000_000
_MAX_UNITS = 2**63 - 1
_BILLING = {'cn': 'https://www.codebuddy.cn', 'global': 'https://www.workbuddy.ai'}
_TZ = timezone(timedelta(hours=8))


def billing_options(auth: dict, realm: str, base: str) -> dict:
    """准入检查只允许该版本的官方账单地址，不跟随跳转。"""
    if not auth.get('_spend_check'):
        return {}
    if base.rstrip('/') != _BILLING[realm] or (realm == 'global' and auth.get('enterprise_id')):
        raise ValueError('无法核实账单来源')
    return {'follow_redirects': False}


def _unique_object(items: list[tuple[str, object]]) -> dict:
    # 对齐 Go encoding/json 的字段匹配。若漏读小写的周期字段，可能错误地
    # 退回数额更高的总套餐余额。同时拒绝大小写不同的同名字段。
    result = {}
    for name, value in items:
        key = name.casefold()
        if key in result:
            raise ValueError('响应含重复字段')
        result[key] = value
    return result


def _decimal(raw: str) -> Decimal:
    if len(raw) > 32 or 'e' in raw.lower() or raw in ('NaN', 'Infinity', '-Infinity'):
        raise ValueError('不支持的数值格式')
    return Decimal(raw)


def verified_data(response: httpx.Response) -> dict:
    """账单和实时模型目录均须明确成功，禁止宽松转换布尔值或字符串业务码。"""
    if (response.status_code != 200 or response.headers.get('age', '') not in ('', '0')
            or len(response.content) > 1 << 20):
        raise ValueError('接口响应无效')
    envelope = json.loads(response.content, parse_float=_decimal, parse_constant=_decimal,
                          object_pairs_hook=_unique_object)
    if (not isinstance(envelope, dict) or type(envelope.get('code')) is not int
            or envelope['code'] != 0 or not isinstance(envelope.get('data'), dict)):
        raise ValueError('接口未明确返回成功')
    return envelope['data']


def _units(value: object) -> int:
    """与上游统一使用非负、最多六位有效小数的定点积分，拒绝静默截断。"""
    if type(value) not in (int, Decimal) or value < 0:
        raise ValueError('积分数值无效')
    numerator, denominator = value.as_integer_ratio()
    result, remainder = divmod(numerator * _SCALE, denominator)
    if remainder or result > _MAX_UNITS:
        raise ValueError('积分数值超出有效范围')
    return result


def _check_expiry(raw: object) -> None:
    if not isinstance(raw, str):
        raise ValueError('到期时间无效')
    if raw:
        at = datetime.strptime(raw.replace('T', ' '), '%Y-%m-%d %H:%M:%S')
        if at.replace(tzinfo=_TZ).timestamp() <= time.time():
            raise ValueError('账单已过期')


def _remaining(package: dict) -> int:
    amounts = {key: _units(package[key]) for key in (
        'capacitysize', 'capacityused', 'capacityremain',
        'cyclecapacitysize', 'cyclecapacityused', 'cyclecapacityremain',
    ) if key in package}
    cycle = amounts.get('cyclecapacitysize', 0)
    if not cycle and (amounts.get('cyclecapacityremain') or amounts.get('cyclecapacityused')):
        raise ValueError('周期额度缺少总量')
    prefix = 'cyclecapacity' if cycle else 'capacity'
    remain = amounts.get(prefix + 'remain')
    if remain is None:
        raise ValueError('积分包缺少余额')
    size = cycle or amounts.get('capacitysize', 0)
    if size:
        used = amounts.get(prefix + 'used', 0)
        if remain > size or used > size:
            raise ValueError('积分包用量异常')
        remain = min(remain, size - used)
    return remain


def read_balance(response: httpx.Response, *, enterprise: bool = False) -> float:
    """严格核验后再合计，不取展示用的两位小数，也不将未知余额解释成零。"""
    data = verified_data(response)
    if enterprise:
        _check_expiry(data.get('cycleendtime', ''))
        limit = _units(data.get('limitnum'))
        used = _units(data.get('credit'))
        if used > limit:
            raise ValueError('企业额度异常')
        return (limit - used) / _SCALE

    envelope = data.get('response')
    if not isinstance(envelope, dict) or 'error' in envelope:
        raise ValueError('账单接口未返回完整响应')
    page = envelope.get('data')
    accounts = page.get('accounts') if isinstance(page, dict) else None
    if not isinstance(accounts, list) or not accounts or len(accounts) > 100:
        raise ValueError('积分包清单无效')
    total_count = page.get('totalcount', len(accounts))
    if type(total_count) is not int or total_count != len(accounts):
        raise ValueError('积分包清单不完整')
    found = False
    total = 0
    for item in accounts:
        if not isinstance(item, dict):
            raise ValueError('积分包结构异常')
        units = (item.get('capacityunit', ''), item.get('originunit', ''))
        if not all(isinstance(unit, str) for unit in units):
            raise ValueError('积分包单位无效')
        # 缺失单位的旧账单兼容为积分。空白单位不可遮蔽另一字段中的资源点。
        credit_units = {unit.strip().lower() in ('credits', 'credit') for unit in units if unit.strip()}
        if len(credit_units) > 1:
            raise ValueError('积分包单位不一致')
        if False in credit_units:
            continue
        _check_expiry(item.get('cycleendtime', ''))
        total += _remaining(item)
        if total > _MAX_UNITS:
            raise ValueError('积分合计溢出')
        found = True
    if not found:
        raise ValueError('无有效积分包')
    return total / _SCALE

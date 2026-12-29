"""消费准入专用的账单校验，不改变面板展示和自动签到的兼容口径。"""
from __future__ import annotations

import json
import re
import time
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import TypeVar

import httpx


_SCALE = 1_000_000
_SUMMARY_SCALE = 100_000_000
_MAX_UNITS = 2**63 - 1
_BILLING = {'cn': 'https://www.codebuddy.cn', 'global': 'https://www.workbuddy.ai'}
_TZ = timezone(timedelta(hours=8))
_AMOUNT = re.compile(r'(?:0|[1-9][0-9]*)(?:\.[0-9]+)?')
_CODE = re.compile(r'[a-zA-Z0-9_-]{1,128}')
_Amount = TypeVar('_Amount', int, Decimal)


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


def _summary_integer(raw: str) -> int:
    if raw.startswith('-') or len(raw) > 19:
        raise ValueError('个人账单整数无效')
    return int(raw)


def verified_data(response: httpx.Response, *, summary_uid: str | None = None) -> dict:
    """账单和实时模型目录均须明确成功，禁止宽松转换布尔值或字符串业务码。"""
    if (response.status_code != 200 or response.headers.get('age') not in (None, '0')
            or len(response.content) > 1 << 20):
        raise ValueError('接口响应无效')
    envelope = json.loads(response.content.decode('utf-8'), parse_float=_decimal, parse_constant=_decimal,
                          parse_int=_summary_integer if summary_uid is not None else int,
                          object_pairs_hook=_unique_object)
    if (not isinstance(envelope, dict) or type(envelope.get('code')) is not int
            or envelope['code'] != 0 or not isinstance(envelope.get('data'), dict)):
        raise ValueError('接口未明确返回成功')
    if summary_uid is not None:
        _check_fields(envelope, summary_uid, {'code', 'data', 'message', 'msg', 'success', 'ok',
                                              'traceid', 'requestid', 'trace_id', 'request_id'})
    return envelope['data']


def _units(value: object, scale: int = _SCALE) -> int:
    """企业额度保留六位。个人 summary 另支持原始十进制字符串和八位有效小数。"""
    if scale == _SUMMARY_SCALE and isinstance(value, str) and _AMOUNT.fullmatch(value):
        value = _decimal(value)
    if (type(value) not in (int, Decimal) or value < 0
            or scale == _SUMMARY_SCALE and isinstance(value, Decimal) and value.is_signed()):
        raise ValueError('积分数值无效')
    numerator, denominator = value.as_integer_ratio()
    result, remainder = divmod(numerator * scale, denominator)
    if remainder or result > _MAX_UNITS:
        raise ValueError('积分数值超出有效范围')
    return result


def adjusted_remain(size: _Amount, used: _Amount, remain: _Amount, frozen: _Amount) -> _Amount:
    """四项须经同一精度的非负校验。按总量核账，冻结只能扣除一次。"""
    if used + remain + frozen == size:
        return remain
    if used + remain == size and frozen <= remain:
        return remain - frozen
    raise ValueError('套餐总量与用量、冻结量不符')


def _check_expiry(raw: object) -> None:
    if not isinstance(raw, str):
        raise ValueError('到期时间无效')
    if raw:
        at = datetime.strptime(raw.replace('T', ' '), '%Y-%m-%d %H:%M:%S')
        if at.replace(tzinfo=_TZ).timestamp() <= time.time():
            raise ValueError('账单已过期')


def _check_fields(obj: dict, uid: str, allowed: set[str]) -> None:
    # summary 只有一份当前用户的套餐汇总。拒绝混入企业归属、另一组账单、
    # 旧字段或含义不明的分页状态，不能从多个候选中挑出较高的数值。
    if not isinstance(obj, dict):
        raise ValueError('账单结构异常')
    for key, value in obj.items():
        if key in ('uid', 'userid', 'user_id'):
            if value != uid:
                raise ValueError('账单用户不符')
        elif key not in allowed or value is None:
            raise ValueError('账单字段无法核实')
        elif key in ('message', 'msg', 'requestid', 'traceid', 'request_id', 'trace_id', 'packagename'):
            if not isinstance(value, str):
                raise ValueError('账单字段类型异常')
        elif key in ('success', 'ok') and value is not True:
            raise ValueError('账单未明确返回成功')


def _summary_expiry(value: object) -> None:
    if type(value) is int and (10**9 <= value < 10**10 or 10**12 <= value < 10**13):
        if value / (1000 if value >= 10**12 else 1) <= time.time():
            raise ValueError('账单已过期')
    elif isinstance(value, str) and len(value) == 19:
        _check_expiry(value)
    else:
        raise ValueError('到期时间无效')


def _is_count(value: object) -> bool:
    return type(value) is int and 0 <= value <= _MAX_UNITS


@dataclass(frozen=True)
class _CreditPackage:
    row: dict
    capacity: int
    used: int
    remain: int
    frozen: int
    available: int


def _expected_amounts(packages: Collection[_CreditPackage]) -> dict[str, set[int]]:
    # 每项均为非负数且不超过套餐总量。汇总及分组只用于交叉核对，不能替代套餐。
    capacity = sum(p.capacity for p in packages)
    if capacity > _MAX_UNITS:
        raise ValueError('积分合计溢出')
    available = sum(p.available for p in packages)
    amounts = {available, sum(p.remain for p in packages), capacity}
    return {
        'totalcredits': amounts, 'credits': amounts, 'usedcredits': {sum(p.used for p in packages)},
        'frozencredits': {sum(p.frozen for p in packages)}, 'remaincredits': {available},
        'remainingcredits': {available}, 'availablecredits': {available},
    }


def _group_packages(group: dict, packages: dict[str, _CreditPackage], referenced: set[str]) -> list[_CreditPackage]:
    """分组只允许引用已核验的积分包，不能带来第二份不同的账单。"""
    keys = {'packagecode', 'packageid'} & group.keys()
    if keys:
        matches = [p.row for p in packages.values() if all(p.row.get(k) == group[k] for k in keys)]
        if 'packages' in group or len(matches) != 1:
            raise ValueError('分组套餐标识不明确')
        rows = matches
    else:
        rows = group['packages']
        if not isinstance(rows, list) or not 0 < len(rows) <= len(packages):
            raise ValueError('分组套餐清单无效')
    linked = []
    for row in rows:
        code = row.get('packagecode') if isinstance(row, dict) else None
        original = packages.get(code) if isinstance(code, str) else None
        if not original or code in referenced or row.keys() != original.row.keys():
            raise ValueError('分组套餐重复或不匹配')
        for key, value in row.items():
            old = original.row[key]
            # 不能让 False == 0 或 1.0 == 1 掩盖重复账单中的类型冲突。
            if (type(value) is not type(old) or value != old
                    or isinstance(value, Decimal) and value.as_tuple() != old.as_tuple()):
                raise ValueError('分组套餐内容不匹配')
        referenced.add(code)
        linked.append(original)
    return linked


def _check_credit_groups(groups: object, uid: str, packages: dict[str, _CreditPackage],
                         expected: dict[str, set[int]]) -> None:
    if not isinstance(groups, list) or len(groups) > 100:
        raise ValueError('积分分组无效')
    labels = {'group', 'groupid', 'groupname', 'grouptype', 'creditgroup', 'creditgroupid',
              'creditgroupname', 'creditgrouptype', 'credittype', 'name', 'id', 'type',
              'code', 'label', 'title', 'description', 'packagename'}
    references = {'packages', 'packagecode', 'packageid'}
    fields = labels | references | expected.keys()
    allowed = fields | {'capacityunit', 'originunit', 'status', 'success', 'ok'}
    totals: dict[str, int] = {}
    referenced: set[str] = set()
    for i, group in enumerate(groups):
        _check_fields(group, uid, allowed)
        status = group.get('status', 0)
        if not fields.intersection(group) or type(status) is not int or status != 0:
            raise ValueError('积分分组信息无效')
        for key in labels.intersection(group):
            value = group[key]
            if not _is_count(value) and not (isinstance(value, str) and value.strip()):
                raise ValueError('积分分组标识无效')
        unit = group.get('capacityunit', group.get('originunit', 'credits'))
        origin = group.get('originunit', unit)
        if (not isinstance(unit, str) or unit.lower() not in ('credit', 'credits')
                or not isinstance(origin, str) or origin.lower() != unit.lower()):
            raise ValueError('积分分组单位无效')
        linked = _group_packages(group, packages, referenced) if references.intersection(group) else []
        bounds = _expected_amounts(linked) if linked else None
        keys = expected.keys() & group.keys()
        if ((i and keys != totals.keys()) or {'credits', 'totalcredits'} <= keys
                or len(keys & {'remaincredits', 'remainingcredits', 'availablecredits'}) > 1):
            raise ValueError('积分分组金额字段冲突')
        for key in keys:
            amount = _units(group[key], _SUMMARY_SCALE)
            if bounds is not None and amount not in bounds[key]:
                raise ValueError('积分分组金额与引用的套餐不符')
            totals[key] = totals.get(key, 0) + amount
    if any(value not in expected[key] for key, value in totals.items()):
        raise ValueError('积分分组合计不符')


def _summary_balance(data: dict, uid: str) -> float:
    _check_fields(data, uid, {'packages', 'totalcount', 'pagenumber', 'pagesize', 'hasmore', 'totalpages',
                               'totalcredits', 'creditgroups', 'success', 'ok',
                               'requestid', 'traceid', 'request_id', 'trace_id'})
    packages = data.get('packages')
    if not isinstance(packages, list) or not 0 < len(packages) <= 100:
        raise ValueError('积分包清单无效')
    count = len(packages)
    if (('pagenumber' in data or 'pagesize' in data)
            and not any(key in data for key in ('totalcount', 'totalpages', 'hasmore'))):
        raise ValueError('无法确认分页是否完整')
    for field, expected in (('totalcount', count), ('pagenumber', 1), ('totalpages', 1)):
        value = data.get(field, expected)
        if type(value) is not int or value != expected:
            raise ValueError('积分包清单不完整')
    size = data.get('pagesize', count)
    if type(size) is not int or size < count or size > _MAX_UNITS or data.get('hasmore', False) is not False:
        raise ValueError('积分包分页异常')
    seen: set[str] = set()
    identifiers: set[str] = set()
    credits: dict[str, _CreditPackage] = {}
    for item in packages:
        _check_fields(item, uid, {
            'packagecode', 'packageid', 'packagename', 'capacityunit', 'originunit', 'status',
            'cycletotalcapacity', 'cycleusedcapacity', 'cycleremaincapacity', 'cyclefrozencapacity', 'totalcount',
            'cycleendtime', 'deductionendtime', 'expiredtime',
        })
        for key, keys in (('packagecode', seen), ('packageid', identifiers)):
            if key == 'packageid' and key not in item:
                continue
            code = item.get(key)
            if not isinstance(code, str) or not _CODE.fullmatch(code) or code.lower() in keys:
                raise ValueError('套餐标识重复或无效')
            keys.add(code.lower())
        status = item.get('status', 0)
        # 套餐内的 TotalCount 是条目元数据，不能证明外层分页已完整。
        if type(status) is not int or status != 0 or not _is_count(item.get('totalcount', 0)):
            raise ValueError('套餐状态无法核实')
        for field in ('cycleendtime', 'deductionendtime', 'expiredtime'):
            if field in item:
                _summary_expiry(item[field])
        unit = item.get('capacityunit')
        origin = item.get('originunit', unit)
        if (not isinstance(unit, str) or unit.lower() not in ('credit', 'credits', 'point', 'points')
                or not isinstance(origin, str) or origin.lower() != unit.lower()):
            raise ValueError('积分包单位无效或不一致')
        capacity, used, remain = (_units(item.get(key), _SUMMARY_SCALE) for key in (
            'cycletotalcapacity', 'cycleusedcapacity', 'cycleremaincapacity',
        ))
        frozen = _units(item.get('cyclefrozencapacity', 0), _SUMMARY_SCALE)
        available = adjusted_remain(capacity, used, remain, frozen)
        if unit.lower() in ('point', 'points'):
            continue
        credits[item['packagecode']] = _CreditPackage(item, capacity, used, remain, frozen, available)
    if not credits:
        raise ValueError('无有效积分包')
    expected = _expected_amounts(credits.values())
    if 'totalcredits' in data and _units(data['totalcredits'], _SUMMARY_SCALE) not in expected['totalcredits']:
        raise ValueError('汇总积分与套餐不符')
    if 'creditgroups' in data:
        _check_credit_groups(data['creditgroups'], uid, credits, expected)
    return sum(p.available for p in credits.values()) / _SUMMARY_SCALE


def read_balance(response: httpx.Response, *, uid: str | None = None, enterprise: bool = False) -> float:
    """严格核验后再合计，不取展示用的两位小数，也不将未知余额解释成零。"""
    if enterprise:
        data = verified_data(response)
        _check_expiry(data.get('cycleendtime', ''))
        limit = _units(data.get('limitnum'))
        used = _units(data.get('credit'))
        if used > limit:
            raise ValueError('企业额度异常')
        return (limit - used) / _SCALE

    if not isinstance(uid, str) or not uid or uid.strip() != uid:
        raise ValueError('账单用户无法核实')
    return _summary_balance(verified_data(response, summary_uid=uid), uid)

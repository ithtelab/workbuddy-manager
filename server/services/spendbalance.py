"""消费准入与额度排队共用的严格账单核验，面板可读取已核实的来源拆分。"""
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
_BILLING_TIME = re.compile(r'\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?', re.ASCII)
_CODE = re.compile(r'[a-zA-Z0-9_-]{1,128}')
_Amount = TypeVar('_Amount', int, Decimal)
_SUBSCRIPTION_FIELDS = {
    'subscriptionpackagecode', 'subscriptionpackagename', 'ispaiduser', 'isprotectedpriceuser', 'protrialstatus',
}
_CYCLE_FIELDS = {'cycletotalcapacity', 'cycleusedcapacity', 'cycleremaincapacity', 'cyclefrozencapacity'}
_SOURCES = {'plan_base', 'plan_bonus', 'addon', 'benefit', 'model_exclusive'}
_LABEL_INVALID = re.compile(r'[\x00-\x1f\x7f-\x9f\ud800-\udfff\ufffd]')


class _BalanceError(ValueError):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def failure_reason(exc: BaseException) -> str:
    """只传递已知分类。响应正文、未知字段名和异常详情都不进入诊断。"""
    if isinstance(exc, _BalanceError) and exc.reason in {
        'schema', 'group_mismatch', 'identity', 'incomplete', 'amount',
    }:
        return exc.reason
    if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
        return 'schema'
    return 'unverified'


def billing_options(auth: dict, realm: str, base: str) -> dict:
    """准入检查只允许该版本的官方账单地址，不跟随跳转。"""
    if not auth.get('_spend_check'):
        return {}
    if base.rstrip('/') != _BILLING[realm] or (realm == 'global' and auth.get('enterprise_id')):
        raise _BalanceError('identity', '无法核实账单来源')
    return {'follow_redirects': False}


def _unique_object(items: list[tuple[str, object]]) -> dict:
    # 对齐 Go encoding/json 的字段匹配。若漏读小写的周期字段，可能错误地
    # 退回数额更高的总套餐余额。同时拒绝大小写不同的同名字段。
    result = {}
    for name, value in items:
        key = name.casefold()
        if key in result:
            raise _BalanceError('schema', '响应含重复字段')
        result[key] = value
    return result


def _summary_object(items: list[tuple[str, object]]) -> dict:
    # 个人汇总使用固定英文字段。先拒绝会在不同语言中折叠成已知键的兼容字符。
    if any(not name.isascii() for name, _ in items):
        raise _BalanceError('schema', '账单字段名无效')
    return _unique_object(items)


def _decimal(raw: str) -> Decimal:
    if len(raw) > 32 or 'e' in raw.lower() or raw in ('NaN', 'Infinity', '-Infinity'):
        raise _BalanceError('amount', '不支持的数值格式')
    return Decimal(raw)


def _summary_integer(raw: str) -> int:
    # -0 转成 int 后会丢失符号。其余负数交给金额、分页或元数据各自拒绝。
    if raw == '-0' or len(raw) > 19:
        raise _BalanceError('schema', '个人账单整数无效')
    return int(raw)


def _enterprise_integer(raw: str) -> int | Decimal:
    # 不能将企业金额中的 -0 静默变成已核实的 0。
    return Decimal(raw) if raw == '-0' else int(raw)


def _verified_envelope(response: httpx.Response, *, summary_uid: str | None = None, enterprise: bool = False) -> dict:
    """账单和实时模型目录均须明确成功，禁止宽松转换布尔值或字符串业务码。"""
    if (response.status_code != 200 or response.headers.get('age') not in (None, '0')
            or len(response.content) > 1 << 20):
        raise ValueError('接口响应无效')
    integer = _enterprise_integer if enterprise else int
    try:
        envelope = json.loads(response.content.decode('utf-8'), parse_float=_decimal, parse_constant=_decimal,
                              parse_int=_summary_integer if summary_uid is not None else integer,
                              object_pairs_hook=_summary_object if summary_uid is not None else _unique_object)
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
        raise _BalanceError('schema', '账单响应无法解析') from None
    if not isinstance(envelope, dict) or type(envelope.get('code')) is not int:
        raise _BalanceError('schema', '接口响应结构无效')
    if envelope['code'] != 0:
        raise ValueError('接口未明确返回成功')
    if not isinstance(envelope.get('data'), dict):
        raise _BalanceError('schema', '接口响应缺少数据')
    if summary_uid is not None:
        _check_fields(envelope, summary_uid, {'code', 'data', 'message', 'msg', 'success', 'ok',
                                              'traceid', 'requestid', 'trace_id', 'request_id'})
    return envelope


def verified_data(response: httpx.Response, *, summary_uid: str | None = None) -> dict:
    return _verified_envelope(response, summary_uid=summary_uid)['data']


def _units(value: object, scale: int = _SCALE) -> int:
    """企业额度保留六位。个人 summary 另支持原始十进制字符串和八位有效小数。"""
    if scale == _SUMMARY_SCALE and isinstance(value, str) and _AMOUNT.fullmatch(value):
        value = _decimal(value)
    if (type(value) not in (int, Decimal) or value < 0
            or isinstance(value, Decimal) and value.is_signed()):
        raise _BalanceError('amount', '积分数值无效')
    numerator, denominator = value.as_integer_ratio()
    result, remainder = divmod(numerator * scale, denominator)
    if remainder or result > _MAX_UNITS:
        raise _BalanceError('amount', '积分数值超出有效范围')
    return result


def adjusted_remain(size: _Amount, used: _Amount, remain: _Amount, frozen: _Amount) -> _Amount:
    """四项须经同一精度的非负校验。按总量核账，冻结只能扣除一次。"""
    if used + remain + frozen == size:
        return remain
    if used + remain == size and frozen <= remain:
        return remain - frozen
    raise _BalanceError('amount', '套餐总量与用量、冻结量不符')


def _check_expiry(raw: object) -> int:
    if not isinstance(raw, str) or not _BILLING_TIME.fullmatch(raw):
        raise _BalanceError('incomplete', '到期时间无效')
    try:
        expires = datetime.fromisoformat(raw).replace(tzinfo=_TZ).timestamp()
    except ValueError:
        raise _BalanceError('incomplete', '到期时间无效') from None
    if expires <= time.time():
        raise _BalanceError('incomplete', '账单已过期')
    return int(expires)


def _check_fields(obj: dict, uid: str, allowed: set[str]) -> None:
    # summary 只有一份当前用户的套餐汇总。拒绝混入企业归属、另一组账单、
    # 旧字段或含义不明的分页状态，不能从多个候选中挑出较高的数值。
    if not isinstance(obj, dict):
        raise _BalanceError('schema', '账单结构异常')
    for key, value in obj.items():
        if key in ('uid', 'userid', 'user_id'):
            if value != uid:
                raise _BalanceError('identity', '账单用户不符')
        elif key in ('enterpriseid', 'enterprise_id', 'tenantid', 'tenant_id'):
            raise _BalanceError('identity', '账单企业不符')
        elif key not in allowed or value is None:
            raise _BalanceError('schema', '账单字段无法核实')
        elif key in ('message', 'msg', 'requestid', 'traceid', 'request_id', 'trace_id', 'packagename'):
            if not isinstance(value, str):
                raise _BalanceError('schema', '账单字段类型异常')
        elif key in ('success', 'ok') and value is not True:
            raise _BalanceError('schema', '账单未明确返回成功')


def _summary_expiry(value: object) -> int:
    if type(value) is int and (10**9 <= value < 10**10 or 10**12 <= value < 10**13):
        expires = value / (1000 if value >= 10**12 else 1)
        if expires <= time.time():
            raise _BalanceError('incomplete', '账单已过期')
        return int(expires)
    if isinstance(value, str) and len(value) == 19:
        return _check_expiry(value)
    raise _BalanceError('incomplete', '到期时间无效')


def _is_count(value: object) -> bool:
    return type(value) is int and 0 <= value <= _MAX_UNITS


def _valid_label(value: object) -> bool:
    return isinstance(value, str) and len(value) <= 256 and not _LABEL_INVALID.search(value)


def _check_subscription(data: dict) -> None:
    """订阅信息不参与金额核算。体验版可没有套餐代码或名称。"""
    code = data.get('subscriptionpackagecode', '')
    if (not isinstance(code, str) or (code and not _CODE.fullmatch(code))
            or not _valid_label(data.get('subscriptionpackagename', ''))
            or not isinstance(data.get('ispaiduser', False), bool)
            or not isinstance(data.get('isprotectedpriceuser', False), bool)
            or not _is_count(data.get('protrialstatus', 0))):
        raise _BalanceError('schema', '订阅信息无法核实')


@dataclass(frozen=True)
class _CreditPackage:
    row: dict
    capacity: int
    used: int
    remain: int
    frozen: int
    available: int


def _cycle_amounts(item: dict) -> _CreditPackage:
    capacity, used, remain = (_units(item.get(key), _SUMMARY_SCALE) for key in (
        'cycletotalcapacity', 'cycleusedcapacity', 'cycleremaincapacity',
    ))
    frozen = _units(item.get('cyclefrozencapacity', 0), _SUMMARY_SCALE)
    available = adjusted_remain(capacity, used, remain, frozen)
    return _CreditPackage(item, capacity, used, remain, frozen, available)


def _totals(packages: Collection[_CreditPackage]) -> tuple[int, int, int, int]:
    # 不同层级的原始余量可能含冻结额也可能已扣除，统一比较净额。
    return (sum(p.capacity for p in packages), sum(p.used for p in packages),
            sum(p.frozen for p in packages), sum(p.available for p in packages))


def _expected_amounts(packages: Collection[_CreditPackage]) -> dict[str, set[int]]:
    # 每项均为非负数且不超过套餐总量。汇总及分组只用于交叉核对，不能替代套餐。
    capacity, used, frozen, available = _totals(packages)
    if capacity > _MAX_UNITS:
        raise _BalanceError('amount', '积分合计溢出')
    amounts = {available, sum(p.remain for p in packages), capacity}
    return {
        'totalcredits': amounts, 'credits': amounts, 'usedcredits': {used},
        'frozencredits': {frozen}, 'remaincredits': {available},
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


def _capacity_unit(row: dict, default: str | None = None) -> str:
    unit = row.get('capacityunit', default)
    origin = row.get('originunit', unit)
    if (not isinstance(unit, str) or not unit.isascii() or not isinstance(origin, str)
            or not origin.isascii() or origin.lower() != unit.lower()):
        raise _BalanceError('schema', '积分单位缺失或不一致')
    return unit.lower()


def _source_groups(groups: list, uid: str, packages: dict[str, _CreditPackage]) -> dict[str, int]:
    """按来源拆分的积分是套餐余额的另一种视图，不能再加一遍。"""
    sources: dict[str, _CreditPackage] = {}
    allowed = _CYCLE_FIELDS | {'kind', 'name', 'totalcount', 'capacityunit', 'originunit', 'status', 'success', 'ok'}
    for group in groups:
        _check_fields(group, uid, allowed)
        kind = group.get('kind')
        if not isinstance(kind, str) or kind not in _SOURCES or kind in sources:
            raise ValueError('积分来源未知或重复')
        if 'name' in group and (not _valid_label(group['name']) or not group['name'].strip()):
            raise ValueError('积分来源名称无效')
        # TotalCount 是该来源的批次数，不等于套餐个数或外层分页数量。
        status = group.get('status', 0)
        if type(status) is not int or status != 0 or not _is_count(group.get('totalcount', 0)):
            raise ValueError('积分来源状态异常')
        if _capacity_unit(group) not in ('credit', 'credits'):
            raise ValueError('积分来源单位无效')
        sources[kind] = _cycle_amounts(group)
    if _totals(sources.values()) != _totals(packages.values()):
        raise ValueError('积分来源合计与套餐不符')
    return {kind: p.available for kind, p in sources.items()}


def _check_credit_groups(groups: object, uid: str, packages: dict[str, _CreditPackage],
                         expected: dict[str, set[int]]) -> dict[str, int]:
    try:
        if not isinstance(groups, list) or len(groups) > 100:
            raise ValueError('积分分组无效')
        # 整份清单采用同一结构。来源分组不能掺入仅有名称或按套餐引用的旧分组。
        markers = _CYCLE_FIELDS | {'kind', 'totalcount'}
        if any(isinstance(row, dict) and markers.intersection(row) for row in groups):
            return _source_groups(groups, uid, packages)
        _check_legacy_groups(groups, uid, packages, expected)
        return {}
    except ValueError as exc:
        if failure_reason(exc) == 'identity':
            raise
        raise _BalanceError('group_mismatch', '积分分组无法核实') from exc


def _check_legacy_groups(groups: list, uid: str, packages: dict[str, _CreditPackage],
                         expected: dict[str, set[int]]) -> None:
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
        if _capacity_unit(group, group.get('originunit', 'credits')) not in ('credit', 'credits'):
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


def _summary_units(response: httpx.Response, uid: str | None, verification: dict | None = None) -> dict[str, int]:
    if not isinstance(uid, str) or not uid or uid.strip() != uid:
        raise _BalanceError('identity', '账单用户无法核实')
    data = verified_data(response, summary_uid=uid)
    deadlines: list[int] = []
    _check_fields(data, uid, _SUBSCRIPTION_FIELDS | {
        'packages', 'totalcount', 'pagenumber', 'pagesize', 'hasmore', 'totalpages',
        'totalcredits', 'creditgroups', 'success', 'ok', 'requestid', 'traceid', 'request_id', 'trace_id',
    })
    _check_subscription(data)
    packages = data.get('packages')
    if not isinstance(packages, list) or not 0 < len(packages) <= 100:
        raise _BalanceError('incomplete', '积分包清单无效')
    count = len(packages)
    if (('pagenumber' in data or 'pagesize' in data)
            and not any(key in data for key in ('totalcount', 'totalpages', 'hasmore'))):
        raise _BalanceError('incomplete', '无法确认分页是否完整')
    for field, expected in (('totalcount', count), ('pagenumber', 1), ('totalpages', 1)):
        value = data.get(field, expected)
        if type(value) is not int or value != expected:
            raise _BalanceError('incomplete', '积分包清单不完整')
    size = data.get('pagesize', count)
    if type(size) is not int or size < count or size > _MAX_UNITS or data.get('hasmore', False) is not False:
        raise _BalanceError('incomplete', '积分包分页异常')
    seen: set[str] = set()
    identifiers: set[str] = set()
    credits: dict[str, _CreditPackage] = {}
    for item in packages:
        _check_fields(item, uid, _CYCLE_FIELDS | {
            'packagecode', 'packageid', 'packagename', 'capacityunit', 'originunit', 'status',
            'totalcount',
            'cycleendtime', 'deductionendtime', 'expiredtime',
        })
        for key, keys in (('packagecode', seen), ('packageid', identifiers)):
            if key == 'packageid' and key not in item:
                continue
            code = item.get(key)
            if not isinstance(code, str) or not _CODE.fullmatch(code) or code.lower() in keys:
                raise _BalanceError('schema', '套餐标识重复或无效')
            keys.add(code.lower())
        status = item.get('status', 0)
        # 套餐内的 TotalCount 是条目元数据，不能证明外层分页已完整。
        if type(status) is not int or status != 0 or not _is_count(item.get('totalcount', 0)):
            raise _BalanceError('schema', '套餐状态无法核实')
        for field in ('cycleendtime', 'deductionendtime', 'expiredtime'):
            if field in item:
                deadlines.append(_summary_expiry(item[field]))
        unit = _capacity_unit(item)
        if unit not in ('credit', 'credits', 'point', 'points'):
            raise _BalanceError('schema', '积分包单位无效或不一致')
        package = _cycle_amounts(item)
        if unit in ('point', 'points'):
            continue
        credits[item['packagecode']] = package
    if not credits:
        raise _BalanceError('incomplete', '无有效积分包')
    expected = _expected_amounts(credits.values())
    if 'totalcredits' in data and _units(data['totalcredits'], _SUMMARY_SCALE) not in expected['totalcredits']:
        raise _BalanceError('amount', '汇总积分与套餐不符')
    sources = _check_credit_groups(data.get('creditgroups', []), uid, credits, expected)
    # 专属积分缺少当前模型的授权范围，不能当成通用余额放行或用于启停。
    general = sum(p.available for p in credits.values()) - sources.get('model_exclusive', 0)
    if verification is not None and deadlines:
        verification['valid_until'] = min(deadlines)
    # 旧账单可凭总量、已用和余量核对净额，但缺失的冻结字段不能被展示成零。
    result = {'general': general, **sources}
    if all('cyclefrozencapacity' in p.row for p in credits.values()):
        result['frozen'] = sum(p.frozen for p in credits.values())
    return result


def summary_breakdown(response: httpx.Response, *, uid: str) -> dict[str, float]:
    """个人账单的已核实净额。只报告实际返回的来源，缺项不补零。"""
    units = _summary_units(response, uid)
    return {key: value / _SUMMARY_SCALE for key, value in units.items()}


def _enterprise_balance(response: httpx.Response, uid: str | None, enterprise_id: str | None,
                        verification: dict | None) -> float:
    """企业账单只认本期额度和已用量。旧响应允许省略身份，回显时两层都要核对。"""
    envelope = _verified_envelope(response, enterprise=True)
    data = envelope['data']
    deadlines: list[int] = []
    for page in (envelope, data):
        for key in ('uid', 'userid', 'user_id'):
            if key in page and (not isinstance(uid, str) or not uid or page[key] != uid):
                raise _BalanceError('identity', '账单用户不符')
        for key in ('enterpriseid', 'enterprise_id', 'tenantid', 'tenant_id'):
            if key in page and (not isinstance(enterprise_id, str) or not enterprise_id or page[key] != enterprise_id):
                raise _BalanceError('identity', '账单企业不符')
        code = page.get('code', 0)
        if (type(code) is not int or code != 0 or 'error' in page or page.get('success', True) is not True
                or page.get('ok', True) is not True):
            raise ValueError('企业账单未明确返回成功')
        if page.get('cycleendtime', '') != '':
            deadlines.append(_check_expiry(page['cycleendtime']))
        if {'response', 'packages', 'accounts', 'limit_num', 'used_num'}.intersection(page):
            raise _BalanceError('amount', '企业额度来源不明确')
    if 'data' in data or {'limitnum', 'credit'}.intersection(envelope):
        raise _BalanceError('amount', '企业额度来源不明确')
    limit = _units(data.get('limitnum'))
    used = _units(data.get('credit'))
    if used > limit:
        raise _BalanceError('amount', '企业额度异常')
    if verification is not None and deadlines:
        verification['valid_until'] = min(deadlines)
    return (limit - used) / _SCALE


def read_balance(response: httpx.Response, *, uid: str | None = None, enterprise: bool = False,
                 enterprise_id: str | None = None, verification: dict | None = None) -> float:
    """严格核验后再合计，不取展示用的两位小数，也不将未知余额解释成零。"""
    if enterprise:
        return _enterprise_balance(response, uid, enterprise_id, verification)
    return _summary_units(response, uid, verification)['general'] / _SUMMARY_SCALE

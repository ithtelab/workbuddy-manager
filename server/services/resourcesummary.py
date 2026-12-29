"""个人资源汇总与到期明细。汇总是唯一余额来源，明细只拆分已核对的到期批次。"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import re

from . import spendbalance

SUMMARY_PATH = '/billing/meter/get-user-resource-summary'
_METER = '/billing/meter/get-user-resource-'
# 已知套餐码决定明细接口和到期规则。未知的新套餐照常读取汇总，不猜付费类型。
_ORIGINAL_PAID = {
    'TCACA_code_002_AkiJS3ZHF5', 'TCACA_code_009_0XmEQc2xOf', 'TCACA_code_023_4xbGhMrE6q',
    'TCACA_code_026_BaESVICNoi', 'TCACA_code_027_0FCGVA6vSa', 'TCACA_code_038_OhvqZtiPKr',
}
_ORIGINAL_FREE = {
    'TCACA_code_007_nzdH5h4Nl0', 'TCACA_code_008_cfWoLwvjU4', 'TCACA_code_028_NtpWi0jzXs',
    'TCACA_code_029_6wCGEWquYy', 'TCACA_code_030_BjSt89qTvr',
}
# #622 国际版的月包、加油包、奖励和签到各有独立商品码。只查询汇总中实际出现的码。
_PAID = _ORIGINAL_PAID | {
    'TCACA_code_003_FAnt7lcmRT', 'TCACA_code_005_maRGyrHhw1',
    'TCACA_code_036_lupO5WgNdG', 'TCACA_code_043_6oIkxT7Z0S',
}
_FREE = _ORIGINAL_FREE | {
    'TCACA_code_001_PqouKr6QWV', 'TCACA_code_006_DbXS0lrypC', 'TCACA_code_035_ArVxJcGDsm',
    'TCACA_code_037_WxOD3MpI2o', 'TCACA_code_039_KRcQj7wUat', 'TCACA_code_040_mi9rCYg46x',
    'TCACA_code_053_E7ena9i4Ov',
}
_MONTHLY = {'TCACA_code_008_cfWoLwvjU4', 'TCACA_code_035_ArVxJcGDsm'}
_RECURRING = _MONTHLY | {
    'TCACA_code_001_PqouKr6QWV', 'TCACA_code_002_AkiJS3ZHF5', 'TCACA_code_003_FAnt7lcmRT',
    'TCACA_code_005_maRGyrHhw1', 'TCACA_code_023_4xbGhMrE6q', 'TCACA_code_026_BaESVICNoi',
    'TCACA_code_027_0FCGVA6vSa', 'TCACA_code_037_WxOD3MpI2o', 'TCACA_code_039_KRcQj7wUat',
    'TCACA_code_040_mi9rCYg46x', 'TCACA_code_043_6oIkxT7Z0S',
}
_TZ = timezone(timedelta(hours=8))
_AMOUNT = re.compile(r'[0-9]{1,11}(?:\.[0-9]{1,8}0*)?')
_LIMIT = Decimal('92233720368.54775807')
_CYCLE_REMAIN = ('cyclecapacityremainprecise', 'cycleremaincapacity', 'cyclecapacityremain')
_CYCLE_SIZE = ('cyclecapacitysizeprecise', 'cycletotalcapacity', 'cyclecapacitysize')
_CYCLE_USED = ('cyclecapacityusedprecise', 'cycleusedcapacity', 'cyclecapacityused')


@dataclass(frozen=True)
class Package:
    code: str
    remain: Decimal
    expiry: int | None
    created: int
    # 仅供旧流水快照对账。同一笔额度被移到正确日期，不能算成一次新到账。
    previous_expiry: int | None = None
    previous_zero: bool = False


def _unique(fields):
    obj = {}
    keys = set()
    for name, value in fields:
        if name.casefold() in keys:
            raise ValueError('账单字段重复')
        keys.add(name.casefold())
        obj[name] = value
    return obj


def _owner(obj: dict, uid: str, enterprise: str = '') -> None:
    if any(value != uid or not uid for key, value in obj.items()
           if key.casefold() in ('userid', 'uid', 'user_id')):
        raise ValueError('账单用户不匹配')
    if any(value != enterprise for key, value in obj.items()
           if key.casefold() in ('enterpriseid', 'enterprise_id', 'tenantid', 'tenant_id')):
        raise ValueError('账单企业不匹配')


def _payload(response, uid: str, enterprise: str = '') -> dict:
    raw = getattr(response, 'content', None)
    if isinstance(raw, bytes):
        if len(raw) > 1 << 20:
            raise ValueError('账单过大')
        obj = json.loads(raw, object_pairs_hook=_unique, parse_float=Decimal)
    else:
        obj = response.json()
    for _ in range(5):
        if not isinstance(obj, dict):
            break
        page = {k.lower(): v for k, v in obj.items()}
        if (str(page.get('code', '0')) not in ('0', '200') or 'error' in page
                or page.get('success', True) is not True or page.get('ok', True) is not True):
            raise ValueError('账单未确认成功')
        _owner(obj, uid, enterprise)
        children = [k for k in ('data', 'response', 'packages', 'accounts', 'limitnum', 'limit_num') if k in page]
        if len(children) != 1:
            break
        if children[0] not in ('data', 'response'):
            return page
        obj = page[children[0]]
    raise ValueError('缺少资源清单')


def _single_period(item: dict) -> dict:
    # 多周期可能包含尚未生效的额度，不能据此拆分当前余额或推断到期时间。
    periods = next((v for k, v in item.items() if k.lower() == 'sliceperiodusagedetails'), None)
    if not isinstance(periods, list) or len(periods) != 1:
        return {}
    if not isinstance(periods[0], dict):
        raise ValueError('套餐周期无效')
    return periods[0]


def rows(response, uid: str, *, detail: bool = False) -> tuple[str, list]:
    """支持新版 Packages、明细 Accounts 和服务端仍包装在 Response.Data 内的响应。"""
    page = _payload(response, uid)
    kind = 'packages' if 'packages' in page else 'accounts'
    items = page.get(kind)
    if not isinstance(items, list):
        raise ValueError('账单结构不明确')
    expected = {'totalcount': len(items), 'pagenumber': 1, 'totalpages': 1}
    if detail and kind == 'accounts':
        # 部分明细接口把数字写成十进制字符串，完整性和单页校验不变。
        for key in (*expected, 'pagesize'):
            raw = page.get(key)
            if isinstance(raw, str) and re.fullmatch(r'[0-9]{1,10}', raw):
                page[key] = int(raw)
    if (page.get('hasmore', False) is not False
            or (('pagenumber' in page or 'pagesize' in page)
                and not {'totalcount', 'totalpages', 'hasmore'}.intersection(page))
            or ('pagesize' in page and (type(page['pagesize']) is not int or page['pagesize'] < max(1, len(items))))
            or any(k in page and (type(page[k]) is not int or page[k] != value)
                   for k, value in expected.items())):
        raise ValueError('账单分页不完整')
    for item in items:
        if isinstance(item, dict):
            _owner(item, uid)
            _owner(_single_period(item), uid)
    return kind, items


def enterprise_usage(response, uid: str, enterprise: str) -> tuple[Decimal | None, int | None]:
    """企业 credit 是本期已用额度。缺失时无法推断余额，-1 表示不限量。"""
    page = _payload(response, uid, enterprise)
    if 'credit' in page and 'used_num' in page:
        raise ValueError('企业已用额度不明确')
    used = _amount(page, 'credit', 'used_num')
    if used is None:
        raise ValueError('缺少企业已用额度')
    if page.get('limitnum', page.get('limit_num')) in (-1, '-1'):
        return None, None
    limit = _amount(page, 'limitnum', 'limit_num')
    if limit is None:
        raise ValueError('缺少企业额度')
    return max(Decimal(0), limit - used), _first_time((page,), 'cycleendtime', 'cycleresettime')


def _amount(obj: dict, *fields: str) -> Decimal | None:
    for name in fields:
        if name in obj:
            raw = obj[name]
            # 只允许第八位之后补零，不能在核账前把真实的第九位舍掉。限制展开指数的长度。
            value = format(raw, 'f') if isinstance(raw, Decimal) and -30 <= raw.as_tuple().exponent <= 10 else str(raw)
            if len(value) > 32 or not _AMOUNT.fullmatch(value) or Decimal(value) > _LIMIT:
                raise ValueError('套餐额度无效')
            return Decimal(value)
    return None


def _timestamp(raw, *, strict: bool = False) -> int | None:
    value = str(raw or '').strip()
    if not value:
        return None
    # 账单周期只接受明确的秒、毫秒或日历日期。短占位数会错误地遮住实际截止时间。
    if strict and not re.fullmatch(r'(?:[1-9][0-9]{9}(?:[0-9]{3})?|[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[T ].+)?)', value):
        return None
    if re.fullmatch(r'[0-9]{1,13}', value):
        stamp = int(value)
        if stamp >= 10**12:
            stamp //= 1000
        return stamp if 0 < stamp < 253402214400 else None
    try:
        when = datetime.fromisoformat(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=_TZ)
        stamp = int(when.timestamp())
        return stamp if 0 < stamp < 253402214400 else None
    except (ValueError, OverflowError, OSError):
        return None


def _first_time(sources: tuple[dict, ...], *names: str, strict: bool = False) -> int | None:
    # 上游有时用 "0" 等占位。只跳过解析失败的值，已过期的有效时间仍按原顺序取用。
    for name in names:
        for source in sources:
            if name in source and (stamp := _timestamp(source[name], strict=strict)) is not None:
                return stamp
    return None


def _recurring_expiry(code: str, sources: tuple[dict, ...]) -> int | None:
    """周期余额按本期和整份资源中较早的截止时刻计算。"""
    cycle = _first_time(sources, 'cycleendtime', strict=True)
    if code in _MONTHLY and not cycle:
        # 体验月包的资源有效期可能长达数年，缺本期时间须补查，不按日历猜月底。
        return None
    resource = _first_time(sources, 'deductionendtime', 'expiredtime', strict=True)
    if cycle and resource:
        return min(cycle, resource)
    return resource or cycle


def _package_fields(item: dict) -> tuple[dict, dict, set[str]]:
    if not isinstance(item, dict):
        raise ValueError('套餐无效')
    outer = {key.lower(): value for key, value in item.items()}
    period = {key.lower(): value for key, value in _single_period(item).items()}
    units = {str(source[key]).strip().lower() for source in (outer, period)
             for key in ('capacityunit', 'originunit') if key in source}
    return outer, period, units


def legacy_accounts(items: list) -> list[dict]:
    """直接复用已验归属和分页的 Accounts 行。旧版只认外层数值，不把明细再加一次。"""
    accounts = []
    for item in items:
        outer, period, units = _package_fields(item)
        if units - {'', 'credit', 'credits'}:
            continue
        account = {}
        for name in ('CycleCapacitySize', 'CycleCapacityUsed', 'CycleCapacityRemain',
                     'CapacityRemain', 'CreateTime', 'CycleEndTime'):
            if name.lower() in outer:
                value = outer[name.lower()]
                # JSON 浮点数经 rows 解析为 Decimal，字符串和布尔值仍不能冒充余额。
                account[name] = float(value) if isinstance(value, Decimal) else value
        resource = _first_time((outer, period), 'deductionendtime', 'expiredtime')
        inner = _timestamp(period.get('cycleendtime'))
        cycle = _timestamp(outer.get('cycleendtime'), strict=True)
        code = outer.get('packagecode')
        account['_expiry_fallback'] = resource or inner
        account['_resolved_expiry'] = (_recurring_expiry(code, (outer, period))
                                       if isinstance(code, str) and code in _RECURRING
                                       else cycle or resource or inner)
        accounts.append(account)
    return accounts


def packages(items: list, *, detail: bool = False) -> list[Package]:
    out = []
    seen = set()
    for item in items:
        outer, period, units = _package_fields(item)
        if units and units <= {'point', 'points'}:
            continue
        if units - {'credit', 'credits'}:
            raise ValueError('套餐单位不明确')
        code = outer.get('packagecode')
        if (not isinstance(code, str) or not code or code.strip() != code
                or (not detail and code.casefold() in seen)):
            raise ValueError('套餐编号缺失或重复')
        seen.add(code.casefold())
        fields = period | outer
        # 周期总量出现但缺少周期余额时，不能拿整个套餐的余额冒充本周期余额。
        remain = _amount(fields, *_CYCLE_REMAIN)
        size = _amount(fields, *_CYCLE_SIZE)
        used = _amount(fields, *_CYCLE_USED)
        frozen = _amount(fields, 'cyclefrozencapacity')
        previous_zero = False
        # 一次性资源的明细可能带一整组零值周期字段。只接受有明确正容量的精确字段。
        # 不改变汇总余额，也不拿整包余额替换已用完的非零周期。
        if (detail and remain == 0 and not size and not used and not frozen
                and _amount(fields, 'capacitysizeprecise') and _amount(fields, 'capacityremainprecise')
                and not any(_amount(fields, k) for k in _CYCLE_REMAIN + _CYCLE_SIZE + _CYCLE_USED)):
            previous_zero = True
            remain = None
        if remain is None and not size and not used and not frozen:
            for prefix in ('capacity', 'sliceperiodcapacity'):
                remain = _amount(fields, prefix + 'remainprecise', prefix + 'remain')
                size = _amount(fields, prefix + 'sizeprecise', prefix + 'size')
                used = _amount(fields, prefix + 'usedprecise', prefix + 'used')
                if remain is not None or size or used:
                    break
        if remain is None or (size is not None and remain > size):
            raise ValueError('套餐余额不明确')
        if size is not None and used is not None:
            remain = spendbalance.adjusted_remain(size, used, remain, frozen or Decimal(0))
        elif frozen:
            raise ValueError('缺少冻结额度对应的周期总量或用量')
        previous = _first_time((outer, period), 'deductionendtime', 'expiredtime', 'cycleendtime')
        expiry = _recurring_expiry(code, (outer, period)) if code in _RECURRING else previous
        count = outer.get('totalcount')
        if (not detail and (code in _FREE or code in _PAID)
                and re.fullmatch(r'[0-9]{1,10}', str(count)) and int(count) > 1):
            # 同码多批不能共用汇总给出的一个截止时刻。明细总额相符后才能按批分配。
            expiry = None
        created = _timestamp(outer.get('createtime')) or 0
        out.append(Package(code, remain, expiry, created, previous, previous_zero))
    if (items and not out) or sum((p.remain for p in out), Decimal(0)) > _LIMIT:
        raise ValueError('无法确认积分余额')
    return out


def detail_requests(summary: list[Package]):
    missing = {p.code for p in summary if p.remain > 0 and not p.expiry}
    for category, codes in (('paid', _PAID), ('free', _FREE)):
        selected = sorted(missing & codes)
        if not selected:
            continue
        body = {'PageNumber': 1, 'PageSize': 200, 'Status': [0, 3], 'PackageCodes': selected}
        if category == 'paid':
            body['NeedRenewInfo'] = True
        else:
            date = datetime.now(_TZ).strftime('%Y-%m-%d')
            body.update(SlicePeriodStartTime=f'{date} 00:00:00', SlicePeriodEndTime=f'{date} 23:59:59')
        yield _METER + category + '-packages', body


def expiring(summary: list[Package], details: list[Package], *, previous: bool = False) -> list[Package]:
    """账单可能在两次读取间变动，批次合计不一致时不推断到期金额。"""
    if previous:
        # v2.19.0 的旧日期只用于比较升级前后的流水。完全复用当次响应，不再访问账单服务。
        summary = [replace(p, expiry=p.previous_expiry) for p in summary]
        details = [replace(p, expiry=p.previous_expiry) for p in details
                   if not p.previous_zero and (p.code in _ORIGINAL_FREE or p.code in _ORIGINAL_PAID)]
    result = []
    for item in summary:
        if item.remain <= 0:
            continue
        if item.expiry:
            result.append(item)
            continue
        batches = [p for p in details if p.code == item.code and p.remain > 0]
        if sum(p.remain for p in batches) == item.remain:
            result.extend(p for p in batches if p.expiry)
    return sorted(result, key=lambda p: p.expiry)

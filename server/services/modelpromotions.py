"""模型目录只读优惠信息。只关联已经可见的模型，不参与积分、计费或路由决策。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re
import time
import unicodedata

from ..logsafe import has_credentials


_SHANGHAI = timezone(timedelta(hours=8))
_PRIVATE = re.compile(
    r'(?i)token|password|passwd|secret|authorization|bearer|cookie|session|credential|'
    r'api[-_ ]?key|access[-_ ]?key|https?[:/]|www\.|//|[a-z0-9-]+\.[a-z]{2,}\b|'
    r'(?:^|[^a-z0-9])(?:sk-|gh[pousr]_|github_pat_|eyj[a-z0-9_-])|'
    r'[a-z0-9_]{24,}|[0-9]{7,}|密钥|令牌|密码|手机号|身份证|账号')


def _copy(value: object, limit: int) -> str:
    if not isinstance(value, str) or len(value) > limit or not value.isprintable():
        return ''
    clean = unicodedata.normalize('NFKC', value)
    if has_credentials(clean) or _PRIVATE.search(clean) or not re.fullmatch(
            r'[\u3400-\u9fffA-Za-z0-9 ,.!?%():;+\-~、。×–—【】]+', clean):
        return ''
    return value.strip()


def alias_target(value: object) -> dict:
    """仅接受来自实际条目的明确模型 ID，拒绝 URL、凭据和含空白的别名目标。"""
    if (isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:+/-]{0,127}', value)
            and not has_credentials(value) and not _PRIVATE.search(value) and '..' not in value):
        return {'alias_of': value}
    return {}


def public_fields(model: dict, *, now: float | None = None) -> dict:
    """只投影安全的展示字段。未知折扣不猜数字，过期或类型错误直接忽略。"""
    numeric = model.get('promotion_numeric')
    if type(numeric) is not bool:
        return {}
    out = {}
    for field, limit in (('promotion_label', 32), ('promotion_hint', 180)):
        text = _copy(model.get(field), limit)
        if text:
            out[field] = text
    if not out and not numeric:
        return {}
    if 'promotion_ends_at' in model:
        end = model['promotion_ends_at']
        if type(end) is not int or not (time.time() if now is None else now) < end < 253402300800:
            return {}
        out['promotion_ends_at'] = end
    return {**out, 'promotion_numeric': numeric}


def clean_listing(row: dict, *, local_catalog: bool = False) -> dict:
    """去掉未经验证的促销原文和归属声明。网关稍后按已解析的映射补充真实别名。"""
    out = {k: v for k, v in row.items() if k not in ('modelPromotions', 'alias_of', 'promotions')
           and not str(k).startswith('promotion_')}
    if local_catalog:
        out.update(public_fields(row))
    return out


def _timestamp(raw: object) -> float:
    if not isinstance(raw, str) or not re.fullmatch(
            r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}'
            r'(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])', raw):
        raise ValueError
    return datetime.fromisoformat(raw.replace('Z', '+00:00')).timestamp()


def _second(raw: object) -> int:
    if not isinstance(raw, str) or not re.fullmatch(r'(?:[01]?[0-9]|2[0-3]):[0-5][0-9]', raw):
        raise ValueError
    hour, minute = raw.split(':')
    return int(hour) * 3600 + int(minute) * 60


@dataclass(frozen=True, slots=True)
class _Offer:
    priority: int
    fields: dict
    starts: float | None
    ends: int | None
    daily: tuple[tuple[int, int], ...]

    def active_fields(self, now: float) -> dict:
        if self.starts is not None and now < self.starts:
            return {}
        end = self.ends
        if end is not None and now >= end:
            return {}
        if self.daily:
            midnight = int(datetime.fromtimestamp(now, _SHANGHAI).replace(
                hour=0, minute=0, second=0, microsecond=0).timestamp())
            # 跨午夜的窗口同时检查今天和昨天的起点，截止时间取已确认的最早边界。
            windows = [day + stop for start, stop in self.daily
                       for day in (midnight, midnight - 86400) if day + start <= now < day + stop]
            if not windows:
                return {}
            end = min(windows + ([end] if end is not None else []))
        return {**self.fields, **({'promotion_ends_at': end} if end is not None else {})}


def _parse(raw: dict) -> _Offer | None:
    priority = raw.get('priority', 0)
    if type(priority) is not int or not -(2**31) <= priority < 2**31:
        return None
    schedule = raw.get('schedule', {})
    if (not isinstance(schedule, dict)
            or set(schedule) - {'timezone', 'validFrom', 'validUntil', 'daily'}
            or ('timezone' in schedule and schedule['timezone'] != 'Asia/Shanghai')):
        return None
    start = _timestamp(schedule['validFrom']) if 'validFrom' in schedule else None
    stop = int(_timestamp(schedule['validUntil'])) if 'validUntil' in schedule else None
    if start is not None and stop is not None and stop <= start:
        return None
    windows = []
    if 'daily' in schedule:
        daily = schedule['daily']
        if (not isinstance(daily, list) or not 0 < len(daily) <= 48
                or schedule.get('timezone') != 'Asia/Shanghai'):
            return None
        for window in daily:
            if not isinstance(window, dict) or set(window) != {'start', 'end'}:
                return None
            lower, upper = _second(window['start']), _second(window['end'])
            if lower == upper:
                return None
            windows.append((lower, upper if lower < upper else upper + 86400))
    discount = raw.get('discount')
    factor = discount.get('factor') if isinstance(discount, dict) else None
    badge, hover = raw.get('badge'), raw.get('hover')
    fields = public_fields({
        'promotion_label': badge.get('label') if isinstance(badge, dict) else None,
        'promotion_hint': hover.get('textZh') if isinstance(hover, dict) else None,
        'promotion_numeric': type(factor) in (int, float) and 0 <= factor < 1,
    })
    return _Offer(priority, fields, start, stop, tuple(windows)) if fields else None


def for_catalog(config: object, models: dict) -> dict[str, list[_Offer]]:
    """只保留已核验的必要字段。活动 id、原始文案、链接、追踪信息均不进入缓存。"""
    offers: dict[str, list[_Offer]] = {}
    rules = config.get('modelPromotions') if isinstance(config, dict) else None
    if not isinstance(rules, list) or len(rules) > 512:
        return offers
    for raw in rules:
        if not isinstance(raw, dict) or raw.get('enabled') is not True:
            continue
        ids = raw.get('modelIds')
        if not isinstance(ids, list) or not 0 < len(ids) <= 512:
            continue
        try:
            offer = _parse(raw)
        except (ValueError, OverflowError, OSError):
            continue
        if offer:
            for mid in {item for item in ids if isinstance(item, str) and item in models}:
                offers.setdefault(mid, []).append(offer)
    return offers


def active(offers: list[_Offer], now: float) -> dict:
    for offer in sorted(offers, key=lambda entry: entry.priority, reverse=True):
        fields = offer.active_fields(now)
        if fields:
            return fields
    return {}

"""请求级模型限流（6004 / model_cooling）自动回退服务。

默认**关闭**（映射表为空 `{}`）：只有管理员显式配置规则后才会生效，避免用户
在不知情的情况下从免费模型静默切到付费模型消耗积分。

配置后，当原模型在本次请求中遇到上游 `6004` 模型级限流（429 含 `6004` /
`reason=model_cooling`，或 `503 no_healthy_account` 且 `reason` 为 `model_cooling`，
或 `reason=unavailable` 且带正 `Retry-After` 头）时，仅在当前请求内改写模型并
重试一次（最多重试 1 次，不循环、不跨 realm）。原模型冷却恢复后，后续请求仍
优先命中原模型。

配置优先级：
1. 环境变量 `WB_RATE_FALLBACK_ENABLED=0/false/off/no` → 强制关闭。
2. 数据库设置 `settings.rate_limit_fallback_map`（JSON 对象；`{}` 表示禁用）。
3. 环境变量 `WB_RATE_FALLBACK_MAP`（JSON 对象）。
4. 内置默认 `{}`（opt-in）。
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
from collections.abc import Mapping
from typing import Any, Awaitable, Callable

from .. import db, keysvc
from . import grouppool

logger = logging.getLogger('workbuddy.ratefallback')

SETTING_KEY = 'rate_limit_fallback_map'
DEFAULT_FALLBACKS: dict[str, str] = {}

_DISABLED_VALUES = frozenset({'0', 'false', 'off', 'no'})
_CODE_6004_RE = re.compile(r'"(?:code|errCode|error_code)"\s*:\s*"?6004\b|^\s*6004\s*[:：]|\b6004\s*[:：]')


def enabled() -> bool:
    raw = os.environ.get('WB_RATE_FALLBACK_ENABLED', '1').strip().lower()
    return raw not in _DISABLED_VALUES


def _split_realm(model: str) -> tuple[str, str]:
    if model.startswith('global:'):
        return 'global', model[7:]
    if model.startswith('cn:'):
        return 'cn', model[3:]
    return 'cn', model


def _normalize(mapping: object) -> dict[str, str]:
    if not isinstance(mapping, dict):
        return {}
    out: dict[str, str] = {}
    for raw_k, raw_v in mapping.items():
        if raw_k is None or raw_v is None:
            continue
        k = str(raw_k).strip()
        v = str(raw_v).strip()
        if not k or not v or k == '*' or v == '*':
            continue
        if _split_realm(k) == _split_realm(v):
            continue
        if _split_realm(k)[0] != _split_realm(v)[0]:
            continue
        out[k] = v
    return out


def validate(raw: object) -> dict[str, str]:
    """校验并归一化要落库的限流回退表；非法值抛 `ValueError`。"""
    if not isinstance(raw, dict):
        raise ValueError('限流回退配置必须是一个对象')
    clean: dict[str, str] = {}
    for raw_k, raw_v in raw.items():
        k = '' if raw_k is None else str(raw_k).strip()
        v = '' if raw_v is None else str(raw_v).strip()
        if not k or not v:
            continue
        if k == '*' or v == '*':
            raise ValueError('限流回退不支持通配符 *，请填写具体模型名')
        src_realm, src_bare = _split_realm(k)
        dst_realm, dst_bare = _split_realm(v)
        if not src_bare or not dst_bare:
            raise ValueError('模型名不能为空')
        if src_realm != dst_realm:
            raise ValueError('限流回退不支持跨版本（国内版 / 国际版）跳转')
        if src_bare == dst_bare:
            raise ValueError('回退目标不能与原模型相同')
        clean[k] = v
    return clean


def load_map() -> dict[str, str]:
    if not enabled():
        return {}

    try:
        db_raw = db.get_setting(SETTING_KEY, None)
    except Exception:  # noqa: BLE001 - DB 异常不阻断主请求
        db_raw = None
    if isinstance(db_raw, dict):
        return _normalize(db_raw)

    env_raw = (os.environ.get('WB_RATE_FALLBACK_MAP') or '').strip()
    if env_raw:
        try:
            parsed = json.loads(env_raw)
        except ValueError as exc:
            logger.warning('[ratefallback] invalid WB_RATE_FALLBACK_MAP JSON, disabling fallback: %s', exc)
            return {}
        if isinstance(parsed, dict):
            return _normalize(parsed)
        logger.warning('[ratefallback] WB_RATE_FALLBACK_MAP is not a JSON object, disabling fallback')

    return _normalize(DEFAULT_FALLBACKS)


def target_for(model: str | None, key: dict | None = None) -> str | None:
    if not isinstance(model, str) or not model.strip():
        return None
    m = model.strip()
    table = load_map()
    if not table:
        return None

    key_realm = keysvc._norm_realm((key or {}).get('realm'))
    target: str | None = None

    if m.startswith('global:'):
        if key_realm == 'cn':
            return None
        cand = table.get(m)
        if not cand or cand.startswith('cn:') or not cand.startswith('global:'):
            return None
        target = cand
    elif m.startswith('cn:'):
        bare = m[3:]
        cand = table.get(m) or table.get(bare)
        if not cand or cand.startswith('global:'):
            return None
        target = cand if ':' in cand else f'cn:{cand}'
    else:
        exact = table.get(m)
        if exact:
            target = exact
            if key_realm == 'cn':
                if target.startswith('global:'):
                    return None
                if ':' not in target:
                    target = f'cn:{target}'
        else:
            pref = table.get(f'cn:{m}')
            if not pref or pref.startswith('global:'):
                return None
            if pref.startswith('cn:') and key_realm != 'cn':
                target = pref[3:]
            elif key_realm == 'cn' and ':' not in pref:
                target = f'cn:{pref}'
            else:
                target = pref

    if not target:
        return None
    if _split_realm(m) == _split_realm(target):
        return None
    if _split_realm(m)[0] != _split_realm(target)[0]:
        return None
    return target


def _node_has_6004(node: object) -> bool:
    if not isinstance(node, dict):
        return False
    for k in ('code', 'errCode', 'error_code'):
        val = node.get(k)
        if val is not None and str(val).strip() == '6004':
            return True
    return False


def _has_code_6004(body: object, err_obj: dict, text: str) -> bool:
    if _node_has_6004(body) or _node_has_6004(err_obj):
        return True
    msg = err_obj.get('message') if isinstance(err_obj, dict) else None
    if isinstance(msg, str) and msg.lstrip().startswith('{'):
        try:
            nested = json.loads(msg)
        except (ValueError, RecursionError):
            nested = None
        if _node_has_6004(nested):
            return True
    if isinstance(msg, str) and _CODE_6004_RE.search(msg):
        return True
    return bool(_CODE_6004_RE.search(text or ''))


def _has_positive_retry_after(headers: object) -> bool:
    if not isinstance(headers, Mapping):
        return False
    for k, v in headers.items():
        if str(k).lower() == 'retry-after':
            try:
                num = float(str(v).strip())
            except (TypeError, ValueError):
                return False
            return math.isfinite(num) and num > 0
    return False


def should_fallback(failure: Any) -> bool:
    if failure is None:
        return False
    if (
        getattr(failure, 'request_rejected', False)
        or getattr(failure, 'credit_reserved', False)
    ):
        return False

    body = getattr(failure, 'body', None)
    if isinstance(body, dict) and isinstance(body.get('error'), dict):
        err_obj = body['error']
    elif isinstance(body, dict):
        err_obj = body
    else:
        err_obj = {}

    status = getattr(failure, 'status', None)
    if status == 429:
        reason = str(err_obj.get('reason') or '').strip()
        if reason == 'model_busy':
            return False
        if reason == 'model_cooling':
            return True
        return _has_code_6004(body, err_obj, str(getattr(failure, 'text', '') or ''))

    if status == 503:
        code = str(err_obj.get('code') or '').strip()
        reason = str(err_obj.get('reason') or '').strip()
        if code != 'no_healthy_account':
            return False
        if reason == 'model_cooling':
            return True
        if reason == 'unavailable' and _has_positive_retry_after(getattr(failure, 'headers', None)):
            return True
        return False

    return False


async def post_with_fallback(
    upstream: dict,
    url: str,
    body: dict,
    headers: dict,
    *,
    key: dict | None,
    mapped: str | None,
    http_failure_fn: Callable[[Any, Any], Any],
    timeout_fn: Callable[[], float],
):
    async def _send():
        async with grouppool.upstream_client(upstream, timeout_fn(), connect=5) as client:
            resp = await client.post(url, json=body, headers=headers)
        try:
            data = resp.json()
        except Exception:  # noqa: BLE001
            data = None
        failure = http_failure_fn(resp, data)
        return resp, data, failure

    resp, data, failure = await _send()
    if failure and should_fallback(failure):
        current = body.get('model') if isinstance(body, dict) else mapped
        fb = target_for(current, key)
        if fb:
            logger.info(
                '[ratefallback] sync %s -> %s (status=%s)',
                current,
                fb,
                getattr(failure, 'status', None),
            )
            if isinstance(body, dict):
                body['model'] = fb
            mapped = fb
            resp, data, failure = await _send()

    return resp, data, failure, mapped


async def stream_with_fallback(
    upstream: dict,
    url: str,
    body: dict,
    headers: dict,
    *,
    key: dict | None,
    mapped: str | None,
    handshake_fn: Callable[..., Awaitable[tuple[Any, Any]]],
    timeout_fn: Callable[[], float],
    handshake_limit: int = 1 << 20,
):
    async def _open():
        client = grouppool.upstream_client(upstream, timeout_fn(), connect=5)
        try:
            req = client.build_request('POST', url, json=body, headers=headers)
            resp = await client.send(req, stream=True)
        except Exception:
            await client.aclose()
            raise
        failure, chunks = await handshake_fn(resp, client, limit=handshake_limit)
        return client, resp, failure, chunks

    client, resp, failure, chunks = await _open()
    if failure and should_fallback(failure):
        current = body.get('model') if isinstance(body, dict) else mapped
        fb = target_for(current, key)
        if fb:
            logger.info(
                '[ratefallback] stream %s -> %s (status=%s)',
                current,
                fb,
                getattr(failure, 'status', None),
            )
            if isinstance(body, dict):
                body['model'] = fb
            mapped = fb
            client, resp, failure, chunks = await _open()

    return client, resp, failure, chunks, mapped

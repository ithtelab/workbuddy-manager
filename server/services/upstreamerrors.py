"""独立组和网关共用的上游等待信号与认证错误。只输出校验后的时间或固定枚举。"""
from __future__ import annotations

import datetime as dt
import json
import math
import re
import time
from collections.abc import Mapping
from email.utils import parsedate_to_datetime
from urllib.request import parse_http_list


AUTH_MESSAGES = {
    'auth_gateway_unavailable': '上游认证网关暂时不可用，请稍后再试。',
    'auth_realm_unavailable': '账号所属版本已关闭或与配置不一致，请检查版本设置。',
    'token_revoked': '上游已撤销账号凭证，请在管理端重新登录。',
    'token_expired': '上游账号凭证已过期，请在管理端检查续期或重新登录。',
    'account_restricted': '上游账号访问受限，请在官方客户端核实账号状态。',
    'session_dead': '上游账号会话已失效，请在管理端重新登录。',
    'auth_rejected': '上游拒绝了账号认证，请在管理端检查账号状态。',
}
AUTH_REASONS = {
    'token_revoked': '401 token revoked',
    'token_expired': '401 token expired',
    'account_restricted': 'account restricted by upstream (policy restriction)',
    'session_dead': '12153 session dead',
    'auth_rejected': '401 auth rejected',
}
ACCOUNT_CHANGED = '请求期间账号凭证已变更，请稍后重试。'
# 续期暂不可用只用于转发诊断，不纳入账号认证失败的判定。
GATEWAY_MESSAGES = {
    **AUTH_MESSAGES,
    'account_changed': ACCOUNT_CHANGED,
    'refresh_busy': '上游账号正在续期，请等待续期完成。',
    'refresh_unavailable': '上游账号续期暂未完成，请检查续期结果和等待时间。',
}
POOL_MESSAGES = {
    'cooling': '当前账号正在冷却，请稍后重试。',
    'model_cooling': '当前模型正在冷却，请稍后重试。',
    'model_missing': '11102: service info not found',
    'credit_exhausted': '当前账号积分已耗尽，请检查余额。',
    'reauth': '上游账号凭证不可用，请在管理端检查登录状态。',
    'paused': '账号已停用或处于保护性暂停，请检查账号状态。',
    'restricted': AUTH_MESSAGES['account_restricted'],
    'busy': '账号并发已满，请稍后重试。',
    'empty': '绑定分组内没有可用的对应版本账号。',
    'upstream_unreachable': '上游连接失败，请检查网络或上游服务状态。',
    'unavailable': '上游暂时无法提供服务，请检查账号状态。',
}


def pool_error(status: int, data: object) -> dict | None:
    """仅 503 账号池信封可传递固定的认证或未选号原因，不带回上游私有字段。"""
    if status != 503 or not isinstance(data, dict):
        return None
    source = data['error'] if isinstance(data.get('error'), dict) else data
    code, reason = str(source.get('code') or ''), str(source.get('reason') or '')
    if code in GATEWAY_MESSAGES:
        return {'type': 'api_error', 'code': code, 'message': GATEWAY_MESSAGES[code]}
    if code == 'no_healthy_account' and reason in POOL_MESSAGES:
        return {'type': 'api_error', 'code': code, 'reason': reason, 'message': POOL_MESSAGES[reason]}
    return None


def _token_signal(text: str, explicit: bool = False) -> str:
    if not explicit and not re.search(
        r'\b(?:(?:access|refresh|invalid|bearer)[ _-]?token|credentials?|'
        r'token (?:has been |has |was |is )?(?:revoked|expired))\b|令牌|凭证|憑證|token已', text,
    ):
        return ''
    revoked = bool(re.search(r'\brevoked\b|撤销|吊销|撤銷|吊銷', text))
    expired = bool(re.search(r'\bexpired\b|过期|過期', text))
    if revoked == expired or re.search(r'\b(?:not|never) (?:revoked|expired)\b|未撤销|未过期|未吊销', text):
        return ''
    return 'token_revoked' if revoked else 'token_expired'


def _bearer_signal(headers) -> str:
    """各 challenge 互相隔离。只取 Bearer invalid_token 的描述，不存储原头。"""
    if not isinstance(headers, Mapping):
        return ''
    value = next((str(v) for k, v in headers.items() if k.lower() == 'www-authenticate'), '')
    if not value or len(value) > 8192:
        return ''
    challenges: list[dict] = []
    current = None
    for part in parse_http_list(value):
        challenge = re.fullmatch(r'([a-zA-Z][\w.-]*)(?:[ \t]+([^= \t].*))?', part)
        if challenge:
            current = None
            if challenge[1].casefold() == 'bearer':
                current = {}
                challenges.append(current)
            part = challenge[2] or ''
        if current is not None:
            key, _, val = part.partition('=')
            val = val.strip()
            if val.startswith('"') != val.endswith('"'):
                continue
            current[key.strip().casefold()] = val.strip('"').casefold()
    signals = {_token_signal(fields.get('error_description', ''), explicit=True)
               for fields in challenges if fields.get('error') == 'invalid_token'}
    if 'token_revoked' in signals:
        return 'token_revoked'
    if 'token_expired' in signals:
        return 'token_expired'
    return 'auth_rejected' if signals else ''


_HTML_DOCUMENT = re.compile(r'<(?:html|!doctype\s+html)(?:\s+[^<>]*)?>', re.ASCII | re.I)


def _html_document(text: str) -> bool:
    """只认文档开头，忽略代理插在页面前面的注释，不在普通文本或 JSON 中搜标签。"""
    prefix = text[:4096]
    while prefix.startswith('<!--'):
        end = prefix.find('-->', 4)
        if end < 0:
            return False
        prefix = prefix[end + 3:].lstrip()
    return _HTML_DOCUMENT.match(prefix) is not None


def _auth_fields(obj: dict, codes: set[str], messages: list[str]) -> None:
    for key in ('code', 'errCode', 'error_code'):
        code = obj.get(key)
        if type(code) in (str, int):
            codes.add(str(code).strip().casefold())
    for key in ('message', 'msg', 'error_description', 'displayMsg', 'displayTips'):
        val = obj.get(key)
        for item in (val.values() if isinstance(val, dict) else [val]):
            if isinstance(item, str):
                messages.append(item[:2048].casefold())


def auth_signal(status: int, text: str | bytes, headers=None) -> str:
    """区分凭据拒绝与认证网关故障。后者只终止本次请求，不写入账号状态。"""
    if status not in (200, 400, 401, 403):
        return ''
    if isinstance(text, bytes):
        text = text.decode('utf-8', errors='replace')
    text = (text or '').lstrip('\ufeff \t\r\n')
    # 代理错误页和登录跳转页可回显任意业务码、异常文案，只有明确的凭据挑战头可信。
    if status in (401, 403) and text.startswith('<') and _html_document(text):
        return _bearer_signal(headers) or 'auth_gateway_unavailable'
    try:
        obj = json.loads(text)
    except (TypeError, ValueError, RecursionError):
        obj = None
    codes: set[str] = set()
    messages: list[str] = []
    if isinstance(obj, dict):
        _auth_fields(obj, codes, messages)
        error = obj.get('error')
        # 成功响应的 data、请求 ID 和模型输出不应触发认证告警。
        failed = bool(codes - {'', '0', '200', 'ok', 'success'}
                      or (error and not isinstance(error, list)) or obj.get('success') is False)
        if status == 200 and not failed:
            return ''
        if isinstance(error, str):
            codes.add(error.strip().casefold())
            messages.append(error[:2048].casefold())
        if obj.get('externalRevocation') is True:
            codes.add('token_revoked')
        for source in (error, obj.get('data'), obj.get('extError'),
                       error.get('data') if isinstance(error, dict) else None):
            if isinstance(source, dict):
                _auth_fields(source, codes, messages)
                if source.get('externalRevocation') is True:
                    codes.add('token_revoked')
    elif status == 200:
        return ''
    elif not text.startswith(('{', '[', '"')):
        messages.append(text[:2048].casefold())
    message = '\n'.join(messages)
    if ('account_restricted' in codes
            or ('11140' in codes and any(marker in message for marker in (
                'unusual activity', 'abnormal activity', '异常行为', '異常行為',
                '安全策略限制', 'request illegal', 'account banned')))
            or re.search(r'账[号户]访问受限|帳[號戶]訪問受限|account access (?:is )?restricted', message)
            or '账号因安全策略限制' in message or '帳號因安全策略限制' in message):
        return 'account_restricted'
    if status == 401:
        codes.add(_bearer_signal(headers))
    codes.add(_token_signal(message, explicit='invalid_token' in codes))
    if 'token_revoked' in codes:
        return 'token_revoked'
    if (codes & {'session_dead', '12153', 'invalid_grant'} or 'offline user session not found' in message
            or re.match(r'^\s*(?:code\s*[:=]\s*)?12153(?:\s|[:：]|$)', message)):
        return 'session_dead'
    if codes & {'token_expired', 'expired_token'}:
        return 'token_expired'
    if status == 401 or codes & {'401', 'auth_rejected', 'unauthorized', 'invalid_token'}:
        return 'auth_rejected'
    return ''


_DAY = 86400
_RESET_CLOCK = re.compile(
    r'(?:将在|reset(?:s)?\s+at)\s*(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})'
    r'(?:\s*(UTC|GMT|Z)(?:\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?)?)?', re.I)


def _positive(value: object) -> int:
    text = str(value).strip()
    return int(text) if re.fullmatch(r'[0-9]{1,15}', text) else 0


def clock_wait(text: str | None, now: float | None = None) -> int | None:
    """6004 文案带 UTC±N 时按该时区换算，缺省按本地时钟。"""
    match = _RESET_CLOCK.search(text or '')
    if not match:
        return None
    try:
        zone, sign, hours, minutes = match.groups()[6:]
        tz = dt.timezone.utc if zone else None
        if sign:
            if int(minutes or 0) >= 60:
                return None
            offset = dt.timedelta(hours=int(hours), minutes=int(minutes or 0))
            tz = dt.timezone(-offset if sign == '-' else offset)
        when = dt.datetime(*(int(v) for v in match.groups()[:6]), tzinfo=tz)
        wait = math.ceil(when.timestamp() - (time.time() if now is None else now))
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return min(wait, _DAY) if wait > 0 else None


def retry_seconds(headers, text: str = '', *, now: float | None = None) -> int | None:
    """同 Go 上游。优先可信的 HTTP 头，再取结构化秒数和重置文案，绝不转发原头。"""
    if now is None:
        now = time.time()
    fields = {k.lower(): str(v).strip() for k, v in headers.items()} if isinstance(headers, Mapping) else {}
    value = fields.get('retry-after', '')
    wait = _positive(value)
    if not wait and 0 < len(value) <= 64 and value.endswith(' GMT'):
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is not None:
                wait = math.ceil(date.timestamp() - now)
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    if 0 < wait <= _DAY:
        return wait
    millis = _positive(fields.get('retry-after-ms'))
    if 0 < millis <= _DAY * 1000:
        return math.ceil(millis / 1000)
    reset = _positive(fields.get('x-ratelimit-reset'))
    if reset:
        wait = math.ceil((reset / 1000 if reset >= 10**12 else reset) - now)
        if 0 < wait <= _DAY:
            return wait
    if not text:
        return None
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        data = None
    if isinstance(data, dict):
        sources = [data, data.get('retry_policy'), data.get('data'), data.get('error')]
        for obj in sources:
            if isinstance(obj, dict):
                wait = _positive(obj.get('retry_after'))
                if 0 < wait <= _DAY:
                    return wait
        # 上游可能对中文重置文案做 JSON Unicode 转义，先解码再匹配。
        for obj in sources:
            if isinstance(obj, dict):
                for name in ('msg', 'message'):
                    value = obj.get(name)
                    if isinstance(value, str) and (wait := clock_wait(value, now)):
                        return wait
    return clock_wait(text, now)

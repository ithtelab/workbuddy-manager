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


def pool_wait_allowed(error: dict) -> bool:
    return error['code'] == 'refresh_busy' or error.get('reason') in ('cooling', 'model_cooling', 'busy')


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


_ACCESS_EXPIRED = re.compile(
    r'^(?:(?:the |this )?(?:(?:access|bearer)[ _-]?)?token (?:has been |was |has |is )?expired'
    r'|expired (?:access|bearer)[ _-]?token|(?:访问|存取)?(?:令牌|权杖|權杖|token)\s*(?:已[经經]?)?[过過]期)'
    r'(?:$|[.,;:!。，；：！])')
_NOT_ACCESS = re.compile(
    r'\b(?:refresh|device|id|session)[ _-]?token\b|\brt\b|刷新(?:令牌|凭证|憑證|token)|更新權杖|续期凭证'
    r'|设备令牌|会话令牌|revok|撤[销銷]|吊[销銷]|未[过過]期|\b(?:not|never) expired\b|expired (?:or|and)\b|[?？]'
    r'|request illegal|account (?:is )?banned|invalid[ _-]?grant|too many requests|rate[ _-]?limit'
    r'|异常行为|異常行為|请求过于频繁|限流')


def _access_envelope_allows(text: str) -> bool:
    """仅在明确报告过期时再核对原始信封，避免重复键盖掉拒绝或禁止重试的指示。"""
    if not text.startswith(('{', '[', '"')):
        return True

    def unique_fields(pairs):
        if len({k.casefold() for k, _ in pairs}) != len(pairs):
            raise ValueError
        return dict(pairs)

    try:
        obj = json.loads(text, object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        return False
    if not isinstance(obj, dict) or obj.get('choices') or obj.get('success') is True:
        return False
    error = obj.get('error')
    for node in (obj, error, obj.get('data'), obj.get('extError'),
                 error.get('data') if isinstance(error, dict) else None):
        if not isinstance(node, dict):
            continue
        if any(k in node and type(node[k]) not in (int, str) for k in ('code', 'errCode', 'error_code')):
            return False
        policy = node.get('retry_policy', {})
        if not isinstance(policy, dict) or policy.get('retry', True) is not True:
            return False
    return True


def _bearer_signal(headers, *, access_only: bool = False) -> str:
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
            if access_only and key.strip().casefold() in current:
                current['_ambiguous'] = True
            current[key.strip().casefold()] = val.strip('"').casefold()
    signals = set()
    for fields in challenges:
        if fields.get('error') != 'invalid_token':
            continue
        desc = fields.get('error_description', '').strip()
        signal = _token_signal(desc, explicit=True)
        if access_only and signal == 'token_expired' and (
                fields.get('_ambiguous') or _NOT_ACCESS.search(desc)
                or not (_ACCESS_EXPIRED.match(desc) or desc == 'expired')):
            signal = ''
        signals.add(signal)
    if 'token_revoked' in signals:
        return 'token_revoked'
    if access_only and len(signals) > 1:
        return 'auth_rejected'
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


def auth_signal(status: int, text: str | bytes, headers=None, *, access_only: bool = False) -> str:
    """区分凭据拒绝与认证网关故障。后者只终止本次请求，不写入账号状态。"""
    if status not in (200, 400, 401, 403):
        return ''
    if isinstance(text, bytes):
        text = text.decode('utf-8', errors='replace')
    text = (text or '').lstrip('\ufeff \t\r\n')
    # 代理错误页和登录跳转页可回显任意业务码、异常文案，只有明确的凭据挑战头可信。
    if status in (401, 403) and text.startswith('<') and _html_document(text):
        signal = _bearer_signal(headers, access_only=access_only)
        if access_only and signal == 'token_expired':
            return 'auth_gateway_unavailable'
        return signal or 'auth_gateway_unavailable'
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
        codes.add(_bearer_signal(headers, access_only=access_only))
    explicit_expiry = bool(codes & {'token_expired', 'expired_token'})
    codes.add(_token_signal(message, explicit='invalid_token' in codes))
    if access_only and any(_ACCESS_EXPIRED.match(m.strip()) for m in messages):
        explicit_expiry = True
        codes.add('token_expired')
    if 'token_revoked' in codes:
        return 'token_revoked'
    if (codes & {'session_dead', '12153', 'invalid_grant'} or 'offline user session not found' in message
            or re.match(r'^\s*(?:code\s*[:=]\s*)?12153(?:\s|[:：]|$)', message)):
        return 'session_dead'
    if codes & {'token_expired', 'expired_token'}:
        # 转发处的过期信号会让下一个独立请求使用本账号的刷新凭证。
        # 刷新授权自身失效、拒绝重试、冲突的业务码或含糊描述均不能授权此操作。
        if access_only:
            clear = explicit_expiry or ('invalid_token' in codes and any(m.strip() == 'expired' for m in messages))
            allowed = {'', '0', '200', '400', '401', 'invalid_token', 'token_expired', 'expired_token'}
            if (status == 403 or not clear or codes - allowed or _NOT_ACCESS.search(message)
                    or not _access_envelope_allows(text)):
                return 'auth_rejected'
        return 'token_expired'
    if status == 401 or codes & {'401', 'auth_rejected', 'unauthorized', 'invalid_token'}:
        return 'auth_rejected'
    return ''


_DAY = 86400
_MODEL_BUSY = re.compile(
    r'^(?:model busy|this model is currently saturated|模型繁忙)(?:$|[.,;:!。，；：！])', re.I)


def _codes(node: dict) -> set[str]:
    return {str(node[k]).strip() for k in ('code', 'errCode', 'error_code') if k in node}


def chat_code(node: dict, fallback=None):
    """保留显式 code，仅在两个别名无歧义时才兼容 errCode / error_code。"""
    if 'code' in node:
        return node['code']
    if 'errCode' in node and 'error_code' in node and len(_codes(node)) != 1:
        return fallback
    code = node.get('errCode', node.get('error_code'))
    return code if type(code) in (str, int) else fallback


def chat_failure(event: dict) -> bool:
    """只信任失败信封本身。正常回答、显式成功或嵌在 data 里的示例不参与判断。"""
    if event.get('choices') or event.get('success') is True:
        return False
    if event.get('error'):
        return True
    code = chat_code(event)
    return type(code) in (int, str) and str(code).strip().lower() not in ('', '0', '200', 'ok', 'success')


CHANNEL_CODE = 'channel_check_rejected'
CHANNEL_MESSAGE = '本次请求未通过上游渠道校验，请使用官方支持的客户端。'
REQUEST_MESSAGES = {
    CHANNEL_CODE: CHANNEL_MESSAGE,
    'content_blocked': '本次请求未通过上游内容审核。',
    'request_rejected': '上游已拒绝本次请求，未提供具体原因。',
}
_REQUEST_CODES = {'11128', '11-128'}
_REQUEST_DENIED = re.compile(
    r'^(?:request blocked|request rejected|请求被拦截|请求已被拦截|请求被拒绝|請求被攔截|請求被拒絕)(?:$|[\s.,!?;:。，！？；：])',
    re.I,
)
_CHANNEL_TEXT = re.compile(
    r'渠道校[验驗]|通路驗證|\b(?:channel verification|official client|illegal api invocation from an unapproved channel)\b',
    re.I,
)


def channel_message(text: str) -> bool:
    """只检测渠道语义。调用方还须核对同一错误的业务码。"""
    return bool(_CHANNEL_TEXT.search(text))


def request_error(status: int, data: object) -> dict | None:
    """11128 由渠道校验、内容审核等共用。只读错误节点和旧网关的一层 JSON message。"""
    if not (200 <= status < 300 or status in (400, 403)):
        return None
    if not isinstance(data, dict) or not chat_failure(data):
        return None
    source = data['error'] if isinstance(data.get('error'), dict) else data
    # 外层认证拒绝、限流等错误不能被内层的示例覆盖。
    if source is not data and _codes(data) - {'', '0', '200', '400', '403'}:
        return None
    if source.get('choices') or source.get('success') is True or source.get('externalRevocation') is True:
        return None
    auth_envelope = data
    codes = _codes(source)
    message = source.get('message')
    if (source is not data and len(codes) <= 1
            and (codes <= _REQUEST_CODES | {'', '400', '403'} or source.get('code', '') is None)
            and isinstance(message, str) and message.lstrip().startswith('{')):
        try:
            source = json.loads(message)
        except (ValueError, RecursionError):
            return None
        if not isinstance(source, dict):
            return None
        # 还原结构后再查认证信号，防止把字符串内的 requestId 等当成凭据错误。
        auth_envelope = {**data, 'error': source}
        codes = _codes(source)
    if len(codes) != 1 or source.get('choices') or source.get('success') is True:
        return None
    code = next(iter(codes))
    if code not in REQUEST_MESSAGES and code not in _REQUEST_CODES:
        return None
    # 真实凭据拒绝优先。不要把撤销、登录失效或权限受限变成渠道问题。
    if auth_signal(status, json.dumps(auth_envelope)):
        return None
    if code not in REQUEST_MESSAGES:
        details = [source.get('msg'), source.get('message')]
        for key in ('displayTips', 'displayMsg'):
            value = source.get(key)
            if isinstance(value, dict):
                details.extend(value.get(k) for k in ('zh', 'en', 'zh-CN', 'zh-TW', 'zh-hant'))
            else:
                details.append(value)
        messages = [v[:4096].strip() for v in details
                    if isinstance(v, str) and not v.lstrip().startswith(('{', '['))]
        if any(channel_message(msg) for msg in messages):
            code = CHANNEL_CODE
        elif any('blocked by security policy' in msg.casefold() for msg in messages):
            code = 'content_blocked'
        elif status in (400, 403) or any(_REQUEST_DENIED.match(msg) for msg in messages):
            # 明确的 HTTP 拒绝允许给出通用摘要。2xx 或 SSE 的裸码不足以认定原因。
            code = 'request_rejected'
        else:
            return None
    return {'type': 'invalid_request_error', 'code': code, 'message': REQUEST_MESSAGES[code]}


def channel_error(status: int, data: object) -> dict | None:
    error = request_error(status, data)
    return error if error and error['code'] == CHANNEL_CODE else None


def _rate_node(data: object) -> dict | None:
    """只展开一层旧网关的 error.message。不扫描请求回显、模型回答或任意字符串。"""
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (ValueError, RecursionError):
            return None
    if not isinstance(data, dict) or data.get('choices') or data.get('success') is True:
        return None
    source = data['error'] if isinstance(data.get('error'), dict) else data
    if source is not data and _codes(data) - {'', '0', '200', '400', '429', '14003'}:
        return None
    for more in (data.get('data'), data.get('extError'), source.get('data')):
        if isinstance(more, dict) and _codes(more) - {'', '0', '200', '14003'}:
            return None
    if any(node.get('reason') not in (None, '', 'model_busy') for node in (data, source)):
        return None
    keys = _codes(source)
    if keys == {'rate_limit_exceeded'} and source.get('reason') == 'model_busy':
        return source
    message = source.get('message')
    if (source is not data and keys <= {'429', 'rate_limit_exceeded', ''}
            and isinstance(message, str) and message.lstrip().startswith('{')):
        try:
            nested = json.loads(message)
        except (ValueError, RecursionError):
            return None
        if (not isinstance(nested, dict) or nested.get('choices') or nested.get('success') is True
                or nested.get('reason') not in (None, '', 'model_busy')):
            return None
        source = nested
        keys = _codes(source)
    return source if keys == {'14003'} else None


def provider_rate(data: object) -> str:
    """14003 也用于普通频控。仅同一错误节点明确说明模型繁忙时才按模型退避。"""
    source = _rate_node(data)
    if source is None:
        return ''
    busy = source.get('reason') == 'model_busy'  # 新网关的固定原因，含流中错误
    for field in ('msg', 'message', 'displayMsg', 'displayTips'):
        value = source.get(field)
        for detail in (value.values() if isinstance(value, dict) else (value,)):
            if not isinstance(detail, str):
                continue
            lower = detail[:2048].casefold()
            if any(marker in lower for marker in (
                    'request illegal', 'account banned', '账号访问受限', '帳號訪問受限',
                    'insufficient credit', '积分耗尽', '积分不足')):
                return ''
            if _MODEL_BUSY.match(detail.strip()):
                busy = True
    return 'model_busy' if busy else 'rate_limit'


def provider_rate_error(reason: str, wait: int | None) -> dict:
    """只向调用方返回固定原因和已验证的秒数，不回显原始诊断、账号或请求标识。"""
    message = '模型繁忙' if reason == 'model_busy' else '上游请求过于频繁'
    message += f'，请 {wait} 秒后再试。' if wait else '，请稍后再试。'
    error: dict = {'type': 'rate_limit_error', 'code': 'rate_limit_exceeded', 'message': '14003: ' + message}
    if reason == 'model_busy':
        error['reason'] = reason
    if wait:
        error['retry_after'] = wait
    return error


def rate_error(status: int, data: dict, headers) -> dict | None:
    """握手和流式终态共用。只读取明确的限流信封，不查看正常输出或诊断元数据。"""
    if (not (200 <= status < 300 or status in (400, 429))
            or data.get('choices') or data.get('success') is True):
        return None
    if rate := provider_rate(data):
        raw = json.dumps(data)
        if not auth_signal(status, raw):
            return provider_rate_error(rate, retry_seconds(headers, raw))
        return None
    source = data['error'] if isinstance(data.get('error'), dict) else data
    codes = _codes(source)
    code = next(iter(codes)) if len(codes) == 1 else ''
    if code not in ('429', '6004', '6020', 'rate_limit_exceeded', 'upstream_queue'):
        return None
    if status == 400 and code in ('6020', 'upstream_queue'):
        return None
    if source is not data and _codes(data) - {'', '0', '200', '400', '429', code}:
        return None
    if (any(node.get('reason') not in (None, '', 'cooling', 'model_cooling') for node in (data, source))
            or auth_signal(status, json.dumps(data))):
        return None
    # 旧网关把业务错误放在 error.message，独立分组则返回固定的 6004 摘要。
    inner = {}
    message = source.get('message')
    if source is not data and code in ('429', 'rate_limit_exceeded'):
        if message == '6004: model rate limit':
            code = '6004'
        elif isinstance(message, str) and message.lstrip().startswith('{'):
            try:
                nested = json.loads(message)
            except (ValueError, RecursionError):
                nested = None
            if isinstance(nested, dict) and not nested.get('choices') and not nested.get('success'):
                keys = _codes(nested)
                if len(keys) == 1 and keys <= {'429', '6004', '6020'}:
                    code, inner = next(iter(keys)), nested
    wait = retry_seconds(headers)
    if not wait:
        # 网关将可信 HTTP 等待写回流中错误，其优先级高于更早的业务策略。
        direct = _positive(source.get('retry_after'))
        if 0 < direct <= _DAY:
            wait = direct
    if not wait:
        wait = _structured_wait(data, source, inner)
        if not wait:
            wait = _node_reset_wait((data, source, inner, data.get('data'), source.get('data')), time.time())
        if not wait and code == '6004':
            text = (inner or source).get('msg') or (inner or source).get('message')
            if isinstance(text, str) and not text.lstrip().startswith(('{', '[', '"')):
                wait = clock_wait(text)
    if code == '6004':
        detail = '6004: 当前模型已达到请求频率限制'
    elif code in ('6020', 'upstream_queue'):
        detail = '6020: 上游请求排队中'
    elif source.get('reason') == 'model_cooling':
        detail = '当前模型正在冷却'
    else:
        detail = '429: 上游请求过于频繁'
    detail += f'，请 {wait} 秒后再试。' if wait else '，请稍后再试。'
    name = 'upstream_queue' if code == 'upstream_queue' else 'rate_limit_exceeded'
    error = {'type': 'rate_limit_error', 'code': name, 'message': detail}
    if source.get('reason') in ('cooling', 'model_cooling'):
        error['reason'] = source['reason']
    if wait:
        error['retry_after'] = wait
    return error


_RESET_CLOCK = re.compile(
    r'(?:将在|reset(?:s)?\s+at)\s*(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})'
    r'(?:\s*\(\s*(?:UTC|GMT)\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?\s*\)'
    r'|\s*(?:UTC|GMT)\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?'
    r'|\s*\(?\s*(?:UTC|GMT)\s*\)?'
    r'|\s*Z'
    r'|\s*([+-])(\d{1,2}):?(\d{2}))?', re.I)


def _positive(value: object) -> int:
    text = str(value).strip()
    return int(text) if re.fullmatch(r'[0-9]{1,15}', text) else 0


def _structured_wait(*nodes: object) -> int | None:
    waits = (_positive(obj.get('retry_after')) for node in nodes if isinstance(node, dict)
             for obj in (node, node.get('retry_policy')) if isinstance(obj, dict))
    return max((wait for wait in waits if 0 < wait <= _DAY), default=None)


_RESET_AT_KEYS = ('resetAt', 'reset_at', 'resetAtMs', 'reset_at_ms')


def _node_reset_wait(nodes: tuple[object, ...], now: float) -> int | None:
    """Only inspect known resetAt fields on trusted error envelope nodes."""
    for node in nodes:
        if not isinstance(node, dict):
            continue
        for key in _RESET_AT_KEYS:
            raw = node.get(key)
            if raw is None or isinstance(raw, bool):
                continue
            if isinstance(raw, str):
                token = raw.strip()
                if not re.fullmatch(r'[0-9]{1,16}', token):
                    continue
            elif isinstance(raw, (int, float)) and not isinstance(raw, bool):
                if raw != raw or raw in (float('inf'), float('-inf')):
                    continue
                try:
                    token = str(int(raw)) if float(raw).is_integer() else ''
                except (OverflowError, ValueError):
                    token = ''
                if not token:
                    continue
            else:
                continue
            if not token or len(token) > 16:
                continue
            value = int(token)
            if value <= 0:
                continue
            force_ms = key.lower().endswith('ms')
            millis = force_ms or len(token) >= 12 or value >= 1_000_000_000_000
            if millis:
                if value > 9_999_999_999_999:
                    continue
                seconds = value / 1000.0
            else:
                if value < 1_000_000_000:
                    continue
                seconds = float(value)
            wait = math.ceil(seconds - now)
            if 0 < wait <= _DAY:
                return wait
    return None


def _json_envelope_nodes(data: object) -> tuple[object, ...]:
    """Trusted envelope nodes for resetAt lookup (root, error, error.data, data, data.error)."""
    if not isinstance(data, dict):
        return ()
    nodes: list[object] = [data]
    error = data.get('error')
    if isinstance(error, dict):
        nodes.append(error)
        if isinstance(error.get('data'), dict):
            nodes.append(error['data'])
        # Older gateways serialize the actual business envelope in error.message.
        # It is a trusted error node, so decode one JSON layer for resetAt fields.
        message = error.get('message')
        if isinstance(message, str) and message.lstrip().startswith('{'):
            try:
                nested = json.loads(message)
            except (ValueError, RecursionError):
                nested = None
            if isinstance(nested, dict) and not nested.get('choices') and nested.get('success') is not True:
                nodes.append(nested)
                nested_data = nested.get('data')
                if isinstance(nested_data, dict):
                    nodes.append(nested_data)
    root_data = data.get('data')
    if isinstance(root_data, dict):
        nodes.append(root_data)
        if isinstance(root_data.get('error'), dict):
            nodes.append(root_data['error'])
    return tuple(nodes)


def _reset_at_epoch_wait(text: str | None, now: float) -> int | None:
    """Structured resetAt/reset_at epoch seconds/millis from error envelopes.

    Some upstream versions/localized responses omit the human clock sentence and
    only carry the structured reset field (seconds or milliseconds, JSON string
    or bare number). Only trusted JSON envelope nodes are inspected; arbitrary
    echoed text/HTML/metadata is never scanned.
    """
    raw = text or ''
    if '"' not in raw and 'reset' not in raw:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    return _node_reset_wait(_json_envelope_nodes(data), now)


def clock_wait(text: str | None, now: float | None = None) -> int | None:
    """6004 文案带 UTC±N 时按该时区换算；缺省按上游固定 UTC+8（文案为 UTC+8 墙钟）。"""
    now = time.time() if now is None else now
    match = _RESET_CLOCK.search(text or '')
    if not match:
        return _reset_at_epoch_wait(text, now)
    try:
        groups = match.groups()[6:]
        sign = groups[0] or groups[3] or groups[6]
        hours = groups[1] or groups[4] or groups[7]
        minutes = groups[2] or groups[5] or groups[8]
        tz = dt.timezone(dt.timedelta(hours=8))
        if sign and hours is not None:
            hour_n = int(hours)
            if int(minutes or 0) >= 60 or hour_n > 14 or (hour_n == 14 and int(minutes or 0) > 0):
                return None
            offset = dt.timedelta(hours=hour_n, minutes=int(minutes or 0))
            tz = dt.timezone(-offset if sign == '-' else offset)
        else:
            matched = match.group(0).rstrip().upper()
            if (matched.endswith('Z') or matched.endswith('UTC') or matched.endswith('UTC)')
                    or matched.endswith('GMT') or matched.endswith('GMT)')):
                tz = dt.timezone.utc
        when = dt.datetime(*(int(v) for v in match.groups()[:6]), tzinfo=tz)
        wait = math.ceil(when.timestamp() - now)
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
        if (source := _rate_node(data)) is not None:
            # #617 旧网关把整个业务错误序列化到 error.message。只取其等待字段，
            # 不从元数据或任意文本里的时钟猜测模型恢复时间。
            return _structured_wait(data, data.get('error'), source)
        error = data.get('error')
        sources = [data, data.get('retry_policy'), data.get('data'), error]
        if isinstance(error, dict):
            sources.append(error.get('retry_policy'))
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
    wait = clock_wait(text, now)
    if wait:
        return wait
    return _reset_at_epoch_wait(text, now)

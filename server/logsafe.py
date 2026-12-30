"""管理面日志的单行文本与凭证保护，供存储和查询共用。"""
from __future__ import annotations

import json
import re
from urllib.parse import unquote

from .services.upstreamerrors import GATEWAY_MESSAGES, POOL_MESSAGES, REQUEST_MESSAGES

_CONTROLS = re.compile(r'[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff\ufeff]')
_ASCII_ESCAPE = re.compile(r'\\(?:u00|x)([0-9a-fA-F]{2})')

# 旧记录可能已被截到半个 JSON，也可能是字符串嵌套的 JSON 或异常中的
# Python 字典。找到凭证标记即舍弃整段附文，避免猜错值边界留下半个密钥。
_CREDENTIAL = re.compile(
    r'(?:authorization|www[-_ ]?authenticate|proxy[-_ ]?authenticate|cookie'
    r'|api[-_ ]?key|(?:access|refresh|auth|id|session|security|api)[-_ ]?token'
    r'|password|passwd|secret|credentials?|session[-_ ]?(?:id|key)'
    r'|(?<![a-z0-9_])(?:token|pwd|signature))\s*[:=：]'
    r'|bearer\s+[a-z0-9._~+/-]|basic\s+(?:[a-z0-9+/]{4}){3,}(?:[a-z0-9+/]{2}==|[a-z0-9+/]{3}=)?(?=[,}\s]|$)'
    r'|wb[kt]_[\w-]+|(?<![a-z0-9])sk-[\w-]{6,}|(?<![\w-])eyj[\w-]+\.[\w-]+\.'
    r'|://[^\s/?#]*@|://[^\s/:?#\[]+:[^0-9\s/]'
)
_LOG_CODES = frozenset({
    *GATEWAY_MESSAGES, *REQUEST_MESSAGES,
    'invalid_api_key', 'invalid_token', 'invalid_grant', 'no_healthy_account',
    'upstream_unavailable', 'credit_reserve', 'model_not_found', 'rate_limit_exceeded',
    '6004', '11101', '11102', '11133', '11140', '11148', '12153', '14003', '14018',
})


def redacted_message(text: str) -> str:
    """只继承明确的协议错误码。不能从响应头、requestId 或任意原文猜测原因。"""
    try:
        doc = json.loads(text[:4096])
    except (ValueError, RecursionError):
        return '[redacted]'
    if isinstance(doc, dict):
        error = doc['error'] if isinstance(doc.get('error'), dict) else doc
        code = error.get('code')
        if not code and doc.get('error') in ('invalid_grant', 'invalid_token'):
            code = doc['error']
        if isinstance(code, (str, int)) and str(code) in _LOG_CODES:
            safe = {'code': code, 'message': '[redacted]'}
            reason = error.get('reason')
            if code == 'no_healthy_account' and isinstance(reason, str) and reason in POOL_MESSAGES:
                safe['reason'] = reason
            if str(code) in ('rate_limit_exceeded', '14003'):
                # 14003 也用于普通限流，不能从错误码或任意嵌套文本推断模型繁忙。
                if reason == 'model_busy':
                    safe['reason'] = reason
                wait = error.get('retry_after')
                if type(wait) is int and 0 < wait <= 86400:
                    safe['retry_after'] = wait
            return json.dumps({'error': safe})
    return '[redacted]'


def has_credentials(text: str | None) -> bool:
    """抓包报文可达数 MiB。分块检查，重叠部分覆盖跨界的凭证标记。"""
    if not text:
        return False
    for start in range(0, len(text), 8192):
        probe = text[start:start + 8192 + 512]
        # 检查副本上展开转义，普通日志和抓包仍保留原有 JSON 与大小写。
        if '%' in probe:
            probe = unquote(probe)
        if '\\' in probe:
            probe = _ASCII_ESCAPE.sub(lambda m: chr(int(m[1], 16)), probe)
            probe = probe.replace('\\t', '\t').replace('\\n', '\n').replace('\\', '')
        probe = probe.replace('"', ' ').replace("'", ' ').lower()
        # 头名中混入控制字符、或凭证和 scheme 间用 TAB 分隔都要认。
        clean = _CONTROLS.sub('', probe)
        if _CREDENTIAL.search(clean) or (clean != probe and _CREDENTIAL.search(probe)):
            return True
    return False


def redact_log_text(value: object, limit: int = 500) -> str:
    """计量日志与任务摘要使用短文本。限定检查窗口，保留少量截断点后的上下文。"""
    if value is None:
        return ''
    text = str(value)[:limit + 512]
    if has_credentials(text):
        return redacted_message(text)[:limit]
    return _CONTROLS.sub('', text)[:limit]


def redact_log_error(value: object) -> str | None:
    """请求日志保留 SQL NULL 与空串的区别。"""
    return None if value is None else redact_log_text(value)

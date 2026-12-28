"""Claude Code 嵌套网页搜索与 agenttool 的协议转换，不访问网络。"""
from __future__ import annotations

import html
import re
import uuid
from fnmatch import fnmatchcase
from posixpath import normpath
from urllib.parse import unquote, urlsplit

import idna

_PREFIX = 'Perform a web search for the query:'
_MAX_RESULTS = 8
_TOOL_TYPE = re.compile(r'web_search(?:_[0-9]{8})?')


class InvalidSearchResult(ValueError):
    """仅含固定文案，不将上游业务消息或内部地址回传给客户端。"""


def extract_web_search_query(body: dict) -> tuple[str, dict] | None:
    """仅识别最新 user 消息里的显式搜索指令。绝不搜索历史、系统提示或工具回执。"""
    tools, messages = body.get('tools'), body.get('messages')
    if not isinstance(tools, list) or not isinstance(messages, list) or not messages:
        return None
    choice = body.get('tool_choice', {'type': 'auto'})
    if not isinstance(choice, dict) or choice.get('type') not in ('auto', 'any', 'tool'):
        return None
    if choice['type'] == 'tool' and choice.get('name') != 'web_search':
        return None
    tool = next((t for t in tools if isinstance(t, dict) and isinstance(t.get('type'), str)
                 and _TOOL_TYPE.fullmatch(t['type'])
                 and t.get('name', 'web_search') == 'web_search' and 'input_schema' not in t), None)
    if tool is None:
        return None
    callers = tool.get('allowed_callers', ['direct'])
    if not isinstance(callers, list) or 'direct' not in callers:
        return None
    last = messages[-1]
    if not isinstance(last, dict) or last.get('role') != 'user':
        return None
    content = last.get('content')
    blocks = content if isinstance(content, list) else [{'type': 'text', 'text': content}]
    for block in blocks:
        if not isinstance(block, dict) or block.get('type') != 'text':
            continue
        text = block.get('text')
        if isinstance(text, str) and text.lstrip().startswith(_PREFIX):
            # Claude Code 会在查询后另起一段附加回复格式要求，不能一并发给搜索引擎。
            first_line = text.lstrip()[len(_PREFIX):].partition('\n')[0].partition('\r')[0]
            return first_line.strip(), tool
    return None


def _hostname(value: str) -> str:
    # 使用浏览器同类的 UTS #46 非过渡映射，避免把不同注册域（如 ß 和 ss）视为同一域。
    return idna.encode(value, uts46=True, std3_rules=True).decode('ascii').removesuffix('.')


def _domain(value: object) -> str:
    if not isinstance(value, str) or re.search(r'[\s\\?#@\[\]\x00-\x1f\x7f\ud800-\udfff]', value):
        raise ValueError('域名格式错误')
    host, sep, path = value.partition('/')
    if any(part in ('.', '..') for part in unquote(path).split('/')):
        raise ValueError('域名路径格式错误')
    return _hostname(host) + sep + path


def search_payload(query: str, tool: dict) -> dict:
    if not query or re.search(r'[\x00\ud800-\udfff]', query):
        raise ValueError('网页搜索词为空或包含无效字符')
    max_uses = tool.get('max_uses', 1)
    if type(max_uses) is not int or max_uses < 1:
        raise ValueError('max_uses 必须是正整数')
    if 'allowed_domains' in tool and 'blocked_domains' in tool:
        raise ValueError('不能同时指定 allowed_domains 与 blocked_domains')
    payload = {'query': query, 'type': 'text2text', 'max_results': _MAX_RESULTS}
    for name in ('allowed_domains', 'blocked_domains'):
        if name not in tool:
            continue
        domains = tool[name]
        if not isinstance(domains, list) or not domains:
            raise ValueError(f'{name} 必须是非空域名数组')
        try:
            payload[name] = [_domain(domain) for domain in domains]
        except ValueError:
            raise ValueError(f'{name} 必须提供不带协议的合法域名，可包含路径') from None
    return payload


def _matches(host: str, path: str, domain: str) -> bool:
    base, _, pattern = domain.partition('/')
    if host != base and not host.endswith('.' + base):
        return False
    return not pattern or fnmatchcase(path.lstrip('/'), unquote(pattern) + '*')


def _safe_url(url: object, payload: dict) -> bool:
    # 上游可能仅将 blocked_domains 作为 -site: 查询提示，返回前仍须逐条落实约束。
    if not isinstance(url, str) or len(url) > 4096 or re.search(r'[\s\\<>"\x00-\x1f\x7f\ud800-\udfff]', url):
        return False
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ('http', 'https') or parsed.username is not None or parsed.port == 0:
            return False
        host = _hostname(parsed.hostname or '')
    except ValueError:
        return False
    raw_path = unquote(parsed.path).replace('\\', '/')
    path = normpath(raw_path or '/')
    if raw_path.endswith('/') and not path.endswith('/'):
        path += '/'
    allowed, blocked = payload.get('allowed_domains'), payload.get('blocked_domains', ())
    return (not allowed or any(_matches(host, path, d) for d in allowed)) and not any(
        _matches(host, path, d) for d in blocked)


def _plain(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ''
    return ' '.join(value[:limit].split()).encode('utf-8', 'replace').decode()


def _escape(text: str) -> str:
    # 摘要来自不可信的网页，防止其插入 Markdown 图片、链接或 HTML。
    return re.sub(r'([\\\[\]*_~\x60])', r'\\\1', html.escape(text, quote=False))


def build_web_search_message(model: str, payload: dict, data: object) -> dict:
    """只摘录已有的标题、网址及摘要，不向模型转发网页，不伪造原生加密内容。"""
    if not isinstance(data, dict) or type(data.get('code')) is not int:
        raise InvalidSearchResult('上游搜索响应缺少业务码')
    if data['code'] != 0 or data.get('error'):
        raise InvalidSearchResult('上游网页搜索失败')
    # Go 的 nil slice 对应 JSON null，和缺少 results 字段的错误信封含义不同。
    rows = data.get('results', False)
    if rows is not None and not isinstance(rows, list):
        raise InvalidSearchResult('上游搜索结果无效')
    results, lines, seen = [], [], set()
    for row in rows or []:
        if not isinstance(row, dict) or not isinstance(row.get('url'), str):
            raise InvalidSearchResult('上游搜索结果缺少有效网址')
        if not _safe_url(row['url'], payload):
            continue
        url = row['url']
        if url in seen:
            continue
        seen.add(url)
        title = _plain(row.get('title'), 256)
        snippet = _plain(row.get('snippet'), 512)
        results.append({'type': 'web_search_result', 'url': url, 'title': title})
        lines.append(f'{len(results)}. {_escape(title)} <{url}>')
        if snippet:
            lines.append(_escape(snippet))
        if len(results) == _MAX_RESULTS:
            break
    tool_id = 'srvtoolu_' + uuid.uuid4().hex[:20]
    return {
        'id': 'msg_' + uuid.uuid4().hex[:20], 'type': 'message', 'role': 'assistant',
        'model': model, 'stop_reason': 'end_turn', 'stop_sequence': None,
        'content': [
            {'type': 'server_tool_use', 'id': tool_id, 'name': 'web_search',
             'input': {'query': payload['query']}},
            {'type': 'web_search_tool_result', 'tool_use_id': tool_id, 'content': results},
            {'type': 'text', 'text': '\n'.join(lines) or '未找到符合条件的网页。'},
        ],
        'usage': {'input_tokens': 0, 'output_tokens': 0, 'server_tool_use': {'web_search_requests': 1}},
    }

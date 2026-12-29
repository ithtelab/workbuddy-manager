"""SSE 的 UTF-8 解码只用于协议转换和日志扫描，网关透传仍使用原始字节。"""
from __future__ import annotations

import codecs
import json
import re


_DATA_LINE = re.compile(r'^[ \t]*data:[ \t]*\S', re.MULTILINE)


class SSEEvents:
    """逐行解码 data 对象。单行完整即交付，多行仅拼同一事件内未闭合的 JSON。"""

    def __init__(self, limit: int = 1 << 20):
        self.limit = limit
        self.parts: list[str] = []
        self.size = self.depth = 0
        self.overflow = self.done = False

    def clear(self):
        self.parts.clear()
        self.size = self.depth = 0

    def line(self, line: str) -> tuple[dict, str] | None:
        line = line.strip()
        if not line:
            self.clear()
            return None
        if self.done or self.overflow or not line.startswith('data:'):
            return None
        value = line[5:].strip()
        if value == '[DONE]':
            self.clear()
            self.done = True
            return None
        if not value or not self.parts and not value.startswith('{'):
            return None
        size = len(value) if value.isascii() else len(value.encode('utf-8'))
        if self.size + size > self.limit:
            self.clear()
            self.overflow = True
            return None
        if not self.parts:
            try:
                return json.loads(value), value
            except json.JSONDecodeError as exc:
                # 只有在末尾仍期待下一个 JSON 元素时，换行才可能组成合法文档。
                if exc.pos != len(value):
                    return None
            except (ValueError, RecursionError):
                return None
        # 多行按 SSE 的规则插入换行。字符串里的花括号不影响对象闭合；
        # 每行只扫描一次，避免对长工具参数反复拼接、解析整个前缀。
        quoted = escaped = False
        for ch in value:
            if escaped:
                escaped = False
            elif quoted and ch == '\\':
                escaped = True
            elif ch == '"':
                quoted = not quoted
            elif not quoted and ch in '{}':
                self.depth += 1 if ch == '{' else -1
        if quoted or self.depth < 0:
            self.clear()
            return None
        self.parts.append(value)
        self.size += size + 1
        if self.depth:
            return None
        raw = '\n'.join(self.parts)
        self.clear()
        try:
            return json.loads(raw), raw
        except (ValueError, RecursionError):
            return None


def has_data_activity(pending: str, piece: str) -> bool:
    """只用有负载的数据行续期。网络可以在字段名、冒号或正文中间断开。"""
    if pending:
        # pending 是上一块末尾尚未处理的一行。避免反复拼接长工具参数。
        head, _, piece = piece.partition('\n')
        prefix = pending.lstrip(' \t')
        if prefix.startswith('data:') and head.strip():
            return True
        if len(prefix) < 5 and _DATA_LINE.match(prefix + head):
            return True
    return _DATA_LINE.search(piece) is not None


def decoder():
    # 网络分块与字符边界无关，不能丢弃分块末尾的部分字符。
    return codecs.getincrementaldecoder('utf-8')(errors='replace')


async def translated_chunks(chunks):
    reader = decoder()
    terminated = True
    async for chunk in chunks:
        if chunk:
            terminated = chunk.endswith(b'\n')
        yield reader.decode(chunk)
    if not terminated:
        # 有些上游在完整的 JSON 事件后直接结束响应。
        yield reader.decode(b'', final=True) + '\n'

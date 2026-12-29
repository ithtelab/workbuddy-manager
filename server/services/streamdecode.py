"""SSE 的 UTF-8 解码只用于协议转换和日志扫描，网关透传仍使用原始字节。"""
from __future__ import annotations

import codecs
import re


_DATA_LINE = re.compile(r'^[ \t]*data:[ \t]*\S', re.MULTILINE)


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

"""SSE 的 UTF-8 解码只用于协议转换和日志扫描，网关透传仍使用原始字节。"""
from __future__ import annotations

import codecs


def decoder():
    # 网络分块与字符边界无关，不能丢弃分块末尾的部分字符。
    return codecs.getincrementaldecoder('utf-8')(errors='replace')


async def translated_chunks(resp):
    reader = decoder()
    terminated = True
    async for chunk in resp.aiter_bytes():
        if chunk:
            terminated = chunk.endswith(b'\n')
        yield reader.decode(chunk)
    if not terminated:
        # 有些上游在完整的 JSON 事件后直接结束响应。
        yield reader.decode(b'', final=True) + '\n'

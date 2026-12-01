"""静态产物的 MIME 兜底（PR #506）。

Windows 上 Python 的 `mimetypes` 会从注册表读取扩展名映射，某些环境把
`.js` / `.mjs` 映射成 `text/plain`；FastAPI 的 `StaticFiles` / `FileResponse`
据此生成 `Content-Type`，浏览器在严格 MIME 检查下会拒绝执行这些脚本
（打包版前端白屏）。`.css` 同理，映射错会让整页失去样式。

这里在进程启动时显式覆盖这三类。`mimetypes.add_type` 会先 `init()` 读取
注册表、再写入我们给的值，所以覆盖顺序是对的；调用点必须在任何静态资源
响应之前（`main.py` 模块导入时）。
"""
from __future__ import annotations

import mimetypes

_OVERRIDES = (
    ('text/javascript', '.js'),
    ('text/javascript', '.mjs'),
    ('text/css', '.css'),
)


def install() -> None:
    """覆盖脚本 / 模块脚本 / 样式表的平台映射。幂等。"""
    for mime, ext in _OVERRIDES:
        mimetypes.add_type(mime, ext)

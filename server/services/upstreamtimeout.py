"""上游首帧等待上限：面板可改、每请求现读（issue #505）。

长上下文请求的第一段内容可能要等 100 秒以上。这里有两层互相独立的 120 秒：

1. 上游（workbuddy2api）等腾讯返回响应头，受 `upstream.header_timeout_seconds`
   约束，默认 120 秒；
2. 本管理端等上游返回第一个字节，受 httpx read timeout（`WB_UPSTREAM_TIMEOUT`）
   约束，默认也是 120 秒。

两层计时起点不同，首帧在 118–122 秒附近时就会随机先撞到其中一层：同一密钥、
同一模型出现 200 与 502 交替。面板只暴露一个口径——上游配置里的
`header_timeout_seconds`；本模块在每次请求时现读它，并让管理端比上游多等
`READ_MARGIN_SECONDS`，这样超时时先收到上游自己的错误，而不是两边同时掐断。

上游只在启动时读 config.json，所以保存该字段后仍需重载上游；面板保存流程
（`/api/settings/upstream`）已经会自动触发一次优雅重载。
"""
from __future__ import annotations

import json
import os
import time

from .. import config

# 面板输入框是 30–600 秒；这里只做一个防呆上限，避免手改出来的超大值让
# 管理端长时间挂住。老配置里落在 30–600 之外、但仍是正常秒数的值照常采信。
DEFAULT_HEADER_TIMEOUT = 120
MAX_MANAGER_HEADER_TIMEOUT = 3600

# 管理端在读超时上多留的余量：让上游先报错，客户端拿到可读的 502 原因。
READ_MARGIN_SECONDS = 30

# 配置文件很小，但请求可能很密集：按 (路径, mtime, size) 缓存解析结果。
# 再加一个短 TTL：个别文件系统（FAT/网络盘）的 mtime 精度较粗，同尺寸改写
# 可能不改变缓存键；两秒后强制重读一次，保证面板改完不会一直用旧值。
_CACHE_TTL_SECONDS = 2.0
_cache_key: tuple[str, int, int] | None = None
_cache_value: int | None = None
_cache_at = 0.0


def reset_cache() -> None:
    """清空解析缓存（测试与配置路径切换时使用）。"""
    global _cache_key, _cache_value, _cache_at
    _cache_key = None
    _cache_value = None
    _cache_at = 0.0


def _explicit_header_timeout() -> int | None:
    """读上游配置里显式设置的 `upstream.header_timeout_seconds`。

    没有该键、文件不可读、值非法时返回 None —— 调用方回落环境变量。
    不强制 30–600 的面板区间：老配置里若写了更大的正常秒数，管理端应当按它等，
    而不是悄悄缩短；只挡住明显失真的值（非正整数或超过一小时）。
    """
    global _cache_key, _cache_value, _cache_at
    path = config.UPSTREAM_CONFIG
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (str(path), st.st_mtime_ns, st.st_size)
    if key == _cache_key and time.monotonic() - _cache_at < _CACHE_TTL_SECONDS:
        return _cache_value

    value: int | None = None
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
        section = raw.get('upstream') if isinstance(raw, dict) else None
        candidate = section.get('header_timeout_seconds') if isinstance(section, dict) else None
        if (isinstance(candidate, int) and not isinstance(candidate, bool)
                and 0 < candidate <= MAX_MANAGER_HEADER_TIMEOUT):
            value = candidate
    except (OSError, ValueError):
        # 配置读不到/坏了不是请求该失败的理由：回落到环境变量，让上游自己的
        # 超时与错误处理照旧工作。
        value = None
    _cache_key, _cache_value = key, value
    _cache_at = time.monotonic()
    return value


def header_timeout_seconds() -> int:
    """当前生效的上游首帧上限（秒）。"""
    explicit = _explicit_header_timeout()
    return explicit if explicit is not None else DEFAULT_HEADER_TIMEOUT


def read_timeout_seconds() -> float:
    """管理端等待上游响应的 read timeout（秒）。

    未显式配置 `header_timeout_seconds` 时保持 `WB_UPSTREAM_TIMEOUT` 原语义，
    避免升级后无谓地改变已有部署的失败节奏。
    """
    explicit = _explicit_header_timeout()
    if explicit is None:
        return float(config.UPSTREAM_TIMEOUT)
    return float(max(config.UPSTREAM_TIMEOUT, explicit + READ_MARGIN_SECONDS))

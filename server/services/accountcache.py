"""账号列表的短 TTL 缓存（issue #444）。

## 为什么需要

196 个账号时，打开仪表板一次要读近 200 个 auth 文件、问一次上游 `/status`，
再把运行时字段逐条合并回列表；仪表板还会另外问一次 `/api/upstream/status`，
账号页与仪表板之间来回切换时整套扫描又会重跑一遍。本地读文件实测约 20 ms，
真正贵的是上游 `/status` 这段网络往返，以及同一轮首屏里被重复触发的那一份。

## 缓存什么

**只缓存 `/api/accounts` 的最终响应**（已合并上游运行时字段的那一份）。
不缓存账号文件本身，也不缓存 `/status` 的原始响应——列表里的备注、签到状态、
禁用标记来自本端库与磁盘，任何一处变化都应当立刻可见。

失效路径：

1. 键里带**账号目录的 mtime**：增删账号、`.disabled` 改名都会改目录 mtime，
   自动换键——即使某条写路径忘了显式失效，也不会出现「加了账号页面不更新」；
2. 写操作（增删改、禁用、重登、任务、清冷却、重启…）显式 `invalidate()`；
3. 读到新网关状态时比对账号身份、会话和可用性，变化或读失败立即失效；
4. 兜底 TTL（4 秒）：漏掉的路径最多滞后一个 TTL。

## 为什么不缓存更久

冷却 / 积分 / 在途数这些运行时字段变化很快，长 TTL 会让界面说假话。4 秒只够
挡住同一轮首屏的重复请求与页面切换，**不改变任何数字口径**：命中的就是上一次
被丢弃的那份响应，字段与重新计算出来的完全一致。
"""
from __future__ import annotations

import asyncio
import hashlib
import time
from itertools import count
from threading import Lock
from typing import Any

# 4 秒：落在 issue #444 建议的 3–5 秒区间内。再短挡不住页面切换，再长会让
# 「刚改完立刻刷新」看起来没生效。
TTL_SECONDS = 4.0

# key = (group_id, base_url, auth_dir, key_digest, dir_mtime_ns) -> (写入时刻, 响应体, 状态摘要)
# 每个分组只保留最新一份：目录 mtime 一变 key 就变了，旧 key 由 put 时清理，
# 避免频繁增删账号时缓存无限增长。
_cache: dict[tuple[Any, ...], tuple[float, dict, tuple | None]] = {}

# 仅供账号列表和状态页共用正在读取的同一份 /status，不把读完的状态提供给下一轮。
# 出站请求、账号变更和权限检查仍自行查证，不使用这里的结果。
_pending: dict[tuple[Any, ...], tuple[int, asyncio.Task[dict]]] = {}
_lock = Lock()  # 只保护进程内的登记和比对，绝不在锁内读磁盘、发 HTTP 或 await。
_orders = count(1)
_billing_version = object()


class _Version:
    latest = 0


_versions: dict[object, _Version] = {}


class Read:
    """一轮读取。共享同一请求的读者使用同一序号，晚到的旧回应不能覆盖新状态。"""

    def __init__(self, group: dict, api_key: str):
        self.group_id = group.get('id')
        self._api_key = api_key
        self._base = group['base_url']
        self.source = (self.group_id, self._base, str(group.get('auth_dir') or ''),
                       hashlib.sha256(api_key.encode()).digest())
        self._pending_key = (*self.source, asyncio.get_running_loop())
        with _lock:
            self._version = _versions.setdefault(self.group_id, _Version())
            self._billing_version = _billing_version
            self._order = next(_orders)

    def pending(self) -> bool:
        with _lock:
            return self._pending_key in _pending

    async def live_status(self) -> dict:
        from . import wb2api

        key = self._pending_key
        with _lock:
            if self._version is not _versions.get(self.group_id):
                return {'connected': False, 'status_error': 'unavailable'}
            pair = _pending.get(key)
            if pair is not None and not pair[1].done():
                self._order, task = pair
            else:
                task = asyncio.create_task(wb2api.get_status(base_url=self._base, api_key=self._api_key))
                _pending[key] = self._order, task

                def cleanup(finished: asyncio.Task) -> None:
                    with _lock:
                        current = _pending.get(key)
                        if current and current[1] is finished:
                            _pending.pop(key)
                    if not finished.cancelled():
                        finished.exception()  # 所有读者都关闭页面时也要回收异常。

                task.add_done_callback(cleanup)
        # 其中一个 HTTP 客户端断开不能取消另一个仍在等待的读取。
        return await asyncio.shield(task)

    def _current(self) -> bool:
        return self._version is _versions.get(self.group_id) and self._order >= self._version.latest

    def accept(self, key: tuple, signature: tuple | None) -> bool:
        """只有当前读者能变更缓存。网关不可用时也要挡住更早发出的成功回应。"""
        with _lock:
            if not self._current():
                return False
            self._version.latest = self._order
            # 本地账单标记在等待网关后才读取。之后发生的变更不能被本轮列表写回。
            self._billing_version = _billing_version
            cached = _cache.get(key)
            if cached is not None and (signature is None or cached[2] != signature):
                _cache.pop(key)
            return True


def get(key: tuple[Any, ...]) -> dict | None:
    """命中未过期的缓存则返回响应体，否则 None。

    返回值是**只读**的：路由把它直接交给 FastAPI 序列化，任何调用方都不得
    修改它（否则后续命中会拿到被改过的数据）。
    """
    with _lock:
        item = _cache.get(key)
        if item is None:
            return None
        at, payload, _ = item
        if time.monotonic() - at > TTL_SECONDS:
            _cache.pop(key, None)
            return None
        return payload


def put(key: tuple[Any, ...], payload: dict, *, read: Read | None = None, signature: tuple | None = None) -> None:
    now = time.monotonic()
    group = key[0] if key else None
    with _lock:
        if read is not None and (not read._current() or read._billing_version is not _billing_version):
            return
        # 清掉过期的与同分组的旧键（同分组换了目录 mtime 时旧键已不可能再命中）。
        for old in list(_cache):
            if now - _cache[old][0] > TTL_SECONDS or (old and old[0] == group):
                _cache.pop(old, None)
        _cache[key] = (now, payload, signature)


def invalidate(group_id: object) -> None:
    """清掉某个分组的缓存。`group_id` 用分组 id（默认分组是 None），不是请求参数。"""
    with _lock:
        _versions.pop(group_id, None)
        for key in list(_cache):
            if key and key[0] == group_id:
                _cache.pop(key, None)
        for key in list(_pending):
            if key[0] == group_id:
                _pending.pop(key, None)


def invalidate_billing() -> None:
    """余额告警只影响合并后的列表，不能让其他分组正在读取的网关状态失效。"""
    global _billing_version
    with _lock:
        _cache.clear()
        _billing_version = object()


def clear() -> None:
    """清空全部缓存（分组增删改等跨分组动作后使用）。"""
    with _lock:
        _cache.clear()
        _pending.clear()
        _versions.clear()


def stats() -> dict:
    """缓存现状（测试与排查用）：条数与最早一条的年龄。"""
    now = time.monotonic()
    with _lock:
        ages = [now - at for at, _, _ in _cache.values()]
    return {'entries': len(ages), 'oldest_age': max(ages, default=0.0)}

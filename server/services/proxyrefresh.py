"""可选的每日线路检测。只更新出口信息，不修改线路或账号绑定。"""
from __future__ import annotations

import asyncio
import logging
import time

from .. import config, db
from . import proxyroutes

logger = logging.getLogger(__name__)
_ENABLED = 'proxy_probe_daily'
_ATTEMPTS = 'proxy_probe_daily_attempts'
_DAY = 24 * 60 * 60
_SPACING = 20
_TIMEOUT = 15.0
_task: asyncio.Task | None = None


def get_enabled() -> bool:
    # 旧配置或损坏的设置（包括字符串 "false"）一律不开启外部请求。
    return db.get_setting(_ENABLED, False) is True


def set_enabled(value: bool) -> bool:
    if type(value) is not bool:
        raise ValueError('每日检测开关必须是布尔值')
    db.set_setting(_ENABLED, value)
    return value


def _claim() -> str | None:
    """在出站前登记一次尝试，多个 worker 和重启后都遵守同一个时间间隔。"""
    if not get_enabled():
        return None
    enabled = {name for name, on in config.proxy_route_enabled().items()
               if on and proxyroutes.NAME_RE.fullmatch(name)}
    if not enabled:
        return None
    # 手动成功和失败的结果都算一次检查。网络请求前还会核对线路状态和在途检测。
    probes = proxyroutes.health()
    with db._lock, db.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        if not get_enabled():
            return None
        now = int(time.time())
        stored = db.get_setting(_ATTEMPTS, {})
        if not isinstance(stored, dict):
            stored = {}
        # 失败、重启或关闭再开启不重试。保留启用线路的先后顺序，历史被淘汰后也能轮到队尾。
        attempts = {name: at for name, at in stored.items()
                    if type(at) is int and 0 < at <= now + _DAY
                    and (name in enabled or now - at < _DAY)}
        if attempts and now - max(attempts.values()) < _SPACING:
            return None
        last_at, name = min((max(probes.get(key, {}).get('at', 0), attempts.get(key, 0)), key)
                            for key in enabled)
        if now - last_at < _DAY:
            return None
        attempts[name] = now
        db.set_setting(_ATTEMPTS, attempts)
        return name


async def run_once() -> bool:
    """每轮最多检测一条，所有数据库和文件操作都在工作线程。"""
    name = await asyncio.to_thread(_claim)
    if not name or not await asyncio.to_thread(get_enabled):
        return False
    try:
        await asyncio.wait_for(
            proxyroutes.probe_route(name, background=True, timeout=_TIMEOUT),
            timeout=_TIMEOUT + 4,  # 预留记录超时结果的时间，总时限仍小于出站间隔。
        )
    except proxyroutes.RouteError as exc:
        # 管理员刚删除、停用、编辑或手动检测了这条线路。
        if exc.status not in (404, 409):
            raise
    return True


async def _loop() -> None:
    while True:
        try:
            checked = await run_once()
        except Exception:
            # 网络异常可能带有完整代理地址。不输出异常文本或线路名。
            logger.warning('每日代理检测未完成，稍后继续检查其他线路')
            checked = False
        await asyncio.sleep(_SPACING if checked else 60)


def start_scheduler() -> None:
    global _task
    if _task is None or _task.done():
        _task = asyncio.get_running_loop().create_task(_loop())


async def stop_scheduler() -> None:
    global _task
    task, _task = _task, None
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

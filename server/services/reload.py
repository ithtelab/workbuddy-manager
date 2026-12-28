"""上游重载编排：把「改配置 / 增删账号后需要重启容器」收敛为自动、可观测的动作。

背景
----
新版上游会轮询 auths/ 和 config.json 的代理线路表（约 5 秒）。Docker 单文件
挂载看不到原子替换后的新配置，线路变更仍需重启。其余上游配置一般只在进程
启动时读取，保存后照常重启。

为什么可以直接自动重启
--------------------
- 实测 `docker restart` 到服务可用约 0.45 秒
- 上游实现了优雅停机：收到 SIGTERM 先 p.Flush() 落盘，再 srv.Shutdown(5s)
  等在途请求结束，因此不会掐断正在进行的对话
- 容器 restart 策略为 unless-stopped

多次连续改动会合并为一次重启，避免并发重启互相干扰。
"""
from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import time
from pathlib import Path, PurePosixPath

from .. import config, upstreamsvc
from . import updater, wb2api

logger = logging.getLogger('workbuddy.reload')

# 合并窗口：这段时间内的多次请求只触发一次重启
COALESCE_SECONDS = 0.8

_state: dict = {
    'running': False,
    'pending': False,
    'last_at': 0.0,
    'last_ok': None,
    'last_message': '',
    'restart_count': 0,
}
_pending = False
_worker: asyncio.Task | None = None
_lock = asyncio.Lock()


def state() -> dict:
    """当前重载状态，供前端展示。

    `pending=True` 但 worker 已经不在（线程池里误调用留下的脏状态、worker 异常
    退出等）时，在读侧自愈：这种「排队中但没人执行」会让前端永远转圈，
    等到下一次保存才复位（issue #419）。
    """
    global _pending
    if _state['pending'] and (_worker is None or _worker.done()):
        _pending = False
        _state['pending'] = False
    return dict(_state)


async def _worker_loop() -> None:
    global _pending
    async with _lock:
        _state['running'] = True
        try:
            while _pending:
                _pending = False
                _state['pending'] = False
                # 等一小段，把紧挨着的多次改动合并成一次重启
                await asyncio.sleep(COALESCE_SECONDS)
                if _pending:
                    # 等待期间又有新请求，重新开始计时
                    continue
                ok, message = await wb2api.restart_container()
                _state['restart_count'] += 1
                _state['last_at'] = time.time()
                _state['last_ok'] = ok
                _state['last_message'] = message
        finally:
            _state['running'] = False
            _state['pending'] = False


def request_restart(upstream: dict | None = None) -> bool:
    """请求一次上游重载（幂等：短时间内多次调用只重启一次）。

    upstream 非空 = 该**分组**（多分组 / 账号池）：登记了容器名就后台
    `docker restart` 它；没登记就**什么都不做**——账号文件的增删改会被上游的
    auths 热加载（约 5 秒）自动收录，为「立刻生效」去重启别的对象才是灾难。
    默认上游（upstream=None）保持既有行为：合并窗口 + 后台重启 + 状态上报。

    立即返回，不阻塞请求；实际重启在后台完成。
    返回 False 表示没有运行中的事件循环，无法调度后台任务。
    """
    if upstream is not None:
        # 同址独立目录由面板直接读取。即使误填了共享容器名，也不应重启默认组。
        if upstreamsvc.uses_local_group_pool(upstream):
            return False
        container = str(upstream.get('container') or '').strip()
        if not container:
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        loop.create_task(_restart_container_bg(container))
        return True
    global _pending, _worker
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # 没有运行中的事件循环：无法后台调度，交由调用方决定是否同步执行。
        # **不能先置 pending**：线程池里调用时会留下 pending=True 而没有任何
        # worker 的脏状态，前端会永远停在「正在应用配置…」（issue #419）。
        return False
    # 拿到 loop 之后再置位：此时 worker 一定能被创建，状态不会悬空。
    _pending = True
    _state['pending'] = True
    if _worker is None or _worker.done():
        _worker = loop.create_task(_worker_loop())
    return True


def _proxy_config_mount() -> str:
    """识别上游实际挂载。Compose 长短写法在 Docker 的 Mounts 中已统一。

    宿主机部署可以比对 Source。管理端也在容器中时，同一个文件可能有三个
    不同路径，所以还要认上游约定的目标路径。单文件挂载优先于外层目录挂载。
    """
    try:
        proc = subprocess.run(
            ['docker', 'inspect', '--type', 'container', '--format', '{{json .Mounts}}',
             '--', config.WB2API_CONTAINER],
            capture_output=True, check=True, timeout=4)
        mounts = json.loads(proc.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return 'unknown'
    if not isinstance(mounts, list):
        return 'unknown'
    cfg = config.UPSTREAM_CONFIG.absolute()
    directory = False
    for mount in mounts:
        if not isinstance(mount, dict):
            continue
        source = Path(str(mount.get('Source') or ''))
        target = PurePosixPath(str(mount.get('Destination') or ''))
        if source == cfg or target.as_posix() in ('/app/config.json', '/conf/config.json'):
            return 'file'
        if source == cfg.parent or target.as_posix() in ('/app', '/conf'):
            directory = True
    return 'directory' if directory else 'unknown'


async def proxy_routes_changed() -> dict:
    return await watched_config_changed()


async def watched_config_changed() -> dict:
    """上游监听的配置已落盘。只有单独挂载配置文件时才需要重新挂载（#594）。

    探测不占用事件循环；真正调度必须回到事件循环（#419）。探测失败不盲目
    重启，尤其不能把未挂 docker.sock 的目录挂载误报为重载失败。
    """
    mount = config.WB2API_CONFIG_MOUNT
    if config.WB2API_MODE != 'docker' or mount == 'directory':
        return {'reload_scheduled': False}
    if mount == 'file':
        if not await asyncio.to_thread(updater.can_control_docker):
            return {'reload_scheduled': False, 'reload_hint': 'manual'}
    else:
        mount = await asyncio.to_thread(_proxy_config_mount)
        if mount == 'unknown':
            return {'reload_scheduled': False, 'reload_hint': 'unknown'}
        if mount == 'directory':
            return {'reload_scheduled': False}
    if request_restart():
        return {'reload_scheduled': True}
    return {'reload_scheduled': False, 'reload_hint': 'manual'}


async def _restart_container_bg(container: str) -> None:
    """分组容器的后台重启，结果照常记进 reload 状态（设置页可见）。"""
    ok, message = await wb2api.restart_container(container)
    _state['restart_count'] += 1
    _state['last_at'] = time.time()
    _state['last_ok'] = ok
    _state['last_message'] = message


async def restart_now(upstream: dict | None = None) -> tuple[bool, str]:
    """立即重启并等待结果，供「重启上游」这类显式操作使用。

    upstream 非空 = 该**分组**：没登记容器名时明确报错——绝不能拿默认上游的
    容器名去顶（那会重启另一个实例，而用户以为重启的是这一组）。
    """
    if upstream is None:
        return await wb2api.restart_container()
    if upstreamsvc.uses_local_group_pool(upstream):
        return False, '该分组使用本地账号池，账号变更无需重启共享上游'
    container = str(upstream.get('container') or '').strip()
    if not container:
        return False, '该分组未配置容器名，无法从面板重启（账号改动由上游热加载自动收录）'
    return await wb2api.restart_container(container)


# ── 加账号后的收尾：优先热加载，超时才重启 ────────────────────────────
#
# 背景（用户反馈）：国际版用链接 / GitHub 快速登录，界面提示登录成功之后，
# 后台还要 20-30 秒才看到账号。链路是这样：
#
#   落盘成功 → 我们**直接重启上游** → 前端收到成功立刻刷新账号列表 → 那一刷
#   里 `get_status()` 去请求上游 /status，而上游正在重启、连不上 → 面板侧的上游
#   调用超时是 WB_UPSTREAM_TIMEOUT（默认 120 秒）→ 请求一直挂着，直到容器起来
#   才返回。用户看到的「20-30 秒」就是**等容器重启**，账号文件其实早就落盘了。
#
# 而上游自 2026-09-19 起会热加载 auths 目录（约 5 秒一轮），新版根本不需要重启。
# 所以这里改成：先给它一点时间，账号出现在 /status 里就结束；只有「上游是旧版本
# 不热加载」或「上游整个不可达」时才回退到重启（那两个情形下重启是唯一的出路）。
HOT_RELOAD_WAIT_SECONDS = 8.0    # 上游热加载周期约 5 秒，留一次往返的余量
HOT_RELOAD_POLL_SECONDS = 1.0
_pending_uids: set[str] = set()
_reload_worker: asyncio.Task | None = None


async def _reload_worker_loop(wait_seconds: float) -> None:
    deadline = time.monotonic() + wait_seconds
    saw_upstream = False
    while _pending_uids and time.monotonic() < deadline:
        st = await wb2api.get_status()
        if st.get('connected'):
            saw_upstream = True
            seen = {str(a.get('uid') or '') for a in (st.get('accounts') or [])}
            _pending_uids.difference_update(seen)
            if not _pending_uids:
                logger.info('新账号已由上游热加载收录，无需重启')
                return
        await asyncio.sleep(HOT_RELOAD_POLL_SECONDS)

    if not _pending_uids:
        return
    # 超时仍未收录：老上游不热加载；或者上游不可达（重启是唯一出路）。
    # 两种情况都回退到原来的重启，且**只重启一次**（哪怕同时加了多个账号）。
    logger.info('热加载未在 %.0fs 内生效（上游%s），回退重启',
                wait_seconds, '可达但未收录' if saw_upstream else '不可达')
    _pending_uids.clear()
    ok, message = await wb2api.restart_container()
    _state['restart_count'] += 1
    _state['last_at'] = time.time()
    _state['last_ok'] = ok
    _state['last_message'] = message


def request_reload_or_restart(uid: str, *, upstream: dict | None = None) -> bool:
    """新增账号后的收尾：先等热加载，超时才重启（见上面的说明）。

    与 `request_restart` 一样立即返回、后台执行；同时加多个账号只会重启一次
    （等待期间把后加入的 uid 一并纳入判断）。

    upstream 非空 = 该**分组**：用独立的一套等待（见文件末尾），等待它的
    /status 收录该 uid；等不到时只有登记了容器名才会重启。
    返回 False 表示没有运行中的事件循环，调用方自行决定。
    """
    if upstream is not None:
        if upstreamsvc.uses_local_group_pool(upstream):
            return False
        return _request_group_reload(uid, upstream)
    global _reload_worker
    uid = str(uid or '').strip()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    if uid:
        _pending_uids.add(uid)
    if _reload_worker is None or _reload_worker.done():
        _reload_worker = loop.create_task(_reload_worker_loop(HOT_RELOAD_WAIT_SECONDS))
    return True


# ── 分组（多账号池）专用的热加载等待 ──────────────────────────────────
#
# 与默认上游那套分开的理由：默认上游的等待状态是全局的（一个 uid 集合 +
# 一个 worker），多分组并发加号时两个分组的 uid 会混进同一个判断。分组这边
# 按 base_url 各自记账，互不干扰，也不改变默认路径的既有行为。
_group_pending: dict[str, set[str]] = {}
_group_workers: dict[str, asyncio.Task] = {}


def _request_group_reload(uid: str, upstream: dict) -> bool:
    base = str(upstream.get('base_url') or '').strip()
    if not base:
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    uid = str(uid or '').strip()
    if uid:
        _group_pending.setdefault(base, set()).add(uid)
    task = _group_workers.get(base)
    if task is None or task.done():
        _group_workers[base] = loop.create_task(_group_reload_worker(upstream))
    return True


async def _group_reload_worker(upstream: dict) -> None:
    base = str(upstream.get('base_url') or '').strip()
    pending = _group_pending.get(base) or set()
    if not pending:
        return
    saw_upstream = False
    deadline = time.monotonic() + HOT_RELOAD_WAIT_SECONDS
    while pending and time.monotonic() < deadline:
        st = await wb2api.get_status(base_url=base,
                                     api_key=upstreamsvc.forward_api_key(upstream))
        if st.get('connected'):
            saw_upstream = True
            seen = {str(a.get('uid') or '') for a in (st.get('accounts') or [])}
            pending.difference_update(seen)
            if not pending:
                _group_pending.pop(base, None)
                logger.info('分组「%s」已热加载收录新账号', upstream.get('name'))
                return
        await asyncio.sleep(HOT_RELOAD_POLL_SECONDS)
    _group_pending.pop(base, None)
    container = str(upstream.get('container') or '').strip()
    if not container:
        logger.info('分组「%s」热加载未在 %.0fs 内收录（上游%s），未登记容器名，'
                    '跳过重启', upstream.get('name'), HOT_RELOAD_WAIT_SECONDS,
                    '可达' if saw_upstream else '不可达')
        return
    await _restart_container_bg(container)


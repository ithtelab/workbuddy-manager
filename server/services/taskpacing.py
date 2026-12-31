"""Account pacing shared by manager scheduled actions and task subprocesses."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
import json
import logging
import random

from .. import config

logger = logging.getLogger(__name__)
_scheduled = ContextVar('scheduled_account_batch', default=False)
_batch_pacers = ContextVar('scheduled_account_pacers', default=None)
_bounds = ContextVar('scheduled_account_bounds', default=None)


@contextmanager
def scheduled_execution():
    bounds_token = _bounds.set(delay_bounds())
    token = _scheduled.set(True)
    pacers_token = _batch_pacers.set({})
    try:
        yield
    finally:
        _batch_pacers.reset(pacers_token)
        _scheduled.reset(token)
        _bounds.reset(bounds_token)


@contextmanager
def account_traffic():
    """标记当前上下文发起的请求属于「账号类流量」（登录/签到/积分/刷新/任务）。

    路由层（services.egress）据此在账号类配置为 direct 时绕过代理、在 proxy 时
    强制走代理；未显式设置时默认就是 account，因此本上下文主要是语义显式化，
    并供任务子进程/批量调度传入。
    """
    from . import egress
    token = egress._CURRENT_CLASS.set('account')       # noqa: SLF001
    try:
        yield
    finally:
        egress._CURRENT_CLASS.reset(token)             # noqa: SLF001


@contextmanager
def inference_traffic():
    """标记当前上下文属于「API 推理流量」（可选，服务端调用点已显式传类别）。"""
    from . import egress
    token = egress._CURRENT_CLASS.set('inference')     # noqa: SLF001
    try:
        yield
    finally:
        egress._CURRENT_CLASS.reset(token)             # noqa: SLF001


def is_scheduled() -> bool:
    return _scheduled.get()


def delay_bounds() -> tuple[int, int]:
    """Use the same account interval as the upstream, without changing the zero/zero default."""
    if _bounds.get() is not None:
        return _bounds.get()
    try:
        schedule = json.loads(config.UPSTREAM_CONFIG.read_text(encoding='utf-8')).get('schedule', {})
        lo = schedule.get('account_delay_min_seconds', 0)
        hi = schedule.get('account_delay_max_seconds', 0)
        if type(lo) is int and type(hi) is int and 0 <= lo <= hi <= 600:
            return lo, hi
    except (OSError, ValueError, AttributeError):
        pass
    return 0, 0


class AccountPacer:
    def __init__(self, task: str, bounds: tuple[int, int] | None = None):
        self.task = task
        self.bounds = bounds if bounds is not None else (delay_bounds() if is_scheduled() else (0, 0))
        self.enabled = self.bounds[1] > 0
        self.started = False

    async def wait(self, *, interrupt: asyncio.Event | None = None):
        if not self.enabled:
            return
        if self.started:
            delay = random.randint(*self.bounds)
            logger.info('%s pacing: next account in %ss', self.task, delay)
            if delay:
                if interrupt is None:
                    await asyncio.sleep(delay)
                else:
                    # 排队等候期间管理员关闭了计划，立刻结束等待，调用方重新核对开关。
                    try:
                        await asyncio.wait_for(interrupt.wait(), timeout=delay)
                    except TimeoutError:
                        pass
        self.started = True


def account_bounds(min_bounds: tuple[int, int] = (0, 0)) -> tuple[int, int]:
    """预排和直接批量使用相同的签到保护下限。"""
    bounds = delay_bounds() if is_scheduled() else (0, 0)
    lo, hi = min_bounds
    return max(bounds[0], lo), max(bounds[1], hi)


async def run_accounts(task: str, accounts: list, action, needs_request=None, *,
                       min_bounds: tuple[int, int] = (0, 0)) -> list:
    """按账号执行动作；min_bounds 是某些敏感任务（如签到）的最低安全间隔。

    - 普通任务：保留原语义，手动请求并发、定时请求按上游 schedule 配置错峰；
    - 传入 min_bounds 的任务：即使手动触发或 schedule 没配间隔，也至少按该
      下限随机错峰并串行执行；定时配置更大时以配置为准。
    """
    scheduled = is_scheduled()
    bounds = account_bounds(min_bounds)
    if bounds[1] <= 0:
        return list(await asyncio.gather(*(action(a) for a in accounts)))
    # One task can span several account groups; keep the gap at group boundaries.
    pacers = _batch_pacers.get() if scheduled else None
    if pacers is not None:
        if task not in pacers:
            pacers[task] = AccountPacer(task, bounds)
        pacer = pacers[task]
    else:
        # 手动批量没有外层 scheduled_execution 上下文：每次调用单独建 pacer，
        # 绝不把上一个手动批次的状态串到下一批。
        pacer = AccountPacer(task, bounds)
    results = []
    for account in accounts:
        if needs_request is None or needs_request(account):
            await pacer.wait()
        results.append(await action(account))
    return results


def script_args() -> list[str]:
    if not is_scheduled():
        return []
    lo, hi = delay_bounds()
    if hi == 0:
        return []
    return ['--account-delay-min', str(lo), '--account-delay-max', str(hi)]

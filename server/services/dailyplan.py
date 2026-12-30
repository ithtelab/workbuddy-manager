"""每日任务计划：到点自动跑「签到 / 领奖 / 做任务」这三个管理端动作。

## 与上游调度器的关系（重要，别混）

上游 workbuddy2api 自带一套调度器（`config.json` 的 `schedule`：checkin /
travel / activity / school / cat / keepalive），**每天已经在自动签到**。
本模块是**管理端自己**的调度器，跑的是管理端的「一键」动作（复用
`accounts.checkin_all` 与 `taskrun`），两者互相独立：

  · 签到会**重叠**（上游 9/21 点一次 + 这里一次）——幂等，不会出错，但没必要；
    界面上必须说清「上游本来就签到」，别让用户以为点了这里才签。
  · 领奖 / 做任务是管理端 `task_runner.py` 的能力，上游没有，所以它们**只能**
    靠这里定时。

## 四个任务的安全等级（决定了默认值与界面措辞）

| 任务 | 安全性 | 说明 |
|---|---|---|
| `checkin` 签到 | 安全 | 幂等（腾讯对重复签到回 10001） |
| `compensation` 领取补偿 | 安全 | 有则领、无则空请求（幂等）；**日常自动由上游负责**，这里是手动兜底 |
| `claim` 领奖 | 安全 | 只认领**已完成**任务的奖励，不伪造任何行为 |
| `full` 做任务 | **有风险** | 会伪造活跃上报（造画布 / 连续对话 / 批量用专家）——上游脚本自己都标「慎用」 |

因此 `full` **默认关闭**，且在界面上带明确警告；四个任务默认都不开，由用户显式启用
（`compensation` 虽然最安全，但上游每天都在领同一笔，默认开只是每天多一次空请求）。

`taskrun._claim_loop`（上游注释里说明「有意不做前端入口」的那套）只管 claim，
且默认关闭、无界面；本模块是**唯一**做了界面的管理端调度器。两者若同时开，
claim 会被触发两次（幂等，无害）——实际不会发生，因为前者默认关。
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from .. import config, db, upstreamsvc
from . import dailyqueue, taskrun, taskpacing

logger = logging.getLogger(__name__)

_KEY = 'daily_tasks_plan'
# 同步路由的保存可能与后台派发交错。计划、原执行档和未派发账号共用一行，
# 每次读改写均在同一把锁内完成，检查文件与等待网络都不持有这把锁。
_lock = threading.Lock()
_manual: set[str] = set()
# 顺序即界面顺序
_TASKS = ('checkin', 'compensation', 'claim', 'full')
_DEFAULTS: dict[str, dict] = {
    'checkin': {'enabled': False, 'hour': 9, 'last_run': ''},
    # compensation **默认关闭**，与「上游会不会领」这件事绑定，别只看面板：
    #   · 上游调度器的活跃上报（默认就开着）每天已经会给每个国内版账号领一次补偿
    #     （runActivity → claimGrowthRewards → ClaimCompensation），所以**不差这一条**；
    #   · 面板这一条的价值是「**马上领**」——补偿公告都带截止日期，等到下一个整点
    #     或下游版本没开活跃上报时，用户点一下就有结果，不用等；
    #   · 换句话说：日常自动由上游负责，这里提供的是手动兜底与「领没领到」的回执。
    #     默认开会让每个账号每天多一次注定「无可领」的写请求，没必要。
    'compensation': {'enabled': False, 'hour': 10, 'last_run': ''},
    'claim': {'enabled': False, 'hour': 10, 'last_run': ''},
    'full': {'enabled': False, 'hour': 10, 'last_run': ''},
}
# 巡检间隔（秒）：与触发粒度（整点）配合，最多晚 1 分钟发现
_TICK_SECONDS = 60
_loop_task: asyncio.Task | None = None

# 公开别名：路由层要用它校验「立即执行」的 task 参数与本文件保持一致。
# 让路由自己再写一份清单，加任务时必然漏掉一处，而漏掉的症状是「计划里能开、
# 手动执行报 400」——两边都不报错的静默不一致。
TASKS = _TASKS


def _normalise(raw: object) -> dict:
    """把库里的值收敛成合法计划：字段缺失 / 被手改成非法值时逐项兜底。"""
    plan = {t: dict(v) for t, v in _DEFAULTS.items()}
    if isinstance(raw, dict):
        for t in _TASKS:
            v = raw.get(t)
            if not isinstance(v, dict):
                continue
            h = v.get('hour')
            if isinstance(h, int) and not isinstance(h, bool) and 0 <= h <= 23:
                plan[t]['hour'] = h
                # 缺失或非法的执行时间只能用默认值展示，不能在未获确认的时刻执行。
                plan[t]['enabled'] = v.get('enabled') is True
            if isinstance(v.get('last_run'), str):
                plan[t]['last_run'] = v['last_run']
    return plan


def get_plan() -> dict:
    return _normalise(db.get_setting(_KEY))


def _state() -> tuple[dict, dict]:
    raw = db.get_setting(_KEY)
    queues = raw.get('_queues') if isinstance(raw, dict) else None
    if not isinstance(queues, dict):
        queues = {}
    return _normalise(raw), {task: batch for task, batch in queues.items()
                             if task in _TASKS and isinstance(batch, dict)}


def _save(plan: dict, queues: dict) -> None:
    db.set_setting(_KEY, {**plan, '_queues': queues} if queues else plan)


def _update(changes: dict) -> dict:
    with _lock:
        plan, queues = _state()
        for task, fields in changes.items():
            plan[task].update(fields)
            if not plan[task]['enabled'] and task in queues:
                queues[task].pop('items', None)
        _save(plan, queues)
        return plan


def set_plan(body: object) -> dict:
    """保存计划；校验失败抛 ValueError / TypeError（路由转 400）。

    `last_run` 保持不变：改时刻不该把「今天已经跑过」这件事抹掉，否则改完设置
    会在当天的目标小时里**又跑一次**。
    """
    if not isinstance(body, dict):
        raise TypeError('body 必须是对象')
    changes = {}
    for t in _TASKS:
        v = body.get(t)
        if not isinstance(v, dict):
            raise TypeError(f'{t} 必须是对象')
        enabled, hour = v.get('enabled'), v.get('hour')
        if not isinstance(enabled, bool):
            raise TypeError(f'{t}.enabled 必须是布尔值')
        if isinstance(hour, bool) or not isinstance(hour, int) or not 0 <= hour <= 23:
            raise ValueError(f'{t}.hour 必须是 0-23 的整点')
        changes[t] = {'enabled': enabled, 'hour': hour}
    return _update(changes)


# 与上游调度器**重叠**的任务：签到（上游 checkin）与领取补偿（上游 activity
# 内部会领）。领奖 / 做任务上游没有，属于面板独占，不参与「只保留一套」。
OVERLAP_TASKS = ('checkin', 'compensation')


def set_overlap_enabled(enabled: bool) -> dict:
    """统一开关重叠任务（issue #375：上游与面板两套调度二选一）。

    只动 checkin / compensation，保留时刻与 last_run；claim / full 不受影响。
    非布尔值直接拒绝，避免把 'false' 写进库后 is_due 按真值判断。
    """
    if not isinstance(enabled, bool):
        raise TypeError('enabled 必须是布尔值')
    return _update({task: {'enabled': enabled} for task in OVERLAP_TASKS})


def _stamp(now: int) -> str:
    """「哪一天的哪个整点」——同一天同一小时只跑一次的去重键。"""
    lt = time.localtime(now)
    return f'{lt.tm_year:04d}-{lt.tm_mon:02d}-{lt.tm_mday:02d}-{lt.tm_hour:02d}'


def is_due(task: str, plan: dict | None = None, now: int | None = None) -> bool:
    """该任务现在是否到点该跑。

    两条同时成立：①已启用；②当前整点 == 配置的整点，且这一小时还没跑过。
    按整点对齐而非精确到秒——巡检本就是一分钟一跳，秒级对齐永远命中不了。
    """
    plan = get_plan() if plan is None else _normalise(plan)
    if task not in plan:
        raise ValueError(f'未知任务：{task}')
    cfg = plan[task]
    if not cfg['enabled']:
        return False
    now = int(time.time()) if now is None else now
    if time.localtime(now).tm_hour != cfg['hour']:
        return False
    return cfg['last_run'] != _stamp(now)


def mark_ran(task: str, now: int | None = None) -> dict:
    """记下该任务这一小时已经跑过（无论成功失败，避免同一小时反复重试）。"""
    return _update({task: {'last_run': _stamp(int(time.time()) if now is None else now)}})


def _task_groups() -> list[dict]:
    """所有配置了本地账号目录的分组（默认分组在前，按目录去重）。

    没有账号目录的分组只做密钥转发，面板无法在其中执行签到/领奖这类写操作，
    直接排除；否则每条任务都会为它报一次「没有可执行账号」的噪声。
    """
    out: list[dict] = []
    seen: set[Path] = set()
    for g in upstreamsvc.list_upstreams():
        if g.get('enabled', True) is not True:
            continue
        raw = str(g.get('auth_dir') or '').strip()
        if not raw:
            continue
        try:
            key = Path(raw).resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if key in seen:
            continue
        seen.add(key)
        out.append(g)
    return out


def _task_current(task: str, group: dict, schedule: dict | None) -> bool:
    """排队、准备脚本时可能关闭计划、停用分组、删除或更换账号目录。"""
    if schedule is not None and (schedule.get('enabled') is not True or not get_plan()[task]['enabled']):
        return False
    if group.get('enabled', True) is not True:
        return False
    if group.get('id') is None:
        return True
    current = upstreamsvc.get_upstream(group['id'])
    return bool(current and current.get('enabled') is True and
                current.get('auth_dir') == group.get('auth_dir') and
                current.get('base_url') == group.get('base_url'))


async def run_task(task: str) -> tuple[bool, str]:
    """执行一次任务，返回 `(是否触发成功, 说明)`。

    `taskrun` 一次只允许一个任务在跑：claim / full 若撞上正在执行的任务会返回
    False（如实转达，不假装成功）。
    """
    if task not in _TASKS:
        raise ValueError(f'未知任务：{task}')
    schedule = get_plan()[task] if taskpacing.is_scheduled() else None
    groups = _task_groups()
    if not groups:
        return False, '没有配置本地账号目录的分组，无可执行对象'
    if task == 'checkin':
        # 延迟导入：routers.accounts 顶层 import 了 taskrun，这里再顶层
        # import accounts 会成环。同理这里的 `user` 只是路由的函数签名要求，
        # 函数体不用它（依赖注入由框架负责，后台任务直接给个管理员身份）。
        from ..routers import accounts as accounts_router  # noqa: PLC0415
        total = ok_n = already = failed = unconfirmed = 0
        per_group: list[str] = []
        for g in groups:
            if not _task_current(task, g, schedule):
                failed += 1
                per_group.append(f"{g['name']} 已跳过，计划或分组已变更")
                continue
            out = await accounts_router.checkin_all(upstream_id=g.get('id'),
                                                    user={'role': 'admin'})
            t, s = out.get('total', 0), out.get('succeeded', 0)
            total += t
            ok_n += s
            already += out.get('already', 0)
            unconfirmed += out.get('unconfirmed', 0)
            failed += max(0, t - s)
            if len(groups) > 1:
                per_group.append(f"{g['name']} {s}/{t}")
        message = f'签到 {ok_n}/{total} 成功' + (f'（{already} 个今日已签）' if already else '')
        if per_group:
            message += '（' + '；'.join(per_group) + '）'
        if unconfirmed:
            message += f'（{unconfirmed} 个未确认，未提交签到）'
        return not (failed or unconfirmed), message
    if task == 'compensation':
        from ..routers import accounts as accounts_router  # noqa: PLC0415
        claimed = credit = already = nothing = failed = 0
        per_group: list[str] = []
        for g in groups:
            if not _task_current(task, g, schedule):
                failed += 1
                per_group.append(f"{g['name']} 已跳过，计划或分组已变更")
                continue
            out = await accounts_router.claim_compensation_all(upstream_id=g.get('id'),
                                                               user={'role': 'admin'})
            claimed += out.get('claimed', 0)
            credit += out.get('credit', 0)
            already += out.get('already', 0)
            nothing += out.get('nothing', 0)
            failed += out.get('failed', 0)
            if len(groups) > 1:
                per_group.append(f"{g['name']} 领到 {out.get('claimed', 0)} 个")
        parts = []
        if claimed:
            parts.append(f'{claimed} 个领到 +{credit} 积分')
        if already:
            parts.append(f'{already} 个已领过')
        if nothing:
            parts.append(f'{nothing} 个无可领')
        if failed:
            parts.append(f'{failed} 个失败')
        message = '；'.join(parts) or '没有可执行的账号'
        if per_group:
            message += '（' + '；'.join(per_group) + '）'
        # 全都「无可领」是正常态（补偿是一次性的），不算失败
        return failed == 0, message
    # claim / full：脚本一次只能跑一个账号目录，按分组串行执行并等待结束
    # （issue #274：自动任务要覆盖所有分组，而不只是默认分组）。
    mode = 'claim' if task == 'claim' else 'full'
    results: list[str] = []
    ok_all = True
    group_pacer = taskpacing.AccountPacer(mode)
    for g in groups:
        # Scripts pace accounts within a group; keep a gap between groups too.
        await group_pacer.wait()
        if not _task_current(task, g, schedule):
            ok_all = False
            results.append(f"{g['name']}：已跳过，计划或分组已变更")
            continue
        ok, msg = await taskrun.start_async(
            mode, 'ALL', auth_dir=g.get('auth_dir'), group_name=str(g.get('name') or ''),
            current=lambda group=g: _task_current(task, group, schedule),
        )
        if ok:
            try:
                ok, msg = await taskrun.wait_result()
            except taskrun.TaskStopped:
                results.append(f"{g['name']}：任务已停止")
                return False, '；'.join(results)
        ok_all = ok_all and ok
        results.append(f"{g['name']}：{msg}")
    return ok_all, '；'.join(results) or '没有可执行的账号'


def _scheduled_today(queues: dict, task: str, now: int) -> bool:
    # 「立即执行」只占用当前小时。自动计划即使修改时间或全部执行完，当天也不重排。
    stamp = queues.get(task, {}).get('stamp')
    return isinstance(stamp, str) and stamp[:10] == _stamp(now)[:10]


def queued(task: str) -> bool:
    plan, queues = _state()
    return (plan[task]['enabled'] and _scheduled_today(queues, task, int(time.time()))
            and 'items' in queues[task])


@contextmanager
def manual_slot(task: str):
    """手动先启动也需要互斥。等待期间仅占用同一种任务，不持有配置锁。"""
    with _lock:
        reserved = task not in _manual and not queued(task)
        if reserved:
            _manual.add(task)
    try:
        yield reserved
    finally:
        if reserved:
            with _lock:
                _manual.discard(task)


def note_refresh(filename: str, directory: Path, before: dict, after: dict) -> None:
    """仅衔接面板已核对并成功写回的续期；保持原分组、目录、文件及排期。"""
    old = dailyqueue.session(filename, directory, before)
    new = dailyqueue.session(filename, directory, after)
    with _lock:
        plan, queues = _state()
        changed = False
        for batch in queues.values():
            for item in batch.get('items', ()):
                scope, _, session = item['target'].partition(':')
                if session == old:
                    item['target'] = scope + ':' + new
                    changed = True
        if changed:
            _save(plan, queues)


def _enqueue(task: str, items: list[dict], now: int) -> bool:
    with _lock:
        plan, queues = _state()
        if task in _manual or not is_due(task, plan, now) or _scheduled_today(queues, task, now):
            return False
        # 原执行档与名单一次落盘。即使在第一号发出后重启，也不会从头排一遍。
        stamp = _stamp(now)
        plan[task]['last_run'] = stamp
        queues[task] = {'stamp': stamp, 'items': items}
        _save(plan, queues)
        return True


def _space_remaining(items: list[dict], now: int) -> None:
    # 停机期间多号到期或目录恢复挂载时，也必须在相邻的实际请求之间留出间隔。
    for item in items:
        item['at'] = max(item['at'], now + item['gap'])


def _next(now: int, unavailable: set[str]) -> tuple[int, str, str, dict]:
    """取最早的到期项，发请求前先从库中移除。中断后不重放可能已送达的写请求。"""
    with _lock:
        plan, queues = _state()
        chosen, index = '', 0
        delay = _TICK_SECONDS
        dirty = False
        for task in _TASKS:
            if task not in queues:
                continue
            batch = queues[task]
            if not _scheduled_today(queues, task, now):
                queues.pop(task)
                dirty = True
                continue
            if 'items' not in batch:
                continue
            items = batch['items']
            if (not plan[task]['enabled'] or not isinstance(items, list) or not items
                    or any(not isinstance(i, dict) or not isinstance(i.get('target'), str)
                           or type(i.get('at')) is not int
                           or type(i.get('gap')) is not int or not 0 <= i['gap'] <= 600 for i in items)):
                batch.pop('items')
                dirty = True
                continue
            if task in ('claim', 'full') and taskrun.is_running():
                delay = min(delay, 5)
                continue
            for pos, item in enumerate(items):
                if item['target'].partition(':')[0] in unavailable:
                    continue
                wait = item['at'] - now
                if wait < delay:
                    delay, chosen, index = wait, task, pos
                break
        if delay > 0:
            if dirty:
                _save(plan, queues)
            return delay, '', '', {}
        batch = queues[chosen]
        items = batch['items']
        item = items.pop(index)
        if index and not items[0]['gap']:
            items[0]['gap'] = item['gap']
        _space_remaining(items, now)
        _save(plan, queues)
        return 0, chosen, batch['stamp'], item


def _finish(task: str, stamp: str, stopped: bool, busy: dict | None) -> None:
    with _lock:
        plan, queues = _state()
        batch = queues.get(task)
        if not batch or batch.get('stamp') != stamp or 'items' not in batch:
            return
        if busy is not None:
            # 仅脚本确认尚未启动时允许恢复；超时、失败或未知结果都不重试。
            batch['items'].insert(0, {**busy, 'at': int(time.time()) + 5})
        elif stopped or not batch['items']:
            batch.pop('items')
        else:
            # 慢请求结束后仍保留原抽到的账号间隔。
            now = int(time.time())
            if all(i['at'] >= now + i['gap'] for i in batch['items']):
                return
            _space_remaining(batch['items'], now)
        _save(plan, queues)


async def _tick(cache: dict[str, dailyqueue.Targets]) -> int:
    now = int(time.time())
    plan, queues = _state()
    due = [task for task in _TASKS if is_due(task, plan, now) and not _scheduled_today(queues, task, now)]
    groups, missing = [], set()
    if due or any(b.get('items') for b in queues.values()):
        groups, missing = dailyqueue.readable(_task_groups())
    for task in list(cache):
        if not queues.get(task, {}).get('items'):
            cache.pop(task, None)
    for task in due:
        try:
            with taskpacing.scheduled_execution():
                bounds = taskpacing.account_bounds(config.checkin_delay_bounds() if task == 'checkin' else (0, 0))
                if bounds[1] > 0:
                    if missing and not groups:
                        continue
                    rows = dailyqueue.targets(task, groups)
                    if _enqueue(task, dailyqueue.arrange(rows, bounds, now), now):
                        cache[task] = rows
                        logger.info('每日任务 %s 已排期 %d 个账号', task, len(rows))
                elif _enqueue(task, [], now):
                    # 没有错峰时保留原批量和脚本执行方式。
                    ok, msg = await run_task(task)
                    logger.info('每日任务 %s：ok=%s %s', task, ok, msg)
        except Exception as exc:  # noqa: BLE001
            logger.warning('每日任务 %s 执行异常：%s', task, type(exc).__name__)

    delay, task, stamp, item = _next(int(time.time()), missing)
    if delay:
        return delay
    key = item['target']
    stopped, busy = False, None
    try:
        if key not in cache.get(task, {}):  # 重启、恢复挂载或已核实的面板续期。
            cache[task] = dailyqueue.targets(task, groups)
        target = cache[task].pop(key, None)
        if not target:
            logger.info('每日任务 %s 目标已变更，已跳过', task)
            return 0
        group, account = target

        def current() -> bool:
            plan, queues = _state()
            batch = queues.get(task, {})
            return (plan[task]['enabled'] and batch.get('stamp') == stamp and 'items' in batch
                    and _stamp(int(time.time()))[:10] == stamp[:10]
                    and dailyqueue.current(key, group, account))

        if current():
            with taskpacing.scheduled_execution():
                ok = await dailyqueue.dispatch(task, group, account, current)
            logger.info('每日任务 %s 分账号执行：ok=%s', task, ok)
        else:
            logger.info('每日任务 %s 目标已变更，已跳过', task)
    except taskrun.TaskBusy:
        busy = item
    except taskrun.TaskStopped:
        stopped = True
    except Exception as exc:  # noqa: BLE001
        logger.warning('每日任务 %s 分账号执行异常：%s', task, type(exc).__name__)
    finally:
        _finish(task, stamp, stopped, busy)
    return 0


async def _loop() -> None:
    """到点先确定账号排期。等待最近到期项时，仍至少每分钟检查一次其他计划。"""
    await asyncio.sleep(20)
    cache: dict[str, dailyqueue.Targets] = {}
    while True:
        try:
            delay = await _tick(cache)
        except Exception as exc:  # noqa: BLE001
            logger.warning('每日任务巡检异常：%s', exc)
            delay = _TICK_SECONDS
        if delay:
            await asyncio.sleep(delay)


def start_scheduler() -> bool:
    """启动巡检（幂等）。无事件循环时返回 False（如 CLI 场景）。"""
    global _loop_task
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    if _loop_task is None or _loop_task.done():
        _loop_task = loop.create_task(_loop())
    return True


def stop_scheduler() -> None:
    global _loop_task
    if _loop_task and not _loop_task.done():
        _loop_task.cancel()

"""面板每日任务的账号排期。只持久化目标摘要、时间和间隔。"""
from __future__ import annotations

import hashlib
import json
import os
import random
from collections.abc import Callable
from pathlib import Path

from .. import upstreamsvc
from . import credits, renew, taskrun, wb2api
from .realm import routable_realm, supports_compensation

Targets = dict[str, tuple[dict, dict]]


def _scope(group: dict) -> str:
    identity = (group.get('id'), group.get('base_url'), credits.session_scope(group['auth_dir']))
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def readable(groups: list[dict]) -> tuple[list[dict], set[str]]:
    """重启时挂载可能晚于服务。目录尚不可用时保留该组原名单，其余组照常运行。"""
    ready, missing = [], set()
    for group in groups:
        try:
            with os.scandir(group['auth_dir']):
                ready.append(group)
        except OSError:
            missing.add(_scope(group))
    return ready, missing


def session(filename: str, directory: Path, auth: dict) -> str:
    identity = (credits.session_scope(directory), credits.session_fingerprint(filename, auth))
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _key(group: dict, row: dict) -> str:
    """不信任排队时或重启前的登录。备注、权重等无关配置不改变会话。"""
    try:
        directory = Path(group['auth_dir'])
        filename = row['file']
        raw = wb2api.read_account_file(filename, directory)
        auth = renew._account_payload(raw, directory)
        if (raw.get('skip_tasks') is True or not auth['access_token']
                or str(auth['uid']) != row.get('uid') or routable_realm(raw) != row.get('realm')
                or str(auth['enterprise_id']) != str(row.get('enterprise_id') or '')):
            return ''
        return _scope(group) + ':' + session(filename, directory, auth)
    except (OSError, RuntimeError, ValueError, TypeError):
        return ''


def targets(task: str, groups: list[dict]) -> Targets:
    from ..routers import accounts

    out: Targets = {}
    for group in groups:
        rows = wb2api.list_auth_accounts(Path(group['auth_dir']))
        done = accounts._checkin_done(group, rows) if task == 'checkin' else {}
        for row in rows:
            realm = routable_realm(row)
            if (not realm or row.get('skip_tasks') or row.get('disabled_by_panel')
                    or row.get('invalid_reason') or row.get('realm_unavailable')):
                continue
            if task == 'checkin' and not accounts._checkin_needs_request(group, row, done):
                continue
            if task == 'compensation' and not supports_compensation(realm):
                continue
            if task in ('claim', 'full') and realm != 'cn':
                continue
            key = _key(group, row)
            if key:
                out[key] = group, row
    return out


def arrange(rows: Targets, bounds: tuple[int, int], now: int) -> list[dict]:
    """保留首号立即执行、其余跨组依次错峰的语义，整批仅在到点时抽签一次。"""
    items: list[dict] = []
    for key in rows:
        gap = random.randint(*bounds) if items else 0
        now += gap
        items.append({'target': key, 'at': now, 'gap': gap})
    return items


def current(key: str, group: dict, row: dict) -> bool:
    gid = group.get('id')
    live = upstreamsvc.default_upstream() if gid is None else upstreamsvc.get_upstream(gid)
    if not live or live.get('enabled') is not True or not live.get('auth_dir') or not routable_realm(row):
        return False
    return _key(live, row) == key


async def dispatch(task: str, group: dict, row: dict, current: Callable[[], bool]) -> bool:
    """返回该账号的执行结果。用户停止脚本时让 TaskStopped 向上传递，撤销余下排期。"""
    from ..routers import accounts

    if task == 'checkin':
        result = await accounts._checkin_batch(group.get('id'), scheduled=row, current=current)
        return bool(result.get('ok') or (result.get('skipped') and not result.get('unconfirmed')))
    if task == 'compensation':
        result = await accounts._compensation_batch(group.get('id'), scheduled=row, current=current)
        return result.get('status') != 'failed'
    ok, _ = await taskrun.start_async(task, scheduled_account=row, auth_dir=group['auth_dir'],
                                      group_name=group.get('name') or '', current=current)
    if ok:
        ok, _ = await taskrun.wait_result()
    return ok

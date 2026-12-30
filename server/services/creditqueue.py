"""按额度排队。只摘除本组流量，只恢复本队列写入且上游仍原样保留的停用标记。"""
from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import hashlib
import logging
import math
from pathlib import Path
import secrets
import threading
import time
from urllib.parse import quote
from weakref import WeakValueDictionary

from .. import db, upstreamsvc
from . import accountcache, accountrisk, credits, globalinit, reload, renew, taskpacing, taskrun, updater, wb2api
from .realm import routable_realm

logger = logging.getLogger(__name__)

_KEY = 'credit_queue'
_PREFIX = '额度排队：'
_DEFAULT = {'enabled': False, 'slots': 2, 'threshold': 100, 'interval_minutes': 5}
_LIMITS = {'slots': (1, 50), 'threshold': (0, 1_000_000), 'interval_minutes': (1, 1440)}
_UNKNOWN_REASONS = frozenset({
    'schema', 'group_mismatch', 'identity', 'incomplete', 'amount', 'unverified',
    'timeout', 'unavailable', 'stale',
})
_guard = threading.Lock()
_scheduler: asyncio.Task | None = None
_running: asyncio.Task | None = None
_restoring = False
_next_due = 0.0
_plan_changed: asyncio.Event | None = None


@dataclass
class _Writes:
    # 只锁一次状态位变更。管理员在查分期间接管时，旧决策在写入前作废。
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    version: int = 0


_writes: WeakValueDictionary = WeakValueDictionary()


def _writer(group: dict) -> _Writes:
    key = (asyncio.get_running_loop(), upstreamsvc._base_key(group.get('base_url')))
    return _writes.setdefault(key, _Writes())


def _plan() -> dict:
    raw = db.get_setting(_KEY)
    raw = raw if isinstance(raw, dict) else {}
    revision = raw.get('revision')
    if not (isinstance(revision, str) and len(revision) == 16
            and all(c in '0123456789abcdef' for c in revision)):
        revision = ''
    plan = dict(_DEFAULT, revision=revision)
    plan['enabled'] = raw.get('enabled') is True and bool(revision)
    for field, (lo, hi) in _LIMITS.items():
        value = raw.get(field)
        if type(value) is int and lo <= value <= hi:
            plan[field] = value
        else:
            # 配置不完整时不能按默认值擅自接管账号。
            plan['enabled'] = False
    return plan


def set_plan(body: dict) -> None:
    """每次保存都改变 revision，让在途巡检停止后续写入，清除人工启用豁免。"""
    global _next_due
    if not isinstance(body, dict) or type(body.get('enabled')) is not bool:
        raise ValueError('enabled 必须是布尔值')
    for field, (lo, hi) in _LIMITS.items():
        value = body.get(field)
        if type(value) is not int or not lo <= value <= hi:
            raise ValueError(f'{field} 必须是 {lo}–{hi} 的整数')
    if _restoring and body['enabled']:
        raise QueueConflict('正在恢复账号，请稍后重试')
    if 'revision' in body and body['revision'] != _plan()['revision']:
        raise QueueConflict('排队设置已更改，请刷新后重试')
    plan = {k: body[k] for k in _DEFAULT}
    db.set_setting(_KEY, dict(plan, revision=secrets.token_hex(8)))
    _next_due = 0.0
    if _plan_changed is not None:
        _plan_changed.set()


class QueueConflict(Exception):
    """用户操作与当前队列状态冲突。"""


class _Pause(Exception):
    """中止当前分组，不影响下一组。参数只能是静态原因码。"""


def _directory(group: dict) -> Path | None:
    if not group.get('auth_dir'):
        return None
    try:
        return Path(group['auth_dir']).resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _groups() -> list[tuple[dict, str]]:
    """同址独立目录走本地 GroupPoolClient，向其共享地址写管理位会误伤默认组。"""
    groups = []
    dirs, endpoints = Counter(), Counter()
    for g in upstreamsvc.list_upstreams():
        if not g.get('auth_dir'):
            # 删除目录配置后仍要显示未处理记录。无本地目录的普通接入点不参与排队。
            state = db.get_setting(_state_key(g))
            if not isinstance(state, dict) or not state.get('managed'):
                continue
        directory = _directory(g)
        endpoint = upstreamsvc._base_key(g['base_url'])
        if not g['enabled']:
            reason = 'group_disabled'
        elif directory is None or not directory.is_dir():
            reason = 'missing_dir'
        elif upstreamsvc.uses_local_group_pool(g):
            reason = 'local_pool'
        else:
            dirs[directory] += 1
            endpoints[endpoint] += 1
            reason = ''
        groups.append((g, reason, directory, endpoint))
    # 不能按遍历顺序把有冲突的第一个分组当成唯一可信的写入目标。
    return [
        (g, reason or ('duplicate' if not ep or dirs[path] > 1 or endpoints[ep] > 1 else ''))
        for g, reason, path, ep in groups
    ]


def _scope(group: dict) -> str:
    # 分组更换了目录或实例时，旧操作记录不能当作新实例的管理权限。
    identity = f"{upstreamsvc._base_key(group['base_url'])}\n{_directory(group)}"
    return hashlib.sha256(identity.encode()).hexdigest()


def _state_key(group: dict) -> str:
    return f"{_KEY}_state:{group['id'] or 0}"


def _state(group: dict, plan: dict) -> dict:
    raw = db.get_setting(_state_key(group))
    raw = raw if isinstance(raw, dict) else {}
    managed = raw.get('managed')
    exempt = raw.get('exempt')
    scope = _scope(group)
    if raw.get('revision') != plan['revision'] or raw.get('scope') != scope:
        exempt = []
    return {
        'scope': raw.get('scope') if managed else scope,
        'revision': plan['revision'],
        'managed': managed if isinstance(managed, dict) else {},
        'exempt': exempt if isinstance(exempt, list) else [],
        'last_round': raw.get('last_round'),
    }


def _summary(last: dict | None) -> dict | None:
    if not isinstance(last, dict):
        return None
    if (any(type(last.get(k)) is not int for k in ('at', 'unknown', 'failed'))
            or any(not isinstance(last.get(k), list) for k in ('enabled', 'disabled'))
            or type(last.get('restore')) is not bool
            or (last.get('active') is not None and type(last['active']) is not int)
            or last.get('reason') not in ('', 'offline', 'ambiguous', 'changed', 'task_busy',
                                         'updating', 'scope_changed', 'no_route', 'error')):
        return None
    summary = {
        'at': last['at'], 'active': last.get('active'), 'reason': last['reason'],
        'enabled': len(last['enabled']), 'disabled': len(last['disabled']),
        'unknown': last['unknown'], 'failed': last['failed'], 'restore': last['restore'],
    }
    # 老版本只保存失败总数。损坏或包含未知字段的明细也只显示总数。
    reasons = last.get('unknown_reasons')
    if (isinstance(reasons, dict) and reasons and reasons.keys() <= _UNKNOWN_REASONS
            and all(type(n) is int and n > 0 for n in reasons.values())
            and sum(reasons.values()) == last['unknown']):
        summary['unknown_reasons'] = dict(reasons)
    return summary


def status() -> dict:
    """只返回计数与静态状态码，绝不透传上游返回、凭据、账号或目录。"""
    plan = _plan()
    groups = []
    for g, reason in _groups():
        state = _state(g, plan)
        last = state['last_round']
        if not reason and state['scope'] != _scope(g):
            reason = 'scope_changed'
        pending = sum(1 for v in state['managed'].values() if isinstance(v, dict) and v.get('pending'))
        groups.append({
            'id': g['id'] or 0, 'name': g['name'], 'reason': reason,
            'managed': len(state['managed']) - pending, 'pending': pending, 'exempt': len(state['exempt']),
            'last_round': _summary(last),
        })
    return {'plan': plan, 'groups': groups, 'running': _guard.locked(), 'restoring': _restoring}


@asynccontextmanager
async def manual_change(group: dict):
    """人工停用、启用、强制冷却与队列写前复核 + 写入串行。"""
    writer = _writer(group)
    writer.version += 1
    async with writer.lock:
        try:
            yield
        finally:
            writer.version += 1


def note_manual_change(group: dict, uid: str, disabled: bool) -> None:
    """手动操作已成功，立即同步所有权。直接在上游操作由下一轮 _reconcile 兜底。"""
    try:
        state = _state(group, _plan())
        if state['scope'] != _scope(group):
            return
        owned = state['managed'].pop(uid, None)
        if not owned and uid not in state['exempt']:
            return
        if disabled:
            state['exempt'] = [u for u in state['exempt'] if u != uid]
        elif owned and uid not in state['exempt']:
            state['exempt'].append(uid)
        db.set_setting(_state_key(group), state)
    except Exception as exc:
        logger.warning('记录手动启停失败：%s', type(exc).__name__)


def _available(account: dict) -> bool:
    return (account['in_pool'] and not any(account.get(field) for field in (
        'disabled', 'disabled_by_panel', 'cooling', 'needs_relogin',
        'is_expired', 'invalid_reason', 'cool_remaining_sec'))
        and not (account.get('refresh_risk') or {}).get('paused')
        and not accountrisk.is_risk_pause(account))


def _same_identity(account: dict, other: dict) -> bool:
    # 同一 uid 可能在个人与企业之间切换，积分来源和账户额度都会改变。
    return (account['realm'] == other.get('realm') and account['file'] == other.get('file')
            and account['enterprise_id'] == other.get('enterprise_id', ''))


def _owned(account: dict, entry: dict | None) -> bool:
    # 用户可以自填停用理由。前缀只是给人看的，不能靠前缀授权自动启用。
    return bool(entry and account.get('manual_disabled')
                and account['manual_reason'].startswith(_PREFIX)
                and account['manual_reason'] == entry.get('reason')
                and _same_identity(account, entry))


def _reconcile(accounts: dict, state: dict) -> None:
    """以上游实时状态为准。未加载或已改名的记录保留，供下次人工恢复时复核。"""
    managed, exempt = state['managed'], set(state['exempt'])
    for uid, a in accounts.items():
        if not a.get('in_pool') or a.get('disabled_by_panel'):
            continue
        if a['manual_disabled']:
            exempt.discard(uid)
        entry = managed.get(uid)
        if not entry or not _same_identity(a, entry):
            continue
        pending = entry.get('pending')
        if _owned(a, entry):
            if pending != 'enable':
                entry.pop('pending', None)
        elif a['manual_disabled']:
            # 其它原因（包括强制冷却）已接管。缺少理由时 read() 已中止本组。
            if a['manual_reason'] != entry.get('reason'):
                managed.pop(uid)
        elif not pending or pending == 'enable':
            managed.pop(uid)
            if not pending:
                exempt.add(uid)
        # 停用请求可能还没到上游。仍显示启用时保留原意图，不能覆盖确认标识，
        # 也不能用它为停掉另一个账号兜底。旧版本的 pending=True 同样按停用处理。
    state['exempt'] = sorted(exempt)


def _valid_balance(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


class _Round:
    """一个分组的一轮巡检。只基于本轮查询成功的余额做决策。"""

    def __init__(self, group: dict, plan: dict, restore: bool, pacer: taskpacing.AccountPacer):
        self.group = group
        self.writer = _writer(group)
        self.version = self.writer.version
        self.plan = plan
        self.restore = restore
        self.pacer = pacer
        self.path = Path(group['auth_dir'])
        self.endpoint = {'base_url': group['base_url'], 'api_key': upstreamsvc.forward_api_key(group)}
        self.state = _state(group, plan)
        self.last = {'at': int(time.time()), 'restore': restore, 'reason': '', 'active': None,
                     'disabled': [], 'enabled': [], 'failed': 0, 'unknown': 0}
        self.accounts: dict[str, dict] = {}
        self.balances: dict[str, int | float] = {}
        # 与本轮实查的余额一一对应，只在内存中保留，不能写入队列设置。
        self.sessions: dict[str, str] = {}
        self.valid_until: dict[str, int] = {}

    def check(self) -> None:
        if self.version != self.writer.version or _plan() != self.plan:
            raise _Pause('changed')
        if taskrun.is_running():
            raise _Pause('task_busy')
        if updater.is_running() or reload.state()['running']:
            raise _Pause('updating')
        if self.state['scope'] != _scope(self.group):
            raise _Pause('scope_changed')
        if not any(g == self.group and not reason for g, reason in _groups()):
            raise _Pause('changed')

    def save(self) -> None:
        db.set_setting(_state_key(self.group), self.state)

    async def read(self) -> dict[str, dict]:
        self.check()
        files = await asyncio.to_thread(wb2api.list_auth_accounts, self.path)
        self.check()
        status = await wb2api.get_status(**self.endpoint)
        self.check()
        if not status.get('connected') or not isinstance(status.get('accounts'), list):
            raise _Pause('offline')
        # 上游按 uid 写状态位，不能拿一个重复 uid 或错误版本的余额去停另一个号。
        pool = {str(a['uid']): a for a in status['accounts'] if isinstance(a, dict) and a.get('uid')}
        if len(pool) != len(status['accounts']):
            raise _Pause('ambiguous')
        counts = Counter(a['uid'] for a in files)
        accounts = {}
        for a in wb2api.merge_pool_status(files, status, self.path):
            uid = a['uid']
            p = pool.get(uid)
            # 关闭国际版时，旧上游可能把国际账号报告为 cn。不可用的凭证不参与
            # 账号复核、查分或恢复，以免用错误版本的状态清除手动保护和候补记录。
            if not p or a['disabled_by_panel'] or a.get('realm_unavailable'):
                continue
            if (counts[uid] != 1 or uid in ('.', '..') or quote(uid, safe='') != uid
                    or (self.path / a['file']).is_symlink()
                    or (p.get('realm') and p['realm'] != a['realm'])
                    or type(p.get('manual_disabled')) is not bool
                    or type(p.get('disabled')) is not bool
                    or type(p.get('cooling')) is not bool
                    or ('cool_remaining_sec' in p and type(p['cool_remaining_sec']) is not int)
                    or ('manual_reason' in p and not isinstance(p['manual_reason'], str))
                    or (p['manual_disabled'] and uid in self.state['managed']
                        and not a['manual_reason'].strip())):
                raise _Pause('ambiguous')
            a['enterprise_id'] = str(a['enterprise_id'])
            if 'enterprise_id' in p and str(p['enterprise_id'] or '') != a['enterprise_id']:
                raise _Pause('ambiguous')
            accounts[uid] = a
        return accounts

    def unknown(self, reason: object) -> bool:
        if not isinstance(reason, str) or reason not in _UNKNOWN_REASONS:
            reason = 'unverified'
        counts = self.last.setdefault('unknown_reasons', {})
        counts[reason] = counts.get(reason, 0) + 1
        self.last['unknown'] += 1
        return False

    async def balance(self, account: dict) -> bool:
        self.check()
        await self.pacer.wait(interrupt=_plan_changed)
        self.check()
        uid = account['uid']
        self.balances.pop(uid, None)
        self.sessions.pop(uid, None)
        self.valid_until.pop(uid, None)
        verification = {}
        try:
            if (not account.get('account_revision')
                    or wb2api.account_revision(self.path / account['file']) != account['account_revision']):
                raise _Pause('changed')
            raw = wb2api.read_account_file(account['file'], self.path)
            auth = globalinit.auth_dict_from_raw(raw, self.path)
            # 等待期间文件或版本开关可能改变。版本不再匹配时，原账号也不能继续占用名额。
            if routable_realm(raw) != account['realm'] or routable_realm(auth) != account['realm']:
                raise _Pause('changed')
            if auth['uid'] != uid or auth['enterprise_id'] != account['enterprise_id']:
                return self.unknown('identity')
            if auth['expires_at'] and auth['expires_at'] <= time.time():
                return self.unknown('stale')
            session = credits.session_fingerprint(account['file'], renew._account_payload(raw, self.path))
            auth['_strict_credits'] = True
            auth['_credit_file'] = account['file']
            auth['_credit_verification'] = verification
            ok, value, _, cached, *_ = await credits.get_credits(
                auth, force=True, nickname=auth['nickname'])
            if cached is not False:
                return self.unknown('stale')
            if ok is not True or 'reason' in verification:
                return self.unknown(verification.get('reason'))
            if not _valid_balance(value):
                return self.unknown('amount')
            if 'valid_until' in verification:
                deadline = verification['valid_until']
                if type(deadline) is not int or deadline <= time.time():
                    return self.unknown('stale')
                self.valid_until[uid] = deadline
            self.balances[uid] = value
            self.sessions[uid] = session
            return True
        except _Pause:
            raise
        except TimeoutError:
            return self.unknown('timeout')
        except Exception:  # 不记上游异常原文，可能含敏感字段。
            return self.unknown(verification.get('reason'))

    def check_deadlines(self, involved: set[str]) -> None:
        # 即使登录态未变，查分、等候下一账号或复核 /status 也可能跨过账单截止时刻。
        now = time.time()
        expired = [uid for uid in involved if uid in self.valid_until and self.valid_until[uid] <= now]
        if expired:
            for _ in expired:
                self.unknown('stale')
            raise _Pause('changed')

    def check_sessions(self, live: dict, involved: set[str]) -> None:
        # 等待其它账号查分或上游 /status 时，目标或保底账号都可能已重登。
        # UID、文件名甚至时间戳都可能没变，再核对一次实际凭证和续期信息。
        for uid in involved:
            account = live[uid]
            filename = account['file']
            revision = account['account_revision']
            if (not revision or revision != self.accounts[uid]['account_revision']
                    or (account['expires_at'] and account['expires_at'] <= time.time())):
                raise _Pause('changed')
            current = credits._file_state(filename, self.path)
            if (not current or current[1] != self.sessions.get(uid)
                    or wb2api.account_revision(self.path / filename) != revision):
                raise _Pause('changed')

    @staticmethod
    def active(accounts: dict, realm: str) -> set[str]:
        return {uid for uid, a in accounts.items() if a['realm'] == realm
                and _available(a) and not a['manual_disabled']}

    def known(self, active: set[str]) -> set[str]:
        # 未决停用在 /status 里可能仍显示启用，不能把它算作可靠名额。
        return active.intersection(self.balances).difference(self.state['managed'])

    def qualified(self, uid: str) -> bool:
        value = self.balances[uid]
        return value > 0 and value >= self.plan['threshold']

    def can_remove(self, uid: str, active: set[str]) -> bool:
        known = self.known(active)
        if uid not in known or uid in self.state['exempt'] or len(known) < 2:
            return False
        # 人工豁免的低分账号不能挤掉最后一个达标账号。即使全都低于阈值，
        # 仍要保留最后一个已知为正的余额，不能只留下零余额或读取失败的账号。
        others = known - {uid}
        if self.qualified(uid):
            return any(self.qualified(other) for other in others)
        return self.balances[uid] == 0 or any(self.balances[other] > 0 for other in others)

    async def change(self, uid: str, disable: bool) -> bool:
        """每次写前重新读目录和上游状态。账号变了就交给下一轮，绝不改文件或 revive。"""
        original = self.accounts[uid]
        realm = original['realm']
        managed = self.state['managed']
        async with self.writer.lock:
            live = await self.read()
            current = live.get(uid)
            active = self.active(live, realm)
            if (not current or not _available(current) or not _same_identity(current, original)
                    or any(current[k] != original[k] for k in ('manual_disabled', 'manual_reason'))
                    or active != self.active(self.accounts, realm)
                    or any(not _same_identity(live[k], self.accounts[k]) for k in active)):
                raise _Pause('changed')
            if not self.restore:
                involved = self.known(active) | {uid}
                self.check_deadlines(involved)
            reason = ''
            previous = managed.get(uid)
            if disable:
                if not self.can_remove(uid, active):
                    return False
                value = self.balances[uid]
                reason = f'{_PREFIX}余额 {value:g} · {secrets.token_hex(6)}'
                managed[uid] = {'pending': 'disable', 'reason': reason, 'disabled_at': int(time.time()),
                                'credits_at_disable': value, 'realm': realm, 'file': current['file'],
                                'enterprise_id': current['enterprise_id']}
            elif _owned(current, previous):
                # 启用后的状态读取也可能失败，重启复核时不能将自动启用当作人工豁免。
                managed[uid] = dict(previous, pending='enable')
            else:
                raise _Pause('changed')

            def undo_intent():
                if previous is None:
                    managed.pop(uid)
                else:
                    managed[uid] = previous
                self.save()

            # 先持久化意图。写请求超时或进程重启后，下次只认完全匹配的回显。
            self.save()
            if not self.restore:
                try:
                    # SQLite 等锁期间凭据、计划、任务或账单周期都可能变化。
                    # 在最后一次等待之后复核实际文件，避免按旧会话启停。
                    await asyncio.to_thread(self.check_sessions, live, involved)
                    self.check()
                    self.check_deadlines(involved)
                except BaseException:
                    # 尚未发送。取消或读取失败也必须撤销本地的待确认标记，再原样抛出。
                    undo_intent()
                    raise
            try:
                ok, _, code = await wb2api.set_manual_disabled(
                    uid, disable, reason, report_rejection=True, **self.endpoint)
            except Exception:
                ok, code = False, 'error'
            if not ok and code in ('no_route', 'not_found', 'rejected'):
                # 明确拒绝，撤销本次意图。网络超时等不确定的结果不得走此分支。
                undo_intent()
                self.balances.pop(uid, None)
                self.last['failed'] += 1
                if code == 'no_route':
                    raise _Pause('no_route')
                if code == 'rejected':
                    raise _Pause('error')
                return False
            accountcache.invalidate(self.group['id'])
            # 不能把非标准网关的 2xx 当作已切换，更不能在未证实补位前停掉最后一号。
            after = await self.read()
            updated = after.get(uid)
            if not updated or not _same_identity(updated, current):
                raise _Pause('changed')
            confirmed = (_owned(updated, managed.get(uid)) if disable else
                         not updated['manual_disabled'])
            if not confirmed:
                self.balances.pop(uid, None)
                self.last['failed'] += 1
                # 可能只是回显延迟。意图留到下一轮再核对，避免刚写完却永远找不回。
                if updated['manual_reason'] != current['manual_reason']:
                    raise _Pause('changed')
                return False
            if disable:
                managed[uid].pop('pending', None)
                self.last['disabled'].append(uid)
            else:
                managed.pop(uid)
                self.last['enabled'].append(uid)
            self.save()
            # 本轮之外的变动（人工接管、冷却、被系统禁用等）须重新选取目标。
            expected = active - {uid} if disable else active | {uid}
            if (self.active(after, realm) != expected
                    or any(not _same_identity(after[k], live[k]) for k in expected)):
                raise _Pause('changed')
            # 仅接纳自己的变更。写入期间其它账号（尤其另一版本）被手动启用，
            # 其新状态须从下一轮的所有权复核开始，不能被本轮直接纳入停用候选。
            self.accounts[uid] = updated
            return True

    async def manage_realm(self, realm: str, snapshot: dict) -> None:
        slots, threshold = self.plan['slots'], self.plan['threshold']
        active = self.active(self.accounts, realm)
        candidates = []
        for uid, a in self.accounts.items():
            entry = self.state['managed'].get(uid)
            if entry and entry.get('pending'):
                # 自动巡检只复核在途变更。恢复按钮可以重试仍带原标记的启用请求。
                continue
            if uid in active:
                await self.balance(a)
            elif a['realm'] == realm and _available(a) and _owned(a, entry):
                candidates.append(uid)

        # 旧快照只用来决定先查谁，不作为任何启停依据。平分时保留文件顺序。
        def estimate(uid: str) -> float:
            value = snapshot.get(uid, self.accounts[uid].get('credits'))
            return value if _valid_balance(value) else -1

        waiting = iter(sorted(candidates, key=estimate, reverse=True))

        async def add_one(*, positive: bool = False) -> bool:
            for uid in waiting:
                if (await self.balance(self.accounts[uid]) and self.balances[uid] >= threshold
                        and (not positive or self.balances[uid] > 0)
                        and await self.change(uid, False)):
                    active.add(uid)
                    return True
            return False

        known = self.known(active)
        self.check_deadlines(known)
        ranked = [uid for uid in self.accounts if uid in known and uid not in self.state['exempt']]
        for uid in sorted(ranked, key=self.balances.get):
            low = self.balances[uid] < threshold
            if len(active) <= slots and not low:
                break
            if not self.can_remove(uid, active):
                # N=1 也能轮换。先确认有合格候补回池；全部见底则保留现有账号。
                if not low or not await add_one(positive=True):
                    break
            if await self.change(uid, True):
                active.remove(uid)
        # 名额被低分人工豁免或未决账号占满时也要尝试补位，允许临时超额。
        protected = active.intersection(self.state['exempt']) or active.intersection(self.state['managed'])
        if protected and not any(self.qualified(uid) for uid in self.known(active)):
            await add_one(positive=True)
        while len(active) < slots and await add_one():
            pass

    async def run(self) -> None:
        try:
            self.accounts = await self.read()
            _reconcile(self.accounts, self.state)
            self.save()
            if self.restore:
                # 仅管理员显式恢复允许忽略积分阈值，仍不碰已失效或受保护的账号。
                self.state['exempt'] = []
                for uid, entry in list(self.state['managed'].items()):
                    a = self.accounts.get(uid)
                    if a and _available(a) and _owned(a, entry):
                        await self.change(uid, False)
            else:
                saved = credits.snapshot_entries(accounts=self.accounts.values(), auth_dir=self.path)
                snapshot = {row['uid']: row['credits'] for row in saved['accounts']}
                for realm in ('cn', 'global'):
                    await self.manage_realm(realm, snapshot)
            self.check()
            self.last['active'] = sum(len(self.active(self.accounts, r)) for r in ('cn', 'global'))
        except _Pause as exc:
            self.last['reason'] = str(exc)
        except Exception as exc:
            self.last['reason'] = 'error'
            logger.warning('额度排队分组 %s 巡检异常：%s', self.group['id'], type(exc).__name__)
        if self.version != self.writer.version:
            # 读取人工操作刚记下的所有权，防止将其覆盖回旧快照。
            self.state = _state(self.group, _plan())
        self.state['last_round'] = self.last
        self.save()
        logger.info('额度排队分组 %s：启用 %s，停用 %s，查分失败 %s，写入失败 %s，%s',
                    self.group['id'], len(self.last['enabled']), len(self.last['disabled']),
                    self.last['unknown'], self.last['failed'], self.last['reason'] or 'ok')


async def _execute(plan: dict, restore: bool) -> None:
    global _next_due
    pacer = taskpacing.AccountPacer('credit_queue', taskpacing.delay_bounds())
    for group, reason in _groups():
        if _plan() != plan:
            return
        if reason:
            continue
        try:
            await _Round(group, plan, restore, pacer).run()
        except Exception as exc:
            logger.warning('额度排队分组 %s 无法运行：%s', group['id'], type(exc).__name__)
    if _plan() == plan:
        _next_due = time.monotonic() + plan['interval_minutes'] * 60


def _finished(task: asyncio.Task) -> None:
    global _restoring, _plan_changed
    _restoring = False
    _plan_changed = None
    _guard.release()
    if not task.cancelled() and task.exception():
        logger.warning('额度排队任务异常：%s', type(task.exception()).__name__)


def start_round(*, restore: bool = False) -> asyncio.Task:
    """后台运行，手动与定时共用非阻塞锁，不让慢查询拖住 HTTP 请求或堆积轮次。"""
    global _running, _restoring, _plan_changed
    plan = _plan()
    if restore == plan['enabled']:
        raise QueueConflict('请先关闭并保存排队设置' if restore else '请先开启并保存排队设置')
    loop = asyncio.get_running_loop()
    if not _guard.acquire(blocking=False):
        raise QueueConflict('额度排队正在运行，请稍后重试')
    _restoring = restore
    _plan_changed = asyncio.Event()
    _running = loop.create_task(_execute(plan, restore))
    _running.add_done_callback(_finished)
    return _running


async def _loop() -> None:
    while True:
        await asyncio.sleep(20)
        try:
            if not _guard.locked() and time.monotonic() >= _next_due and _plan()['enabled']:
                start_round()
        except Exception as exc:
            logger.warning('额度排队启动失败：%s', type(exc).__name__)


def start_scheduler() -> bool:
    global _scheduler
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    if _scheduler is None or _scheduler.done():
        _scheduler = loop.create_task(_loop())
    return True


async def stop_scheduler() -> None:
    tasks = [t for t in (_scheduler, _running) if t and not t.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)

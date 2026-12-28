"""token 自动续期（issue #40）。

## 背景：为什么需要这个模块

用户报的是「登录的账号那个 token 不会自动续期，到期了需要重新扫码或登录」。
排查后确认这不是我们的 bug，而是**没有被任何一方覆盖到的空档**：

上游 workbuddy2api **有**刷新能力，但只在三个**内部**时机触发：

  · 保活排程：`schedule.keepalive_hours`，**默认每天只有 22 点一次**；
  · 每次 chat 选号后、token 距到期不足 `RefreshSkew`（默认 10 分钟）时；
  · 签到前 token 临近过期时。

后两条都要求**真的有人在用这个号**。于是下面这几种情况下 token 会一路走到
过期而无人续期：

  · 账号长期闲置、没有对话流量（第二、三条永不触发）；
  · 上游容器停机、或调度器没跑（第一条也断了）；
  · 保活时刻那一刻网络抖动，而下次要等一整天。

accessToken 过期后仍可尝试使用 refreshToken 续期。刷新授权缺失或已被撤销时，
才需要重新登录。

## 本模块做什么

进程内定时巡检，**只做上游没覆盖的那部分**：账号的 token 剩余时间低于阈值时
主动调腾讯的刷新接口续期，并把新 token 原子写回账号文件（上游热加载会自己
捡起来）。

刻意**不重复上游的保活排程**：
  · 不按整点跑（上游已有 keepalive_hours），而是按**剩余寿命**判断——
    「快过期了才刷」，与「到点就刷一遍」是两件事，前者才能覆盖长期闲置的号；
  · 管理端巡检与上游的 `keepalive_enabled` 保活排程独立；
  · 不做签到、不做任何业务动作，只续期。

## 阈值为什么是「剩余 3 天」

太短（比如上游选号路径的 10 分钟）要求巡检足够频繁才赶得上，而巡检间隔本身
有几小时的粒度；太长会在 token 刚签发时白白多刷几次。3 天给了足够余量：
巡检间隔（1 小时）远小于它，且一个 60 天有效期的令牌只会在最后 5% 寿命里被刷。
对于已知上次续期时间的短期令牌，提前量最多取实际寿命的五分之一，
避免获取新令牌后一小时又续期。修改权重、代理等操作不重置这个时间。

巡检结果记录在任务日志（kind=keepalive）。网络抖动不标记登录态失效。明确的
凭证拒绝参与连续失败计数，刷新限流则按账号保护策略暂停。
"""
from __future__ import annotations

import asyncio
import datetime
import hashlib
import logging
import math
import threading
import time
from pathlib import Path
from time import monotonic as _refresh_clock

from .. import config, db, upstreamsvc
from . import accountrisk, credits as creditsvc
from . import taskpacing
from . import tencent, wb2api
from .errtext import err_text
from .filelock import RefreshLockBusy, refresh_lock
from .realm import routable_realm


logger = logging.getLogger(__name__)

# 巡检间隔（秒）。1 小时：与「剩余 3 天」的阈值配合，最多晚 1 小时发现
# 待续期账号，仍远早于过期。
_CHECK_INTERVAL_SECONDS = 3600

# 剩余寿命低于此值即续期（秒）。见模块文档「阈值为什么是剩余 3 天」。
_RENEW_BEFORE_SECONDS = 3 * 86400

# 连续写入失败（磁盘只读等）时不刷屏的间隔
_LOG_THROTTLE_SECONDS = 6 * 3600

_loop_task: asyncio.Task | None = None
_last_fail_log: dict[str, float] = {}


def _needs_renew(expires_at: int, now: int | None = None, last_success: int = 0) -> bool:
    """该到期时刻是否已进入续期窗口。"""
    if expires_at <= 0:
        return False          # 解不出到期时间：不臆测，交给上游
    now = int(time.time()) if now is None else now
    advance = _RENEW_BEFORE_SECONDS
    if 0 < last_success <= now < expires_at:
        # 有效期仅一秒时，签发当秒仍然可用，不能刚写入就再次触发续期。
        if now == last_success:
            return False
        advance = min(advance, max(1, (expires_at - last_success) // 5))
    return expires_at - now <= advance


def _account_payload(raw: dict, base_dir: Path | None = None) -> dict:
    """账号文件 → `tencent.refresh_token` 需要的扁平结构。"""
    acct = raw.get('account', raw) or {}
    auth = raw.get('auth', raw) or {}
    return {
        '_risk_auth_dir': str(base_dir or config.AUTH_DIR),
        **({'_stored_realm': None} if routable_realm(raw) is None else {}),
        'access_token': auth.get('accessToken') or raw.get('accessToken') or raw.get('access_token') or '',
        'refresh_token': auth.get('refreshToken') or raw.get('refreshToken') or raw.get('refresh_token') or '',
        'expires_at': _expiry(raw),
        'refresh_succeeded_at': wb2api.account_expiry(raw.get('refresh_succeeded_at')),
        'uid': acct.get('uid') or raw.get('uid') or '',
        'nickname': str(acct.get('nickname') or ''),
        'enterprise_id': acct.get('enterpriseId') or raw.get('enterpriseId') or raw.get('enterprise_id') or '',
        'domain': auth.get('domain') or raw.get('domain') or '',
        'realm': raw.get('realm') or auth.get('realm'),
        'device_token': str(raw.get('device_token') or ''),
        'proxy': str(raw.get('proxy') or ''),
        'proxy_session': str(raw.get('proxy_session') or ''),
    }


_RefreshResult = tuple[bool, str, dict]
_inflight: dict[tuple[asyncio.AbstractEventLoop, Path], tuple[dict, asyncio.Task[_RefreshResult]]] = {}
# 路径和凭证只参与内存摘要，不进入日志或数据库。重登后不会误用旧会话的等待。
_backoff: dict[bytes, tuple[float, int]] = {}
# RT 已被服务端轮换但无法写盘。进程内只记录旧凭证摘要，不缓存可用令牌。
_unsaved: dict[bytes, None] = {}
_backoff_lock = threading.Lock()
_BACKOFF_LIMIT = 1024


def _backoff_key(filename: str, base_dir: Path | None, auth: dict) -> bytes:
    path = (base_dir or config.AUTH_DIR).resolve() / filename.removesuffix('.disabled').lower()
    values = (str(path), str(auth.get('uid') or ''), str(auth.get('enterprise_id') or ''),
              auth.get('_stored_realm') or tencent.resolve_realm(
                  str(auth.get('realm') or ''), str(auth.get('domain') or '')),
              str(auth.get('access_token') or ''), str(auth.get('refresh_token') or ''))
    return hashlib.sha256('\0'.join(values).encode('utf-8', errors='surrogatepass')).digest()


def _invalidate_old_session(uid: str, base_dir: Path | None) -> None:
    # 已保存或读到新令牌后，缓存失效失败不能让调用者再次提交已经轮换的凭据。
    try:
        creditsvc.credentials_changed(uid, base_dir)
    except Exception as exc:
        logger.warning('账号凭证已更新，清理旧缓存失败 (%s)', type(exc).__name__)


def _unsaved_rotation(key: bytes) -> _RefreshResult:
    with _backoff_lock:
        if len(_unsaved) >= _BACKOFF_LIMIT and key not in _unsaved:
            _unsaved.pop(next(iter(_unsaved)))
        _unsaved[key] = None
    return False, '凭证已轮换，写入账号文件失败，已停止使用旧凭证，请检查目录和登录状态', {
        'refresh_unsaved': True,
    }


async def _refresh_and_write(filename: str, base_dir: Path | None, auth: dict) -> _RefreshResult:
    # 只对同一个账号的续期互斥。上游会在持有同一把锁时换取并落盘一次性令牌。
    try:
        path = wb2api._safe_file(filename, base_dir)
        with refresh_lock(path):
            alternate = (filename.removesuffix('.disabled') if filename.endswith('.disabled')
                         else filename + '.disabled')
            other = path.with_name(alternate)
            if other.exists() or other.is_symlink():
                return False, '同一账号同时存在启用和停用文件，请检查后再试', {}
            raw = wb2api.read_account_file(filename, base_dir)
            if routable_realm(raw) is None or routable_realm(auth) is None:
                return False, '账号版本不可用，请检查上游版本设置', {'refresh_skipped': True}
            current = _account_payload(raw, base_dir)
            if not tencent.same_refresh_owner(current, auth) or any(
                str(current[key]).strip() != str(auth.get(key) or '').strip()
                for key in ('proxy', 'proxy_session', 'device_token')
            ):
                return False, '账号或线路已变更，请重新读取后再试', {}
            now = int(time.time())
            stamp = current['refresh_succeeded_at']
            prior = wb2api.account_expiry(auth.get('refresh_succeeded_at'))
            expiry = current['expires_at']
            if 0 < stamp < prior <= now:
                return False, '磁盘上的凭证版本更早，已暂停本次续期，请核对账号目录', {'refresh_skipped': True}
            if not tencent.same_refresh_snapshot(raw, auth):
                # 秒内轮换也可能有相同时间戳。即使 AT 未变，只要同一账号刚在锁内
                # 换发过 RT 或延长有效期，也不能再次向服务端提交一次性凭证。
                extended = (0 < stamp <= now and (
                    (current['refresh_token'] and current['refresh_token'] != auth.get('refresh_token'))
                    or expiry > wb2api.account_expiry(auth.get('expires_at'))))
                if (str(current['uid']).strip() and tencent._valid_refresh_token(current['access_token'])
                        and (not current['refresh_token'] or tencent._valid_refresh_token(current['refresh_token']))
                        and (current['access_token'] != auth.get('access_token') or extended) and expiry > now):
                    fields = {k: current[k] for k in ('access_token', 'refresh_token', 'domain', 'expires_at',
                                                       'refresh_succeeded_at')}
                    _invalidate_old_session(str(current['uid']), base_dir)
                    return True, '已读取同一账号最新的有效凭证', fields
                return False, '账号凭证已变更，请重新读取后再试', {'refresh_skipped': True}
            return await _refresh_locked(filename, base_dir, {**auth, 'expires_at': expiry,
                                                              'refresh_succeeded_at': stamp})
    except RefreshLockBusy:
        return False, '该账号正在由其他进程续期，请稍后再试', {'refresh_busy': True}
    except (OSError, ValueError) as exc:
        return False, f'无法安全读取或锁定账号文件（{type(exc).__name__}），未发起续期', {}


def _expiry(raw: dict) -> int:
    return wb2api.account_expiry((raw.get('auth') or {}).get('expiresAt')
                                 or raw.get('expiresAt') or raw.get('expires_at'))


async def _refresh_locked(filename: str, base_dir: Path | None, auth: dict) -> _RefreshResult:
    uid = str(auth.get('uid') or '')
    key = _backoff_key(filename, base_dir, auth)
    now = _refresh_clock()
    with _backoff_lock:
        if key in _unsaved:
            return False, '上次换发的凭证未能保存，请检查账号目录并重新登录', {
                'refresh_unsaved': True, 'refresh_skipped': True,
            }
        until, failures = _backoff.get(key, (0.0, 0))
    if until > now:
        wait = math.ceil(until - now)
        return False, f'续期服务暂时不可用，请在 {wait} 秒后再试', {
            'refresh_wait': wait, 'refresh_skipped': True,
        }
    try:
        ok, message, fields = await tencent.refresh_token(auth)
    except Exception as exc:  # 单个请求异常不能中断整批
        return False, f'刷新失败（{type(exc).__name__}），请稍后再试', {}
    if (ok and fields.get('access_token') == auth.get('access_token')
            and 0 < auth['expires_at'] <= time.time()
            and wb2api.account_expiry(fields.get('expires_at')) <= time.time()):
        # HTTP 200 可能只回显过期 AT。保留已轮换的 RT，不能清除会话失败计数、
        # 覆盖过期时间，或把原样返回的过期 AT 当作已恢复的可用凭证。
        rotated = fields.get('refresh_token')
        if rotated and rotated != auth.get('refresh_token'):
            try:
                tencent.update_auth_tokens(filename, {'refresh_token': rotated}, base_dir, expected=auth)
            except tencent.RefreshSnapshotChanged as exc:
                return False, str(exc), {'refresh_skipped': True}
            except (ValueError, OSError):
                return _unsaved_rotation(key)
            key = _backoff_key(filename, base_dir, {**auth, 'refresh_token': rotated})
        ok, message, fields = False, '续期未返回有效的访问令牌，已暂停重试', {'refresh_transient': True}
    if not ok and fields.get('refresh_transient'):
        # 针对短时故障限制重复提交。429 的保护性暂停独立处理，不在这里重复计数。
        now = _refresh_clock()
        failures = 1 if now - until > 1800 else min(failures + 1, 6)
        requested = fields.get('retry_after')
        wait = min(1800, 60 * 2 ** (failures - 1))
        if type(requested) is int and 0 < requested <= 86400:
            wait = max(wait, requested)
        with _backoff_lock:
            if len(_backoff) >= _BACKOFF_LIMIT and key not in _backoff:
                _backoff.pop(min(_backoff, key=lambda k: _backoff[k][0]))
            _backoff[key] = now + wait, failures
        return False, f'{message}（等待 {wait} 秒）', {'refresh_wait': wait}
    with _backoff_lock:
        _backoff.pop(key, None)
    if not ok:
        if fields.get('session_rejected'):
            # 刷新的凭证被拒绝也要记一次，普通 401、429 和网络错误不计。
            # 若等待响应期间已重登，不把旧账号的失败记到新的登录态上。
            try:
                if tencent.same_refresh_snapshot(wb2api.read_account_file(filename, base_dir), auth):
                    creditsvc.note_session_failure(uid, base_dir)
            except (OSError, ValueError):
                pass
        return False, message, {}

    # 换发的令牌不能沿用已过期凭证的时间，否则每次巡检和对话都会再刷一遍。
    if 'expires_at' not in fields and fields.get('access_token') != auth.get('access_token'):
        fields = {**fields, 'expires_at': 0}
    # 普通账号编辑锁只在写回时持有，比较原凭证再合并写回。
    fields = {**fields, 'refresh_succeeded_at': int(time.time())}
    try:
        tencent.update_auth_tokens(filename, fields, base_dir, expected=auth)
    except tencent.RefreshSnapshotChanged as exc:
        return False, str(exc), {'refresh_skipped': True}
    except (ValueError, OSError) as exc:
        if fields.get('refresh_token') and fields['refresh_token'] != auth.get('refresh_token'):
            return _unsaved_rotation(key)
        return False, f'{message}，但写入账号文件失败：{err_text(exc)}（有效期未保存）', {}
    _invalidate_old_session(uid, base_dir)
    if uid:
        try:
            await accountrisk.note_refresh_success(uid, auth['_risk_auth_dir'],
                                                   local_only=bool(auth.get('_risk_cached')))
        except Exception as exc:
            logger.warning('令牌已保存，更新预警状态失败 uid=%s: %s', uid[:8], type(exc).__name__)
    return True, message, fields


async def refresh_and_save(filename: str, base_dir: Path | None, auth: dict) -> _RefreshResult:
    """同一账号文件的手动、定时、分组刷新共享请求和写入，避免重复使用一次性凭证。

    进程内共享在途任务，跨进程持互斥锁。不同分组可有同名文件，不能按文件名或 uid 共用结果。
    shield 保证调用者中途离开后，已经发出的请求仍能完成落盘。
    """
    loop = asyncio.get_running_loop()
    key = (loop, (base_dir or config.AUTH_DIR).resolve() / filename)
    current = _inflight.get(key)
    if current and not current[1].done():
        previous, task = current
        if not tencent.same_refresh_owner(previous, auth) or any(
            previous.get(k) != auth.get(k) for k in ('access_token', 'refresh_token')
        ):
            return False, '刷新期间账号凭证已变更，请稍后再试', {}
    else:
        snapshot = dict(auth)
        snapshot['_refresh_file'] = (filename, base_dir)
        task = loop.create_task(_refresh_and_write(filename, base_dir, snapshot))
        _inflight[key] = (snapshot, task)

        def discard(done: asyncio.Task) -> None:
            active = _inflight.get(key)
            if active and active[1] is done:
                _inflight.pop(key)

        task.add_done_callback(discard)
    return await asyncio.shield(task)


def _renew_groups() -> dict[Path, dict]:
    """非默认目录只取第一个启用的分组，巡检和查询版本开关用同一套归属规则。"""
    groups: dict[Path, dict] = {}
    seen = {config.AUTH_DIR.resolve()}
    for up in upstreamsvc.list_upstreams(include_default=False):
        if up.get('enabled') is False:
            continue
        raw = str(up.get('auth_dir') or '').strip()
        if not raw:
            continue
        directory = Path(raw).resolve()
        if directory in seen:
            continue
        seen.add(directory)
        groups[Path(raw)] = up
    return groups


def _iter_accounts():
    """产出 (目录, 账号) 对。读取、续期与回写必须始终在同一目录。"""
    for d in (None, *_renew_groups()):
        for acct in wb2api.list_auth_accounts(d):
            yield d, acct


async def _unavailable_global_uids(group: dict) -> set[str]:
    """只采纳本组明确报告的关停信号。旧上游或状态暂不可读时仍按本地配置判断。"""
    try:
        if upstreamsvc.uses_local_group_pool(group):
            from . import grouppool  # grouppool 也依赖 renew
            status = grouppool.group_pool_status(group)
        else:
            status = await wb2api.get_status(
                base_url=group['base_url'], api_key=upstreamsvc.forward_api_key(group))
        return {str(row['uid']) for row in status.get('accounts') or []
                if isinstance(row, dict) and row.get('uid') and row.get('realm_unavailable') is True}
    except Exception:  # 与账号页批量刷新一致，状态查询故障不阻断本地续期。
        return set()


async def refresh_all(force: bool = False, now: int | None = None) -> dict:
    """巡检一遍所有账号并续期，返回统计（`{checked, renewed, failed, skipped}`）。

    `force=False`（默认）：只处理进入续期窗口（剩余 < `_RENEW_BEFORE_SECONDS`）
    的账号——自动续期的主路径。

    `force=True`：**无条件**刷新所有账号，与剩余寿命无关。供「令牌刷新计划」
    及其「立即执行一次」用——对应「每 N 天全量刷一次」的诉求，也覆盖那些距
    过期还早、但用户就是想定期换一遍令牌的场景。

    逐个串行：账号数是个位数到几十，且腾讯那边对高频请求有风控——并发刷新
    得不偿失（上游保活也是串行）。分组（多账号池）登记的目录一并巡检。
    """
    stats = {'checked': 0, 'renewed': 0, 'failed': 0, 'skipped': 0}
    pacer = taskpacing.AccountPacer('keepalive')
    groups: dict[Path, dict] | None = None
    unavailable: dict[Path | None, set[str]] = {}
    for base_dir, acct in _iter_accounts():
        # 面板停用（改名）的账号不续期：它已退出账号池，用户明确表示不用它。
        # 但**状态位停用（manual_disabled）要照常续期**——那条路的语义是
        # 「只摘对话流量，凭证与积分保持活跃」（issue #45）。
        edition = routable_realm(acct)
        if acct.get('disabled_by_panel') or acct.get('realm_unavailable') or edition is None:
            stats['skipped'] += 1
            continue
        # 注意：`skip_tasks` 只跳过**成长任务**（签到/旅行/活跃等），不跳过
        # token 续期。只转发的账号也必须续期，否则 AT 到期后转发会 401
        # （2026-11-28 审查：0060 曾把保活一起停掉，等于两个月后自动废号）。
        if not force and not _needs_renew(int(acct.get('expires_at') or 0), now,
                                          wb2api.account_expiry(acct.get('refresh_succeeded_at'))):
            continue
        # 只为有待续国际账号的目录查一次版本状态。下一轮重新查询，以便重开后恢复。
        if edition == 'global':
            if base_dir not in unavailable:
                if base_dir is None:
                    group = upstreamsvc.default_upstream()
                else:
                    if groups is None:
                        groups = _renew_groups()
                    group = groups.get(base_dir)
                    if not group or not group.get('base_url'):
                        stats['skipped'] += 1
                        continue
                unavailable[base_dir] = await _unavailable_global_uids(group)
            if str(acct.get('uid') or '') in unavailable[base_dir]:
                stats['skipped'] += 1
                continue
        scope = accountrisk.scope_of(base_dir)
        acct = {**acct, '_scope': scope}
        await pacer.wait()
        name = acct['file']
        # 日志与限频用的标签：不同分组的同名文件要区分开，否则两组的同名账号
        # 会共用同一条限频记录，其中一组的问题被另一组静默掩盖。
        label = name if base_dir is None else f'{base_dir.name}/{name}'
        try:
            # 排队期间可能已停用、删除、重新登录或续期。定时任务只认原来的在线文件，
            # 不能沿用手工操作的 .disabled 回退读取。
            raw = wb2api.read_account_file(name, base_dir)
        except FileNotFoundError:
            stats['skipped'] += 1
            continue
        except Exception as exc:  # noqa: BLE001
            _note_failure(label, f'读取失败: {err_text(exc)}', acct)
            stats['checked'] += 1
            stats['failed'] += 1
            continue
        payload = _account_payload(raw, base_dir)
        expires_at = _expiry(raw)
        if (routable_realm(raw) is None or (acct.get('realm') and routable_realm(raw) != acct['realm'])
                or (acct.get('uid') and str(acct['uid']) != str(payload['uid']))) or (
                not force and not _needs_renew(expires_at, now,
                                                wb2api.account_expiry(raw.get('refresh_succeeded_at')))):
            stats['skipped'] += 1
            continue
        stats['checked'] += 1
        if not payload['refresh_token']:
            # 没有 refreshToken 就是真的续不了（要么重新扫码，要么它本就只有
            # 一个长期令牌）。记一次日志，别静默——用户看任务记录能明白原因。
            _note_failure(label, '缺少 refreshToken，无法续期（需重新扫码或登录）', acct)
            stats['failed'] += 1
            continue
        ok, message, fields = await refresh_and_save(name, base_dir, payload)
        if not ok:
            if fields.get('refresh_busy') or fields.get('refresh_skipped'):
                stats['checked'] -= 1
                stats['skipped'] += 1
                continue
            _note_failure(label, message, acct)
            stats['failed'] += 1
            continue
        stats['renewed'] += 1
        _last_fail_log.pop(_log_key(label, acct), None)
        logger.info('token 已续期: %s（%s）', label, message)
        _record(acct, True, f'token 自动续期成功（{message}）')
    return stats


async def renew_once(now: int | None = None) -> dict:
    """按剩余寿命巡检一遍（保留原入口，等价于 `refresh_all(force=False)`）。"""
    return await refresh_all(force=False, now=now)


# ── 令牌刷新计划：「每 N 天全量刷一次」────────────────────────
#
# 与上面的「按剩余寿命续期」并列的第二条路径：用户显式要求「每 5 天把全部账号
# 刷一遍」，不看剩多少天。配置存 db 的 settings 表（与「定时领奖」同一套），
# 因为它是**本端**的调度意图，不该写进上游 config.json（那是上游自己的排程）。
_PLAN_KEY = 'token_refresh_plan'
_PLAN_DEFAULTS = {'enabled': False, 'interval_days': 5, 'hour': 3, 'last_run': 0}


def _normalise_plan(raw: object) -> dict:
    """把库里的值收敛成合法计划：字段缺失/被手改成非法值时逐项兜底。"""
    plan = dict(_PLAN_DEFAULTS)
    if isinstance(raw, dict):
        plan.update({k: raw[k] for k in _PLAN_DEFAULTS if k in raw})
    # 脏值一律**关掉**，不做 `bool(...)` 强转：把 'yes' / 1 之类的非布尔值
    # 当开启，会在用户不知情时开始定时打腾讯接口。宁可默认关，让它显式打开。
    if not isinstance(plan['enabled'], bool):
        plan['enabled'] = False
    for key, lo, hi, default in (('interval_days', 1, 365, 5), ('hour', 0, 23, 3)):
        val = plan.get(key)
        if isinstance(val, bool) or not isinstance(val, int) or not lo <= val <= hi:
            plan[key] = default
    last = plan.get('last_run')
    plan['last_run'] = int(last) if (isinstance(last, (int, float))
                                     and not isinstance(last, bool) and last > 0) else 0
    return plan


def get_plan() -> dict:
    """当前计划（含 `last_run`，可能为 0 = 从未跑过）。"""
    return _normalise_plan(db.get_setting(_PLAN_KEY))


def set_plan(enabled: object, interval_days: object, hour: object) -> dict:
    """保存计划；校验失败抛 `ValueError` / `TypeError`（路由转 400）。

    参数声明为 `object` 而不是 `bool`/`int`：值与类型都由本函数在运行时校验
    （输入来自 HTTP JSON，类型本就不受信），调用方不必先强转。

    `last_run` **保持不变**：改间隔不该把「上次跑过」这件事抹掉，否则调完设置
    会被判成逾期、立刻又触发一轮全量刷新。
    """
    if not isinstance(enabled, bool):
        raise TypeError('enabled 必须是布尔值')
    if isinstance(interval_days, bool) or not isinstance(interval_days, int):
        raise TypeError('interval_days 必须是整数')
    if not 1 <= interval_days <= 365:
        raise ValueError('interval_days 必须是 1-365 的整数')
    if isinstance(hour, bool) or not isinstance(hour, int):
        raise TypeError('hour 必须是整数')
    if not 0 <= hour <= 23:
        raise ValueError('hour 必须是 0-23 的整点')
    plan = get_plan()
    plan.update({'enabled': enabled, 'interval_days': interval_days, 'hour': hour})
    db.set_setting(_PLAN_KEY, plan)
    return plan


def plan_is_due(plan: dict | None = None, now: int | None = None) -> bool:
    """是否到点该跑全量刷新。

    两条同时成立：①距上次执行已满 `interval_days` 天；②当前整点等于 `hour`。
    按整点对齐而不是精确到秒——巡检本就是一小时一跳，要求秒级对齐只会永远
    命中不了。

    从未跑过（`last_run=0`）时不算「逾期」，只等下一个配置整点：避免刚打开
    开关就立刻打一轮腾讯（用户可能只是想先配好、到点再跑）。
    """
    plan = get_plan() if plan is None else _normalise_plan(plan)
    if not plan['enabled']:
        return False
    now = int(time.time()) if now is None else now
    if time.localtime(now).tm_hour != plan['hour']:
        return False
    last = plan['last_run']
    if last <= 0:
        return True
    return now - last >= plan['interval_days'] * 86400


def plan_next_run(plan: dict | None = None, now: int | None = None) -> int | None:
    """下一次执行时刻（epoch 秒）；未启用返回 None。

    供界面显示「下次执行」——用户据此确认计划真的排上了，而不是只能信任开关。
    """
    plan = get_plan() if plan is None else _normalise_plan(plan)
    if not plan['enabled']:
        return None
    now = int(time.time()) if now is None else now
    last = plan['last_run']
    base = max(now, last + plan['interval_days'] * 86400) if last > 0 else now
    # 巡检并非一定在 00 分完成。间隔到期时仍在计划小时内，就在该分钟可执行，
    # 不能把「03:20 已满五天」错误推迟到第六天的 03:00。
    if time.localtime(base).tm_hour == plan['hour']:
        return base
    day = datetime.date(*time.localtime(base)[:3])
    for i in range(400):
        cand = int(datetime.datetime.combine(
            day + datetime.timedelta(days=i),
            datetime.time(hour=plan['hour']),
        ).timestamp())
        if cand >= base:
            return cand
    return None


def mark_plan_ran(now: int | None = None) -> dict:
    """记录计划刚跑过（重置计时）。返回更新后的计划。"""
    plan = get_plan()
    plan['last_run'] = int(time.time()) if now is None else int(now)
    db.set_setting(_PLAN_KEY, plan)
    return plan


def _record_plan(stats: dict) -> None:
    """把计划执行结果落一条任务记录（kind=keepalive，与续期同类别，用户看得见）。"""
    _record(
        {'uid': '', 'nickname': 'token-refresh-plan', 'file': 'token-refresh-plan'},
        bool(stats.get('renewed') and not stats.get('failed')),
        f"计划任务全量刷新：成功 {stats.get('renewed', 0)}，失败 {stats.get('failed', 0)}，"
        f"跳过 {stats.get('skipped', 0)}",
    )


def _log_key(label: str, acct: dict | None) -> str:
    scope = str((acct or {}).get('_scope') or '')
    return hashlib.sha256(scope.encode()).hexdigest()[:24] + ':' + label


def _note_failure(name: str, message: str, acct: dict | None = None) -> None:
    """记失败：日志与任务记录都写，但**限频**避免每小时刷屏。"""
    now = time.time()
    key = _log_key(name, acct)
    last = _last_fail_log.get(key, 0.0)
    if now - last < _LOG_THROTTLE_SECONDS:
        return
    _last_fail_log[key] = now
    logger.warning('token 续期失败: %s（%s）', name, message)
    record_acct = acct if isinstance(acct, dict) else {
        'uid': '', 'nickname': name, 'file': name}
    _record(record_acct, False, f'token 自动续期失败：{message}')


def _record(acct: dict, ok: bool, message: str) -> None:
    """落一条任务日志（复用「令牌保活」这一类，用户能在任务页看到）。

    为什么单独记一条而不是只打日志：用户排查「为什么这个号掉线了」时看的是
    任务记录页，不是容器日志（容器日志重建即丢）。续期是账号存活的关键动作，
    必须留痕。
    """
    try:
        uid = str(acct.get('uid') or '') or str(acct.get('file') or '')
        db.add_task_logs([{
            'ts': int(time.time()),
            'uid': uid,
            'scope': acct.get('_scope', ''),
            'kind': 'keepalive',
            'level': 'ok' if ok else 'warn',
            'credits': 0,
            'message': message,
            # 同一账号同一秒内重复写会被去重；续期事件天然低频，加时间戳即可
            'dedup_key': f'renew:{_log_key(uid, acct)}:{int(time.time())}',
        }])
    except Exception as exc:  # noqa: BLE001
        logger.warning('写续期任务日志失败: %s', exc)


async def _loop() -> None:
    """定时巡检（首轮延迟一点，避免与启动期的其他初始化抢资源）。"""
    await asyncio.sleep(30)
    while True:
        due = False
        next_run = None
        try:
            plan = get_plan()
            due = plan_is_due(plan)
            if not due:
                next_run = plan_next_run(plan)
        except Exception as exc:  # noqa: BLE001
            logger.warning('读取令牌刷新计划失败，继续按有效期巡检: %s', exc)
        # 全量刷新已经包含临期账号。同一轮再单独巡检会把这些账号刷新两次。
        try:
            if due:
                logger.info('令牌刷新计划触发（每 %d 天，%02d 点档）',
                            plan['interval_days'], plan['hour'])
                with taskpacing.scheduled_execution():
                    pstats = await refresh_all(force=True)
                mark_plan_ran()
                _record_plan(pstats)
                logger.info('令牌刷新计划完成：%s', pstats)
            else:
                with taskpacing.scheduled_execution():
                    stats = await renew_once()
                if any(stats[k] for k in ('renewed', 'failed')):
                    logger.info('token 续期巡检：%s', stats)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning('令牌刷新巡检异常: %s', exc)
        delay = _CHECK_INTERVAL_SECONDS
        if next_run is not None:
            delay = min(delay, max(1, next_run - int(time.time())))
        await asyncio.sleep(delay)


def start_scheduler() -> bool:
    """启动续期巡检（幂等）。无事件循环时返回 False（如 CLI 场景）。"""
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

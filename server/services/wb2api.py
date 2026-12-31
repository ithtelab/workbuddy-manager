"""workbuddy2api 上游交互：账号文件、状态、模型、容器重启。"""
from __future__ import annotations

import asyncio
import base64
from collections import deque
import datetime
import hashlib
import ipaddress
import json
import logging
import math
import os
import re
import shutil
import socket
import ssl
import sys
import tempfile
import time
from pathlib import Path
from stat import S_ISREG
from typing import NamedTuple
from urllib.parse import quote

from .. import config
from .creditreserve import (
    CREDIT_RESERVE_CONFLICT, CreditReserveConflict, conflicted_uids, load_account_json,
    validate_credit_reserve,
)
from .filelock import account_mutation_lock, upstream_config_lock
from . import realm as _realm
from .errtext import err_text
from .realm import supports_checkin
from .upstreamerrors import AUTH_REASONS

logger = logging.getLogger(__name__)
_AUTH_BY_REASON = {reason: kind for kind, reason in AUTH_REASONS.items()}


def _safe_file(filename: str, auth_dir: Path | None = None) -> Path:
    """把请求里的文件名解析为 auths 目录下的真实路径，非法即抛错。

    auth_dir 非空时按该**分组**的账号目录解析（多分组 / 账号池，见 upstreamsvc），
    缺省仍是本部署的 config.AUTH_DIR —— 存量调用方的行为逐字不变。

    穿越防线（`/`、反斜杠、`..`、NUL）是根本；此外只接受 `workbuddy*.json`
    这一种形态，避免越权读到目录里的其他文件（例如隐藏文件或临时文件）。

    **通配宽度必须与上游一致**（上游 `auth.AuthFileGlob = "workbuddy*.json"`，
    其注释写明这是它自己踩过的坑：曾用窄模式 `workbuddy-*.json`，导致
    `workbuddy_new.json` 被网关加载却被工具跳过、两边口径对不上）。
    我们此前正是窄模式，于是那种账号**在上游池里能被选中、面板却看不到**——
    与「面板读文件、上游读池」那个不一致是同一个问题的反方向。
    这里的宽化不放松安全：前缀 `workbuddy`、后缀 `.json`、禁止路径分隔符
    与 `..` 三条约束都还在。
    """
    if '/' in filename or '\\' in filename or '..' in filename:
        raise ValueError('非法的文件名')
    if '\x00' in filename:
        raise ValueError('非法的文件名')
    # 白名单形态：账号文件是 workbuddy<后缀>.json（后缀可为空，同上游 glob）；
    # 末尾可带 `.disabled` —— 那是本面板的「临时禁用」标记（改名的产物，
    # 不再匹配上游的 `workbuddy*.json` glob，于是上游不会加载它）。
    if not re.fullmatch(r'workbuddy[0-9A-Za-z_-]{0,80}\.json(\.disabled)?', filename):
        raise ValueError('非法的文件名')
    base = auth_dir or config.AUTH_DIR
    target = base / filename
    # 结尾必须是 .json 或 .json.disabled（上面正则已保证，这里再兜一层）
    if not (target.name.endswith('.json') or target.name.endswith('.json.disabled')):
        raise ValueError('非法的文件名')
    return target


def _read_account_json(path: Path) -> dict:
    """坏文件只影响自身，不能让整组列表或续期巡检中断。"""
    if path.is_symlink():
        raise ValueError('账号文件不能是符号链接')
    if not S_ISREG(path.stat().st_mode):
        raise ValueError('账号必须是普通文件')
    raw = load_account_json(path.read_text(encoding='utf-8'))
    if not isinstance(raw, dict) or any(
        raw.get(key) is not None and not isinstance(raw[key], dict) for key in ('account', 'auth')
    ):
        raise ValueError('账号文件格式异常')
    native = _realm.stored_realm(raw)
    if raw.get('_stored_realm', native) != native:
        raise ValueError('账号版本声明冲突')
    return raw


def read_account_file(filename: str, auth_dir: Path | None = None) -> dict:
    return _read_account_json(_safe_file(filename, auth_dir))


def _account_exists(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not S_ISREG(info.st_mode):
        raise ValueError('账号路径必须是普通文件，不能是符号链接')
    return True


def _account_edit_lock(path: Path):
    # 不给不存在的账号创建持久锁。加锁后仍须重新读取，不能使用锁前的快照。
    if not _account_exists(path):
        raise FileNotFoundError('账号文件不存在')
    return account_mutation_lock(path)


def _account_edit_identity(raw: dict) -> tuple[str, str, str]:
    account = raw.get('account') or {}
    uid = str(account.get('uid') or raw.get('uid') or '').strip()
    enterprise = account.get('enterpriseId') or raw.get('enterpriseId') or raw.get('enterprise_id') or ''
    return uid, str(enterprise), _realm.stored_realm(raw)


def account_expiry(value: object) -> int:
    """Unix 秒，缺失或超出可表示的日期范围时返回 0（未知）。"""
    if isinstance(value, bool):
        return 0
    try:
        exp = int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    if exp >= 10**12:
        exp //= 1000
    return exp if 0 < exp <= 253402300799 else 0  # 9999-12-31 23:59:59 UTC


def set_account_proxy(filename: str, proxy: str, auth_dir: Path | None = None) -> dict:
    """只更新线路，保留凭据及其他字段；写入复用账号文件的原子替换。"""
    from .tencent import _atomic_write_json

    path = _safe_file(filename, auth_dir)
    with _account_edit_lock(path):
        before = path.lstat()
        raw = _read_account_json(path)
        if proxy:
            raw['proxy'] = proxy
        else:
            raw.pop('proxy', None)
        _atomic_write_json(path, raw, expected=before)
    return {'file': filename, 'proxy': proxy}


# 手写权重的取值范围（issue #187）：与上游 `auth.MinWeight` / `auth.MaxWeight`
# 是同一口径。两边各有一份常量是因为它们跑在不同进程里——改一处必须同时改另一处。
WEIGHT_MIN = 0.1
WEIGHT_MAX = 100.0


def _weight_of(raw: dict) -> float:
    """读 auth 文件顶层 `weight`：非法值按 0（未设置）处理，与上游 Parse 同口径。

    不做上下限钳制：钳制只在选号时发生（上游 `auth.PickWeight`），而列表要按
    文件里的真实值回显，否则用户会看到「我填了 0.01，界面显示 0.1」。
    """
    try:
        value = float(raw.get('weight') or 0)
    except (TypeError, ValueError):
        return 0.0
    if value != value or value in (float('inf'), float('-inf')) or value < 0:
        return 0.0
    return value


def set_account_weight(filename: str, weight: float,
                       auth_dir: Path | None = None) -> dict:
    """只更新手写权重，保留凭据及其他字段；写入复用账号文件的原子替换。

    `weight` 传 0 = **清除**（恢复默认 1.0），与「把 1 写进文件」刻意区分：
    默认值不该出现在每个账号文件里，否则手改过的文件会被悄悄加上一个键。
    范围校验只在这里做（服务层唯一口径），路由负责把 ValueError 转成 400。
    """
    from .tencent import _atomic_write_json

    try:
        value = float(weight)
    except (TypeError, ValueError) as exc:
        raise ValueError('权重必须是数字') from exc
    if value != value or value in (float('inf'), float('-inf')):
        raise ValueError('权重必须是有限数字')
    if value != 0 and not (WEIGHT_MIN <= value <= WEIGHT_MAX):
        raise ValueError(f'权重需在 {WEIGHT_MIN:g} 与 {WEIGHT_MAX:g} 之间（0 = 清除）')
    path = _safe_file(filename, auth_dir)
    with _account_edit_lock(path):
        before = path.lstat()
        raw = _read_account_json(path)
        if value == 0:
            raw.pop('weight', None)
        else:
            raw['weight'] = value
        _atomic_write_json(path, raw, expected=before)
    return {'file': filename, 'weight': value}


PRIORITY_MIN = -1000
PRIORITY_MAX = 1000


def _priority_of(raw: dict) -> int:
    """读 auth 文件顶层 priority：非法值按 0（默认层）处理，与上游 Parse 同口径。"""
    value = raw.get('priority')
    if isinstance(value, bool):
        return 0
    if isinstance(value, str):
        text = value.strip()
        try:
            value = int(text)
        except ValueError:
            return 0
    if not isinstance(value, int):
        return 0
    return max(PRIORITY_MIN, min(PRIORITY_MAX, value))


def _validate_priority(value: object) -> int:
    if isinstance(value, bool):
        raise ValueError('优先级必须是整数')
    if isinstance(value, float):
        # JSON 1.0 is still a floating-point input. Keep the API contract
        # strict and require callers to send an integer JSON number/string.
        raise ValueError('优先级必须是整数')
    elif isinstance(value, str):
        text = value.strip()
        if not re.fullmatch(r'[+-]?\d+', text):
            raise ValueError('优先级必须是整数')
        value = int(text)
    elif not isinstance(value, int):
        raise ValueError('优先级必须是整数')
    if value < PRIORITY_MIN or value > PRIORITY_MAX:
        raise ValueError(f'优先级需在 {PRIORITY_MIN} 到 {PRIORITY_MAX} 之间')
    return value


def set_account_priority(filename: str, priority: object,
                         auth_dir: Path | None = None) -> dict:
    """只更新账号优先级（顶层 priority），保留凭据与其他字段；0 表示清除键。

    写入沿用账号文件的原子替换与共享锁：加锁后重读，替换前核对文件快照，
    避免覆盖并发续期或其它设置写入。范围校验只在这里做（服务层唯一口径）。
    """
    from .tencent import AuthFileChangedError, _atomic_write_json, _check_auth_snapshot

    value = _validate_priority(priority)
    path = _safe_file(filename, auth_dir)
    original_identity = None
    with _account_edit_lock(path):
        for _ in range(3):
            before = path.lstat()
            if not S_ISREG(before.st_mode):
                raise ValueError('账号必须是普通文件，不能是符号链接')
            try:
                raw = _read_account_json(path)
            except (ValueError, RecursionError) as exc:
                raise ValueError('账号文件格式异常') from exc
            identity = _account_edit_identity(raw)
            if original_identity is not None and identity != original_identity:
                raise AuthFileChangedError('账号文件已更换，请刷新列表后重试')
            original_identity = identity
            if value == 0:
                changed = 'priority' in raw
                raw.pop('priority', None)
            else:
                changed = type(raw.get('priority')) is not int or raw.get('priority') != value
                raw['priority'] = value
            try:
                if changed:
                    _atomic_write_json(path, raw, expected=before)
                else:
                    _check_auth_snapshot(path, before)
            except AuthFileChangedError:
                continue
            return {'file': path.name, 'uid': identity[0], 'priority': value,
                    'changed': changed}
    raise AuthFileChangedError('账号文件正在被频繁更新，请稍后重试')


def save_account_priorities(entries: list[dict], auth_dir: Path | None = None) -> list[dict]:
    """批量保存账号路由编排结果。逐账号原子写，单条失败不中断整批，返回每条回执。"""
    if not isinstance(entries, list) or not entries:
        raise ValueError('items 必须是非空数组')
    base = auth_dir or config.AUTH_DIR
    results: list[dict] = []
    for entry in entries:
        filename = str((entry or {}).get('file') or '').strip() if isinstance(entry, dict) else ''
        try:
            if not filename:
                raise ValueError('缺少账号文件名')
            if not isinstance(entry, dict):
                raise ValueError('items 条目必须是对象')
            value = _validate_priority(entry.get('priority'))
            written = set_account_priority(filename, value, base)
            results.append({'ok': True, 'file': written['file'], 'uid': written['uid'],
                            'priority': value})
        except (ValueError, FileNotFoundError, OSError) as exc:
            results.append({'ok': False, 'file': filename, 'error': err_text(exc)})
    return results


def _check_duplicate_uid(path: Path, uid: str) -> None:
    """同一分组不能给有活动副本的 UID 启用保护，否则另一份文件可能绕过限制。"""
    for other in path.parent.glob('workbuddy*.json'):
        if other == path:
            continue
        try:
            raw = _read_account_json(other)
        except (OSError, ValueError, RecursionError):
            continue
        acct = raw.get('account', raw) or {}
        if str(acct.get('uid') or '').strip() == uid:
            raise CreditReserveConflict(CREDIT_RESERVE_CONFLICT)


def set_account_credit_reserve(filename: str, credit_reserve: object,
                               auth_dir: Path | None = None, *, expected_uid: str | None = None) -> dict:
    """只改顶层余额保留值。0 清除，未变化时不重写账号文件（#599）。"""
    from .tencent import AuthFileChangedError, _atomic_write_json, _check_auth_snapshot

    value = validate_credit_reserve(credit_reserve)
    if expected_uid is not None and (not isinstance(expected_uid, str) or not expected_uid.strip()):
        raise ValueError('expected_uid 必须是非空字符串')
    path = _safe_file(filename, auth_dir)
    original_identity = None
    with _account_edit_lock(path):
        # 老版本上游和手工脚本可能不使用共享锁，仍需在替换前复核文件快照。
        for _ in range(3):
            before = path.lstat()
            if not S_ISREG(before.st_mode):
                raise ValueError('账号必须是普通文件，不能是符号链接')
            try:
                raw = _read_account_json(path)
            except (ValueError, RecursionError) as exc:
                raise ValueError('账号文件格式异常') from exc
            # 换令牌可以重试；同名文件已换绑到另一账号时不能把旧设置写给新用户。
            identity = _account_edit_identity(raw)
            uid = identity[0]
            if ((expected_uid is not None and expected_uid != uid)
                    or (original_identity is not None and identity != original_identity)):
                raise AuthFileChangedError('账号文件已更换，请刷新列表后重试')
            original_identity = identity
            current = raw.get('credit_reserve')
            if value:
                if uid:
                    _check_duplicate_uid(path, uid)
                # true、1.0 在 Python 中都等于 1，显式保存要能修复这类手写错误。
                changed = type(current) is not int or current != value
                raw['credit_reserve'] = value
            else:
                changed = 'credit_reserve' in raw
                raw.pop('credit_reserve', None)
            try:
                if changed:
                    _atomic_write_json(path, raw, expected=before)
                else:
                    _check_auth_snapshot(path, before)
            except AuthFileChangedError:
                continue
            return {'file': filename, 'credit_reserve': value, 'changed': changed}
    raise AuthFileChangedError('账号文件正在被其他进程更新')


def set_account_skip_tasks(filename: str = '', enabled: bool = True,
                           auth_dir: Path | None = None,
                           uid: str = '') -> dict:
    """设置 / 清除账号级「不参与定时任务」开关（issue #437）。

    写入上游 auth 文件顶层 `skip_tasks`（JSON bool）。语义：
      · true  = 自动签到和成长活动跳过该账号，不更改转发和令牌续期设置；
      · false = 删除该键（缺省 = 参与，与老文件逐字一致）。

    为什么写上游文件而不是本端库：任务挑选发生在上游进程里，它读的是 auth 文件；
    只存本端库的话上游根本看不到（同权重 / 出口线路的机制）。

    读取—修改—原子写全程加锁：只动 `skip_tasks` 一个键，**其余字段
    与未知键原样保留**（device_token / proxy / weight / realm 等都不能丢）。
    文件可以是 `.json` 或面板停用后的 `.json.disabled`；也可只给 uid，由
    `find_auth_file_for_uid` 找到该账号现有的那份文件。
    """
    from .tencent import AuthFileChangedError, _atomic_write_json, _check_auth_snapshot, find_auth_file_for_uid

    if not isinstance(enabled, bool):
        raise ValueError('enabled 必须是布尔值')
    base = auth_dir or config.AUTH_DIR
    name = str(filename or '').strip()
    wanted_uid = str(uid or '').strip()
    if name:
        path = _safe_file(name, base)
    elif wanted_uid:
        found = find_auth_file_for_uid(wanted_uid, base)
        if found is None:
            raise FileNotFoundError(f'账号不存在：{wanted_uid}')
        path = found
    else:
        raise ValueError('必须提供 file 或 uid')
    original_identity = None
    with _account_edit_lock(path):
        for _ in range(3):
            before = path.lstat()
            raw = _read_account_json(path)
            identity = _account_edit_identity(raw)
            if ((not name and identity[0] != wanted_uid)
                    or (original_identity is not None and identity != original_identity)):
                raise AuthFileChangedError('账号文件已更换，请刷新列表后重试')
            original_identity = identity
            current = raw.get('skip_tasks') is True
            changed = current != enabled
            if enabled:
                raw['skip_tasks'] = True
            else:
                raw.pop('skip_tasks', None)
            try:
                if changed:
                    _atomic_write_json(path, raw, expected=before)
                else:
                    _check_auth_snapshot(path, before)
            except AuthFileChangedError:
                continue
            break
        else:
            raise AuthFileChangedError('账号文件正在被频繁更新，请稍后重试')
    return {
        'file': path.name,
        'uid': identity[0],
        'skip_tasks': enabled,
        'changed': changed,
    }


def task_account_files(auth_dir: Path | None = None) -> list[str]:
    """参与本端定时任务的账号文件名（剔除 skip_tasks 与面板停用）。

    供 taskrun（claim / full 脚本）在「ALL」时构造显式账号列表：上游脚本只会
    按文件名逐个加载，自己不认 skip_tasks。面板停用的账号（`.json.disabled`）
    本来就不在上游池里，一并排除。
    """
    return [str(a.get('file') or '') for a in list_auth_accounts(auth_dir)
            if not a.get('skip_tasks') and not a.get('disabled_by_panel')
            and str(a.get('file') or '').strip()]


def _jwt_times(access_token: str) -> tuple[int, int] | None:
    """从 accessToken（JWT）里读出 (iat, exp)。解不出返回 None。

    纯本地 base64 解码，不发网络请求；仅用于展示，绝不参与鉴权判断。
    """
    try:
        parts = (access_token or '').split('.')
        if len(parts) < 2:
            return None
        payload = parts[1]
        payload += '=' * (-len(payload) % 4)  # 补齐 base64url padding
        data = json.loads(base64.urlsafe_b64decode(payload))
        iat = int(data.get('iat') or 0)
        exp = int(data.get('exp') or 0)
        if iat > 0 and exp > iat:
            return iat, exp
    except Exception:  # noqa: BLE001
        return None
    return None


def token_ttl_seconds(access_token: str) -> int | None:
    """该令牌签发的总时长（exp - iat），单位秒。

    用途：界面上的「有效期进度条」需要一个「满格 = 多久」的基准。
    auth 文件里只有 expiresAt，没有签发起始时间，光看文件算不出比例；
    而 JWT 载荷里同时有 iat 与 exp，且只是本地解码、不发网络请求。

    为什么不另存一份 expiresIn：JWT 的 exp - iat 就是该令牌自身的真实寿命，
    且随令牌一起走——刷新换发新令牌时它自动更新，也不会被上游写回时丢掉。
    另存字段反而可能与令牌不一致或过期。

    纯展示用途：解不出来就返回 None，调用方回退到保守的默认窗口，
    绝不影响任何鉴权判断。
    """
    times = _jwt_times(access_token)
    return times[1] - times[0] if times else None


def token_issued_at(access_token: str) -> int | None:
    """令牌签发时间（JWT iat，Unix 秒）。解不出返回 None。

    为什么有用：界面显示的「有效期」是**剩余时间**，刷新会把它重新拉满，
    因此单看剩余天数分不清一个账号是「刚被保活续期」还是「从没刷新过、
    一直用着当初扫码签发的长令牌」。后者才是保活没覆盖到、到期会掉线的
    隐患账号。刷新会换发新令牌，故 iat 近似等于「最近一次刷新时间」。
    """
    times = _jwt_times(access_token)
    return times[0] if times else None


# 「登录态失效」集合的短缓存：列表页每个账号都会用到它，而它存在 settings 表里；
# 不缓存就是一次列表请求读一次库。30 秒与其它状态缓存同量级，置位/清除的延迟
# 对用户不可感知。
_SESSION_DEAD_CACHE: dict = {'at': 0.0, 'set': set()}
_RELOGIN_REASON = '登录态失效（连续被上游拒绝），请检查令牌或重新登录'
_REALM_REASON = '账号版本不可用，请检查版本开关与账号域名'


def _session_dead_cached(auth_dir: str | Path | None = None) -> set[str]:
    from .credits import session_dead_uids, session_scope
    scope = session_scope(auth_dir)
    now = time.time()
    if (_SESSION_DEAD_CACHE.get('scope', scope) != scope
            or not 0 <= now - float(_SESSION_DEAD_CACHE['at']) <= 30):
        try:
            dead = session_dead_uids(auth_dir)
        except Exception:  # noqa: BLE001
            dead = set()
        # 空集仍可缓存。另一进程完成续期时不会触发本进程的失效通知，
        # 有告警时下次合并须重新核验对应账号的当前凭证。
        _SESSION_DEAD_CACHE.update(at=0.0 if dead else now, scope=scope, set=dead)
        return dead
    return _SESSION_DEAD_CACHE['set']  # type: ignore[return-value]


def invalidate_session_dead_cache() -> None:
    """让「登录态失效」短缓存立刻失效。

    置位 / 清除标记后调用：否则列表页在 30 秒内仍会拿旧集合，用户刚重登或
    刷新 Token 成功却还看到「需重登」（issue #546）。
    """
    _SESSION_DEAD_CACHE.update({'at': 0.0, 'set': set()})


def account_revision(path: Path) -> str:
    """只比较本次文件的元数据，避免将凭证摘要或实际文件位置交给浏览器。"""
    try:
        stat = path.lstat()
    except OSError:
        return ''
    if not S_ISREG(stat.st_mode):
        return ''
    identity = (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)
    return hashlib.blake2s(str(identity).encode('ascii'), digest_size=12).hexdigest()


def list_auth_accounts(auth_dir: Path | None = None) -> list[dict]:
    """读取 auths/ 目录下的本地账号（与 /status 的运行时状态互补）。

    auth_dir 非空时读该**分组**的账号目录（多分组 / 账号池，见 upstreamsvc）；
    缺省读 config.AUTH_DIR —— 存量行为不变。

    同时收上游**加载不到**的两类文件，否则它们会在面板上「凭空消失」：
      · `workbuddy*.json.disabled` —— 本面板「临时禁用」改名的产物（见
        `set_account_disabled`）。用户禁用的账号必须仍然看得见、并且能再启用，
        否则「禁用」在使用体验上等同于「删除」。
    """
    out: list[dict] = []
    base = auth_dir or config.AUTH_DIR
    if not base.is_dir():
        return out
    now = time.time()
    # 上游只加载 workbuddy*.json；我们额外收 .disabled，以便展示与恢复
    files = sorted(base.glob('workbuddy*.json'))
    files += sorted(base.glob('workbuddy*.json.disabled'))
    for path in files:
        try:
            revision = account_revision(path)
            raw = _read_account_json(path)
        except Exception:
            continue
        # 兼容上游旧版扁平账号，列表需按同一个 uid 显示该文件的保留值和池状态。
        acct = raw.get('account', raw) or {}
        auth = raw.get('auth', raw) or {}
        exp = account_expiry(auth.get('expiresAt') or raw.get('expiresAt') or raw.get('expires_at'))
        token = str(auth.get('accessToken') or raw.get('accessToken') or raw.get('access_token') or '')
        refreshed = account_expiry(raw.get('refresh_succeeded_at'))
        realm = _realm.stored_realm(raw)
        unavailable = _realm.routable_realm(raw) is None
        enterprise = acct.get('enterpriseId') or raw.get('enterpriseId') or raw.get('enterprise_id') or ''

        # 上游 `Parse` 明确拒绝的情形：accessToken 为空时直接返回
        # `parse_error: missing accessToken`，`LoadDir` 随即静默跳过该文件
        # —— 它**不在账号池里，永远选不中**。这里如实标出原因，前端据此
        # 显示「未加载」而不是「在线」（否则会出现面板全绿、调用却报
        # 「没有健康账号」的矛盾）。判据与上游一致：只判去空白后是否为空。
        invalid_reason = ''
        if not token.strip():
            invalid_reason = '缺少 accessToken'
        try:
            credit_reserve = validate_credit_reserve(raw.get('credit_reserve', 0))
        except ValueError as exc:
            # 坏值只影响本账号。消费准入直接校验文件值，不能使用列表展示的占位 0。
            credit_reserve = 0
            invalid_reason = invalid_reason or str(exc)

        # 总时长优先用 JWT 自身的 iat→exp，其次用两端写回的实际续期时间。
        # 两者都无时才按文件修改时间推算。上游刷新 token 后会原子写回该文件，因此 mtime
        # 近似等于「最近一次写入/刷新」时刻，于是 exp - mtime ≈ 本次有效期。
        # 这比原来那种「解不出就假定 60 天」的猜测更贴近真实：一个 7 天的
        # 令牌若按 60 天算，进度条只会显示 12%，看着像快过期，属于误报。
        ttl = token_ttl_seconds(token)
        issued = token_issued_at(token)
        try:
            mtime = int(path.stat().st_mtime)
        except OSError:
            mtime = 0
        inferred = refreshed if 0 < refreshed <= now and refreshed < exp else mtime
        if ttl is None and exp > inferred > 0:
            ttl = exp - inferred
        if issued is None and 0 < inferred < exp:
            issued = inferred

        out.append(
            {
                'file': path.name,
                'account_revision': revision,
                'proxy': str(raw.get('proxy') or ''),
                # 会话名：旧版线路地址里的 `{account}` 靠它认出口 IP（界面不展示）。
                # 旧的 proxy_pool（一个账号挂多条线路）已废弃，不再透传。
                'proxy_session': str(raw.get('proxy_session') or ''),
                'uid': str(acct.get('uid') or raw.get('uid') or ''),
                'nickname': str(acct.get('nickname') or '未命名'),
                'enterprise_id': enterprise,
                'expires_at': exp,
                'refresh_succeeded_at': refreshed,
                # expiresAt=0 is an unknown expiry, not an already expired token.
                'is_expired': exp > 0 and now >= exp,
                'remain_seconds': max(0, int(exp - now)),
                # 该令牌签发的总时长（供进度条按真实比例展示），解不出为 None
                'ttl_seconds': ttl,
                # 令牌签发时间 ≈ 最近一次刷新时间（刷新会换发新令牌），解不出为 None
                'issued_at': issued,
                # 账号所属版本（cn / global）。上游据此路由到不同上游，
                # 管理端据此做视图过滤与端点分派；存量文件无 realm 字段时
                # 按 domain 回退，domain 也为空则判 cn（行为与升级前一致）
                'realm': realm,
                'realm_unavailable': unavailable,
                'domain': str(auth.get('domain') or raw.get('domain') or ''),
                # 手写权重（issue #187）：0 = 未设置（上游按 1.0 处理）。
                # 原样给出，不做钳制——界面要按文件里的真实值回显，
                # 钳制与默认值只在选号时生效（上游 auth.PickWeight）。
                'weight': _weight_of(raw),
                'priority': _priority_of(raw),
                'credit_reserve': credit_reserve,
                # 账号级 skip_tasks（#437）只跳过自动签到和成长活动，
                # 不改变账号是否参与转发，也不会关闭令牌续期。
                # 只认 JSON true：字符串/数字等非法值不算开启（上游 Parse 也不会认）。
                'skip_tasks': raw.get('skip_tasks') is True,
                # 该账号是否支持签到：CN 与 global 个人账号都支持（国际版每日签到见
                # 2026-12-16 抓包）；企业账号（enterpriseId 非空）没有个人成长体系：
                # 签到端点恒返回 400 code=10001「企业账号不支持该操作」（实测 2026-10-18）。
                # 这里把企业账号置 False，面板不渲染签到按钮、定时任务也不发起请求。
                'checkin_supported': not unavailable and not str(enterprise).strip() and supports_checkin(realm),
                'source': 'file',
                # 已知上游不会加载该文件时的原因（空 = 没发现明显问题）。
                # 只标记上游 Parse 明确拒绝的空令牌、非法余额保留值；其余情况（例如文件
                # 能读但我们没解析出 uid）不臆测原因，交给 in_pool 如实反映。
                'invalid_reason': invalid_reason or (_REALM_REASON if unavailable else ''),
                **({'invalid_reason_code': 'realm_unavailable'} if unavailable and not invalid_reason else {}),
                # 本面板的「临时禁用」标记（文件名带 .disabled 后缀）。
                # 与上游的 disabled 是两回事：那个是上游按错误分类自动禁的，
                # 这个是运维手动停用的，解除方式也不同（见 set_account_disabled）。
                'disabled_by_panel': path.name.endswith('.disabled'),
            }
        )
    conflicts = conflicted_uids(out)
    for row in out:
        if not row['disabled_by_panel'] and row['uid'].strip() in conflicts:
            row['credit_reserve_conflict'] = True
            row['invalid_reason'] = CREDIT_RESERVE_CONFLICT
    return out


def gateway_billing_scope(uid: str, realm: str, enterprise_id: str) -> str:
    """对齐网关 json.Marshal 的计费归属摘要，包括 HTML 与 Unicode 分隔符转义。"""
    identity = json.dumps([uid, realm, enterprise_id], ensure_ascii=False, separators=(',', ':'))
    identity = (identity.replace('&', r'\u0026').replace('<', r'\u003c').replace('>', r'\u003e')
                .replace('\u2028', r'\u2028').replace('\u2029', r'\u2029'))
    try:
        return hashlib.sha256(identity.encode()).hexdigest()
    except UnicodeEncodeError:
        return ''


class LocalPoolAccount(dict):
    """本地固定接单只向选中的文件合并状态。来源留在进程内，不写入 /status 响应。"""
    __slots__ = ('_source',)

    def __init__(self, row: dict, acct: dict):
        super().__init__(row)
        self._source = (acct['file'], acct.get('enterprise_id') or '')

    def matches(self, acct: dict) -> bool:
        # 兼容只按 UID 查询认证原因的调用。文件列表一定带 file，企业标识按加载时规范化。
        filename, enterprise = self._source
        return (('file' not in acct or acct['file'] == filename)
                and ('enterprise_id' not in acct or str(acct['enterprise_id'] or '').strip() == enterprise))


def merge_pool_status(accounts: list[dict], status: dict,
                      auth_dir: str | Path | None = None, *,
                      session_dead: set[str] | None = None) -> list[dict]:
    """把 /status 的运行时状态合并进账号列表（含积分余额）。

    credits：账号当前可花费积分余额，由上游聚合所有套餐的
    CycleCapacityRemain 得出（见 upstream.UserResource）。

    **in_pool 标记**：该账号是否出现在上游的账号池（`/status.accounts`）里。

    为什么要这个标记：我们读的是 auths/ 目录下的**文件**，上游读的才是**池**。
    两者并不总是一致——上游 `LoadDir` 对解析失败的 auth 文件**静默跳过**
    （`Parse` 在 accessToken 为空时直接报错），那个文件因此不在池里、永远选不中。
    而我们此前照样把它列出来，且因为 `/status` 里没有它，cooling / disabled
    等字段全是 None，前端兜底分支就显示成「● 在线」——**面板全绿、调用却报
    「没有健康账号」**，用户完全无从下手（这正是用户报的现象）。

    `invalid_reason` 用于我们已经能确定「上游不会加载它」的情形，把原因写出来，
    而不是让用户自己去猜文件哪里不对。
    """
    pool: dict[str, dict[str, dict]] = {}
    ambiguous = (status or {}).get('ambiguous_uids')
    conflicts = {uid for uid in ambiguous if isinstance(uid, str)} if isinstance(ambiguous, list) else set()
    for item in (status or {}).get('accounts') or []:
        if isinstance(item, dict) and item.get('uid'):
            uid = str(item['uid'])
            realm = str(item.get('realm') or '').strip()
            versions = pool.setdefault(uid, {})
            if realm in versions:
                conflicts.add(uid)
            versions[realm] = item

    # 有些旧网关只给 UID。目录里有多个版本或企业时，不应把这条状态分给所有人。
    owners: dict[str, set[tuple[str, str]]] = {}
    matches: dict[tuple[str, str], int] = {}
    for row in accounts:
        owners.setdefault(row['uid'], set()).add((
            row.get('realm') or 'cn', str(row.get('enterprise_id') or '')))
        if not row.get('disabled_by_panel'):
            matches[(row['uid'], row.get('realm') or 'cn')] = 0

    # 先按网关明确给出的文件、企业和登录时间筛选。剩余多个活动副本仍匹配同一行时，
    # 不能把一个成员当成多次入池，也不能按文件名顺序选一个来显示其余额。
    candidates = []
    for a in accounts:
        uid = a['uid']
        versions = pool.get(uid, {})
        identity = (uid, a.get('realm') or 'cn')
        p = versions.get(identity[1])
        if not p and len(versions) == 1 and len(owners[uid]) == 1:
            p = versions.get('')
        conflict = (uid in conflicts or (bool(versions) and not p)
                    or (isinstance(p, LocalPoolAccount) and not p.matches(a))
                    or (p is not None and 'enterprise_id' in p
                        and str(p.get('enterprise_id') or '') != str(a.get('enterprise_id') or '')))
        if (p and 'refresh_succeeded_at' in p and 'refresh_succeeded_at' in a
                and p['refresh_succeeded_at'] != a['refresh_succeeded_at']):
            # 网关仍在热加载，暂时不能把上一次登录的拒绝或余额归给新凭证。
            p = None
        if a.get('disabled_by_panel') and identity in matches:
            p = None
        if p and not conflict and not a.get('disabled_by_panel'):
            matches[identity] += 1
        candidates.append((a, identity, p, conflict))

    from .credits import billing_restricted, session_scope
    # 要实际发送请求的批次可传刚核对过凭证代次的记录，不复用列表展示的短缓存。
    dead = _session_dead_cached(auth_dir) if session_dead is None else session_dead
    owner = session_scope(auth_dir)
    inactive_auth = (status or {}).get('inactive_auth')
    for a, identity, p, conflict in candidates:
        uid = a['uid']
        a.pop('checkin_at', None)
        if conflict or (p and matches.get(identity, 0) > 1):
            a.update(in_pool=False, needs_relogin=False, checkin_supported=False, credits=None,
                     invalid_reason_code='ambiguous_identity',
                     invalid_reason='同一账号的版本、企业或启停文件冲突，请核对分组内的重复文件')
            for field in ('auth_status', 'manual_disabled', 'disabled', 'disabled_reason', 'cooling',
                          'cool_reason', 'cool_remaining_sec', 'refresh_risk', 'active_credit_reserve'):
                a.pop(field, None)
            continue
        paused_file = a.get('disabled_by_panel') is True
        a['in_pool'] = p is not None and not paused_file
        # 面板先读本地文件，上游重启后可能才读到新的开关。任一端尚未放行时都不能
        # 使用该凭证。这里不改停用、冷却或登录失败记录，恢复时重新合并。
        was_unavailable = a.get('realm_unavailable') is True
        unavailable = _realm.routable_realm(a) is None or bool(p and p.get('realm_unavailable') is True)
        a['realm_unavailable'] = unavailable
        if a.get('invalid_reason_code') == 'realm_unavailable':
            a.pop('invalid_reason_code')
            if a.get('invalid_reason') == _REALM_REASON:
                a['invalid_reason'] = ''
        if was_unavailable and not unavailable:
            a['checkin_supported'] = (not str(a.get('enterprise_id') or '').strip()
                                      and supports_checkin(a.get('realm', 'cn')))
        # 配置值与上游已加载的值分开显示。旧版上游未回报时不能猜成 0。
        a.pop('active_credit_reserve', None)
        if p and not paused_file and 'credit_reserve' in p:
            try:
                a['active_credit_reserve'] = validate_credit_reserve(p['credit_reserve'])
            except ValueError:
                pass
        # 登录态失效（issue #490）：单独给一个布尔字段，前端据此渲染「需重登」。
        # 不能只塞中文 invalid_reason —— 前端原来只在「未加载」分支用它，
        # 池内账号看到的是「在线」+ 积分空白的误导组合。
        # 上游的系统禁用与本地余额告警各自恢复。明确的账号限制不能靠重登解决。
        if a.get('needs_relogin') and a.get('invalid_reason') == _RELOGIN_REASON:
            a['invalid_reason'] = ''
        a.pop('auth_status', None)
        inactive = (inactive_auth.get(a['uid']) if uid not in pool and paused_file
                    and isinstance(inactive_auth, dict) else None)
        if isinstance(inactive, str) and inactive in AUTH_REASONS:
            a['auth_status'] = inactive
            a['disabled'] = inactive in ('token_revoked', 'account_restricted')
            a['disabled_reason'] = AUTH_REASONS[inactive] if a['disabled'] else ''
            a['credits'] = None
        restricted = (bool(p and is_account_banned(p)) or inactive == 'account_restricted'
                      or billing_restricted(a, auth_dir, owner=owner))
        if restricted:
            a['auth_status'] = 'account_restricted'
            a['credits'] = None
        elif p and (p.get('disabled') is True or p.get('cooling') is True):
            # 独立分组可用短暂冷却表示鉴权失败。冷却到期后不能继续展示旧原因。
            field = 'disabled_reason' if p.get('disabled') is True else 'cool_reason'
            kind = _AUTH_BY_REASON.get(str(p.get(field) or '').strip().lower())
            if kind:
                a['auth_status'] = kind
        a['needs_relogin'] = not unavailable and not restricted and len(owners[uid]) == 1 and uid in dead
        if unavailable:
            a['checkin_supported'] = False
            a['credits'] = None
            if not a.get('invalid_reason'):
                a['invalid_reason'] = _REALM_REASON
                a['invalid_reason_code'] = 'realm_unavailable'
        if a['needs_relogin']:
            a['credits'] = None
            if not a.get('invalid_reason'):
                a['invalid_reason'] = _RELOGIN_REASON
        if paused_file:
            # 改名与热加载之间仍可能收到旧行。明确的认证失败和保护性暂停仍须阻止单号签到，
            # 但不能把旧余额、冷却或请求计数作为停用文件的运行状态。
            a['credits'] = None
            if p:
                a['disabled'] = p.get('disabled') is True
                a['disabled_reason'] = str(p.get('disabled_reason') or '') if a['disabled'] else ''
                a['refresh_risk'] = p.get('refresh_risk')
            p = None
        if not p:
            # 上游未返回该账号：可能刚添加尚未重载，也可能上游根本没加载成功。
            # 保持其余字段为 None（前端据此单独展示，而不是当成「在线」）。
            a.setdefault('credits', None)
            # 本面板**主动禁用**的账号必然不在池里（改名后上游不再加载它）——
            # 这是预期行为，不是故障。把原因写清楚，否则界面会按「上游没加载它」
            # 报成「账号文件可能有问题」，用户看到自己刚禁用的账号被标成疑似损坏，
            # 反而要去查文件（实测会在界面上产生这种误导）。
            if a.get('disabled_by_panel') and not a.get('invalid_reason'):
                a['invalid_reason'] = '已在本面板临时禁用（不会被上游加载）'
                # #581 这条是未入池的展示说明，不代表凭证失效。单次签到不能
                # 靠匹配上面的文案放行，也不能忽略已有的真实错误。
                a['invalid_reason_code'] = 'panel_disabled'
            continue
        # 仅接收完整网关快照中与本地计费归属一致的签到回执。旧版只发 uid 的状态、
        # 同 uid 的其他企业和热加载中的旧登录均不能让本轮跳过签到。
        checked = p.get('checkin_at')
        refreshed = p.get('refresh_succeeded_at', 0)
        receipt_scope = p.get('checkin_scope')
        if (type(checked) is int and checked > 0 and status.get('connected') is True
                and not status.get('status_error') and not unavailable
                and p.get('realm') == identity[1] and identity[1] in ('cn', 'global')
                and receipt_scope
                and receipt_scope == gateway_billing_scope(uid, identity[1], str(a.get('enterprise_id') or ''))
                and type(refreshed) is int and refreshed == a.get('refresh_succeeded_at', refreshed)):
            a['checkin_at'] = checked
            # 单号请求先合并状态、再重读文件，保留代次供实际发送前核对。
            a.setdefault('refresh_succeeded_at', refreshed)
        credits = p.get('credits')
        # 登录态失效时上游那份 credits 也是旧快照，不能覆盖掉上面刚置的空值。
        if a.get('auth_status') or unavailable:
            a['credits'] = None
        elif not a['needs_relogin']:
            # 部分网关保留小数。快照与实时账单只在金额完全相同时才可共用明细。
            a['credits'] = credits if (
                type(credits) in (int, float) and 0 <= credits <= 2**53 - 1 and math.isfinite(credits)
            ) else None
        a['cooling'] = bool(p.get('cooling'))
        # 冷却剩余秒数：上游状态机给的是权威值（可能是它解析出的「上游重置时刻」，
        # 也可能是无时间文案时的有界退避）。展示出来，用户就知道还要等多久，
        # 而不是只看到一个「冷却中」干等。
        _remain = p.get('cool_remaining_sec')
        a['cool_remaining_sec'] = int(_remain) if isinstance(_remain, (int, float)) and _remain > 0 else None
        # 被限流的模型清单（上游 issue #36 的限额台账）：多模型限流时，
        # 账号级 until 不等于各模型各自的恢复时刻，需分别展示。
        # 只透传列表形态（前端直接 .map()）；异常类型归空列表，避免整页崩掉。
        _rl = p.get('rate_limited_models')
        a['rate_limited_models'] = _rl if isinstance(_rl, list) else []
        a['disabled'] = bool(p.get('disabled'))
        # 运维手动停用（上游 issue #138/#118，本面板 issue #45）。与 `disabled`
        # **并列独立**：那个是上游按错误分类自动禁的（包括上游账号封禁），
        # 这个是运维主动摘的，前者可 revive、后者该 enable。上游对叠加态
        # 两个字段分别透出，我们照搬，前端才能把「系统判定坏了」与
        # 「我主动摘的」分开说——合并成一个字段会互相覆盖（上游注释的原话）。
        a['refresh_risk'] = p.get('refresh_risk')
        a['manual_disabled'] = bool(p.get('manual_disabled'))
        a['manual_reason'] = str(p.get('manual_reason') or '')
        # request illegal 表示上游账号封禁，重登无法解封；14017 只软冷却。
        a['disabled_reason'] = str(p.get('disabled_reason') or '')
        a['success_count'] = p.get('success_count')
        a['in_flight'] = p.get('in_flight')
        a['breaker_fails'] = p.get('breaker_fails')
        # 连败降权（上游 issue #114）：连续 N 次「不罚号的失败」后把账号临时移出池
        # （默认阈值 5、降权 10 分钟）。**上游把它计入 cooling**（其 entry.healthy()
        # 的三个截止是或门），所以我们这边必须单独透出，否则「冷却中」里混着两类
        # 原因完全不同的情况：限流退避（等一会儿就好）与连败降权（说明这个号在
        # 持续失败）。只显示「冷却中」时用户无从判断该等还是该处理（实测反馈：
        # 「降权统计这里根本不统计」）。
        #
        # degrade_until 是 Go 的 *time.Time + omitempty：未降权时**整个键都不出现**
        # （指针 nil 才真能被省略，非指针 time.Time 会序列化成 0001-01-01 假真值，
        # 见下面 last_success 的注释），故缺省值按 None 处理即可。
        #
        # 用 isinstance 而不是 `or None`：后者只挡假值，`123` 这类非字符串会被原样
        # 送到前端，而前端要 Date.parse 它。类型不符一律归 None（前端据此当「未降权」
        # 处理，最坏是少显示一个徽章，不会把整页弄崩）。
        _du = p.get('degrade_until')
        a['degrade_until'] = _du if isinstance(_du, str) and _du else None
        _cf = p.get('consecutive_fails')
        a['consecutive_fails'] = _cf if isinstance(_cf, int) and not isinstance(_cf, bool) else None
        a['last_success'] = p.get('last_success')
        # 累计错误数与最后一次错误时刻。为什么要透出：上游对**未命中它那几条
        # 规则**的 4xx（例如被 WAF 拦下的 403）只「换号不罚」——不冷却、不熔断、
        # 不禁用（见其 applyErrorPolicy 的 default 分支）。于是这种账号在面板上
        # 一直显示「正常」，却每次请求都失败、持续几小时。用户报的正是这个
        # （issue #14 第二点）。有了这两个数，界面才能把「一直失败但状态正常」
        # 标出来，用户才知道该重新登录或删掉它。
        a['err_total'] = p.get('err_total')
        a['last_err'] = p.get('last_err')
    return accounts


# 「临时禁用」的文件名标记：加在 `.json` 之后，于是**不再匹配上游的
# `workbuddy*.json` glob**，上游重启后就不会加载它——这是不修改上游代码
# 就能真正停用某个账号的唯一办法（见 set_account_disabled 的说明）。
DISABLED_SUFFIX = '.disabled'
# 兼容旧引用（本文件内部原先叫 _DISABLED_SUFFIX）
_DISABLED_SUFFIX = DISABLED_SUFFIX


def _account_paths(filename: str, directory: Path) -> tuple[Path, Path]:
    target = _safe_file(filename, directory)
    active = target.with_name(target.name.removesuffix(DISABLED_SUFFIX))
    return active, active.with_name(active.name + DISABLED_SUFFIX)


def _account_metadata(path: Path) -> dict:
    # 损坏的凭证也允许管理员移走或删除。读不出 uid 时不清理别的账号的缓存。
    try:
        return _read_account_json(path)
    except (ValueError, OSError, RecursionError):
        return {}


def delete_auth_account_uid(filename: str, auth_dir: Path | None = None) -> str | None:
    """只删除指定形态，返回被删账号的 uid。文件不存在返回 None，坏文件返回空串。"""
    target = _safe_file(filename, auth_dir)
    # 不为不存在的账号创建持久锁文件。加锁后必须重新核对文件和归属。
    if not _account_exists(target):
        return None
    with account_mutation_lock(target):
        if not _account_exists(target):
            return None
        raw = _account_metadata(target)
        uid = str((raw.get('account') or {}).get('uid') or raw.get('uid') or '')
        target.unlink()
        return uid


def delete_auth_account(filename: str, auth_dir: Path | None = None) -> bool:
    return delete_auth_account_uid(filename, auth_dir) is not None


def move_auth_account(filename: str, src_dir: Path, dst_dir: Path) -> tuple[str, dict]:
    """在两个目录的续期锁内选择实际形态并移动，目标的两种文件名均不能覆盖。"""
    sources = _account_paths(filename, src_dir)
    targets = _account_paths(filename, dst_dir)
    if not any(_account_exists(path) for path in sources):
        raise FileNotFoundError('账号文件不存在')
    dst_dir.mkdir(parents=True, exist_ok=True)
    if src_dir.samefile(dst_dir):
        raise FileExistsError('两个分组使用同一账号目录，无需移动')
    with account_mutation_lock(*sources, *targets):
        present = [path for path in sources if _account_exists(path)]
        if not present:
            raise FileNotFoundError('账号文件不存在')
        if len(present) > 1:
            raise FileExistsError('同名的启用和停用文件同时存在，请先核对账号文件')
        for path in targets:
            if os.path.lexists(path):
                raise FileExistsError(f'目标分组里已有同名文件 {path.name}，请先核对，避免覆盖凭据')
        source = present[0]
        destination = dst_dir / source.name
        shutil.move(str(source), str(destination))
        return destination.name, _account_metadata(destination)


def read_account_file_any(filename: str, auth_dir: Path | None = None) -> dict:
    """读账号文件，`workbuddy-x.json` 与 `workbuddy-x.json.disabled` **两种形态都试**。

    为什么需要：调用方手里的文件名可能与磁盘上的形态不一致——界面在「停用」
    之后仍然持有旧名字（心跳刷新前），或反过来用户刚停用就点了启用。只按
    传进来的名字读会 FileNotFoundError，于是 uid 解析不出来，依赖 uid 的
    路径（上游状态位）就被静默跳过，功能看着「没生效」。

    两种形态都不存在时抛最后一个异常（FileNotFoundError），语义与
    `read_account_file` 一致。
    """
    candidates = [filename]
    if filename.endswith(DISABLED_SUFFIX):
        candidates.append(filename[: -len(DISABLED_SUFFIX)])
    else:
        candidates.append(filename + DISABLED_SUFFIX)
    last: FileNotFoundError | None = None
    for name in candidates:
        try:
            return read_account_file(name, auth_dir)
        except FileNotFoundError as exc:
            last = exc
    assert last is not None          # 至少两个候选，循环必然执行过
    raise last


def set_account_disabled(filename: str, disabled: bool,
                         auth_dir: Path | None = None) -> dict:
    """临时禁用 / 启用一个账号（改名实现）。返回 {file, disabled, ...}。

    实现原理
    --------
    上游 `auth.LoadAuthFiles` 与面板本地分组都只收集 `workbuddy*.json`，改名成
    `workbuddy-xxx.json.disabled` 就会退出选号池。启用时改回原名。面板管理的
    同址独立目录在每次请求时读盘，不使用共享上游的管理接口，也不需要重启。

    生效方式（新旧上游不同）
    ------------------------
    改名后调用方仍会触发一次重载（`reload.request_restart()`）——这里只做文件操作，
    保持本函数纯粹、可测。两种上游的差别：

      · **新上游**（2026-09-18 起）有 auths 目录热加载：每 5 秒轮询目录指纹，
        改名本身就会让它自动重扫，我们不触发也会生效（触发只是为了不等那 5 秒）。
      · **旧上游**只在启动时扫描一次，必须重启容器才生效——重载就是唯一途径。

    所以「总是触发一次重载」对两种形态都正确，不需要探测上游版本（上游没暴露
    版本号，也探测不了）。

    为什么不用「删掉文件再恢复」
    --------------------------
    删除会丢 token（那份文件里存着 accessToken / refreshToken，删了就再也恢复不了，
    只能重新扫码）。改名是可逆的：启用时原样改回，凭证一个字节都不动。

    边界
    ----
    · 重复禁用/启用是**幂等**的（已是目标状态就直接返回），不报错；
    · 只接受 `workbuddy*.json(.disabled)` 形态（走 `_safe_file` 的校验）；
    · 文件不存在时报错，避免「禁用成功」的假象。
    """
    base_path, disabled_path = _account_paths(filename, auth_dir or config.AUTH_DIR)
    if not (_account_exists(base_path) or _account_exists(disabled_path)):
        raise ValueError(f'账号文件不存在：{base_path.name}')

    # 与令牌续期等写入者共用锁。若两种文件同时存在，保留两份并提示人工核对。
    with account_mutation_lock(base_path, disabled_path):
        source, destination = (base_path, disabled_path) if disabled else (disabled_path, base_path)
        if _account_exists(destination):
            if _account_exists(source):
                raise ValueError('同名的启用和停用文件同时存在，请先核对账号文件')
            return {'file': destination.name, 'disabled': disabled, 'changed': False}
        if not _account_exists(source):
            raise ValueError(f'账号文件不存在：{base_path.name}')
        source.rename(destination)
        return {'file': destination.name, 'disabled': disabled, 'changed': True}


ASYNC_HEADERS = {'Content-Type': 'application/json'}


def _err_text(exc: Exception) -> str:
    """异常文本可能为空（如 AssertionError / TimeoutError），补上类型名便于排查。

    统一走 `errtext.err_text`：空文本的超时还会给「超时（等不到响应）」这种人话。
    """
    return err_text(exc)


def _auth_headers(api_key: str | None = None) -> dict:
    """鉴权头。api_key=None 时取默认上游那把（config）；空串 = 不带鉴权头。"""
    key = config.upstream_api_key() if api_key is None else api_key
    return {'Authorization': f'Bearer {key}'} if key else {}


def _valid_active_count(value: object) -> bool:
    # Go 读取整数，不接受布尔、浮点数或字符串。
    return type(value) is int and 0 <= value <= 100


def active_account_state(status: dict) -> dict[str, int] | None:
    """只读运行中的上游。旧版本、残缺状态都不代表上限已生效。"""
    state = status.get('active_accounts')
    fields = ('limit', 'cn', 'global')
    if not isinstance(state, dict) or not all(_valid_active_count(state.get(k)) for k in fields):
        return None
    single = status.get('single_account')
    ceiling = 1 if isinstance(single, dict) and single.get('enabled') is True else state['limit']
    if state['cn'] > ceiling or state['global'] > ceiling:
        return None
    return {k: state[k] for k in fields}


def _unavailable_status(kind: str, message: str) -> dict:
    # 这里只返回本地固定文案，避免把代理错误页、连接地址或鉴权头带回账号页。
    return {'connected': False, 'status_error': kind, 'error': message}


def _valid_refresh_risk(risk: object) -> bool:
    if risk is None:
        return True
    if not isinstance(risk, dict):
        return False
    for key in ('until', 'last_failure_at', 'retry_after_sec', 'failures'):
        value = risk.get(key, 0)
        if type(value) is not int or not 0 <= value <= 253402300799:
            return False
    return all(type(risk.get(key, False)) is bool for key in ('paused', 'needs_review'))


def _status_accounts(data: dict) -> dict:
    """明确的空池和拿不到名单是两种状态。残缺响应仍可核对其中身份明确的行。"""
    if 'accounts' not in data:
        # 旧上游只提供运行中的配置和计数。能读到设置不代表可以判断账号是否入池。
        fields = ('single_account', 'active_accounts', 'prompt_reload', 'prompt_reload_error',
                  'total', 'healthy', 'disabled', 'cooling', 'in_flight_full', 'realm_totals',
                  'sticky_sessions', 'redis_mode')
        return {**{k: data[k] for k in fields if k in data}, 'connected': True, 'status_error': 'incomplete'}
    rows = data.get('accounts')
    if not isinstance(rows, list):
        return _unavailable_status('incomplete', '上游未返回账号列表')
    valid = []
    identities = set()
    for item in rows:
        if not isinstance(item, dict):
            continue
        uid = item.get('uid', item.get('UID'))
        realm = item.get('realm', item.get('Realm'))
        # 网关输出的是秒数，旧版可能省略。无法辨别代次时不能把该行当成在线。
        stamp = item.get('refresh_succeeded_at', 0)
        if (type(uid) not in (str, int) or not str(uid) or str(uid) != str(uid).strip()
                or (type(uid) is int and abs(uid) > 9007199254740991)
                or ('UID' in item and str(item['UID']) != str(uid))
                or (realm is not None and (not isinstance(realm, str) or realm.strip() != realm))
                or type(stamp) is not int or not 0 <= stamp <= 253402300799
                or not _valid_refresh_risk(item.get('refresh_risk'))
                or ('Realm' in item and item['Realm'] != realm)):
            continue
        row = {**item, 'uid': str(uid)}
        identities.add((row['uid'], realm or ''))
        if realm is not None:
            row['realm'] = realm
        valid.append(row)
    total = data.get('total')
    # 保留重复行供账号页定位冲突，不能用它们确认总余额或解除已有暂停。
    incomplete = (len(identities) != len(rows)
                  or ('total' in data and (type(total) is not int or total != len(valid))))
    if incomplete and not valid:
        return _unavailable_status('incomplete', '上游账号列表不完整')
    data.pop('status_error', None)
    data.pop('error', None)
    data.update(connected=True, accounts=valid)
    if incomplete:
        data['status_error'] = 'incomplete'
    return data


async def get_status(*, base_url: str | None = None, api_key: str | None = None) -> dict:
    """上游 /status。base_url / api_key 非空时查**指定分组**的实例（多分组）。"""
    import httpx

    # 连接超时短一些：上游未运行时快速失败，避免拖慢管理端页面
    base = (base_url or config.WB2API_BASE).rstrip('/')
    try:
        async with config.http_client(10, connect=3, lane='upstream-status') as client:
            resp = await client.get(f'{base}/status', headers=_auth_headers(api_key))
    except (httpx.TimeoutException, TimeoutError):
        return _unavailable_status('timeout', '读取上游状态超时')
    except Exception:  # noqa: BLE001
        return _unavailable_status('unreachable', '无法连接上游状态接口')
    if resp.status_code >= 400:
        kind = {401: 'unauthorized', 403: 'unauthorized', 404: 'not_found'}.get(resp.status_code, 'unavailable')
        return _unavailable_status(kind, f'上游返回 {resp.status_code}')
    if resp.status_code != 200:
        return _unavailable_status('invalid_response', '上游状态接口响应异常')
    try:
        data = resp.json()
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        return _unavailable_status('invalid_response', '上游没有返回可识别的状态')
    if data.get('connected', True) is not True:
        return _unavailable_status('unavailable', '上游报告连接不可用')
    if 'active_accounts' in data:
        active = active_account_state(data)
        if active is None:
            del data['active_accounts']
        else:
            data['active_accounts'] = active
    return _status_accounts(data)


def _admin_route_missing(resp: object) -> bool:
    """判断这次 404 是「接口没注册」还是「账号不在池里」。

    两者都是 404，但含义完全相反，处理方式也相反——前者要回退到改名，
    后者是真错误（改名同样救不了）。上游对这两种 404 的响应体不同：

      · **接口没注册**（`admin.enabled=false` 或旧版本未实现）：net/http 的
        默认路由兜底，响应体是纯文本 `404 page not found`；
      · **账号不存在**：handler 内 `writeOpenAIError(..., "not_found", ...)`,
        响应体是 JSON `{"error":{"code":"not_found",...}}`。

    所以按「响应体能否解析成带 error.code 的 JSON」来区分。判不出来时
    保守按「接口没注册」处理（回退改名仍然实现了用户意图：不被选中）。
    """
    text = ''
    try:
        text = resp.text  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        return True
    try:
        data = json.loads(text)
    except Exception:  # noqa: BLE001
        return True
    return not (isinstance(data, dict) and isinstance(data.get('error'), dict))


async def _admin_account_call(uid: str, action: str, *, reason: str = '',
                              base_url: str | None = None,
                              api_key: str | None = None, payload: dict | None = None,
                              report_rejection: bool = False) -> tuple[bool, str, str, dict]:
    """调上游的 `POST /admin/accounts/{uid}/{action}`，返回 (成功, 说明, 结果码, 回显)。

    三个 action（disable / enable / revive）的**错误语义完全一样**，所以只写一份；
    差别只在成功文案与「回显里哪个字段是我们要的」。

    结果码：

      · `ok`        —— 调用成功（注意：成功 ≠ 账号已回到选号池，见 revive_account）；
      · `no_route`  —— 上游没注册这组接口（旧版本、或 `admin.enabled=false`）；
      · `not_found` —— 接口在，但该 uid 不在池里（文件还没被加载等）；
      · `rejected`  —— 仅 report_rejection=True 时，明确拒绝且未执行的请求；
      · `error`     —— 其它失败（网络、5xx、默认情况下的鉴权失败）。

    ## 关于 `admin.enabled` 默认关闭

    上游这组接口**默认不注册**（`admin.enabled` 默认 false，关闭时一律 404，
    其注释写明是「不向外暴露管理面」的有意设计）。所以能拿到 `no_route` 是
    **常见且正常**的，不是故障——调用方据此回退改名即可，并把开启方式告诉用户。

    ## 鉴权

    与 `/status` 同源（`api_key`）。`_auth_headers()` 已带上；上游未配 api_key 时
    它自己的启动校验会拒绝 `admin.enabled=true`，所以这里不需要额外分支。
    """
    if not uid:
        return False, 'uid 为空', 'error', {}
    base = (base_url or config.WB2API_BASE).rstrip('/')
    if uid in ('.', '..') or any(c in uid for c in ('/', '\\', '\x00')):
        return False, '账号 uid 格式无效', 'error', {}
    url = f'{base}/admin/accounts/{quote(uid, safe="")}/{action}'
    body: dict = payload if payload is not None else ({'reason': reason} if (action == 'disable' and reason) else {})
    try:
        async with config.http_client(10, connect=3) as client:
            resp = await client.post(url, json=body, headers=_auth_headers(api_key))
    except Exception as exc:  # noqa: BLE001
        return False, _err_text(exc), 'error', {}
    if resp.status_code == 404:
        if _admin_route_missing(resp):
            return False, '上游未启用管理接口（admin.enabled=false 或版本较旧）', 'no_route', {}
        return False, '该账号不在上游账号池里', 'not_found', {}
    if resp.status_code >= 400:
        # 队列遇到超时或网关故障须保留写入意图，明确拒绝时才可安全撤销。
        rejected = report_rejection and resp.status_code in (400, 401, 403, 405, 422, 429)
        message = ('上游拒绝了鉴权（api_key 不一致）' if resp.status_code == 401
                   else f'上游返回 {resp.status_code}')
        return False, message, 'rejected' if rejected else 'error', {}
    try:
        payload = resp.json()
    except Exception:  # noqa: BLE001 —— 回显只是锦上添花，解析不了不算失败
        payload = {}
    return True, '', 'ok', payload if isinstance(payload, dict) else {}


async def clear_model_block(uid: str, model: str, *, base_url: str | None = None,
                            api_key: str | None = None) -> tuple[bool, str, str]:
    """成功探测同步到运行中的网关；只清 11102，不清真实模型配额或账号状态。

    第三项是 `_admin_account_call` 的结果码：`no_route` 表示上游没注册管理接口
    （`admin.enabled` 默认 false）。那不是同步失败，只是没有这条同步通道 ——
    调用方据此按「不可用」处理，别把它报成错误、也别反复重试。
    """
    action = f'models/{quote(model, safe="")}/available'
    ok, message, code, _ = await _admin_account_call(
        uid, action, base_url=base_url, api_key=api_key)
    return ok, message, code


async def set_refresh_risk(uid: str, retry_after: int, **kwargs) -> tuple[bool, str, str, dict]:
    return await _admin_account_call(uid, 'refresh-risk', payload={'retry_after_sec': retry_after}, **kwargs)


async def clear_refresh_risk(uid: str, **kwargs) -> tuple[bool, str, str, dict]:
    return await _admin_account_call(uid, 'refresh-risk/clear', **kwargs)


async def set_manual_disabled(uid: str, disabled: bool, reason: str = '',
                              *, base_url: str | None = None,
                              api_key: str | None = None, report_rejection: bool = False) -> tuple[bool, str, str]:
    """用上游的 `manual_disabled` 状态位停用/启用账号。

    ## 为什么优先用它，而不是改文件名（issue #45）

    上游 2026-09-19 暴露了 `POST /admin/accounts/{uid}/disable|enable`，
    语义是**「对话流量摘除」而非「账号冻结」**（其 admin.go 原话）：

      · 停用期间**不参与选号**（`pick.go` 把 `e.disabled || e.manualDisabled`
        一并排除，对话流量不落到它身上）；
      · 但**签到 / token 保活 / 猫猫旅行 / 活跃上报照常执行**；
      · 凭证与积分保持活跃，重启也保留这个意图（持久化在 state.json）。

    而「改文件名」会让账号**完全退出账号池**：既不被选中，也不再执行任何排程任务。
    对「这个号在拖后腿，先停一会儿」这种用法，后者副作用过大——积分不再增长、
    token 不再续期，回来时可能已经过期。所以两条路并存，优先走状态位。

    ⚠️ **它只管 manual_disabled 这一位**。若账号同时被**系统自动禁用**
    （`disabled`，12153 连败或 11140 被封），`enable` 不会把它放回选号池——
    那需要 `revive_account()`。调用方拿到 `ok` 之后必须再确认一次
    （见 `revive_account` 的说明）。
    """
    ok, msg, code, _ = await _admin_account_call(
        uid, 'disable' if disabled else 'enable', reason=reason,
        base_url=base_url, api_key=api_key, report_rejection=report_rejection)
    if not ok:
        return False, msg, code
    return True, ('已暂停转发。上游任务按原设置执行，面板定时和批量签到跳过此账号' if disabled
                  else '已通过上游状态位启用'), 'ok'


def is_account_banned(account: dict) -> bool:
    """11140 还可表示模型限流；封禁判断必须包含 request illegal 等语义。"""
    reason = str(account.get('disabled_reason') or '')
    if account.get('disabled') is not True or re.search(r'11128|11-128|channel check|渠道校验', reason, re.I):
        return False
    return bool(reason.strip().lower() == AUTH_REASONS['account_restricted']
                or re.search(r'账号存在异常行为|已被限制使用|账[号户]访问受限|安全策略限制.{0,32}无法访问', reason)
                or (
        re.search(r'\b11140\b', reason) and re.search(r'request illegal|account banned', reason, re.I)))


async def revive_account(uid: str, *, base_url: str | None = None,
                         api_key: str | None = None) -> tuple[bool, str, str]:
    """解除上游的**系统自动禁用**（`disabled`）—— 与 manual_disabled 是两位。

    ## 为什么必须有它（用户反馈：国际版重新登录后账号池调不动）

    上游 admin.go 的注释写得很明确：

    > `adminAccountEnable` 解除手动停用。若账号仍被系统自动禁用（disabled），
    > 它**不会**因此回到选号池——那需要 revive。

    而面板此前**只调 disable/enable、从不调 revive**，于是被自动禁用的账号在
    面板里没有任何操作能救回来，四条自救路径全被堵死：

      · 重新登录 → 上游 `upsertLocked` 只换凭证，**disabled 原样保留**；
      · 签到解冻 → `ReenableIfCredits` 里 `if remain > 0 && !e.disabled` 直接跳过；
      · 一次成功 → `NoteSuccess` 要求账号先被选中，而 disabled 的号永不被选中（自锁）；
      · 等时间 → `healthy()` 里 `if e.disabled` 没有任何时间判据，**永不过期**；
      · 面板「强制退出冷却」→ 刻意只清冷却域，`disabled` 不在其中。

    表现就是用户报的：**重新登录成功、连通性测试通过（那是直接拿凭证打腾讯，
    绕过选号池）、但账号池就是调不动**。

    `changed=false`（本来就没被禁用）也算成功——幂等，调用方不必先查状态。
    """
    uid = str(uid or '').strip()
    if not uid:
        return False, '账号 uid 不能为空', 'error'
    # 换令牌不能解除腾讯侧风控；自动重登与手动启用均不得重新投放已封禁账号。
    status = await get_status(base_url=base_url, api_key=api_key)
    account = next((a for a in status.get('accounts') or []
                    if isinstance(a, dict) and str(a.get('uid') or '') == uid), None)
    if not status.get('connected') or account is None:
        return False, '无法确认账号封禁状态，未解除系统禁用，请稍后重试', 'error'
    if is_account_banned(account):
        return False, '上游限制该账号访问，重新登录无法解除限制。请在官方客户端核实或申诉。', 'banned'
    if account.get('disabled') is True:
        reason = str(account.get('disabled_reason') or '').strip().lower()
        if reason not in _AUTH_BY_REASON:
            return False, '禁用原因与登录凭证无明确关联，已保留原状态。请先核实上游账号状态。', 'error'
    elif account.get('disabled') is not False:
        return False, '无法确认上游账号状态，未执行恢复', 'error'
    elif not _login_sync_required(account):
        return True, '该账号未被系统禁用', 'ok'
    ok, msg, code, payload = await _admin_account_call(
        uid, 'revive', payload={'scope': 'session'}, base_url=base_url, api_key=api_key)
    if not ok:
        if msg == '上游返回 409':
            return False, '上游账号状态已变化或新凭证尚未加载，请稍后核实账号状态。', code
        return False, msg, code
    if payload.get('disabled') is True:
        # 上游回了 200 但禁用位还在：这不该发生（除非它改了语义），如实报出来，
        # 不能像以前那样无条件回一句「已启用」——那正是用户被误导的来源。
        return False, '上游已接受请求，但账号仍处于禁用状态', 'error'
    if not account['disabled']:
        return True, '上游已核对新登录', 'ok'
    return True, ('已解除系统禁用' if payload.get('changed') else '该账号未被系统禁用'), 'ok'


def _login_sync_required(account: dict) -> bool:
    """支持按会话同步时，健康的旧登录也要重读，防止轮询窗口内的旧返回。"""
    count = account.get('auth_failures')
    return account.get('session_sync') is True or (type(count) is int and count > 0)


async def account_disabled(uid: str, *, base_url: str | None = None,
                           api_key: str | None = None, check_login: bool = False) -> bool | None:
    """从 `/status` 读某账号当前的**系统自动禁用**位。

    已验证的新登录需要复核凭证，并清除未达禁用阈值的连续失败。仅同步前传 check_login。
    返回 True/False；读不到（上游不可达、uid 不在池里）返回 None。
    用它做「enable 之后到底有没有真的回到池子」的最终判据：admin 端点的回显
    在旧版本上可能没有 `disabled` 字段，而 `/status` 一直是有的。
    """
    uid = str(uid or '').strip()
    if not uid:
        return None
    try:
        st = await get_status(base_url=base_url, api_key=api_key)
    except Exception:  # noqa: BLE001
        return None
    for a in st.get('accounts') or []:
        if isinstance(a, dict) and str(a.get('uid') or '') == uid:
            return bool(a.get('disabled')) or (check_login and _login_sync_required(a))
    return None


def upstream_state_file() -> Path:
    """读取上游 config.json 并解析 state_file 的真实路径。

    上游允许 `state_file` 使用相对路径，且相对的是上游进程的工作目录。
    管理端与上游共享同一个上游仓库目录，因此这里按 `WB_UPSTREAM_DIR`
    解析；配置缺失或非法时拒绝操作，避免猜错路径后改到别的文件。
    """
    try:
        cfg = json.loads(config.UPSTREAM_CONFIG.read_text(encoding='utf-8'))
    except FileNotFoundError as exc:
        raise ValueError(f'未找到上游配置文件：{config.UPSTREAM_CONFIG}') from exc
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f'读取上游配置失败：{exc}') from exc
    if not isinstance(cfg, dict):
        raise ValueError('上游配置不是 JSON 对象')
    # Go 的默认值只用于未配置的情况。显式空串会关闭持久化，不能去改旧的默认文件。
    raw = cfg.get('state_file', 'data/state.json')
    if config.WB2API_MODE == 'native':
        # 原生启停脚本继承面板环境，Go 的 applyEnv 优先使用非空的 WB2A_STATE_FILE。
        raw = os.environ.get('WB2A_STATE_FILE') or raw
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError('上游 state_file 为空或无效，请先配置可写的状态文件')
    path = Path(raw)
    if not path.is_absolute():
        path = config.UPSTREAM_DIR / path
    return path.resolve()


def _atomic_write_json(path: Path, payload: dict) -> None:
    """原子写回状态文件，并保留原文件的权限与属主。"""
    st = path.stat()
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.tmp', dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, 'wb') as fh:
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, st.st_mode & 0o777)
        try:
            # Windows 上**没有** os.chown（该 API 仅 Unix 提供）——直接调用会抛
            # AttributeError。原生模式部署在 Windows 上也会走到这里（评审实测：
            # 在 Windows 跑本 PR 自带的测试，四条里三条就是这个错）。
            # 权限模式已经 chmod 保留；属主在 Windows 上本来也没有 uid/gid 语义。
            chown = getattr(os, 'chown', None)
            if chown is not None:
                chown(tmp, st.st_uid, st.st_gid)
        except OSError:
            # 非 root 部署若本来就是文件属主，chown 到同一个 uid/gid 也可能在
            # 某些平台上被拒绝；权限模式已经保留，失败不应阻断写入。
            pass
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


# 强制冷却写入 manual_reason 的固定前缀。上游签到只会重置 until，不会碰
# manual_disabled；到期清理必须能区分「强制冷却留下的状态位」与用户主动
# 摘流量的 manual_disabled，只清前者。
#
# **到期时间必须从 manual_reason 里读，不能读 until**：上游签到
# `ReenableIfCredits` 会把 until 重置成零值（这正是 manual_disabled 要防的
# 那条路径），拿 until 判断到期会在签到后立刻把冷却清掉，等于白做。
_MANUAL_COOLING_PREFIX = '手动冷却'
_MANUAL_COOLING_RE = re.compile(
    r'^' + re.escape(_MANUAL_COOLING_PREFIX) + r'（到期 ([^）]+)）：'
)


def _manual_cooling_reason(until: str, reason: str) -> str:
    return f'{_MANUAL_COOLING_PREFIX}（到期 {until}）：{reason}'


def _is_manual_cooling_reason(value: object) -> bool:
    return bool(_MANUAL_COOLING_RE.match(str(value or '')))


class _ManualCooling(NamedTuple):
    marker: str
    until: datetime.datetime
    reason: str


def _manual_cooling(account: dict) -> _ManualCooling | None:
    """旧面板使用所在时区，当前版本统一写 UTC。单独的日期或缺时区的备注不算。"""
    text = account.get('manual_reason')
    if account.get('manual_disabled') is not True or not isinstance(text, str):
        return None
    marker = _MANUAL_COOLING_RE.match(text)
    if not marker or not re.fullmatch(
        r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)',
        marker.group(1), re.ASCII,
    ):
        return None
    until = _cooling_until(marker.group(1))
    return _ManualCooling(text, until, text[marker.end():]) if until is not None else None


def manual_cooling_active(account: dict) -> bool:
    """只读查分时识别面板设置的定时冷却。调度仍严格执行 manual_disabled。"""
    # 签到可能提前清空 until。真正到期后也要等清理任务确认，再恢复正常状态。
    hold = _manual_cooling(account)
    return hold is not None and hold.until > datetime.datetime.now(datetime.timezone.utc)


def _cooling_until(value: object) -> datetime.datetime | None:
    """解析 state.json 的 until；无法解析返回 None（不猜、不清）。"""
    raw = str(value or '').strip()
    if not raw:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(raw.replace('Z', '+00:00'))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed


def _read_cooling_state() -> tuple[Path, dict]:
    """只读上游生成的快照。缺失或格式异常时不能猜测账号状态或新建空池。"""
    path = upstream_state_file()
    try:
        state = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError as exc:
        raise ValueError(
            f'未找到上游状态文件：{path}。请同步升级面板和上游，确认账号已加载，'
            '上游数据目录可写且与面板共享。'
        ) from exc
    except OSError as exc:
        raise ValueError(f'读取上游状态文件失败（{path}）：{exc}') from exc
    except ValueError as exc:
        raise ValueError(f'上游状态文件不是合法 JSON（{path}）：{exc}') from exc
    accounts = state.get('accounts') if isinstance(state, dict) else None
    if not isinstance(accounts, dict):
        raise ValueError(f'上游状态文件缺少 accounts 对象（{path}）')
    if any(not isinstance(account, dict) for account in accounts.values()):
        raise ValueError(f'上游状态文件中的账号格式错误（{path}）')
    return path, state


def clear_account_cooling_state(uid: str) -> dict:
    """清除一个账号在 state.json 中的冷却、熔断、降权与模型级限流。

    只修改 target uid 对应条目，`disabled` / `manual_disabled` / 凭证 / 积分
    等正交状态保持不变。调用方必须先停止上游，否则周期 Flush 会覆盖本改动。
    """
    uid = str(uid or '').strip()
    if not uid:
        raise ValueError('uid 为空')
    path, state = _read_cooling_state()
    accounts = state['accounts']
    if uid not in accounts:
        # 尚未进入 state.json 的账号本来就没有持久化冷却状态，无需修改文件
        return {'uid': uid, 'state_file': str(path), 'backup': '', 'before': {}}

    account = accounts[uid]
    before = {
        'until': account.get('until'),
        'reason': account.get('reason'),
        'model_cooldowns': account.get('model_cooldowns'),
        'breaker_until': account.get('breaker_until'),
        'degrade_until': account.get('degrade_until'),
    }
    account['until'] = '0001-01-01T00:00:00Z'
    # `cool_kind` 要**删掉**而不是写 0（评审修正）：它在 state.json 里是 int 枚举
    # （0 = hard_credit），而「没有冷却」的规范表示是**不写这个键** —— 上游自己的
    # 落盘逻辑就这么做，其注释写明是为了避免「until 零值 + cool_kind」的不一致快照。
    # 写 0 不会立刻出问题（until 是零值，上游下次 Flush 也会按规范抹掉），但没必要
    # 在别人的文件里留一个自己造的非规范形态。
    #
    # 与 set_account_cooling_state 的取舍**不对称，这是刻意的**：那边是「要有一段
    # 冷却」，必须写出 cool_kind=0（否则 until 有值却没有类型，上游按未知形态处理）；
    # 这边是「不要冷却」，就按上游自己的规范删键。两条路都对，别"统一"成一个写法。
    account.pop('cool_kind', None)
    account['soft_streak'] = 0
    account.pop('model_cooldowns', None)
    account.pop('breaker_until', None)
    account['retry_count'] = 0
    account.pop('degrade_until', None)
    account['consecutive_fails'] = 0
    if not bool(account.get('disabled')):
        account.pop('reason', None)
    # 只解除本模块写入的强制冷却标记；用户手动摘流量时的 reason 即使碰巧
    # 含“冷却”也不该被一次“清除冷却”动作顺手解掉。
    if account.get('manual_disabled') and _is_manual_cooling_reason(
            account.get('manual_reason')):
        account['manual_disabled'] = False
        account.pop('manual_reason', None)

    backup = path.with_name(path.name + '.force-clear.bak')
    shutil.copy2(path, backup)
    _atomic_write_json(path, state)
    return {'uid': uid, 'state_file': str(path), 'backup': str(backup), 'before': before}


def set_account_cooling_state(
    uid: str,
    until: str,
    reason: str = '手动设置冷却',
) -> dict:
    """设定一个账号在 state.json 中的冷却截止时间与原因。

    只改目标账号，为冷却加手动停用保护，同时保留原有停用、凭证和积分。
    调用方必须先停止上游，否则周期 Flush 会覆盖本改动。
    """
    uid = str(uid or '').strip()
    if not uid:
        raise ValueError('uid 为空')
    path, state = _read_cooling_state()
    accounts = state['accounts']

    # 保留一份最近一次强制设置前的快照，便于人工回退。
    backup = path.with_name(path.name + '.force-cooling.bak')
    shutil.copy2(path, backup)

    # 新账号可能尚未进入已有快照。只写本次冷却字段，避免代填积分和禁用状态。
    account = accounts.setdefault(uid, {})
    before = {
        'until': account.get('until'),
        'reason': account.get('reason'),
        'cool_kind': account.get('cool_kind'),
    }
    account['until'] = until
    account['cool_kind'] = 0  # 0 = CoolHard (hard_credit)，保证全冷却兜底时也不会被选中
    reason = str(reason or '手动设置冷却').strip()
    if not account.get('disabled'):
        account['reason'] = reason
    account['soft_streak'] = 0
    # 防护：上游 stock workbuddy2api 的定期签到（ReenableIfCredits）在查得余额大于 0 时
    # 会调用 reviveCoolingLocked() 重置 until。为防止账号在签到后被自动解冻并消耗积分，
    # 同步置位 manual_disabled（上游对其承诺：签到解冻绝不解除手动停用，选号完全排除，任务照常）。
    # 只接管本功能设置的手动停用，避免解冻或到期时顺带解除原有的人工停用。
    if not account.get('manual_disabled') or _is_manual_cooling_reason(account.get('manual_reason')):
        account['manual_disabled'] = True
        account['manual_reason'] = _manual_cooling_reason(str(until), reason)

    _atomic_write_json(path, state)
    return {
        'uid': uid,
        'state_file': str(path),
        'backup': str(backup),
        'before': before,
        'until': until,
        'reason': reason,
    }


def _native_start_env() -> dict[str, str] | None:
    """老版 Windows 更新脚本会保留旧启动器，面板重启网关时也要传入解释器。"""
    if os.name != 'nt':
        return None
    env = os.environ.copy()
    # 与 windows/python-env.ps1 一致。安装版的 sys.executable 就是启动面板的
    # .runtime 或 .venv 解释器，不能让网关按 PATH 查找 python3 或商店占位程序。
    configured = env.get('WB2A_PYTHON', '').strip()
    if not (re.fullmatch(r'[a-zA-Z]:[\\/].+\.exe', configured, re.IGNORECASE)
            and os.path.isfile(configured)):
        configured = sys.executable
    env.update(WB2A_PYTHON=configured, PYTHONNOUSERSITE='1', PYTHONUTF8='1',
               PYTHONIOENCODING='utf-8')
    return env


async def _set_upstream_running(running: bool) -> tuple[bool, str]:
    """停止或启动上游，供需要离线修改 state.json 的运维动作使用。"""
    if config.WB2API_MODE == 'native':
        script = config.WB2API_START_SCRIPT if running else config.WB2API_STOP_SCRIPT
        if not script.is_file():
            return False, f'未找到原生上游脚本：{script}'
        cmd = (('cmd.exe', '/d', '/c', str(script)) if os.name == 'nt' else (str(script),))
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(script.parent),
                env=_native_start_env() if running else None,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.communicate(), timeout=_NATIVE_RESTART_TIMEOUT)
            if proc.returncode != 0:
                return False, f'{script.name} 退出码 {proc.returncode}'
            return True, f'{script.name} 执行成功'
        except asyncio.TimeoutError:
            _kill_quietly(proc)
            return False, f'{script.name} 执行超时'
        except Exception as exc:  # noqa: BLE001
            return False, f'执行 {script.name} 失败：{exc}'

    if config.WB2API_MODE == 'systemd':
        return await _systemctl('start' if running else 'stop')

    action = 'start' if running else 'stop'
    cmd = ['docker', action]
    if not running:
        cmd.extend(['--time', '15'])
    cmd.append(config.WB2API_CONTAINER)
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, err = await proc.communicate()
        if proc.returncode == 0:
            return True, f'容器已{"启动" if running else "停止"}'
        detail = err.decode(errors='ignore').strip()
        return False, detail or f'docker {action} 退出码 {proc.returncode}'
    except FileNotFoundError:
        return False, _NO_DOCKER_HINT
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


# 默认 WB2API_MODE=docker 却找不到 docker：多半是宿主机直跑上游（issue #329）。
# 光说「未找到 docker 命令」用户不知道怎么办，把出路一并说清。
_NO_DOCKER_HINT = (
    '未找到 docker 命令。若上游不是 docker 容器：由 systemd 托管的请在 .env 设 '
    'WB2API_MODE=systemd 与 WB2API_SERVICE=<上游 unit 名>；其它原生进程设 '
    'WB2API_MODE=native 并配置 WB2API_START_SCRIPT / WB2API_STOP_SCRIPT'
)

_SYSTEMCTL_TIMEOUT = 60


async def _systemctl(action: str) -> tuple[bool, str]:
    """`systemctl <action> <WB2API_SERVICE>`，供 systemd 托管的上游使用（issue #329）。

    非 root 运行时需要 polkit 放行该 unit 的 manage-units（与 install.sh 给
    workbuddy-web 写的规则同一做法，见 deploy/README.md）。`--no-ask-password`
    保证没授权时立刻失败并给出原因，而不是挂在交互式提权上。
    """
    unit = config.WB2API_SERVICE
    cmd = ['systemctl', '--no-ask-password', action, unit]
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, err = await asyncio.wait_for(proc.communicate(), timeout=_SYSTEMCTL_TIMEOUT)
    except FileNotFoundError:
        return False, '未找到 systemctl 命令（WB2API_MODE=systemd 需要 systemd 环境）'
    except asyncio.TimeoutError:
        if proc is not None:
            _kill_quietly(proc)
        return False, f'systemctl {action} {unit} 超过 {_SYSTEMCTL_TIMEOUT} 秒未结束'
    except Exception as exc:  # noqa: BLE001
        return False, f'执行 systemctl 失败：{exc}'
    if proc.returncode == 0:
        verb = {'start': '启动', 'stop': '停止', 'restart': '重启'}.get(action, action)
        return True, f'上游服务 {unit} 已{verb}'
    detail = (err or b'').decode(errors='ignore').strip()
    if 'authentication' in detail.lower() or 'access denied' in detail.lower() \
            or 'interactive' in detail.lower():
        detail += '（管理端服务账号无权操作该 unit，请按 deploy/README.md 写入 polkit 规则）'
    return False, detail or f'systemctl {action} {unit} 退出码 {proc.returncode}'


async def _wait_for_upstream(timeout: float = 35.0) -> dict:
    deadline = time.monotonic() + timeout
    last: dict = {'connected': False, 'error': '等待上游重启超时'}
    while time.monotonic() < deadline:
        last = await get_status()
        if last.get('connected'):
            return last
        await asyncio.sleep(1)
    return last


def _account_blocks_cleared(account: dict | None) -> bool:
    if account is None:
        return False
    freeze = bool(account.get('manual_disabled')
                  and _is_manual_cooling_reason(account.get('manual_reason')))
    return not (account.get('cooling') or account.get('rate_limited_models') or freeze)


async def _clear_cooling_online(uid: str, account: dict,
                                has_freeze: bool) -> tuple[bool, str, dict] | None:
    """先走上游在线管理接口清除，**不停上游**（issue #329）。

    在线接口只覆盖两类状态，正好是最常见、也最需要急救的两类：

      · 模型级限流里原因为 `11102` 的误标 → `models/{m}/available`
        （#328：兜底路径的 11102 被当成账号缺模型，整池被 6h 冷却打穿）；
      · 本模块写入的强制冷却（manual_disabled + 冷却标记）→ `enable`。

    账号级冷却 / 熔断 / 降权、真实 6004 等其它模型限流没有在线接口，返回
    None 交给原来的「停上游 → 改 state.json → 启上游」。上游没开 admin
    接口（`no_route`）或在线调用失败时同样返回 None 回退，**不会**因为在线
    这一步而让原本能成功的离线路径失败。
    """
    if account.get('cooling'):
        return None
    models = account.get('rate_limited_models') or []
    names: list[str] = []
    for item in models:
        if not isinstance(item, dict) or not str(item.get('reason') or '').startswith('11102'):
            return None
        name = str(item.get('model') or '').strip()
        if not name:
            return None
        names.append(name)
    if not names and not has_freeze:
        return None

    for name in names:
        ok, _msg, _code = await clear_model_block(uid, name)
        if not ok:
            return None
    if has_freeze:
        ok, _msg, _code = await set_manual_disabled(uid, False)
        if not ok:
            return None

    status = await get_status()
    after = next((x for x in status.get('accounts') or []
                  if str(x.get('uid') or '') == uid), None)
    if not status.get('connected') or not _account_blocks_cleared(after):
        return None
    return True, '已通过上游管理接口在线清除（无需重启上游）', {
        'uid': uid, 'online': True, 'models': names, 'unfrozen': has_freeze}


async def force_clear_account_cooling(uid: str) -> tuple[bool, str, dict]:
    """强制清除账号冷却与模型级限流，并重启上游使离线修改生效。"""
    uid = str(uid or '').strip()
    if not uid:
        return False, 'uid 为空', {}

    initial = await get_status()
    if initial.get('connected'):
        account = next(
            (x for x in initial.get('accounts') or [] if str(x.get('uid') or '') == uid),
            None,
        )
        if account is None:
            return False, '该账号不在上游账号池里', {}
        has_freeze = bool(
            account.get('manual_disabled')
            and _is_manual_cooling_reason(account.get('manual_reason'))
        )
        if not account.get('cooling') and not account.get('rate_limited_models') and not has_freeze:
            return True, '该账号当前没有冷却或模型级限流状态，无需清除', {}
        online = await _clear_cooling_online(uid, account, has_freeze)
        if online is not None:
            return online

    stopped, stop_message = await _set_upstream_running(False)
    if not stopped:
        return False, f'停止上游失败：{stop_message}', {}

    try:
        changed = clear_account_cooling_state(uid)
    except Exception as exc:  # noqa: BLE001
        # 修改失败也必须尽力把上游拉回来，不能让它停在 maintenance 状态。
        await _set_upstream_running(True)
        return False, f'清除状态失败：{exc}', {}

    started, start_message = await _set_upstream_running(True)
    if not started:
        return False, f'状态已清除，但启动上游失败：{start_message}', changed

    status = await _wait_for_upstream()
    if not status.get('connected'):
        return False, f'上游重启后未就绪：{status.get("error") or "未知错误"}', changed
    account = next(
        (x for x in status.get('accounts') or [] if str(x.get('uid') or '') == uid),
        None,
    )
    if account is None:
        return False, '状态已清除且上游已启动，但账号尚未进入账号池', changed
    has_freeze_after = bool(
        account.get('manual_disabled')
        and _is_manual_cooling_reason(account.get('manual_reason'))
    )
    if account.get('cooling') or account.get('rate_limited_models') or has_freeze_after:
        return False, '上游已重启，但冷却或模型限流状态仍然存在', changed

    return True, '已强制清除冷却与模型限流状态，上游已重启生效', changed


async def force_set_account_cooling(
    uid: str,
    until: str,
    reason: str = '手动设置冷却',
) -> tuple[bool, str, dict]:
    """强制设定账号冷却时间，并重启上游使离线修改生效。"""
    uid = str(uid or '').strip()
    if not uid:
        return False, 'uid 为空', {}

    # 原生 Windows 停服会强制结束进程。先确认能读到有效快照，避免白白中断服务。
    # 停服后仍需重新读取，防止预检与停服之间新落盘的账号状态丢失。
    try:
        await asyncio.to_thread(_read_cooling_state)
    except Exception as exc:  # noqa: BLE001
        return False, f'设定冷却失败：{exc}', {}

    stopped, stop_message = await _set_upstream_running(False)
    if not stopped:
        return False, f'停止上游失败：{stop_message}', {}

    try:
        changed = set_account_cooling_state(uid, until, reason)
    except Exception as exc:  # noqa: BLE001
        # 修改失败也必须尽力把上游拉回来，不能让它停在 maintenance 状态。
        started, start_message = await _set_upstream_running(True)
        if not started:
            return False, f'设定冷却失败：{exc}。启动上游也失败：{start_message}', {}
        return False, f'设定冷却失败：{exc}', {}

    started, start_message = await _set_upstream_running(True)
    if not started:
        return False, f'状态已设定，但启动上游失败：{start_message}', changed

    status = await _wait_for_upstream()
    if not status.get('connected'):
        return False, f'上游重启后未就绪：{status.get("error") or "未知错误"}', changed
    account = next(
        (x for x in status.get('accounts') or [] if str(x.get('uid') or '') == uid),
        None,
    )
    if account is None:
        return False, '状态已设定且上游已启动，但账号尚未进入账号池', changed
    # 旧有停用、熔断或其他时限的冷却都不能证明这次操作已生效。签到可能清空
    # until，但本功能写入的手动停用标记仍保留请求的到期时间。
    expected = _cooling_until(until)
    marker = _MANUAL_COOLING_RE.match(str(account.get('manual_reason') or ''))
    if expected is None or not (
        (account.get('cooling') and _cooling_until(account.get('until')) == expected)
        or (account.get('manual_disabled') and marker and _cooling_until(marker.group(1)) == expected)
    ):
        return False, '上游已重启，但冷却状态未生效（可能已过截止时间）', changed

    return True, '已强制设定冷却状态，上游已重启生效', changed


def _expired_manual_markers(
    state: dict, now: datetime.datetime | None = None,
) -> dict[str, _ManualCooling]:
    """只认面板生成的完整标记。签到可重置 until，因此到期依据始终取自 manual_reason。"""
    current = now or datetime.datetime.now(datetime.timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=datetime.timezone.utc)
    expired = {}
    for uid, account in state['accounts'].items():
        hold = _manual_cooling(account)
        if uid and hold is not None and hold.until <= current:
            expired[uid] = hold
    return expired


def _pending_manual_cooling(
    now: datetime.datetime | None = None,
) -> tuple[Path | None, dict[str, _ManualCooling]]:
    try:
        path, state = _read_cooling_state()
        return path, _expired_manual_markers(state, now)
    except (OSError, ValueError):
        return None, {}


def expired_manual_cooling_uids(now: datetime.datetime | None = None) -> list[str]:
    """列出已到期的强制冷却。状态文件不可用时等下一轮。"""
    return sorted(_pending_manual_cooling(now)[1])


async def clear_expired_manual_cooling() -> int:
    """恢复已到期的强制冷却账号，返回实际清除的数量。

    上游签到只会重置 until，不会清 manual_disabled；不主动清理的话，定时冷却
    到期后会一直停在「已停用」，与界面上「到期后自动恢复」的承诺不符。
    只在真的有过期条目时才停上游（写 state.json 必须离线，否则周期 Flush
    会覆盖），清完立刻启动。
    """
    expected_path, expected = _pending_manual_cooling()
    if not expected:
        return 0
    stopped, stop_message = await _set_upstream_running(False)
    if not stopped:
        logger.warning('强制冷却到期清理：停止上游失败（%s），下轮重试', stop_message)
        return 0
    cleared = 0
    try:
        # 停服前后可能有改期、手动摘流量或队列接管。必须用最终落盘状态重核标记。
        path, state = _read_cooling_state()
        if path != expected_path:
            return 0
        for uid, hold in _expired_manual_markers(state).items():
            if expected.get(uid) != hold:
                continue
            account = state['accounts'][uid]
            account['manual_disabled'] = False
            account.pop('manual_reason')
            # 只撤销同一次手动操作留下的硬冷却。主动清除才有权重置模型限流、
            # 熔断、降权或故障计数，自动到期不得调用 clear_account_cooling_state。
            if (not account.get('disabled') and account.get('cool_kind', 0) == 0
                    and account.get('reason') == hold.reason and _cooling_until(account.get('until')) == hold.until):
                account['until'] = '0001-01-01T00:00:00Z'
                account.pop('cool_kind', None)
                account.pop('reason', None)
            cleared += 1
        if cleared:
            shutil.copy2(path, path.with_name(path.name + '.force-clear.bak'))
            _atomic_write_json(path, state)
    except Exception as exc:  # noqa: BLE001
        logger.warning('强制冷却到期清理失败：%s', exc)
        return 0
    finally:
        started, start_message = await _set_upstream_running(True)
        if not started:
            logger.warning('强制冷却到期清理后启动上游失败：%s', start_message)
    if cleared:
        logger.info('已恢复 %d 个到期的强制冷却账号', cleared)
    return cleared


_COOLING_14017_RE = re.compile(r'\b14017\b')


def cooling_14017_uids(
    now: datetime.datetime | None = None,
) -> list[str]:
    """列出当前因 14017（国际版试用未激活）处于冷却的 uid。

    只看「未过期冷却 + reason 含 14017 + 未被系统禁用/手动停用」的条目：
      · 跳过 `disabled`（封禁 / 会话失效需走重登或 revive，不能混为一谈）；
      · 跳过 `manual_disabled`（尊重运维主动停用或手动冷却意图）；
      · 跳过 `until` 已过期的历史残留，避免对已恢复账号反复启停上游。
    读不到或解析失败时返回空列表。
    """
    try:
        path = upstream_state_file()
        state = json.loads(path.read_text(encoding='utf-8'))
    except Exception:  # noqa: BLE001
        return []
    accounts = state.get('accounts') if isinstance(state, dict) else None
    if not isinstance(accounts, dict):
        return []
    current = now or datetime.datetime.now(datetime.timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=datetime.timezone.utc)
    matched: list[str] = []
    for uid, account in accounts.items():
        if not isinstance(account, dict):
            continue
        if account.get('disabled') or account.get('manual_disabled'):
            continue
        until = _cooling_until(account.get('until'))
        if until is None or until <= current:
            continue
        reason = str(account.get('reason') or '')
        if _COOLING_14017_RE.search(reason):
            matched.append(str(uid))
    return sorted(matched)


async def clear_14017_cooling(uids: list[str] | None = None) -> int:
    """批量清除已完成初始化的 14017 账号冷却（单次停启上游），返回实际清除数。

    与 `clear_expired_manual_cooling` 同口径：只在确实存在待清理的目标 uid 时才
    停一次上游，批量修改 state.json 后立即启动，避免逐号重启打断在途流量。
    """
    active = set(cooling_14017_uids())
    if not active:
        return 0
    if uids is None:
        targets = sorted(active)
    else:
        wanted = {str(u or '').strip() for u in uids if str(u or '').strip()}
        targets = sorted(wanted & active)
    if not targets:
        return 0
    stopped, stop_message = await _set_upstream_running(False)
    if not stopped:
        logger.warning('14017 冷却清理：停止上游失败（%s），下轮重试', stop_message)
        return 0
    cleared = 0
    try:
        for uid in targets:
            try:
                clear_account_cooling_state(uid)
                cleared += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning('14017 冷却清理失败 uid=%s: %s', uid, exc)
    finally:
        started, start_message = await _set_upstream_running(True)
        if not started:
            logger.warning('14017 冷却清理后启动上游失败：%s', start_message)
    if cleared:
        logger.info('已批量清除 %d 个国际版 14017 冷却账号', cleared)
    return cleared


def admin_enabled_in_config() -> tuple[bool | None, str]:
    """本面板读到的上游配置里 `admin.enabled` 是否为真。返回 `(值, 说明)`。

    值 `None` = 读不到，`说明` 里带原因与路径；否则 `说明` 是配置文件的路径。

    为什么需要它（issue #45 的追问）：状态位路径拿到 `no_route` 时有两种成因，
    处理方式完全相反，而用户从界面上看不出是哪一种：

      · 配置里**没开** → 去「设置 → 账号管理接口」打开；
      · 配置里**已开** → 说明**运行中的上游没加载到它**。上游只在启动时读这个
        开关，改完配置必须重启容器；若已重启仍如此，说明上游镜像早于
        2026-09-19（那版还没有这组接口）。实测有用户手改了配置文件里的一处，
        面板读到的却是另一处，于是「明明开了却还是不行」——所以这条文案里
        必须带上**面板实际读的那个路径**，用户一对就知道是不是同一个文件。
    """
    path = config.UPSTREAM_CONFIG
    try:
        raw = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        return None, f'未找到上游配置文件 {path}'
    except OSError as exc:
        return None, f'读取上游配置文件失败 {path}：{exc}'
    try:
        cfg = json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        return None, f'上游配置文件不是合法 JSON（{path}）：{exc}'
    if not isinstance(cfg, dict):
        return None, f'上游配置文件不是 JSON 对象（{path}）'
    admin = cfg.get('admin')
    return bool(isinstance(admin, dict) and admin.get('enabled')), str(path)


# 上游统计里**允许下发**的字段（白名单）。为什么不整包透传：与
# `load_upstream_config` 那条同源的理由（见那里的注释）——透传的失效模式是
# 「上游给统计载荷加了新字段 → 原样下发给每个登录用户（含只读账号）」，
# 而且**不会有任何报错**；白名单的失效模式相反：新字段不显示（界面少一列），
# 这个方向的失效是可见、可控的。下面就是界面要显示的计数字段，多一个都不带。
_STATS_ROW_FIELDS = ('requests', 'success', 'failed', 'streaming',
                     'prompt_tokens', 'completion_tokens', 'total_tokens',
                     'cache_hit_tokens', 'cache_miss_tokens', 'cache_write_tokens',
                     'cache_hit_rate', 'credit', 'credit_per_req')
_STATS_MODEL_FIELDS = ('model',) + _STATS_ROW_FIELDS


def _pick_stats_row(row: object, fields: tuple[str, ...]) -> dict:
    """从上游的统计行里只挑白名单字段。"""
    if not isinstance(row, dict):
        return {}
    return {k: row[k] for k in fields if k in row}


async def get_upstream_stats() -> dict:
    """读上游自己的 `/v1/stats`（它按模型累计的官方统计，issue #59）。

    **与面板自己的统计不是一回事，别混着看**：

      · 面板的用量统计（`/api/stats/*`）统计的是**经过本网关**的调用，
        按密钥归属、可按时段筛选；
      · 上游这份是「上游进程自己看到的全部调用」——**直连 7863 的调用只在这里**，
        而且它是**自上游进程启动以来**的累计，没有时段概念。

    用户要的「原有密钥的用量」只能在后者里看到（那把密钥直连上游，面板看不见它），
    所以如实说明口径比数字本身更重要。

    返回 `{'available': False, 'error': ...}` 表示取不到（上游没起来、版本太旧没有
    这个端点、或 api_key 不一致）——界面据此说明情况，而不是显示一片空白。
    """
    try:
        async with config.http_client(10, connect=3) as client:
            resp = await client.get(f'{config.WB2API_BASE}/v1/stats',
                                    headers=_auth_headers())
    except Exception as exc:  # noqa: BLE001
        return {'available': False, 'error': _err_text(exc)}
    if resp.status_code == 401:
        return {'available': False, 'error': '上游拒绝了鉴权（api_key 不一致）'}
    if resp.status_code == 404:
        return {'available': False,
                'error': '该上游版本没有这个端点（需要较新的上游镜像）'}
    if resp.status_code >= 400:
        return {'available': False, 'error': f'上游返回 {resp.status_code}'}
    try:
        data = resp.json()
    except Exception as exc:  # noqa: BLE001
        return {'available': False, 'error': f'上游返回的不是 JSON：{_err_text(exc)}'}
    if not isinstance(data, dict):
        return {'available': False, 'error': '上游返回的结构无法识别'}
    # 只挑白名单字段下发（见 _STATS_ROW_FIELDS 的说明）
    out: dict = {
        'available': True,
        'enabled': data.get('enabled'),
        'since': data.get('since'),
        'uptime_sec': data.get('uptime_sec'),
    }
    if isinstance(data.get('message'), str):
        out['message'] = data['message']
    if isinstance(data.get('total'), dict):
        out['total'] = _pick_stats_row(data['total'], _STATS_ROW_FIELDS)
    models = data.get('models')
    if isinstance(models, list):
        out['models'] = [_pick_stats_row(m, _STATS_MODEL_FIELDS)
                         for m in models if isinstance(m, dict)]
    return out


async def get_models() -> tuple[bool, list | dict]:
    try:
        async with config.http_client(15, connect=3) as client:
            resp = await client.get(f'{config.WB2API_BASE}/v1/models', headers=_auth_headers())
        if resp.status_code >= 400:
            return False, {'error': f'上游返回 {resp.status_code}'}
        body = resp.json()
        return True, body.get('data', body)
    except Exception as exc:  # noqa: BLE001
        return False, {'error': _err_text(exc)}


def models_source(items: list) -> str:
    """判断这份模型列表来自上游「动态拉取」还是「静态回退」。

    注意（上游 2026-09-15 起，commit 1b7ce4a）：上游已**删除** CN/global 的静态
    兜底表，改为纯动态——动态拉取失败或池中无对应账号时返回**空列表**，不再回退
    到编译进二进制的固定名单。因此下面的 `static` 只可能来自仍在跑老版本上游的
    部署（那种情况下如实标「非实时」依然有用）。

    判据（取上游内部实现细节）：
      * 动态条目经 `applyModelInfoFields` 写出 `name`（上游模型对象带 Name 时必写）
        与 `max_output_tokens`（四级查找命中时写）；
      * 老版本上游的静态表**只覆盖 CN**，条目为裸名或 `cn:` 前缀；
      * 故「没有动态特征键 + 没有 global 条目」才判 static——国际版的探测结果在窄表
        形态下同样不带这些键，若不加前缀约束会被误报成静态回退。

    为什么同时看 `name` 和 `max_output_tokens`：后者是**四级查找全不命中就省略**
    （上游 handler.go 的 `MaxOutputTokensListingV4`，兜底是「省略字段」而非填默认值），
    理论上存在整张表都没这个键的情况；`name` 的写出条件宽得多（模型对象自带 Name 即可）。
    两个信号任一命中即判动态，比只认一个稳。

    判不出来返回 'unknown'，前端据此回退到中性文案，绝不因此报错。
    """
    if not isinstance(items, list) or not items:
        return 'unknown'
    dicts = [x for x in items if isinstance(x, dict)]
    if not dicts:
        return 'unknown'
    if any('max_output_tokens' in x or 'name' in x for x in dicts):
        return 'dynamic'
    if not all('id' in x for x in dicts):
        return 'unknown'
    # 老上游静态表不含 international 条目；有 global: 说明这次拉取是真实探测结果
    if any(str(x.get('id') or '').startswith('global:') for x in dicts):
        return 'dynamic'
    return 'static'


# 原生启停脚本的执行上限（秒）。
#
# 为什么要设：脚本可能挂住（等交互输入、端口被占用、启动时卡在依赖上）。没有超时
# 的话这个协程永不返回，而 reload 的状态机会一直停在 running=True —— 后续所有
# 「保存配置后自动重载」都**静默失效**（不报错、不重试），调用方也一直挂着。
# 60 秒对启停一个本地进程足够宽裕（正常是秒级）。
_NATIVE_RESTART_TIMEOUT = 60
_DOCKER_RESTART_TIMEOUT = 60


def _kill_quietly(proc) -> None:
    """尽力结束子进程；失败也不抛（调用方已经在处理错误路径了）。"""
    try:
        proc.kill()
    except Exception:  # noqa: BLE001
        pass


async def restart_container(container: str | None = None) -> tuple[bool, str]:
    """重启上游；native 模式走启停脚本，其余部署保持 Docker 行为。

    container 非空时**总是走 `docker restart <name>`**：多分组部署里每组一个
    容器，而面板并不知道各组是 docker 还是 native —— 名字是用户在分组里填的，
    填错会得到 docker 的原样报错（找不到容器），不会误伤别的对象。
    """
    if container:
        return await _docker_restart(container)
    if config.WB2API_MODE == 'native':
        scripts = (config.WB2API_STOP_SCRIPT, config.WB2API_START_SCRIPT)
        missing = [str(path) for path in scripts if not path.is_file()]
        if missing:
            return False, f'未找到原生启停脚本：{"、".join(missing)}'
        for script in scripts:
            cmd = (
                ('cmd.exe', '/d', '/c', str(script))
                if os.name == 'nt'
                else (str(script),)
            )
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    cwd=str(script.parent),
                    env=_native_start_env() if script == config.WB2API_START_SCRIPT else None,
                    # 后台服务可能继承 PIPE，导致 communicate() 永远等不到 EOF。
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                # **必须有超时**：脚本可能挂住（等交互输入、被占用的端口、
                # 启动时卡在依赖上）。没有超时的话：
                #   · 这个协程永不返回 → reload 的状态机一直停在 running=True，
                #     后续所有「保存配置后自动重载」都会静默失效（不报错、不重试）；
                #   · 调用方（保存设置接口）也一直挂着。
                # 超时后杀掉进程并如实回报，用户至少知道「重启没成功」。
                await asyncio.wait_for(proc.communicate(), timeout=_NATIVE_RESTART_TIMEOUT)
            except asyncio.TimeoutError:
                _kill_quietly(proc)
                return False, (
                    f'{script.name} 执行超过 {_NATIVE_RESTART_TIMEOUT} 秒未结束，已终止。'
                    f'请手动确认上游状态，或把 WB2API_START_SCRIPT / WB2API_STOP_SCRIPT '
                    f'指向不会挂住的脚本'
                )
            except Exception as exc:  # noqa: BLE001
                return False, f'执行 {script.name} 失败：{exc}'
            if proc.returncode != 0:
                return False, f'{script.name} 退出码 {proc.returncode}'
        return True, '原生 workbuddy2api 已重启'

    if config.WB2API_MODE == 'systemd':
        return await _systemctl('restart')

    return await _docker_restart(config.WB2API_CONTAINER)


async def _docker_restart(name: str) -> tuple[bool, str]:
    """`docker restart <name>`。抽出来是因为「默认上游」与「分组」都要用它。"""
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            'docker', 'restart', name,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, err = await asyncio.wait_for(proc.communicate(), timeout=_DOCKER_RESTART_TIMEOUT)
        if proc.returncode == 0:
            return True, f'容器 {name} 已重启'
        return False, (err.decode(errors='ignore').strip() or f'docker 退出码 {proc.returncode}')
    except FileNotFoundError:
        return False, _NO_DOCKER_HINT
    except asyncio.TimeoutError:
        if proc is not None:
            _kill_quietly(proc)
        return False, f'docker restart 超过 {_DOCKER_RESTART_TIMEOUT} 秒未返回，请在宿主机核对容器状态'
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


def read_container_logs(limit: int = 200, timestamps: bool = True,
                        with_mtime: bool = False,
                        path: Path | None = None,
                        container: str | None = None) -> list[str] | tuple[list[str], float | None]:
    """读取上游日志（原生日志文件或 Docker，失败返回空列表）。

    `container` 指定要读的容器名（issue #389：多分组部署里每组一个上游容器）。
    显式传入时**总是走 `docker logs`**，即使面板自身是 native/systemd 模式——
    分组容器是独立的 Docker 实例，日志不在本机文件里。

    默认带 `--timestamps`：docker 会在每行前面加上精确到纳秒的 RFC3339 时间，
    自动任务日志据此获得准确时间并据此去重（上游自己的 log 前缀精度只到秒）。

    `with_mtime=True` 额外返回原生日志文件的 mtime；Docker 模式返回 None。
    账号回填需要它：原生日志行只有 `HH:MM:SS`，没有日期，不能单独还原 epoch。

    `path` 指定原生模式读哪个文件，缺省仍是 `WB2API_LOG_FILE`。账号回填必须传
    `WB2API_CHAT_LOG_FILE`：上游把对话行写 stdout、业务行写 stderr，原生模式两者
    是两个文件。Docker 模式忽略它 —— `docker logs` 本来就把两路合并在一起。
    """
    if container is None and config.WB2API_MODE in ('native', 'systemd'):
        source = path or config.WB2API_LOG_FILE
        # systemd unit 若把 stdout/stderr 重定向到文件（StandardOutput=append:...），
        # journal 里只有 systemd 自己的启停行、没有 chat 行；文件存在且非空时优先读
        # 文件（issue #539），否则再回退 journalctl。
        use_file = config.WB2API_MODE == 'native'
        if not use_file:
            try:
                use_file = source.is_file() and source.stat().st_size > 0
            except OSError:
                use_file = False
        if use_file:
            try:
                count = max(1, min(5000, limit))
                mtime = source.stat().st_mtime
                with source.open('r', encoding='utf-8', errors='replace') as fh:
                    lines = [ln.rstrip('\r\n') for ln in deque(fh, maxlen=count) if ln.strip()]
                return (lines, mtime) if with_mtime else lines
            except Exception:  # noqa: BLE001
                if config.WB2API_MODE == 'native':
                    return ([], None) if with_mtime else []

    import subprocess

    if container is None and config.WB2API_MODE == 'systemd':
        lines = _journal_lines(max(1, min(5000, limit)), timestamps)
        return (lines, None) if with_mtime else lines

    cmd = ['docker', 'logs', '--tail', str(max(1, min(5000, limit)))]
    if timestamps:
        cmd.append('--timestamps')
    cmd.append(container or config.WB2API_CONTAINER)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
        # docker logs 把应用日志写到 stderr
        raw = (proc.stdout or '') + (proc.stderr or '')
        lines = [ln for ln in raw.splitlines() if ln.strip()]
        return (lines, None) if with_mtime else lines
    except Exception:  # noqa: BLE001
        return ([], None) if with_mtime else []


# journalctl -o short-iso-precise --utc 的行。注意**偏移量是 `+0000`，不带冒号**：
#
#   2026-10-28T04:00:00.123456+0000 workbuddy2api[812]: [checkin] ok
#
# systemd 的 short-iso / short-iso-precise 两种格式都用 `+HHMM`（文档与源码一致），
# 而带冒号的 `+00:00` 只在别的工具里常见。两种都收，否则 systemd 部署下**每一行**
# 都匹配不上、日志静默为空 —— 账号回填与任务日志会一起失效，且没有任何报错。
_JOURNAL_LINE = re.compile(
    # journalctl short-iso-precise 实际带主机名字段：`<ts> <host> <ident>:`；
    # 某些输出/测试夹具没有 host（`<ts> <ident>:`）。两者都兼容（issue #539）。
    r'^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?)[+-]00:?00\s+'
    r'(?:\S+\s+)?[^\s:]+(?:\[\d+\])?:\s?(.*)$')


# LogNamespace（systemd 236+）会把某个 unit 的日志写进独立 journal namespace：
# `journalctl -u <unit>` 只在默认 namespace 里找，于是读到空列表。issue #516 的
# 现场就是这个组合——unit drop-in 写了 `LogNamespace=workbuddy`，面板的 `-u`
# 查询永远为空，账号回填静默失效。`systemctl show` 会合并 drop-in，能拿到最终值。
#
# 缓存：采集器每 15 秒跑一轮，不能每轮都拉起一个 systemctl。namespace 是 unit
# 配置，运行期基本不变；service 改名时按 service 键失效。
_JOURNAL_NS_CACHE: dict[str, tuple[str, float]] = {}
_JOURNAL_NS_TTL = 300.0


def _journal_namespace() -> str:
    """当前 unit 的 LogNamespace；没配置 / systemctl 不可用返回空串。"""
    service = config.WB2API_SERVICE
    now = time.monotonic()
    cached = _JOURNAL_NS_CACHE.get(service)
    if cached and now - cached[1] < _JOURNAL_NS_TTL:
        return cached[0]
    ns = ''
    try:
        import subprocess

        proc = subprocess.run(
            ['systemctl', 'show', '-p', 'LogNamespace', '--value', service],
            capture_output=True, text=True, timeout=10)
        if proc.returncode == 0:
            ns = (proc.stdout or '').strip()
    except Exception:  # noqa: BLE001
        ns = ''
    _JOURNAL_NS_CACHE[service] = (ns, now)
    return ns


def _journal_lines(limit: int, timestamps: bool) -> list[str]:
    """systemd 托管上游的日志（issue #329）。

    转成与 `docker logs --timestamps` 相同的形状（`<RFC3339>Z <原文>`），
    任务日志 / 账号回填的解析器因此不用为第三种部署形态再写一套。
    """
    import subprocess

    cmd = ['journalctl', '-u', config.WB2API_SERVICE, '-n', str(limit),
           '--no-pager', '--utc', '-o', 'short-iso-precise']
    ns = _journal_namespace()
    if ns:
        cmd.append(f'--namespace={ns}')
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
    except Exception:  # noqa: BLE001
        return []
    out: list[str] = []
    for raw in (proc.stdout or '').splitlines():
        m = _JOURNAL_LINE.match(raw)
        if not m:
            continue  # `-- No entries --` 等 journalctl 自己的提示行
        ts, msg = m.group(1), m.group(2)
        if not msg.strip():
            continue
        out.append(f'{ts}Z {msg}' if timestamps else msg)
    return out


# 管理端**允许读写**的上游配置段。既是 `save_upstream_config` 的写入白名单，
# 也是 `load_upstream_config` 的**下发白名单**——两处必须是同一份，否则会出现
# 「能保存但读不回来」或「读得到却存不回去」的不一致。顶层其余键（api_key、
# auth_dir、state_file 等）一律不下发：它们是凭据或部署路径，界面不使用。
#
# `admin` 段：上游的运维管理端点开关（`admin.enabled`，默认 false），
# 上游状态位暂停对话转发。面板自动、批量签到会另行排除该账号。
# 必须可由界面开启：否则用户只能手改上游 config.json，而这条路的收益
# （保留签到与保活）正需要一个「顺手就能开」的入口，否则没人会去开。
_EDITABLE_SECTIONS = ('schedule', 'pool', 'cooldown', 'features',
                      'session_sticky', 'prompt', 'server', 'upstream', 'global',
                      'admin')


def _mask(v: str) -> str:
    if not v:
        return ''
    return v[:6] + '*' * max(0, len(v) - 10) + v[-4:] if len(v) > 12 else '******'


class _DuplicateKeys(dict):
    """普通 JSON 对象仍用 dict，只给含同名键的对象保留歧义信息。"""

    def __init__(self, items: list[tuple[str, object]]) -> None:
        super().__init__()
        self.duplicates = set()
        for key, value in items:
            if key in self:
                self.duplicates.add(key)
            self[key] = value


def _config_object(items: list[tuple[str, object]]) -> dict:
    obj = dict(items)
    return obj if len(obj) == len(items) else _DuplicateKeys(items)


def _duplicate_prompt_keys(cfg: dict) -> bool:
    """重写整份文件会把重复的键合并。遇到重复键时先请管理员修复。"""
    if isinstance(cfg, _DuplicateKeys) and 'prompt' in cfg.duplicates:
        return True
    prompt = cfg.get('prompt')
    if not isinstance(prompt, dict):
        return False
    rules = prompt.get('models')
    return (isinstance(prompt, _DuplicateKeys) or isinstance(rules, _DuplicateKeys)
            or (isinstance(rules, dict) and any(isinstance(r, _DuplicateKeys) for r in rules.values())))


def _prompt_revision(prompt: dict) -> str:
    """只比较提示词段，调度、线路等独立编辑不会触发冲突。"""
    value = json.dumps(prompt, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(value.encode('ascii')).hexdigest()


def _validated_prompt(cfg: dict) -> dict:
    """Go 接收忽略大小写的字段名。遇到歧义时隐藏整段，避免泄漏正文或覆盖原规则。"""
    if _duplicate_prompt_keys(cfg) or any(k != 'prompt' and k.casefold() == 'prompt' for k in cfg):
        raise ValueError('上游提示词配置存在重复键或大小写不规范，请检查配置文件')
    prompt = cfg.get('prompt', {})
    if not isinstance(prompt, dict):
        raise ValueError('prompt 必须是 JSON 对象')
    fields = ('mode', 'file', 'models')
    if any(k not in fields and k.casefold() in fields for k in prompt):
        raise ValueError('上游提示词字段名必须小写，请检查配置文件')
    # 仅回显面板支持的字段。手写的扩展字段保留在文件中，不下发到浏览器。
    known = {k: prompt[k] for k in fields if k in prompt}
    if isinstance(known.get('mode'), str) and not known['mode'].strip():
        known['mode'] = 'passthrough'
    return _sanitize_section('prompt', known)


def load_upstream_config(*, include_model_prompts: bool = False) -> dict:
    """读取 workbuddy2api 的 config.json，敏感字段一律掩码。

    读不到时返回 available=False 并附带原因，供前端明确提示并禁止保存，
    避免把空配置写回真实文件。

    注意：不返回原始配置对象。原始配置含上游 API Key、Upstash token 与
    设备风控 token 的明文，前端并不需要它们，不应通过接口下发。
    """
    path = config.UPSTREAM_CONFIG
    cfg: dict | None = None
    error: str | None = None

    if not path.is_file():
        error = f'未找到上游配置文件 {path}'
    else:
        try:
            loaded = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=_config_object)
            if isinstance(loaded, dict):
                cfg = loaded
            else:
                error = f'上游配置文件不是合法的 JSON 对象: {path}'
        except Exception as exc:  # noqa: BLE001
            error = f'上游配置文件解析失败: {exc}'

    if cfg is None:
        return {
            'available': False,
            'config_path': str(path),
            'auth_dir': str(config.AUTH_DIR),
            'error': error or '无法读取上游配置',
        }

    # **白名单**式往外发，而不是 `dict(cfg)` 之后逐个 pop 敏感键。
    #
    # 为什么必须反过来写：denylist 的失效模式是「上游加了一个新的密钥字段 →
    # 原样下发给任何登录用户（含只读的 viewer）」，而且**不会有任何报错**。
    # 白名单的失效模式则相反：新字段不显示，用户去上游改 —— 安全得多。
    # （实测确认过 denylist 的后果：往配置里塞一个未知的 *_secret 键，
    # 它会出现在接口响应里。）
    view: dict = {
        # 界面确实要用的非敏感顶层项
        k: cfg[k] for k in ('listen',) if k in cfg
    }
    # 顶层布尔开关：思考通道兜底（上游 reasoning_as_content）。
    # 缺省时按上游默认值 True 回显 —— 让界面显示「实际生效的状态」，
    # 而不是「文件里有没有这个键」。
    view['reasoning_as_content'] = cfg.get('reasoning_as_content', True) is not False
    # 只放界面能编辑的那些配置段（与 save_upstream_config 的允许集合一致）
    for section in _EDITABLE_SECTIONS:
        if section != 'prompt' and section in cfg and isinstance(cfg[section], dict):
            view[section] = cfg[section]
    try:
        prompt = _validated_prompt(cfg)
    except ValueError:
        view['prompt_invalid'] = True
    else:
        if include_model_prompts:
            view['prompt_revision'] = _prompt_revision(cfg.get('prompt', {}))
        else:
            prompt.pop('models', None)
        if 'prompt' in cfg:
            view['prompt'] = prompt

    if 'api_key' in cfg:
        view['api_key_masked'] = _mask(str(cfg.get('api_key') or ''))
    # 账号列表实际读取的是管理端自己的 AUTH_DIR，以此为准；上游若声明了不同目录则一并暴露
    upstream_auth_dir = cfg.get('auth_dir')
    view['auth_dir'] = str(config.AUTH_DIR)
    if upstream_auth_dir and str(upstream_auth_dir) != str(config.AUTH_DIR):
        view['upstream_auth_dir'] = str(upstream_auth_dir)

    # Upstash：token 属敏感信息，只回传「是否已配置」，不回传内容
    up = cfg.get('upstash')
    up = up if isinstance(up, dict) else {}
    token = str(up.get('token') or '')
    view['upstash'] = {
        'url': str(up.get('url') or ''),
        'has_token': bool(token),
        'token_masked': _mask(token) if token else '',
    }

    # 出站设备风控 token（upstream.device_token）同样是凭据：
    # 它相当于把一台可信设备的身份借出去，泄露可被他人复用。
    # 与 Upstash token 一样只回传「是否已配置」+ 掩码。
    upst = cfg.get('upstream')
    upst = upst if isinstance(upst, dict) else {}
    dev = str(upst.get('device_token') or '')
    if 'upstream' in view and isinstance(view['upstream'], dict):
        view['upstream'] = dict(view['upstream'])
        view['upstream'].pop('device_token', None)
    view['upstream'] = {
        **(view.get('upstream') if isinstance(view.get('upstream'), dict) else {}),
        'has_device_token': bool(dev),
        'device_token_masked': _mask(dev) if dev else '',
    }

    view['available'] = True
    view['config_path'] = str(path)
    return view


# 上游 config.json 的可视化字段类型约束：
#   *_hours 是 []int（整点数组），cooldown.* 是时长字符串（30s/10m/2h）
def _has_control_chars(v: str) -> bool:
    """是否含换行或控制字符（路径 / UA 这类单行文本不允许）。"""
    return any(ord(ch) < 32 for ch in v)


# 整点数组字段。上游 2026-09-14 起把 school（开学季）与 cat（夜猫）从宿主机
# crontab 迁入内置调度器，任务类型由 4 类变 6 类——这里必须同步，
# 否则设置页保存这两项会被当成未知键丢弃（白名单外的字段静默忽略）。
_HOURS_KEYS = ('checkin_hours', 'travel_hours', 'activity_hours', 'keepalive_hours',
               'school_hours', 'cat_hours')

# upstream 段里的单行文本字段（会做控制字符与长度校验）
_UPSTREAM_TEXT_KEYS = (
    'user_agent',          # 出站 UA 显式覆盖
    'client_version',      # WorkBuddy 客户端版本段
    'cli_version',         # CLI 版本段
    'client_name',         # 用量归属头 X-Product/X-IDE-Name/X-IDE-Type
    'device_token_file',   # 设备 token 文件路径
)
_UPSTREAM_TEXT_MAX = 512

# 整数/小数字段的取值范围：键 -> (最小, 最大, 单位)
# 上限不是洁癖——这些值直接决定上游的行为强度与成本（例如
# activity_report_count 决定每号每天发多少条对话）。前端的 max 只是
# 输入框属性，拦不住直接调接口，必须服务端兜底。
_INT_RANGES: dict[str, tuple[int, int, str]] = {
    'random_delay_minutes': (0, 60, '分钟'),
    'account_delay_min_seconds': (0, 600, '秒'),
    'account_delay_max_seconds': (0, 600, '秒'),
    'activity_report_count': (1, 50, '条'),
    'max_in_flight': (0, 64, '个'),
    # 国际版在途上限分档（上游 2680f4c）。**语义与 max_in_flight 不同**：那边
    # 0 = 不限制，这边的 0（含负数）在上游 config 归一化时被改成默认值 **2**
    # ——既不是「不限」，也不是「跟随 max_in_flight」（上游池子层的注释这么写，
    # 但归一化在它之前就把 0 换成了 2，实际生效的是 2）。前端文案按这个口径写。
    # 单独登记是为了享受同样的区间校验 —— 不登记的话它会被归到「未知键」
    # 原样透传，用户填个负数或超大值也能写进上游配置。
    'max_in_flight_global': (0, 64, '个'),
    # 保底积分（issue #364）：低于该值的账号只作最后候选。0 = 关闭。
    # 上限 100 万：官方单号积分远低于此，留足空间又不至于误填超大值。
    'credit_floor': (0, 1000000, '积分'),
    'breaker_threshold': (1, 100, '次'),
    # 连败降权阈值（上游 cf1e7e5 新增 pool.degrade_threshold，默认 5）：ErrClient 与
    # 传输层失败连续达此次数即临时出池。登记以享受同样的区间校验。
    # 另外两个同批新增的键（degrade_cooldown / degrade_cooldown_max）是时长字符串，
    # 已被下面「按 _cooldown 后缀走时长格式校验」那条规则覆盖，无需单独登记。
    'degrade_threshold': (1, 100, '次'),
    'idle_weight_max': (0, 1000, ''),
    'max_body_mb': (1, 256, 'MB'),
    # 上游首帧等待上限（issue #505）：聊天 SSE 从发出到拿到腾讯响应头的最长时间。
    # 上游默认 120 秒；长上下文首帧常在 110–130 秒，卡在 120 会随机 502。
    # 区间与前端输入框保持一致（30–600）。
    'header_timeout_seconds': (30, 600, '秒'),
}

_FLOAT_RANGES: dict[str, tuple[float, float, str]] = {
    'idle_weight_per_hour': (0.0, 100.0, ''),
}


def _check_int(key: str, raw: object) -> int:
    lo, hi, unit = _INT_RANGES[key]
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f'{key} 必须是整数')
    if not lo <= raw <= hi:
        raise ValueError(f'{key} 必须在 {lo}-{hi}{unit} 之间（收到 {raw}）')
    return raw


def _check_float(key: str, raw: object) -> float:
    lo, hi, unit = _FLOAT_RANGES[key]
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f'{key} 必须是数字')
    val = float(raw)
    if not lo <= val <= hi:
        raise ValueError(f'{key} 必须在 {lo}-{hi}{unit} 之间（收到 {raw}）')
    return val
# 上游用 Go time.ParseDuration，**不认 `d`**：写 `7d` 会让上游启动失败。
# 面板与后端必须用同一份口径，只放行 Go 能解析的 s/m/h。
_DURATION_RE = re.compile(r'^\d+\s*(s|m|h)$', re.IGNORECASE)


def _model_prompts(raw: object) -> dict:
    """与上游 internal/prompt.Rules.Validate 的 UTF-8 字节限制保持一致。"""
    if not isinstance(raw, dict) or len(raw) > 256:
        raise ValueError('prompt.models 必须是对象，最多 256 个模型')
    rules = {}
    total = 0
    for model, rule in raw.items():
        if (not isinstance(model, str) or not model or len(model.encode()) > 256
                or re.search(r'[\s\x00-\x1f\x7f-\x9f]', model)):
            raise ValueError('模型 ID 最多 256 字节，不能包含空白或控制字符')
        if not isinstance(rule, dict) or rule.keys() - {'mode', 'text'}:
            raise ValueError('模型规则仅支持 mode 和 text')
        mode, text = rule.get('mode'), rule.get('text', '')
        if mode not in ('passthrough', 'append', 'custom'):
            raise ValueError('模型提示词模式无效')
        if not isinstance(text, str) or '\x00' in text:
            raise ValueError('提示词必须为文本')
        if mode == 'passthrough':
            if text:
                raise ValueError('透传模式不接受提示词正文')
            rules[model] = {'mode': mode}
            continue
        size = len(text.encode())
        if not text.strip() or size > 65536:
            raise ValueError('每个模型的提示词不能为空，最多 64 KiB')
        total += size
        if total > 1048576:
            raise ValueError('模型提示词总大小不能超过 1 MiB')
        rules[model] = {'mode': mode, 'text': text}
    return rules


def _sanitize_section(section: str, incoming: dict) -> dict:
    """校验并归一化要写入的字段，挡住会把配置写坏的非法值。

    前端已经做了校验，这里再做一层兜底：错的数据宁可拒绝（抛错），
    也不要写进上游配置触发容器启动失败。
    """
    if section == 'prompt' and incoming.keys() - {'mode', 'file', 'models'}:
        raise ValueError('提示词配置仅支持小写的 mode、file 和 models')
    out = dict(incoming)
    for key, raw in incoming.items():
        if key in _HOURS_KEYS:
            if not isinstance(raw, list) or not all(
                isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= 23 for x in raw
            ):
                raise ValueError(f'{key} 必须是 0-23 的整点数组，例如 [9, 21]')
            if not raw:
                raise ValueError(f'{key} 至少要有一个时刻')
            out[key] = sorted({int(x) for x in raw})
        elif isinstance(raw, str) and (
            key.endswith(('_rate', '_rate_max', '_cooldown', '_cooldown_max'))
            or key in ('ttl', 'gc_interval')
        ):
            if not _DURATION_RE.match(raw.strip()):
                raise ValueError(f'{key} 时长格式有误，应为 30s / 10m / 2h')
            out[key] = raw.strip()
        elif section == 'prompt' and key == 'models':
            out[key] = _model_prompts(raw)
        elif section == 'prompt' and key == 'mode':
            # 上游对非法值是**启动报错**（cmd/server/config.go:429
            # 「prompt.mode: %q 不是合法值」），所以这里必须拦——填错就保存成功、
            # 然后上游起不来，正是本节注释里点名的最坏形态。
            # 可达路径：`POST /api/settings/upstream` 直接透传 body，不经前端表单。
            if not isinstance(raw, str):
                raise ValueError('系统提示词模式必须是字符串')
            val = raw.strip().lower()
            if val not in ('passthrough', 'custom', 'append'):
                raise ValueError('系统提示词模式只能是 passthrough / custom / append')
            out[key] = val
        elif section == 'prompt' and key == 'file':
            # 这是**文件路径**，不是提示词正文（issue #62）。上游对它是 fail-fast：
            # 路径非空但读不到 → 启动直接报错退出（其 normalizePrompt 注释写明
            # 「避免静默回落到内置默认」）。把正文粘进来会让上游进入 Restarting
            # 崩溃循环，整个反代不可用——实测就有用户这么踩了。
            #
            # 两条判据都来自「文件名不是正文」这个事实：
            #   · 含换行/控制字符 —— 路径不可能有；
            #   · 超过 255 字节 —— 文件名的硬上限（用户看到的报错就是 file name too long）。
            # 长度按**字节**算：中文一个字三字节，几十个字的提示词就超了。
            if not isinstance(raw, str):
                raise ValueError('提示词文件路径必须是字符串')
            val = raw
            if _has_control_chars(val):
                raise ValueError(
                    '这一栏要填文件路径，不是提示词正文。正文请先写进一个文件，'
                    '再填该文件在上游容器内的路径，例如 /app/data/prompt-custom.txt'
                )
            if len(val.encode('utf-8')) > 255:
                raise ValueError(
                    '文件路径不能超过 255 字节（文件名上限）——看起来是把提示词正文'
                    '粘进来了。正文请先写进一个文件，再填它的路径'
                )
            out[key] = val.strip()
        elif section == 'pool' and key == 'cost_explore_interval':
            # 成本档位条件探索的周期（上游 2026-09-17 新增，默认 "30m"）。
            #
            # 必须在这里拦：上游对它是 `time.ParseDuration` 失败即**启动报错**
            # （cmd/server/config.go:383 的 fail fast）。而它既不匹配上面那条按
            # `_cooldown`/`_rate` 后缀的规则，也不在下面两张区间表里 —— 不补这条
            # 就等于「填错也保存成功，然后上游起不来」，正是本节注释里点名的
            # 最坏形态。可达路径是 `POST /api/settings/upstream` 直接透传 body，
            # 不经过前端表单。
            #
            # **"0" 是合法值**（关停该特性，与上游 `CostExploreIntervalDur = 0` 一致），
            # 所以不能要求必须匹配时长格式。
            val = str(raw or '').strip()
            if val and val != '0' and not _DURATION_RE.match(val):
                raise ValueError('cost_explore_interval 时长格式有误，应为 30m / 1h；0 = 关停')
            out[key] = val
        elif section == 'pool' and key.casefold() in ('single_account', 'expiring_first'):
            # Go 对 JSON 字段名忽略大小写，不能让别名绕过布尔校验。
            if key != key.casefold() or not isinstance(raw, bool):
                raise ValueError(f'pool.{key.casefold()} 必须是 true 或 false，请使用小写字段名')
            out[key] = raw
        elif section == 'pool' and key.casefold() == 'active_account_limit':
            if key != 'active_account_limit' or not _valid_active_count(raw):
                raise ValueError('pool.active_account_limit 必须是 0 到 100 的整数，请使用小写字段名')
            out[key] = raw
        elif section == 'pool' and key == 'cross_realm':
            val = str(raw or '').strip().lower() or 'off'
            if val not in ('off', 'merge', 'cn_first'):
                raise ValueError('pool.cross_realm 只能是 off、merge 或 cn_first')
            out[key] = val
        elif section == 'pool' and key.casefold() == 'expiring_soon':
            # 快过期积分窗口（上游 2026-09-14 新增）：选号时优先消耗窗口内到期的
            # 积分。语义与普通时长不同——**空串或 "0" 表示禁用分桶**，不是非法值，
            # 所以不能套上面那条「必须匹配时长格式」的规则（否则用户没法关掉）。
            if key != 'expiring_soon' or not (isinstance(raw, str) or type(raw) is int and raw == 0):
                raise ValueError('pool.expiring_soon 需使用小写字段名和时长字符串')
            val = str(raw).strip()
            if val and val != '0':
                match = re.fullmatch(r'([0-9]{1,10})\s*([smhSMH])', val)
                if not match:
                    raise ValueError('expiring_soon 时长格式有误，应为 168h / 1h；留空或 0 = 禁用')
                # Go 的 time.ParseDuration 不接受大写、空格或超过 int64 纳秒的时长。
                unit = match[2].lower()
                if int(match[1]) * {'s': 1, 'm': 60, 'h': 3600}[unit] > 9_223_372_036:
                    raise ValueError('expiring_soon 时长超出上游可用范围')
                val = match[1] + unit
            out[key] = val
        elif section == 'cooldown' and key == 'credit_exhausted':
            # 积分耗尽冷却（issue #78，我们自己的上游补丁 0004）：空 = 旧行为
            # 「硬冷却到次日 04:00 等签到」，填了 = 只退出这一小段。
            #
            # 三条语义都必须和后端一致，否则就是「保存成功、然后上游起不来」：
            #   · 空串合法（= 不启用），所以不能要求必须匹配时长格式；
            #   · **"0" 非法** —— Go 的 ParseDuration 认 "0"，补丁里再判 d <= 0 报错。
            #     这一点与 expiring_soon / cost_explore_interval 相反（那两个 0 = 关闭），
            #     所以不能复用它们的那条分支；
            #   · 其余必须匹配 s/m/h（Go 不认 d）。
            val = str(raw or '').strip()
            if val:
                if not _DURATION_RE.match(val):
                    raise ValueError(
                        'credit_exhausted 时长格式有误：留空 = 冷却到次日 4 点；'
                        '填正时长如 10m / 1h（不支持 0，也不支持 d）'
                    )
                # 格式已过正则，所以一定能拆出「整数 + 单位」。
                digits = int(re.match(r'\d+', val).group())
                seconds = digits * {'s': 1, 'm': 60, 'h': 3600}[val[-1].lower()]
                # **`0s`/`0m`/`0h` 都能过 `_DURATION_RE`**（它只校验形状，不看取值）。
                # 补丁里对 `d <= 0` 是报错 —— 不在这里拦，用户会「保存成功、上游起不来」，
                # 正是本函数开头点名的那个最难查的形态。
                if seconds <= 0:
                    raise ValueError(
                        'credit_exhausted 不能填 0：留空 = 冷却到次日 4 点等签到恢复（默认），'
                        '或填正时长如 10m / 1h'
                    )
                # 上界防的是溢出：Go 的 ParseDuration 对超出上限的值同样报错（上游起不来）。
                # 一年对「积分冷却」早就等于「不启用」，不会挡住任何真实配置。
                if seconds > 365 * 24 * 3600:
                    raise ValueError('credit_exhausted 最多 8760h（一年）；想等于不启用就留空')
            out[key] = val
        elif key in _INT_RANGES:
            # 统一区间校验（activity_report_count 等；见 _INT_RANGES 注释）
            out[key] = _check_int(key, raw)
        elif key in _FLOAT_RANGES:
            out[key] = _check_float(key, raw)
        elif section == 'admin' and key == 'enabled':
            # 上游对这组配置有 **fail-fast**：`admin.enabled=true` 且 `api_key`
            # 为空时 normalize() 直接返回错误、拒绝启动（其 config.go 原话：
            # 「admin.enabled=true 但 api_key 为空：请设置 api_key 或将
            # admin.enabled 置 false」）。开关本意是「管理端点必须有鉴权」——
            # 未鉴权的 disable/revive 比读泄漏危险（可用性操作）。
            #
            # 所以这里必须拦：放行会得到「保存成功、然后上游起不来」这个最难查的
            # 形态（本函数注释里点名的正是它）。可达路径是直接 POST
            # /api/settings/upstream 透传 body，不经过前端表单。
            #
            # 判据用**落盘后的实际状态**：api_key 不在下发/写入白名单里，所以
            # 这里永远读现有配置来判，而不是假定它为空。
            if raw is True and not config.upstream_api_key().strip():
                raise ValueError(
                    '开启账号管理接口需要上游已设置 api_key（上游要求管理端点必须鉴权，'
                    '否则拒绝启动）。请先在上游 config.json 里设置 api_key')
            out[key] = bool(raw)
        elif section == 'upstream' and key == 'ua_style':
            # 上游对非法值是**启动报错**（normalize 里 switch 只有一个 default
            # 返回 error），所以这里必须白名单；否则「保存成功、重启后上游起不来」。
            val = str(raw or '').strip().lower()
            if val not in ('', 'desktop', 'cli'):
                raise ValueError('upstream.ua_style 只能是 desktop 或 cli（留空 = desktop）')
            out[key] = val
        elif section == 'upstream' and key in _UPSTREAM_TEXT_KEYS:
            # 单行文本：UA、客户端版本、用量归知名度、设备 token 文件路径
            val = str(raw or '').strip()
            if _has_control_chars(val):
                raise ValueError(f'upstream.{key} 不能包含换行或控制字符')
            if len(val) > _UPSTREAM_TEXT_MAX:
                raise ValueError(f'upstream.{key} 过长（上限 {_UPSTREAM_TEXT_MAX} 字符）')
            out[key] = val
        elif section == 'upstream' and key in ('passthrough_ip', 'gzip_body'):
            # 布尔开关先登记：未登记的键会被当成「未知键」静默忽略，用户在界面上
            # 关掉 gzip 却没生效（issue #297 的排障路径依赖这个开关）。
            if not isinstance(raw, bool):
                raise ValueError(f'upstream.{key} 必须是布尔值')
            out[key] = raw
        elif section == 'global' and key == 'enabled':
            # 逃生门开关：false = 锁死纯 CN（上游语义），必须是真布尔
            if not isinstance(raw, bool):
                raise ValueError('global.enabled 必须是布尔值')
            out[key] = raw
        elif section == 'global' and key in ('chat_base', 'billing_base'):
            # Base 地址：单行文本。留空 = 用内置默认（www.workbuddy.ai）
            val = str(raw or '').strip().rstrip('/')
            if _has_control_chars(val):
                raise ValueError(f'global.{key} 不能包含换行或控制字符')
            if len(val) > _UPSTREAM_TEXT_MAX:
                raise ValueError(f'global.{key} 过长（上限 {_UPSTREAM_TEXT_MAX} 字符）')
            if val and not val.startswith(('http://', 'https://')):
                # 上游是按 base + 路径拼接的，缺协议会拼出非法 URL
                raise ValueError(f'global.{key} 需以 http:// 或 https:// 开头')
            out[key] = val
        elif section == 'upstream' and key == 'device_token':
            # 敏感凭据，三种语义要分清：
            #   null   → 显式清除（配置里删掉该键）
            #   非空串 → 设为该值
            #   空串   → 保持原值不变（前端回显的是掩码，留空不能被当成清空）
            if raw is None:
                out['__delete__'] = True
                out.pop(key, None)
                continue
            tok = str(raw or '').strip()
            if _has_control_chars(tok):
                raise ValueError('upstream.device_token 不能包含换行或控制字符')
            # 上游读该文件时也有大小限制（>1KB 忽略），这里给个更保守的上限
            if len(tok) > _UPSTREAM_TEXT_MAX:
                raise ValueError(f'upstream.device_token 过长（上限 {_UPSTREAM_TEXT_MAX} 字符）')
            if tok:
                out[key] = tok
            else:
                out.pop(key, None)
    return out


class UpstreamConfigConflict(ValueError):
    """管理员读取设置后，另一个写入者已修改同一配置。"""


def _settings_except_watched(cfg: dict) -> str:
    """高级编辑器会提交整段配置。比较实际变动，区分布尔值与数字。"""
    rest = dict(cfg)
    rest.pop('prompt', None)
    pool = rest.get('pool', {})
    if isinstance(pool, dict):
        rest['pool'] = {k: v for k, v in pool.items() if k not in ('single_account', 'active_account_limit')
                        and not (k == 'expiring_first' and v is False)}
    return json.dumps(rest, sort_keys=True)


@upstream_config_lock()
def save_upstream_config(patch: dict, *, include_model_prompts: bool = False) -> dict:
    """仅允许改写面板支持的配置段，默认不回显模型提示词。

    配置读不到时直接拒绝，绝不基于空 dict 生成新文件覆盖真实配置。
    """
    path = config.UPSTREAM_CONFIG
    if not path.is_file():
        raise FileNotFoundError(f'未找到上游配置文件 {path}，已取消保存')

    # 进程内锁无法约束外部编辑。普通文件在原子替换前再核对一次，沿用特殊挂载的读写方式。
    before = path.lstat()
    try:
        cfg = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=_config_object)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f'上游配置文件解析失败，已取消保存: {exc}') from exc
    if not isinstance(cfg, dict):
        raise ValueError('上游配置文件不是合法的 JSON 对象，已取消保存')

    if _duplicate_prompt_keys(cfg):
        raise ValueError('上游提示词配置存在重复键，请先检查配置文件，已取消保存')
    if any(k != 'prompt' and k.casefold() == 'prompt' for k in patch):
        raise ValueError('请使用小写的 prompt 字段名')
    if 'prompt' in patch:
        if not isinstance(patch['prompt'], dict):
            raise ValueError('prompt 必须是 JSON 对象')
        _validated_prompt(cfg)
    if 'expected_prompt_revision' in patch:
        revision = patch['expected_prompt_revision']
        if 'prompt' not in patch or not isinstance(revision, str) or not revision:
            raise ValueError('expected_prompt_revision 必须是与 prompt 一起提交的非空字符串')
        if _prompt_revision(cfg.get('prompt', {})) != revision:
            raise UpstreamConfigConflict('提示词已被其他操作修改，请刷新页面后重新核对')

    pool = patch.get('pool', {})
    if not isinstance(pool, dict) or ('pool' in patch and not isinstance(cfg.get('pool', {}), dict)):
        raise ValueError('pool 必须是 JSON 对象')
    if any(k != k.casefold() and k.casefold() in ('pool', 'expected_active_account_limit') for k in patch):
        raise ValueError('请使用小写的 pool 和 expected_active_account_limit 字段名')
    saved_pool = cfg.get('pool', {})
    # 重新序列化会把重复的键合并，不能在修改其他字段时顺带改写接单上限。
    if ((isinstance(cfg, _DuplicateKeys) and 'pool' in cfg.duplicates)
            or (isinstance(saved_pool, _DuplicateKeys) and 'active_account_limit' in saved_pool.duplicates)):
        raise ValueError('上游配置中的 pool 或 active_account_limit 重复，请先检查配置文件')
    if 'active_account_limit' in pool and any(k != 'pool' and k.casefold() == 'pool' for k in cfg):
        raise ValueError('上游配置中的 pool 字段名必须小写，请先检查配置文件')
    if 'expected_active_account_limit' in patch:
        expected = patch['expected_active_account_limit']
        if 'active_account_limit' not in pool or not _valid_active_count(expected):
            raise ValueError('expected_active_account_limit 必须与 pool.active_account_limit 一起提交，且为 0 到 100 的整数')
        actual = saved_pool.get('active_account_limit', 0)
        if not _valid_active_count(actual) or actual != expected:
            raise UpstreamConfigConflict('固定接单人数已被其他操作修改，请刷新页面后重试')
    for switch, label in (('single_account', '单账号'), ('expiring_first', '临期积分优先')):
        guard = 'expected_' + switch
        if guard in patch:
            expected = patch[guard]
            if switch not in pool or not isinstance(expected, bool):
                raise ValueError(f'{guard} 必须是与 pool.{switch} 一起提交的布尔值')
            if saved_pool.get(switch, False) is not expected:
                raise UpstreamConfigConflict(f'{label}设置已被其他操作修改，请刷新页面后重试')
    for field in ('single_account', 'active_account_limit', 'expiring_first', 'expiring_soon'):
        if field in pool and any(k.casefold() == field and k != field for k in saved_pool):
            raise ValueError(f'上游配置中的 pool.{field} 字段名必须小写，请先检查配置文件')
    watched = 'single_account' in pool or 'active_account_limit' in pool or 'prompt' in patch
    previous = _settings_except_watched(cfg) if watched else None

    for field in _EDITABLE_SECTIONS:
        if field in patch and isinstance(patch[field], dict):
            cfg.setdefault(field, {})
            clean = _sanitize_section(field, patch[field])
            # __delete__ 表示调用方要求显式删除某些敏感键（见 _sanitize_section）
            if clean.pop('__delete__', False):
                cfg[field].pop('device_token', None)
            cfg[field].update(clean)

    # 提示词段联动校验（issue #498）：custom/append 必须配 prompt.file。
    # 上游已移除内置人设，file 留空只会回落到一句中性兜底——用户显式选了
    # custom/append 却没给文件，多半是漏填；静默接受的结果是每条请求的
    # system 都被换成通用提示词，很难发现。按**落盘后的实际状态**判：
    # 前端只提交改动字段，单独改 mode 时 file 可能还是旧值，必须合并后再看。
    #
    # 只在本次 patch **确实带了 prompt 段**时校验：老配置可能正停在
    # custom + 空文件（升级前留下的），用户改签到时不该被一个他没碰的字段拦住。
    if isinstance(patch.get('prompt'), dict) and patch['prompt'].keys() != {'models'}:
        prompt_cfg = cfg.get('prompt')
        if isinstance(prompt_cfg, dict):
            mode = str(prompt_cfg.get('mode') or 'passthrough').strip().lower()
            prompt_file = str(prompt_cfg.get('file') or '').strip()
            if mode in ('custom', 'append') and not prompt_file:
                raise ValueError(
                    f'系统提示词模式选了 {mode}，但「自定义提示词文件」为空：请填写上游容器内'
                    '可读的文件路径（例如 /app/data/prompt-custom.txt）；不需要自定义提示词'
                    '请先把模式改回 passthrough'
                )

    # 顶层布尔开关：思考通道兜底（reasoning_as_content）。
    # 它不是任何配置段的成员，所以不能走上面的段循环 —— 塞进段里会写到
    # config.json 的错误路径，上游读到的是未知键，改了等于没改。
    if 'reasoning_as_content' in patch:
        raw = patch['reasoning_as_content']
        # 只接受真布尔：字符串 "false" 在 Go 侧解析 json 时是类型错误，
        # 会让上游启动失败，这里必须拦住而不是"尽量转换"。
        if not isinstance(raw, bool):
            raise ValueError('reasoning_as_content 必须是 true 或 false')
        cfg['reasoning_as_content'] = raw

    if isinstance(patch.get('schedule'), dict) and any(
        key in patch['schedule'] for key in ('account_delay_min_seconds', 'account_delay_max_seconds')
    ):
        schedule = cfg['schedule']
        minimum = _check_int('account_delay_min_seconds', schedule.get('account_delay_min_seconds', 0))
        maximum = _check_int('account_delay_max_seconds', schedule.get('account_delay_max_seconds', 0))
        if minimum > maximum:
            raise ValueError('账号最短间隔不能大于最长间隔')

    if 'upstash' in patch and isinstance(patch['upstash'], dict):
        incoming = patch['upstash']
        current = cfg.get('upstash')
        current = current if isinstance(current, dict) else {}

        if incoming.get('clear'):
            # 显式关闭：清空 url 与 token
            current = {'url': '', 'token': ''}
        else:
            if 'url' in incoming:
                current['url'] = str(incoming.get('url') or '').strip()
            # token 只在传入非空值时替换：前端回显的是掩码，
            # 留空即表示「保持不变」，避免误清空已配置的凭据
            if str(incoming.get('token') or '').strip():
                current['token'] = str(incoming['token']).strip()

        cfg['upstash'] = {
            'url': str(current.get('url') or ''),
            'token': str(current.get('token') or ''),
        }

    # 原子写（issue：审计 2026-10-18）：直接 write_text 会先截断再写，保存的瞬间
    # 并发的网关请求可能读到半截文件（api_key / 代理线路回退为空），进程崩溃还会
    # 留下坏配置。与账号文件同一套 tmp + os.replace。
    from .tencent import AuthFileChangedError, _atomic_write_json
    try:
        _atomic_write_json(path, cfg, expected=before if S_ISREG(before.st_mode) else None)
    except AuthFileChangedError as exc:
        raise UpstreamConfigConflict('上游配置已被其他进程修改，请刷新页面后重新核对') from exc
    # 保存后立即让 realm 的配置缓存失效：否则 global.enabled / 两个 base 的改动
    # 最长要 10 秒后才生效，用户会以为没保存成功
    _realm.invalidate()
    result = load_upstream_config(include_model_prompts=include_model_prompts)
    # 同一把锁内核对回读结果。文件也可能被其他进程替换，不能把对方的版本当作本次回执。
    if (include_model_prompts and 'prompt' in patch
            and result.get('prompt_revision') != _prompt_revision(cfg['prompt'])):
        raise UpstreamConfigConflict('未能确认本次提示词已保存，请刷新页面后重新核对')
    if 'active_account_limit' in pool:
        actual = result.get('pool', {}).get('active_account_limit')
        if not _valid_active_count(actual) or actual != pool['active_account_limit']:
            raise UpstreamConfigConflict('未能确认本次固定接单人数已保存，请刷新页面后重新核对')
    if watched and previous == _settings_except_watched(cfg):
        result['_watched_only'] = True
    return result


# ── Upstash 连通性检测 ───────────────────────────────────
def _upstash_rest_base(url: str) -> str | None:
    """把各种写法归一化为 Upstash REST 根地址。

    支持：https://xxx.upstash.io / xxx.upstash.io / rediss://default:tok@xxx.upstash.io:6379
    与 workbuddy2api 的 normalizeURL 保持一致的思路。

    **只做字符串归一化，不做安全判定**：调用方（test_upstash）必须再过一道
    `_reject_internal_host`，否则这里返回的任意主机会被服务端真的请求出去。
    """
    raw = (url or '').strip()
    if not raw:
        return None
    # 去掉 scheme
    if '://' in raw:
        scheme, rest = raw.split('://', 1)
        if scheme.lower() in ('rediss', 'redis'):
            # rediss://user:pass@host:port -> 取 host
            host = rest.rsplit('@', 1)[-1]
            host = host.split(':', 1)[0]
            return f'https://{host}' if host else None
        # https://host/... -> 取 host
        host = rest.split('/', 1)[0].split(':', 1)[0]
        return f'https://{host}' if host else None
    host = raw.split('/', 1)[0].split(':', 1)[0]
    return f'https://{host}' if host else None


# 明确禁止的主机名（云平台元数据服务：SSRF 的头号目标）
_BLOCKED_HOSTNAMES = (
    'metadata.google.internal',
    'metadata.tencentyun.com',
    'metadata',
    'instance-data',
)


def _is_internal_addr(addr: ipaddress._BaseAddress) -> bool:
    """回环 / 私有 / 链路本地（含云元数据 169.254.169.254）/ 保留 / 组播 / 未指定。"""
    return bool(addr.is_loopback or addr.is_private or addr.is_link_local
                or addr.is_reserved or addr.is_multicast or addr.is_unspecified)


def _reject_internal_host(host: str) -> str | None:
    """判断主机是否指向内网/本机/元数据服务；是则返回拒绝原因，否则 None。

    为什么必须拦：这是个**服务端代发起请求**的接口（SSRF）。它拿用户给的地址
    去 POST，再把响应片段回显给调用方。若不拦，管理员账号（或被提权到此的
    攻击者）就能用它探测内网、甚至读取云元数据端点（`169.254.169.254` /
    `metadata.tencentyun.com` —— 后者常能拿到实例临时凭证）。

    管理员权限不等于「可以随便发请求」：这类探测是典型的**提权后利用**步骤，
    纵深防御应当在这里就断掉。

    注意允许自定义 Redis 服务商（如自建 Upstash 兼容服务）：所以不是白名单
    域名，而是**排除内网与元数据**——公网主机名/IP 一律放行。

    实现要点（逐条都对应一个实测可绕过的写法，别简化回去）：

      1. **先剥 userinfo**：`https://evil@127.0.0.1` 里真正被连接的是 `127.0.0.1`
         （httpx 会把 `evil@` 当认证信息），而按字符串看它不是 IP 字面量 ——
         不剥就会放行。
      2. **`localhost` 与 `*.localhost` 必须显式拦**：它不是 IP 字面量，
         但解析到回环（RFC 6761 规定 localhost 恒为回环）。
      3. **域名要真的解析再判断**：`127.0.0.1.nip.io` 这类通配 DNS 指向内网，
         纯字符串判断看不出来。
      4. **解析失败按拒绝处理**（fail-closed）：拿不准就不要发请求。
         `test_upstash` 本来就是要探测连通性，拒掉一个解析不出的域名不损失功能。

    已知取舍：

      * 解析与请求之间理论上有 TOCTOU 窗口（DNS 可返回不同结果）。这里不做
        「解析后固定 IP 再连接」——那需要自己管连接池，复杂度远高于收益；
        攻击者要利用它得先控制被解析域名的 DNS，而那已超出本接口的威胁边界。
      * **自建在私网里的 Upstash 兼容服务会被拒**。这是有意的：本接口的职责
        是探测公网 Redis 服务，放行私网地址就等于给出一个内网探针。原实现
        本来就拦私网 IP 字面量（只是漏了「域名解析到私网」这条），所以这不算
        能力回退，只是把同一个口径补齐。确有私网需求时应改用部署侧的网络策略，
        而不是放开这里。
      * DNS 查询失败时**放行**（fail-open），而不是拒绝。这一点与直觉相反，
        但在这里是对的：解析不出来的域名，紧接着的 httpx 请求会**用同一个解析器**
        再解析一次、同样失败 —— 也就是说根本连不上，放行不产生 SSRF 风险。
        若改成 fail-closed，代价是「DNS 一时抽风 → 连通性测试报无法解析」，
        以及**测试环境/离线环境里任何域名都测不了**（我们的假主机名就因此挂掉），
        换来的是一个不存在攻击面。已知取舍里 DNS rebinding 的窗口本就不在本
        接口的威胁边界内（需要攻击者控制域名解析）。
    """
    # 剥 userinfo（取最后一个 @ 之后的部分）与端口；去掉 IPv6 字面量的方括号
    h = (host or '').strip().rsplit('@', 1)[-1].strip()
    h = h.strip('[]').lower()
    if not h:
        return '地址为空'
    # 端口：IPv6 已去括号，剩下的冒号只可能是「host:port」
    if h.count(':') == 1:
        h = h.split(':', 1)[0]
    if not h:
        return '地址为空'
    if h in _BLOCKED_HOSTNAMES or h.endswith('.internal') or h.endswith('.local'):
        return f'{host} 是不允许探测的内部地址'
    if h == 'localhost' or h.endswith('.localhost'):
        return f'{host} 是不允许探测的内部地址'

    # 明文 IP：直接判段
    try:
        addr = ipaddress.ip_address(h)
    except ValueError:
        addr = None
    if addr is not None:
        if _is_internal_addr(addr):
            return f'{host} 是不允许探测的内部地址'
        return None

    # 域名：解析后逐个地址判断（任一落在内网即拒）。
    #
    # 解析失败 → 放行（见 docstring 的说明：解析不出的域名，接下来那次请求也会
    # 解析失败，连不上就不存在 SSRF）。这里只关心「解析出来的地址是否内网」。
    try:
        infos = socket.getaddrinfo(h, None)
    except Exception:  # noqa: BLE001
        return None
    for info in infos:
        try:
            resolved = ipaddress.ip_address(info[4][0])
        except (ValueError, IndexError):
            continue
        if _is_internal_addr(resolved):
            return f'{host} 解析到内部地址 {resolved}，不允许探测'
    return None


_REDIS_SCHEMES = ('redis', 'rediss')


def _redis_target(url: str) -> dict | None:
    """把 redis:// / rediss:// 地址拆成 (scheme, host, port, username, password)。

    只认标准写法，不做安全判定（与 `_upstash_rest_base` 同一条约定：判定在调用方）：
      redis://host:6379          redis://:密码@host:6379/0
      redis://用户名:密码@host:6379   rediss://host:6380（TLS）
    非 redis/rediss 的 scheme 返回 None —— 那条路走 Upstash REST。
    """
    raw = (url or '').strip()
    if '://' not in raw:
        return None
    scheme, rest = raw.split('://', 1)
    scheme = scheme.lower()
    if scheme not in _REDIS_SCHEMES:
        return None
    userinfo, _, hostpart = rest.rpartition('@')
    hostpart = hostpart.split('/', 1)[0]          # 去掉 /0 这类 db 序号（PING 不挑库）
    host, _, port = hostpart.rpartition(':')
    if not host:                                  # 没写端口
        host, port = hostpart, ''
    username = password = ''
    if userinfo:
        username, sep, password = userinfo.partition(':')
        if not sep:                               # redis://user@host：只有用户名
            username, password = userinfo, ''
    return {
        'scheme': scheme,
        'host': host.strip(),
        'port': int(port) if port.strip().isdigit() else 6379,
        'username': username,
        'password': password,
    }


def _resp_command(*parts: str) -> bytes:
    """按 RESP 数组编码一条命令（内联命令在密码含空格/二进制时不安全）。"""
    out = [f'*{len(parts)}\r\n'.encode()]
    for part in parts:
        raw = part.encode('utf-8')
        out.append(b'$%d\r\n%s\r\n' % (len(raw), raw))
    return b''.join(out)


async def _resp_read_reply(reader: asyncio.StreamReader) -> tuple[str, str]:
    """读一条 RESP 回复 → (kind, text)。kind ∈ {'+', '-', ':', '$', '*'}。"""
    line = (await reader.readline()).decode('utf-8', 'replace').rstrip('\r\n')
    if not line:
        raise ConnectionError('连接被对端关闭')
    kind, body = line[0], line[1:]
    if kind == '$':                               # 批量字符串：还要读正文
        size = int(body or -1)
        if size < 0:
            return kind, ''
        data = await reader.readexactly(size + 2)
        return kind, data[:-2].decode('utf-8', 'replace')
    if kind == '*':                               # 数组：这里只关心有没有报错
        return kind, body
    return kind, body


async def _redis_ping(url: str, timeout: float = 5.0) -> tuple[bool, str]:
    """用 RESP 协议真发一个 PING —— 自建 Redis 的连通性只能这样验。

    为什么**不套用** REST 那套「只放行公网」的判定：自建 Redis 在私网、甚至回环
    （宿主机原生部署就是 127.0.0.1:6379）都是正常形态，而这条路上探测的地址本就
    是用户自己填给上游用的存储地址；拦掉的话按钮就变成必现误报 —— 明明上游连得
    上，面板却说地址不允许（issue #125）。元数据主机名仍然拒绝（见 `_BLOCKED_HOSTNAMES`），
    那是最小的一块高风险面，且不影响任何正常部署。
    """
    target = _redis_target(url)
    if not target or not target['host']:
        return False, '请先填写 Redis 地址'
    host = target['host']
    if host.strip().lower() in _BLOCKED_HOSTNAMES:
        return False, f'{host} 是不允许探测的内部地址'

    ssl_ctx = ssl.create_default_context() if target['scheme'] == 'rediss' else None
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, target['port'], ssl=ssl_ctx), timeout)
    except asyncio.TimeoutError:
        return False, f'无法连接：{host}:{target["port"]} 超时'
    except Exception as exc:  # noqa: BLE001
        return False, f'无法连接：{_err_text(exc)}'

    try:
        if target['password']:
            # 新老服务端都要能用：给了用户名（且不是 default）才发三参数 AUTH
            # （Redis 6+ 的 ACL 写法），否则用两参数 —— 老版本只认这一种。
            if target['username'] and target['username'] != 'default':
                writer.write(_resp_command('AUTH', target['username'], target['password']))
            else:
                writer.write(_resp_command('AUTH', target['password']))
            await writer.drain()
            kind, body = await asyncio.wait_for(_resp_read_reply(reader), timeout)
            if kind == '-':
                return False, f'认证失败：{body[:80]}'
        writer.write(_resp_command('PING'))
        await writer.drain()
        kind, body = await asyncio.wait_for(_resp_read_reply(reader), timeout)
        if kind == '-':
            return False, f'Redis 返回错误：{body[:80]}'
        if kind == '+' and body.strip().upper() == 'PONG':
            return True, '连接正常（PONG）'
        return True, f'已连通，响应：{body[:60]}'
    except asyncio.TimeoutError:
        return False, '无法连接：等待响应超时'
    except Exception as exc:  # noqa: BLE001
        return False, f'无法连接：{_err_text(exc)}'
    finally:
        try:
            writer.close()
            await asyncio.wait_for(writer.wait_closed(), 2)
        except Exception:  # noqa: BLE001
            pass


async def test_upstash(url: str, token: str | None = None) -> tuple[bool, str]:
    """探测 Redis 存储的连通性，按地址形态分流：

      · `redis://` / `rediss://` → 真发 RESP `PING`（自建 Redis 的验法，见 `_redis_ping`）；
      · 其余（`https://` 的 Upstash REST）→ POST `/ping` + Bearer Token。

    安全：**REST 分支**的地址经 `_reject_internal_host` 过滤——它是「服务端代发
    请求并回显响应片段」，不能打到内网或云元数据端点（SSRF）。RESP 分支不套这套
    判定（自建 Redis 在私网/回环是正常形态，见 `_redis_ping` 的说明），只拒元数据
    主机名。
    """
    if (url or '').strip().lower().startswith(_REDIS_SCHEMES):
        return await _redis_ping(url)
    base = _upstash_rest_base(url)
    if not base:
        return False, '请先填写 Upstash 地址'
    host = base.split('://', 1)[-1].split('/', 1)[0]
    blocked = _reject_internal_host(host)
    if blocked:
        return False, blocked

    if not token:
        # 用**已保存**的 Token 时，地址也必须是已保存的那一个：只允许测保存过的
        # 组合，不允许「拿存好的 Token 去请求任意公网地址」。否则管理端（或
        # admin scope 的 API Token）传入自己的服务器地址、token 留空，就能把
        # 配置里的 Upstash Token 以 Authorization 头带出去（审计 2026-10-18）。
        try:
            cfg = json.loads(config.UPSTREAM_CONFIG.read_text(encoding='utf-8'))
            saved = (cfg.get('upstash') or {}) if isinstance(cfg, dict) else {}
            saved_base = _upstash_rest_base(str(saved.get('url') or ''))
            if not saved_base or saved_base != base:
                return False, ('未提供 Token，且地址与已保存的不一致 —— '
                               '请填写 Token 后再测试（不会把已存 Token 发往新地址）')
            token = str(saved.get('token') or '')
        except Exception:  # noqa: BLE001
            token = ''
    if not token:
        return False, '缺少 Upstash Token'

    try:
        async with config.http_client(10, connect=5) as client:
            resp = await client.post(
                f'{base}/ping',
                headers={'Authorization': f'Bearer {token}'},
            )
        if resp.status_code == 401:
            return False, 'Token 无效（401）'
        if resp.status_code >= 400:
            return False, f'Upstash 返回 {resp.status_code}'
        body = resp.text.strip()
        if 'PONG' in body.upper():
            return True, '连接正常（PONG）'
        return True, f'已连通，响应：{body[:60]}'
    except Exception as exc:  # noqa: BLE001
        return False, f'无法连接：{_err_text(exc)}'

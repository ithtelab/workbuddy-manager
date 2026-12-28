"""账号文件、导入和消费准入共用的余额保留值约束（#599）。"""
from __future__ import annotations

import json
import logging
import time
from collections import Counter
from collections.abc import Iterable
from functools import lru_cache

CREDIT_RESERVE_MAX = 1_000_000
CREDIT_RESERVE_CONFLICT = '同一 UID 有多个启用的账号文件，请移出或停用重复文件后再设置保留积分'


class CreditReserveConflict(ValueError):
    """同一 UID 在该分组有多个活动文件。"""


def validate_credit_reserve(value: object) -> int:
    """只接受 JSON 整数。缺省值由读文件的一方提供，显式 null 不能关闭保护。"""
    if type(value) is not int or not 0 <= value <= CREDIT_RESERVE_MAX:
        raise ValueError(f'credit_reserve 必须是 0 到 {CREDIT_RESERVE_MAX} 之间的整数')
    return value


class _RepeatedKeys(dict):
    """先保留字符串键的重复信息，等识别出账号条目再校验，允许批量逐条导入。"""

    repeated: set[str]


_ALIASES = {
    'uid': 'user_id', 'enterpriseId': 'enterprise_id',
    'accessToken': 'access_token', 'refreshToken': 'refresh_token',
    'expiresAt': 'expires_at', 'expiresIn': 'expires_in', 'refresh_succeeded_at': 'refreshSucceededAt',
}
_CANONICAL = {key: field for field, alias in _ALIASES.items() for key in (field, alias)}
_IDENTITY_KEYS = frozenset({
    'accounts', 'account', 'auth', 'device_token', 'domain', 'realm', 'proxy', 'proxy_session', *_CANONICAL,
})
_FOLDED_IDENTITY_KEYS = frozenset(key.casefold() for key in _IDENTITY_KEYS)


def _account_object(pairs: list[tuple[str, object]]) -> dict:
    obj = dict(pairs)
    if len(pairs) == len(obj):
        return obj
    marked = _RepeatedKeys(obj)
    counts = Counter(key for key, _ in pairs)
    marked.repeated = {key for key, count in counts.items() if count > 1}
    return marked


def validate_account_keys(raw: object) -> None:
    """避免不同解析器读到不同凭证，保留值只检查账号顶层，忽略扩展元数据。"""
    if not isinstance(raw, dict):
        return
    if (isinstance(raw, _RepeatedKeys) and 'credit_reserve' in raw.repeated) or any(
            key != 'credit_reserve' and key.casefold() == 'credit_reserve' for key in raw):
        raise ValueError('账号的 credit_reserve 字段重复或大小写不正确')
    for source in (raw, raw.get('account'), raw.get('auth')):
        if not isinstance(source, dict):
            continue
        if (isinstance(source, _RepeatedKeys) and source.repeated & _IDENTITY_KEYS) or any(
                key not in _IDENTITY_KEYS and key.casefold() in _FOLDED_IDENTITY_KEYS for key in source):
            raise ValueError('账号身份或凭证字段重复或大小写不正确')


def _stored_time(value: object, *, duration: bool = False) -> int:
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 19:
        value = int(value)
    if type(value) is not int or value < 0:
        return -1
    if not duration and value >= 10**12:
        value //= 1000
    return value if value <= 253402300799 else -1


def _older_mirror(raw: dict, values: dict[str, set], conflicts: list[str]) -> bool:
    # v2.16.0 的部分旧文件只更新了标准嵌套凭证，导出工具留下的别名可能没有同步。
    # 只有明确的先后证据才能采纳两端都首选的整套凭证。不能从旧字段补齐缺项。
    from .realm import stored_realm
    from .tencent import _valid_refresh_token

    account, auth = raw.get('account'), raw.get('auth')
    if 'account' not in raw and 'auth' not in raw and conflicts == ['refresh_succeeded_at']:
        # 旧版扁平续期已同步双令牌和有效期，唯独漏写了顶层 refreshSucceededAt。
        account = auth = raw
    if not isinstance(account, dict) or not isinstance(auth, dict):
        return False
    if not (isinstance(account.get('uid'), str) and account['uid'].strip()
            and _valid_refresh_token(auth.get('accessToken')) and _valid_refresh_token(auth.get('refreshToken'))):
        return False
    stored_realm(raw)
    issued, expires = _stored_time(raw.get('refresh_succeeded_at')), _stored_time(auth.get('expiresAt'))
    if not (0 < issued <= time.time() and issued < expires):
        return False
    stamps, deadlines = values['refresh_succeeded_at'], values['expiresAt']
    return (max(stamps) == issued and max(deadlines) == expires
            and (min(stamps) < issued or min(deadlines) < issued))


@lru_cache(maxsize=8)
def _conflict_hint(field: str) -> str:
    # 同一轮列表和巡检可能多次读取。仅记录固定字段名，不把文件名、UID 或凭证放入日志。
    message = (f'账号文件的 {field} 存在冲突，已暂停读取。请先备份，再核对顶层、account 和 auth '
               '中的同名或别名字段，保留同一账号最近一次完整登录的内容。')
    logging.getLogger(__name__).warning(message)
    return message


def _check_stored_aliases(raw: dict) -> None:
    values: dict[str, set] = {}
    for source in (raw, raw.get('account'), raw.get('auth')):
        if not isinstance(source, dict):
            continue
        for key, value in source.items():
            field = _CANONICAL.get(key)
            if not field or value in (None, ''):
                continue
            if field in ('expiresAt', 'expiresIn', 'refresh_succeeded_at'):
                value = _stored_time(value, duration=field == 'expiresIn')
                if value == 0:  # 旧文件中的 0 表示未知。
                    continue
            elif field in ('uid', 'enterpriseId') and type(value) is int:
                value = str(value)
            elif not isinstance(value, str):
                value = -1
            values.setdefault(field, set()).add(value)
    conflicts = [field for field in _ALIASES if len(values.get(field, ())) > 1]
    if not conflicts:
        return
    if ('uid' in conflicts or 'enterpriseId' in conflicts or any(-1 in group for group in values.values())
            or not _older_mirror(raw, values, conflicts)):
        raise ValueError(_conflict_hint(conflicts[0]))


def sync_credential_aliases(raw: dict, auth: dict, fields: dict) -> None:
    """只同步已有的兼容字段，不在新的位置复制凭证。"""
    # 只有 RT 换发但 AT 失效时仅写 RT。完整续期也修正沿用旧 RT 时残留的别名。
    refreshed = 'refresh_succeeded_at' in fields
    values = {key: auth[key] for key in ('accessToken', 'refreshToken', 'expiresAt')
              if _ALIASES[key] in fields or (refreshed and auth.get(key))}
    if refreshed:
        issued = _stored_time(fields['refresh_succeeded_at'])
        values['refresh_succeeded_at'] = fields['refresh_succeeded_at']
        values['expiresIn'] = max(0, _stored_time(auth.get('expiresAt')) - issued) if issued > 0 else 0
    if 'domain' in fields:
        values['domain'] = fields['domain']
    for source in (raw, raw.get('auth'), raw.get('account')):
        if isinstance(source, dict):
            for key in source:
                field = _CANONICAL.get(key, key)
                if field in values and source[key] not in (None, ''):
                    source[key] = values[field]


def load_account_json(text: str | bytes, *, upload: bool = False) -> object:
    """读取单个账号或上传包。数组和 accounts 包装下的每个条目由导入端分别校验。"""
    raw = json.loads(text, object_pairs_hook=_account_object)
    validate_account_keys(raw)
    if not upload and isinstance(raw, dict):
        _check_stored_aliases(raw)
    return raw


def conflicted_uids(accounts: Iterable[dict]) -> set[str]:
    """仅对有保留设置的重复活动账号报冲突，未配置的旧账号池保持原有行为。"""
    seen: set[str] = set()
    duplicates: set[str] = set()
    protected: set[str] = set()
    for row in accounts:
        if row.get('disabled_by_panel') or str(row.get('file') or '').endswith('.disabled'):
            continue
        uid = str(row.get('uid') or '').strip()
        if not uid:
            continue
        if uid in seen:
            duplicates.add(uid)
        seen.add(uid)
        reserve = row.get('credit_reserve', 0)
        if type(reserve) is int and reserve > 0:
            protected.add(uid)
    return duplicates & protected

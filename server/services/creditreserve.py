"""账号文件、导入和消费准入共用的余额保留值约束（#599）。"""
from __future__ import annotations

import json
from collections.abc import Iterable

CREDIT_RESERVE_MAX = 1_000_000
CREDIT_RESERVE_CONFLICT = '同一 UID 有多个启用的账号文件，请移出或停用重复文件后再设置保留积分'


class CreditReserveConflict(ValueError):
    """同一 UID 在该分组有多个活动文件。"""


def validate_credit_reserve(value: object) -> int:
    """只接受 JSON 整数。缺省值由读文件的一方提供，显式 null 不能关闭保护。"""
    if type(value) is not int or not 0 <= value <= CREDIT_RESERVE_MAX:
        raise ValueError(f'credit_reserve 必须是 0 到 {CREDIT_RESERVE_MAX} 之间的整数')
    return value


class _DuplicateReserve(dict):
    """在识别账号条目前保留重复键标记，不把嵌套元数据当成账号配置。"""


def _account_object(pairs: list[tuple[str, object]]) -> dict:
    obj = dict(pairs)
    if len(pairs) != len(obj) and sum(key == 'credit_reserve' for key, _ in pairs) > 1:
        return _DuplicateReserve(obj)
    return obj


def validate_account_keys(raw: object) -> None:
    """Go 对账号顶层保留键严格区分大小写，且不能让后一个 0 覆盖前一个正值。"""
    if isinstance(raw, _DuplicateReserve) or (isinstance(raw, dict) and any(
            key != 'credit_reserve' and key.casefold() == 'credit_reserve' for key in raw)):
        raise ValueError('账号的 credit_reserve 字段重复或大小写不正确')


def load_account_json(text: str | bytes) -> object:
    """读取单个账号或上传包。数组和 accounts 包装下的每个条目由导入端分别校验。"""
    raw = json.loads(text, object_pairs_hook=_account_object)
    validate_account_keys(raw)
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

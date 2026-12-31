"""同址账号分组的本端选号与直连转发引擎（issue #510）。

背景
----
账号页「+ 添加分组」的默认形态与默认分组共用同一套上游地址（`base_url` 相同），
但拥有独立的本地账号目录（`auth_dir = auths-<分组名>`）。默认上游进程只加载
`config.AUTH_DIR`，对分组目录一无所知；此前网关把绑定了该分组的密钥直接转发给
默认上游，导致请求 100% 路由到了分组外的默认池账号。

本模块为 `upstreamsvc.uses_local_group_pool(upstream) == True` 的分组提供严格隔离的
本端分组账号池（`GroupPoolClient`）：
  · **零越界**：只从该分组自身的 `auth_dir` 加载账号；组内空号、全停用、版本不匹配
    或全部冷却/故障时直接返回明确错误，绝不回退默认上游或其它分组；
  · **均衡与粘性**：显式携带会话 ID 时保持组内会话粘性，常规请求采用平滑加权轮询
    （Smooth Weighted Round-Robin，尊重账号手写 `weight` 乘数）；
  · **容错自愈**：分发前续期已过期的访问令牌，隔离 6004 模型级冷却；仅明确缺模型、
    端点不存在或无等待要求的临时故障可重试，收到上游拒绝后终止当次请求；
  · **协议透明**：对外暴露与 `httpx.AsyncClient` 一致的接口，使 `/v1/chat/completions`、
    `/v2/chat/completions`、`/v1/messages`、`/v1/responses`、`/v1/models`、
    `/v1/tools/search` 共用网关既有记账、抓包与流式透传管线。
"""
from __future__ import annotations

import copy
import datetime as _dt
import hashlib
import json
import logging
import math
import os
import re
import threading
import time
import uuid
from collections import Counter
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from time import monotonic as _model_clock
from typing import AsyncIterator

import anyio
import httpx

from .. import config, db, upstreamsvc
from . import credits as creditsvc, grouppin, realm as realmsvc, renew, spendguard, streamdecode, tencent, upstreamerrors, wb2api
from .creditreserve import conflicted_uids, load_account_json, validate_credit_reserve
from .filelock import file_lock

logger = logging.getLogger('workbuddy.grouppool')

# 响应头内部传递键：告知网关层本次请求实际命中的组内账号标签 `昵称(uid8)`，
# 供 `request_logs.account` 直接落库，无需依赖默认上游容器日志回填。
GROUP_ACCOUNT_HEADER = 'x-wb-group-account'

_VALID_AUTH_FILE_RE = re.compile(r'^workbuddy[0-9A-Za-z_-]{0,80}\.json$')
_STICKY_TTL_SECONDS = 1800
# 每个分组最多保留多少个会话粘性键：客户端可用一把组密钥持续发送唯一
# conversation_id，不设上限会把内存与每次请求的清理扫描拖垮。
_MAX_STICKY_PER_GROUP = 4096
# 单账号同时在途的组内请求上限；上游默认 max_in_flight=2，这里取同一保守值。
_MAX_IN_FLIGHT_PER_ACCOUNT = 2
# 一次请求最多换几个组内账号 / 最长总耗时（秒）。上游 MaxRotate=3~6；
# 组内账号多时不能无限轮换，否则一个坏账池会把请求挂到超时。
_MAX_RETRY_ATTEMPTS = 6
_MAX_REQUEST_SECONDS = 300.0
_DEFAULT_SOFT_COOLDOWN = 60.0
_DEFAULT_CREDIT_COOLDOWN = 300.0
_DEFAULT_SERVER_COOLDOWN = 15.0
_MODEL_MISSING_TTL = 600.0
_MODEL_MISSING_REASON = grouppin.MODEL_MISSING
_MODEL_RATE_REASON = grouppin.MODEL_RATE
# 消息解析、参数校验和工具历史错配均由请求体决定。即使出现在 200 SSE 的
# 第一个错误事件中，也不能把合成的 502 当成账号故障去冷却整组（#440）。
_REQUEST_REJECTIONS = frozenset({'11-128', '11128', '11158', *upstreamerrors.REQUEST_MESSAGES})
_CHAT_BAD_REQUEST_CODES = frozenset({'11101', '11133', '11148'}) | _REQUEST_REJECTIONS
_WAIT_STATUS = {'402': 402, '14018': 402, '403': 403, '429': 429, '6004': 429, '6020': 429,
                '14003': 429, 'rate_limit_exceeded': 429, '503': 503}
_RATE_STREAK_RETENTION = 3600.0
_MAX_PERSIST_FUTURE = 7 * 86400.0
_MODEL_BLOCK_REASONS = frozenset({_MODEL_MISSING_REASON, _MODEL_RATE_REASON})
_COOL_REASON_EXACT = frozenset({
    '429 rate limit', '14018 credit exhausted', '15001 web search quota',
})
# 登录/续期/策略限制不属于冷却台账，不写入本地分组池冷却快照。
_PERSIST_EXCLUDED_REASONS = frozenset({
    'reauth', 'restricted', 'paused', 'upstream 502',
})
_PERSIST_VERSION = 1
_PERSIST_KEY_PREFIX = 'grouppool_state:v1:'
_PERSIST_INTERVAL = 1.0
_PERSIST_DEBOUNCE = 0.5

AGENTTOOL_BASE_CN = 'https://www.workbuddy.cn'
AGENTTOOL_BASE_GLOBAL = 'https://www.workbuddy.ai'
AGENTTOOL_SEARCH_PATH = '/agenttool/v1/search'


@dataclass
class _AccountRuntime:
    """单个分组内单个账号的进程内运行时状态。"""
    disabled: bool = False
    disabled_reason: str = ''
    manual_disabled: bool = False
    manual_reason: str = ''
    cool_until: float = 0.0
    cool_reason: str = ''
    # 最近一次 429/6004 限流截止（含 1h 墓碑窗口），供持久化与久远冷却后重置退避计数。
    rate_until: float = 0.0
    # 无明确等待的连续限流退避计数（成功/显式重置清零）。
    rate_streak: int = 0
    # 登录可撤销临时认证等待，不能撤销服务器要求的等待。
    auth_until: float = 0.0
    auth_failure: str = ''
    expired_credential: str = field(default='', repr=False)
    renewal_refused: str = field(default='', repr=False)
    login_generation: object = field(default_factory=object, repr=False)
    # bare_model -> (until_ts, reason)
    model_blocks: dict[str, tuple[float, str]] = field(default_factory=dict)
    swrr_current: float = 0.0
    in_flight: int = 0
    realm: str = ''
    pin: grouppin.Binding | None = field(default=None, repr=False)
    success_count: int = 0
    err_total: int = 0
    consecutive_fails: int = 0
    last_success: str | None = None
    last_err: str | None = None

    def healthy_for_model(self, now: float, bare_model: str) -> bool:
        if self.disabled or self.manual_disabled:
            return False
        if max(self.cool_until, self.auth_until) > now:
            return False
        if bare_model:
            block = self.model_blocks.get(bare_model)
            if block and block[0] > now:
                return False
        return True

    def wait_until(self, deadline: float, reason: str) -> None:
        if deadline >= self.cool_until:
            self.cool_until = deadline
            self.cool_reason = reason

    def relogin(self) -> None:
        self.login_generation = object()
        if self.auth_failure == 'account_restricted':
            return
        if self.disabled_reason == upstreamerrors.AUTH_REASONS['token_revoked']:
            self.disabled = False
            self.disabled_reason = ''
        self.auth_until = 0
        self.auth_failure = ''
        self.expired_credential = ''
        self.renewal_refused = ''

    def renewal_blocked(self, acct: dict) -> bool:
        return bool(self.renewal_refused and self.renewal_refused == grouppin.access_generation(acct))


_lock = threading.RLock()
# group_key -> {uid: _AccountRuntime}
_runtime_by_group: dict[str, dict[str, _AccountRuntime]] = {}
# group_key -> {(realm, sticky_key): (uid, last_active_ts)}
_sticky_by_group: dict[str, dict[tuple[str, str], tuple[str, float]]] = {}
# 14003 明确给出的模型繁忙等待属于分组和版本，不是任何账号的失败记录。
_model_busy_until: dict[tuple[str, str, str], float] = {}


# ── 冷却状态持久化 ───────────────────────────────────────────
# 仅持久化本分组池的冷却/模型台账/限流退避计数（uid -> 冷却字段），不持久化
# disabled/manual_disabled/auth/in_flight/swrr_current/成功率等运行态；本地分组
# 手动停用仍以文件改名（.disabled）为唯一事实来源。默认关闭，应用启动时
# start_persistence() 开启；测试不调用时不会读写 config.DB_PATH。
_persist_enabled = False
_persist_dirty: set[str] = set()
_persist_thread: threading.Thread | None = None
_persist_stop = threading.Event()
_persist_wake = threading.Event()
_flush_lock = threading.Lock()


def reset_state() -> None:
    """清空所有分组的**内存**运行时状态（供测试隔离使用；不删除已落库状态，
    避免误清生产冷却记录）。持久化测试可用 stop_persistence()+start_persistence()。"""
    with _lock:
        _runtime_by_group.clear()
        _sticky_by_group.clear()
        _model_busy_until.clear()
        _persist_dirty.clear()


def forget_account(upstream: dict | None, uid: str) -> None:
    """账号被删除/移出分组后清掉内存与持久化冷却状态（不碰默认上游）。"""
    if not isinstance(upstream, dict):
        return
    clean_uid = _valid_uid_key(uid)
    if not clean_uid:
        return
    gkey = _group_key(upstream)
    with _lock:
        bucket = _runtime_by_group.get(gkey)
        if bucket is not None:
            bucket.pop(clean_uid, None)
        sticky = _sticky_by_group.get(gkey)
        if sticky:
            for key in [k for k, (bound_uid, _) in sticky.items() if bound_uid == clean_uid]:
                sticky.pop(key, None)
        _mark_dirty(gkey)
    _delete_account_from_persisted(gkey, clean_uid)


def forget_group(upstream: dict | None) -> None:
    """分组被删除或 auth_dir 变更后清掉内存/持久化状态与粘性表。"""
    if not isinstance(upstream, dict):
        return
    gkey = _group_key(upstream)
    with _lock:
        _runtime_by_group.pop(gkey, None)
        _sticky_by_group.pop(gkey, None)
        # Do not let a queued snapshot recreate a group after its persisted
        # record has been explicitly deleted.
        _persist_dirty.discard(gkey)
    _delete_persisted_group(gkey)


def _delete_persisted_group(gkey: str) -> None:
    # Serialize deletion with the background flush so a stale snapshot cannot
    # recreate a group after it has been removed.
    try:
        with _flush_lock:
            db.delete_setting(_persist_key_for(gkey))
    except Exception as exc:  # noqa: BLE001 —— 清理失败不影响请求
        logger.warning('删除分组池持久化状态失败 group=%s: %s', gkey[:32], exc)


def _delete_account_from_persisted(gkey: str, uid: str) -> None:
    key = _persist_key_for(gkey)
    try:
        with _flush_lock:
            def remove_account(payload):
                if not isinstance(payload, dict) or payload.get('version') != _PERSIST_VERSION:
                    return payload
                if payload.get('group_key') != gkey:
                    return payload
                accounts = payload.get('accounts')
                if not isinstance(accounts, dict) or uid not in accounts:
                    return payload
                updated = dict(payload)
                remaining = dict(accounts)
                remaining.pop(uid, None)
                updated['accounts'] = remaining
                return updated
            db.update_setting(key, remove_account)
    except Exception as exc:  # noqa: BLE001
        logger.warning('更新分组池持久化状态失败 group=%s: %s', gkey[:32], exc)


def _persist_key_for(gkey: str) -> str:
    digest = hashlib.sha256(gkey.encode('utf-8')).hexdigest()[:40]
    return f'{_PERSIST_KEY_PREFIX}{digest}'


def _mark_dirty(gkey: str) -> None:
    """记录分组冷却状态有变更；调用方持 _lock。请求路径不执行 SQLite I/O。"""
    if not _persist_enabled:
        return
    _persist_dirty.add(gkey)
    _persist_wake.set()


def _valid_timestamp(value: object, now: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    try:
        ts = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(ts) or ts <= 0 or ts > now + _MAX_PERSIST_FUTURE:
        return 0.0
    return ts


def _valid_cool_reason(value: object) -> str:
    if not isinstance(value, str):
        return ''
    reason = value.strip()
    if not reason or len(reason) > 120 or any(ord(c) < 32 for c in reason):
        return ''
    if reason in _COOL_REASON_EXACT:
        return reason
    if reason.startswith('upstream '):
        code = reason[len('upstream '):]
        if code and len(code) <= 32 and all(c.isalnum() or c in '._-' for c in code):
            return reason
    return ''


def _valid_uid_key(value: object) -> str:
    if not isinstance(value, str):
        return ''
    uid = value.strip()
    if not uid or len(uid) > 128 or any(ord(c) < 32 for c in uid):
        return ''
    return uid


def _valid_model_name(value: object) -> str:
    if not isinstance(value, str):
        return ''
    model = value.strip()
    if not model or len(model) > 200 or any(ord(c) < 32 for c in model):
        return ''
    return model


def _latest_rate_deadline(rt: _AccountRuntime) -> float:
    """最近一次 429/6004 限流的截止（含已过期，用于退避计数 1h 墓碑判定）。"""
    latest = rt.cool_until if rt.cool_reason == '429 rate limit' else 0.0
    for until, reason in rt.model_blocks.values():
        if reason == _MODEL_RATE_REASON and until > latest:
            latest = until
    return latest


def _snapshot_group_locked(gkey: str, now: float) -> dict[str, dict]:
    """把内存运行时状态压缩成可持久化的冷却记录（调用方持 _lock）。"""
    out: dict[str, dict] = {}
    for uid, rt in _runtime_by_group.get(gkey, {}).items():
        clean_uid = _valid_uid_key(uid)
        if not clean_uid:
            continue
        rec: dict[str, object] = {}
        if rt.cool_until > now:
            reason = _valid_cool_reason(rt.cool_reason)
            until = _valid_timestamp(rt.cool_until, now)
            if reason and until > now and reason not in _PERSIST_EXCLUDED_REASONS:
                rec['cool_until'] = until
                rec['cool_reason'] = reason
        blocks: dict[str, list] = {}
        for model, block in rt.model_blocks.items():
            if not isinstance(block, (tuple, list)) or len(block) != 2:
                continue
            clean_model = _valid_model_name(model)
            until = _valid_timestamp(block[0], now)
            reason = block[1] if isinstance(block[1], str) else ''
            if clean_model and until > now and reason in _MODEL_BLOCK_REASONS:
                blocks[clean_model] = [until, reason]
        if blocks:
            rec['model_blocks'] = blocks
        streak = 0
        try:
            streak = max(0, min(8, int(rt.rate_streak)))
        except (AttributeError, TypeError, ValueError):
            streak = 0
        rate_until = _valid_timestamp(getattr(rt, 'rate_until', 0.0), now)
        if rate_until <= 0:
            rate_until = _valid_timestamp(_latest_rate_deadline(rt), now)
        if streak > 0 and rate_until > 0 and now - rate_until <= _RATE_STREAK_RETENTION:
            rec['rate_streak'] = streak
            rec['rate_until'] = rate_until
        if rec:
            out[clean_uid] = rec
    return out


def _known_group_uids(auth_dir: Path) -> set[str] | None:
    """扫描分组目录（含 .disabled）中现有账号 uid。

    目录不可读，或存在无法读取/解析的候选账号文件时返回 None（不确定，调用方
    跳过裁剪）：瞬时读失败/半写入 JSON 不能让持久化永久删掉该账号的冷却状态。
    """
    try:
        if not auth_dir.is_dir():
            return None
        entries = list(auth_dir.iterdir())
    except (OSError, ValueError):
        return None
    known: set[str] = set()
    for path in entries:
        try:
            if path.is_symlink() or not path.is_file():
                continue
        except OSError:
            return None
        name = path.name
        if name.endswith('.disabled'):
            name = name[:-len('.disabled')]
        if not _VALID_AUTH_FILE_RE.match(name):
            continue
        try:
            raw = json.loads(path.read_text(encoding='utf-8'))
        except Exception:  # noqa: BLE001 —— 不确定：跳过本次裁剪
            return None
        if not isinstance(raw, dict):
            return None
        acct = raw.get('account') if isinstance(raw.get('account'), dict) else {}
        uid = str(acct.get('uid') or raw.get('uid') or '').strip()
        if uid:
            known.add(uid)
    return known


def _build_persist_payload(gkey: str, snapshot: dict[str, dict], now: float) -> dict:
    auth_dir = _normalize_auth_dir(_auth_dir_from_gkey(gkey))
    if auth_dir:
        known = _known_group_uids(Path(auth_dir))
        if known is not None:
            snapshot = {uid: rec for uid, rec in snapshot.items() if uid in known}
    gid_raw = gkey.split(':', 1)[0] if ':' in gkey else ''
    try:
        gid: object = int(gid_raw)
    except (TypeError, ValueError):
        gid = gid_raw
    return {
        'version': _PERSIST_VERSION,
        'group_key': gkey,
        'group_id': gid,
        'auth_dir': auth_dir,
        'saved_at': now,
        'accounts': snapshot,
    }


def _decode_persisted_account(value: object, now: float) -> dict | None:
    if not isinstance(value, dict):
        return None
    out: dict[str, object] = {}
    cool_until = _valid_timestamp(value.get('cool_until'), now)
    cool_reason = _valid_cool_reason(value.get('cool_reason'))
    if cool_until > now and cool_reason and cool_reason not in _PERSIST_EXCLUDED_REASONS:
        out['cool_until'] = cool_until
        out['cool_reason'] = cool_reason
    raw_blocks = value.get('model_blocks')
    blocks: dict[str, tuple[float, str]] = {}
    if isinstance(raw_blocks, dict) and len(raw_blocks) <= 2048:
        for model, block in raw_blocks.items():
            clean_model = _valid_model_name(model)
            if not clean_model or not isinstance(block, (list, tuple)) or len(block) != 2:
                continue
            until = _valid_timestamp(block[0], now)
            reason = block[1]
            if until > now and isinstance(reason, str) and reason in _MODEL_BLOCK_REASONS:
                if clean_model not in blocks or until > blocks[clean_model][0]:
                    blocks[clean_model] = (until, reason)
    if blocks:
        out['model_blocks'] = blocks
    raw_streak = value.get('rate_streak', 0)
    streak = 0
    if isinstance(raw_streak, int) and not isinstance(raw_streak, bool):
        streak = max(0, min(8, raw_streak))
    rate_until = _valid_timestamp(value.get('rate_until'), now)
    if streak > 0 and rate_until > 0 and now - rate_until <= _RATE_STREAK_RETENTION:
        out['rate_streak'] = streak
        out['rate_until'] = rate_until
    return out or None


def _apply_persisted_account(gkey: str, uid: str, decoded: dict, now: float) -> bool:
    """把通过校验的持久化记录合并到内存（调用方持 _lock）。不回写禁用/认证位。"""
    changed = False
    rt = _runtime_for(gkey, uid)
    cool_until = float(decoded.get('cool_until') or 0.0)
    if cool_until > now and cool_until > rt.cool_until:
        rt.cool_until = cool_until
        rt.cool_reason = str(decoded.get('cool_reason') or '')
        changed = True
    for model, (until, reason) in (decoded.get('model_blocks') or {}).items():
        existing = rt.model_blocks.get(model)
        if existing is None or until > existing[0]:
            rt.model_blocks[model] = (until, reason)
            changed = True
    streak = int(decoded.get('rate_streak') or 0)
    if streak > 0:
        rate_until = float(decoded.get('rate_until') or 0.0)
        if rate_until > now - _RATE_STREAK_RETENTION:
            if streak > getattr(rt, 'rate_streak', 0):
                rt.rate_streak = streak
                changed = True
            if rate_until > getattr(rt, 'rate_until', 0.0):
                rt.rate_until = rate_until
                changed = True
    return changed


def load_persisted_group(gkey: str, auth_dir: object = None) -> int:
    """读取某分组持久化冷却状态并合并入内存；任何 DB/格式错误按无状态处理。"""
    try:
        payload = db.get_setting(_persist_key_for(gkey))
    except Exception as exc:  # noqa: BLE001 —— 持久化故障不能影响选号/启动
        logger.warning('读取分组池持久化状态失败 group=%s: %s', gkey[:32], exc)
        return 0
    if not isinstance(payload, dict) or payload.get('version') != _PERSIST_VERSION:
        return 0
    if payload.get('group_key') != gkey:
        return 0
    expected_dir = _normalize_auth_dir(
        auth_dir if auth_dir is not None else _auth_dir_from_gkey(gkey))
    stored_dir = _normalize_auth_dir(payload.get('auth_dir'))
    if expected_dir and stored_dir != expected_dir:
        return 0
    accounts = payload.get('accounts')
    if not isinstance(accounts, dict) or len(accounts) > 5000:
        return 0
    now = time.time()
    known = _known_group_uids(Path(expected_dir)) if expected_dir else None
    applied = 0
    with _lock:
        for raw_uid, raw_rec in accounts.items():
            uid = _valid_uid_key(raw_uid)
            if not uid or (known is not None and uid not in known):
                continue
            decoded = _decode_persisted_account(raw_rec, now)
            if not decoded:
                continue
            if _apply_persisted_account(gkey, uid, decoded, now):
                applied += 1
        if accounts:
            _mark_dirty(gkey)
    return applied


def _prune_persisted_groups(valid_keys: set[str]) -> None:
    try:
        rows = db.query('SELECT key FROM settings WHERE key GLOB ?',
                        (f'{_PERSIST_KEY_PREFIX}*',))
    except Exception as exc:  # noqa: BLE001
        logger.warning('扫描分组池持久化状态失败: %s', exc)
        return
    for row in rows:
        key = str(row['key'] if isinstance(row, dict) else row[0])
        if not key.startswith(_PERSIST_KEY_PREFIX) or key in valid_keys:
            continue
        try:
            db.execute('DELETE FROM settings WHERE key = ?', (key,))
        except Exception as exc:  # noqa: BLE001
            logger.warning('清理过期分组池状态失败 key=%s: %s', key[-12:], exc)


def _merge_account_record(
    existing_rec: object, incoming_rec: object, now: float,
) -> dict | None:
    """按字段合并同一 uid 的两份持久化记录（取更晚截止/更高退避），避免多 worker 覆盖。"""
    if incoming_rec is None:
        return None
    if existing_rec is None:
        return _decode_persisted_account(incoming_rec, now)
    a = _decode_persisted_account(existing_rec, now)
    b = _decode_persisted_account(incoming_rec, now)
    if not a and not b:
        return None
    merged: dict[str, object] = {}
    best_until = 0.0
    best_reason = ''
    for rec in (a or {}, b or {}):
        until = float(rec.get('cool_until') or 0.0)
        reason = str(rec.get('cool_reason') or '')
        if until > best_until and reason:
            best_until, best_reason = until, reason
    if best_until > now and best_reason:
        merged['cool_until'] = best_until
        merged['cool_reason'] = best_reason
    blocks: dict[str, list] = {}
    for rec in (a or {}, b or {}):
        for model, (until, reason) in (rec.get('model_blocks') or {}).items():
            current = blocks.get(model)
            if current is None or until > current[0]:
                blocks[model] = [until, reason]
    if blocks:
        merged['model_blocks'] = blocks
    best_rate_until = max(
        float((a or {}).get('rate_until') or 0.0),
        float((b or {}).get('rate_until') or 0.0),
    )
    best_streak = 0
    for rec in (a or {}, b or {}):
        if float(rec.get('rate_until') or 0.0) == best_rate_until:
            best_streak = max(best_streak, int(rec.get('rate_streak') or 0))
    if best_streak > 0 and best_rate_until > 0 and now - best_rate_until <= _RATE_STREAK_RETENTION:
        merged['rate_streak'] = best_streak
        merged['rate_until'] = best_rate_until
    return merged or None


def _merge_persist_payload(existing: object, incoming: dict, now: float) -> dict:
    """把本进程快照与库中现有快照按 uid 合并后写回（保留其它 worker 的冷却）。"""
    out = dict(incoming)
    accounts = dict(incoming.get('accounts') or {})
    if (isinstance(existing, dict) and existing.get('version') == _PERSIST_VERSION
            and existing.get('group_key') == incoming.get('group_key')):
        old_accounts = existing.get('accounts')
        if isinstance(old_accounts, dict):
            auth_dir = str(incoming.get('auth_dir') or '').strip()
            known = _known_group_uids(Path(auth_dir)) if auth_dir else None
            for uid, old_rec in old_accounts.items():
                clean_uid = _valid_uid_key(uid)
                if not clean_uid:
                    continue
                if (existing.get('auth_dir') and auth_dir
                        and existing.get('auth_dir') != auth_dir):
                    continue
                if clean_uid not in accounts:
                    if known is not None and clean_uid not in known:
                        continue
                    decoded = _decode_persisted_account(old_rec, now)
                    if decoded:
                        accounts[clean_uid] = decoded
                    continue
                merged = _merge_account_record(old_rec, accounts.get(clean_uid), now)
                if merged:
                    accounts[clean_uid] = merged
                else:
                    accounts.pop(clean_uid, None)
    out['accounts'] = accounts
    return out


def _flush_dirty() -> None:
    """后台/关闭时批量落盘；任何失败只记录并重新排队，不影响请求。"""
    if not _persist_enabled:
        return
    with _flush_lock:
        with _lock:
            keys = sorted(_persist_dirty)
            _persist_dirty.clear()
            now = time.time()
            snapshots = [(gkey, _snapshot_group_locked(gkey, now)) for gkey in keys]
        if not snapshots:
            return
        for gkey, snapshot in snapshots:
            try:
                payload = _build_persist_payload(gkey, snapshot, now)
                key = _persist_key_for(gkey)
                if hasattr(db, 'update_setting'):
                    db.update_setting(
                        key,
                        lambda existing, _payload=payload: _merge_persist_payload(
                            existing, _payload, now),
                    )
                else:
                    db.set_setting(key, payload)
            except Exception as exc:  # noqa: BLE001
                logger.warning('保存分组池冷却状态失败 group=%s: %s', gkey[:32], exc)
                with _lock:
                    _persist_dirty.add(gkey)


def flush_pending() -> None:
    """同步把当前脏分组的冷却状态写入 DB（测试/关闭时使用）。"""
    _flush_dirty()


def _persist_loop(stop: threading.Event) -> None:
    while not stop.is_set():
        _persist_wake.wait(_PERSIST_INTERVAL)
        _persist_wake.clear()
        if stop.is_set():
            break
        if stop.wait(_PERSIST_DEBOUNCE):
            break
        try:
            _flush_dirty()
        except Exception as exc:  # noqa: BLE001 —— 单个异常不得杀死持久化线程
            logger.warning('分组池冷却批量落盘异常: %s', exc)
        _persist_wake.clear()


def start_persistence(upstreams: list[dict] | None = None) -> None:
    """加载本地分组已持久化的冷却状态并启动后台批量写线程（应用启动调用）。"""
    global _persist_enabled, _persist_thread, _persist_stop
    with _lock:
        if _persist_thread is not None and _persist_thread.is_alive():
            return
        _persist_enabled = True
    if upstreams is None:
        try:
            upstreams = upstreamsvc.list_upstreams(include_default=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning('读取分组列表失败，跳过分组池持久化加载: %s', exc)
            upstreams = None
    if upstreams is not None:
        valid_keys: set[str] = set()
        for upstream in upstreams:
            if not isinstance(upstream, dict):
                continue
            try:
                auth_dir = _normalize_auth_dir(upstream.get('auth_dir'))
                if not auth_dir or upstream.get('is_default'):
                    continue
                gkey = _group_key(upstream)
                valid_keys.add(_persist_key_for(gkey))
                load_persisted_group(gkey, auth_dir)
            except Exception as exc:  # noqa: BLE001 —— 单组异常不阻断启动/其它组
                logger.warning('加载分组池持久化状态异常: %s', exc)
        _prune_persisted_groups(valid_keys)
    stop = threading.Event()
    _persist_stop = stop
    thread = threading.Thread(target=_persist_loop, args=(stop,),
                              name='grouppool-state-persist', daemon=True)
    _persist_thread = thread
    thread.start()


def stop_persistence() -> None:
    """停止后台写线程并把剩余脏状态同步落盘（应用关闭/测试清理调用）。"""
    global _persist_enabled, _persist_thread
    with _lock:
        thread = _persist_thread
        _persist_thread = None
        stop = _persist_stop
    stop.set()
    _persist_wake.set()
    if thread is not None:
        thread.join(timeout=2.0)
    # Flush while persistence is still enabled. Disabling first makes
    # _flush_dirty return immediately and loses the final cooldown snapshot.
    _flush_dirty()
    with _lock:
        _persist_enabled = False


def _normalize_auth_dir(value: object) -> str:
    """分组本地账号目录的规范身份：纯词法归一化（不依赖目录存在/符号链接目标）。"""
    raw = str(value or '').strip()
    if not raw:
        return ''
    try:
        normalized = os.path.normpath(raw)
    except (TypeError, ValueError):
        return raw
    if normalized.startswith('//') and not normalized.startswith('///'):
        normalized = normalized[1:]
    return normalized


def _auth_dir_from_gkey(gkey: str) -> str:
    if ':' not in gkey:
        return ''
    return gkey.split(':', 1)[1].strip()


def _group_key(upstream: dict) -> str:
    gid = upstream.get('id')
    auth_dir = _normalize_auth_dir(upstream.get('auth_dir'))
    return f'{gid}:{auth_dir}'


def _runtime_for(gkey: str, uid: str) -> _AccountRuntime:
    bucket = _runtime_by_group.setdefault(gkey, {})
    rt = bucket.get(uid)
    if rt is None:
        rt = _AccountRuntime()
        bucket[uid] = rt
    return rt


def _save_pin(rt: _AccountRuntime, *, relogin: bool = False) -> None:
    if rt.pin:
        try:
            rt.pin.save(rt, time.time(), relogin=relogin)
        except grouppin.READ_ERRORS as exc:
            # 保留进程内的暂停，即使磁盘暂时不可写也不能让本次请求重放。
            logger.warning('分组固定接单状态未写入 group=%s error=%s', rt.pin.key[0], type(exc).__name__)


def _attach_pin(gkey: str, acct: dict, snap: grouppin.Snapshot, record: dict) -> _AccountRuntime:
    rt = _runtime_for(gkey, acct['uid'])
    realm = acct['realm']
    if not rt.pin or rt.pin.key != snap.key or rt.pin.realm != realm or rt.pin.record != record:
        if (rt.pin and rt.pin.key == snap.key and rt.pin.record['owner'] == record['owner']
                and rt.pin.record['epoch'] != record['epoch']):
            rt.relogin()
        if 'expired_access' in record or (rt.pin and 'expired_access' in rt.pin.record):
            rt.expired_credential = record.get('expired_access', '')
        if 'renewal_refused' in record or (rt.pin and 'renewal_refused' in rt.pin.record):
            rt.renewal_refused = record.get('renewal_refused', '')
        rt.pin = grouppin.Binding(snap.key, realm, record)
        now = time.time()
        auth = record.get('auth', '')
        # 旧版将临时认证等待和服务器等待共用 until。只按记录中的实际原因迁移。
        legacy_auth = bool(auth) and record.get('reason') in upstreamerrors.AUTH_REASONS.values()
        auth_until = record.get('auth_until', record.get('until', 0) if legacy_auth else 0)
        if auth == 'account_restricted' or (auth == 'token_revoked' and not rt.disabled):
            rt.disabled = True
            rt.auth_failure = auth
            rt.auth_until = 0
            rt.disabled_reason = upstreamerrors.AUTH_REASONS[auth]
        elif auth and not rt.disabled and auth_until > max(now, rt.auth_until):
            rt.auth_failure = auth
            rt.auth_until = auth_until
        if not legacy_auth and record.get('until', 0) > now:
            rt.wait_until(record['until'], record['reason'])
        for model, (until, reason) in record.get('models', {}).items():
            if until > max(now, rt.model_blocks.get(model, (0, ''))[0]):
                rt.model_blocks[model] = (until, reason)
        _mark_dirty(gkey)
    return rt


def _restore_holds(snap: grouppin.Snapshot, gkey: str, accounts: list[dict]) -> None:
    known = _runtime_by_group.get(gkey, {})
    for acct in accounts:
        rt = known.get(acct['uid'])
        if not snap.held and not (rt and rt.pin and rt.auth_failure):
            continue
        owner = grouppin.identity(acct)
        if hold := snap.held.get(owner):
            _attach_pin(gkey, acct, snap, hold)
            continue
        # 交接后，另一进程重登原账号会移除已解除的保护记录。仅同步原先已落盘的
        # 认证状态，不能据此撤销策略限制、尚未写回的停用或账号/模型等待。
        current = snap.records.get(acct['realm'])
        if (rt and rt.pin and rt.pin.key == snap.key and rt.pin.record['owner'] == owner
                and current and current['owner'] != owner and rt.auth_failure
                and rt.auth_failure != 'account_restricted' and rt.pin.record.get('auth') == rt.auth_failure):
            rt.relogin()
            rt.pin = None


def _pin_owner(group: dict, accounts: list[dict], realm: str, record: dict) -> tuple[dict | None, bool]:
    """返回已绑定的活动文件和冲突标记。同一身份的备份不能抢占原文件。"""
    alternatives = []
    for acct in accounts:
        if (acct['realm'] != realm or acct['file'].endswith('.disabled')
                or grouppin.identity(acct) != record['owner']):
            continue
        if grouppin.digest(acct['file']) == record['file']:
            return acct, False
        alternatives.append(acct)

    # 解析失败、身份更换、版本更换或停用标记冲突时，原文件仍在。
    # 它可能已被账号加载器过滤，必须直接核对目录，不能误判为主动删除。
    for path in Path(group['auth_dir']).iterdir():
        if grouppin.digest(path.name) == record['file']:
            return None, True
        if (alternatives and path.name.endswith('.disabled')
                and grouppin.digest(path.name.removesuffix('.disabled')) == record['file']):
            return None, True
    # 改名只接受唯一的同身份文件。没有匹配项才允许管理员停用或删除后的交接。
    if len(alternatives) == 1:
        return alternatives[0], False
    return None, bool(alternatives)


def _initial_pin_files(accounts: list[dict], now: float) -> tuple[list[dict], set[str]]:
    """未绑定时不按文件顺序、权重或能否尝试续期猜测同一身份的有效会话。"""
    by_uid: dict[str, list[dict]] = {}
    for acct in accounts:
        by_uid.setdefault(acct['uid'], []).append(acct)
    if len(by_uid) == len(accounts):
        return accounts, set()
    selected = []
    conflicts = set()
    for uid, copies in by_uid.items():
        # 加载时已排除跨版本/企业的同 UID，再保留积分冲突的专用诊断。
        if len(copies) == 1 or copies[0].get('credit_reserve_conflict'):
            selected.append(copies[0])
            continue
        live = [a for a in copies if not 0 < a['expires_at'] <= now]
        if len(live) == 1 and live[0]['expires_at'] > now and tencent._valid_refresh_token(live[0]['access_token']):
            selected.append(live[0])
        else:
            conflicts.add(uid)
    return selected, conflicts


def _restore_pins(group: dict, accounts: list[dict], *, receipt: bool = False,
                  ambiguous: set[str] | None = None) -> dict[str, dict | None]:
    """只恢复已有绑定。状态、重登与探测都不应替首个请求决定接单账号。"""
    pins: dict[str, dict | None] = {}
    if group.get('local_single_account') is True:
        snap = grouppin.read(grouppin.scope(group), receipt=receipt)
        _restore_holds(snap, _group_key(group), accounts)
        for realm, record in snap.records.items():
            owner, conflict = _pin_owner(group, accounts, realm, record)
            # 停用文件仍需恢复原身份的认证状态，供后台显示和重登，不能参与选号。
            tracked = owner or next((a for a in accounts if a['realm'] == realm
                                     and grouppin.identity(a) == record['owner']), None)
            if tracked:
                _attach_pin(_group_key(group), tracked, snap, record)
            if conflict and ambiguous is not None:
                # 原文件损坏、换人或被停用后，剩下的副本不能被统计成健康账号。
                if tracked:
                    ambiguous.add(tracked['uid'])
                ambiguous.update(a['uid'] for a in accounts if grouppin.digest(a['file']) == record['file'])
            if owner or conflict:
                pins[realm] = owner
    return pins


def _restore_account(group: dict, uid: str) -> _AccountRuntime | None:
    if group.get('local_single_account') is True:
        # 扫码流程固定的是 resolve() 后的目录。SQL 必须用库中原路径，且再次
        # 确认它仍指向此前授权的分组，不能因尾斜杠或目录别名漏掉登录恢复。
        current = upstreamsvc.get_upstream(group['id'])
        if (not current or not current.get('local_single_account')
                or current['base_url'] != group['base_url'] or _group_key(current) != _group_key(group)):
            raise ValueError('固定接单分组已变更')
        directory = Path(group['auth_dir'])
        # 分组暂停只阻止请求，不能阻止管理员重登已绑定的账号。
        _restore_pins(current, _load_group_accounts(directory) + _inactive_accounts(directory), receipt=True)
    return _runtime_by_group.get(_group_key(group), {}).get(uid)


@dataclass(frozen=True)
class _Attempt:
    """请求持有账号和出发时的登录代次。运行态只保存一个不含凭证的代次标记。"""
    account: dict = field(repr=False)
    generation: object

    @classmethod
    def start(cls, gkey: str, account: dict) -> _Attempt:
        with _lock:
            return cls(account, _runtime_for(gkey, account['uid']).login_generation)

    def matches_file(self, *, allow_disabled: bool = False) -> bool:
        path = self.account.get('path')
        if not isinstance(path, Path):
            return True
        try:
            if path.is_symlink() or (not allow_disabled and os.path.lexists(str(path) + '.disabled')):
                return False
            reader = wb2api.read_account_file_any if allow_disabled else wb2api.read_account_file
            raw = reader(path.name, path.parent)
            live = _parse_group_account(path, raw)
            return bool(live and live['realm'] == self.account['realm']
                        and grouppin.identity(live) == grouppin.identity(self.account)
                        and tencent.same_refresh_snapshot(raw, self.account))
        except (OSError, ValueError, RuntimeError):
            return False


@contextmanager
def _state_change(gkey: str, uid: str, attempt: _Attempt | None):
    """在账号文件锁内复核导入/续期，登录代次在池锁内复核。各把锁均不跨 await。"""
    path = attempt.account.get('path') if attempt else None
    with file_lock(path) if isinstance(path, Path) else nullcontext():
        matches = attempt is None or attempt.matches_file(allow_disabled=True)
        with _lock:
            rt = _runtime_for(gkey, uid)
            if matches and attempt is not None and rt.pin:
                # 另一进程可能刚重登或记录了更长的等待。接收回执前合并同一绑定的最新状态。
                try:
                    snap = grouppin.read(rt.pin.key, receipt=True)
                    owner = grouppin.identity(attempt.account)
                    record = snap.held.get(owner) or snap.records.get(rt.pin.realm)
                    if not record or record['owner'] != owner:
                        matches = False
                    else:
                        _attach_pin(gkey, attempt.account, snap, record)
                except grouppin.READ_ERRORS:
                    matches = False
            if not matches or (attempt is not None and rt.login_generation is not attempt.generation):
                yield None
                return
            try:
                yield rt
            finally:
                _save_pin(rt)
                _mark_dirty(gkey)


def _begin_attempt(gkey: str, uid: str, bare_model: str = '', *, realm: str = '') -> bool:
    """在续期或消费前占用并发名额，人工交接必须等待整个请求结束。"""
    with _lock:
        rt = _runtime_for(gkey, uid)
        if not rt.healthy_for_model(time.time(), bare_model) or rt.in_flight >= _MAX_IN_FLIGHT_PER_ACCOUNT:
            return False
        rt.in_flight += 1
        rt.realm = realm
        return True


def _finish_attempt(gkey: str, uid: str, guard: spendguard.SpendGuard | None = None) -> None:
    with _lock:
        rt = _runtime_for(gkey, uid)
        rt.in_flight = max(0, rt.in_flight - 1)
    if guard is not None:
        guard.release()


def local_account_disabled(upstream: dict, uid: str) -> bool:
    """检查本地分组的系统禁用位。共享上游里的同名账号与此分组无关。"""
    with _lock:
        try:
            rt = _restore_account(upstream, uid)
        except grouppin.READ_ERRORS:
            return True
        return bool(rt and rt.disabled)


def clear_local_relogin(upstream: dict, uid: str) -> None:
    """只在本组重新登录成功后撤销失效凭证的停用位。策略限制和其它冷却仍然生效。"""
    with _lock:
        try:
            rt = _restore_account(upstream, uid)
        except grouppin.READ_ERRORS:
            return
        if not rt:
            return
        rt.relogin()
        _save_pin(rt, relogin=True)


def clear_local_missing_model(upstream: dict, uid: str, model: str) -> bool:
    """成功探测仅撤销本组、本账号、本模型的 11102，保留真实 6004 限流。"""
    with _lock:
        try:
            rt = _restore_account(upstream, uid)
        except grouppin.READ_ERRORS:
            return False
        if rt is None:
            return True
        block = rt.model_blocks.get(model)
        if block is None:
            return True
        if block[1] != _MODEL_MISSING_REASON:
            return block[0] <= time.time()
        del rt.model_blocks[model]
        _save_pin(rt)
        return True


def format_account_label(nickname: str, uid: str) -> str:
    """构造与上游日志回填及日志筛选器完全同构的 `昵称(uid8)` 标签。"""
    uid_clean = str(uid or '').strip()
    uid8 = uid_clean[:8]
    nick = str(nickname or '').strip()
    if not uid8:
        return nick or '-'
    if not nick:
        return uid8
    # 截断过长昵称，确保末尾 `(uid8)` 不被 `db._clean(..., 64)` 切掉
    return f'{nick[:52]}({uid8})'


def split_model_realm(model: object) -> tuple[realmsvc.Realm, str]:
    """拆分请求模型名的版本前缀与裸模型名（无前缀默认 `cn`）。"""
    raw = str(model or '').strip()
    low = raw.lower()
    if low.startswith('global:'):
        return 'global', raw[7:].strip()
    if low.startswith('cn:'):
        return 'cn', raw[3:].strip()
    return 'cn', raw


def _pick_weight(raw_weight: object) -> float:
    """与上游 `Auth.PickWeight` 同口径：未设置/非法给 1.0，其余钳制在 [0.1, 100.0]。"""
    try:
        w = float(raw_weight or 0.0)
    except (TypeError, ValueError):
        return 1.0
    if math.isnan(w) or math.isinf(w) or w <= 0:
        return 1.0
    return max(wb2api.WEIGHT_MIN, min(wb2api.WEIGHT_MAX, w))


def _load_group_accounts(auth_dir: Path, *, ambiguous: set[str] | None = None) -> list[dict]:
    """只从指定分组目录加载可用账号文件（严格排除 `.disabled` 与外部目录）。"""
    if not auth_dir.is_dir():
        return []
    stamp = auth_dir.stat().st_mtime_ns
    out: list[dict] = []
    identities: dict[str, tuple] = {}
    rejected = set()
    files = sorted(auth_dir.iterdir())
    disabled = {os.path.normcase(p.name.removesuffix('.disabled')) for p in files
                if p.name.endswith('.disabled')}
    for path in files:
        if not path.is_file() or path.is_symlink():
            continue
        if not _VALID_AUTH_FILE_RE.match(path.name):
            continue
        try:
            raw = load_account_json(path.read_text(encoding='utf-8'))
        except Exception:  # noqa: BLE001
            continue
        acct = _parse_group_account(path, raw)
        if acct:
            # 运行状态和风控表以本组 UID 为键。若同一 UID 有两种计费归属，
            # 不可把任一方的认证、余额或冷却状态算在另一方名下。
            identity = acct['_stored_realm'], acct['enterprise_id']
            if (identities.setdefault(acct['uid'], identity) != identity
                    or os.path.normcase(path.name) in disabled):
                rejected.add(acct['uid'])
            acct['_spend_dir_stamp'] = stamp
            out.append(acct)
    if rejected:
        out = [a for a in out if a['uid'] not in rejected]
        if ambiguous is not None:
            ambiguous.update(rejected)
    conflicts = conflicted_uids(out)
    for acct in out:
        if acct['uid'] in conflicts:
            acct['credit_reserve_conflict'] = True
    return out


def _inactive_accounts(directory: Path) -> list[dict]:
    """仅为恢复和显示原有认证原因读取，绝不进入选号集合。"""
    inactive = []
    for path in directory.glob('workbuddy*.json.disabled'):
        if not _VALID_AUTH_FILE_RE.fullmatch(path.name.removesuffix('.disabled')):
            continue
        try:
            raw = wb2api.read_account_file(path.name, directory)
            acct = _parse_group_account(path, raw)
        except (OSError, ValueError, RuntimeError):
            continue
        if acct:
            inactive.append(acct)
    return inactive


def _parse_group_account(path: Path, raw: object) -> dict | None:
    if not isinstance(raw, dict):
        return None
    if any(raw.get(k) is not None and not isinstance(raw[k], dict) for k in ('account', 'auth')):
        return None
    nested_acct = raw.get('account') if isinstance(raw.get('account'), dict) else {}
    nested_auth = raw.get('auth') if isinstance(raw.get('auth'), dict) else {}

    uid = str(nested_acct.get('uid') or raw.get('uid') or '').strip()
    access_token = str(nested_auth.get('accessToken') or raw.get('accessToken')
                       or raw.get('access_token') or '').strip()
    refresh_token = str(nested_auth.get('refreshToken') or raw.get('refreshToken')
                        or raw.get('refresh_token') or '').strip()
    if not uid or (not access_token and not refresh_token):
        return None
    expires_at = wb2api.account_expiry(nested_auth.get('expiresAt') or raw.get('expiresAt')
                                      or raw.get('expires_at'))
    domain = str(nested_auth.get('domain') or raw.get('domain') or '').strip()
    acct_realm = realmsvc.routable_realm(raw)
    if acct_realm is None:
        return None
    nickname = str(nested_acct.get('nickname') or raw.get('nickname') or '').strip()
    enterprise_id = str(nested_acct.get('enterpriseId') or raw.get('enterpriseId')
                        or raw.get('enterprise_id') or '').strip()
    return {
        'file': path.name,
        'path': path,
        'uid': uid,
        'nickname': nickname,
        'enterprise_id': enterprise_id,
        'access_token': access_token,
        'refresh_token': refresh_token,
        'expires_at': expires_at,
        'refresh_succeeded_at': wb2api.account_expiry(raw.get('refresh_succeeded_at')),
        'domain': domain,
        'realm': acct_realm,
        '_stored_realm': acct_realm,
        'credit_reserve': raw.get('credit_reserve', 0),
        'proxy': str(raw.get('proxy') or '').strip(),
        'proxy_session': str(raw.get('proxy_session') or '').strip(),
        'device_token': str(raw.get('device_token') or '').strip(),
        # 与其它直连腾讯的路径同口径：带目录后，refresh_token 与出站客户端
        # 都能检查「保护性暂停」，不会绕过账号预警继续发请求。
        # 分组账号不在上游实例里，风险状态只能读本端表（不发 /status 探测）。
        '_risk_auth_dir': str(path.parent),
        '_risk_cached': True,
        'pick_weight': _pick_weight(raw.get('weight')),
    }


def _extract_sticky_key(body: dict) -> str:
    """提取显式会话粘性键；未显式提供时返回空串（常规请求走平滑加权轮询）。"""
    if not isinstance(body, dict):
        return ''
    meta = body.get('metadata') if isinstance(body.get('metadata'), dict) else {}
    for src in (meta, body):
        for k in ('conversation_id', 'conversationId'):
            val = src.get(k)
            if isinstance(val, str) and val.strip():
                return f'conv:{val.strip()[:128]}'
    pck = body.get('prompt_cache_key')
    if isinstance(pck, str) and pck.strip():
        return f'pck:{pck.strip()[:128]}'
    return ''


def _expiry_rank(account: dict, now: float) -> tuple[int, Decimal] | None:
    """仅用本组当前会话的短期账单。升序比较东八区到期日，再比较当日可用额的负数。"""
    try:
        reserve = validate_credit_reserve(account.get('credit_reserve', 0))
        cached = creditsvc.cached_expiring_credits(account)
    except (ValueError, TypeError, OverflowError):
        return None
    if not cached:
        return None
    balance, batches = cached
    if balance <= reserve:
        return None

    first_day = None
    total = Decimal(0)
    for batch in batches:
        at, amount = batch.get('at'), batch.get('amount')
        if (type(at) is not int or not now < at <= now + 7 * 86400
                or type(amount) not in (int, float) or not 0 < amount <= balance):
            continue
        day = (at + 8 * 3600) // 86400
        if first_day is None or day < first_day:
            first_day, total = day, Decimal(0)
        if first_day == day:
            total += Decimal(str(amount))
    if first_day is None:
        return None
    # 排名不授予消费权限，发送前仍须通过 SpendGuard 的实时保留检查。
    return first_day, -min(total, Decimal(str(balance)) - reserve)


def _expiry_ranks(gkey: str, accounts: list[dict], realm: str,
                  binding: tuple[str, str] | None) -> dict[str, tuple[int, Decimal]]:
    """在池锁外取缓存，避免与账单锁交叉。已有粘性和重复 UID 不参与临期首选。"""
    now = time.time()
    if binding:
        with _lock:
            hit = _sticky_by_group.get(gkey, {}).get(binding)
        if hit and now - hit[1] <= _STICKY_TTL_SECONDS:
            return {}
    counts = Counter(a['uid'] for a in accounts if a['realm'] == realm)
    if len(counts) < 2:
        return {}
    ranks = {}
    for acct in accounts:
        uid = acct['uid']
        if acct['realm'] != realm or counts[uid] != 1 or acct.get('credit_reserve_conflict'):
            continue
        rank = _expiry_rank(acct, now)
        if rank is not None:
            ranks[uid] = rank
    return ranks


def _select_next_account(
    gkey: str,
    accounts: list[dict],
    *,
    target_realm: str,
    bare_model: str,
    tried: set[str],
    sticky_key: str = '',
    expiring_first: bool = False,
) -> dict | None:
    """版本与健康检查 → 已有会话 → 首次分配可选临期优先 → 平滑加权轮询。"""
    # 两个版本可使用同一个 conversation_id，各自的绑定互不覆盖。
    binding = (target_realm, sticky_key) if sticky_key else None
    ranks = _expiry_ranks(gkey, accounts, target_realm, binding) if expiring_first and not tried else None
    now = time.time()
    by_uid: dict[str, dict] = {}
    live: list[dict] = []

    with _lock:
        for acct in accounts:
            uid = acct['uid']
            if uid in tried:
                continue
            if acct['realm'] != target_realm:
                continue
            # 已过期且无 refresh_token 的账号无法续期，直接排除
            if acct['expires_at'] > 0 and now >= acct['expires_at'] and not acct['refresh_token']:
                continue
            rt = _runtime_for(gkey, uid)
            if not rt.healthy_for_model(now, bare_model):
                continue
            if rt.in_flight >= _MAX_IN_FLIGHT_PER_ACCOUNT:
                continue
            by_uid[uid] = acct
            live.append(acct)

        if not live:
            return None

        if binding:
            sticky_map = _sticky_by_group.setdefault(gkey, {})
            hit = sticky_map.get(binding)
            if hit is not None:
                bound_uid, last_ts = hit
                if now - last_ts <= _STICKY_TTL_SECONDS and bound_uid in by_uid:
                    sticky_map[binding] = (bound_uid, now)
                    return by_uid[bound_uid]

        if ranks:
            best = min((ranks[a['uid']] for a in live if a['uid'] in ranks), default=None)
            if best is not None:
                live = [a for a in live if ranks.get(a['uid']) == best]

        # 标准平滑加权轮询（Smooth Weighted Round-Robin）
        total_weight = sum(float(c['pick_weight']) for c in live)
        best_acct = live[0]
        best_score = -float('inf')
        for acct in live:
            rt = _runtime_for(gkey, acct['uid'])
            rt.swrr_current += float(acct['pick_weight'])
            if rt.swrr_current > best_score:
                best_score = rt.swrr_current
                best_acct = acct
        _runtime_for(gkey, best_acct['uid']).swrr_current -= total_weight

        if binding:
            sticky_map = _sticky_by_group.setdefault(gkey, {})
            sticky_map[binding] = (best_acct['uid'], now)
            if len(sticky_map) > _MAX_STICKY_PER_GROUP:
                expired_keys = [k for k, (_, ts) in sticky_map.items() if now - ts > _STICKY_TTL_SECONDS]
                for k in expired_keys:
                    sticky_map.pop(k, None)
                if len(sticky_map) > _MAX_STICKY_PER_GROUP:
                    # 仍在窗口内的也按最旧淘汰，保证硬上限。
                    overflow = len(sticky_map) - _MAX_STICKY_PER_GROUP
                    for k, _ in sorted(sticky_map.items(), key=lambda kv: kv[1][1])[:overflow]:
                        sticky_map.pop(k, None)

        return best_acct


def _parse_reset_until(text: str, now: float, headers=None) -> float:
    """同一时刻解析上游等待信号，未声明等待的限流使用本组 60 秒退避。"""
    return now + (upstreamerrors.retry_seconds(headers, text, now=now) or _DEFAULT_SOFT_COOLDOWN)


def _infer_enum_types(node: object) -> None:
    """为工具参数中仅有 `enum` 而无 `type` 的节点补齐标量类型（对齐上游 0025 补丁）。"""
    if isinstance(node, dict):
        enum_vals = node.get('enum')
        if isinstance(enum_vals, list) and enum_vals and 'type' not in node:
            inferred = _enum_scalar_type(enum_vals)
            if inferred:
                node['type'] = inferred
        for k, v in node.items():
            if k in ('properties', 'patternProperties', 'definitions', '$defs') and isinstance(v, dict):
                for sub in v.values():
                    _infer_enum_types(sub)
            elif k in ('items', 'additionalProperties', 'not', 'contains'):
                _infer_enum_types(v)
            elif k in ('anyOf', 'oneOf', 'allOf', 'prefixItems') and isinstance(v, list):
                for sub in v:
                    _infer_enum_types(sub)
    elif isinstance(node, list):
        for item in node:
            _infer_enum_types(item)


def _enum_scalar_type(vals: list) -> str:
    typ = ''
    for v in vals:
        if isinstance(v, bool):
            cur = 'boolean'
        elif isinstance(v, int):
            cur = 'integer'
        elif isinstance(v, float):
            cur = 'integer' if v.is_integer() else 'number'
        elif isinstance(v, str):
            cur = 'string'
        else:
            return ''
        if not typ:
            typ = cur
        elif typ == cur:
            continue
        elif {typ, cur} == {'integer', 'number'}:
            typ = 'number'
        else:
            return ''
    return typ


class _InvalidToolChoice(ValueError):
    """指定工具或范围无法等价转换。发请求前失败，避免误放行其它工具。"""


def _choice_name(choice: object) -> str:
    if not isinstance(choice, dict) or not isinstance(choice.get('type'), str):
        raise _InvalidToolChoice('tool_choice 必须指定工具类型')
    if choice['type'].strip().lower() not in ('function', 'tool'):
        raise _InvalidToolChoice('tool_choice 仅支持已声明的函数工具')
    fn = choice.get('function', choice)
    name = fn.get('name') if isinstance(fn, dict) else None
    if 'name' in choice and choice['name'] != name:
        raise _InvalidToolChoice('tool_choice 含有冲突的函数名称')
    if not isinstance(name, str) or not name.strip() or name.strip().lower() in ('none', 'auto', 'required'):
        raise _InvalidToolChoice('tool_choice 缺少有效的函数名称或名称与选择模式冲突')
    return name.strip()


def _restrict_tools(payload: dict, choice: dict) -> str:
    """只转发白名单里有唯一定义的函数。Chat 与 Responses 的限制对象层级不同。"""
    if 'allowed_tools' in choice and ('tools' in choice or 'mode' in choice):
        raise _InvalidToolChoice('allowed_tools 请只提供一套限制')
    spec = choice.get('allowed_tools', choice)
    allowed = spec.get('tools') if isinstance(spec, dict) else None
    tools = payload.get('tools')
    if not isinstance(allowed, list) or not allowed or not isinstance(tools, list):
        raise _InvalidToolChoice('allowed_tools 必须列出本次可用的函数')
    mode = spec.get('mode', 'auto')
    if mode not in ('auto', 'required'):
        raise _InvalidToolChoice('allowed_tools.mode 只支持 auto 或 required')
    names = {_choice_name(item) for item in allowed}
    selected = []
    for tool in tools:
        if not isinstance(tool, dict) or tool.get('type') != 'function':
            continue
        fn = tool.get('function')
        name = fn.get('name') if isinstance(fn, dict) else None
        if isinstance(name, str) and name in names:
            selected.append(tool)
    if len(selected) != len(names) or {tool['function']['name'] for tool in selected} != names:
        raise _InvalidToolChoice('allowed_tools 引用了未声明或重复定义的函数')
    payload['tools'] = selected
    # 旧式函数声明和选择不能在白名单以外另开入口。
    payload.pop('functions', None)
    payload.pop('function_call', None)
    return mode


def _normalize_tool_choice(payload: dict) -> None:
    """本地分组不会经过 Go 的 normalizeToolChoice，需在这里转换成上游的字符串。"""
    choice = payload.pop('tool_choice', None)
    if choice is None:
        return
    if isinstance(choice, str):
        mode = choice.strip()
        if not mode:
            raise _InvalidToolChoice('tool_choice 不能为空')
    elif isinstance(choice, dict):
        if 'disable_parallel_tool_use' in choice and type(choice['disable_parallel_tool_use']) is not bool:
            raise _InvalidToolChoice('disable_parallel_tool_use 必须是布尔值')
        if choice.get('disable_parallel_tool_use') is True:
            payload['parallel_tool_calls'] = False
        kind = choice.get('type')
        mode = kind.strip().lower() if isinstance(kind, str) else ''
        if mode == 'any':
            mode = 'required'
        elif mode in ('function', 'tool'):
            mode = _choice_name(choice)
        elif mode == 'allowed_tools':
            mode = _restrict_tools(payload, choice)
        elif mode not in ('none', 'auto', 'required'):
            raise _InvalidToolChoice('不能在本组执行该 tool_choice 类型')
    else:
        raise _InvalidToolChoice('tool_choice 必须为字符串或对象')
    if mode.lower() == 'none':
        for field in ('tools', 'functions', 'function_call'):
            payload.pop(field, None)
        return
    payload['tool_choice'] = mode


def _prepare_outbound_body(body: dict, bare_model: str) -> dict:
    """归一化发往腾讯对话接口的请求体：裸模型名、强制流式、工具枚举补全。

    与上游 `PrepareBody` 保持关键口径一致：强制 stream（腾讯拒绝非流式）、
    未显式带 `stream_options` 时补 `include_usage`（否则流式 usage/credit 会丢）、
    `max_completion_tokens` 翻译成腾讯认识的 `max_tokens`。
    """
    payload = copy.deepcopy(body)
    payload['model'] = bare_model
    payload['stream'] = True
    # 上游 D7：官方 CLI 流式必发 include_usage；未带则补，显式带则不覆盖。
    if 'stream_options' not in payload:
        payload['stream_options'] = {'include_usage': True}
    # 上游只认 max_tokens；OpenAI 新客户端只发 max_completion_tokens。
    alias = payload.pop('max_completion_tokens', None)
    if 'max_tokens' not in payload and type(alias) is int and alias > 0:
        payload['max_tokens'] = alias
    _normalize_tool_choice(payload)

    msgs = payload.get('messages')
    if isinstance(msgs, list):
        normalized: list[dict] = []
        for m in msgs:
            if not isinstance(m, dict):
                continue
            item = dict(m)
            if item.get('role') == 'developer':
                item['role'] = 'system'
            normalized.append(item)
        # 不在这里凭空插入 system：上游 passthrough 模式原样转发客户端消息，
        # 没有 system 也是合法请求；强塞一句通用提示词会改变模型行为并制造
        # 与上游不一致的出站指纹。
        payload['messages'] = normalized

    for key in ('tools', 'functions'):
        items = payload.get(key)
        if not isinstance(items, list):
            continue
        for entry in items:
            if not isinstance(entry, dict):
                continue
            fn = entry.get('function')
            if isinstance(fn, dict) and 'parameters' in fn:
                _infer_enum_types(fn['parameters'])
            if 'parameters' in entry:
                _infer_enum_types(entry['parameters'])
    return payload


def _classify_failure(
    gkey: str,
    uid: str,
    bare_model: str,
    status_code: int,
    code: object,
    raw_text: str,
    *,
    path: str = '',
    headers=None,
    auth_signal: str = '',
    attempt: _Attempt | None = None,
) -> str:
    """更新本次请求实际使用的凭证状态，返回处置类别或明确的认证原因。"""
    now = time.time()
    code_str = str(code or '').strip()

    if 300 <= status_code < 400:
        return 'auth_gateway_unavailable'
    signal = auth_signal or tencent._dispatch_auth_signal(status_code, raw_text, headers, code)
    if not signal and (200 <= status_code < 300 or status_code in (400, 429)):
        rate = upstreamerrors.provider_rate(raw_text)
        if rate == 'model_busy' and bare_model:
            return 'model_busy'
        if rate:
            code_str = '429'
    if not signal and status_code not in (401, 402, 403, 429, 503):
        status_code = _WAIT_STATUS.get(code_str, status_code)
    if signal in ('auth_realm_unavailable', 'account_changed'):
        return signal
    if signal:
        # 网关错误页不能证明登录失效。只采信响应头中的明确等待，不读页面文字。
        wait = upstreamerrors.retry_seconds(headers, '' if signal == 'auth_gateway_unavailable' else raw_text,
                                            now=now)
        if signal == 'auth_gateway_unavailable' and not wait:
            if status_code != 403:
                return signal
            wait = _DEFAULT_SOFT_COOLDOWN
        with _state_change(gkey, uid, attempt) as rt:
            if rt is None:
                return 'account_changed'
            if wait:
                rt.wait_until(now + wait, f'upstream {status_code}')
            if signal == 'auth_gateway_unavailable':
                return signal
            rt.err_total += 1
            rt.consecutive_fails += 1
            rt.last_err = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now))
            # 并发请求的晚到结果不能降低保护等级，尤其不能让重登清掉策略限制。
            if not rt.disabled or signal == 'account_restricted':
                if (signal == 'token_expired' and rt.auth_until > now
                        and rt.auth_failure not in ('', 'token_expired')):
                    return rt.auth_failure
                rt.auth_failure = signal
                rt.expired_credential = ''
                if signal == 'session_dead' and not status_code and attempt and attempt.account.get('_access_expired'):
                    rt.renewal_refused = grouppin.access_generation(attempt.account)
                if signal == 'token_expired' and attempt and attempt.account.get('refresh_token'):
                    # 刷新接口本身拒绝（status_code=0），或刚换发的 AT 仍立即报过期。
                    # 不反复强刷，不重放，待同号真正换证或管理员重新登录。
                    generation = grouppin.access_generation(attempt.account)
                    if not status_code or attempt.account.get('_access_expired') or rt.renewal_refused == generation:
                        rt.renewal_refused = generation
                    else:
                        rt.expired_credential = generation
                        rt.renewal_refused = ''
                if signal in ('account_restricted', 'token_revoked'):
                    rt.disabled = True
                    rt.auth_until = 0
                    rt.disabled_reason = upstreamerrors.AUTH_REASONS[signal]
                else:
                    rt.auth_until = max(rt.auth_until, now + _DEFAULT_SOFT_COOLDOWN)
        return signal

    # 错误信封可能回显请求或调试字段。只检查实际错误文案，不扫描完整 JSON。
    low = ''
    if status_code in (402, 503):
        code_str = str(status_code)
    elif status_code == 429:
        if code_str == '6020' or 'queue.waiting.title' in tencent._parse_error_body(raw_text, status_code)[1]:
            return 'queue'
        if code_str not in ('6004', '14017', '14018'):
            code_str = '429'
    elif raw_text:
        message = tencent._parse_error_body(raw_text, status_code)[1].lstrip()
        if not message.startswith(('{', '[', '<', '"')):
            low = message.lower()

    # 渠道校验（11-128 / 11128）是**请求级**拒绝，不是账号被封。它的封套可能
    # 带历史遗留的 `msg: request illegal`；必须先于「账号封禁」判断，且不改
    # 任何账号状态（上游补丁 0006/0039 的事故就是把它当封禁，整池被杀）。
    if code_str in _REQUEST_REJECTIONS or any(marker in low for marker in (
            'blocked by security policy', 'unapproved channel', 'illegal api invocation')):
        return 'request_rejected'
    if tencent._provider_rate_limit(code_str, low):
        code_str = '429'

    # 该账号无此模型（11102）：仅屏蔽该模型，账号对其它模型仍健康。
    # `/console` 兜底路径的 11102 只说明这条路径没有该模型，不代表账号缺模型；
    # 不写模型负缓存、不喂连败，直接换下一个账号/路径（上游 0018/0031）。
    if status_code not in (401, 403) and (code_str == '11102' or 'service info not found' in low):
        if bare_model and '/console' not in path:
            with _state_change(gkey, uid, attempt) as rt:
                if rt is None:
                    return 'account_changed'
                blocks = rt.model_blocks
                previous = blocks.get(bare_model)
                if not previous or previous[0] <= now or previous[1] != _MODEL_RATE_REASON:
                    blocks[bare_model] = (now + _MODEL_MISSING_TTL, _MODEL_MISSING_REASON)
        return 'model_missing'

    if status_code == 400 and code_str in _CHAT_BAD_REQUEST_CODES:
        return 'client_error'

    with _state_change(gkey, uid, attempt) as rt:
        if rt is None:
            return 'account_changed'
        rt.err_total += 1
        rt.consecutive_fails += 1
        rt.last_err = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now))

        # 1) 模型级 / 账号级限流（6004 / 429）
        if code_str in ('429', '6004'):
            until = _parse_reset_until(raw_text, now, headers)
            if bare_model and code_str == '6004':
                previous = rt.model_blocks.get(bare_model)
                if previous and previous[1] == _MODEL_RATE_REASON:
                    until = max(until, previous[0])
                rt.model_blocks[bare_model] = (until, _MODEL_RATE_REASON)
            else:
                rt.wait_until(until, '429 rate limit')
            return 'rate_limit'

        # 2) 账号封禁（渠道校验已在前面排除）
        if status_code in (400, 403) and ('request illegal' in low or 'account banned' in low):
            rt.disabled = True
            rt.auth_failure = 'account_restricted'
            rt.auth_until = 0
            rt.disabled_reason = upstreamerrors.AUTH_REASONS['account_restricted']
            return 'account_restricted'

        # 3) 积分耗尽（402 / 14018）
        if status_code == 402 or code_str == '14018' or any(h in low for h in tencent._PROBE_CREDIT_HINTS):
            wait = upstreamerrors.retry_seconds(headers, raw_text, now=now) or 0
            rt.wait_until(now + max(_DEFAULT_CREDIT_COOLDOWN, wait), '14018 credit exhausted')
            return 'credit_exhausted'

        # 4) 其它上游异常。明确声明的 503 等待时间也要在后续未发出请求时保留。
        wait = upstreamerrors.retry_seconds(headers, raw_text, now=now)
        if (wait or status_code in (401, 403, 404) or status_code >= 500
                or code_str in ('12153', '14017', '11140')):
            cooldown = _DEFAULT_SERVER_COOLDOWN if status_code >= 500 else _DEFAULT_SOFT_COOLDOWN
            reason = f'upstream {status_code}'
            if wait and status_code == 502:
                reason = 'upstream 503'
            rt.wait_until(now + (wait or cooldown), reason)
            return 'rotate'

        # 5) 明确的客户端请求体格式错误（如 11133 参数 schema 错 / 11148 历史不匹配）：不轮转
        rt.consecutive_fails = max(0, rt.consecutive_fails - 1)
        return 'client_error'


def _note_success(gkey: str, uid: str, attempt: _Attempt | None = None) -> None:
    now = time.time()
    with _state_change(gkey, uid, attempt) as rt:
        if rt is None:
            return
        rt.success_count += 1
        rt.consecutive_fails = 0
        if getattr(rt, 'rate_streak', 0):
            rt.rate_streak = 0
            _mark_dirty(gkey)
        # 同一凭证更早发出的慢请求可能在过期回执之后成功，不能撤销预续期。
        stale = attempt and (rt.renewal_blocked(attempt.account) or (
            rt.expired_credential and rt.expired_credential == grouppin.access_generation(attempt.account)))
        if not rt.disabled and rt.auth_until <= now and not stale:
            rt.auth_failure = ''
            rt.expired_credential = ''
            rt.renewal_refused = ''
        rt.last_success = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now))


async def _account_paused(acct: dict) -> bool:
    """该账号是否处于保护性暂停；读不到风险状态时按暂停处理（fail closed）。

    与 `tencent._risk_checked_client` 同一语义：被预警暂停的账号不向腾讯发请求。
    这里在直连前显式检查，避免绕开 `_account_http_client` 的暂停闸门。
    """
    directory = str(acct.get('_risk_auth_dir') or '').strip()
    if not directory:
        return False
    try:
        from . import accountrisk
        return accountrisk.paused_cached(str(acct.get('uid') or ''), directory)
    except Exception as exc:  # noqa: BLE001
        logger.warning('分组账号风险状态读取失败 uid=%s: %s',
                       str(acct.get('uid') or '')[:8], exc)
        return True


async def _try_refresh_account_token(acct: dict) -> bool:
    """用账号自带的 refreshToken 续期并原子写回本分组目录。"""
    acct.pop('_refresh_busy', None)
    acct.pop('_refresh_wait', None)
    acct.pop('_refresh_server_wait', None)
    acct.pop('_refresh_failure', None)
    path = acct.get('path')
    if not isinstance(path, Path) or path.is_symlink() or not acct.get('refresh_token'):
        return False
    try:
        # 对话返回 401 时，另一请求可能已完成轮换并退出了在途表。
        # 只接受同一账号、同一版本且尚未过期的新凭证，不能重发手上的旧令牌。
        raw = wb2api.read_account_file(path.name, path.parent)
        current = _parse_group_account(path, raw)
        if (not current or current['realm'] != acct['realm']
                or grouppin.identity(current) != grouppin.identity(acct)):
            return False
        if not tencent.same_refresh_snapshot(raw, acct) and await _account_paused(current):
            return False
        # 必须把请求开始时的版本交给续期锁复核。直接交最新文件会把并行进程刚
        # 换发的凭据再提交一次，直接复用则可能采纳从备份还原的旧凭据。
        ok, message, fields = await renew.refresh_and_save(path.name, path.parent, acct)
        if ok:
            acct.update(fields)
        elif fields.get('refresh_busy'):
            acct['_refresh_busy'] = True
        elif fields.get('refresh_throttled'):
            wait = fields.get('retry_after')
            if type(wait) is not int or not 0 < wait <= 86400:
                wait = _DEFAULT_SOFT_COOLDOWN
            acct['_refresh_server_wait'] = wait, '429 rate limit'
        elif fields.get('refresh_wait'):
            acct['_refresh_wait'] = fields['refresh_wait']
            if fields.get('auth_signal') == 'auth_rejected':
                acct['_refresh_failure'] = 'auth_rejected'
            wait = fields.get('retry_after')
            if type(wait) is int and 0 < wait <= 86400:
                reason = 'upstream 401' if acct.get('_refresh_failure') else 'upstream 503'
                acct['_refresh_server_wait'] = wait, reason
        elif fields.get('refresh_skipped') or fields.get('refresh_unsaved'):
            acct['_refresh_failure'] = 'account_changed'
        elif fields.get('auth_signal') in upstreamerrors.AUTH_MESSAGES:
            acct['_refresh_failure'] = fields['auth_signal']
        else:
            # 兼容旧版续期接口返回的固定摘要，不解析远端错误正文。
            for code, summary in upstreamerrors.AUTH_MESSAGES.items():
                if message == summary:
                    acct['_refresh_failure'] = code
                    break
        return ok
    except (ValueError, OSError) as exc:
        logger.warning('分组账号令牌自动续期失败 uid=%s: %s', acct.get('uid', '')[:8], type(exc).__name__)
        return False


class _GroupResponse:
    """与 `httpx.Response` 读写接口完全兼容的响应包装对象。"""

    def __init__(
        self,
        status_code: int,
        *,
        json_data: object = None,
        raw_bytes: bytes | None = None,
        headers: dict[str, str] | None = None,
        byte_stream: AsyncIterator[bytes] | None = None,
        closer=None,
        account_label: str = '',
    ) -> None:
        self.status_code = status_code
        self.wb_group_account = str(account_label or '').strip()
        self.wb_stream_error = ''
        self._json_data = json_data
        if raw_bytes is not None:
            self._raw = raw_bytes
        elif json_data is not None:
            self._raw = json.dumps(json_data, ensure_ascii=False).encode('utf-8')
        else:
            self._raw = b''
        base_headers = {'content-type': 'application/json'}
        if headers:
            for k, v in headers.items():
                if k.lower() == GROUP_ACCOUNT_HEADER:
                    if not self.wb_group_account and v:
                        self.wb_group_account = str(v).strip()
                    continue
                base_headers[k.lower()] = v
        self.headers = httpx.Headers(base_headers)
        self._stream = byte_stream
        self._closer = closer
        self._closed = False

    @property
    def text(self) -> str:
        return self._raw.decode('utf-8', errors='replace')

    def json(self) -> object:
        if self._json_data is not None:
            return self._json_data
        return json.loads(self.text)

    async def aread(self) -> bytes:
        if self._stream is not None:
            chunks: list[bytes] = []
            async for chunk in self._stream:
                chunks.append(chunk)
            self._stream = None
            self._raw = b''.join(chunks)
        return self._raw

    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        if self._stream is not None:
            stream, self._stream = self._stream, None
            async for chunk in stream:
                yield chunk
        elif self._raw:
            yield self._raw

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._closer is not None:
            await self._closer()


def _oai_err_response(
    message: str,
    status_code: int,
    *,
    err_type: str = 'api_error',
    code: str | None = None,
    account_label: str = '',
    retry_at: float | None = None,
    reason: str = '',
) -> _GroupResponse:
    headers = {GROUP_ACCOUNT_HEADER: account_label} if account_label else {}
    if retry_at is not None and math.isfinite(retry_at):
        headers['retry-after'] = str(max(1, math.ceil(retry_at - time.time())))
    error = {'message': message, 'type': err_type, 'code': code}
    if reason in upstreamerrors.POOL_MESSAGES:
        error['reason'] = reason
    return _GroupResponse(
        status_code,
        json_data={'error': error},
        headers=headers,
    )


def _reserve_error(*reasons: str) -> _GroupResponse:
    # 多账号失败只汇总一致的原因，不暴露候选账号、余额、阈值或上游原文。
    reason = reasons[0] if reasons and len(set(reasons)) == 1 else 'unverified'
    return _GroupResponse(503, json_data={'error': {
        'message': spendguard.MESSAGE, 'type': 'api_error', 'code': spendguard.CODE,
        'reserve_source': 'panel',
        'reserve_reason': reason if reason in spendguard.RESERVE_REASONS else 'unverified',
    }})


def _unavailable(reason: str, label: str = '', retry_at: float | None = None) -> _GroupResponse:
    return _oai_err_response(upstreamerrors.POOL_MESSAGES[reason], 503, code='no_healthy_account',
                             reason=reason, account_label=label, retry_at=retry_at)


def _model_wait_seconds(gkey: str, realm: str, model: str, wait: int | None = None) -> int | None:
    """只在收到明确时长时缓存，晚到的短等待不能缩短原期限。"""
    with _lock:
        if not wait and not _model_busy_until:
            return None
        now = _model_clock()
        key = (gkey, realm, model)
        until = _model_busy_until.get(key, 0)
        seconds = max(wait or 0, math.ceil(until - now)) or None
        if wait:
            until = max(until, now + wait)
            # 不留存超长模型名，不挤掉还有效的等待。
            if len(_model_busy_until) >= 1024 and key not in _model_busy_until:
                for stale in [k for k, end in _model_busy_until.items() if end <= now]:
                    del _model_busy_until[stale]
            if (realm in ('cn', 'global') and 0 < len(model) <= 512
                    and (len(_model_busy_until) < 1024 or key in _model_busy_until)):
                _model_busy_until[key] = until
        if until <= now:
            _model_busy_until.pop(key, None)
        return seconds


def local_model_busy_wait(upstream: dict, realm: str, model: str) -> int | None:
    """手动探测直连上游，也应遵守该分组、版本、模型尚未结束的等待。"""
    return _model_wait_seconds(_group_key(upstream), realm, model)


def note_local_model_busy(upstream: dict, realm: str, model: str, wait: int) -> None:
    """把手动探测收到的明确等待共享给同址组的后续请求。"""
    if type(wait) is int and 0 < wait <= 86400 and upstreamsvc.uses_local_group_pool(upstream):
        _model_wait_seconds(_group_key(upstream), realm, model, wait)


def _model_busy(gkey: str, realm: str, model: str, *, received: bool = False,
                wait: int | None = None, label: str = '') -> _GroupResponse | None:
    seconds = _model_wait_seconds(gkey, realm, model, wait)
    if not received and seconds is None:
        return None
    return _GroupResponse(
        429, json_data={'error': upstreamerrors.provider_rate_error('model_busy', seconds)},
        headers={'retry-after': str(seconds)} if seconds else None, account_label=label,
    )


def _auth_error(signal: str, label: str, *, gkey: str = '', uid: str = '') -> _GroupResponse:
    if signal == 'account_changed':
        return _oai_err_response(upstreamerrors.ACCOUNT_CHANGED, 503, code=signal, account_label=label)
    retry_at = None
    if gkey and uid:
        with _lock:
            until = _runtime_for(gkey, uid).cool_until
            if until > time.time():
                retry_at = until
    return _oai_err_response(upstreamerrors.AUTH_MESSAGES[signal], 503, code=signal,
                             account_label=label, retry_at=retry_at)


async def _refresh_error(gkey: str, attempt: _Attempt, label: str) -> _GroupResponse:
    """预续期失败时，临时故障不能沿用旧令牌的拒绝原因。"""
    acct = attempt.account
    if acct.get('_refresh_busy'):
        return _unavailable('busy', label)
    now = time.time()
    retry_at = now + acct.get('_refresh_wait', 0)
    if server_wait := acct.get('_refresh_server_wait'):
        wait, reason = server_wait
        with _state_change(gkey, acct['uid'], attempt) as rt:
            if rt is None:
                return _auth_error('account_changed', label)
            rt.wait_until(now + wait, reason)
            if reason == '429 rate limit':
                return _unavailable('cooling', label, rt.cool_until)
            retry_at = max(retry_at, rt.cool_until)
    if retry_at > now:
        signal = acct.get('_refresh_failure', 'auth_gateway_unavailable')
        return _oai_err_response(upstreamerrors.AUTH_MESSAGES[signal], 503, code=signal,
                                 account_label=label, retry_at=retry_at)
    if signal := acct.get('_refresh_failure'):
        verdict = _classify_failure(gkey, acct['uid'], '', 0, '', '', auth_signal=signal, attempt=attempt)
        return _auth_error(verdict, label)
    if await _account_paused(acct):
        return _unavailable('paused', label)
    return _auth_error('auth_gateway_unavailable', label)


def _blocked_reason(rt: _AccountRuntime, acct: dict, bare_model: str, now: float) -> tuple[str, float | None]:
    """仅在确有等待截止时刻时返回时间，不能把未登录、停用或并发占满误报为模型故障。"""
    if rt.disabled:
        return ('reauth' if rt.auth_failure == 'token_revoked' else 'restricted'), None
    if rt.manual_disabled:
        return 'paused', None
    if rt.renewal_blocked(acct):
        return 'reauth', None
    if rt.auth_until > now:
        if rt.auth_failure == 'auth_rejected' or (rt.auth_failure == 'token_expired' and acct['refresh_token']):
            return 'cooling', max(rt.auth_until, rt.cool_until)
        return 'reauth', None
    if 0 < acct['expires_at'] <= now and not acct['refresh_token']:
        return 'reauth', None
    if rt.in_flight >= _MAX_IN_FLIGHT_PER_ACCOUNT:
        return 'busy', None
    block = rt.model_blocks.get(bare_model)
    if rt.cool_until > now:
        if rt.cool_reason == 'upstream 502':
            return 'upstream_unreachable', None
        if block and block[0] > now and block[1] == _MODEL_MISSING_REASON:
            return 'unavailable', None
        until = max(rt.cool_until, block[0] if block else 0)
        if rt.cool_reason == '14018 credit exhausted':
            return 'credit_exhausted', until
        return 'cooling', until
    if block and block[0] > now:
        if block[1] == _MODEL_MISSING_REASON:
            return 'missing', None
        if block[1] == _MODEL_RATE_REASON:
            return 'model_cooling', block[0]
    return 'unavailable', None


def _pool_error(
    gkey: str, accounts: list[dict], realm: str, bare_model: str,
    *, label: str = '', paused: set[str] | None = None,
) -> _GroupResponse:
    """只统计本分组、本版本。仅同一模型原因覆盖全部账号时给 404/429。"""
    now = time.time()
    reasons: set[str] = set()
    first_reset = float('inf')
    with _lock:
        for acct in accounts:
            if realm and acct.get('realm') != realm:
                continue
            uid = acct['uid']
            if paused and uid in paused:
                reasons.add('paused')
                continue
            reason, until = _blocked_reason(_runtime_for(gkey, uid), acct, bare_model, now)
            reasons.add(reason)
            if until:
                first_reset = min(first_reset, until)
    if not reasons:
        return _unavailable('empty', label)
    if reasons == {'missing'}:
        return _oai_err_response('11102: service info not found', 404, account_label=label,
                                 err_type='invalid_request_error', code='model_not_found')
    if reasons == {'model_cooling'}:
        return _oai_err_response('6004: model rate limit', 429, account_label=label,
                                 err_type='rate_limit_error', code='rate_limit_exceeded',
                                 retry_at=first_reset)
    if reasons == {'credit_exhausted'}:
        return _unavailable('credit_exhausted', label, first_reset)
    if reasons <= {'cooling', 'model_cooling', 'credit_exhausted'}:
        return _unavailable('cooling', label, first_reset)
    reason = next(iter(reasons)) if len(reasons) == 1 else 'unavailable'
    return _unavailable(reason, label)


def _request_error(reason: str, label: str) -> _GroupResponse:
    return _oai_err_response(upstreamerrors.REQUEST_MESSAGES[reason], 400,
                             err_type='invalid_request_error', code=reason, account_label=label)


def _failure_outcome(
    gkey: str, uid: str, bare_model: str, status: int, code: object, message: str,
    raw: str, path: str, label: str, *, headers=None, auth_signal: str = '',
    attempt: _Attempt | None = None, event: bool = False,
) -> dict:
    """流式和非流式错误共用同一分类、等待截止时间和对外文案。"""
    verdict = _classify_failure(gkey, uid, bare_model, status, code, raw, path=path,
                                headers=headers, auth_signal=auth_signal, attempt=attempt)
    if verdict in upstreamerrors.AUTH_MESSAGES or verdict == 'account_changed':
        return {'kind': 'no_retry', 'response': _auth_error(verdict, label, gkey=gkey, uid=uid)}
    key = str(code).strip()
    wait = upstreamerrors.retry_seconds(headers, raw)
    retry_at = time.time() + wait if wait else None
    if verdict == 'model_busy':
        realm = attempt.account['realm'] if attempt else ''
        return {'kind': 'no_retry', 'reason': verdict, 'response': _model_busy(
            gkey, realm, bare_model, received=True, wait=wait, label=label)}
    if verdict == 'request_rejected':
        # 先处理认证和限流。只从同一错误节点判定请求拒绝，不能把事件的合成状态当成 HTTP 状态。
        if reason := tencent._request_reason(key, raw, 200 if event else status):
            return {'kind': 'no_retry', 'reason': verdict, 'response': _request_error(reason, label)}
        return {'kind': 'no_retry', 'response': _oai_err_response(
            '上游拒绝了本次请求', 403 if status == 403 or key == '11158' else 400,
            err_type='invalid_request_error', code='11158' if key == '11158' else 'content_blocked',
            account_label=label, retry_at=retry_at)}
    if verdict == 'queue':
        return {'kind': 'no_retry', 'response': _oai_err_response(
            '上游请求排队中，请稍后再试。', 429, err_type='rate_limit_error', code='upstream_queue',
            account_label=label, retry_at=retry_at)}
    if verdict == 'credit_exhausted' or (verdict == 'rotate' and (
            status in (402, 403, 404, 503) or key in ('403', '503', '11140', '14017')
            or wait or tencent._retry_disabled(raw))):
        with _lock:
            until = _runtime_for(gkey, uid).cool_until
        reason = 'credit_exhausted' if verdict == 'credit_exhausted' else 'cooling'
        return {'kind': 'no_retry', 'response': _unavailable(reason, label, until)}
    if verdict == 'model_missing' and (wait or tencent._retry_disabled(raw)):
        return {'kind': 'no_retry', 'response': _oai_err_response(
            '11102: service info not found', 404, err_type='invalid_request_error',
            code='model_not_found', account_label=label, retry_at=retry_at)}
    if verdict == 'client_error':
        return {'kind': 'client_error', 'response': _oai_err_response(
            (message or 'Invalid request')[:500], status,
            err_type='invalid_request_error', code=str(code or 'invalid_request'), account_label=label)}
    if verdict == 'rate_limit':
        with _lock:
            rt = _runtime_for(gkey, uid)
            model_rate = str(code).strip() == '6004' and bare_model
            block = rt.model_blocks.get(bare_model)
            until = max(rt.cool_until, block[0] if block and block[1] == _MODEL_RATE_REASON else 0)
        reason = '6004: model rate limit' if model_rate else '429: rate limit'
        return {'kind': 'no_retry', 'until': until, 'response': _oai_err_response(
            reason, 429, err_type='rate_limit_error', code='rate_limit_exceeded',
            account_label=label, retry_at=until)}
    return {'kind': verdict, 'message': '11102: service info not found' if verdict == 'model_missing' else ''}


def _preflight_rejection(guard: spendguard.SpendGuard, gkey: str, uid: str, label: str,
                         attempt: _Attempt) -> _GroupResponse | None:
    """余额或模型预检收到明确拒绝时直接终止，不再改选其它账号。"""
    if not guard.refusal:
        return None
    status, code, signal, wait = guard.refusal
    if 300 <= status < 400:
        return _reserve_error('unavailable')
    if not signal and code in upstreamerrors.REQUEST_MESSAGES:
        return _request_error(code, label)
    outcome = _failure_outcome(gkey, uid, '', status, code, '', '', '', label,
                               headers={'retry-after': str(wait)} if wait else None,
                               auth_signal=signal, attempt=attempt)
    if outcome['kind'] == 'no_retry':
        return outcome['response']
    return _reserve_error(guard.reserve_reason)


def _first_event_failure(
    gkey: str, uid: str, bare_model: str, code: object, message: str,
    raw: str, path: str, label: str, *, headers=None, attempt: _Attempt | None = None,
) -> dict:
    """首个 SSE 错误事件必须按其结构化业务字段定性，不能把后续正常内容当成错误描述。"""
    if raw.lstrip().startswith('data:'):
        raw = raw.lstrip()[5:].splitlines()[0].strip()
    if 'no_healthy_account' in raw:
        try:
            pool = upstreamerrors.pool_error(503, json.loads(raw))
        except (ValueError, RecursionError):
            pool = None
        if pool and pool['code'] == 'no_healthy_account':
            # 池状态不是当前凭证被撤销的证据，不能改写账号登录状态。
            wait = upstreamerrors.retry_seconds(headers, raw if upstreamerrors.pool_wait_allowed(pool) else '')
            return {'kind': 'no_retry', 'reason': 'pool_error', 'response': _unavailable(
                pool['reason'], label, time.time() + wait if wait else None)}
    if upstreamerrors.provider_rate(raw):
        return _failure_outcome(gkey, uid, bare_model, 200, code, message, raw, path, label,
                                headers=headers, attempt=attempt)
    key = str(code).strip()
    if key in _WAIT_STATUS:
        return _failure_outcome(gkey, uid, bare_model, _WAIT_STATUS[key], code, message, raw, path,
                                label, headers=headers, attempt=attempt)
    status = 400 if key in _CHAT_BAD_REQUEST_CODES else 502
    signal = upstreamerrors.auth_signal(200, raw, access_only=True)
    if not signal:
        signal = upstreamerrors.auth_signal(
            200, json.dumps({'error': {'code': code, 'message': message}}), access_only=True)
    return _failure_outcome(gkey, uid, bare_model, status, code, message, raw, path, label,
                            headers=headers, auth_signal=signal, attempt=attempt, event=True)


def _draining(gkey: str, realm: str, owner: dict | None) -> bool:
    return any(rt.in_flight and rt.realm in ('', realm) and (not owner or uid != owner['uid'])
               for uid, rt in _runtime_by_group.get(gkey, {}).items())


def _pinned_candidates(group: dict, gkey: str, accounts: list[dict], realm: str,
                       model: str) -> tuple[list[dict], _GroupResponse | None]:
    """先按组、版本确定唯一归属，再进行限流、余额和认证检查。服务端拒绝不改变绑定。"""
    if group.get('local_single_account') is not True:
        return accounts, None
    from . import accountrisk
    try:
        scoped = [a for a in accounts if a['realm'] == realm]
        with _lock:
            snap = grouppin.read(grouppin.scope(group))
            _restore_holds(snap, gkey, scoped)
            record = snap.records.get(realm)
            owner, conflict = _pin_owner(group, scoped, realm, record) if record else (None, False)
            if _draining(gkey, realm, owner):
                return [], _unavailable('busy')
            if conflict:
                return [], _unavailable('unavailable')
            if owner:
                # 仅请求准入时迁移文件名摘要，保留登录代次、撤销和所有等待。
                file_id = grouppin.digest(owner['file'])
                if file_id != record['file']:
                    record = {**record, 'file': file_id}
                    snap.replace(realm, record)
                _attach_pin(gkey, owner, snap, record)
                return [owner], None
            paused = set(accountrisk.local_pauses(group['auth_dir']))
            now = time.time()
            scoped, conflicts = _initial_pin_files(scoped, now)
            eligible = [
                a for a in scoped
                if a['uid'] not in paused and not a.get('credit_reserve_conflict')
                and not (0 < a['expires_at'] <= now and not a['refresh_token'])
                and _runtime_for(gkey, a['uid']).healthy_for_model(now, model)
            ]
            if not eligible:
                if scoped and all(a.get('credit_reserve_conflict') for a in scoped):
                    return [], _reserve_error('identity')
                if conflicts:
                    return [], _unavailable('unavailable')
                return [], _pool_error(gkey, scoped, realm, model, paused=paused)
            owner = max(eligible, key=lambda a: a['pick_weight'])
            record = grouppin.new_owner(owner)
            snap.replace(realm, record)
            rt = _attach_pin(gkey, owner, snap, record)
            _save_pin(rt)
            return [owner], None
    except grouppin.READ_ERRORS as exc:
        logger.warning('分组固定接单状态不可用 group=%s error=%s', group.get('id'), type(exc).__name__)
        return [], _unavailable('unavailable')


def _can_dispatch(group: dict, gkey: str, attempt: _Attempt, model: str = '') -> bool:
    """额度核验可能跨越重登、停用、改绑或切换调度模式。出站前再核对一次。"""
    acct = attempt.account
    if not attempt.matches_file():
        return False
    with _lock:
        rt = _runtime_for(gkey, acct['uid'])
        if rt.login_generation is not attempt.generation or not rt.healthy_for_model(time.time(), model):
            return False
        try:
            if group.get('local_single_account') is True:
                snap = grouppin.read(grouppin.scope(group))
                record = snap.records.get(acct['realm'])
                return bool(rt.pin and record and rt.pin.record == record
                            and record['owner'] == grouppin.identity(acct))
            if 'local_single_account' in group:
                current = db.query_one('SELECT 1 FROM upstreams WHERE id=? AND base_url=? AND auth_dir=? '
                                       'AND enabled=1 AND local_single_account=0', grouppin.scope(group))
                if current:
                    rt.pin = None
                return bool(current)
            return True
        except grouppin.READ_ERRORS:
            return False


def _listed_model(model: dict, realm: str, now: int) -> dict | None:
    """只投影公开能力。独立组的模型目录不应回填其它组或版本的信息。"""
    from . import modelpromotions

    raw = model.get('id')
    if not isinstance(raw, str) or not raw.strip() or model.get('disabled'):
        return None
    mid = raw.strip()
    prefixes = ('cn:', 'global:')
    if mid.lower().startswith(prefixes):
        declared, mid = split_model_realm(mid)
        if declared != realm or not mid or mid.lower().startswith(prefixes):
            return None
    item = {'id': f'global:{mid}' if realm == 'global' else mid,
            'object': 'model', 'created': now, 'owned_by': 'workbuddy'}
    item.update(modelpromotions.public_fields(model, now=now))
    for key in ('name', 'description', 'credits', 'vendor'):
        value = model.get(key)
        if isinstance(value, str) and value.strip():
            item[key] = value.strip()
    tags = model.get('tags')
    if isinstance(tags, list):
        valid = [tag for tag in tags if isinstance(tag, str) and tag]
        if valid:
            item['tags'] = valid
    for source, key in (('max_input_tokens', 'context_length'), ('context_length', 'context_length'),
                        ('max_output_tokens', 'max_output_tokens')):
        value = model.get(source)
        if type(value) is int and 0 < value < 2**53:
            item[key] = value
    for key in ('supports_images', 'supports_tool_call', 'supports_reasoning'):
        if type(model.get(key)) is bool:
            item[key] = model[key]
    if model.get('is_default') is True:
        item['is_default'] = True
    if item.get('supports_reasoning') is False:
        return item
    if model.get('only_reasoning') is True:
        item['only_reasoning'] = True
    if isinstance(model.get('reasoning_summary'), str) and model['reasoning_summary']:
        item['reasoning_summary'] = model['reasoning_summary']
    raw_efforts = model.get('efforts')
    if isinstance(raw_efforts, list):
        efforts = list(dict.fromkeys(e.strip() for e in raw_efforts if isinstance(e, str) and e.strip()))
        if efforts:
            item['reasoning_supported_efforts'] = efforts
            if model.get('default_effort') in efforts:
                item['reasoning_default_effort'] = model['default_effort']
    return item


class GroupPoolClient:
    """面向单个同址账号分组的异步上游客户端（替代直连默认上游的 `httpx.AsyncClient`）。"""

    def __init__(self, upstream: dict, timeout: float = 120, *, connect: float = 5) -> None:
        self.upstream = upstream
        # 固定接单始终沿用原来的初选与交接，不因积分消耗而换绑。
        self._expiring_first = (upstream.get('local_expiring_first') is True
                                and upstream.get('local_single_account') is not True)
        self.timeout = timeout
        self.connect = connect

    async def __aenter__(self) -> 'GroupPoolClient':
        return self

    async def __aexit__(self, *args: object) -> bool:
        await self.aclose()
        return False

    async def aclose(self) -> None:
        return None

    def build_request(self, method: str, url: str, *, json: object = None,
                      headers: dict | None = None, **kwargs: object) -> dict:
        return {
            'method': method.upper(),
            'url': url,
            'json': json,
            'headers': dict(headers or {}),
        }

    async def get(self, url: str, *, headers: dict | None = None, realm: str = '',
                  **kwargs: object) -> _GroupResponse:
        if url.rstrip('/').endswith('/v1/models'):
            return await self._handle_models(realm)
        return _oai_err_response(f'不支持的分组端点：{url}', 404, code='not_found')

    async def post(self, url: str, *, json: object = None,
                   headers: dict | None = None, **kwargs: object) -> _GroupResponse:
        return await self.send(self.build_request('POST', url, json=json, headers=headers))

    async def send(self, req: dict, *, stream: bool = False) -> _GroupResponse:
        method = str(req.get('method') or 'POST').upper()
        url = str(req.get('url') or '')
        if method == 'GET':
            return await self.get(url, headers=req.get('headers'))
        body = req.get('json') if isinstance(req.get('json'), dict) else {}
        hdrs = dict(req.get('headers') or {})
        url = url.rstrip('/')
        if url.endswith('/v1/tools/search'):
            return await self._handle_tool_search(body)
        if '/v1/tools/search/' in url:
            return await self._handle_tool_search(body, path_realm=url.rsplit('/v1/tools/search/', 1)[1])
        return await self._handle_chat(body, hdrs, want_stream=stream)

    def _auth_dir(self) -> Path:
        return Path(str(self.upstream.get('auth_dir') or '').strip())

    async def _open_account_client(self, acct: dict):
        proxy = config.account_proxy(acct)
        if proxy is None:
            return config.http_client(self.timeout, connect=self.connect)
        return config.http_client(self.timeout, connect=self.connect, proxy=proxy)

    async def _prepare_dispatch(
        self, gkey: str, attempt: _Attempt, label: str, model: str = '',
    ) -> tuple[bool, _GroupResponse | None]:
        """仅为本地到期、之前明确报告过期或缺失的访问令牌预续期。"""
        acct = attempt.account
        with _lock:
            rt = _runtime_for(gkey, acct['uid'])
            if rt.renewal_blocked(acct):
                return False, _unavailable('reauth', label)
            expired = rt.expired_credential
        if expired and acct.get('refresh_token') and expired == grouppin.access_generation(acct):
            acct['_access_expired'] = True
        elif acct['access_token'] and not 0 < acct['expires_at'] <= time.time():
            return False, None
        if not _can_dispatch(self.upstream, gkey, attempt, model):
            return False, _auth_error('account_changed', label)
        if not await _try_refresh_account_token(acct):
            return False, await _refresh_error(gkey, attempt, label)
        if await _account_paused(acct):
            return False, _unavailable('paused', label)
        if not _can_dispatch(self.upstream, gkey, attempt, model):
            return False, _auth_error('account_changed', label)
        return True, None

    async def _handle_chat(
        self,
        body: dict,
        inbound_headers: dict,
        *,
        want_stream: bool,
    ) -> _GroupResponse:
        requested_model = str(body.get('model') or '').strip()
        target_realm, bare_model = split_model_realm(requested_model)
        if not bare_model:
            return _oai_err_response('model 不能为空', 400, err_type='invalid_request_error', code='invalid_model')

        try:
            outbound_body = _prepare_outbound_body(body, bare_model)
        except _InvalidToolChoice as exc:
            return _oai_err_response(str(exc), 400, err_type='invalid_request_error', code='invalid_tool_choice')
        group_dir = self._auth_dir()
        gkey = _group_key(self.upstream)
        if busy := _model_busy(gkey, target_realm, bare_model):
            return busy
        accounts = _load_group_accounts(group_dir)
        accounts, failure = _pinned_candidates(self.upstream, gkey, accounts, target_realm, bare_model)
        if failure is not None:
            return failure
        if not accounts:
            return _unavailable('empty')

        sticky_key = _extract_sticky_key(body)
        trace_id = inbound_headers.get('X-Trace-ID') or inbound_headers.get('x-trace-id')
        conv_id = ''
        if sticky_key.startswith('conv:'):
            conv_id = sticky_key[5:]
        if not conv_id:
            conv_id = uuid.uuid4().hex
        turn_req_id = uuid.uuid4().hex

        tried: set[str] = set()
        saw_any_attempt = False
        reserve_skipped: list[str] = []
        all_model_missing = True
        paused: set[str] = set()
        last_account_label = ''

        deadline = time.monotonic() + min(max(float(self.timeout), 30.0),
                                          _MAX_REQUEST_SECONDS)
        max_attempts = min(max(3, len(accounts)), _MAX_RETRY_ATTEMPTS)
        for _ in range(max_attempts):
            if time.monotonic() >= deadline:
                break
            acct = _select_next_account(
                gkey,
                accounts,
                target_realm=target_realm,
                bare_model=bare_model,
                tried=tried,
                sticky_key=sticky_key,
                expiring_first=self._expiring_first,
            )
            if acct is None:
                break

            uid = acct['uid']
            tried.add(uid)
            if acct.get('credit_reserve_conflict'):
                reserve_skipped.append('identity')
                continue
            label = format_account_label(acct.get('nickname', ''), uid)

            attempt = _Attempt.start(gkey, acct)
            if not _begin_attempt(gkey, uid, bare_model, realm=acct['realm']):
                continue
            guard = spendguard.SpendGuard()
            outcome = None
            try:
                outcome = await self._attempt_single_account_chat(
                    guard=guard,
                    gkey=gkey,
                    acct=acct,
                    label=label,
                    bare_model=bare_model,
                    requested_model=requested_model,
                    outbound_body=outbound_body,
                    conv_id=conv_id,
                    turn_req_id=turn_req_id,
                    trace_id=trace_id,
                    want_stream=want_stream,
                    attempt=attempt,
                )
            finally:
                # 流式成功接管时 in_flight 在流关闭时扣减；非流式或失败在此处立即释放
                if not getattr(outcome, '_holds_inflight', False):
                    _finish_attempt(gkey, uid, guard)

            kind = outcome['kind']
            if kind == spendguard.CODE:
                reserve_skipped.append(guard.reserve_reason)
                continue
            saw_any_attempt = True
            last_account_label = label
            if kind == 'ok':
                return outcome['response']
            if kind in ('client_error', 'no_retry'):
                return outcome['response']
            if kind == 'model_missing':
                continue

            all_model_missing = False
            if kind == 'paused':
                paused.add(uid)

        if not saw_any_attempt and reserve_skipped:
            return _reserve_error(*reserve_skipped)
        if (saw_any_attempt and all_model_missing
                and all(a['uid'] in tried for a in accounts if a['realm'] == target_realm)):
            return _oai_err_response(
                '11102: service info not found',
                404,
                err_type='invalid_request_error',
                code='model_not_found',
                account_label=last_account_label,
            )
        return _pool_error(gkey, accounts, target_realm, bare_model,
                           label=last_account_label, paused=paused)

    async def _attempt_single_account_chat(
        self,
        *,
        guard: spendguard.SpendGuard,
        gkey: str,
        acct: dict,
        label: str,
        bare_model: str,
        requested_model: str,
        outbound_body: dict,
        conv_id: str,
        turn_req_id: str,
        trace_id: str | None,
        want_stream: bool,
        attempt: _Attempt | None = None,
    ) -> dict:
        uid = acct['uid']
        attempt = attempt or _Attempt.start(gkey, acct)
        if await _account_paused(acct):
            return {'kind': 'paused'}
        _, failure = await self._prepare_dispatch(gkey, attempt, label, bare_model)
        if failure is not None:
            return {'kind': 'no_retry', 'response': failure}
        acct_realm, base, headers = tencent.build_chat_headers_for_account(
            acct,
            conversation_id=conv_id,
            request_id=turn_req_id,
            trace_id=trace_id,
        )
        paths = realmsvc.chat_paths(acct_realm)
        idx = 0

        def http_failure(resp, raw: bytes | None, path: str) -> dict | None:
            nonlocal idx
            status = resp.status_code
            text = (raw or b'').decode('utf-8', errors='replace')
            if raw is not None and idx + 1 < len(paths) and tencent._missing_chat_path(status, text, resp.headers):
                idx += 1
                return None
            code, message = tencent._parse_error_body(text, status)
            signal = 'auth_gateway_unavailable' if raw is None and status == 401 else ''
            return _failure_outcome(gkey, uid, bare_model, status, code, message, text, path, label,
                                    headers=resp.headers, auth_signal=signal, attempt=attempt)

        while idx < len(paths):
            # 续期和切换路径后必须按实际发送的模型、凭据重新核验。
            if not await guard.allows(acct, chat_model=bare_model, chat_base=base):
                if rejection := _preflight_rejection(guard, gkey, uid, label, attempt):
                    return {'kind': 'no_retry', 'response': rejection}
                return {'kind': spendguard.CODE}
            # 等待预检期间，另一个请求可能刚收到此模型的等待指令。
            if busy := _model_busy(gkey, acct['realm'], bare_model):
                return {'kind': 'no_retry', 'response': busy}
            if not _can_dispatch(self.upstream, gkey, attempt, bare_model):
                return {'kind': 'no_retry', 'response': _auth_error('account_changed', label)}
            path = paths[idx]
            url = f'{base}{path}'

            # 异常文本可能含代理凭据、内部域名。只向调用方返回通用原因；
            # 账号归属通过 wb_group_account 写管理端日志，绝不拼进消息。
            if not want_stream:
                try:
                    async with (await self._open_account_client(acct)) as client:
                        async with client.stream('POST', url, json=outbound_body, headers=headers,
                                                 **guard.request_options) as resp:
                            status_code = resp.status_code
                            try:
                                raw = await resp.aread()
                            except Exception:  # noqa: BLE001 - 保留拒绝状态，不把截断的正文当作凭证错误
                                if status_code < 300:
                                    raise
                                raw = None
                except Exception:  # noqa: BLE001
                    return _failure_outcome(gkey, uid, bare_model, 502, 'transport_error', '',
                                            '', path, label, attempt=attempt)

                if status_code >= 300:
                    failure = http_failure(resp, raw, path)
                    if failure is None:
                        continue
                    return failure

                if raw.lstrip().startswith(b'{'):
                    text = raw.decode('utf-8', errors='replace')
                    if error := _detect_first_chunk_error(text):
                        return _first_event_failure(gkey, uid, bare_model, *error, path, label,
                                                    headers=resp.headers, attempt=attempt)
                completion, stream_err = tencent.aggregate_chat_sse(raw, fallback_model=requested_model)
                if stream_err is not None:
                    s_code = stream_err.get('code')
                    s_raw = str(stream_err.get('raw') or stream_err.get('message') or '')
                    outcome = _first_event_failure(
                        gkey, uid, bare_model, s_code, str(stream_err.get('message') or ''),
                        s_raw, path, label, headers=resp.headers, attempt=attempt)
                    if not stream_err.get('partial'):
                        return outcome
                    # 已明确拒绝的请求绝不重放。保留结构化的请求拒绝、频控、认证或池状态，
                    # 其它中断仍按 502 处理，不能把生成的部分回答当成一次成功。
                    if outcome['kind'] == 'no_retry':
                        failure = outcome['response']
                        if (failure.status_code == 429 or outcome.get('reason') in ('pool_error', 'request_rejected')
                                or failure.json()['error']['code'] in upstreamerrors.GATEWAY_MESSAGES):
                            return outcome
                    return {
                        'kind': 'no_retry',
                        'response': _oai_err_response(
                            '上游已生成部分内容后返回错误，未重放请求。',
                            502, err_type='upstream_error',
                            code='upstream_stream_error', account_label=label,
                        ),
                    }

                _note_success(gkey, uid, attempt)
                return {
                    'kind': 'ok',
                    'response': _GroupResponse(
                        200,
                        json_data=completion,
                        headers={
                            'content-type': 'application/json',
                            GROUP_ACCOUNT_HEADER: label,
                        },
                    ),
                }

            # 流式路径：先建连并预读首块，以拦截 HTTP >= 400、空流或首帧渠道校验失败
            client = None
            try:
                client = await self._open_account_client(acct)
                req = client.build_request('POST', url, json=outbound_body, headers=headers)
                resp = await client.send(req, stream=True, **guard.request_options)
            except anyio.get_cancelled_exc_class():
                if client is not None:
                    await _close_group_stream(None, client)
                raise
            except Exception:  # noqa: BLE001
                if client is not None:
                    await _close_group_stream(None, client)
                return _failure_outcome(gkey, uid, bare_model, 502, 'transport_error', '',
                                        '', path, label, attempt=attempt)

            if resp.status_code >= 300:
                try:
                    raw = await resp.aread()
                except Exception:  # noqa: BLE001 - 保留拒绝状态，不把截断的正文当作凭证错误
                    raw = None
                finally:
                    await _close_group_stream(resp, client)
                failure = http_failure(resp, raw, path)
                if failure is None:
                    continue
                return failure

            byte_iter = resp.aiter_bytes()
            try:
                first_chunk = await _read_initial_data(byte_iter)
            except anyio.get_cancelled_exc_class():
                await _close_group_stream(resp, client)
                raise
            except _IncompleteFirstEvent:
                await _close_group_stream(resp, client)
                return {'kind': 'no_retry', 'response': _oai_err_response(
                    '上游首个数据事件未完整接收，未重放请求。', 502, err_type='upstream_error',
                    code='upstream_stream_error', account_label=label)}
            except StopAsyncIteration:
                await _close_group_stream(resp, client)
                return _failure_outcome(gkey, uid, bare_model, 502, 'empty_stream', '',
                                        '', path, label, attempt=attempt)
            except Exception:  # noqa: BLE001
                await _close_group_stream(resp, client)
                return _failure_outcome(gkey, uid, bare_model, 502, 'stream_error', '',
                                        '', path, label, attempt=attempt)

            # 检查首块是否已经是无 choices 的立即业务错误帧（如 6004 / 11102 / 11-128）
            first_text = first_chunk.decode('utf-8', errors='replace')
            early_err = _detect_first_chunk_error(first_text)
            if early_err is not None:
                await _close_group_stream(resp, client)
                e_code, e_msg, event = early_err
                return _first_event_failure(
                    gkey, uid, bare_model, e_code, e_msg, event, path, label,
                    headers=resp.headers, attempt=attempt)

            closed = False

            async def _close_resources() -> None:
                nonlocal closed
                if closed:
                    return
                closed = True
                # 这里先于网关的 finally 运行。客户端断开后，已取消的作用域会
                # 在每个 await 处再次取消。必须在本层保护关闭操作，并且无论哪一步
                # 失败都要归还名额，否则同一账号断开两次后就会永久命中并发上限。
                try:
                    await _close_group_stream(resp, client)
                finally:
                    _finish_attempt(gkey, uid, guard)

            async def _stream_bytes() -> AsyncIterator[bytes]:
                # 只透传上游 chunk：网关的 SSE 不变量禁止自造 `[DONE]` 帧
                # （自造帧会引入重编码/兼容风险，客户端应按 EOF 收尾）。
                observer = _StreamErrorObserver()

                def observe(chunk: bytes, *, eof: bool = False) -> None:
                    if out_resp.wb_stream_error or observer.events.done:
                        return
                    event = observer.feed(chunk)
                    if event is None:
                        # Messages / Responses 在 [DONE] 所在块就停止读取，须在交付前
                        # 登记一次。没有结束帧时只有自然 EOF 才算成功，取消不算。
                        if observer.events.done or eof:
                            _note_success(gkey, uid, attempt)
                        return
                    code, msg, raw = event
                    result = _first_event_failure(gkey, uid, bare_model, code, msg, raw, path, label,
                                                  headers=resp.headers, attempt=attempt)
                    if result['kind'] == 'no_retry':
                        error = result['response'].json()['error']
                        out_resp.wb_stream_error = (error['message'] if error['code'] == 'rate_limit_exceeded'
                                                    else error['code'])
                    else:
                        out_resp.wb_stream_error = result.get('message') or 'upstream_stream_error'

                try:
                    observe(first_chunk)
                    yield first_chunk
                    if out_resp.wb_stream_error in upstreamerrors.REQUEST_MESSAGES:
                        return
                    async for chunk in byte_iter:
                        observe(chunk)
                        yield chunk
                        if out_resp.wb_stream_error in upstreamerrors.REQUEST_MESSAGES:
                            return
                    observe(b'\n', eof=True)
                finally:
                    await _close_resources()

            # 已开流的拒绝无法补写 HTTP 头。仅将校验过的等待交给协议翻译层。
            wait = upstreamerrors.retry_seconds(resp.headers)
            out_resp = _GroupResponse(
                200,
                headers={
                    'content-type': resp.headers.get('content-type', 'text/event-stream'),
                    GROUP_ACCOUNT_HEADER: label,
                    **({'retry-after': str(wait)} if wait else {}),
                },
                byte_stream=_stream_bytes(),
                closer=_close_resources,
            )
            res_dict = {'kind': 'ok', 'response': out_resp}
            # 标记该返回由流生成器自行释放 in_flight
            return _InFlightHandOff(res_dict)

        return {'kind': 'rotate', 'message': '所有候选对话路径均不可用'}

    async def _handle_models(self, realm: str = '') -> _GroupResponse:
        """仅使用本分组目录内的可用账号拉取模型清单（绝不穿透到默认上游池）。"""
        if realm not in ('', 'cn', 'global'):
            return _oai_err_response('模型目录版本无效', 400, code='invalid_realm')
        group_dir = self._auth_dir()
        gkey = _group_key(self.upstream)
        accounts = _load_group_accounts(group_dir)
        if not accounts or (realm and not any(a['realm'] == realm for a in accounts)):
            return _unavailable('empty')
        now = int(time.time())
        entries: list[dict] = []
        seen: set[str] = set()
        failures: list[_GroupResponse] = []

        for target_realm in ((realm,) if realm else ('cn', 'global')):
            if not any(a['realm'] == target_realm for a in accounts):
                continue
            candidates, failure = _pinned_candidates(self.upstream, gkey, accounts, target_realm, '')
            if failure is not None:
                failures.append(failure)
                continue
            realm_accts = [
                a for a in candidates
                if a['realm'] == target_realm
                and not a.get('credit_reserve_conflict')
                and (a['refresh_token'] or (a['access_token'] and not 0 < a['expires_at'] <= now))
            ]
            if not realm_accts:
                failures.append(_pool_error(gkey, candidates, target_realm, ''))
                continue
            for acct in realm_accts[:3]:
                attempt = _Attempt.start(gkey, acct)
                if await _account_paused(acct):
                    failures.append(_unavailable('paused'))
                    continue
                if not _begin_attempt(gkey, acct['uid'], realm=target_realm):
                    failures.append(_pool_error(gkey, candidates, target_realm, ''))
                    continue
                uid = acct['uid']
                label = format_account_label(acct.get('nickname', ''), uid)
                refused: set[str] = set()

                def on_failure(status: int, signal: str, wait: int | None) -> None:
                    if status == 400 and signal in upstreamerrors.REQUEST_MESSAGES:
                        refused.add(signal)
                        failures.append(_request_error(signal, label))
                        return
                    if signal in ('request_rejected', 'upstream_queue'):
                        refused.add(signal)
                        queue = signal == 'upstream_queue'
                        failures.append(_oai_err_response(
                            '上游模型目录排队中' if queue else '上游拒绝了模型目录请求',
                            429 if queue else 403, code=signal, account_label=label,
                            retry_at=time.time() + wait if wait else None))
                        return
                    # 不等另一路慢请求结束，立即阻止后续请求。两路的等待取最晚截止。
                    verdict = _classify_failure(
                        gkey, uid, '', status, status, '', auth_signal=signal, attempt=attempt,
                        headers={'retry-after': str(wait)} if wait else None)
                    refused.add(verdict)
                    if verdict in upstreamerrors.AUTH_MESSAGES or verdict == 'account_changed':
                        failures.append(_auth_error(verdict, label, gkey=gkey, uid=uid))

                try:
                    _, failure = await self._prepare_dispatch(gkey, attempt, label)
                    if failure is not None:
                        failures.append(failure)
                        break
                    if not _can_dispatch(self.upstream, gkey, attempt):
                        failures.append(_unavailable('unavailable'))
                        continue
                    ok, models = await tencent.fetch_models(acct, on_failure=on_failure)
                except Exception:  # noqa: BLE001
                    ok, models = False, []
                finally:
                    _finish_attempt(gkey, uid)
                if 'account_changed' in refused:
                    break
                if refused:
                    with _lock:
                        until = _runtime_for(gkey, uid).cool_until
                    if 'rate_limit' in refused:
                        failures.append(_oai_err_response(
                            '上游模型目录请求过于频繁', 429, err_type='rate_limit_error',
                            code='rate_limit_exceeded', retry_at=until, account_label=label))
                    elif 'rotate' in refused:
                        failures.append(_unavailable('cooling', label, until))
                    elif 'credit_exhausted' in refused:
                        failures.append(_unavailable('credit_exhausted', label, until))
                if not ok or not isinstance(models, list) or not models:
                    if refused:
                        break
                    continue
                for m in models:
                    item = _listed_model(m, target_realm, now) if isinstance(m, dict) else None
                    if not item or item['id'] in seen:
                        continue
                    seen.add(item['id'])
                    entries.append(item)
                break

        if not entries:
            if failures:
                # 不能让并发回包顺序或第二个版本的普通失败吞掉明确拒绝和等待。
                def priority(response: _GroupResponse) -> tuple[int, int]:
                    error = response.json()['error']
                    rank = {'account_changed': 10, 'account_restricted': 9, 'token_revoked': 8,
                            'session_dead': 7, 'token_expired': 6, 'auth_rejected': 5,
                            'rate_limit_exceeded': 4}.get(error.get('code'), 0)
                    wait = int(response.headers.get('retry-after', 0))
                    if response.status_code == 400 and error['code'] in upstreamerrors.REQUEST_MESSAGES:
                        return 2, 0
                    return rank or (3 if wait else 1), wait
                return max(failures, key=priority)
            return _oai_err_response(
                '绑定分组暂时取不到模型清单（组内账号均不可用）',
                503, code='model_catalog_unavailable')
        return _GroupResponse(200, json_data={'object': 'list', 'data': entries})

    async def _handle_tool_search(self, body: dict, *, path_realm: str = '') -> _GroupResponse:
        """组内执行一次搜索。准入前可跳过不可用账号，发出后不换账号重放。"""
        realm = body.get('realm', '')
        if realm not in ('', 'cn', 'global') or (path_realm and path_realm != realm):
            return _oai_err_response('搜索版本与路径不一致', 400,
                                     err_type='invalid_request_error', code='invalid_realm')
        realms = (realm,) if realm else ('cn', 'global')
        group_dir = self._auth_dir()
        gkey = _group_key(self.upstream)
        accounts = _load_group_accounts(group_dir)
        if not accounts:
            return _unavailable('empty')
        if self.upstream.get('local_single_account') is True:
            realm = realm or ('cn' if any(a['realm'] == 'cn' for a in accounts) else 'global')
            realms = (realm,)
            accounts, failure = _pinned_candidates(self.upstream, gkey, accounts, realm, '')
            if failure is not None:
                return failure

        q = str(body.get('query') or '').strip()
        for dom in body.get('blocked_domains') or []:
            d = str(dom or '').strip()
            if d:
                q += f' -site:{d}'
        max_results = int(body.get('max_results') or 5)
        max_results = max(1, min(20, max_results))
        up_payload: dict = {
            'query': q,
            'type': 'text2text',
            'max_results': max_results,
        }
        if body.get('allowed_domains'):
            up_payload['allowed_domains'] = body['allowed_domains']
        if body.get('freshness'):
            up_payload['freshness'] = body['freshness']

        tried: set[str] = set()
        reserve_skipped: list[str] = []
        paused: set[str] = set()
        last_label = ''

        for _ in range(min(max(3, len(accounts)), _MAX_RETRY_ATTEMPTS)):
            # 限定版本没有可用账号时直接失败，不能换到另一版本。
            acct = None
            for r_candidate in realms:
                acct = _select_next_account(
                    gkey, accounts, target_realm=r_candidate, bare_model='', tried=tried,
                    expiring_first=self._expiring_first,
                )
                if acct is not None:
                    break
            if acct is None:
                break

            uid = acct['uid']
            tried.add(uid)
            if acct.get('credit_reserve_conflict'):
                reserve_skipped.append('identity')
                continue
            attempt = _Attempt.start(gkey, acct)
            if await _account_paused(acct):
                paused.add(uid)
                continue

            if not _begin_attempt(gkey, uid, realm=acct['realm']):
                continue
            guard = spendguard.SpendGuard()
            try:
                label = format_account_label(acct.get('nickname', ''), uid)
                _, failure = await self._prepare_dispatch(gkey, attempt, label)
                if failure is not None:
                    return failure
                # 搜索自身可能扣费，不能借用关联聊天模型的免费倍率。
                if not await guard.allows(acct):
                    if rejection := _preflight_rejection(guard, gkey, uid, label, attempt):
                        return rejection
                    reserve_skipped.append(guard.reserve_reason)
                    continue
                last_label = label
                if not _can_dispatch(self.upstream, gkey, attempt):
                    return _auth_error('account_changed', label)
                acct_realm, _, headers = tencent.build_chat_headers_for_account(acct)
                headers['Accept'] = 'application/json'
                search_base = AGENTTOOL_BASE_GLOBAL if acct_realm == 'global' else AGENTTOOL_BASE_CN
                async with (await self._open_account_client(acct)) as client:
                    resp = await client.post(
                        f'{search_base}{AGENTTOOL_SEARCH_PATH}',
                        json=up_payload,
                        headers=headers,
                        **guard.request_options,
                    )
                    raw = await resp.aread()
                    status_code = resp.status_code
            except Exception:  # noqa: BLE001
                verdict = _classify_failure(gkey, uid, '', 502, 'transport_error', '', attempt=attempt)
                if verdict == 'account_changed':
                    return _auth_error(verdict, last_label)
                return _oai_err_response('上游搜索连接失败', 502, code='upstream_unavailable',
                                         account_label=last_label)
            finally:
                _finish_attempt(gkey, uid, guard)

            text = raw.decode('utf-8', errors='replace')
            if 200 <= status_code < 300:
                try:
                    data = json.loads(text)
                except (ValueError, RecursionError):
                    return _oai_err_response('上游搜索响应无效', 502, code='invalid_response',
                                             account_label=label)
                # 只解释错误信封。成功搜索结果中的数字和文本不能触发账号暂停。
                code = str(data.get('code', '')).strip() if isinstance(data, dict) else ''
                if isinstance(data, dict) and data.get('error'):
                    code = str(tencent._parse_error_body(text, status_code)[0]).strip()
                if code == '15001':
                    deadline = time.time() + (upstreamerrors.retry_seconds(resp.headers, text) or 600)
                    with _state_change(gkey, uid, attempt) as rt:
                        if rt is None:
                            return _auth_error('account_changed', label)
                        rt.wait_until(deadline, '15001 web search quota')
                    return _oai_err_response('搜索配额已耗尽', 429, err_type='rate_limit_error',
                                             code='quota_web_search', account_label=label, retry_at=rt.cool_until)
                if code in _WAIT_STATUS:
                    status_code = _WAIT_STATUS[code]
                elif signal := upstreamerrors.auth_signal(status_code, text, resp.headers, access_only=True):
                    verdict = _classify_failure(gkey, uid, '', status_code, signal, text,
                                                headers=resp.headers, auth_signal=signal, attempt=attempt)
                    return _auth_error(verdict, label, gkey=gkey, uid=uid)
                elif rejection := upstreamerrors.request_error(status_code, data):
                    return _request_error(rejection['code'], label)
                elif code in _REQUEST_REJECTIONS or code in ('14017', '11140'):
                    status_code = 403
                elif code not in ('0', '200', '') or (isinstance(data, dict) and data.get('error')):
                    return _oai_err_response('上游拒绝搜索请求', 502, code='upstream_error', account_label=label)
                else:
                    if code == '0':
                        _note_success(gkey, uid, attempt)
                    return _GroupResponse(200, json_data=data, account_label=label)
            else:
                code, _ = tencent._parse_error_body(text, status_code)

            verdict = _classify_failure(gkey, uid, '', status_code, code, text, headers=resp.headers,
                                        attempt=attempt)
            if verdict in upstreamerrors.AUTH_MESSAGES or verdict == 'account_changed':
                return _auth_error(verdict, label, gkey=gkey, uid=uid)
            if verdict in ('request_rejected', 'queue'):
                if verdict == 'request_rejected' and (reason := tencent._request_reason(code, text, resp.status_code)):
                    return _request_error(reason, label)
                wait = upstreamerrors.retry_seconds(resp.headers, text)
                if verdict == 'queue':
                    return _oai_err_response('上游搜索排队中', 429, err_type='rate_limit_error',
                                             code='upstream_queue', account_label=label,
                                             retry_at=time.time() + wait if wait else None)
                return _oai_err_response('上游拒绝搜索请求', 403, code='request_rejected', account_label=label)
            if (verdict in ('rate_limit', 'credit_exhausted') or status_code in (402, 403, 503)
                    or (verdict == 'rotate' and (upstreamerrors.retry_seconds(resp.headers, text)
                                                 or tencent._retry_disabled(text)))):
                with _lock:
                    until = _runtime_for(gkey, uid).cool_until
                if status_code == 402 or verdict == 'credit_exhausted':
                    return _unavailable('credit_exhausted', label, until)
                if verdict != 'rate_limit':
                    return _unavailable('cooling', label, until)
                return _oai_err_response('上游网页搜索请求过于频繁', 429,
                                         err_type='rate_limit_error', code='rate_limit',
                                         retry_at=until, account_label=label)
            if verdict == 'client_error':
                return _oai_err_response('上游拒绝搜索参数', 400, err_type='invalid_request_error',
                                         code='invalid_search_request', account_label=label)
            return _oai_err_response('上游拒绝搜索请求', 502, code='upstream_error', account_label=label)

        if reserve_skipped and len(reserve_skipped) == len(tried):
            return _reserve_error(*reserve_skipped)
        return _pool_error(gkey, accounts, realm, '', label=last_label, paused=paused)


class _InFlightHandOff(dict):
    """带 `_holds_inflight=True` 标记的返回字典，表明流式生成器负责最终释放 in_flight。"""
    _holds_inflight = True


async def _close_group_stream(resp: httpx.Response | None, client: httpx.AsyncClient) -> None:
    """预读、请求中断、正常结束均须释放上游连接，清理故障不能覆盖原始请求结果。"""
    try:
        with anyio.CancelScope(shield=True):
            try:
                if resp is not None:
                    await resp.aclose()
            finally:
                await client.aclose()
    except Exception as exc:  # noqa: BLE001 - 只记异常类型，避免输出代理凭据
        logger.warning('分组流式连接关闭失败（%s）', type(exc).__name__)


class _IncompleteFirstEvent(Exception):
    """首个 SSE 对象已开始但中途断流，不能重发可能已产生用量的请求。"""


_LINE_END = re.compile(rb'[\r\n]')


async def _read_initial_data(chunks: AsyncIterator[bytes]) -> bytes:
    """仅在首个 data 对象尚未闭合时跨行补读，不能把半个错误当作成功开流。

    完整单行和保活帧立即转交网关。最多预读到对象结束或 64 KiB，已读字节完整
    保留，即使最后一块还包含下一个事件也绝不截断。
    """
    first = await anext(chunks)
    limit = 64 * 1024
    if len(first) >= limit:
        return first
    prefix = first.lstrip()
    if not prefix or not (prefix.startswith((b'data:', b'{')) or b'data:'.startswith(prefix)):
        return first
    buf = bytearray(first)
    events = streamdecode.SSEEvents(limit)
    plain_json = prefix.startswith(b'{')
    offset = 0

    def complete(line: bytearray) -> bool:
        # HTTP 200 也可能直接返回跨行 JSON 错误。复用事件解析器的有界拼接，
        # 避免只读到第一行的左花括号就按成功开流。
        text = line.decode('utf-8', errors='replace')
        if plain_json:
            if not text.strip():
                return False
            text = 'data: ' + text
        elif line.lstrip().startswith(b':'):
            return True
        pending = bool(events.parts)
        parsed = events.line(text)
        if pending and not parsed and not events.parts:
            # 遇到空行、[DONE] 或无效结尾时不能把未闭合的多行对象算成成功。
            raise _IncompleteFirstEvent
        return not events.parts

    def ready(start: int) -> bool:
        nonlocal offset
        # 只扫描本次新增的字节。跨块的 CRLF 只算一个换行。
        for match in _LINE_END.finditer(buf, start):
            end = match.start()
            line = buf[offset:end]
            offset = end + 1
            if end and buf[end - 1:end + 1] == b'\r\n':
                continue
            if complete(line):
                return True
        return False

    if ready(0):
        return first
    # 零星发送的残缺事件会不断重置 HTTP 的 read timeout，仍需总时长上限。
    try:
        with anyio.fail_after(_MAX_REQUEST_SECONDS):
            async for chunk in chunks:
                start = len(buf)
                buf.extend(chunk)
                if len(buf) >= limit or ready(start):
                    return bytes(buf)
    except (httpx.HTTPError, OSError) as exc:
        if events.parts:
            raise _IncompleteFirstEvent from exc
        raise
    if offset < len(buf):
        complete(buf[offset:])
    if events.parts:
        raise _IncompleteFirstEvent
    return bytes(buf)


class _StreamErrorObserver:
    """旁路观察完整 SSE 行。心跳不延迟，遇到超长行时放弃本行，避免无界缓存。"""
    def __init__(self) -> None:
        self.pending = bytearray()
        self.skip = False
        self.events = streamdecode.SSEEvents(65536)

    def feed(self, chunk: bytes) -> tuple[object, str, str] | None:
        offset = 0
        while offset < len(chunk):
            end = chunk.find(b'\n', offset)
            stop = len(chunk) if end < 0 else end
            if len(self.pending) + stop - offset > self.events.limit:
                self.skip = True
            if not self.skip:
                self.pending.extend(chunk[offset:stop])
            if end < 0:
                break
            offset = end + 1
            if self.skip:
                self.events.clear()
            elif self.events.overflow:
                # 旁路观察的上限低于透传上限。仅跳过超长的多行事件，
                # 从下一个事件恢复，避免漏掉之后的错误或 [DONE]。
                if not self.pending.strip():
                    self.events.overflow = False
            elif parsed := self.events.line(self.pending.decode('utf-8', errors='replace')):
                if error := _event_error(*parsed):
                    self.pending.clear()
                    return error
            self.pending.clear()
            self.skip = False
        return None


def _event_error(obj: dict, payload: str) -> tuple[object, str, str] | None:
    if not upstreamerrors.chat_failure(obj):
        return None
    code = upstreamerrors.chat_code(obj)
    err = obj.get('error')
    if isinstance(err, dict):
        return *tencent._error_fields(err, code), payload
    return code, str(err or obj.get('msg') or obj.get('message') or ''), payload


def _detect_first_chunk_error(text: str) -> tuple[object, str, str] | None:
    """返回首个错误事件的代码、文案和原文，排除同一块中的心跳和后续事件。"""
    # 某些业务拒绝是 HTTP 200 JSON，不带 SSE 前缀。
    lines = ['data: ' + text] if text.lstrip().startswith('{') else text.split('\n')
    events = streamdecode.SSEEvents()
    for line in lines:
        if parsed := events.line(line):
            return _event_error(*parsed)
    return None


def upstream_client(upstream: dict | None, timeout: float, *, connect: float = 5):
    """按分组路由形态返回对应的异步客户端：
    · 同址独立账号目录分组 → `GroupPoolClient`（严格组内选号直连）；
    · 默认分组或异址独立上游实例 → `config.http_client`（既有远端转发路径，零改动）。
    """
    if upstreamsvc.uses_local_group_pool(upstream):
        assert upstream is not None
        return GroupPoolClient(upstream, timeout=timeout, connect=connect)
    return config.http_client(timeout, connect=connect)


def _pin_status(gkey: str, realm: str, pins: dict, accounts: list[dict], pauses: dict, now: float) -> dict:
    """有绑定时只看当前账号。未绑定时仅检查本版本能否接单，不选号、不建立粘性。"""
    owner = pins.get(realm)
    if _draining(gkey, realm, owner):
        return {'state': 'busy', 'reason': 'busy'}
    if owner is None and realm in pins:
        return {'state': 'unavailable', 'reason': 'unavailable'}

    result = {'uid': owner['uid'][:8]} if owner else {}
    reasons: set[str] = set()
    earliest = None
    if owner:
        candidates = [owner]
    else:
        candidates, conflict = _initial_pin_files([a for a in accounts if a['realm'] == realm], now)
        if conflict:
            reasons.add('unavailable')
    for acct in candidates:
        uid = acct['uid']
        rt = _runtime_for(gkey, uid)
        reason, until = _blocked_reason(rt, acct, '', now)
        if acct.get('credit_reserve_conflict'):
            reason, until = 'unavailable', None
        elif uid in pauses and not rt.disabled:
            pause = pauses[uid]
            reason = 'paused'
            # 等待人工复核时，计时结束不代表恢复接单。
            until = None if pause.get('needs_review') else max(pause['until'], until or 0)
        elif reason == 'unavailable' and rt.healthy_for_model(now, ''):
            return {**result, 'state': 'ready' if owner else 'idle'}
        reasons.add(reason)
        if until and until > now and (earliest is None or until < earliest):
            earliest = until

    if not reasons:
        return {'state': 'unavailable', 'reason': 'empty'}
    if len(reasons) == 1:
        reason = next(iter(reasons))
    elif reasons <= {'cooling', 'credit_exhausted'}:
        reason = 'cooling'
    else:
        return {'state': 'unavailable', 'reason': 'unavailable'}
    state = reason if reason in ('busy', 'cooling', 'reauth', 'paused') else 'unavailable'
    if reason == 'credit_exhausted':
        state = 'cooling'
    if earliest is not None:
        result['until'] = _dt.datetime.fromtimestamp(earliest, _dt.timezone.utc).isoformat()
    return {**result, 'state': state, 'reason': reason}


def group_pool_status(upstream: dict) -> dict:
    """汇总同址分组的本端账号池运行时状态（与上游 `/status` 结构完全对齐）。

    用于余额接口（`routers/balance.py`）统计该分组自身的可用积分，避免把默认池的
    组外账号积分误算进分组密钥的余额里。
    """
    auth_dir_raw = str(upstream.get('auth_dir') or '').strip()
    if not auth_dir_raw:
        zero = {'total': 0, 'healthy': 0, 'cooling': 0, 'disabled': 0}
        return {'connected': False, 'accounts': [], 'total': 0, 'healthy': 0,
                'cooling': 0, 'disabled': 0,
                'realm_totals': {'cn': dict(zero), 'global': dict(zero)}}
    from . import accountrisk

    ambiguous: set[str] = set()
    accounts = _load_group_accounts(Path(auth_dir_raw), ambiguous=ambiguous)
    inactive = _inactive_accounts(Path(auth_dir_raw))
    pauses = accountrisk.local_pauses(auth_dir_raw)
    gkey = _group_key(upstream)
    now = time.time()

    snap_by_uid: dict[str, float] = {}
    try:
        snapshot = creditsvc.snapshot_entries(accounts=accounts, auth_dir=auth_dir_raw)
        for row in snapshot.get('accounts') or []:
            if isinstance(row, dict) and row.get('uid') and isinstance(row.get('credits'), (int, float)):
                snap_by_uid[str(row['uid'])] = float(row['credits'])
    except Exception:  # noqa: BLE001
        pass

    pool_accounts: list[dict] = []
    healthy = 0
    cooling = 0
    disabled = 0
    # 与上游 `/status` 的 realm_totals 同形：仪表盘按当前版本取数，缺了它
    # 会把两个版本合计当成单版本显示。
    realm_totals = {
        'cn': {'total': 0, 'healthy': 0, 'cooling': 0, 'disabled': 0},
        'global': {'total': 0, 'healthy': 0, 'cooling': 0, 'disabled': 0},
    }

    single: dict = {'enabled': upstream.get('local_single_account') is True}
    inactive_auth = {}
    with _lock:
        if single['enabled']:
            try:
                pins = _restore_pins(upstream, accounts + inactive, ambiguous=ambiguous)
            except grouppin.READ_ERRORS:
                pins = {'cn': None, 'global': None}
            for realm in ('cn', 'global'):
                single[realm] = _pin_status(gkey, realm, pins, accounts, pauses, now)
            # 余额按 UID 归属。已绑定的只认原文件，其他身份沿用首次接单的判据。
            owners = {a['uid']: a for a in pins.values() if a}
            accounts = [a for a in accounts if a['uid'] not in ambiguous and owners.get(a['uid'], a) is a]
            accounts, conflicts = _initial_pin_files(accounts, now)
            ambiguous.update(conflicts)
        for acct in inactive:
            rt = _runtime_by_group.get(gkey, {}).get(acct['uid'])
            if (rt and rt.auth_failure in upstreamerrors.AUTH_REASONS
                    and (rt.disabled or rt.auth_until > now)):
                inactive_auth[acct['uid']] = rt.auth_failure
        for acct in accounts:
            if acct.get('credit_reserve_conflict'):
                continue
            try:
                reserve = validate_credit_reserve(acct.get('credit_reserve', 0))
            except ValueError:
                continue
            uid = acct['uid']
            rt = _runtime_for(gkey, uid)
            risk = pauses.get(uid)
            cool_until = max(rt.auth_until, rt.cool_until, risk['until'] if risk else 0)
            expired = (0 < acct['expires_at'] <= now and not acct['refresh_token']) or rt.renewal_blocked(acct)
            is_cooling = cool_until > now or risk is not None or expired
            cool_rem = max(0, math.ceil(cool_until - now))
            rate_models = [
                {'model': m, 'reason': reason, 'remaining_sec': max(0, math.ceil(until - now)),
                 'until': _dt.datetime.fromtimestamp(until, _dt.timezone.utc).isoformat()}
                for m, (until, reason) in rt.model_blocks.items()
                if until > now
            ]
            # 模型台账独立于整号冷却，前端按 until 判定；其它模型仍可被选中。
            is_dis = rt.disabled
            bucket = realm_totals.get(acct['realm']) or realm_totals['cn']
            bucket['total'] += 1
            if is_dis:
                disabled += 1
                bucket['disabled'] += 1
            elif is_cooling or rt.manual_disabled:
                cooling += 1
                bucket['cooling'] += 1
            else:
                healthy += 1
                bucket['healthy'] += 1
            row = {
                'uid': uid,
                'nickname': acct['nickname'],
                'realm': acct['realm'],
                'credits': snap_by_uid.get(uid),
                'credit_reserve': reserve,
                'refresh_risk': risk,
                'refresh_succeeded_at': acct.get('refresh_succeeded_at', 0),
                'cooling': is_cooling,
                'cool_reason': (upstreamerrors.AUTH_REASONS[rt.auth_failure] if rt.auth_until > now
                                else upstreamerrors.AUTH_REASONS['token_expired'] if expired
                                else rt.cool_reason if rt.cool_until > now else ''),
                'cool_remaining_sec': cool_rem or None,
                'rate_limited_models': rate_models,
                'disabled': is_dis,
                'disabled_reason': rt.disabled_reason,
                'manual_disabled': rt.manual_disabled,
                'manual_reason': rt.manual_reason,
                'in_flight': rt.in_flight,
                'success_count': rt.success_count,
                'err_total': rt.err_total,
                'consecutive_fails': rt.consecutive_fails,
                'last_success': rt.last_success,
                'last_err': rt.last_err,
            }
            pool_accounts.append(wb2api.LocalPoolAccount(row, acct) if single['enabled'] else row)

    return {
        'connected': True,
        'accounts': pool_accounts,
        'total': len(pool_accounts),
        'healthy': healthy,
        'cooling': cooling,
        'disabled': disabled,
        'realm_totals': realm_totals,
        'single_account': single,
        'inactive_auth': inactive_auth,
        'ambiguous_uids': sorted(ambiguous),
    }

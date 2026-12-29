"""同址独立分组的固定接单记录。只保存绑定摘要、等待时刻和受控的原因码。"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass

from .. import db
from . import upstreamerrors

_SCOPE = 'id=? AND base_url=? AND auth_dir=? AND local_single_account=1'
_HEX = re.compile('[a-f0-9]{64}')
_MODEL = re.compile(r'[\w.:/+-]{1,160}')
_REASONS = {
    '429 rate limit', '14018 credit exhausted', '15001 web search quota',
    'refresh_failed', *upstreamerrors.AUTH_REASONS.values(),
}
_MAX_BLOCKS = 128
MODEL_MISSING = '11102 model not available'
MODEL_RATE = '6004 model rate limit'
READ_ERRORS = (sqlite3.Error, ValueError, TypeError, OSError, OverflowError, RecursionError)


def digest(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=True).encode()).hexdigest()


def identity(acct: dict) -> str:
    return digest(acct['uid'], acct.get('_stored_realm', acct['realm']), acct.get('enterprise_id', ''))


def access_generation(acct: dict) -> str:
    """只匹配原账号的这次访问凭证。仅更新刷新时间或刷新令牌不能恢复访问权限。"""
    return digest(identity(acct), acct['access_token'], str(acct.get('expires_at') or 0))


def new_owner(acct: dict) -> dict:
    # 每次重新开启均生成新代次，旧请求不能写回新的绑定。
    return dict(owner=identity(acct), file=digest(acct['file']), epoch=uuid.uuid4().hex)


def _valid_time(ts: object) -> bool:
    return type(ts) in (int, float) and math.isfinite(ts) and 0 <= ts < 253402214400


def _valid_reason(reason: str) -> bool:
    return reason in _REASONS or bool(re.fullmatch(r'upstream [0-9]{1,3}', reason))


def _validate(entry: dict) -> None:
    if (not isinstance(entry, dict) or not _HEX.fullmatch(entry.get('owner', ''))
            or not _HEX.fullmatch(entry.get('file', ''))
            or not re.fullmatch('[a-f0-9]{32}', entry.get('epoch', ''))):
        raise ValueError('固定接单记录损坏')
    if 'auth' in entry and entry['auth'] not in upstreamerrors.AUTH_REASONS:
        raise ValueError('固定接单认证原因异常')
    if 'expired_access' in entry and 'renewal_refused' in entry:
        raise ValueError('固定接单续期记录冲突')
    for key in ('expired_access', 'renewal_refused'):
        allowed = ('token_expired', 'session_dead') if key == 'renewal_refused' else ('token_expired',)
        if key in entry and (not isinstance(entry[key], str) or not _HEX.fullmatch(entry[key])
                             or entry.get('auth', 'token_expired') not in allowed):
            raise ValueError('固定接单过期凭证记录异常')
    if 'auth_until' in entry and ('auth' not in entry or not _valid_time(entry['auth_until'])):
        raise ValueError('固定接单认证等待记录异常')
    if (('until' in entry or 'reason' in entry)
            and not (_valid_time(entry.get('until')) and _valid_reason(entry.get('reason', '')))):
        raise ValueError('固定接单等待记录异常')
    blocks = entry.get('models', {})
    if not isinstance(blocks, dict) or len(blocks) > _MAX_BLOCKS:
        raise ValueError('固定接单模型数量异常')
    for model, pair in blocks.items():
        if (not _MODEL.fullmatch(model) or not isinstance(pair, list) or len(pair) != 2
                or not _valid_time(pair[0]) or pair[1] not in (MODEL_RATE, MODEL_MISSING)):
            raise ValueError('固定接单模型记录异常')


def scope(group: dict) -> tuple:
    return group.get('id'), group.get('base_url', ''), group.get('auth_dir', '')


@dataclass(frozen=True)
class Snapshot:
    key: tuple
    raw: str
    records: dict
    held: dict

    def replace(self, realm: str, entry: dict, *, retired: bool = False,
                receipt: bool = False) -> None:
        _validate(entry)
        now = time.time()

        def protected(item: dict) -> bool:
            return (item.get('auth') in ('account_restricted', 'token_revoked')
                    or item.get('auth_until', 0) > now
                    or item.get('until', 0) > now
                    or any(pair[0] > now for pair in item.get('models', {}).values()))

        records = self.records.copy()
        held = {key: item for key, item in self.held.items() if protected(item)}
        held.pop(entry['owner'], None)
        if retired:
            if protected(entry):
                held[entry['owner']] = entry
        else:
            old = records.get(realm)
            if old and old['owner'] != entry['owner'] and protected(old):
                held[old['owner']] = old
            records[realm] = entry
        if held:
            records['held'] = held
        raw = json.dumps(records, separators=(',', ':'))
        if len(raw) > 512 * 1024:
            raise ValueError('固定接单记录超出上限')
        # 暂停整个分组只影响准入。已发出的请求仍应把真实等待写回原账号。
        condition = _SCOPE if receipt else _SCOPE + ' AND enabled=1'
        # 配置、另一版本记录或代次若发生变更，不能拿旧快照覆盖。
        db.execute('UPDATE upstreams SET local_pin_state=? WHERE ' + condition +
                   ' AND local_pin_state=?', (raw, *self.key, self.raw))
        row = db.query_one('SELECT 1 FROM upstreams WHERE ' + condition +
                           ' AND local_pin_state=?', (*self.key, raw))
        if not row:
            raise ValueError('固定接单记录已变更')


def read(key: tuple, *, receipt: bool = False) -> Snapshot:
    condition = _SCOPE if receipt else _SCOPE + ' AND enabled=1'
    row = db.query_one('SELECT local_pin_state FROM upstreams WHERE ' + condition, key)
    if not row or not isinstance(row[0], str) or len(row[0]) > 512 * 1024:
        raise ValueError('固定接单分组已变更或记录异常')
    records = json.loads(row[0])
    if not isinstance(records, dict) or not set(records) <= {'cn', 'global', 'held'}:
        raise ValueError('固定接单版本异常')
    held = records.pop('held', {})
    if not isinstance(held, dict):
        raise ValueError('固定接单暂停记录异常')
    for key_hash, entry in held.items():
        _validate(entry)
        if entry['owner'] != key_hash:
            raise ValueError('固定接单暂停归属异常')
    for entry in records.values():
        _validate(entry)
    return Snapshot(key, row[0], records, held)


@dataclass
class Binding:
    key: tuple
    realm: str
    record: dict

    def save(self, rt, now: float, *, relogin: bool = False) -> None:
        entry = {k: self.record[k] for k in ('owner', 'file', 'epoch')}
        if relogin:
            # 重登可能仍返回原令牌。其余进程也须能识别此前已发出的请求。
            entry['epoch'] = uuid.uuid4().hex
        if rt.auth_failure in upstreamerrors.AUTH_REASONS and (rt.disabled or rt.auth_until > now):
            entry['auth'] = rt.auth_failure
            if not rt.disabled:
                entry['auth_until'] = rt.auth_until
        if rt.renewal_refused and not rt.disabled and rt.auth_failure in ('', 'token_expired', 'session_dead'):
            entry['renewal_refused'] = rt.renewal_refused
        elif rt.expired_credential and not rt.disabled and rt.auth_failure in ('', 'token_expired'):
            entry['expired_access'] = rt.expired_credential
        if rt.cool_until > now and _valid_reason(rt.cool_reason):
            entry.update(until=rt.cool_until, reason=rt.cool_reason)
        blocks = {m: [until, why] for m, (until, why) in rt.model_blocks.items() if until > now}
        if len(blocks) > _MAX_BLOCKS or any(not _MODEL.fullmatch(m) for m in blocks):
            # 不能用任意模型串撑大数据库。无法逐个保存时，重启仍遵守最长等待。
            until = max(pair[0] for pair in blocks.values())
            if until > entry.get('until', 0):
                entry.update(until=until, reason='429 rate limit')
        elif blocks:
            entry['models'] = blocks
        if entry == self.record:
            return
        snap = read(self.key, receipt=True)
        retired = snap.held.get(entry['owner']) == self.record
        if not retired and snap.records.get(self.realm) != self.record:
            raise ValueError('固定接单绑定已变更')
        snap.replace(self.realm, entry, retired=retired, receipt=True)
        self.record = entry

"""面板与配套网关共用的续期保护。所有操作都必须位于同一账号的 refresh_lock 内。

锁文件始终保持为空，等待信息以独立小文件原子替换。只保存会话摘要，不保存账号、
令牌、上游错误内容或磁盘路径。进程在提交请求后中断时，由 pending 短暂阻止重放。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
import time

from .filelock import _share_new_lock, refresh_lock_path
from .realm import resolve_realm


def _key(auth: dict, state: str) -> str:
    # 与 Go 的顺序和长度前缀一致。只修改 AT 不会解除已轮换 RT 的保护。
    parts = [auth.get('uid'), auth.get('enterprise_id'),
             auth.get('_stored_realm') or resolve_realm(auth.get('realm'), auth.get('domain') or ''),
             auth.get('refresh_token')]
    if state in ('wait', 'gateway', 'throttle'):
        parts.append(auth.get('access_token'))
    digest = hashlib.sha256()
    for part in parts:
        data = str(part or '').encode('utf-8')
        digest.update(len(data).to_bytes(4, 'big'))
        digest.update(data)
    return digest.hexdigest()


def _unique(pairs: list[tuple]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('重复字段')
    return result


def _validate(record: dict) -> None:
    if (not isinstance(record, dict) or record.keys() != {'v', 'key', 'state', 'until', 'step'}
            or type(record['v']) is not int or record['v'] != 1
            or not isinstance(record['key'], str) or not re.fullmatch('[0-9a-f]{64}', record['key'])
            or type(record['until']) is not int or type(record['step']) is not int):
        raise ValueError('续期保护记录格式错误')
    state, step, until = record['state'], record['step'], record['until']
    if state == 'unsaved' and until == step == 0:
        return
    if 0 < until <= int(time.time() * 1000) + 86_401_000 and (
            (state in ('pending', 'throttle') and step == 0)
            or (state in ('wait', 'gateway') and step in (60, 120, 240, 480, 960, 1800))):
        return
    raise ValueError('续期保护记录取值异常')


def _snapshot(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= 512:
        raise ValueError('续期保护记录异常')
    return info


def _check(before: os.stat_result | None, info: os.stat_result | None) -> None:
    if before is None and info is None:
        return
    if (info is None or before is None or not os.path.samestat(info, before)
            or info.st_size != before.st_size or info.st_mtime_ns != before.st_mtime_ns
            or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
        raise ValueError('续期保护记录已变更')


class RefreshWait:
    def __init__(self, account: Path):
        self.account = account
        self.path = refresh_lock_path(account).with_suffix('.wait')
        self.before = _snapshot(self.path)

    def read(self, auth: dict) -> dict:
        if self.before is None:
            return {}
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        with os.fdopen(os.open(self.path, flags), 'rb') as stream:
            _check(self.before, os.fstat(stream.fileno()))
            raw = stream.read(513)
        _check(self.before, _snapshot(self.path))
        if len(raw) != self.before.st_size:
            raise ValueError('续期保护记录读取不完整')
        record = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
        _validate(record)
        return record if record['key'] == _key(auth, record['state']) else {}

    def write(self, auth: dict, state: str, *, wait: int = 0, step: int = 0) -> int:
        until = math.ceil(time.time() * 1000) + wait * 1000 if wait else 0
        record = {'v': 1, 'key': _key(auth, state), 'state': state, 'until': until, 'step': step}
        _validate(record)
        fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.name + '.', suffix='.tmp')
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(json.dumps(record, separators=(',', ':')).encode('ascii'))
                stream.flush()
                _share_new_lock(fd, self.account)
                os.fsync(fd)
                written = os.fstat(fd)
            _check(written, _snapshot(Path(name)))
            _check(self.before, _snapshot(self.path))
            os.replace(name, self.path)
            self.before = written
            return until
        except Exception:
            try:
                os.unlink(name)
            except OSError:
                pass
            raise

    def clear(self) -> None:
        if self.before is not None:
            _check(self.before, _snapshot(self.path))
            self.path.unlink()
            self.before = None

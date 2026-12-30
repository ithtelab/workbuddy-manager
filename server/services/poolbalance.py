"""把一次真实查账的结果交给共享账号目录的网关，仅用于调度。

网关按自己的窗口重新分桶，校验会话、查询开始时间和后来发生的扣费。
文件不参与面板余额缓存、严格核验、续期或账号加载。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import stat
import tempfile
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from . import realm, spendbalance
from .filelock import RefreshLockBusy, _share_new_lock, file_lock, refresh_lock


_SCALE = 100_000_000
_MAX_BYTES = 32 * 1024
_MAX_AGE_NS = 120 * 10**9
_DURATION = re.compile(r'(?:[0-9]+(?:\.[0-9]+)?(?:h|m|s|ms|µs|us|ns))+')


def needed(pool: dict) -> bool:
    """只在保底或临期首选实际需要时，为批量签到增加查账。"""
    if not isinstance(pool, dict):
        return False
    floor = pool.get('credit_floor')
    if type(floor) is int and floor > 0:
        return True
    window = pool.get('expiring_soon', '168h')
    if pool.get('expiring_first') is not True or pool.get('single_account') is True:
        return False
    return (isinstance(window, str) and _DURATION.fullmatch(window) is not None
            and any(c in '123456789' for c in window))


@dataclass
class Observation:
    started_at_ns: int
    credits_e8: int | None = None
    expiries: list[list[int]] = field(default_factory=list)

    def amounts(self, value: Decimal | int, dated: Iterable[tuple[int, Decimal]]) -> None:
        """汇总和明细保留原始八位精度。只有已与汇总核对的明细可参与排序。"""
        total = spendbalance._units(value, _SCALE)
        remaining = total
        buckets: dict[int, int] = {}
        for at, amount in dated:
            n = spendbalance._units(amount, _SCALE)
            if type(at) is not int or not 0 < at < 253402214400 or not 0 < n <= remaining:
                return
            buckets[at] = buckets.get(at, 0) + n
            remaining -= n
            if len(buckets) > 512:
                return
        self.credits_e8 = total
        self.expiries = [[at, n] for at, n in sorted(buckets.items())]

    def personal(self, response, uid: str, summary: list, dated: list, breakdown: dict) -> None:
        if not summary:
            return
        total = sum(p.remain for p in summary)
        if breakdown.get('model_exclusive'):
            # 分组没有逐包对应关系。不把模型专属余额当作通用积分，也不猜其到期日。
            self.credits_e8 = spendbalance._summary_units(response, uid)['general']
            return
        if not breakdown:
            # 兼容旧汇总只提供剩余量的格式。若列出了额外的合计、分组或状态，
            # 严格分类失败时不能静默忽略矛盾，把展示值送进调度。
            from . import resourcesummary
            page = resourcesummary._payload(response, uid)
            if 'totalcredits' in page or 'creditgroups' in page or any(
                    k.lower() in ('kind', 'creditgroups', 'error') or
                    (k.lower() in ('success', 'ok') and v is not True) or
                    (k.lower() == 'status' and (type(v) is not int or v != 0))
                    for row in page['packages'] for k, v in row.items()):
                return
        self.amounts(total, ((p.expiry, p.remain) for p in dated))

    def signed(self, account: dict) -> dict:
        """协议与配套网关一致。各字段用 NUL 分隔，数字为十进制，文件不含凭据。"""
        access, refresh = account['access_token'], account.get('refresh_token') or ''
        uid = str(account['uid'])
        identity = [uid, realm.stored_realm(account), str(account.get('enterprise_id') or '')]
        if (not uid or uid != uid.strip() or not access
                or any(not isinstance(s, str) or '\0' in s for s in (*identity, access, refresh))):
            raise ValueError('账号身份不明确')
        parts = ['wb-balance-v1', *identity, account.get('expires_at') or 0, account.get('refresh_succeeded_at') or 0,
                 self.started_at_ns, self.credits_e8, *(n for row in self.expiries for n in row)]
        proof = hmac.new((access + '\0' + refresh).encode(), '\0'.join(map(str, parts)).encode(), 'sha256')
        return {'started_at_ns': self.started_at_ns, 'credits_e8': self.credits_e8,
                'expiries': self.expiries, 'proof': proof.hexdigest()}


def _previous(path: Path, started: int) -> os.stat_result | None:
    """同目录多个面板进程不能用较早的结果覆盖较晚的回执。"""
    try:
        before = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > _MAX_BYTES:
        raise ValueError('余额回执文件异常')
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        if not os.path.samestat(before, os.fstat(stream.fileno())):
            raise ValueError('余额回执已变化')
        data = stream.read(_MAX_BYTES + 1)
    try:
        prior = json.loads(data)
    except (ValueError, RecursionError):
        prior = None
    old = prior.get('started_at_ns') if isinstance(prior, dict) else None
    if type(old) is int and started <= old <= time.time_ns():
        raise ValueError('已有更新回执')
    return before


def publish(observation: Observation, directory: Path, filename: str,
            current: Callable[[dict], bool]) -> None:
    """尽力同步。目录不可写、换证或回执竞争都不影响已完成的查账。"""
    from . import renew, tencent, wb2api

    if observation.credits_e8 is None or filename.endswith('.disabled'):
        return
    try:
        source = wb2api._safe_file(filename, directory)
        account_stat = source.lstat()
        raw = wb2api.read_account_file(filename, directory)
        account = renew._account_payload(raw, directory)
        if not current(account) or account['refresh_succeeded_at'] > observation.started_at_ns // 10**9:
            return
        digest = hashlib.sha256(str(account['uid']).encode()).hexdigest()
        path = directory / ('.wb-balance-' + digest + '.snapshot')
        payload = json.dumps(observation.signed(account), separators=(',', ':')).encode('ascii')
        if len(payload) > _MAX_BYTES:
            return
        with file_lock(path):
            fd, tmp = tempfile.mkstemp(dir=directory, prefix='.wb-balance-', suffix='.tmp')
            try:
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(payload)
                    stream.flush()
                    # 与续期保护共用同一 UID 规则。默认 0600，root 面板交给账号属主读取。
                    _share_new_lock(fd, source)
                    os.fsync(fd)
                    written = os.fstat(fd)
                # 只在最终复核与替换期间借用跨进程账号锁。续期正在进行就放弃同步。
                with refresh_lock(source):
                    now = time.time_ns()
                    if (not 0 <= now - observation.started_at_ns < _MAX_AGE_NS
                            or 0 < account['expires_at'] <= now // 10**9
                            or (observation.expiries and observation.expiries[0][0] <= now // 10**9)):
                        return
                    before = _previous(path, observation.started_at_ns)
                    tencent._check_auth_snapshot(source, account_stat)
                    tencent._check_auth_snapshot(Path(tmp), written)
                    if before is not None:
                        tencent._check_auth_snapshot(path, before)
                    elif os.path.lexists(path):
                        return
                    if current(account):
                        os.replace(tmp, path)
                        tmp = ''
            finally:
                if tmp:
                    os.unlink(tmp)
    except RefreshLockBusy:
        return
    except (OSError, ValueError, RuntimeError, TypeError, AttributeError) as exc:
        logging.getLogger(__name__).warning('未将本次余额同步到共享目录（%s）', type(exc).__name__)

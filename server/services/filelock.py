"""按文件路径串行化「读—改—写」（进程内锁）。

为什么需要：账号文件的写者不止一个 —— 令牌续期、面板改线路/权重、导入、重新登录。
它们都是「读整份 JSON → 改几个键 → 原子替换」。原子替换只保证**文件不会写坏**，
不保证**更新不会丢**：两个写者交错时，后写者会用自己手里的旧快照覆盖前一个刚写的
字段。典型症状是两个，都很难查：

  · 「续期成功但账号仍然过期」——续期写回 token 的同时，另一条路径用旧快照把
    新 token 盖回去了；
  · 「刚设的线路/权重被清回」——导入/重登按登录响应重建整份文件，没读旧值。

这正是 issue #210（proxy 被刷新冲掉）与 #187（weight 同样）踩过的坑。锁的粒度是
**单个文件**（不同账号可以并行）。续期另用 refresh_lock 和配套上游跨进程互斥，
持有到凭据落盘，不能把普通文件写锁跨网络请求持有。
"""
from __future__ import annotations

import errno
import hashlib
import os
import stat
import threading
from contextlib import contextmanager
from pathlib import Path

# 锁表按路径字符串索引；进程生命周期内不清（账号数量级最多几百，可接受）。
_LOCKS: dict[str, threading.RLock] = {}
_GUARD = threading.Lock()


class RefreshLockBusy(Exception):
    """另一个进程正在使用同一份续期凭据。"""


def refresh_lock_path(path: Path) -> Path:
    # 与 workbuddy2api/internal/auth 对齐。启停改名和大小写别名必须命中同一把锁。
    name = path.name.encode('utf-8').lower().removesuffix(b'.disabled')
    return path.with_name('.wb-refresh-' + hashlib.sha256(name).hexdigest()[:24] + '.lock')


def _valid_lock(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_size == 0 and info.st_nlink == 1


@contextmanager
def refresh_lock(path: Path):
    """按账号锁定共享目录内的空文件。禁止等待网络的另一个进程阻塞事件循环。"""
    target = refresh_lock_path(path)
    try:
        before = target.lstat()
    except FileNotFoundError:
        before = None
    if before and not _valid_lock(before):
        raise ValueError('续期锁文件异常')
    flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    fd = os.open(target, flags, 0o600)
    try:
        opened = os.fstat(fd)
        if not _valid_lock(opened) or (before and not os.path.samestat(before, opened)):
            raise ValueError('续期锁文件已变更')
        try:
            if os.name == 'nt':
                import msvcrt
                # Windows 的 LockFileEx 可以锁定空文件 EOF 之后的首字节。
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or getattr(exc, 'winerror', 0) == 33:
                raise RefreshLockBusy from exc
            raise
        current = target.lstat()
        if not _valid_lock(current) or not os.path.samestat(current, opened):
            raise ValueError('续期锁文件已被替换')
        yield
    finally:
        # 关闭即解锁。不能删除该文件，否则等待者和后续进程可能各自锁到不同文件。
        os.close(fd)


@contextmanager
def file_lock(path: Path):
    """进入某个路径的互斥区。同一路径可重入（RLock）。"""
    key = str(Path(path).absolute())
    with _GUARD:
        lock = _LOCKS.setdefault(key, threading.RLock())
    with lock:
        yield


@contextmanager
def upstream_config_lock():
    """上游设置和代理线路共用同一文件。锁住完整的读改写，否则并发保存会互相覆盖。"""
    from .. import config

    with file_lock(config.UPSTREAM_CONFIG):
        yield

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多进程读写锁。

为什么不用 ``threading.RLock``
────────────────────────────
Dashboard 会被多个进程同时打开：API 服务、定时任务、渲染脚本。它们各自是独立
进程，Python 的线程锁完全看不见对方，必须落到内核的 ``flock``。

语义
────
- ``read()``：共享锁，多进程可同时持有；同时读不会互相阻塞。
- ``write()``：独占锁，写写互斥、读写互斥。
- 同一线程内可嵌套：写里再读/再写直接放行（底层 fd 已持锁，不重复加锁）。
- 读里升级成写会直接抛 ``RuntimeError``：``flock`` 升级会死锁，宁可报错也不挂住。
- 同一进程内的多线程先用本地互斥串行化，避免两个线程各自 open 一个 fd 抢同一把锁。

用法
────
    lock = RWLock("/var/lib/dashboard/.state.lock")
    with lock.read():
        ...
    with lock.write():
        ...
"""
from __future__ import annotations

import fcntl
import os
import threading
from contextlib import contextmanager

_MUTEXES: dict = {}
_MUTEX_GUARD = threading.Lock()
_STATE = threading.local()


def _mutex(path: str) -> threading.RLock:
    with _MUTEX_GUARD:
        got = _MUTEXES.get(path)
        if got is None:
            got = threading.RLock()
            _MUTEXES[path] = got
        return got


def _held() -> dict:
    got = getattr(_STATE, "held", None)
    if got is None:
        got = {}
        _STATE.held = got
    return got


class RWLock:
    """基于 ``fcntl.flock`` 的跨进程读写锁。"""

    def __init__(self, path: str):
        self.path = os.path.abspath(path)
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._mutex = _mutex(self.path)

    # ── 内部 ──
    def _acquire(self, exclusive: bool):
        held = _held()
        depth, mode = held.get(self.path, (0, ""))
        if depth:
            if mode == "read" and exclusive:
                raise RuntimeError(
                    "RWLock: 不允许在读锁内升级为写锁（%s），会死锁" % self.path)
            held[self.path] = (depth + 1, mode)
            return None
        self._mutex.acquire()
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o644)
            fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        except Exception:                                        # noqa: BLE001
            self._mutex.release()
            raise
        held[self.path] = (1, "write" if exclusive else "read")
        return fd

    def _release(self, fd) -> None:
        held = _held()
        depth, mode = held.get(self.path, (0, ""))
        if depth > 1:
            held[self.path] = (depth - 1, mode)
            return
        held[self.path] = (0, "")
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
        self._mutex.release()

    # ── 对外 ──
    @contextmanager
    def read(self):
        fd = self._acquire(False)
        try:
            yield self
        finally:
            self._release(fd)

    @contextmanager
    def write(self):
        fd = self._acquire(True)
        try:
            yield self
        finally:
            self._release(fd)
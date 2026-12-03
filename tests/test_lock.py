#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨进程读写锁行为测试：读并发、写互斥、读内升级写报错。

沙箱里 multiprocessing 的 SemLock（Queue/Lock）不可用，这里用事件文件通信。
"""
import multiprocessing as mp
import os
import time

import pytest

from async_dashboard.lock import RWLock


def _log(path, tag):
    with open(path, "a", encoding="utf-8") as f:
        f.write("%s %.6f\n" % (tag, time.time()))
        f.flush()
        os.fsync(f.fileno())


def _reader(lock_path, hold, log_path):
    lock = RWLock(lock_path)
    with lock.read():
        _log(log_path, "start")
        time.sleep(hold)
        _log(log_path, "end")


def _writer(lock_path, log_path):
    lock = RWLock(lock_path)
    t0 = time.time()
    with lock.write():
        _log(log_path, "enter")
        time.sleep(0.05)


def _events(log_path, want, timeout=6.0):
    deadline = time.time() + timeout
    out = []
    while len(out) < want and time.time() < deadline:
        try:
            with open(log_path, encoding="utf-8") as f:
                out = [line.split() for line in f if line.strip()]
        except OSError:
            out = []
        if len(out) < want:
            time.sleep(0.05)
    return [(tag, float(ts)) for tag, ts in out]


def test_reader_blocks_writer(tmp_path):
    ctx = mp.get_context("spawn")
    lock_path = str(tmp_path / "rw.lock")
    log_path = str(tmp_path / "events.log")
    r = ctx.Process(target=_reader, args=(lock_path, 0.5, log_path))
    r.start()
    got = _events(log_path, 1)
    assert got and got[0][0] == "start"
    w = ctx.Process(target=_writer, args=(lock_path, log_path))
    w.start()
    events = _events(log_path, 3)
    r.join(3)
    w.join(3)
    starts = [ts for tag, ts in events if tag == "start"]
    enters = [ts for tag, ts in events if tag == "enter"]
    ends = [ts for tag, ts in events if tag == "end"]
    assert enters, "writer 没进入临界区"
    assert enters[0] >= starts[0] + 0.3, "读锁未阻塞写锁"
    assert enters[0] >= ends[0] - 0.05, "写锁在读锁结束前就拿到了"


def test_readers_run_concurrently(tmp_path):
    ctx = mp.get_context("spawn")
    lock_path = str(tmp_path / "rw.lock")
    log_path = str(tmp_path / "events.log")
    a = ctx.Process(target=_reader, args=(lock_path, 0.4, log_path))
    b = ctx.Process(target=_reader, args=(lock_path, 0.4, log_path))
    a.start()
    b.start()
    events = _events(log_path, 4)
    a.join(3)
    b.join(3)
    starts = sorted(ts for tag, ts in events if tag == "start")
    ends = sorted(ts for tag, ts in events if tag == "end")
    assert len(starts) == 2 and len(ends) == 2
    assert starts[1] < ends[0], "两个读锁被串行化了"


def test_reentrant_read_inside_write(tmp_path):
    lock = RWLock(str(tmp_path / "rw.lock"))
    with lock.write():
        with lock.read():
            with lock.write():
                pass


def test_upgrade_read_to_write_raises(tmp_path):
    lock = RWLock(str(tmp_path / "rw.lock"))
    with lock.read():
        with pytest.raises(RuntimeError):
            with lock.write():
                pass
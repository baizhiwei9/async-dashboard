#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SQLite 状态库 → 对象存储镜像。

服务型看板跑在容器里，本地盘会随重建丢掉。这里复用 precious 的做法：

1. ``MirrorSqliteBackend`` 在每次写（含项目表迁移）时置脏标记；
2. ``StateMirror`` 后台线程用 ``sqlite3.backup`` 把整库快照推到桶里；
3. 启动时 ``restore_state_db()`` 先把桶里的库拉回本地，再建 backend。

对象存储只要求一个 ``bucket_put(key, data: bytes, content_type: str)``
回调；``bucket_get(key) -> Optional[bytes]`` 用于恢复。框架不读密钥。
"""
from __future__ import annotations

import os
import sqlite3
import threading
import traceback
from typing import Any, Callable, Dict, Optional

from .backends.sqlite import SqliteBackend

BucketGet = Optional[Callable[[str], Optional[bytes]]]
BucketPut = Optional[Callable[[str, bytes, str], None]]


class MirrorSqliteBackend(SqliteBackend):
    """写操作置脏标记；后台镜像线程据此决定要不要备份。"""

    def __init__(self, path: str, timeout: float = 5.0):
        self.dirty = threading.Event()
        super().__init__(path, timeout=timeout)

    def put(self, ns: str, key: str, doc: Dict[str, Any]) -> None:
        super().put(ns, key, doc)
        self.dirty.set()

    def delete(self, ns: str, key: str) -> bool:
        got = super().delete(ns, key)
        self.dirty.set()
        return got

    def execute(self, sql: str, params=()) -> int:
        got = super().execute(sql, params)
        self.dirty.set()
        return got

    def executemany(self, sql: str, rows=()) -> int:
        got = super().executemany(sql, rows)
        if got:
            self.dirty.set()
        return got

    def executescript(self, sql: str) -> None:
        super().executescript(sql)
        self.dirty.set()

    def ensure_schema(self, project: str, schema_sql: str = "",
                      migrations=()) -> int:
        changed = super().ensure_schema(project, schema_sql, migrations)
        if changed:
            self.dirty.set()
        return changed


class StateMirror:
    """把状态库定期镜像到对象存储。"""

    def __init__(self, backend: MirrorSqliteBackend, path: str,
                 bucket_put: BucketPut, *, state_key: str = "state.db",
                 interval: float = 3.0):
        self.backend = backend
        self.path = path
        self.bucket_put = bucket_put
        self.state_key = state_key
        self.interval = float(interval)
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None

    def _dump(self) -> bytes:
        tmp = "%s.mirror.%d" % (self.path, os.getpid())
        src = sqlite3.connect(self.path, timeout=10)
        dst = sqlite3.connect(tmp)
        try:
            with dst:
                src.backup(dst)
        finally:
            src.close()
            dst.close()
        try:
            with open(tmp, "rb") as f:
                return f.read()
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass

    def flush(self, force: bool = False) -> bool:
        if not self.bucket_put:
            return False
        if not force and not self.backend.dirty.is_set():
            return False
        with self._lock:
            self.backend.dirty.clear()
            try:
                self.bucket_put(self.state_key, self._dump(),
                                "application/x-sqlite3")
                return True
            except Exception:                                  # noqa: BLE001
                self.backend.dirty.set()
                traceback.print_exc()
                return False

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            self.flush()

    def start(self) -> "StateMirror":
        if self._thread or not self.bucket_put:
            return self
        self._thread = threading.Thread(target=self._loop,
                                        name="dash-state-mirror", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()


def restore_state_db(path: str, bucket_get: BucketGet,
                     *, state_key: str = "state.db") -> bool:
    """启动前把桶里的状态库拉回本地；返回是否恢复成功。"""
    if not bucket_get:
        return False
    try:
        blob = bucket_get(state_key)
        if not blob:
            return False
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        tmp = path + ".restore"
        with open(tmp, "wb") as f:
            f.write(blob)
        os.replace(tmp, path)
        return True
    except Exception:                                       # noqa: BLE001
        traceback.print_exc()
        return False


__all__ = ["BucketGet", "BucketPut", "MirrorSqliteBackend", "StateMirror",
           "restore_state_db"]

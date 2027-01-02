#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""可插拔存储后端。

框架**不内置数据库**：它只认下面这四个动作，谁提供都行。

    put(ns, key, doc)       写一条文档（ns = 命名空间，doc 必须可 JSON 序列化）
    get(ns, key)            读一条
    list(ns, prefix="")     按 key 前缀列
    delete(ns, key)         删一条

除此之外只有两个可选能力：

    revision()              单调递增的版本号，供长轮询判断“有没有新东西”
    wait(since, timeout)    异步等待版本变化（默认实现就是轮询，后端可覆盖）

内置实现：

- ``MemoryBackend``：进程内字典，零依赖，默认。重启即清空，适合单机/演示/测试。
- ``FileBackend``：一个 JSON 快照 + ``RWLock`` 跨进程读写锁，不引入数据库文件，
  适合“要重启不丢、但数据量不大”的看板。
- ``backends.sqlite.SqliteBackend``：可选的 SQLite 实现，给需要真正落库的子类用。
- ``backends.mysql.MysqlBackend``：可选的 MySQL/MariaDB 实现。
- ``backends.dual.DualBackend``：SQLite + MySQL 同时写、主库读；构造时硬校验。

选择权在子类：``AsyncDashboard(storage=...)``。框架不替任何子类决定持久化。
"""
from __future__ import annotations

import copy
import json
import os
import threading
import time
from typing import Any, Dict, Iterable, List, Optional

from .lock import RWLock


class StorageBackend:
    """存储协议。子类/适配器实现这四个方法即可接入。"""

    name = "base"

    def put(self, ns: str, key: str, doc: Dict[str, Any]) -> None:
        raise NotImplementedError

    def get(self, ns: str, key: str) -> Optional[Dict[str, Any]]:
        raise NotImplementedError

    def list(self, ns: str, prefix: str = "") -> List[Dict[str, Any]]:
        raise NotImplementedError

    def delete(self, ns: str, key: str) -> bool:
        raise NotImplementedError

    # ── 可选能力 ──
    def revision(self) -> int:
        return 0

    def wait(self, since: int, timeout: float) -> int:
        """等版本号超过 since，最多 timeout 秒；超时返回当前版本。"""
        deadline = time.time() + max(0.0, timeout)
        while time.time() < deadline:
            rev = self.revision()
            if rev > since:
                return rev
            time.sleep(min(0.2, max(0.02, deadline - time.time())))
        return self.revision()

    def health(self) -> Dict[str, Any]:
        return {"backend": self.name, "revision": self.revision()}

    def verify(self) -> None:
        """启动自检钩子；默认后端没有额外能力要断言。"""
        return None

    def close(self) -> None:
        return None


def _copy(doc: Dict[str, Any]) -> Dict[str, Any]:
    return copy.deepcopy(doc)


class MemoryBackend(StorageBackend):
    """进程内存储：线程安全，不跨进程。

    跨进程场景请用 ``FileBackend`` / ``SqliteBackend``；框架的 ``RWLock`` 对
    内存后端没有意义（没有共享文件可锁），这里用线程锁保证单进程内一致。
    """

    name = "memory"

    def __init__(self):
        self._data: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._rev = 0
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)

    def _touch(self) -> None:
        self._rev += 1
        self._cond.notify_all()

    def put(self, ns: str, key: str, doc: Dict[str, Any]) -> None:
        with self._cond:
            self._data.setdefault(ns, {})[key] = _copy(doc)
            self._touch()

    def get(self, ns: str, key: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            got = self._data.get(ns, {}).get(key)
            return _copy(got) if got is not None else None

    def list(self, ns: str, prefix: str = "") -> List[Dict[str, Any]]:
        with self._lock:
            items = self._data.get(ns, {})
            return [_copy(v) for k, v in sorted(items.items())
                    if not prefix or k.startswith(prefix)]

    def namespaces(self) -> List[str]:
        with self._lock:
            return sorted(k for k, v in self._data.items() if v)

    def items(self, ns: str) -> List[tuple]:
        """按 key 排序列出 ``(key, doc)``；双库 bootstrap 用。"""
        with self._lock:
            return [(k, _copy(v)) for k, v in sorted(self._data.get(ns, {}).items())]

    def delete(self, ns: str, key: str) -> bool:
        with self._cond:
            bucket = self._data.get(ns)
            if not bucket or key not in bucket:
                return False
            bucket.pop(key, None)
            self._touch()
            return True

    def revision(self) -> int:
        with self._lock:
            return self._rev

    def wait(self, since: int, timeout: float) -> int:
        deadline = time.time() + max(0.0, timeout)
        with self._cond:
            while self._rev <= since:
                left = deadline - time.time()
                if left <= 0:
                    break
                self._cond.wait(left)
            return self._rev

    def health(self) -> Dict[str, Any]:
        with self._lock:
            return {"backend": self.name, "revision": self._rev,
                    "namespaces": {k: len(v) for k, v in self._data.items()}}


class FileBackend(StorageBackend):
    """单文件 JSON 快照 + 跨进程读写锁。

    文件结构：

        {"version": 1, "revision": 7, "data": {"<ns>": {"<key>": {...}}}}

    写入用「临时文件 + ``os.replace``」原子替换；读之前按 mtime 判断要不要重载，
    所以多个进程看到的是同一份最新快照。数据量大（几万条事实）时不要用它，
    换成 ``SqliteBackend``。
    """

    name = "file"

    def __init__(self, path: str):
        self.path = os.path.abspath(path)
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self.lock = RWLock(self.path + ".lock")
        self._mtime = 0.0
        self._rev = 0
        self._data: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._local = threading.RLock()
        with self.lock.read():
            self._reload(force=True)

    # ── 内部 ──
    def _empty(self) -> Dict[str, Any]:
        return {"version": 1, "revision": 0, "data": {}}

    def _load(self) -> Dict[str, Any]:
        try:
            with open(self.path, encoding="utf-8") as f:
                got = json.load(f)
            if not isinstance(got, dict) or "data" not in got:
                return self._empty()
            got.setdefault("revision", 0)
            got.setdefault("version", 1)
            return got
        except (OSError, ValueError):
            return self._empty()

    def _reload(self, force: bool = False) -> None:
        try:
            mtime = os.stat(self.path).st_mtime_ns
        except OSError:
            mtime = 0
        with self._local:
            if not force and mtime <= self._mtime:
                return
            got = self._load()
            self._mtime = mtime
            self._rev = int(got.get("revision") or 0)
            self._data = got.get("data") or {}

    def _flush(self) -> None:
        body = {"version": 1, "revision": self._rev, "data": self._data}
        tmp = "%s.tmp.%d" % (self.path, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(body, f, ensure_ascii=False, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        try:
            self._mtime = os.path.getmtime(self.path)
        except OSError:
            self._mtime = time.time()

    # ── 协议 ──
    def put(self, ns: str, key: str, doc: Dict[str, Any]) -> None:
        with self.lock.write():
            self._reload()
            with self._local:
                self._data.setdefault(ns, {})[key] = _copy(doc)
                self._rev += 1
                self._flush()

    def get(self, ns: str, key: str) -> Optional[Dict[str, Any]]:
        with self.lock.read():
            self._reload()
            with self._local:
                got = (self._data.get(ns) or {}).get(key)
                return _copy(got) if got is not None else None

    def list(self, ns: str, prefix: str = "") -> List[Dict[str, Any]]:
        with self.lock.read():
            self._reload()
            with self._local:
                items = self._data.get(ns) or {}
                return [_copy(v) for k, v in sorted(items.items())
                        if not prefix or k.startswith(prefix)]

    def namespaces(self) -> List[str]:
        with self.lock.read():
            self._reload()
            with self._local:
                return sorted(k for k, v in self._data.items() if v)

    def items(self, ns: str) -> List[tuple]:
        with self.lock.read():
            self._reload()
            with self._local:
                return [(k, _copy(v)) for k, v in
                        sorted((self._data.get(ns) or {}).items())]

    def delete(self, ns: str, key: str) -> bool:
        with self.lock.write():
            self._reload()
            with self._local:
                bucket = self._data.get(ns) or {}
                if key not in bucket:
                    return False
                bucket.pop(key, None)
                self._rev += 1
                self._flush()
                return True

    def revision(self) -> int:
        with self.lock.read():
            self._reload()
            with self._local:
                return self._rev

    def health(self) -> Dict[str, Any]:
        with self.lock.read():
            self._reload()
            with self._local:
                return {"backend": self.name, "path": self.path,
                        "revision": self._rev,
                        "namespaces": {k: len(v) for k, v in self._data.items()}}


def backend_from_spec(spec: Any) -> StorageBackend:
    """把字符串/对象/None 解析成后端，方便 CLI 与配置使用。

    - None / "" / "memory" → MemoryBackend
    - "file:/path/x.json"  → FileBackend
    - "sqlite:/path/x.db"  → SqliteBackend（需要可选模块）
    - "mysql://user:pw@host:3306/db" → MysqlBackend（需要 pymysql）
    - 'dual:{"sqlite":"sqlite:/path.db","mysql":"mysql://...","primary":"sqlite"}'
      → SQLite + MySQL 同时写、主库读（缺一个就启动失败）
    - 已是 StorageBackend  → 原样返回
    """
    if isinstance(spec, StorageBackend):
        return spec
    s = str(spec or "memory").strip()
    if s in ("", "memory", "mem"):
        return MemoryBackend()
    if s.startswith("file:"):
        return FileBackend(s[5:])
    if s.startswith("sqlite:"):
        from .backends.sqlite import SqliteBackend
        return SqliteBackend(s[7:])
    if s.startswith("dual:"):
        from .backends.dual import DualBackend, DualBackendError
        try:
            data = json.loads(s[5:].strip())
        except ValueError as e:
            raise DualBackendError("dual: 后面必须是 JSON：%s" % e) from e
        return DualBackend.from_mapping(data)
    if s.startswith("mysql://") or s.startswith("mariadb://"):
        from .backends.mysql import MysqlBackend
        return MysqlBackend(s)
    if s.startswith("mysql:") or s.startswith("mariadb:"):
        from .backends.mysql import MysqlBackend
        return MysqlBackend("mysql://" + s.split(":", 1)[1])
    # 裸路径按文件后端处理（后缀 .db 视为 sqlite）
    if s.endswith(".db"):
        from .backends.sqlite import SqliteBackend
        return SqliteBackend(s)
    return FileBackend(s)

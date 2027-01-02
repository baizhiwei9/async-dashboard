#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""可选 SQLite 存储后端。

**不属于框架核心**：框架默认用 ``MemoryBackend``/``FileBackend``，这个模块是给
「要重启不丢、数据量到几万条」的子类（比如 stock-dashboard 的落库转发）直接注入用的。

实现的是同一个四方法协议：``put / get / list / delete``，外加 ``revision``。
跨进程写用 ``RWLock`` 串行化，SQLite 自身再兜一层 WAL + busy_timeout。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

from ..lock import RWLock
from ..storage import StorageBackend


class SqliteBackend(StorageBackend):
    name = "sqlite"

    def __init__(self, path: str, timeout: float = 5.0):
        self.path = os.path.abspath(path)
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self.timeout = timeout
        self.lock = RWLock(self.path + ".lock")
        self._local = threading.Lock()
        with self.lock.write():
            conn = self._conn()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS docs (
                        ns   TEXT NOT NULL,
                        key  TEXT NOT NULL,
                        doc  TEXT NOT NULL,
                        PRIMARY KEY (ns, key)
                    );
                    CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
                    -- 同步状态视图：直接 SQL 查「当天是否已同步到 Server」
                    --   SELECT date, domain, synced FROM sync_state WHERE synced = 0;
                    CREATE VIEW IF NOT EXISTS sync_state AS
                    SELECT json_extract(doc, '$.server')    AS server,
                           json_extract(doc, '$.domain')    AS domain,
                           json_extract(doc, '$.date')      AS date,
                           json_extract(doc, '$.target')    AS target,
                           json_extract(doc, '$.status')    AS status,
                           json_extract(doc, '$.synced')    AS synced,
                           json_extract(doc, '$.rows')      AS rows,
                           json_extract(doc, '$.attempts')  AS attempts,
                           json_extract(doc, '$.synced_at') AS synced_at,
                           json_extract(doc, '$.last_error') AS last_error
                    FROM docs WHERE ns = 'sync_state';
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=self.timeout)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _schema_kind(raw: Any) -> str:
        """归一到 SQL 类型族；只比对列/类型族/主键，不比引擎的长度写法。"""
        t = str(raw or "").lower()
        if any(x in t for x in ("text", "char", "clob", "json")):
            return "text"
        if any(x in t for x in ("int", "bool")):
            return "integer"
        if any(x in t for x in ("real", "double", "float", "decimal", "numeric")):
            return "number"
        return t.split("(", 1)[0].strip() or "unknown"

    def schema(self) -> Dict[str, Any]:
        """供 DualBackend 启动时比对：核心表 docs/meta 的列与主键。"""
        tables = {}
        with self.lock.read():
            conn = self._conn()
            try:
                for name in ("docs", "meta"):
                    rows = conn.execute("PRAGMA table_info(%s)" % name).fetchall()
                    cols = []
                    pk = []
                    for r in rows:
                        is_pk = bool(r["pk"])
                        cols.append({
                            "name": str(r["name"]),
                            "type": self._schema_kind(r["type"]),
                            "nullable": (not bool(r["notnull"])) and not is_pk,
                        })
                        if is_pk:
                            pk.append((int(r["pk"]), str(r["name"])))
                    tables[name] = {
                        "columns": cols,
                        "primary_key": [name_ for _, name_ in sorted(pk)],
                    }
            finally:
                conn.close()
        return {"tables": tables}


    def vacuum(self) -> Dict[str, Any]:
        """回收已删行占的页（VACUUM 需要独占，走写锁；失败不抛）。

        只 DELETE 不 VACUUM 的话 sqlite 文件只会一直变大不回落——看板里按日
        归档的面板、图片行每天在删在加，久了 db 就是几倍膨胀。
        """
        before = 0
        try:
            before = os.path.getsize(self.path)
        except OSError:
            pass
        with self.lock.write():
            conn = self._conn()
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                conn.execute("VACUUM")
                conn.commit()
            finally:
                conn.close()
        after = 0
        try:
            after = os.path.getsize(self.path)
        except OSError:
            pass
        return {"ok": True, "before": before, "after": after}

    # ── 项目表：和 docs/meta 同库，表名按项目前缀区分 ──
    MIGRATIONS_TABLE = (
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " project TEXT NOT NULL,"
        " version INTEGER NOT NULL,"
        " applied_at REAL NOT NULL,"
        " PRIMARY KEY (project, version))"
    )

    @staticmethod
    def _migration_of(item: Any):
        """迁移既可以是 ``(version, sql)``，也可以是 dict/对象。"""
        if isinstance(item, dict):
            return int(item.get("version", 0)), str(item.get("sql") or "")
        if isinstance(item, (tuple, list)) and len(item) >= 2:
            return int(item[0]), str(item[1] or "")
        return int(getattr(item, "version")), str(getattr(item, "sql", "") or "")

    def ensure_schema(self, project: str, schema_sql: str = "",
                      migrations=()) -> int:
        """建项目表并应用版本化迁移；返回本次应用的迁移数。

        只建不迁：``schema_sql`` 每个进程启动都跑一遍（全部用
        ``CREATE TABLE IF NOT EXISTS``）；``migrations`` 里未应用的版本按序
        执行并记到 ``schema_migrations``。一个库可以放多个项目的表，靠
        ``project`` 列区分，版本号各项目独立。
        """
        project = str(project or "").strip()
        if not project:
            return 0
        applied = 0
        with self.lock.write():
            conn = self._conn()
            try:
                conn.execute(self.MIGRATIONS_TABLE)
                if schema_sql:
                    conn.executescript(schema_sql)
                done = {int(r[0]) for r in conn.execute(
                    "SELECT version FROM schema_migrations WHERE project=?",
                    (project,))}
                for item in migrations or ():
                    version, sql = self._migration_of(item)
                    if not version or version in done:
                        continue
                    if sql:
                        conn.executescript(sql)
                    conn.execute(
                        "INSERT INTO schema_migrations(project,version,applied_at)"
                        " VALUES(?,?,?)", (project, version, time.time()))
                    done.add(version)
                    applied += 1
                conn.commit()
            finally:
                conn.close()
        return applied

    def execute(self, sql: str, params=()) -> int:
        """执行一条写 SQL，返回 rowcount。"""
        with self.lock.write():
            conn = self._conn()
            try:
                with conn:
                    cur = conn.execute(sql, tuple(params or ()))
                    return int(cur.rowcount)
            finally:
                conn.close()

    def executemany(self, sql: str, rows=()) -> int:
        """批量写（迁移/入库用），返回影响行数。"""
        rows = list(rows or ())
        if not rows:
            return 0
        with self.lock.write():
            conn = self._conn()
            try:
                with conn:
                    cur = conn.executemany(sql, [tuple(r) for r in rows])
                    return int(cur.rowcount)
            finally:
                conn.close()

    def executescript(self, sql: str) -> None:
        with self.lock.write():
            conn = self._conn()
            try:
                with conn:
                    conn.executescript(sql)
            finally:
                conn.close()

    def query(self, sql: str, params=()) -> List[Dict[str, Any]]:
        """执行只读 SQL，返回 dict 列表。"""
        with self.lock.read():
            conn = self._conn()
            try:
                rows = conn.execute(sql, tuple(params or ())).fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()

    # ── 协议 ──
    def put(self, ns: str, key: str, doc: Dict[str, Any]) -> None:
        body = json.dumps(doc, ensure_ascii=False, separators=(",", ":"))
        with self.lock.write():
            conn = self._conn()
            try:
                with conn:
                    conn.execute(
                        "INSERT INTO docs(ns,key,doc) VALUES(?,?,?) "
                        "ON CONFLICT(ns,key) DO UPDATE SET doc=excluded.doc",
                        (ns, key, body))
                    conn.execute(
                        "INSERT INTO meta(k,v) VALUES('revision',?) "
                        "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                        (str(self._bump(conn)),))
            finally:
                conn.close()

    def _bump(self, conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT v FROM meta WHERE k='revision'").fetchone()
        try:
            cur = int(row["v"]) if row else 0
        except (TypeError, ValueError):
            cur = 0
        return cur + 1

    def get(self, ns: str, key: str) -> Optional[Dict[str, Any]]:
        with self.lock.read():
            conn = self._conn()
            try:
                row = conn.execute(
                    "SELECT doc FROM docs WHERE ns=? AND key=?", (ns, key)).fetchone()
            finally:
                conn.close()
        if not row:
            return None
        try:
            return json.loads(row["doc"])
        except ValueError:
            return None

    def list(self, ns: str, prefix: str = "") -> List[Dict[str, Any]]:
        with self.lock.read():
            conn = self._conn()
            try:
                if prefix:
                    rows = conn.execute(
                        "SELECT doc FROM docs WHERE ns=? AND key LIKE ? ORDER BY key",
                        (ns, prefix.replace("%", "\\%") + "%")).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT doc FROM docs WHERE ns=? ORDER BY key", (ns,)).fetchall()
            finally:
                conn.close()
        out = []
        for r in rows:
            try:
                out.append(json.loads(r["doc"]))
            except ValueError:
                continue
        return out

    def namespaces(self) -> List[str]:
        with self.lock.read():
            conn = self._conn()
            try:
                rows = conn.execute(
                    "SELECT DISTINCT ns FROM docs ORDER BY ns").fetchall()
                return [str(r["ns"]) for r in rows]
            finally:
                conn.close()

    def items(self, ns: str) -> List[tuple]:
        """按 key 排序列出 ``(key, doc)``；双库 bootstrap 用。"""
        with self.lock.read():
            conn = self._conn()
            try:
                rows = conn.execute(
                    "SELECT key, doc FROM docs WHERE ns=? ORDER BY key",
                    (ns,)).fetchall()
            finally:
                conn.close()
        out = []
        for r in rows:
            try:
                out.append((str(r["key"]), json.loads(r["doc"])))
            except ValueError:
                continue
        return out

    def delete(self, ns: str, key: str) -> bool:
        with self.lock.write():
            conn = self._conn()
            try:
                with conn:
                    cur = conn.execute("DELETE FROM docs WHERE ns=? AND key=?", (ns, key))
                    if cur.rowcount:
                        conn.execute(
                            "INSERT INTO meta(k,v) VALUES('revision',?) "
                            "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                            (str(self._bump(conn)),))
                    return bool(cur.rowcount)
            finally:
                conn.close()

    def revision(self) -> int:
        with self.lock.read():
            conn = self._conn()
            try:
                row = conn.execute("SELECT v FROM meta WHERE k='revision'").fetchone()
            finally:
                conn.close()
        try:
            return int(row["v"]) if row else 0
        except (TypeError, ValueError):
            return 0

    def health(self) -> Dict[str, Any]:
        rev = self.revision()
        with self.lock.read():
            conn = self._conn()
            try:
                n = conn.execute("SELECT COUNT(*) AS n FROM docs").fetchone()["n"]
            finally:
                conn.close()
        return {"backend": self.name, "path": self.path,
                "revision": rev, "docs": n}

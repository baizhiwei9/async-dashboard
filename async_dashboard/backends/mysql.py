#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""可选 MySQL / MariaDB 存储后端。

和 :mod:`async_dashboard.backends.sqlite` 同一套协议（``put / get / list /
delete`` + ``revision``），库表也同名同构：

    docs(ns, key, doc)   PRIMARY KEY (ns, key)
    meta(k, v)           revision 计数器

用途：看板库以后要从 SQLite 切到 MySQL 时只改一行配置 ——

    ASYNC_DASHBOARD_STATE=mysql://app:pw@127.0.0.1:3306/precious?charset=utf8mb4

驱动按需懒加载（``pymysql``），没装时只在真正连接时抛错，导入期不炸。
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Dict, List, Optional

from ..storage import StorageBackend

__all__ = ["MysqlBackend"]

_DDL = [
    """CREATE TABLE IF NOT EXISTS docs (
        ns  VARCHAR(64)  NOT NULL,
        `key` VARCHAR(512) NOT NULL,
        doc LONGTEXT     NOT NULL,
        PRIMARY KEY (ns, `key`)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS meta (
        k VARCHAR(64) NOT NULL,
        v TEXT        NULL,
        PRIMARY KEY (k)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
]


def _parse_dsn(spec: str):
    from data_hub.storage.dsn import parse_dsn  # 已随仓库可得；缺失时手工解析
    return parse_dsn(spec)


class MysqlBackend(StorageBackend):
    name = "mysql"

    def __init__(self, dsn: str, timeout: float = 5.0):
        self.dsn_raw = dsn
        self.timeout = timeout
        self._local = threading.local()
        self._ensured = False
        self._lock = threading.Lock()
        self._parse()
        # 建表（幂等）；连不上直接抛，让启动阶段就知道配置错了
        self._ensure()

    # ── 连接 ─────────────────────────────────────────────
    def _parse(self):
        raw = (self.dsn_raw or "").strip()
        if not raw:
            raise ValueError("MysqlBackend 需要 mysql://user:pw@host:3306/db")
        if "://" not in raw:
            raw = "mysql://" + raw
        try:
            d = _parse_dsn(raw)
            self._cfg = {
                "host": d.host or "127.0.0.1", "port": int(d.port or 3306),
                "user": d.user or "", "password": d.password or "",
                "database": d.database or "",
                "charset": (d.params or {}).get("charset", "utf8mb4"),
            }
            self.path = d.target                        # 脱敏串（不含密码），给 health 看
        except Exception:                               # noqa: BLE001 - 无 data_hub 时退化
            from urllib.parse import urlparse, unquote, parse_qs
            u = urlparse(raw)
            qs = parse_qs(u.query or "")
            self._cfg = {
                "host": u.hostname or "127.0.0.1", "port": int(u.port or 3306),
                "user": unquote(u.username or ""), "password": unquote(u.password or ""),
                "database": (u.path or "").lstrip("/"),
                "charset": (qs.get("charset") or ["utf8mb4"])[0],
            }
            self.path = "mysql://%s@%s:%s/%s" % (
                self._cfg["user"], self._cfg["host"], self._cfg["port"], self._cfg["database"])

    def _connect(self):
        try:
            import pymysql
            import pymysql.cursors
        except ImportError as e:                        # noqa: BLE001
            raise RuntimeError("MySQL 后端需要 pymysql：pip install pymysql") from e
        return pymysql.connect(
            **self._cfg,
            cursorclass=pymysql.cursors.DictCursor,
            autocommit=False, connect_timeout=self.timeout,
        )

    def _conn(self):
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.ping(reconnect=True)
                return conn
            except Exception:                           # noqa: BLE001
                try:
                    conn.close()
                except Exception:                       # noqa: BLE001
                    pass
                self._local.conn = None
        conn = self._connect()
        self._local.conn = conn
        return conn

    def _ensure(self) -> None:
        if self._ensured:
            return
        with self._lock:
            if self._ensured:
                return
            conn = self._conn()
            try:
                with conn.cursor() as cur:
                    for sql in _DDL:
                        cur.execute(sql)
                conn.commit()
                self._ensured = True
            finally:
                pass

    @staticmethod
    def _schema_kind(raw: Any) -> str:
        t = str(raw or "").lower()
        if any(x in t for x in ("text", "char", "clob", "json")):
            return "text"
        if any(x in t for x in ("int", "bool")):
            return "integer"
        if any(x in t for x in ("real", "double", "float", "decimal", "numeric")):
            return "number"
        return t.split("(", 1)[0].strip() or "unknown"

    def schema(self) -> Dict[str, Any]:
        """与 SqliteBackend.schema 同一口径；供 DualBackend 启动时硬比对。"""
        self._ensure()
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE, COLUMN_KEY, "
                    "IS_NULLABLE, ORDINAL_POSITION "
                    "FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() "
                    "AND TABLE_NAME IN ('docs','meta') "
                    "ORDER BY TABLE_NAME, ORDINAL_POSITION")
                rows = cur.fetchall() or []
        except Exception:                               # noqa: BLE001
            conn.rollback()
            raise
        tables: Dict[str, Any] = {}
        for r in rows:
            name = str(r["TABLE_NAME"])
            col = {
                "name": str(r["COLUMN_NAME"]),
                "type": self._schema_kind(r["DATA_TYPE"]),
                "nullable": (str(r["IS_NULLABLE"]).upper() == "YES"
                             and str(r["COLUMN_KEY"]).upper() != "PRI"),
            }
            entry = tables.setdefault(name, {"columns": [], "primary_key": []})
            entry["columns"].append(col)
            if str(r["COLUMN_KEY"]).upper() == "PRI":
                entry["primary_key"].append(str(r["COLUMN_NAME"]))
        return {"tables": tables}

    # ── 协议 ─────────────────────────────────────────────
    def put(self, ns: str, key: str, doc: Dict[str, Any]) -> None:
        body = json.dumps(doc, ensure_ascii=False, separators=(",", ":"))
        self._ensure()
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO docs(ns, `key`, doc) VALUES(%s, %s, %s) "
                    "ON DUPLICATE KEY UPDATE doc = VALUES(doc)",
                    (ns, key, body))
                cur.execute(
                    "INSERT INTO meta(k, v) VALUES('revision', '1') "
                    "ON DUPLICATE KEY UPDATE v = CAST(v AS UNSIGNED) + 1")
            conn.commit()
        except Exception:                               # noqa: BLE001
            conn.rollback()
            raise

    def get(self, ns: str, key: str) -> Optional[Dict[str, Any]]:
        self._ensure()
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT doc FROM docs WHERE ns=%s AND `key`=%s", (ns, key))
                row = cur.fetchone()
        except Exception:                               # noqa: BLE001
            conn.rollback()
            return None
        if not row:
            return None
        try:
            return json.loads(row["doc"])
        except ValueError:
            return None

    def list(self, ns: str, prefix: str = "") -> List[Dict[str, Any]]:
        self._ensure()
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                if prefix:
                    esc = (prefix.replace("\\", "\\\\").replace("%", "\\%")
                           .replace("_", "\\_"))
                    cur.execute(
                        "SELECT doc FROM docs WHERE ns=%s AND `key` LIKE %s ORDER BY `key`",
                        (ns, esc + "%"))
                else:
                    cur.execute(
                        "SELECT doc FROM docs WHERE ns=%s ORDER BY `key`", (ns,))
                rows = cur.fetchall()
        except Exception:                               # noqa: BLE001
            conn.rollback()
            return []
        out = []
        for r in rows:
            try:
                out.append(json.loads(r["doc"]))
            except ValueError:
                continue
        return out

    def namespaces(self) -> List[str]:
        self._ensure()
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT DISTINCT ns FROM docs ORDER BY ns")
                return [str(r["ns"]) for r in (cur.fetchall() or [])]
        except Exception:                               # noqa: BLE001
            conn.rollback()
            return []

    def items(self, ns: str) -> List[tuple]:
        """按 key 排序列出 ``(key, doc)``；双库 bootstrap 用。"""
        self._ensure()
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT `key`, doc FROM docs WHERE ns=%s ORDER BY `key`",
                    (ns,))
                rows = cur.fetchall() or []
        except Exception:                               # noqa: BLE001
            conn.rollback()
            return []
        out = []
        for r in rows:
            try:
                out.append((str(r["key"]), json.loads(r["doc"])))
            except ValueError:
                continue
        return out

    def delete(self, ns: str, key: str) -> bool:
        self._ensure()
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM docs WHERE ns=%s AND `key`=%s", (ns, key))
                n = int(cur.rowcount or 0)
                if n:
                    cur.execute(
                        "INSERT INTO meta(k, v) VALUES('revision', '1') "
                        "ON DUPLICATE KEY UPDATE v = CAST(v AS UNSIGNED) + 1")
            conn.commit()
            return bool(n)
        except Exception:                               # noqa: BLE001
            conn.rollback()
            raise

    def revision(self) -> int:
        self._ensure()
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT v FROM meta WHERE k='revision'")
                row = cur.fetchone()
        except Exception:                               # noqa: BLE001
            conn.rollback()
            return 0
        if not row:
            return 0
        try:
            return int(row["v"])
        except (TypeError, ValueError):
            return 0

    def health(self) -> Dict[str, Any]:
        rev = self.revision()
        self._ensure()
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) AS n FROM docs")
                n = int((cur.fetchone() or {}).get("n") or 0)
        except Exception:                               # noqa: BLE001
            conn.rollback()
            n = -1
        return {"backend": self.name, "path": self.path, "revision": rev,
                "rows": n}

    # ── 额外：项目表通用口（与 SqliteBackend 对应，看板子类用得到）──────
    def execute(self, sql: str, params=()) -> int:
        self._ensure()
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params or ()))
                n = int(cur.rowcount or 0)
            conn.commit()
            return n
        except Exception:                               # noqa: BLE001
            conn.rollback()
            raise

    def executemany(self, sql: str, rows=()) -> int:
        rows = list(rows or ())
        if not rows:
            return 0
        self._ensure()
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.executemany(sql, [tuple(r) for r in rows])
                n = int(cur.rowcount or 0)
            conn.commit()
            return n
        except Exception:                               # noqa: BLE001
            conn.rollback()
            raise

    def query(self, sql: str, params=()) -> List[Dict[str, Any]]:
        self._ensure()
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params or ()))
                return [dict(r) for r in (cur.fetchall() or [])]
        except Exception:                               # noqa: BLE001
            conn.rollback()
            return []

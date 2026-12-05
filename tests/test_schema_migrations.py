#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""同一个 state.db 里放多项目表：建表幂等 + 版本化迁移按项目隔离。"""
from async_dashboard.backends.sqlite import SqliteBackend

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS stock_rows ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT, v TEXT);"
)
MIGRATIONS = [
    (1, "ALTER TABLE stock_rows ADD COLUMN extra TEXT;"),
    {"version": 2, "sql": "CREATE INDEX IF NOT EXISTS idx_stock_v"
                          " ON stock_rows(v);"},
]


def test_schema_idempotent_and_migrations_once(tmp_path):
    be = SqliteBackend(str(tmp_path / "state.db"))
    assert be.ensure_schema("stock", SCHEMA, MIGRATIONS) == 2
    # 第二次启动：建表重跑，但迁移已记录，不再执行
    assert be.ensure_schema("stock", SCHEMA, MIGRATIONS) == 0

    cols = {r["name"] for r in be.query("PRAGMA table_info(stock_rows)")}
    assert {"id", "v", "extra"} <= cols

    done = be.query(
        "SELECT version FROM schema_migrations WHERE project='stock'"
        " ORDER BY version")
    assert [r["version"] for r in done] == [1, 2]


def test_projects_have_independent_versions(tmp_path):
    be = SqliteBackend(str(tmp_path / "state.db"))
    be.ensure_schema("stock", SCHEMA, MIGRATIONS)
    other = "CREATE TABLE IF NOT EXISTS precious_rows (id INTEGER PRIMARY KEY);"
    # 同名 version=1 在另一个项目下应再次应用
    assert be.ensure_schema("precious", other,
                            [(1, "ALTER TABLE precious_rows ADD COLUMN x TEXT;")]) == 1
    rows = be.query("SELECT project, version FROM schema_migrations"
                    " ORDER BY project, version")
    assert [(r["project"], r["version"]) for r in rows] == [
        ("precious", 1), ("stock", 1), ("stock", 2)]


def test_execute_and_query_roundtrip(tmp_path):
    be = SqliteBackend(str(tmp_path / "state.db"))
    assert be.execute("CREATE TABLE t (k TEXT, n INTEGER)") == -1
    assert be.execute("INSERT INTO t(k,n) VALUES(?,?)", ("a", 1)) == 1
    assert be.query("SELECT k,n FROM t") == [{"k": "a", "n": 1}]
    assert be.query("PRAGMA user_version")[0]["user_version"] == 0

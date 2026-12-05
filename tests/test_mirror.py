#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""状态库镜像：脏标记 → 桶备份 → 启动恢复。"""
import sqlite3

from async_dashboard.mirror import (MirrorSqliteBackend, StateMirror,
                                    restore_state_db)


def test_mirror_flushes_on_dirty(tmp_path):
    path = str(tmp_path / "state.db")
    backend = MirrorSqliteBackend(path)
    bucket = {}

    def put(key, data, ctype):
        bucket[key] = (data, ctype)

    mirror = StateMirror(backend, path, put, state_key="stock/state.db")

    backend.put("labels", "t1", {"title": "T1"})
    assert backend.dirty.is_set()
    assert mirror.flush() is True
    assert not backend.dirty.is_set()
    assert mirror.flush() is False
    data, ctype = bucket["stock/state.db"]
    assert ctype == "application/x-sqlite3"

    # 备份文件本身是完整 SQLite 库
    dump = str(tmp_path / "dump.db")
    with open(dump, "wb") as f:
        f.write(data)
    conn = sqlite3.connect(dump)
    try:
        assert conn.execute("SELECT doc FROM docs").fetchone() is not None
    finally:
        conn.close()


def test_mirror_tracks_project_schema_writes(tmp_path):
    path = str(tmp_path / "state.db")
    backend = MirrorSqliteBackend(path)
    calls = []
    mirror = StateMirror(backend, path,
                         lambda k, d, c: calls.append(k))
    assert mirror.flush() is False          # 还干净
    backend.ensure_schema("stock", "CREATE TABLE stock_x (id INTEGER);",
                          [(1, "ALTER TABLE stock_x ADD COLUMN y TEXT;")])
    assert backend.dirty.is_set()
    assert mirror.flush() is True
    assert len(calls) == 1


def test_restore_state_db(tmp_path):
    path = str(tmp_path / "state.db")
    backend = MirrorSqliteBackend(path)
    backend.put("labels", "t1", {"title": "restored"})
    bucket = {}

    def put(key, data, ctype):
        bucket[key] = data

    StateMirror(backend, path, put).flush(force=True)
    src = bucket["state.db"]

    assert restore_state_db(path, lambda k: src if k == "state.db" else None) is True
    again = MirrorSqliteBackend(path)
    assert again.get("labels", "t1")["title"] == "restored"
    assert restore_state_db(path, lambda k: None) is False

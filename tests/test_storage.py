#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""存储后端协议测试：三种实现同一套语义。"""
import pytest

from async_dashboard.storage import FileBackend, MemoryBackend, backend_from_spec


def _backends(tmp_path):
    return [
        MemoryBackend(),
        FileBackend(str(tmp_path / "dash.json")),
    ]


def test_put_get_list_delete(tmp_path):
    for be in _backends(tmp_path):
        be.put("labels", "b", {"id": "b", "n": 2})
        be.put("labels", "a", {"id": "a", "n": 1})
        assert be.get("labels", "a")["n"] == 1
        assert [d["id"] for d in be.list("labels")] == ["a", "b"]
        assert [d["id"] for d in be.list("labels", "a")] == ["a"]
        assert be.delete("labels", "a") is True
        assert be.get("labels", "a") is None
        assert be.delete("labels", "missing") is False


def test_revision_and_wait(tmp_path):
    for be in _backends(tmp_path):
        rev0 = be.revision()
        be.put("x", "1", {"v": 1})
        assert be.revision() > rev0
        assert be.wait(rev0, 0.01) > rev0
        assert be.wait(be.revision(), 0.05) == be.revision()


def test_file_backend_shared_between_instances(tmp_path):
    path = str(tmp_path / "dash.json")
    one = FileBackend(path)
    two = FileBackend(path)
    one.put("labels", "x", {"id": "x"})
    assert two.get("labels", "x") == {"id": "x"}
    two.delete("labels", "x")
    assert one.get("labels", "x") is None


def test_sqlite_backend(tmp_path):
    from async_dashboard.backends.sqlite import SqliteBackend
    be = SqliteBackend(str(tmp_path / "dash.db"))
    be.put("labels", "a", {"id": "a"})
    assert be.get("labels", "a") == {"id": "a"}
    assert be.delete("labels", "a")
    assert be.list("labels") == []


def test_backend_from_spec(tmp_path):
    assert isinstance(backend_from_spec(None), MemoryBackend)
    assert isinstance(backend_from_spec("memory"), MemoryBackend)
    assert isinstance(backend_from_spec("file:%s" % (tmp_path / "a.json")), FileBackend)
    from async_dashboard.backends.sqlite import SqliteBackend
    assert isinstance(backend_from_spec("sqlite:%s" % (tmp_path / "a.db")), SqliteBackend)


def test_docs_are_copies(tmp_path):
    for be in _backends(tmp_path):
        doc = {"id": "a", "nested": {"v": 1}}
        be.put("labels", "a", doc)
        doc["nested"]["v"] = 99
        assert be.get("labels", "a")["nested"]["v"] == 1
        got = be.get("labels", "a")
        got["nested"]["v"] = 42
        assert be.get("labels", "a")["nested"]["v"] == 1
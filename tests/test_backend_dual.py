# -*- coding: utf-8 -*-
"""SQLite + MySQL 双库存储：同写、主库读、启动硬检查。"""
from __future__ import annotations

import pytest

from async_dashboard import AsyncDashboard
from async_dashboard.backends.dual import DualBackend, DualBackendError
from async_dashboard.backends.sqlite import SqliteBackend
from async_dashboard.storage import MemoryBackend, backend_from_spec


def _dual(primary="a", **kw):
    a, b = MemoryBackend(), MemoryBackend()
    d = DualBackend({"a": a, "b": b}, primary=primary, **kw)
    return d, a, b


def test_dual_writes_both_and_reads_from_primary():
    d, a, b = _dual()
    d.put("ns", "k", {"v": 1})
    assert a.get("ns", "k") == {"v": 1}
    assert b.get("ns", "k") == {"v": 1}

    a.put("ns", "k", {"v": 2})
    b.put("ns", "k", {"v": 3})
    assert d.get("ns", "k") == {"v": 2}
    d.switch_primary("b")
    assert d.get("ns", "k") == {"v": 3}
    assert d.primary_name == "b"


def test_dual_merges_reads_and_falls_back_when_primary_missing():
    d, a, b = _dual()
    a.put("ns", "only-a", {"v": "a"})
    b.put("ns", "only-b", {"v": "b"})
    assert d.get("ns", "only-b") == {"v": "b"}
    assert {x["v"] for x in d.list("ns")} == {"a", "b"}
    assert d.list("ns", prefix="only-b") == [{"v": "b"}]
    assert d.namespaces() == ["ns"]


def test_dual_delete_removes_both_copies():
    d, a, b = _dual()
    d.put("ns", "k", {"v": 1})
    assert d.delete("ns", "k") is True
    assert a.get("ns", "k") is None
    assert b.get("ns", "k") is None


def test_dual_bootstrap_copies_primary_docs_to_other_db():
    src, dst = MemoryBackend(), MemoryBackend()
    src.put("ns", "k1", {"v": 1})
    src.put("ns", "k2", {"v": 2})
    d = DualBackend({"sqlite": src, "mysql": dst}, primary="sqlite",
                    bootstrap=True)
    assert dst.get("ns", "k1") == {"v": 1}
    assert dst.get("ns", "k2") == {"v": 2}
    assert d.bootstrap(overwrite=False)["skipped"] == 2


class BrokenBackend(MemoryBackend):
    name = "broken"

    def __init__(self):
        super().__init__()
        self.fail = False

    def put(self, ns, key, doc):
        if self.fail:
            raise RuntimeError("backend down")
        return super().put(ns, key, doc)


def test_startup_verify_fails_when_one_backend_is_broken():
    a, b = MemoryBackend(), BrokenBackend()
    b.fail = True
    with pytest.raises(DualBackendError, match="启动探测失败"):
        DualBackend({"a": a, "b": b}, primary="a")


def test_dashboard_startup_refuses_unverified_dual_backend():
    a, b = MemoryBackend(), BrokenBackend()
    b.fail = True
    d = DualBackend({"a": a, "b": b}, primary="a", verify=False)
    with pytest.raises(DualBackendError):
        AsyncDashboard(storage=d, machine="main")


def test_failed_second_write_rolls_back_first():
    a, b = MemoryBackend(), BrokenBackend()
    d = DualBackend({"a": a, "b": b}, primary="a")
    d.put("ns", "k", {"v": 1})
    b.fail = True
    with pytest.raises(DualBackendError, match="双库写入失败"):
        d.put("ns", "k", {"v": 2})
    assert a.get("ns", "k") == {"v": 1}


def test_dual_spec_requires_sqlite_and_mysql_pair():
    with pytest.raises(DualBackendError, match="必须是 JSON"):
        backend_from_spec("dual:not-json")
    with pytest.raises(DualBackendError, match="缺少 mysql"):
        backend_from_spec('dual:{"sqlite":"sqlite:/tmp/a.db"}')
    with pytest.raises(DualBackendError, match="SQLite 后端"):
        backend_from_spec(
            'dual:{"sqlite":"memory","mysql":"memory"}')


def test_main_role_requires_dual_storage(tmp_path, monkeypatch):
    monkeypatch.delenv("ASYNC_DASHBOARD_REQUIRE_DUAL", raising=False)
    with pytest.raises(DualBackendError, match="主站启动要求 SQLite \\+ MySQL"):
        AsyncDashboard(storage=MemoryBackend(), role="main")
    # 分布式节点仍用单库；只强制主站。
    AsyncDashboard(storage=MemoryBackend(), role="distributed",
                   server_id="node-a")
    # 测试/预览的显式豁免
    monkeypatch.setenv("ASYNC_DASHBOARD_REQUIRE_DUAL", "0")
    AsyncDashboard(storage=MemoryBackend(), role="main")


def test_dual_schema_mismatch_refuses_startup(tmp_path):
    class BadSchema(SqliteBackend):
        def schema(self):
            got = super().schema()
            got["tables"]["docs"]["columns"][0]["name"] = "renamed"
            return got

    a = SqliteBackend(str(tmp_path / "a.db"))
    b = BadSchema(str(tmp_path / "b.db"))
    with pytest.raises(DualBackendError, match="表结构不一致"):
        DualBackend({"a": a, "b": b}, primary="a")


def test_dual_schema_same_core_tables_passes(tmp_path):
    a = SqliteBackend(str(tmp_path / "a.db"))
    b = SqliteBackend(str(tmp_path / "b.db"))
    DualBackend({"a": a, "b": b}, primary="a")
    assert a.schema() == b.schema()

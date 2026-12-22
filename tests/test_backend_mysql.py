# -*- coding: utf-8 -*-
"""MySQL 看板后端的用例（没配 TEST_MYSQL_DASH_DSN 就 skip）。"""
from __future__ import annotations

import os

import pytest

DSN = os.environ.get("TEST_MYSQL_DASH_DSN", "").strip()
pytestmark = pytest.mark.skipif(not DSN, reason="未配置 TEST_MYSQL_DASH_DSN（跳过）")


@pytest.fixture(scope="module")
def be():
    from async_dashboard.storage import backend_from_spec
    return backend_from_spec(DSN)


def test_spec_routes_to_mysql(be):
    from async_dashboard.backends.mysql import MysqlBackend
    assert isinstance(be, MysqlBackend)


def test_protocol(be):
    ns = "pytest_ns"
    key = "k1"
    be.delete(ns, key)
    r0 = be.revision()
    be.put(ns, key, {"a": 1, "zh": "中文"})
    assert be.get(ns, key)["zh"] == "中文"
    assert be.revision() == r0 + 1
    be.put(ns, key + "2", {"a": 2})
    assert len(be.list(ns, "k")) >= 2
    assert be.delete(ns, key) is True
    assert be.get(ns, key) is None
    h = be.health()
    assert h["backend"] == "mysql" and h["revision"] >= r0

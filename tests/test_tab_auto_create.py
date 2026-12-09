#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""未知 tab 的「幽灵标签页」：自动建页必须留痕，可选严格模式直接拒。

覆盖：
* 默认行为不变：未知 tab 仍自动建标签页，但返回值/标签 meta/HTTP body 都标
  ``tab_auto_created``，服务端日志有 WARNING；
* 已知 tab：``tab_auto_created=False``，不动原标签；
* ``ASYNC_DASHBOARD_STRICT_TABS=1``：未知 tab 400，且不产生标签/包文档。
"""
import asyncio

import pytest

from async_dashboard import AsyncDashboard
from async_dashboard.bundles import BundleError
from async_dashboard.http import Request
from async_dashboard.model import Label
from async_dashboard.storage import MemoryBackend


def _dash(tmp_path):
    return AsyncDashboard(MemoryBackend(), role="main", server_id="main",
                          bundle_root=str(tmp_path))


def _label_rows(dash):
    return [d for d in dash.storage.list(dash.NS_LABEL)
            if str(d.get("id") or "") == "ghost_tab"]


def test_unknown_tab_auto_created_is_marked(tmp_path, caplog):
    d = _dash(tmp_path)
    with caplog.at_level("WARNING"):
        info = d.put_bundle("ghost_tab", b"<h1>x</h1>", title="  pro\x07be\n ")
    assert info["tab_auto_created"] is True
    rows = _label_rows(d)
    assert len(rows) == 1
    assert rows[0]["meta"].get("auto_created") is True
    assert rows[0]["title"] == "probe"          # 控制字符/多余空白被清洗
    assert any("[bundles] 自动新建标签页 tab=ghost_tab" in r.getMessage()
               for r in caplog.records)


def test_known_tab_not_marked(tmp_path):
    d = _dash(tmp_path)
    d.register_label(Label(id="ghost_tab", title="原标签"))
    info = d.put_bundle("ghost_tab", b"<h1>x</h1>", title="新标题")
    assert info["tab_auto_created"] is False
    rows = _label_rows(d)
    assert len(rows) == 1
    assert not rows[0]["meta"].get("auto_created")
    assert rows[0]["title"] == "原标签"


def test_strict_tabs_rejects_unknown(tmp_path, monkeypatch):
    monkeypatch.setenv("ASYNC_DASHBOARD_STRICT_TABS", "1")
    d = _dash(tmp_path)
    with pytest.raises(BundleError) as ei:
        d.put_bundle("ghost_tab", b"<h1>x</h1>", title="probe")
    assert "tab 不存在" in str(ei.value)
    assert not _label_rows(d)
    assert not d.bundles.has("ghost_tab")


def test_strict_tabs_allows_known(tmp_path, monkeypatch):
    monkeypatch.setenv("ASYNC_DASHBOARD_STRICT_TABS", "1")
    d = _dash(tmp_path)
    d.register_label(Label(id="ghost_tab", title="原标签"))
    info = d.put_bundle("ghost_tab", b"<h1>x</h1>")
    assert info["tab_auto_created"] is False


def test_api_body_reports_auto_created(tmp_path):
    d = _dash(tmp_path)
    api = d.api()
    req = Request(method="POST", path="/api/v1/bundles/ghost_tab",
                  query={}, headers={"content-type": "text/html"},
                  body=b"<h1>x</h1>", remote="127.0.0.1")
    resp = asyncio.run(api._bundles(req))
    assert resp.status == 200
    body = __import__("json").loads(resp.body.decode("utf-8"))
    assert body["ok"] is True
    assert body["tab_auto_created"] is True
    assert body["bundle"]["tab_auto_created"] is True


def test_api_strict_tabs_returns_400(tmp_path, monkeypatch):
    monkeypatch.setenv("ASYNC_DASHBOARD_STRICT_TABS", "1")
    d = _dash(tmp_path)
    api = d.api()
    req = Request(method="POST", path="/api/v1/bundles/ghost_tab",
                  query={}, headers={"content-type": "text/html"},
                  body=b"<h1>x</h1>", remote="127.0.0.1")
    resp = asyncio.run(api._bundles(req))
    assert resp.status == 400
    body = __import__("json").loads(resp.body.decode("utf-8"))
    assert body["ok"] is False
    assert "tab 不存在" in body["error"]
    assert not _label_rows(d)

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""未知 tab 的「幽灵标签页」：自动建页必须留痕（不加任何限制，一律自动建）。

覆盖：
* 未知 tab 自动建标签页，返回值/标签 meta/HTTP body 都标 ``tab_auto_created``，
  服务端日志有 WARNING；
* 已知 tab：``tab_auto_created=False``，不动原标签。
"""
import asyncio

from async_dashboard import AsyncDashboard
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

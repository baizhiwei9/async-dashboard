#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""删网页包要连空标签一起撤掉。

原来的坑：`DELETE /api/v1/bundles/<tab>` 只删了内容（bundles.delete），
labels 里的那一行和 panels 里的窗口行都还在 → 标签栏留一个点开是空白的 tab，
再删一次还是 `deleted:false`。这里把「删内容 + 删窗口 + 撤空标签」串起来测。
"""
from async_dashboard import AsyncDashboard
from async_dashboard.storage import MemoryBackend

PAGE = b"<html><body><h1>x</h1></body></html>"
PNG = b"\x89PNG\r\n\x1a\n"


def _dash():
    return AsyncDashboard(MemoryBackend(), role="main", server_id="main")


def test_delete_k2_removes_empty_tab():
    d = _dash()
    d.put_bundle("p_demo", PAGE, title="日报", panel="demo__report")
    assert [t["id"] for t in d.tabs()] == ["p_demo"]
    got = d.delete_bundle("p_demo", "demo__report")
    assert got["deleted"] is True and got["label_removed"] is True
    assert got["panels_left"] == 0
    assert "p_demo" not in [t["id"] for t in d.tabs()]


def test_delete_one_k2_keeps_tab_and_other_panel():
    d = _dash()
    d.put_bundle("p_demo", PAGE, title="日报", panel="a__report")
    d.put_bundle("p_demo", PAGE, title="日报", panel="b__report")
    got = d.delete_bundle("p_demo", "a__report")
    assert got["deleted"] is True and got["label_removed"] is False
    assert got["panels_left"] == 1
    ids = [p["id"] for p in d.panels_of("p_demo")]
    assert ids == ["b__report"]
    assert "p_demo" in [t["id"] for t in d.tabs()]


def test_delete_bundle_keeps_tab_when_images_left():
    d = _dash()
    d.put_bundle("p_demo", PAGE, title="日报", panel="demo__report")
    d.put_images("p_demo", [("a.png", PNG)], title="日报")
    got = d.delete_bundle("p_demo", "demo__report")
    assert got["label_removed"] is False and got["images_left"] >= 1
    assert "p_demo" in [t["id"] for t in d.tabs()]


def test_delete_whole_tab_drops_all_panels():
    d = _dash()
    d.put_bundle("p_demo", PAGE, title="日报", panel="a__report")
    d.put_bundle("p_demo", PAGE, title="日报", panel="b__report")
    got = d.delete_bundle("p_demo")          # 不给 K2 = 整页删
    assert got["label_removed"] is True and got["panels_left"] == 0
    assert "p_demo" not in [t["id"] for t in d.tabs()]


def test_delete_missing_tab_is_idempotent():
    d = _dash()
    got = d.delete_bundle("nope", "x__report")
    assert got["ok"] is True and got["deleted"] is False and got["label_removed"] is False

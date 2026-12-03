#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""打不开的窗口不上页面；同一个标签只留最近的一版。

守三件事：
1. 推空壳 HTML / 纯 JSON 错误页直接在入库时失败（推送端能看到 400）；
2. 渲染时同一标题 + 同一来源（日期/hash 归一）的窗口只留数据时间最新的一个；
3. 窗口背后的文件没了（图片过期清理等）就不显示；整个标签都打不开就整条隐藏。
"""
import pytest

from async_dashboard import AsyncDashboard
from async_dashboard.bundles import BundleError
from async_dashboard.render import render_dashboard
from async_dashboard.storage import MemoryBackend


def _dash():
    return AsyncDashboard(storage=MemoryBackend(), role="main", server_id="main",
                          machine="center")


def _state(tabs):
    return {"name": "t", "title": "过滤测试", "role": "main", "server_id": "main",
            "scope": "all", "revision": 1, "generated_at": "2026-12-03 10:00:00",
            "tabs": tabs}


# ── 1. 推送时拒绝打不开的入口页 ──────────────────────────────
def test_put_bundle_rejects_empty_shell():
    with pytest.raises(BundleError):
        _dash().put_bundle("bad", b"<html><head><title>x</title></head>"
                                  b"<body>   </body></html>")


def test_put_bundle_rejects_json_error_document():
    with pytest.raises(BundleError):
        _dash().put_bundle("bad", b'{"ok": false, "error": "503 upstream"}')


def test_put_bundle_accepts_image_only_page():
    info = _dash().put_bundle("ok", b"<html><body><img src='a.png'></body></html>")
    assert info["tab"] == "ok"


# ── 2. 渲染时同名窗口只留最近一版 ────────────────────────────
def test_render_keeps_latest_of_same_daily_panel():
    def img(pid, day):
        return {"id": pid, "label_id": "tank", "title": "坦克资金流向",
                "kind": "image", "source": "/files/bundles/tank/%s.png" % day,
                "order": 1, "server_id": "main",
                "meta": {"data_time": day, "image_tab": "tank",
                         "image": "%s.png" % day}}
    tab = {"id": "tank", "title": "坦克", "order": 1, "server_id": "main",
           "machine": "main",
           "panels": [img("img__tank__sankey_flow_2026-11-17", "2026-11-17"),
                      img("img__tank__sankey_flow_2026-11-19", "2026-11-19")]}
    html = render_dashboard(_state([tab]))
    assert "2026-11-19.png" in html
    assert "2026-11-17.png" not in html


def test_render_keeps_different_panels():
    def img(pid, name, day):
        return {"id": pid, "label_id": "m", "title": "市场", "kind": "image",
                "source": "/files/bundles/m/%s" % name, "order": 1,
                "server_id": "main",
                "meta": {"data_time": day, "image_tab": "m", "image": name}}
    panels = [img("img__m__nav_2026-11-19", "nav.png", "2026-11-19"),
              img("img__m__stats_2026-11-19", "stats.png", "2026-11-19")]
    html = render_dashboard(_state([
        {"id": "m", "title": "市场", "order": 1, "server_id": "main",
         "machine": "main", "panels": panels}]))
    assert "nav.png" in html and "stats.png" in html


# ── 3. 文件没了就不显示；整条标签都空就隐藏 ─────────────────
def test_displayable_state_hides_missing_image_and_empty_tab():
    d = _dash()
    got = d.put_images("gone", [("chart.png", b"\x89PNG fake")])
    pid = got["panels"][0]["id"]
    assert d.panel_displayable(got["panels"][0]) is True
    d.delete_image("gone", "chart.png")
    row = d.storage.get(d.NS_PANEL, d.panel_key("gone", pid))
    assert d.panel_displayable(row) is False
    state = d.displayable_state(d.state("all"))
    assert all(t["id"] != "gone" for t in state["tabs"])


def test_displayable_state_keeps_working_bundle():
    d = _dash()
    d.put_bundle("rep", "<html><body><h1>日报</h1></body></html>".encode("utf-8"))
    state = d.displayable_state(d.state("all"))
    assert any(t["id"] == "rep" for t in state["tabs"])

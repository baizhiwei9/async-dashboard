#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""网页包落库恢复、assets/private 兼容、按机器分组的多级 tab、bundle 同步。"""
import asyncio
import io
import os
import re
import shutil
import zipfile

from async_dashboard import AsyncDashboard
from async_dashboard.http import Request
from async_dashboard.render import render_dashboard
from async_dashboard.storage import MemoryBackend

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


def _zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


def _dash(tmp_path, **kw):
    kw.setdefault("role", "main")
    kw.setdefault("server_id", "main")
    return AsyncDashboard(MemoryBackend(), bundle_root=str(tmp_path), **kw)


def _get(api, path):
    req = Request(method="GET", path=path, query={}, headers={}, body=b"",
                  remote="127.0.0.1")
    return asyncio.run(api.handle(req))


def _state(tabs, machine="main-m"):
    return {"name": "t", "title": "多级看板", "role": "main", "server_id": "main",
            "machine": machine, "scope": "all", "revision": 1,
            "generated_at": "2026-12-03 10:00:00", "tabs": tabs}


# ── 解包目录丢了，从库里的 zip_b64 恢复 ──
def test_bundle_restored_from_storage_after_dir_lost(tmp_path):
    d = _dash(tmp_path)
    d.put_bundle("tab1", _zip({"index.html": "<h1>hi</h1>", "a.css": "x"}))
    full, err = d.bundle_file("tab1", "index.html")
    assert not err and os.path.isfile(full)
    assert d.bundles.restore("tab1") is False       # 磁盘还是这一版，不用恢复

    shutil.rmtree(str(tmp_path / "tab1"))
    full, err = d.bundle_file("tab1", "index.html")
    assert not err and os.path.isfile(full)
    with open(full, encoding="utf-8") as f:
        assert "hi" in f.read()


# ── /assets/private/<task_key>/<file>：老页面根-相对引图 ──
def test_assets_private_route_serves_bundle_asset(tmp_path):
    d = _dash(tmp_path)
    d.put_bundle("house_watch_chart", _zip({
        "index.html": "<img src='/assets/private/house_watch_chart/house_watch_latest-2.png'>",
        "assets/private/house_watch_chart/house_watch_latest-2.png": PNG,
    }))
    got = _get(d.api(), "/assets/private/house_watch_chart/house_watch_latest-2.png")
    assert got.status == 200 and got.body == PNG


def test_assets_private_finds_k2_window(tmp_path):
    d = _dash(tmp_path)
    d.put_bundle("stock", _zip({"index.html": "<h1>vol</h1>"}), panel="hs300_vol")
    d.put_bundle("stock", _zip({"index.html": "<h1>pos</h1>", "chart.png": PNG}),
                 panel="hs300_pos")
    got = _get(d.api(), "/assets/private/stock/chart.png")
    assert got.status == 200 and got.body == PNG


def test_bundle_relative_asset_private_fallback(tmp_path):
    """页面相对引用 assets/private/<别的task>/<file>：回落到那个 task 的目录。"""
    d = _dash(tmp_path)
    d.put_bundle("house_watch_chart", _zip({
        "index.html": "<h1>assets</h1>",
        "assets/private/house_watch_chart/chart.png": PNG,
    }))
    d.put_bundle("portfolio_page", _zip({
        "index.html": "<img src='assets/private/house_watch_chart/chart.png'>",
    }))
    got = _get(d.api(),
               "/files/bundles/portfolio_page/assets/private/house_watch_chart/chart.png")
    assert got.status == 200 and got.body == PNG


# ── 上传归到「谁在写」的机器名下 ──
def test_upload_records_writer_machine(tmp_path):
    d = _dash(tmp_path, token="tkn")
    api = d.api()
    req = Request(method="POST", path="/api/v1/bundles/stock",
                  query={"panel": "k2"},
                  headers={"x-dashboard-token": "tkn",
                           "x-dashboard-server": "nas-1",
                           "content-type": "application/zip"},
                  body=_zip({"index.html": "x"}), remote="10.0.0.9")
    got = asyncio.run(api.handle(req))
    assert got.status == 200, got.body
    tab = [t for t in d.state("all")["tabs"] if t["id"] == "stock"][0]
    assert tab["machine"] == "nas-1"
    panel = [p for p in tab["panels"] if p["id"] == "k2"][0]
    assert panel["machine"] == "nas-1"


# ── 渲染：按机器分组，本机在前；机器名不进 DOM 属性 ──
def test_render_groups_by_machine_local_first():
    html = render_dashboard(_state([
        {"id": "remote1", "title": "远程页", "order": 1, "machine": "nas-m",
         "server_id": "", "panels": []},
        {"id": "local1", "title": "本机页", "order": 1, "machine": "main-m",
         "server_id": "", "panels": []},
    ]))
    assert 'nav class="machines"' in html
    assert html.index("本机页") < html.index("远程页")
    assert 'data-machine="nas-m"' not in html and 'data-machine="main-m"' not in html
    assert 'data-machine="m0"' in html and 'data-machine="m1"' in html
    assert "本机" in html and "nas-m" in html          # 分组标签给人看


# ── 渲染：来自别人的网页标 src: 机器名，本机页面不标 ──
def test_render_marks_remote_page_with_src_machine():
    html = render_dashboard(_state([
        {"id": "remote1", "title": "远程页", "order": 1, "machine": "nas-m",
         "server_id": "", "panels": []},
        {"id": "local1", "title": "本机页", "order": 1, "machine": "main-m",
         "server_id": "", "panels": []},
    ]))
    secs = dict(re.findall(
        r'<section class="tab[^"]*" data-tab="([^"]+)"[^>]*>(.*?)</section>',
        html, re.S))
    assert "src: nas-m" in secs["remote1"]
    assert "src:" not in secs["local1"]


def test_render_marks_foreign_panel_inside_local_tab():
    """本机 tab 里混进别的机器的窗口：窗口头单独标 src，tab 自己不标。"""
    html = render_dashboard(_state([
        {"id": "local1", "title": "本机页", "order": 1, "machine": "main-m",
         "server_id": "", "panels": [
             {"id": "p1", "title": "外来窗口", "kind": "html",
              "content": "<b>x</b>", "machine": "nas-m"},
         ]},
    ]))
    assert "src: nas-m" in html


# ── 渲染：同一个 tab 下多个 K2 窗口 → 二级子标签 ──
def test_render_k2_subtabs():
    html = render_dashboard(_state([
        {"id": "stock", "title": "股票", "order": 1, "machine": "main-m",
         "server_id": "", "panels": [
             {"id": "hs300_vol", "title": "波动率曲面", "kind": "htmlzip",
              "source": "/files/bundles/stock/hs300_vol/index.html",
              "meta": {"bundle": "stock"}, "machine": "main-m"},
             {"id": "hs300_pos", "title": "持仓分布", "kind": "htmlzip",
              "source": "/files/bundles/stock/hs300_pos/index.html",
              "meta": {"bundle": "stock"}, "machine": "main-m"},
         ]},
    ]))
    assert 'nav class="subtabs"' in html
    assert 'data-sub="hs300_vol"' in html and 'data-sub="hs300_pos"' in html
    assert "波动率曲面" in html and "持仓分布" in html


# ── 同步：本机网页包推主站，同一 sha 不重复推 ──
class _FakeClient:
    def __init__(self):
        self.calls = []

    def push_bundle_sync(self, tab, data, *, entry="index.html", title="",
                         panel="", retention_days=0, data_time=""):
        self.calls.append({"tab": tab, "key2": panel, "size": len(data),
                           "retention": retention_days})
        return {"ok": True}


def test_sync_bundles_once_dedups_by_sha(tmp_path):
    d = _dash(tmp_path, role="distributed", server_id="nas", machine="nas")
    d.put_bundle("stock", _zip({"index.html": "<h1>a</h1>"}), panel="hs300_vol")
    fake = _FakeClient()
    d.client = fake
    first = d.sync_bundles_once()
    assert first["pushed"] == 1 and first["failed"] == 0
    assert fake.calls[0]["tab"] == "stock" and fake.calls[0]["key2"] == "hs300_vol"
    second = d.sync_bundles_once()
    assert second["pushed"] == 0 and second["skipped_count"] == 1
    assert len(fake.calls) == 1

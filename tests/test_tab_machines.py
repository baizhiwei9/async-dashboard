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


# ── 渲染：按资产类型分组，机器降为类型内的来源车道；本机来源在前 ──
def test_render_groups_by_type_with_source_lanes_local_first():
    html = render_dashboard(_state([
        {"id": "remote1", "title": "远程页", "order": 1, "machine": "nas-m",
         "server_id": "", "panels": []},
        {"id": "local1", "title": "本机页", "order": 1, "machine": "main-m",
         "server_id": "", "panels": []},
    ]))
    assert 'nav class="types"' in html
    assert 'data-type="misc"' in html
    assert 'data-source="main-m"' in html and 'data-source="nas-m"' in html
    assert html.index('data-source="main-m"') < html.index('data-source="nas-m"')
    assert "来源 本机" in html and "来源 nas-m" in html
    assert 'data-machine=' not in html          # 不再按机器切页


# ── 渲染：类型优先，同一类型的多台机器收在一个大类里 ──
def test_render_type_first_merges_machines_and_separates_factor():
    tabs = [
        {"id": "p_stock", "title": "股票", "machine": "main-m",
         "server_id": "", "meta": {"section": "stock", "tasks": ["longxia"]},
         "panels": [
             {"id": "longxia__report", "title": "龙虾日报", "kind": "htmlzip",
              "source": "/files/bundles/p_stock/longxia/index.html",
              "machine": "main-m", "meta": {"task": "longxia",
                                            "data_time": "2026-12-03 16:33"}},
         ]},
        {"id": "p_stock@nas-m", "title": "股票", "machine": "nas-m",
         "server_id": "", "meta": {"section": "stock"},
         "panels": [
             {"id": "hs300_vol__report", "title": "波动率曲面", "kind": "htmlzip",
              "source": "/files/bundles/p_stock/hs300/index.html",
              "machine": "nas-m", "meta": {"data_time": "2026-12-03 15:00"}},
         ]},
        {"id": "p_factor", "title": "因子", "machine": "main-m",
         "server_id": "", "meta": {"section": "factor"},
         "panels": [
             {"id": "structural_factor__report", "title": "结构因子",
              "kind": "htmlzip", "source": "/files/bundles/p_factor/sf/index.html",
              "machine": "main-m", "meta": {"task": "structural_factor",
                                            "data_time": "2026-12-03 18:00"}},
         ]},
    ]
    html = render_dashboard(_state(tabs))
    stock = re.search(r'<section class="type[^"]*" data-type="stock".*?</section>',
                      html, re.S).group(0)
    alloc = re.search(r'<section class="type[^"]*" data-type="allocation".*?</section>',
                      html, re.S).group(0)
    factor = re.search(r'<section class="type[^"]*" data-type="factor".*?</section>',
                       html, re.S).group(0)
    # 选股（longxia）归「资产配置」，指数（波动率曲面）留在「股票」；两条来源
    # 车道分别在自己的大类里，机器只作为类型内的来源。
    assert 'data-source="main-m"' in alloc and "龙虾日报" in alloc
    assert 'data-source="nas-m"' in stock and "波动率曲面" in stock
    assert "龙虾日报" not in stock
    # 结构因子归到因子大类，不在股票里
    assert "结构因子" in factor and "结构因子" not in stock


# ── 渲染：每个来源有各自的日期下拉，可以独立选日期 ──
def test_render_source_specific_date_selectors():
    from datetime import timedelta
    from async_dashboard.render import _cst_today
    today = _cst_today()
    d0 = today.strftime("%Y%m%d")
    iso = today.strftime("%Y-%m-%d")
    y0 = (today - timedelta(days=1)).strftime("%Y%m%d")
    tabs = [{"id": "p_stock", "title": "股票", "machine": "main-m",
             "server_id": "", "meta": {"section": "stock", "tasks": ["a", "b"]},
             "panels": [
                 {"id": "a__report__%s" % y0, "title": "本机 A", "kind": "htmlzip",
                  "source": "/files/bundles/p_stock/a/index.html",
                  "machine": "main-m", "meta": {"task": "a"}},
                 {"id": "a__report__%s" % d0, "title": "本机 A", "kind": "htmlzip",
                  "source": "/files/bundles/p_stock/a/index.html",
                  "machine": "main-m", "meta": {"task": "a"}},
                 {"id": "b__report", "title": "远端 B", "kind": "htmlzip",
                  "source": "/files/bundles/p_stock/b/index.html",
                  "machine": "nas-m", "meta": {"task": "b",
                                               "data_time": iso + " 15:00"}},
             ]}]
    html = render_dashboard(_state(tabs))
    assert html.count('class="datesel"') == 2          # 本机一个、NAS 一个
    assert 'data-source="main-m"' in html and 'data-source="nas-m"' in html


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


def test_sync_bundles_once_marks_foreign_origin_doc_synced(tmp_path):
    """外机 origin 的遗留包也要写回 synced_sha，否则会每轮重复推送。"""
    d = _dash(tmp_path, role="distributed", server_id="coze", machine="coze")
    d.put_bundle("p_realestate", _zip({"index.html": "<h1>legacy</h1>"}),
                 panel="house_page__report__20261207", machine="NAS")
    key = "NAS/p_realestate/house_page__report__20261207"
    doc = d.storage.get(d.NS_BUNDLE, key)
    assert doc and doc.get("server_id") == "coze"
    assert not doc.get("synced_sha")

    fake = _FakeClient()
    d.client = fake
    first = d.sync_bundles_once()
    assert first["pushed"] == 1 and first["failed"] == 0
    doc = d.storage.get(d.NS_BUNDLE, key)
    assert doc["synced_sha"] == doc["sha256"]

    second = d.sync_bundles_once()
    assert second["pushed"] == 0 and second["skipped_count"] == 1
    assert len(fake.calls) == 1


def test_intraday_tab_type():
    """盘中雷达用裸 TAB_ID="intraday"；顶层要有「盘中」，面板按 section 归位。"""
    from async_dashboard.render import TYPE_ORDER, TYPE_TITLES, _tab_type, _panel_type
    assert TYPE_TITLES["intraday"] == "盘中"
    assert TYPE_ORDER[0] == "intraday"
    assert _tab_type({"id": "intraday"}) == "intraday"
    assert _tab_type({"id": "p_intraday"}) == "intraday"
    assert _panel_type({"title": "盘中股票", "meta": {"section": "intraday"}},
                       {"id": "intraday"}) == "intraday"

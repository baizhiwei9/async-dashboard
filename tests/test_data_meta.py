#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""页面必带「数据源 ｜ 数据日期」：注入、meta 留档、参数贯通。

为什么单独测：页面上没有日期，看板就成了"不知道哪天的数据"，出了问题连回溯
起点都没有。所以上传入口统一注入，且 meta 里留一份（按面板可查）。
"""
from async_dashboard import AsyncDashboard
from async_dashboard.bundles import inject_data_meta
from async_dashboard.storage import MemoryBackend


def _dash(**kw):
    kw.setdefault("role", "main")
    kw.setdefault("server_id", "main")
    return AsyncDashboard(MemoryBackend(), **kw)


PAGE = b"<html><body><h1>report</h1></body></html>"


def test_inject_after_body_and_idempotent():
    got = inject_data_meta(PAGE, "DataHub", "2026-12-03").decode()
    assert "数据源：DataHub" in got and "数据日期：2026-12-03" in got
    assert got.index("ad-data-meta") > got.index("<body")
    again = inject_data_meta(got.encode(), "DataHub", "2026-12-03")
    assert again.decode().count("ad-data-meta") == 1          # 不重复注入


def test_inject_only_one_field():
    got = inject_data_meta(PAGE, "", "2026-12-03").decode()
    assert "数据日期：2026-12-03" in got and "数据源" not in got
    assert inject_data_meta(PAGE, "", "") == PAGE              # 都没给就原样返回


def test_put_bundle_injects_and_records_meta():
    d = _dash()
    info = d.put_bundle("p_demo", PAGE, title="日报", panel="demo__report",
                        source="DataHub", data_date="2026-12-03")
    assert info.get("source") == "DataHub" and info.get("data_date") == "2026-12-03"
    stored = d.bundles.info("p_demo", "demo__report")
    assert stored["source"] == "DataHub" and stored["data_date"] == "2026-12-03"
    data = d.bundles.data("p_demo", "demo__report")
    assert "数据源：DataHub" in data.decode() and "数据日期：2026-12-03" in data.decode()


def test_panel_meta_keeps_source_and_date():
    d = _dash()
    d.put_bundle("p_demo", PAGE, title="日报", panel="demo__report",
                 source="Tushare", data_date="2026-12-02")
    panels = d.panels_of("p_demo")
    panel = [p for p in panels if p.get("id") == "demo__report"][0]
    assert panel["meta"]["source"] == "Tushare"
    assert panel["meta"]["data_date"] == "2026-12-02"


def test_client_sends_source_and_date(monkeypatch):
    from async_dashboard.client import DashboardClient
    seen = {}

    class Fake(DashboardClient):
        def _request_raw(self, path, body, kind=""):
            seen["path"] = path
            return {"ok": True}

    c = Fake("http://127.0.0.1:9", "t")
    c.push_bundle_sync("p_demo", PAGE, panel="demo__report",
                       source="DataHub", data_date="2026-12-03")
    assert "source=DataHub" in seen["path"] and "data_date=2026-12-03" in seen["path"]

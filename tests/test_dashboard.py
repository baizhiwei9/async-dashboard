#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AsyncDashboard 核心：消息写入、标签过滤、事实行兼容、同步。"""
import json

from async_dashboard import AsyncDashboard, Label, Message, Panel
from async_dashboard.storage import MemoryBackend


def make_dash(role="main", server_id="main", upstream="", token="", machine=""):
    return AsyncDashboard(MemoryBackend(), role=role, server_id=server_id,
                          upstream=upstream, token=token, machine=machine,
                          title="测试看板")


def test_message_replace_append_upsert():
    d = make_dash()
    msg = Message(tab_id="overview", tab_title="总览", mode="replace", panels=[
        Panel(id="a", label_id="overview", kind="html", content="<b>A</b>"),
        Panel(id="b", label_id="overview", kind="iframe", source="/x.html"),
    ])
    got = d.write_message(msg)
    assert got["added"] == 2 and got["total"] == 2
    tab = d.tab("overview")
    assert [p["id"] for p in tab["panels"]] == ["a", "b"]

    # append：新增 c，保留 a/b
    got = d.write_message(Message(tab_id="overview", mode="append", panels=[
        Panel(id="c", label_id="overview", kind="legend",
              content=json.dumps([{"label": "风险", "color": "#f00"}]))]))
    assert got["added"] == 1 and got["total"] == 3

    # upsert：改 a，不传 b/c 仍然保留
    d.write_message(Message(tab_id="overview", mode="upsert", panels=[
        Panel(id="a", label_id="overview", kind="html", content="<b>A2</b>")]))
    tab = d.tab("overview")
    assert any("A2" in p["content"] for p in tab["panels"] if p["id"] == "a")
    assert {p["id"] for p in tab["panels"]} == {"a", "b", "c"}

    # replace：只剩 d
    got = d.write_message(Message(tab_id="overview", mode="replace", panels=[
        Panel(id="d", label_id="overview", kind="image", source="/d.png")]))
    assert got["total"] == 1
    assert [p["id"] for p in d.tab("overview")["panels"]] == ["d"]


def test_tab_order_and_template():
    d = make_dash()
    d.write_message(Message(tab_id="b", tab_title="B", order=20, panels=[]))
    d.write_message(Message(tab_id="a", tab_title="A", order=10, panels=[],
                             template="<div>范本 {{x}}</div>"))
    assert [t["id"] for t in d.tabs()] == ["a", "b"]
    assert d.tab("a")["meta"]["template"].startswith("<div>")


def test_scope_filtering():
    d = make_dash(role="distributed", server_id="nas")
    d.write_message(Message(tab_id="local", server_id="nas", panels=[
        Panel(id="p", label_id="local", kind="html", content="local")]))
    d.write_message(Message(tab_id="other", server_id="cloud", panels=[]))
    d.register_label(Label(id="global", title="全局"))
    assert {t["id"] for t in d.tabs("nas")} == {"local", "global"}
    assert {t["id"] for t in d.tabs("all")} == {"local", "other", "global"}


def test_publish_pr237_payload():
    d = make_dash()
    payload = {"domain": "clearance_cycle", "source": "case/clearance_cycle", "rows": [
        {"date": "2026-12-02", "metric": "scale.total", "entity": "510300.SH",
         "value_num": 123.4},
        {"date": "2026-12-02", "metric": "missing.one", "entity": "_", "value_text": "NA",
         "quality": "missing"},
        {"date": "", "metric": "bad", "value_num": 1},
    ]}
    got = d.publish_payload(payload)
    assert got["written"] == 2
    rows = d.facts()
    assert len(rows) == 2
    assert {r["metric"] for r in rows} == {"scale.total", "missing.one"}
    assert [r["entity"] for r in rows if r["metric"] == "scale.total"] == ["510300.SH"]


def test_publish_native_facts_and_dedup():
    d = make_dash()
    d.publish_payload({"server": "nas", "facts": [
        {"date": "2026-12-02", "domain": "task", "metric": "m", "entity": "e",
         "value_num": 1},
        {"date": "2026-12-02", "domain": "task", "metric": "m", "entity": "e",
         "value_num": 2},
    ]})
    rows = d.facts()
    assert len(rows) == 1 and rows[0]["value_num"] == 2


def test_sync_bundle_and_ingest():
    main = make_dash()
    dist = make_dash(role="distributed", server_id="nas")
    dist.write_message(Message(tab_id="nas_tab", tab_title="NAS", server_id="nas",
                               panels=[Panel(id="p", label_id="nas_tab", kind="html",
                                             content="hi")]))
    dist.publish_payload({"domain": "nas", "rows": [
        {"date": "2026-12-02", "metric": "m", "value_num": 3}]})
    bundle = dist.sync_bundle()
    assert bundle["server"]["id"] == "nas"
    counts = main.ingest_sync(bundle, "nas")
    assert counts["labels"] == 1
    assert counts["panels"] == 1
    assert counts["facts"] == 1
    assert main.tab("nas_tab") is not None
    assert main.facts(server="nas")


def test_sync_bundle_includes_global_labels_and_machine():
    """put_bundle/register_label 建的是全局标签（server_id 为空），同步时不能漏。"""
    d = make_dash(role="distributed", server_id="nas", machine="nas-box")
    d.register_label(Label(id="p_sec", title="板块"))
    bundle = d.sync_bundle()
    assert bundle["server"]["machine"] == "nas-box"
    assert [x["id"] for x in bundle["labels"]] == ["p_sec"]


def test_ingest_sync_marks_remote_machine_for_page_badges():
    main = make_dash(machine="host-box")
    dist = make_dash(role="distributed", server_id="nas", machine="nas-box")
    dist.write_message(Message(tab_id="nas_tab", tab_title="NAS", server_id="nas",
                               panels=[Panel(id="p", label_id="nas_tab",
                                             kind="html", content="hi")]))
    main.ingest_sync(dist.sync_bundle(), "nas")
    assert main.tab("nas_tab")["machine"] == "nas-box"
    assert main.panels_of("nas_tab")[0]["machine"] == "nas-box"
    # 主站渲染给自己看时，外地网页要标来源机器
    assert "src: nas-box" in main.render("all")


def test_ingest_sync_old_payload_falls_back_to_server_id():
    main = make_dash(machine="host-box")
    dist = make_dash(role="distributed", server_id="nas", machine="nas-box")
    dist.register_label(Label(id="p_sec", title="板块"))
    bundle = dist.sync_bundle()
    # 模拟旧客户端：整包里没有来源机器名
    bundle["server"].pop("machine")
    for row in bundle["labels"]:
        row.pop("machine", None)
    main.ingest_sync(bundle, "nas")
    assert main.tab("p_sec")["machine"] == "nas"


class _PageClient:
    def __init__(self):
        self.bundles = []

    def sync_bundle_sync(self, bundle):
        self.bundles.append(bundle)
        return {"ok": True}


def test_sync_pages_once_skips_unchanged_structure():
    d = make_dash(role="distributed", server_id="nas", machine="nas-box")
    d.register_label(Label(id="p_sec", title="板块"))
    fake = _PageClient()
    d.client = fake
    first = d.sync_pages_once()
    assert first["ok"] and first["labels"] == 1 and len(fake.bundles) == 1
    again = d.sync_pages_once()
    assert again["skipped"] == "unchanged" and len(fake.bundles) == 1
    d.register_label(Label(id="p_more", title="更多"))
    third = d.sync_pages_once()
    assert third["ok"] and len(fake.bundles) == 2


def test_touch_server():
    d = make_dash()
    got = d.touch_server({"id": "nas", "role": "distributed", "title": "NAS 看板"})
    assert got["server"] == "nas"
    doc = d.storage.get("servers", "nas")
    assert doc["role"] == "distributed" and doc["last_seen"]


def test_state_shape():
    d = make_dash()
    d.write_message(Message(tab_id="t", tab_title="T", panels=[]))
    st = d.state("all")
    assert st["role"] == "main" and st["server_id"] == "main"
    assert st["tabs"][0]["id"] == "t" and st["revision"] >= 1
    assert st["generated_at"]
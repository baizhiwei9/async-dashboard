#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""#22 / #26 / #28：origin 维度、删除墓碑、pull 方向。"""
import asyncio
import json

from async_dashboard import AsyncDashboard
from async_dashboard.http import Request
from async_dashboard.storage import MemoryBackend


def _dash(**kw):
    kw.setdefault("role", "main")
    kw.setdefault("server_id", "main")
    kw.setdefault("machine", "main")
    return AsyncDashboard(MemoryBackend(), **kw)


def _payload(machine, panel="hs300", value=1):
    return {
        "server": {"id": machine, "machine": machine, "role": "distributed"},
        "labels": [{"id": "stock", "title": "股票", "machine": machine}],
        "panels": [{"id": panel, "label_id": "stock", "title": machine,
                    "kind": "html", "content": machine, "machine": machine}],
        "facts": [{"date": "2026-12-03", "domain": "task", "metric": "m",
                   "entity": "e", "value_num": value, "machine": machine}],
        "tombstones": [],
    }


def _req(path, method="GET", query=None, headers=None, body=b""):
    return Request(method=method, path=path, query=query or {},
                   headers=headers or {}, body=body, remote="127.0.0.1")


def _call(api, **kw):
    return asyncio.run(api.handle(_req(**kw)))


def test_same_tab_from_two_machines_coexist():
    """#22：两台机器写同一个 tab/panel，主站不能只剩最后一台。"""
    main = _dash()
    main.ingest_sync(_payload("A", value=1), "A")
    main.ingest_sync(_payload("B", value=2), "B")

    panels = [p for p in main.storage.list(main.NS_PANEL)
              if p.get("label_id") == "stock" and p.get("id") == "hs300"]
    assert {p["machine"] for p in panels} == {"A", "B"}
    # 存储 key 带 origin，不再互相覆盖
    assert main.storage.get(main.NS_PANEL, "A/stock/hs300")
    assert main.storage.get(main.NS_PANEL, "B/stock/hs300")

    facts = main.facts(domain="task", date="2026-12-03")
    assert sorted(f["value_num"] for f in facts) == [1.0, 2.0]
    assert {f["machine"] for f in facts} == {"A", "B"}


def test_delete_propagates_by_tombstone_and_does_not_resurrect():
    """#26：删除随 sync 传播；旧 seq 的重新推送不能复活。"""
    node = _dash(role="distributed", server_id="A", machine="A")
    node.register_label({"id": "stock", "title": "股票"})
    node.add_panel("stock", id="p1", kind="html", content="x")
    node.add_panel("stock", id="p2", kind="html", content="y")
    first = dict(node.sync_bundle())
    assert len(first["panels"]) == 2

    assert node.delete_embed("stock", "p2") is True
    second = dict(node.sync_bundle())
    assert any(t["kind"] == "panel" and t["key"] == "stock/p2"
               for t in second["tombstones"])

    main = _dash()
    main.ingest_sync(first, "A")
    main.ingest_sync(second, "A")
    left = [p["id"] for p in main.panels_of("stock", origin="A")]
    assert left == ["p1"]

    # 老包（p2 还在）后到：seq 比墓碑小，不能复活
    main.ingest_sync(first, "A")
    assert [p["id"] for p in main.panels_of("stock", origin="A")] == ["p1"]

    changes = main.changes("A", 0)
    assert any(t["kind"] == "panel" and t["key"] == "stock/p2"
               for t in changes["tombstones"])


def test_changes_cursor_and_pull_direction():
    """#28：/changes 按 seq 分页；peer 用 pull 把主站数据拉过来。"""
    main = _dash()
    main.ingest_sync(_payload("A", panel="p1", value=1), "A")
    main.ingest_sync(_payload("A", panel="p2", value=2), "A")

    page1 = main.changes("A", 0, limit=2)
    assert page1["count"] == 2 and page1["has_more"] is True
    page2 = main.changes("A", page1["cursor"], limit=10)
    assert page2["has_more"] is False
    assert page2["cursor"] >= page1["cursor"]

    class FakeClient:
        def __init__(self, source):
            self.source = source
            self.calls = []

        # 真实 DashboardClient 是 async pull_changes + sync pull_changes_sync；
        # pull_once 是同步方法，只能走后者。这里同时定义两个，async 那个
        # 一旦被调用就报错，防止回归。
        async def pull_changes(self, origin="", since=0, limit=500):
            raise AssertionError("pull_once 不能直接调用 async pull_changes")

        def pull_changes_sync(self, origin="", since=0, limit=500):
            self.calls.append((origin, since, limit))
            got = self.source.changes(origin, since, limit)
            return {"ok": True, **got}

    peer = _dash(role="distributed", server_id="peer", machine="peer",
                 sync_mode="pull", pull_origins=["A"])
    peer.client = FakeClient(main)
    got = peer.pull_once("A")
    assert got["ok"] and got["pulled"] >= 3
    assert [p["id"] for p in peer.panels_of("stock", origin="A")] == ["p1", "p2"]

    # 第二次游标已到位，没有新东西
    again = peer.pull_once("A")
    assert again["ok"] and again["pulled"] == 0


def test_changes_api_and_distributed_allow_ingest():
    main = _dash(token="tkn")
    main.ingest_sync(_payload("A"), "A")
    api = main.api()
    got = _call(api, path="/api/v1/changes",
                query={"origin": "A", "since": "0"},
                headers={"x-dashboard-token": "tkn"})
    assert got.status == 200
    body = json.loads(got.body.decode())
    assert body["ok"]
    assert body["labels"] and body["panels"]

    peer = _dash(role="distributed", server_id="peer", machine="peer",
                 allow_ingest=True, token="tkn")
    resp = _call(peer.api(), path="/api/v1/sync", method="POST",
                 headers={"x-dashboard-token": "tkn",
                          "x-dashboard-server": "A",
                          "content-type": "application/json"},
                 body=json.dumps(_payload("A")).encode())
    assert resp.status == 201, resp.body


def _zip(html):
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("index.html", html)
    return buf.getvalue()


def test_same_bundle_and_image_name_from_two_machines_do_not_overwrite(tmp_path):
    """#22：同名网页包/图片也要按 origin 落盘，不能后写覆盖先写。"""
    main = _dash(bundle_root=str(tmp_path))
    main.put_bundle("stock", _zip("<h1>A</h1>"), panel="hs300", machine="A")
    main.put_bundle("stock", _zip("<h1>B</h1>"), panel="hs300", machine="B")

    fa, ea = main.bundle_file("stock", "index.html", "hs300", "A")
    fb, eb = main.bundle_file("stock", "index.html", "hs300", "B")
    assert not ea and not eb and fa != fb
    assert "A" in open(fa, encoding="utf-8").read()
    assert "B" in open(fb, encoding="utf-8").read()

    main.put_images("stock", {"a.png": b"AAA"}, machine="A")
    main.put_images("stock", {"a.png": b"BBB"}, machine="B")
    pa, _ = main.image_file("stock", "a.png", "A")
    pb, _ = main.image_file("stock", "a.png", "B")
    assert open(pa, "rb").read() == b"AAA"
    assert open(pb, "rb").read() == b"BBB"


def test_expired_image_purge_removes_panel_and_writes_tombstone():
    """#26：图片过期清理不能留下裂图窗口；删除要进墓碑。"""
    from datetime import datetime, timedelta

    d = _dash()
    d.put_images("stock", {"a.png": b"PNG"}, machine="A")
    key = "A/stock/a.png"
    doc = d.storage.get(d.NS_IMAGE, key)
    doc["uploaded_at"] = (datetime.now() - timedelta(days=9)).strftime(
        "%Y-%m-%dT%H:%M:%S%z")
    d.storage.put(d.NS_IMAGE, key, doc)

    got = d.purge_images(days=1)
    assert got["removed"] == 1
    assert [p for p in d.storage.list(d.NS_PANEL)
            if p.get("label_id") == "stock"] == []
    tombs = [t for t in d.storage.list(d.NS_TOMB)
             if t.get("kind") == "image" and t.get("key") == "stock/a.png"]
    assert tombs and tombs[0]["origin"] == "A"


# ── 升级路径：老的无 origin 外机文档（issue #48）────────────────
def _legacy_panel(main, origin="A"):
    main.storage.put(main.NS_PANEL, "stock/hs300",
                     {"id": "hs300", "label_id": "stock", "title": "老窗口",
                      "kind": "html", "content": "old", "machine": origin,
                      "server_id": origin, "updated_at": "2026-12-01T00:00:00+0800"})


def test_legacy_unscoped_doc_migrates_without_duplicate():
    main = _dash()
    _legacy_panel(main)
    main.ingest_sync(_payload("A", value=2), "A")
    panels = [p for p in main.storage.list(main.NS_PANEL)
              if p.get("id") == "hs300"]
    assert len(panels) == 1
    assert panels[0]["content"] == "A"          # _payload 的 content=machine
    assert main.storage.get(main.NS_PANEL, "stock/hs300") is None
    assert main.storage.get(main.NS_PANEL, "A/stock/hs300")


def test_legacy_unscoped_doc_deleted_by_tombstone():
    main = _dash()
    _legacy_panel(main)
    main.ingest_sync({
        "server": {"id": "A", "machine": "A"},
        "tombstones": [{"kind": "panel", "key": "stock/hs300",
                        "origin": "A", "seq": 9}]}, "A")
    assert main.storage.get(main.NS_PANEL, "stock/hs300") is None
    assert main.panels_of("stock", origin="A") == []


def test_local_delete_removes_legacy_foreign_doc():
    main = _dash()
    _legacy_panel(main)
    old = main.storage.get(main.NS_PANEL, "stock/hs300")
    assert main._delete_with_tombstone(main.NS_PANEL, old, "panel",
                                       "stock/hs300") is True
    assert main.storage.get(main.NS_PANEL, "stock/hs300") is None


# ── origin 不能由 rows 自称（issue #49）──────────────────────────
def test_push_origin_is_forced_to_authenticated_machine():
    main = _dash(machine_tokens={"A": "tokA", "B": "tokB"})
    payload = _payload("B")
    payload["panels"][0]["origin"] = "B"
    main.ingest_sync(payload, "A")
    assert main.panels_of("stock", origin="B") == []
    assert [p["id"] for p in main.panels_of("stock", origin="A")] == ["hs300"]


def test_push_tombstone_cannot_delete_other_origin():
    main = _dash()
    main.ingest_sync(_payload("B"), "B")
    # A 的 push 带 origin=B 的墓碑：必须被改写成 A，不能删 B
    main.ingest_sync({
        "server": {"id": "A", "machine": "A"},
        "tombstones": [{"kind": "panel", "key": "stock/hs300",
                        "origin": "B", "seq": 99}]}, "A")
    assert [p["id"] for p in main.panels_of("stock", origin="B")] == ["hs300"]
    assert main.panels_of("stock", origin="A") == []


def test_pull_once_requires_sync_client_method():
    """只有 async pull_changes 的客户端要明确报错，不能把 coroutine 当 dict 用。"""
    class AsyncOnly:
        async def pull_changes(self, origin="", since=0, limit=500):
            return {"ok": True}

    peer = _dash(role="distributed", server_id="peer", machine="peer",
                 sync_mode="pull", pull_origins=["A"])
    peer.client = AsyncOnly()
    got = peer.pull_once("A")
    assert got["ok"] is False
    assert "pull_changes_sync" in got["error"]

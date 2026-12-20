#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""文字面板保留期清理（purge_panels）回归。"""
import time

from async_dashboard import AsyncDashboard, Panel
from async_dashboard.storage import MemoryBackend


def _dash(days=30):
    d = AsyncDashboard(storage=MemoryBackend(), role="main", server_id="t",
                       panel_retention_days=days)
    d.register_panel(Panel(id="t__report__20261101", label_id="p_x",
                           title="old", kind="markdown", content="a" * 10,
                           order=1, meta={"data_date": "2026-11-01"}))
    d.register_panel(Panel(id="t__report__20261220", label_id="p_x",
                           title="new", kind="markdown", content="b",
                           order=1, meta={"data_date": "2026-12-20"}))
    d.register_panel(Panel(id="t_live", label_id="p_x", title="live",
                           kind="html", content="c", order=1, meta={}))
    d.register_panel(Panel(id="t__img1__20261101", label_id="p_x",
                           title="img", kind="image", source="/x.png",
                           order=2, meta={"data_date": "2026-11-01"}))
    return d


def test_purge_panels_drops_only_old_dated_text_panels():
    d = _dash(30)
    got = d.purge_panels(now=time.time())
    ids = [p["id"] for p in d.storage.list("panels")]
    assert got["removed"] >= 1
    assert "t__report__20261101" not in ids
    assert "t__report__20261220" in ids
    assert "t_live" in ids                        # 没有日期的常驻窗口不动
    assert "t__img1__20261101" in ids             # 图片窗口归图片清理管


def test_purge_panels_disabled_when_days_zero():
    d = _dash(0)
    got = d.purge_panels(days=0)
    assert got.get("skipped") == "disabled"
    assert len(d.storage.list("panels")) == 4


def test_purge_panels_requires_explicit_date_and_skips_other_kinds():
    from async_dashboard import AsyncDashboard, Panel
    from async_dashboard.storage import MemoryBackend

    d = AsyncDashboard(storage=MemoryBackend(), role="main", server_id="t",
                       panel_retention_days=30)
    def add(pid, kind, meta, **kw):
        d.register_panel(Panel(id=pid, label_id="p_x", title=pid, kind=kind,
                               content="x" if kind in ("html", "markdown") else "",
                               order=1, meta=meta, **kw))
    add("old_html", "html", {"data_date": "2026-11-01"})
    add("old_md", "markdown", {"date": "2026-11-01"})
    add("keep_html", "html", {"data_date": "2026-11-01", "keep": True})
    add("pin_html", "html", {"data_date": "2026-11-01", "pinned": True})
    add("no_date", "html", {})                    # 只有旧 updated_at 也不能删
    add("old_zip", "htmlzip", {"data_date": "2026-11-01"},
        source="/files/bundles/p_x/index.html")
    add("old_tpl", "template", {"data_date": "2026-11-01"})
    add("old_tbl", "table", {"data_date": "2026-11-01"},
        data={"columns": ["a"], "rows": [[1]]})
    # 把 no_date 的 updated_at 拨旧，确认不会回落到 updated_at
    doc = d.storage.get("panels", "p_x/no_date")
    if doc:
        doc["updated_at"] = "2026-01-01T00:00:00+0800"
        d.storage.put("panels", "p_x/no_date", doc)
    got = d.purge_panels(now=time.time())
    ids = {p["id"] for p in d.storage.list("panels")}
    assert got["removed"] == 2, got
    assert "old_html" not in ids and "old_md" not in ids
    for keep in ("keep_html", "pin_html", "no_date", "old_zip", "old_tpl",
                 "old_tbl"):
        assert keep in ids, keep


def test_purge_panels_writes_tombstone_and_tombstones_expire():
    from async_dashboard import AsyncDashboard, Panel
    from async_dashboard.storage import MemoryBackend

    d = AsyncDashboard(storage=MemoryBackend(), role="main", server_id="t",
                       panel_retention_days=30, machine="t")
    d.register_panel(Panel(id="old", label_id="p_x", title="old",
                           kind="markdown", content="x", order=1,
                           meta={"data_date": "2026-11-01"}))
    d.purge_panels(now=time.time())
    tombs = d.storage.list("tombstones")
    assert tombs, tombs
    # 拨旧 deleted_at 后墓碑本身也应过期清掉
    for key_doc in list(tombs):
        key = "%s/%s/%s" % (key_doc.get("origin") or "",
                            key_doc.get("kind") or "",
                            key_doc.get("key") or "")
        key_doc["deleted_at"] = "2026-01-01T00:00:00+0800"
        d.storage.put("tombstones", key, key_doc)
    got = d.purge_tombstones(days=14)
    assert got["removed"] >= 1
    assert not d.storage.list("tombstones")


def test_panel_retention_config_defaults(monkeypatch):
    from async_dashboard import AsyncDashboard
    from async_dashboard.storage import MemoryBackend

    assert AsyncDashboard(MemoryBackend()).panel_retention_days == 30
    monkeypatch.setenv("ASYNC_DASHBOARD_PANEL_RETENTION_DAYS", "7")
    assert AsyncDashboard(MemoryBackend()).panel_retention_days == 7
    assert AsyncDashboard(MemoryBackend(), panel_retention_days=0) \
        .panel_retention_days == 0
    assert AsyncDashboard(MemoryBackend(), panel_retention_days=999) \
        .panel_retention_days == 365


def test_api_panels_purge():
    import asyncio
    import json
    from async_dashboard import AsyncDashboard, Panel
    from async_dashboard.http import Request
    from async_dashboard.storage import MemoryBackend

    d = AsyncDashboard(storage=MemoryBackend(), token="tkn", role="main",
                       server_id="t", machine="t", panel_retention_days=30)
    d.register_panel(Panel(id="old", label_id="p_x", title="old",
                           kind="html", content="x", order=1,
                           meta={"data_date": "2026-11-01"}))
    api = d.api()
    def call(method, path, headers=None):
        req = Request(method=method, path=path, query={}, headers=headers or {},
                      body=b"", remote="10.0.0.9")
        return asyncio.run(api.handle(req))
    denied = call("POST", "/api/v1/panels/purge")
    assert denied.status == 401
    ok = call("POST", "/api/v1/panels/purge",
              {"x-dashboard-token": "tkn"})
    assert ok.status == 200, ok.body
    body = json.loads(ok.body.decode())
    assert body["ok"] and body["removed"] == 1
    assert not d.storage.list("panels")

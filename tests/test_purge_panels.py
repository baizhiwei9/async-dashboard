#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""文字面板保留期清理（purge_panels）回归。"""
import os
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


def test_purge_artifacts_deletes_ex_files_by_panel_fields(tmp_path):
    """源文件清理只看库字段（meta.src_path + data_date），不受进程私有约定影响。"""
    old = tmp_path / "old.md"
    fresh = tmp_path / "fresh.md"
    old.write_text("a")
    fresh.write_text("b")
    t = time.time() - 9 * 86400
    os.utime(old, (t, t))

    d = AsyncDashboard(storage=MemoryBackend(), role="distributed",
                       server_id="t", files_roots=[str(tmp_path)],
                       artifact_retention_days=7)
    for pid, path, day in (("t__report__20261211", str(old), "2026-12-11"),
                           ("t__report__20261220", str(fresh), "2026-12-20")):
        d.register_panel(Panel(id=pid, label_id="p_x", title="r",
                               kind="markdown", content="x", order=1,
                               meta={"src_path": path, "data_date": day}))

    got = d.purge_artifacts()
    assert got["removed"] == 1
    assert not old.exists() and fresh.exists()
    gone = [p for p in d.storage.list("panels") if "src_path" not in (p.get("meta") or {})]
    assert gone and gone[0]["id"] == "t__report__20261211"
    assert d.purge_artifacts(days=0).get("skipped") == "disabled"


def test_purge_artifacts_refuses_path_outside_roots(tmp_path):
    outside = tmp_path / "secret.md"
    outside.write_text("x")
    t = time.time() - 9 * 86400
    os.utime(outside, (t, t))
    d = AsyncDashboard(storage=MemoryBackend(), role="distributed",
                       server_id="t", files_roots=[str(tmp_path / "case")],
                       artifact_retention_days=7)
    d.register_panel(Panel(id="t__report__20261211", label_id="p_x", title="r",
                           kind="markdown", content="x", order=1,
                           meta={"src_path": str(outside), "data_date": "2026-12-11"}))
    got = d.purge_artifacts()
    assert got["removed"] == 0 and got["failed"] == 1
    assert outside.exists()

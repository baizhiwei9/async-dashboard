#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一次性 Blob 的保留期：过期要**在页面上先消失**，清理只删 K2、不动 K1。

守四件事：
1. 上传时把 `expires_at` 记到面板 meta（渲染侧才有判断依据）；
2. 过期但清理线程还没跑的窗口，`panels_of` / `state` 已经不返回；
3. `purge_bundles` 到期只删 K2 窗口与文件，**K1 标签页保留**；
4. 保留期上限 7 天（传 30 会被压到 7）。
"""
import asyncio
import datetime
import io
import json
import zipfile

from async_dashboard import AsyncDashboard
from async_dashboard.http import Request
from async_dashboard.storage import MemoryBackend

AUTH = {"x-dashboard-token": "tkn"}


def _zip(body="<html><body>X</body></html>"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("index.html", body)
    return buf.getvalue()


def _dash(tmp_path, **kw):
    return AsyncDashboard(MemoryBackend(), token="tkn",
                          bundle_root=str(tmp_path / "bundles"), **kw)


def _past(days=1):
    return (datetime.datetime.now().astimezone()
            - datetime.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S%z")


def _future(days=2):
    return datetime.datetime.now().astimezone() + datetime.timedelta(days=days)


def test_panel_meta_records_expiry(tmp_path):
    d = _dash(tmp_path)
    info = d.put_bundle("house", _zip(), panel="peng", retention_days=1)
    assert info["retention_days"] == 1 and info["expires_at"]
    panel = d.storage.get(d.NS_PANEL, d.panel_key("house", "peng"))
    meta = panel["meta"]
    assert meta["expires_at"] == info["expires_at"]
    assert meta["retention_days"] == 1


def test_expired_panel_hidden_before_purge(tmp_path):
    """清理线程还没跑，页面也必须先看不到过期的 K2。"""
    d = _dash(tmp_path)
    d.put_bundle("house", _zip(), panel="peng", retention_days=1)
    # 把 panel 与 bundle 的到期时间都改到过去，模拟「刚过期、还没扫到」
    for ns, key in ((d.NS_PANEL, d.panel_key("house", "peng")),
                    ("bundles", "house/peng")):
        doc = d.storage.get(ns, key) or {}
        if ns == d.NS_PANEL:
            doc["meta"] = {**(doc.get("meta") or {}), "expires_at": _past()}
        else:
            doc["expires_at"] = _past()
        d.storage.put(ns, key, doc)

    assert d.panels_of("house") == []
    tabs = d.state()["tabs"]
    # K1 保留（有意），只是它下面已经没有可显示的窗口
    assert [t["id"] for t in tabs] == ["house"]
    assert tabs[0]["panels"] == []
    # 管理视图仍能看到（排查用）
    assert [p["id"] for p in d.panels_of("house", include_expired=True)] == ["peng"]


def test_purge_drops_k2_keeps_k1(tmp_path):
    d = _dash(tmp_path)
    d.put_bundle("house", _zip(), panel="peng", retention_days=1)
    d.put_bundle("house", _zip("<html><body>KEEP</body></html>"), panel="keep",
                 retention_days=0)      # 不声明保留期 = 永久，purge 不该动它
    # 只让 peng 过期
    doc = d.storage.get(d.NS_PANEL, d.panel_key("house", "peng")) or {}
    doc["meta"] = {**(doc.get("meta") or {}), "expires_at": _past()}
    d.storage.put(d.NS_PANEL, d.panel_key("house", "peng"), doc)
    bdoc = d.storage.get("bundles", "house/peng") or {}
    bdoc["expires_at"] = _past()
    d.storage.put("bundles", "house/peng", bdoc)

    got = d.purge_bundles(now=_future())
    assert got["removed"] == 1 and got["labels_kept"] is True
    # K1 还在，K2 只剩未过期的那个
    assert d.storage.get(d.NS_LABEL, "house")
    assert [p["id"] for p in d.panels_of("house")] == ["keep"]
    # peng 的磁盘目录被删了，keep 的还在
    root = tmp_path / "bundles" / "house"
    assert not (root / "peng").exists()
    assert (root / "keep" / "index.html").exists()


def test_retention_capped_at_one_week(tmp_path):
    d = _dash(tmp_path)
    info = d.put_bundle("daily", _zip(), panel="p", retention_days=30)
    assert info["retention_days"] == 7
    assert d.storage.get("bundles", "daily/p")["retention_days"] == 7


def test_file_route_rejects_traversal(tmp_path):
    d = _dash(tmp_path)
    d.files_roots = [str(tmp_path)]
    api = d.api()

    def call(path):
        return asyncio.run(api.handle(Request(method="GET", path=path, query={},
                                              headers=dict(AUTH), body=b"",
                                              remote="10.0.0.9")))

    assert call("/files/..%2f..%2fetc%2fpasswd").status == 400
    assert call("/files/%2e%2e%2fx.json").status == 400
    assert call("/files/ok.json").status == 404      # 合法路径但文件不存在
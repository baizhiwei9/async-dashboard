#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""图片推送测试：**不要求 HTML 入口**，客户端产图直接成为一页。

覆盖：落盘+注册 image 窗口 → /files/bundles 可访问 → HTTP 原始字节/JSON base64 →
和已有 HTML bundle 共用一个 tab 不互相清空 → 非法扩展名/路径穿越拒绝 →
分布式 sync 只推本机图片且同一 sha 不重复推，并且先推图再推 panel。
"""
import asyncio
import base64
import io
import json
import os

import pytest

from async_dashboard import AsyncDashboard
from async_dashboard.bundles import BundleError
from async_dashboard.http import Request
from async_dashboard.storage import MemoryBackend

# 1x1 透明 PNG
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGA"
    "hKmMIQAAAABJRU5ErkJggg==")


def _dash(tmp_path, role="main", server_id="main", **kw):
    return AsyncDashboard(MemoryBackend(), role=role, server_id=server_id,
                          bundle_root=str(tmp_path), **kw)


def _req(method="GET", path="/", query=None, headers=None, body=b"",
         remote="127.0.0.1"):
    return Request(method=method, path=path, query=query or {},
                   headers=headers or {}, body=body, remote=remote)


def _zip(files):
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


def test_put_images_registers_panel_and_serves_file(tmp_path):
    d = _dash(tmp_path)
    got = d.put_images("charts", [("daily/chart.png", PNG)], title="日图")
    assert got["count"] == 1
    doc = got["images"][0]
    assert doc["name"] == "daily/chart.png"
    # 文件落在 bundle 根下，/files/bundles/... 能直接访问
    full, err = d.image_file("charts", "daily/chart.png")
    assert full and not err and os.path.isfile(full)
    # 自动注册 image 窗口
    panels = [p for p in d.storage.list(d.NS_PANEL, "charts/") if p["kind"] == "image"]
    assert len(panels) == 1
    assert panels[0]["source"] == "/files/bundles/charts/daily/chart.png"
    html = d.render("all")
    assert "/files/bundles/charts/daily/chart.png" in html
    assert "<img" in html


def test_images_merge_with_existing_bundle(tmp_path):
    """图片和 HTML 报告包共用一个 tab：图片不清空 index.html。"""
    d = _dash(tmp_path)
    d.put_bundle("sec_stock", _zip({"index.html": "<h1>报告</h1>"}))
    d.put_images("sec_stock", [("k.png", PNG)])
    _, err = d.bundle_file("sec_stock", "index.html")
    assert not err
    _, err = d.bundle_file("sec_stock", "k.png")
    assert not err
    # 删整个 tab 时图片登记也一起清掉
    d.bundles.delete("sec_stock")
    assert d.images("sec_stock") == []


def test_reject_bad_images(tmp_path):
    d = _dash(tmp_path)
    with pytest.raises(BundleError):
        d.put_images("t1", [("evil.exe", b"x")])
    with pytest.raises(BundleError):
        d.put_images("t2", [("../escape.png", PNG)])
    with pytest.raises(BundleError):
        d.put_images("t3", [("empty.png", b"")])
    with pytest.raises(BundleError):
        d.put_images("bad name/../x", [("a.png", PNG)])


def test_http_raw_and_json_upload(tmp_path):
    d = _dash(tmp_path)
    api = d.api()
    raw = asyncio.run(api.handle(_req(
        method="POST", path="/api/v1/images/charts",
        query={"name": "chart.png", "title": "原始上传"},
        headers={"content-type": "image/png"}, body=PNG)))
    assert raw.status == 200, raw.body
    served = asyncio.run(api.handle(_req(path="/files/bundles/charts/chart.png")))
    assert served.status == 200 and served.body == PNG
    assert "image/png" in served.headers.get("Content-Type", "")

    body = ('{"title":"JSON 上传","images":['
            '{"name":"a.png","b64":"%s"},'
            '{"name":"sub/b.svg","b64":"%s"}]}'
            % (base64.b64encode(PNG).decode(),
               base64.b64encode(b"<svg/>").decode())).encode()
    js = asyncio.run(api.handle(_req(
        method="POST", path="/api/v1/images/charts",
        headers={"content-type": "application/json"}, body=body)))
    assert js.status == 200, js.body

    listing = asyncio.run(api.handle(_req(path="/api/v1/images", query={"tab": "charts"})))
    assert listing.status == 200 and b"sub/b.svg" in listing.body
    assert "/files/bundles/charts/a.png" in listing.body.decode()

    deleted = asyncio.run(api.handle(_req(method="DELETE",
                                          path="/api/v1/images/charts/a.png")))
    assert deleted.status == 200
    gone = asyncio.run(api.handle(_req(path="/files/bundles/charts/a.png")))
    assert gone.status == 404


class FakeClient:
    def __init__(self):
        self.events = []

    def push_image_sync(self, tab, name, data, *, title="", date="", **kw):
        self.events.append(("image", tab, name, bytes(data), title, date))
        return {"ok": True}

    def sync_bundle_sync(self, payload):
        self.events.append(("bundle", payload))
        return {"ok": True}


def test_put_images_records_data_date_and_available(tmp_path):
    """收图时带的数据日期要落库；GET 列表用 available 告诉客户端文件是否还在。"""
    d = _dash(tmp_path, token="tkn")
    name = "hd__img1__20261120.png"
    got = d.put_images("charts", [(name, PNG)], title="历史图",
                       data_date="2026-11-20")
    assert got["images"][0]["data_date"] == "2026-11-20"

    api = d.api()
    def listing():
        res = asyncio.run(api.handle(_req(path="/api/v1/images",
                                          headers={"x-dashboard-token": "tkn"})))
        assert res.status == 200
        return json.loads(res.body.decode())["images"]

    rows = listing()
    assert rows[0]["data_date"] == "2026-11-20" and rows[0]["available"] is True

    # 文件被容器重启清掉（但登记行还在）→ available=False，客户端据此补推
    os.remove(d.image_file("charts", name)[0])
    assert listing()[0]["available"] is False

    # 内容没变再推一次、只差日期：沿用文件，把缺失的日期补上
    again = d.put_images("charts", [(name, PNG)], title="历史图",
                         data_date="2026-11-20")
    assert again["images"][0]["data_date"] == "2026-11-20"


def test_sync_push_images_once_and_skip_same_sha(tmp_path):
    d = _dash(tmp_path, role="distributed", server_id="nas")
    d.put_images("charts", [("a.png", PNG)])
    fake = FakeClient()
    d.client = fake

    got = d.sync_images_once()
    assert got["ok"] and got["pushed"] == 1 and got["failed"] == 0
    assert [e[0] for e in fake.events] == ["image"]

    # 同一内容不重复推
    again = d.sync_images_once()
    assert again["pushed"] == 0 and again["skipped_count"] == 1
    assert len(fake.events) == 1

    # 内容变化后重新推
    d.put_images("charts", [("a.png", PNG + b"\x00")])
    third = d.sync_images_once()
    assert third["pushed"] == 1
    assert len(fake.events) == 2


def test_sync_once_uploads_images_before_panels(tmp_path):
    d = _dash(tmp_path, role="distributed", server_id="nas")
    d.put_images("charts", [("a.png", PNG)])
    fake = FakeClient()
    d.client = fake
    got = d.sync_once()
    assert got["ok"] and got["images"]["pushed"] == 1
    # 先推图片，再推整包面板，主站收到 panel 时文件已经在了
    assert fake.events[0][0] == "image"
    assert fake.events[-1][0] == "bundle"

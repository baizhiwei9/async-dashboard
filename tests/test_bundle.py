#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HTML 压缩包（bundle）测试：tab 是 key，zip 是 value。

覆盖：上传落库 → 元信息/下载 → 解包静态访问 → 面板与 iframe 渲染 →
非法 zip/路径穿越/白名单/缺入口页一律拒绝。
"""
import asyncio
import io
import os
import zipfile

import pytest

from async_dashboard import AsyncDashboard
from async_dashboard.bundles import BundleError
from async_dashboard.http import Request
from async_dashboard.storage import MemoryBackend


def _zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


def _dash(tmp_path):
    return AsyncDashboard(MemoryBackend(), role="main", server_id="main",
                          bundle_root=str(tmp_path))


def _req(method="GET", path="/", query=None, headers=None, body=b"",
         remote="127.0.0.1"):
    return Request(method=method, path=path, query=query or {},
                   headers=headers or {}, body=body, remote=remote)


def test_put_info_and_files(tmp_path):
    d = _dash(tmp_path)
    data = _zip({"index.html": "<h1>报告</h1>", "img/a.txt": "ok"})
    info = d.put_bundle("sec_stock", data, title="股票报告")
    assert info["tab"] == "sec_stock"
    assert info["entry"] == "index.html"
    assert info["files"] == 2
    assert info["size"] == len(data)
    assert d.bundles.data("sec_stock") == data

    state = d.state("all")
    tab = [t for t in state["tabs"] if t["id"] == "sec_stock"][0]
    panel = [p for p in tab["panels"] if p["kind"] == "htmlzip"][0]
    assert panel["source"] == "/files/bundles/sec_stock/index.html"

    full, err = d.bundle_file("sec_stock", "img/a.txt")
    assert full and not err and os.path.isfile(full)
    _, err = d.bundle_file("sec_stock", "../escape.txt")
    assert err


def test_render_iframe_for_bundle(tmp_path):
    d = _dash(tmp_path)
    d.put_bundle("sec_stock", _zip({"index.html": "<h1>报告</h1>"}), title="报告页")
    html = d.render("all")
    assert "/files/bundles/sec_stock/index.html" in html
    assert "<iframe" in html
    assert "报告页" in html


def test_reject_bad_bundles(tmp_path):
    d = _dash(tmp_path)
    with pytest.raises(BundleError):
        d.put_bundle("t1", b"not a zip")
    with pytest.raises(BundleError):
        d.put_bundle("t2", _zip({"../evil.html": "x"}))
    with pytest.raises(BundleError):
        d.put_bundle("t3", _zip({"index.exe": "x"}))
    with pytest.raises(BundleError):
        d.put_bundle("t4", _zip({"a.txt": "x"}))          # 没有入口页
    with pytest.raises(BundleError):
        d.put_bundle("bad name/../x", _zip({"index.html": "x"}))


def test_http_upload_then_serve(tmp_path):
    d = _dash(tmp_path)
    api = d.api()
    data = _zip({"index.html": "<h1>报告</h1>", "a.css": "body{}"})
    up = asyncio.run(api.handle(_req(method="POST", path="/api/v1/bundles/sec_stock",
                                     headers={"content-type": "application/zip"},
                                     body=data)))
    assert up.status == 200, up.body
    page = asyncio.run(api.handle(_req(path="/files/bundles/sec_stock/index.html")))
    assert page.status == 200 and "报告".encode() in page.body
    assert "text/html" in page.headers.get("Content-Type", "")
    css = asyncio.run(api.handle(_req(path="/files/bundles/sec_stock/a.css")))
    assert css.status == 200
    meta = asyncio.run(api.handle(_req(path="/api/v1/bundles/sec_stock")))
    assert meta.status == 200 and b"index.html" in meta.body
    dl = asyncio.run(api.handle(_req(path="/api/v1/bundles/sec_stock/download")))
    assert dl.status == 200 and dl.body == data
    bad = asyncio.run(api.handle(_req(path="/files/bundles/sec_stock/../../etc/passwd")))
    assert bad.status in (400, 404, 403)


def test_http_upload_rejects_traversal(tmp_path):
    d = _dash(tmp_path)
    api = d.api()
    bad = _zip({"../evil.html": "x", "index.html": "x"})
    got = asyncio.run(api.handle(_req(method="POST", path="/api/v1/bundles/t9",
                                      headers={"content-type": "application/zip"},
                                      body=bad)))
    assert got.status == 400
    assert b"\\u975e\\u6cd5" in got.body or "非法".encode() in got.body


def test_http_upload_json_base64(tmp_path):
    d = _dash(tmp_path)
    api = d.api()
    import base64
    data = _zip({"index.html": "<h1>json</h1>"})
    body = ('{"zip_b64": "%s", "entry": "index.html"}'
            % base64.b64encode(data).decode()).encode()
    got = asyncio.run(api.handle(_req(method="POST", path="/api/v1/bundles/tj",
                                      headers={"content-type": "application/json"},
                                      body=body)))
    assert got.status == 200, got.body


def test_put_single_html_raw(tmp_path):
    """value 不必是压缩包：单个 HTML 原文直接落成 index.html。"""
    d = _dash(tmp_path)
    body = "<!doctype html><html><body><h1>单文件</h1></body></html>"
    info = d.put_bundle("t_html", body, title="单文件报告")
    assert info["kind"] == "html"
    assert info["entry"] == "index.html"
    full, err = d.bundle_file("t_html", "index.html")
    assert full and not err
    with open(full, encoding="utf-8") as f:
        assert f.read().strip() == body.strip()


def test_put_single_html_base64(tmp_path):
    """HTML 用 base64 转义后传（value 是一串文本）。"""
    import base64
    d = _dash(tmp_path)
    body = "<html><body>转义进来</body></html>"
    info = d.put_bundle("t_b64", base64.b64encode(body.encode()).decode())
    assert info["kind"] == "html"
    full, _ = d.bundle_file("t_b64", "index.html")
    with open(full, encoding="utf-8") as f:
        assert "转义进来" in f.read()


def test_put_html_escaped(tmp_path):
    """HTML 实体转义过的内容按原意反转义。"""
    d = _dash(tmp_path)
    escaped = "&lt;html&gt;&lt;body&gt;转义&lt;/body&gt;&lt;/html&gt;"
    info = d.put_bundle("t_esc", escaped)
    assert info["kind"] == "html"
    full, _ = d.bundle_file("t_esc", "index.html")
    with open(full, encoding="utf-8") as f:
        assert "<html>" in f.read()


def test_http_upload_json_html(tmp_path):
    """JSON 里直接给 HTML 原文也能收。"""
    d = _dash(tmp_path)
    api = d.api()
    body = '{"html": "<html><body>json 原文</body></html>"}'
    got = asyncio.run(api.handle(_req(method="POST", path="/api/v1/bundles/th",
                                      headers={"content-type": "application/json"},
                                      body=body.encode())))
    assert got.status == 200, got.body
    page = asyncio.run(api.handle(_req(path="/files/bundles/th/index.html")))
    assert page.status == 200 and "json 原文".encode() in page.body
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""网页拍平成单 HTML：远端只存 blob（不解包 zip）时，网页得先在本地变成自包含。

守三件事：
1. css / js / 图片 / css url() 都被内联，页面里不再有相对引用；
2. 找不到的资源记进 missing，但**不中断**（保留原引用，人还能看出缺什么）；
3. 拍平后的产物能当 text/html 的 blob 传上去、读回来摘要对得上。
"""
import base64
import hashlib
import io
import json
import os
import threading
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from async_dashboard import webpage
from async_dashboard.bundles import BundleError
from async_dashboard.client import DashboardClient

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8AAAwAB/gFz"
    "w6QFAAAAAElFTkSuQmCC")

INDEX = """<!doctype html><html><head><meta charset="utf-8">
<link rel="stylesheet" href="css/style.css">
<script src="js/app.js"></script>
</head><body>
<img src="img/logo.png" alt="logo">
<img src="https://cdn.example.com/remote.png" alt="remote">
<img src="img/missing.png" alt="gone">
</body></html>"""

CSS = "body{background:url(../img/logo.png) no-repeat;color:#333}"
JS = "console.log('hello');"


def _zip():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("index.html", INDEX)
        zf.writestr("css/style.css", CSS)
        zf.writestr("js/app.js", JS)
        zf.writestr("img/logo.png", PNG)
    return buf.getvalue()


def test_flatten_inlines_css_js_image_and_css_url():
    body, report = webpage.flatten_zip(_zip())
    html = body.decode()
    assert report["flattened"] is True
    assert report["inlined"]["css"] == 1
    assert report["inlined"]["js"] == 1
    assert report["inlined"]["img"] == 1
    assert report["inlined"]["css_url"] == 1
    assert "css/style.css" not in html and "js/app.js" not in html
    assert "img/logo.png" not in html
    assert "<style>" in html and "console.log('hello')" in html
    assert "data:image/png;base64," in html


def test_missing_kept_and_reported():
    body, report = webpage.flatten_zip(_zip())
    html = body.decode()
    assert "img/missing.png" in report["missing"]
    assert 'src="img/missing.png"' in html          # 保留原引用，不静默吞掉


def test_external_refs_untouched():
    body, _ = webpage.flatten_zip(_zip())
    assert "https://cdn.example.com/remote.png" in body.decode()


def test_flatten_dir(tmp_path):
    root = tmp_path / "report"
    (root / "css").mkdir(parents=True)
    (root / "js").mkdir()
    (root / "img").mkdir()
    (root / "index.html").write_text(INDEX, encoding="utf-8")
    (root / "css" / "style.css").write_text(CSS, encoding="utf-8")
    (root / "js" / "app.js").write_text(JS, encoding="utf-8")
    (root / "img" / "logo.png").write_bytes(PNG)
    body, report = webpage.flatten_path(str(root))
    assert report["flattened"] is True and "data:image/png;base64," in body.decode()


def test_zip_without_entry_raises():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("readme.txt", "no html here")
    with pytest.raises(BundleError):
        webpage.flatten_zip(buf.getvalue())


def test_already_self_contained_html_passes_through():
    """已经自包含的页面（无相对引用）不该被改动。"""
    body, report = webpage.flatten_html(
        "<html><body><h1>ok</h1><img src='data:image/png;base64,AAA'></body></html>")
    assert report["flattened"] is False
    assert b"<h1>ok</h1>" in body


class _Blob(BaseHTTPRequestHandler):
    store = {}
    inject = False          # 模拟宿主在取回 HTML 时注入分析脚本

    def log_message(self, *args):        # noqa: D401, ARG002
        return

    def _json(self, code, obj):
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):                   # noqa: N802
        u = urllib.parse.urlparse(self.path)
        size = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(size)
        name = (urllib.parse.parse_qs(u.query).get("name") or [""])[0]
        key = u.path.split("/")[4]
        self.store[(key, name)] = (data, self.headers.get("Content-Type"))
        return self._json(200, {"id": 1, "task_key": key, "filename": name,
                                "size_bytes": len(data),
                                "sha256": hashlib.sha256(data).hexdigest(),
                                "url_path": "/api/v1/images/%s/%s" % (key, name)})

    def do_GET(self):                    # noqa: N802
        u = urllib.parse.urlparse(self.path)
        parts = u.path.strip("/").split("/")
        if len(parts) != 5:               # api / v1 / images / <key> / <name>
            return self._json(404, {"detail": "Not Found"})
        data, _ctype = self.store.get((parts[3], parts[4]), (b"", ""))
        if not data:
            return self._json(404, {"detail": "Not Found"})
        if self.inject:
            data = (b"<!-- Coze Coding Analytics --><script>/*track*/</script>"
                    + data)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture()
def blob():
    _Blob.store = {}
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Blob)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield "http://127.0.0.1:%d" % srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2)


def test_push_web_sends_single_html_blob(blob):
    c = DashboardClient(blob, "tok")
    got = c.push_web_sync("report", _zip(), name="page.html")
    assert got["ok"] is True
    assert got["name"] == "page.html" and got["content_type"] == "text/html"
    assert got["webpage"]["flattened"] is True
    stored, ctype = _Blob.store[("report", "page.html")]
    assert ctype.startswith("text/html") and b"data:image/png;base64," in stored


def test_fetch_web_roundtrip_and_sha(blob):
    c = DashboardClient(blob, "tok")
    up = c.push_web_sync("report", _zip(), name="page.html")
    back = c.fetch_web_sync("report", "page.html")
    assert back["ok"] is True and back["is_html"] is True
    assert back["sha256"] == up["sha256"]
    assert b"<style>" in back["html"]


def test_push_web_rejects_non_html(blob):
    c = DashboardClient(blob, "tok")
    got = c.push_web_sync("report", b"not html at all")
    assert got["ok"] is False and got.get("flatten_failed") is True


def test_fetch_sha_matches_when_clean(blob):
    c = DashboardClient(blob, "tok")
    up = c.push_web_sync("report", _zip(), name="page.html")
    back = c.fetch_web_sync("report", "page.html", expect_sha256=up["sha256"])
    assert back["ok"] is True and back["sha256_match"] is True
    assert back["injected_by_host"] is False


def test_fetch_flags_host_injection(blob):
    """coze.site 会往 HTML 里注入分析脚本：字节变了不算失败，标出来就行。"""
    c = DashboardClient(blob, "tok")
    up = c.push_web_sync("report", _zip(), name="page.html")
    _Blob.inject = True
    try:
        back = c.fetch_web_sync("report", "page.html", expect_sha256=up["sha256"])
    finally:
        _Blob.inject = False
    assert back["ok"] is True and back["is_html"] is True
    assert back["injected_by_host"] is True
    assert back["sha256_match"] is False
    assert "注入" in back["hint"]
    assert back["bytes"] > up["size_bytes"]
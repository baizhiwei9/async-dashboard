#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""静态产物路径要 percent-decode：中文/空格文件名在 URL 里是 %E5%85%A8...。

回归点：`/files/bundles/<tab>/<中文名>.png` 原来 404（拿带百分号的字符串去磁盘找），
现在必须能取到；同时 `%2e%2e%2f` 这类编码穿越仍然拒绝。
"""
import asyncio
import base64
import io
import urllib.parse
import zipfile

from async_dashboard import AsyncDashboard
from async_dashboard.http import Request
from async_dashboard.storage import MemoryBackend

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGA"
    "hKmMIQAAAABJRU5ErkJggg==")


def _dash(tmp_path):
    return AsyncDashboard(MemoryBackend(), role="main", server_id="main",
                          bundle_root=str(tmp_path))


def _get(api, path):
    req = Request(method="GET", path=path, query={}, headers={}, body=b"",
                  remote="127.0.0.1")
    return asyncio.run(api.handle(req))


def test_image_with_chinese_name_served(tmp_path):
    dash = _dash(tmp_path)
    dash.put_images("factor_rotation", [("全因子近8周.png", PNG)])
    path = "/files/bundles/factor_rotation/" + urllib.parse.quote("全因子近8周.png")
    got = _get(dash.api(), path)
    assert got.status == 200
    assert got.headers.get("Content-Type") == "image/png"
    assert got.body == PNG


def test_bundle_file_with_chinese_name_served(tmp_path):
    dash = _dash(tmp_path)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("index.html", "<html><body>ok</body></html>")
        zf.writestr("图 1.png", PNG)
    dash.put_bundle("rep", buf.getvalue())
    path = "/files/bundles/rep/" + urllib.parse.quote("图 1.png")
    got = _get(dash.api(), path)
    assert got.status == 200 and got.body == PNG


def test_encoded_traversal_still_rejected(tmp_path):
    dash = _dash(tmp_path)
    dash.put_images("t1", [("a.png", PNG)])
    got = _get(dash.api(), "/files/bundles/t1/%2e%2e%2f%2e%2e%2fetc%2fpasswd")
    assert got.status in (400, 403, 404)
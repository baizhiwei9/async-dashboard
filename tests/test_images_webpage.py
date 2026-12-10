#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""只有图片接口的部署也能收网页：POST /api/v1/images/<tab> 传 HTML/zip 自动当网页包。

背景：老站点只暴露 ``/api/v1/images``（没有 ``/api/v1/bundles``），客户端推
``index.html`` 会 400「不是支持的图片格式」。这里按内容分流：图片扩展名 +
图片字节还是图片；非图片扩展名且内容是 HTML / zip / gzip 就转给 bundles 处理。
"""
import asyncio
import base64
import io
import zipfile

from async_dashboard import AsyncDashboard
from async_dashboard.http import Request
from async_dashboard.storage import MemoryBackend

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGA"
    "hKmMIQAAAABJRU5ErkJggg==")
HTML = b"<!doctype html><html><body><h1>report</h1></body></html>"


def _dash(tmp_path):
    return AsyncDashboard(MemoryBackend(), role="main", server_id="main",
                          bundle_root=str(tmp_path))


def _req(method="GET", path="/", query=None, headers=None, body=b""):
    return Request(method=method, path=path, query=query or {},
                   headers=headers or {}, body=body, remote="127.0.0.1")


def _call(d, **kw):
    return asyncio.run(d.api().handle(_req(**kw)))


def _zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


def _body(resp):
    raw = resp.body or b""
    import json
    return json.loads(raw.decode("utf-8"))


def test_html_post_to_images_becomes_bundle(tmp_path):
    d = _dash(tmp_path)
    got = _body(_call(d, method="POST", path="/api/v1/images/web",
                      query={"name": "index.html"}, body=HTML))
    assert got["ok"] and got["bundle"]["entry"] == "index.html"
    page = _call(d, path="/files/bundles/web/index.html")
    assert page.status == 200 and page.body == HTML
    panels = [p for p in d.storage.list(d.NS_PANEL, "web/")]
    assert any(p["kind"] == "htmlzip" for p in panels)


def test_zip_post_to_images_becomes_bundle(tmp_path):
    d = _dash(tmp_path)
    got = _body(_call(d, method="POST", path="/api/v1/images/web2",
                      query={"name": "report.zip", "entry": "report.html"},
                      body=_zip({"report.html": HTML, "a.png": PNG})))
    assert got["bundle"]["entry"] == "report.html"
    assert _call(d, path="/files/bundles/web2/report.html").status == 200
    assert _call(d, path="/files/bundles/web2/a.png").status == 200


def test_real_images_still_go_image_path(tmp_path):
    d = _dash(tmp_path)
    got = _body(_call(d, method="POST", path="/api/v1/images/pics",
                      query={"name": "a.png"}, body=PNG))
    assert got["count"] == 1 and got["images"][0]["name"] == "a.png"
    assert "bundle" not in got


def test_blob_html_accepted_as_attachment(tmp_path):
    """``?blob=1``（web push 用）：.html 按附件收，不转网页包、不注册图片窗口（#34）。"""
    d = _dash(tmp_path)
    resp = _call(d, method="POST", path="/api/v1/images/web4",
                 query={"name": "page.html", "blob": "1"}, body=HTML)
    assert resp.status == 200
    got = _body(resp)
    assert got["ok"] and got["count"] == 1
    assert got["images"][0]["name"] == "page.html"
    assert got["images"][0]["mime"] == "text/html; charset=utf-8"
    assert got["panels"] == []                     # 不当图片窗口，免渲染成裂图
    assert not d.storage.list(d.NS_PANEL, "web4/")
    assert _call(d, path="/files/bundles/web4/index.html").status == 404


def test_blob_html_read_back_as_html(tmp_path):
    """回读 ``GET /api/v1/images/<tab>/<name>``：拿到 HTML 本体，不是列表 JSON。"""
    d = _dash(tmp_path)
    _call(d, method="POST", path="/api/v1/images/web5",
          query={"name": "page.html", "blob": "1"}, body=HTML)
    got = _call(d, path="/api/v1/images/web5/page.html")
    assert got.status == 200
    assert got.body == HTML
    assert "html" in (got.headers or {}).get("Content-Type", "").lower()


def test_blob_only_whitelists_web_ext(tmp_path):
    """``blob=1`` 只放行 .html/.htm；其它非图片扩展名仍拒。"""
    d = _dash(tmp_path)
    resp = _call(d, method="POST", path="/api/v1/images/web6",
                 query={"name": "note.txt", "blob": "1"}, body=b"plain")
    assert resp.status == 400


def test_non_image_gibberish_still_rejected(tmp_path):
    d = _dash(tmp_path)
    resp = _call(d, method="POST", path="/api/v1/images/bad",
                 query={"name": "note.txt"}, body=b"just some text")
    assert resp.status == 400


def test_two_web_posts_in_a_row_do_not_deadlock_gate(tmp_path):
    """分流发生在写闸门外：连续两次网页上传都能成功，不会第二次被当忙。"""
    d = _dash(tmp_path)
    for i in (1, 2):
        got = _body(_call(d, method="POST", path="/api/v1/images/web3",
                          query={"name": "index.html", "panel": "p%d" % i},
                          body=HTML))
        assert got["ok"], got
    assert not d.write_gate.busy

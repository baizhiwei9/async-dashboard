#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""X-Token 兼容与响应映射：client 要能直接推 precious-server 这类媒体服务。

这类服务（`precious-server 0.1.0`）的约定：
    POST /api/v1/images/{task_key}?name=   收二进制，回 {id, sha256, url_path, ...}
    GET  /api/v1/images/{task_key}         回 {task_key, items: [...]}
    只认 X-Token；没有 /api/v1/bundles、/api/v1/embeds；文件名只收 ASCII

我们的 client 要：token 三种 header 一起发、把它的响应映射成 {ok, key, key2, images}、
把 401/404/400 变成可判定标记（auth_failed / unsupported / bad_filename）。
"""
import hashlib
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from async_dashboard.client import DashboardClient

TOKEN = "tok"


class _Media(BaseHTTPRequestHandler):
    items = []

    def log_message(self, *args):        # noqa: D401, ARG002
        return

    def _json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):                    # noqa: N802
        if self.headers.get("X-Token") != TOKEN:
            return self._json(401, {"detail": "token 不对"})
        u = urllib.parse.urlparse(self.path)
        if u.path.startswith("/api/v1/images/"):
            key = u.path.rsplit("/", 1)[-1]
            rows = [i for i in self.items if i["task_key"] == key]
            return self._json(200, {"task_key": key, "items": rows})
        return self._json(404, {"detail": "Not Found"})

    def do_POST(self):                   # noqa: N802
        if self.headers.get("X-Token") != TOKEN:
            return self._json(401, {"detail": "token 不对"})
        size = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(size)
        u = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(u.query)
        if not u.path.startswith("/api/v1/images/"):
            return self._json(404, {"detail": "Not Found"})
        key = u.path.split("/")[4]
        name = (qs.get("name") or [""])[0]
        if not name.isascii():
            return self._json(400, {"detail": "文件名非法（字母数字 . _ -，≤120）"})
        rec = {"id": len(self.items) + 1, "task_key": key, "filename": name,
               "size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
               "url_path": "/api/v1/images/%s/%s" % (key, name)}
        self.items.append(rec)
        return self._json(200, rec)


@pytest.fixture()
def media():
    _Media.items = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Media)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield "http://127.0.0.1:%d" % srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2)


def test_headers_carry_all_three_token_names():
    c = DashboardClient("http://x", TOKEN)
    h = c._headers()
    assert h["X-Token"] == TOKEN
    assert h["X-Dashboard-Token"] == TOKEN
    assert h["X-Ingest-Token"] == TOKEN


def test_image_upload_mapped_to_our_shape(media):
    c = DashboardClient(media, TOKEN)
    got = c.push_image_sync("factor_rotation", "board.png", b"PNGDATA", title="因子")
    assert got["ok"] is True
    assert got["key"] == "factor_rotation" and got["key2"] == ""
    assert got["url_path"] == "/api/v1/images/factor_rotation/board.png"
    assert got["sha256"] == hashlib.sha256(b"PNGDATA").hexdigest()
    assert got["images"][0]["filename"] == "board.png"


def test_wrong_token_marked_auth_failed(media):
    c = DashboardClient(media, "wrong")
    got = c.push_image_sync("t", "a.png", b"x")
    assert got["ok"] is False and got["auth_failed"] is True
    assert got["http_status"] == 401 and "token" in str(got.get("detail") or "")


def test_chinese_filename_marked_bad_filename(media):
    c = DashboardClient(media, TOKEN)
    got = c.push_image_sync("t", "因子图.png", b"x")
    assert got["ok"] is False and got.get("bad_filename") is True
    assert "ASCII" in (got.get("hint") or "")


def test_batch_keeps_reason_and_hint(media):
    """多张推送时，汇总不能把「文件名非法」吞成一句 HTTP 400。"""
    c = DashboardClient(media, TOKEN)
    got = c.push_images_sync("t", [("ok.png", b"1"), ("中文名.png", b"2")])
    assert got["ok"] is False and got["pushed"] == 1 and got["failed"] == 1
    bad = [r for r in got["results"] if not r["ok"]][0]
    assert bad["bad_filename"] is True and bad["http_status"] == 400
    assert "ASCII" in got["hint"]


def test_bundle_is_unsupported_with_message(media):
    c = DashboardClient(media, TOKEN)
    got = c.push_bundle_sync("t", b"PK\x03\x04whatever")
    assert got["ok"] is False and got.get("unsupported") is True
    assert "不解包" in got.get("message", "")


def test_embed_is_unsupported(media):
    c = DashboardClient(media, TOKEN)
    got = c.push_embed_sync("t", "k2", url="https://example.com/x")
    assert got["ok"] is False and got.get("unsupported") is True
    assert "embeds" in (got.get("message") or "")


def test_list_images_falls_back_to_task_key_path(media):
    c = DashboardClient(media, TOKEN)
    c.push_image_sync("factor_rotation", "a.png", b"1")
    c.push_image_sync("factor_rotation", "b.png", b"2")
    got = c.list_images("factor_rotation")
    assert got["ok"] is True and got["count"] == 2
    assert {i["filename"] for i in got["images"]} == {"a.png", "b.png"}
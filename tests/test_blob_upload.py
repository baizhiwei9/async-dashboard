#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""任意 Blob 上传：按内容识别 zip/gzip/HTML；一次性 Blob 按天过期清理。"""
import asyncio
import gzip
import io
import json
import zipfile
from datetime import datetime, timedelta

from async_dashboard import AsyncDashboard
from async_dashboard.bundles import (NS_BUNDLE, _parse_ts,
                                     normalize_bundle_retention)
from async_dashboard.http import Request
from async_dashboard.storage import MemoryBackend

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32
HTML = "<!doctype html><html><body><h1>每日 Blob</h1></body></html>"


def _zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


def _dash(tmp_path, **kw):
    kw.setdefault("role", "main")
    kw.setdefault("server_id", "main")
    return AsyncDashboard(MemoryBackend(), bundle_root=str(tmp_path), **kw)


def _post(api, path, body, query=None, headers=None):
    req = Request(method="POST", path=path, query=query or {},
                  headers=headers or {"content-type": "application/octet-stream"},
                  body=body, remote="127.0.0.1")
    return asyncio.run(api.handle(req))


def _get(api, path):
    req = Request(method="GET", path=path, query={}, headers={}, body=b"",
                  remote="127.0.0.1")
    return asyncio.run(api.handle(req))


# ── 1. Content-Type 不可信：按内容嗅探 ─────────────────────

def test_raw_html_blob_as_octet_stream(tmp_path):
    d = _dash(tmp_path)
    got = _post(d.api(), "/api/v1/bundles/blob_html", HTML.encode())
    assert got.status == 200, got.body
    body = json.loads(got.body.decode())
    assert body["bundle"]["kind"] == "html"
    page = _get(d.api(), "/files/bundles/blob_html/index.html")
    assert page.status == 200 and "每日 Blob".encode() in page.body


def test_raw_html_with_multibyte_char_on_sniff_boundary(tmp_path):
    """8192 字节嗅探窗口切在汉字中间时，不能把 HTML 误判成二进制。

    中文报告只要总长度跨过 8KB 就可能触发；严格 utf-8 解码会因残缺尾巴
    抛 UnicodeDecodeError，进而 400 拒收整页。
    """
    d = _dash(tmp_path)
    head = b"<!doctype html><html><body>"
    # 让第一个汉字正好从第 8191 字节开始，被 head[:8192] 切成两半
    pad = b"a" * (8191 - len(head))
    html = head + pad + "每日看板".encode("utf-8") + b"</body></html>"
    got = _post(d.api(), "/api/v1/bundles/blob_html_utf8_cut", html)
    assert got.status == 200, got.body
    body = json.loads(got.body.decode())
    assert body["bundle"]["kind"] == "html"
    assert d.bundles.data("blob_html_utf8_cut") == html


def test_binary_with_html_like_bytes_still_rejected(tmp_path):
    """窗口内部有非法字节时仍按「无法识别」拒收。

    只容忍 8192 窗口末尾被截断的 1~3 字节；若用 errors="ignore" 硬解，二进制
    里夹的 <html> 字样会漏出来，字体、打包片段这类文件就被误存成页面。
    """
    d = _dash(tmp_path)
    blob = b"\x00\xff\xfe\x01<htm" + b"\x00" + b"l><body>pseudo</body></html>"
    got = _post(d.api(), "/api/v1/bundles/blob_html_fake", blob)
    assert got.status == 400, got.body
    assert "无法识别".encode() in got.body
    assert d.bundles.info("blob_html_fake") is None


def test_gzip_html_blob(tmp_path):
    d = _dash(tmp_path)
    got = _post(d.api(), "/api/v1/bundles/blob_gz",
                gzip.compress(HTML.encode()))
    assert got.status == 200, got.body
    body = json.loads(got.body.decode())
    assert body["bundle"]["kind"] == "html"
    assert d.bundles.data("blob_gz") == HTML.encode()      # 存解压后的内容


def test_gzip_zip_blob(tmp_path):
    d = _dash(tmp_path)
    packed = _zip({"index.html": "<h1>压缩包套 gzip</h1>", "a.css": "body{}"})
    got = _post(d.api(), "/api/v1/bundles/blob_gz_zip", gzip.compress(packed))
    assert got.status == 200, got.body
    body = json.loads(got.body.decode())
    assert body["bundle"]["kind"] == "zip" and body["bundle"]["files"] == 2
    page = _get(d.api(), "/files/bundles/blob_gz_zip/index.html")
    assert page.status == 200 and "压缩包套 gzip".encode() in page.body


def test_unknown_binary_blob_rejected(tmp_path):
    d = _dash(tmp_path)
    got = _post(d.api(), "/api/v1/bundles/blob_png", PNG)
    assert got.status == 400
    assert "无法识别".encode() in got.body
    assert d.bundles.info("blob_png") is None


# ── 2. 一次性 Blob：retention_days 到期清理 ─────────────────

def test_retention_days_records_expiry(tmp_path):
    d = _dash(tmp_path)
    info = d.put_bundle("daily_blob", HTML.encode(), retention_days=1)
    assert info["retention_days"] == 1
    assert _parse_ts(info["expires_at"]) is not None
    doc = d.storage.get(NS_BUNDLE, "daily_blob")
    assert doc["retention_days"] == 1


def test_blob_body_stored_in_backend(tmp_path):
    """压缩包本体（zip_b64）落库：磁盘被清掉也能按库里这份恢复。"""
    d = _dash(tmp_path)
    d.put_bundle("stored_blob", HTML.encode(), retention_days=1)
    doc = d.storage.get(NS_BUNDLE, "stored_blob")
    assert doc["zip_b64"]
    assert d.bundles.data("stored_blob") == HTML.encode()


def test_retention_days_capped_to_one_week(tmp_path):
    d = _dash(tmp_path)
    info = d.put_bundle("long_blob", HTML.encode(), retention_days=30)
    assert info["retention_days"] == 7
    expires = _parse_ts(info["expires_at"])
    left = expires - datetime.now().astimezone()
    assert timedelta(days=6, hours=23) < left <= timedelta(days=7, seconds=5)


def test_retention_normalizer_caps_and_defaults():
    assert normalize_bundle_retention(7) == 7
    assert normalize_bundle_retention(8) == 7
    assert normalize_bundle_retention(30) == 7
    assert normalize_bundle_retention("3") == 3
    assert normalize_bundle_retention(None) == 0        # 不传 = 永久
    assert normalize_bundle_retention("abc") == 0
    assert normalize_bundle_retention(-1) == 0


def test_purge_removes_expired_only(tmp_path):
    d = _dash(tmp_path)
    d.put_bundle("daily", HTML.encode(), retention_days=1)
    d.put_bundle("report", HTML.encode())                  # 没声明保留期 = 永久
    expires = _parse_ts(d.bundles.info("daily")["expires_at"])

    fresh = d.purge_bundles(now=expires - timedelta(minutes=1))
    assert fresh["removed"] == 0 and fresh["kept"] == 2

    got = d.purge_bundles(now=expires + timedelta(seconds=1))
    assert got["removed"] == 1 and got["failed"] == 0
    assert ("daily", "") in got["removed_items"]
    assert d.bundles.info("daily") is None
    assert d.bundles.info("report") is not None             # 永久包不受影响
    tabs = {t["id"]: t for t in d.state("all")["tabs"]}
    # K1 标签页保留（地产页这类明天还要传新 K2），只撤掉过期的窗口
    assert "daily" in tabs and tabs["daily"]["panels"] == []
    assert "report" in tabs and tabs["report"]["panels"]
    assert not d.panel_exists("daily", "bundle__daily")     # 窗口也撤了


def test_api_purge_needs_token_and_clears_tab(tmp_path):
    d = _dash(tmp_path, token="tkn")
    api = d.api()
    got = _post(api, "/api/v1/bundles/api_blob", HTML.encode(),
                query={"retention_days": "1"},
                headers={"x-dashboard-token": "tkn",
                         "content-type": "application/octet-stream"})
    assert got.status == 200, got.body
    assert json.loads(got.body.decode())["bundle"]["retention_days"] == 1

    denied = _post(api, "/api/v1/bundles/purge", b"")
    assert denied.status == 401

    doc = d.storage.get(NS_BUNDLE, "api_blob")               # 时钟拨到已过期
    doc["expires_at"] = "2000-01-01T00:00:00+0800"
    d.storage.put(NS_BUNDLE, "api_blob", doc)

    done = _post(api, "/api/v1/bundles/purge", b"",
                 headers={"x-dashboard-token": "tkn"})
    assert done.status == 200, done.body
    assert json.loads(done.body.decode())["removed"] == 1
    tabs = {t["id"]: t for t in d.state("all")["tabs"]}
    # 同上：K1 保留，窗口撤掉
    assert "api_blob" in tabs and tabs["api_blob"]["panels"] == []


# ── 3. 同步时把保留期一起带给主站 ───────────────────────────

class _FakeClient:
    def __init__(self):
        self.calls = []

    def push_bundle_sync(self, tab, data, *, entry="index.html", title="",
                         panel="", retention_days=0, data_time=""):
        self.calls.append({"tab": tab, "retention": retention_days})
        return {"ok": True}


def test_sync_propagates_retention(tmp_path):
    d = _dash(tmp_path, role="distributed", server_id="nas", machine="nas")
    d.put_bundle("daily", HTML.encode(), retention_days=1)
    fake = _FakeClient()
    d.client = fake
    got = d.sync_bundles_once()
    assert got["pushed"] == 1
    assert fake.calls[0]["retention"] == 1

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""bundle push 直接吃目录 / 单个 HTML：同步网页不用先手工压 zip。

守四件事：
1. 单 HTML 连带同目录资源一起打包，页面改名 index.html，隐藏文件/缓存跳过；
2. 目录自动找入口，显式 --entry 优先；同一内容重复打包 sha 不变；
3. 已经是 zip 的原样透传（不重压）；入口不存在时明确报错；
4. 重试队列里的 bundle 路径也走同一套打包（目录/单 HTML/老 zip 都行）。
"""
import io
import os
import zipfile

import pytest

from async_dashboard import AsyncDashboard
from async_dashboard.bundles import BundleError
from async_dashboard.storage import MemoryBackend
from async_dashboard.webpage import pack_webpage

HTML = "<html><body><img src='a.png'></body></html>"


def _names(zip_bytes):
    return sorted(zipfile.ZipFile(io.BytesIO(zip_bytes)).namelist())


def _dash(tmp_path):
    return AsyncDashboard(storage=MemoryBackend(), role="distributed",
                          server_id="nas", machine="nas",
                          upstream="http://center", token="tkn")


def test_single_html_packs_siblings(tmp_path):
    (tmp_path / "report.html").write_text(HTML, encoding="utf-8")
    (tmp_path / "a.png").write_bytes(b"\x89PNG fake")
    (tmp_path / ".hidden").write_text("no")
    cache = tmp_path / "__pycache__"
    cache.mkdir()
    (cache / "x.pyc").write_bytes(b"no")
    data, meta = pack_webpage(str(tmp_path / "report.html"))
    assert meta["kind"] == "html" and meta["entry"] == "index.html"
    assert meta["skipped"] == 2
    zf = zipfile.ZipFile(io.BytesIO(data))
    assert sorted(zf.namelist()) == ["a.png", "index.html"]
    assert zf.read("index.html").decode() == HTML


def test_directory_picks_entry_and_is_deterministic(tmp_path):
    (tmp_path / "a.html").write_text("<html>a</html>", encoding="utf-8")
    (tmp_path / "report.html").write_text(HTML, encoding="utf-8")
    (tmp_path / "a.png").write_bytes(b"png")
    data, meta = pack_webpage(str(tmp_path))
    assert meta["kind"] == "dir" and meta["entry"] == "report.html"
    assert meta["files"] == 3
    again, _ = pack_webpage(str(tmp_path))
    assert again == data                                  # 时间戳固定，sha 不变
    data2, meta2 = pack_webpage(str(tmp_path), entry="a.html")
    assert meta2["entry"] == "a.html"


def test_zip_passthrough_and_bad_entry(tmp_path):
    src = tmp_path / "src.zip"
    with zipfile.ZipFile(src, "w") as zf:
        zf.writestr("report.html", HTML)
        zf.writestr("a.png", b"png")
    raw = src.read_bytes()
    got, meta = pack_webpage(str(src))
    assert got == raw and meta["kind"] == "zip"
    assert meta["entry"] == "report.html"
    got2, meta2 = pack_webpage(str(src), entry="report.html")
    assert got2 == raw and meta2["entry"] == "report.html"
    with pytest.raises(BundleError):
        pack_webpage(str(src), entry="nope.html")


def test_gzip_passthrough(tmp_path):
    f = tmp_path / "today.html.gz"
    f.write_bytes(__import__("gzip").compress(HTML.encode()))
    got, meta = pack_webpage(str(f))
    assert got == f.read_bytes() and meta["kind"] == "gzip"
    assert meta["entry"] == "index.html"


def test_bad_inputs(tmp_path):
    with pytest.raises(BundleError):
        pack_webpage(str(tmp_path / "missing.html"))
    f = tmp_path / "a.txt"
    f.write_text("hello")
    with pytest.raises(BundleError):
        pack_webpage(str(f))
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(BundleError):
        pack_webpage(str(empty))


def test_retry_packs_bundle_directory(tmp_path, monkeypatch):
    page = tmp_path / "site"
    page.mkdir()
    (page / "report.html").write_text(HTML, encoding="utf-8")
    (page / "a.png").write_bytes(b"png")
    dash = _dash(tmp_path)
    doc = dash.enqueue_retry("bundle", tab="rep", file=str(page),
                             entry="", title="日报")
    dash.retries.storage.put("retry", doc["id"], dict(doc, next_at=0))
    seen = {}

    def fake_push(tab, data, entry="", title="", panel="",
                  retention_days=0, data_time=""):
        seen.update(tab=tab, entry=entry, names=_names(data), title=title)
        return {"ok": True}

    monkeypatch.setattr(dash.client, "push_bundle_sync", fake_push)
    got = dash.process_retries()
    assert got["done"] == 1
    assert seen == {"tab": "rep", "entry": "report.html",
                    "names": ["a.png", "report.html"], "title": "日报"}

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""服务端图片保留期：默认 7 天、上限 31 天、到期自动删。

覆盖四件事：
1. 保留天数归一（非法/负数回落默认，超过 31 压到 31，0 = 关）；
2. ``purge_images`` 只删过期的，文件与登记行一起删；
3. ``image_purge_worker(once=True)`` 能跑一轮，关掉时不删；
4. API：``POST /api/v1/images/purge`` 要 token，``GET /api/v1/images`` 带 retention_days。
"""
import asyncio
import json
from datetime import datetime, timedelta

from async_dashboard import AsyncDashboard
from async_dashboard.bundles import (DEFAULT_IMAGE_RETENTION_DAYS,
                                     MAX_IMAGE_RETENTION_DAYS, BundleStore,
                                     normalize_retention_days)
from async_dashboard.http import Request
from async_dashboard.storage import MemoryBackend

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


def _req(method="GET", path="/", query=None, headers=None, body=b"",
         remote="10.0.0.9"):
    return Request(method=method, path=path, query=query or {},
                   headers=headers or {}, body=body, remote=remote)


def _get(api, **kw):
    return asyncio.run(api.handle(_req(**kw)))


def _backdate(store, tab, name, days_ago):
    key = "%s/%s" % (tab, name)
    doc = store.storage.get("images", key)
    doc["uploaded_at"] = (datetime.now() - timedelta(days=days_ago)) \
        .strftime("%Y-%m-%dT%H:%M:%S%z")
    store.storage.put("images", key, doc)
    return doc


# ── 1. 归一 ─────────────────────────────────────────────────

def test_retention_days_normalized():
    assert normalize_retention_days(None) == DEFAULT_IMAGE_RETENTION_DAYS == 28
    assert normalize_retention_days(3) == 3
    assert normalize_retention_days("5") == 5
    assert MAX_IMAGE_RETENTION_DAYS == 28                                 # 4 周（一个月）
    assert normalize_retention_days(MAX_IMAGE_RETENTION_DAYS + 23) == 28  # 超过压到上限
    assert normalize_retention_days(0) == 0                              # 关掉
    assert normalize_retention_days(-3) == 28                            # 负数回落默认
    assert normalize_retention_days("oops") == 28


def test_dashboard_default_env_and_param(monkeypatch):
    assert AsyncDashboard(MemoryBackend()).image_retention_days == 28
    monkeypatch.setenv("ASYNC_DASHBOARD_IMAGE_RETENTION_DAYS", "2")
    assert AsyncDashboard(MemoryBackend()).image_retention_days == 2
    assert AsyncDashboard(MemoryBackend(), image_retention_days=5) \
        .image_retention_days == 5                                    # 参数压过环境
    assert AsyncDashboard(MemoryBackend(), image_retention_days=21) \
        .image_retention_days == 21                                   # 3 周可用
    assert AsyncDashboard(MemoryBackend(), image_retention_days=90) \
        .image_retention_days == 28                                   # 超上限压到 28（4 周）


# ── 2. 清理 ─────────────────────────────────────────────────

def test_purge_removes_expired_only(tmp_path):
    store = BundleStore(MemoryBackend(), str(tmp_path), image_retention_days=7)
    store.put_images("t1", [("old.png", PNG), ("fresh.png", PNG)])
    _backdate(store, "t1", "old.png", 30)
    got = store.purge_images()
    assert got["removed"] == 1 and got["kept"] == 1 and got["days"] == 7
    names = {d["name"] for d in store.images("t1")}
    assert names == {"fresh.png"}
    # 图片按月分桶：<tab>/<YYYY-MM>/<文件名>
    from async_dashboard.bundles import _find_image
    assert not _find_image(str(tmp_path / "t1"), "old.png")
    assert _find_image(str(tmp_path / "t1"), "fresh.png")


def test_purge_disabled_keeps_everything(tmp_path):
    store = BundleStore(MemoryBackend(), str(tmp_path), image_retention_days=0)
    store.put_images("t1", [("old.png", PNG)])
    _backdate(store, "t1", "old.png", 60)
    got = store.purge_images()
    assert got["skipped"] == "disabled" and got["removed"] == 0
    assert store.images("t1")


def test_purge_without_timestamp_is_kept(tmp_path):
    store = BundleStore(MemoryBackend(), str(tmp_path))
    store.put_images("t1", [("x.png", PNG)])
    key = "images", "t1/x.png"
    doc = store.storage.get(*key)
    doc.pop("uploaded_at", None)
    doc.pop("updated_at", None)
    store.storage.put(*key, doc)
    got = store.purge_images()
    assert got["removed"] == 0 and got["kept"] == 1


def test_worker_once(tmp_path):
    dash = AsyncDashboard(MemoryBackend(), bundle_root=str(tmp_path),
                          image_retention_days=7, role="main")
    dash.put_images("t1", [("old.png", PNG)], register=False)
    _backdate(dash.bundles, "t1", "old.png", 10)
    got = dash.image_purge_worker(once=True)
    assert got["removed"] == 1
    off = AsyncDashboard(MemoryBackend(), bundle_root=str(tmp_path),
                         image_retention_days=0, role="main")
    assert off.image_purge_worker(once=True) == {"skipped": "disabled"}


# ── 3. API ──────────────────────────────────────────────────

def test_api_purge_needs_token_and_reports_retention(tmp_path):
    dash = AsyncDashboard(MemoryBackend(), bundle_root=str(tmp_path),
                          token="tkn", image_retention_days=7,
                          role="main", server_id="main")
    dash.put_images("t1", [("old.png", PNG)], register=False)
    _backdate(dash.bundles, "t1", "old.png", 30)
    api = dash.api()
    denied = _get(api, method="POST", path="/api/v1/images/purge")
    assert denied.status == 401
    got = _get(api, method="POST", path="/api/v1/images/purge",
               headers={"x-dashboard-token": "tkn"})
    assert got.status == 200
    body = json.loads(got.body.decode())
    assert body["ok"] and body["removed"] == 1
    assert body["retention_days"] == 7 and body["days"] == 7
    listed = json.loads(_get(api, path="/api/v1/images",
                             headers={"x-dashboard-token": "tkn"}).body.decode())
    assert listed["retention_days"] == 7 and listed["count"] == 0

def test_put_bundle_store_blob_false_keeps_db_meta_only(tmp_path):
    """store_blob=False：库里只留元数据，正文在磁盘上；同步要的 zip 现场打。"""
    from async_dashboard import AsyncDashboard
    import hashlib
    import zipfile
    import io

    d = AsyncDashboard(MemoryBackend(), role="distributed", server_id="NAS",
                       bundle_root=str(tmp_path), machine="NAS")
    page = "<html><body><h1>报告</h1><p>正文</p></body></html>".encode("utf-8")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("index.html", page)
    data = buf.getvalue()
    d.put_bundle("p_bond", data, panel="t__report__20261220", store_blob=False)
    doc = d.storage.get("bundles", "p_bond/t__report__20261220") or {}
    assert doc, doc
    assert "zip_b64" not in doc
    assert doc.get("store_blob") is False
    assert doc["sha256"] == hashlib.sha256(data).hexdigest()
    # 磁盘上有文件
    assert (tmp_path / "p_bond" / "t__report__20261220" / "index.html").is_file()
    # 现打 zip 能还原出同一份内容
    again = d.bundles.data("p_bond", "t__report__20261220")
    assert again and "报告" in zipfile.ZipFile(io.BytesIO(again)).read(
        "index.html").decode("utf-8")


def test_write_queue_is_single_writer(tmp_path):
    """落盘写统一排在写队列里：并发调用不会同时写（顺序执行）。"""
    import threading
    import time
    from async_dashboard import AsyncDashboard

    d = AsyncDashboard(MemoryBackend(), role="distributed", server_id="NAS",
                       bundle_root=str(tmp_path), machine="NAS")
    active = {"n": 0, "max": 0}
    guard = threading.Lock()

    def job(i):
        with guard:
            active["n"] += 1
            active["max"] = max(active["max"], active["n"])
        time.sleep(0.02)
        with guard:
            active["n"] -= 1
        return i

    got = {}
    def call(i):
        got[i] = d.bundles._writer.submit(job, i)

    ts = [threading.Thread(target=call, args=(i,)) for i in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sorted(got) == list(range(6))
    assert active["max"] == 1


def test_purge_bundle_dirs_by_file_time(tmp_path):
    """网页包目录按文件时间清理：库里没行也照样清。"""
    from async_dashboard.bundles import BundleStore, EXTRACT_META
    import os
    import time

    store = BundleStore(MemoryBackend(), str(tmp_path))
    old_dir = tmp_path / "p_bond" / "t__report__20261001"
    old_dir.mkdir(parents=True)
    (old_dir / "index.html").write_text("<h1>old</h1>", encoding="utf-8")
    meta = old_dir / EXTRACT_META
    meta.write_text("{}", encoding="utf-8")
    stale = time.time() - 40 * 86400
    os.utime(meta, (stale, stale))
    fresh_dir = tmp_path / "p_bond" / "t__report__20261220"
    fresh_dir.mkdir(parents=True)
    (fresh_dir / "index.html").write_text("<h1>new</h1>", encoding="utf-8")
    (fresh_dir / EXTRACT_META).write_text("{}", encoding="utf-8")

    got = store.purge_bundle_dirs(days=28)
    assert got["removed"] == 1
    assert not old_dir.exists()
    assert fresh_dir.exists()

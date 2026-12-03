#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""上传优先级测试：**网页先上、数据随后、图片最后**。

对应「先让人那头展示出来，图片不着急」：

    1. 一轮里的顺序是 retries → bundles（网页包）→ pages（标签/窗口）
       → data（事实行）→ images
    2. 页面或数据这一轮还有失败 → 图片让路，不推（``skipped="pages_pending"``）
    3. ``images=False`` 直接不推图（``skipped="images_off"``）
    4. ``images_after_pages=False`` 取消让路，页面有失败也照推图片
    5. 重试队列里同一批 bundle 排在 image 前面
"""
import io
import zipfile

from async_dashboard import AsyncDashboard
from async_dashboard.retry import NS_RETRY
from async_dashboard.storage import MemoryBackend


def _dash(**kw):
    kw.setdefault("role", "distributed")
    kw.setdefault("server_id", "nas")
    return AsyncDashboard(MemoryBackend(), **kw)


def _stub(monkeypatch, d, calls, *, bundles_failed=0, pages_failed=0,
          data_failed=0, image_failed=0):
    def retries(*_a, **_k):
        calls.append("retries")
        return {"ok": True}

    def bundles(*_a, **_k):
        calls.append("bundles")
        return {"ok": bundles_failed == 0, "failed": bundles_failed}

    def pages(*_a, **_k):
        calls.append("pages")
        return {"ok": pages_failed == 0, "failed": pages_failed}

    def data(*_a, **_k):
        calls.append("data")
        return {"ok": data_failed == 0, "failed": data_failed}

    def images(*_a, **_k):
        calls.append("images")
        return {"ok": image_failed == 0, "failed": image_failed}

    monkeypatch.setattr(d, "process_retries", retries)
    monkeypatch.setattr(d, "sync_bundles_once", bundles)
    monkeypatch.setattr(d, "sync_pages_once", pages)
    monkeypatch.setattr(d, "sync_pending", data)
    monkeypatch.setattr(d, "sync_images_once", images)


def test_order_pages_then_data_then_images(monkeypatch):
    d, calls = _dash(), []
    _stub(monkeypatch, d, calls)
    got = d.sync_worker(once=True)
    assert calls == ["retries", "bundles", "pages", "data", "images"]
    assert got["order"] == ["retries", "bundles", "pages", "data", "images"]
    assert "bundles" in got and "pages" in got and "images" in got


def test_images_deferred_when_pages_structure_fails(monkeypatch):
    d, calls = _dash(), []
    _stub(monkeypatch, d, calls, pages_failed=1)
    got = d.sync_worker(once=True)
    assert "images" not in calls
    assert got["images"]["skipped"] == "pages_pending"


def test_images_deferred_when_pages_fail(monkeypatch):
    d, calls = _dash(), []
    _stub(monkeypatch, d, calls, bundles_failed=2)
    got = d.sync_worker(once=True)
    assert "images" not in calls
    assert got["images"]["skipped"] == "pages_pending"
    assert got["images"]["pushed"] == 0


def test_images_deferred_when_data_fails(monkeypatch):
    d, calls = _dash(), []
    _stub(monkeypatch, d, calls, data_failed=1)
    got = d.sync_worker(once=True)
    assert "images" not in calls
    assert got["images"]["skipped"] == "pages_pending"


def test_no_images_flag(monkeypatch):
    d, calls = _dash(), []
    _stub(monkeypatch, d, calls)
    got = d.sync_worker(once=True, images=False)
    assert "images" not in calls
    assert got["images"]["skipped"] == "images_off"


def test_images_now_overrides_waiting(monkeypatch):
    d, calls = _dash(), []
    _stub(monkeypatch, d, calls, bundles_failed=1)
    got = d.sync_worker(once=True, images_after_pages=False)
    assert calls == ["retries", "bundles", "pages", "data", "images"]
    assert got["images"].get("skipped") is None


def test_retries_push_bundle_before_image(monkeypatch, tmp_path):
    d = _dash(upstream="http://127.0.0.1:9", token="t")
    order = []

    class FakeClient:
        def push_bundle_sync(self, *a, **k):
            order.append("bundle")
            return {"ok": True}

        def push_image_sync(self, *a, **k):
            order.append("image")
            return {"ok": True}

    d.client = FakeClient()
    img = tmp_path / "a.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    zpath = tmp_path / "a.zip"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("index.html", "<html>ok</html>")
    zpath.write_bytes(buf.getvalue())
    # 先排图片、再排网页包：到期的批次里仍然 bundle 先推
    d.retries.add("image", tab="t1", name="a.png", file=str(img), delay=1)
    d.retries.add("bundle", tab="t1", file=str(zpath), entry="index.html", delay=1)
    for doc in d.retries.list("pending"):          # 立刻到期
        doc["next_at"] = 0
        d.retries.storage.put(NS_RETRY, str(doc["id"]), doc)
    got = d.process_retries()
    assert order == ["bundle", "image"]
    assert got["done"] == 2
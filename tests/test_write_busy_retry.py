#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""写文件忙 → 429 + Retry-After；客户端排队稍后再推。

四组断言：
1. 闸门：同一时刻只放一个写文件任务，第二个立刻 False；
2. 服务端：闸门被占时 POST bundle / image 回 429 + Retry-After + retry_after，
   放开后同一条请求能成功；`GET /api/v1/write-status` 能查忙碌状态；
3. 客户端：收到 429 的结果带 `busy` / `retry_after`（解析 Retry-After 头）；
4. 重试队列：add / due / reschedule（按服务端时间）/ 超次数标 dead / 成功后 done；
   `process_retries` 忙时重排、放开后推成功；本地文件没了直接 dead。
"""
import asyncio
import io
import json
import urllib.error
import zipfile
from email.message import Message as EmailMessage

from async_dashboard import AsyncDashboard
from async_dashboard.busy import WriteGate, normalize_retry_after
from async_dashboard.client import DashboardClient
from async_dashboard.http import Request
from async_dashboard.retry import RetryQueue
from async_dashboard.storage import MemoryBackend

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


def _zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("index.html", "<html><body>ok</body></html>")
    return buf.getvalue()


ZIP = _zip_bytes()


def _req(method="GET", path="/", query=None, headers=None, body=b"",
         remote="10.0.0.9"):
    return Request(method=method, path=path, query=query or {},
                   headers=headers or {}, body=body, remote=remote)


def _call(api, **kw):
    return asyncio.run(api.handle(_req(**kw)))


def _dash(tmp_path, **kw):
    kw.setdefault("token", "tkn")
    return AsyncDashboard(MemoryBackend(), bundle_root=str(tmp_path), **kw)


AUTH = {"x-dashboard-token": "tkn"}


def test_retry_after_normalized():
    assert normalize_retry_after(None) == 300
    assert normalize_retry_after("120") == 120
    assert normalize_retry_after(3) == 30          # 太小抬到 30 秒
    assert normalize_retry_after(-1) == 300
    assert normalize_retry_after("x") == 300


def test_gate_only_one_writer():
    gate = WriteGate(60)
    assert gate.try_enter("image") and gate.busy
    assert gate.try_enter("bundle") is False
    st = gate.status()
    assert st["busy"] and st["kind"] == "image" and st["retry_after"] == 60
    gate.leave()
    assert not gate.busy and gate.try_enter("bundle")


def test_server_returns_429_with_retry_after(tmp_path):
    dash = _dash(tmp_path, write_retry_after=120)
    api = dash.api()
    assert dash.write_gate.try_enter("image")          # 假装另一个任务在写
    try:
        got = _call(api, method="POST", path="/api/v1/bundles/rep", body=ZIP,
                    headers={**AUTH, "content-type": "application/zip"})
        assert got.status == 429
        assert got.headers.get("Retry-After") == "120"
        body = json.loads(got.body.decode())
        assert body["busy"] is True and body["retry_after"] == 120
        assert body["reason"] == "file_write_in_progress"
        got = _call(api, method="POST", path="/api/v1/images/rep",
                    query={"name": "a.png"}, body=PNG,
                    headers={**AUTH, "content-type": "image/png"})
        assert got.status == 429 and got.headers.get("Retry-After") == "120"
        status = json.loads(_call(api, path="/api/v1/write-status",
                                  headers=AUTH).body.decode())
        assert status["busy"] is True and status["retry_after"] == 120
    finally:
        dash.write_gate.leave()
    ok = _call(api, method="POST", path="/api/v1/bundles/rep", body=ZIP,
               headers={**AUTH, "content-type": "application/zip"})
    assert ok.status == 200
    assert not dash.write_gate.busy                   # 成功路径也要放锁


def test_client_marks_busy_from_429():
    err = urllib.error.HTTPError(
        "http://x/api", 429, "Too Many Requests",
        EmailMessage(), None)
    err.read = lambda: json.dumps({"ok": False, "busy": True,
                                   "retry_after": 90}).encode()
    got = DashboardClient._http_error(err)
    assert got["ok"] is False and got["busy"] is True
    assert got["retry_after"] == 90 and got["http_status"] == 429


def test_retry_queue_lifecycle(tmp_path):
    q = RetryQueue(MemoryBackend(), max_attempts=2, default_delay=300)
    doc = q.add("image", tab="t", name="a.png", file=str(tmp_path / "a.png"))
    assert q.list("pending") and q.due(now=doc["next_at"] + 1)
    assert not q.due(now=doc["next_at"] - 1)
    q.reschedule(doc["id"], 5, "busy")
    got = [d for d in q.list("pending") if d["id"] == doc["id"]][0]
    assert got["attempts"] == 1 and got["last_error"] == "busy"
    q.reschedule(doc["id"], 5, "busy again")
    dead = [d for d in q.list("dead") if d["id"] == doc["id"]][0]
    assert dead["attempts"] == 2                       # 到上限判死
    assert q.stats()["dead"] == 1


def test_process_retries_busy_then_ok(tmp_path, monkeypatch):
    f = tmp_path / "a.png"
    f.write_bytes(PNG)
    dash = _dash(tmp_path, upstream="http://center", token="tkn")
    doc = dash.enqueue_retry("image", tab="t1", name="a.png", file=str(f))
    doc = dict(doc, next_at=0)
    dash.retries.storage.put("retry", doc["id"], doc)      # 直接到期，不等 5 分钟
    waits = []

    def fake_push(tab, name, data, title="", **kw):
        waits.append((tab, name, len(data)))
        if len(waits) == 1:
            return {"ok": False, "busy": True, "retry_after": 77}
        return {"ok": True}

    monkeypatch.setattr(dash.client, "push_image_sync", fake_push)
    got = dash.process_retries()
    assert got["rescheduled"] == 1 and got["done"] == 0
    pending = [d for d in dash.retries.list("pending") if d["id"] == doc["id"]][0]
    assert pending["next_at"] > 0
    # 到期后再来一次：这次服务端不忙
    dash.retries.storage.put("retry", pending["id"], dict(pending, next_at=0))
    got = dash.process_retries()
    assert got["done"] == 1
    assert dash.retries.stats().get("pending", 0) == 0


def test_process_retries_missing_file_is_dead(tmp_path):
    dash = _dash(tmp_path, upstream="http://center", token="tkn")
    doc = dash.enqueue_retry("bundle", tab="rep", file=str(tmp_path / "gone.zip"))
    dash.retries.storage.put("retry", doc["id"], dict(doc, next_at=0))
    got = dash.process_retries()
    assert got["dead"] == 1
    assert [d for d in dash.retries.list("dead") if d["id"] == doc["id"]]
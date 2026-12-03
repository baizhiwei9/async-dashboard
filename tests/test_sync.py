#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""同步账本 + 分布式 Task 测试：pending → synced、失败重试、当天状态查询。"""
import json

from async_dashboard import AsyncDashboard
from async_dashboard.storage import MemoryBackend
from async_dashboard.sync import SyncLedger


def _dash(role="main", server_id="main", upstream="", token="", targets=None):
    return AsyncDashboard(MemoryBackend(), role=role, server_id=server_id,
                          upstream=upstream, token=token,
                          sync_targets=targets or [])


def test_publish_marks_pending_then_synced_on_main():
    d = _dash()
    got = d.publish_payload({"domain": "task_a", "rows": [
        {"date": "2026-12-03", "metric": "m1", "value_num": 1},
        {"date": "2026-12-03", "metric": "m2", "value_num": 2}]})
    assert got["written"] == 2
    st = d.sync_status(date="2026-12-03")
    assert st["total"] == 1 and st["synced"] == 1 and st["all_synced"] is True
    e = st["entries"][0]
    assert e["domain"] == "task_a" and e["synced"] is True
    assert e["status"] == "synced" and e["synced_at"]


def test_distributed_without_upstream_stays_pending():
    d = _dash(role="distributed", server_id="nas")
    d.publish_payload({"domain": "task_b", "rows": [
        {"date": "2026-12-03", "metric": "m", "value_num": 1}]})
    st = d.sync_status(date="2026-12-03")
    assert st["synced"] == 0 and st["pending"] == 1
    assert st["all_synced"] is False
    assert st["entries"][0]["synced"] is False


def test_distributed_sync_pending_marks_synced():
    main = _dash()
    main.upstream = ""
    # 主服务端用内存后端，直接把分布式写进去模拟一次成功同步
    dist = _dash(role="distributed", server_id="nas")
    dist.publish_payload({"domain": "task_c", "rows": [
        {"date": "2026-12-03", "metric": "m", "value_num": 5}]})
    # 模拟 sync_pending 成功路径：手工调用 mark_synced
    dist.ledger.mark_synced("task_c", "2026-12-03", "main", detail="test")
    st = dist.sync_status(date="2026-12-03")
    assert st["synced"] == 1 and st["all_synced"] is True
    assert st["entries"][0]["attempts"] == 1


def test_failed_then_retry_keeps_attempts():
    d = _dash(role="distributed", server_id="nas")
    d.publish_payload({"domain": "task_d", "rows": [
        {"date": "2026-12-03", "metric": "m", "value_num": 1}]})
    d.ledger.mark_failed("task_d", "2026-12-03", "main", error="timeout")
    st = d.sync_status(date="2026-12-03")
    assert st["failed"] == 1
    e = st["entries"][0]
    assert e["synced"] is False and e["attempts"] == 1 and "timeout" in e["last_error"]
    d.ledger.mark_synced("task_d", "2026-12-03", "main")
    e = d.sync_status(date="2026-12-03")["entries"][0]
    assert e["synced"] is True and e["attempts"] == 2 and e["last_error"] == ""


def test_sync_pending_skips_without_client():
    d = _dash(role="distributed", server_id="nas")
    d.publish_payload({"domain": "task_e", "rows": [
        {"date": "2026-12-03", "metric": "m", "value_num": 1}]})
    got = d.sync_pending(date="2026-12-03")
    assert got["skipped"] == "no target"
    assert got["pending"] >= 1


def test_distributed_task_wrapper():
    d = _dash(role="distributed", server_id="nas")
    with d.task("task_f", date="2026-12-03") as t:
        t.publish({"domain": "task_f", "rows": [
            {"date": "2026-12-03", "metric": "m", "value_num": 9}]})
        got = t.status()
        assert got["total"] == 1 and got["all_synced"] is False
        assert t.publish({"domain": "task_f", "rows": []})["written"] == 0


def test_ledger_extra_target():
    d = _dash(role="distributed", server_id="nas",
              targets=[{"name": "backup", "url": "http://127.0.0.1:1/api"}])
    d.publish_payload({"domain": "task_g", "rows": [
        {"date": "2026-12-03", "metric": "m", "value_num": 1}]})
    st = d.sync_status(date="2026-12-03")
    targets = {e["target"] for e in st["entries"]}
    assert targets == {"main", "backup"}
    assert all(e["synced"] is False for e in st["entries"])


def test_sqlite_sync_view(tmp_path):
    from async_dashboard.backends.sqlite import SqliteBackend
    be = SqliteBackend(str(tmp_path / "dash.db"))
    led = SyncLedger(be, "nas")
    led.mark_pending("task_h", "2026-12-03", rows=3)
    be.put("sync_state", "nas|task_i|2026-12-03|main",
           {"server": "nas", "domain": "task_i", "date": "2026-12-03",
            "target": "main", "status": "synced", "synced": True, "rows": 1,
            "attempts": 1, "synced_at": "2026-12-03T10:00:00", "last_error": "{}"})
    import sqlite3
    conn = sqlite3.connect(str(tmp_path / "dash.db"))
    rows = conn.execute(
        "SELECT domain, status, synced FROM sync_state ORDER BY domain").fetchall()
    assert ("task_h", "pending", 0) in rows
    assert ("task_i", "synced", 1) in rows
    pending = conn.execute("SELECT COUNT(*) FROM sync_state WHERE synced = 0").fetchone()[0]
    assert pending == 1
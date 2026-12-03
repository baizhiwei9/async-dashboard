#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""口令门与同步配额策略的测试。

覆盖：
1. 口令门：配了口令后没 Cookie 看不了页面/接口，口令对了才给 Cookie；
2. 配额：当天已经成功够 2 次 → 标 skipped 不再推；
3. 空态：一次都没成功时，允许多次尝试（超时/对端在忙也能送达）。
"""
import asyncio

from async_dashboard import AsyncDashboard
from async_dashboard.gate import PageGate
from async_dashboard.http import Request
from async_dashboard.storage import MemoryBackend
from async_dashboard.sync import SyncLedger, SyncPolicy


def _req(method="GET", path="/", query=None, headers=None, body=b"",
         remote="10.0.0.9"):
    return Request(method=method, path=path, query=query or {},
                   headers=headers or {}, body=body, remote=remote)


def _get(api, **kw):
    return asyncio.run(api.handle(_req(**kw)))


def test_gate_basics():
    gate = PageGate("demo-pass")
    assert gate.enabled
    assert gate.ok_password("demo-pass") and not gate.ok_password("654320")
    tok = gate.issue()
    assert gate.valid(tok) and not gate.valid("123.bad")
    assert "password" in gate.login_page()


def test_page_requires_login_then_cookie_works():
    dash = AsyncDashboard(MemoryBackend(), password="demo-pass")
    api = dash.api()
    page = _get(api, path="/")
    assert page.status == 401 and "口令".encode() in page.body
    assert _get(api, path="/api/v1/health").status == 200      # 探活放行
    bad = _get(api, method="POST", path="/login",
               headers={"content-type": "application/x-www-form-urlencoded"},
               body=b"password=nope")
    assert bad.status == 401
    ok = _get(api, method="POST", path="/login",
              headers={"content-type": "application/x-www-form-urlencoded"},
              body=b"password=demo-pass")
    assert ok.status == 302 and "ad_session=" in ok.headers.get("Set-Cookie", "")
    cookie = ok.headers["Set-Cookie"].split(";")[0]
    good = _get(api, path="/", headers={"cookie": cookie})
    assert good.status == 200 and b"<!doctype html>" in good.body.lower()


def test_policy_quota_rules():
    p = SyncPolicy(daily_limit=2)
    assert p.allow(0, 0) == (True, "empty")        # 还没成功过：允许试
    assert p.allow(0, 29)[0] is True               # 空态尝试上限内
    assert p.allow(0, 30)[0] is False              # 空态也防死循环
    assert p.allow(1, 0) == (True, "filled")       # 已有数据：还能覆盖一次
    assert p.allow(2, 0)[0] is False               # 有数据 + 已 2 次：停手
    assert p.allow(2, 0)[1] == "daily_limit"


def test_ledger_counts_success_and_skip():
    led = SyncLedger(MemoryBackend(), "local", "local")
    led.mark_pending("clearance_cycle", "2026-12-03", rows=3)
    led.mark_synced("clearance_cycle", "2026-12-03", rows=3)
    assert led.entries(domain="clearance_cycle")[0].ok_count == 1
    led.mark_synced("clearance_cycle", "2026-12-03", rows=3)
    e = led.entries(domain="clearance_cycle")[0]
    assert e.ok_count == 2 and e.attempts == 2
    led.mark_pending("clearance_cycle", "2026-12-03", rows=3)
    assert led.entries(domain="clearance_cycle")[0].ok_count == 2   # pending 不清零
    led.skip("clearance_cycle", "2026-12-03", reason="daily_limit")
    e = led.entries(domain="clearance_cycle")[0]
    assert e.status == "skipped" and e.ok_count == 2


def test_sync_pending_stops_after_limit():
    dash = AsyncDashboard(MemoryBackend(), role="distributed", server_id="local",
                          upstream="http://127.0.0.1:1", sync_policy=SyncPolicy())
    for _ in range(2):
        dash.ledger.mark_synced("clearance_cycle", "2026-12-03", rows=1)
    dash.ledger.mark_pending("clearance_cycle", "2026-12-03", rows=1)
    got = dash.sync_pending(domain="clearance_cycle", date="2026-12-03")
    assert got["skipped"] == "daily_limit"
    assert got["quota"].get("clearance_cycle") == "daily_limit"
    led = dash.ledger.entries(domain="clearance_cycle")[0]
    assert led.status == "skipped"
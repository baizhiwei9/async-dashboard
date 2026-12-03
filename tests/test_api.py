#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""读写 API 端到端测试：消息、事实、长轮询、鉴权、主/分布式同步。"""
import asyncio
import json

from async_dashboard import AsyncDashboard, Message, Panel
from async_dashboard.client import DashboardClient
from async_dashboard.http import AsyncHTTPServer
from async_dashboard.storage import MemoryBackend


async def _start(dash, token=""):
    srv = AsyncHTTPServer("127.0.0.1", 0, dash.api().handle)
    await srv.start()
    if token:
        pass
    return srv


def _client(srv, token="", server_id=""):
    return DashboardClient("http://127.0.0.1:%d" % srv.port_actual, token,
                           timeout=5.0, server_id=server_id)


def test_message_and_state_roundtrip():
    async def run():
        dash = AsyncDashboard(MemoryBackend(), title="API 测试")
        srv = await _start(dash)
        try:
            c = _client(srv)
            got = await c.push_message(Message(
                tab_id="t1", tab_title="标签一", mode="replace",
                panels=[Panel(id="p1", label_id="t1", kind="iframe",
                              source="/reports/a.html")]))
            assert got.get("ok") and got["added"] == 1
            st = await c.state()
            assert st["tabs"][0]["id"] == "t1"
            assert st["tabs"][0]["panels"][0]["source"] == "/reports/a.html"
            tabs = await c.tabs()
            assert tabs["tabs"][0]["title"] == "标签一"
            html = await c.get("/")
            assert "<!doctype html>" in html.get("raw", "").lower()
        finally:
            await srv.close()
    asyncio.run(run())


def test_publish_facts_and_events():
    async def run():
        dash = AsyncDashboard(MemoryBackend())
        srv = await _start(dash)
        try:
            c = _client(srv)
            got = await c.publish({"domain": "clearance_cycle", "source": "case/x",
                                   "rows": [{"date": "2026-12-02", "metric": "m1",
                                             "entity": "510300.SH", "value_num": 5}]})
            assert got.get("ok") and got["written"] == 1
            facts = await c.facts(domain="clearance_cycle")
            assert facts["count"] == 1
            ev = await c.wait_events(0, 1)
            assert ev["changed"] is True and ev["revision"] >= 1
            same = await c.wait_events(ev["revision"], 1)
            assert same["changed"] is False
        finally:
            await srv.close()
    asyncio.run(run())


def test_write_requires_token():
    async def run():
        dash = AsyncDashboard(MemoryBackend(), token="s3cret")
        srv = await _start(dash)
        try:
            bad = _client(srv, "")
            got = await bad.push_message(Message(tab_id="x", panels=[]))
            assert got.get("ok") is False and "401" in got.get("error", "")
            good = _client(srv, "s3cret")
            got = await good.push_message(Message(tab_id="x", panels=[]))
            assert got.get("ok") is True
        finally:
            await srv.close()
    asyncio.run(run())


def test_distributed_sync_to_main():
    async def run():
        main = AsyncDashboard(MemoryBackend(), role="main", server_id="main",
                              token="tok")
        srv = await _start(main)
        try:
            dist = AsyncDashboard(MemoryBackend(), role="distributed", server_id="nas",
                                  upstream="http://127.0.0.1:%d" % srv.port_actual,
                                  token="tok")
            dist.write_message(Message(tab_id="nas_tab", server_id="nas",
                                       panels=[Panel(id="p", label_id="nas_tab",
                                                     kind="html", content="<b>NAS</b>")]))
            await asyncio.to_thread(dist.publish_payload, {
                "domain": "nas", "rows": [
                    {"date": "2026-12-02", "metric": "m", "value_num": 1}]})
            got = await asyncio.to_thread(dist.sync_once)
            assert got.get("ok") is True, got
            st = main.state("all")
            assert [t["id"] for t in st["tabs"]] == ["nas_tab"]
            assert main.facts(server="nas")
            # 分布式本地只看自己
            assert [t["id"] for t in dist.tabs("nas")] == ["nas_tab"]
        finally:
            await srv.close()
    asyncio.run(run())


def test_drain():
    async def run():
        dash = AsyncDashboard(MemoryBackend(), role="main", server_id="main",
                              token="tok")
        srv = await _start(dash)
        try:
            dash.publish_payload({"server": "nas", "domain": "x", "rows": [
                {"date": "2026-12-02", "metric": "m", "value_num": 2}]})
            c = _client(srv, "tok")
            got = await c.get("/api/v1/drain", server="nas", limit=10)
            assert got["count"] == 1 and got["server"] == "nas"
        finally:
            await srv.close()
    asyncio.run(run())


def test_distributed_rejects_sync():
    async def run():
        dash = AsyncDashboard(MemoryBackend(), role="distributed", server_id="nas",
                              token="tok")
        srv = await _start(dash)
        try:
            c = _client(srv, "tok")
            got = await c.sync_bundle({"server": {"id": "x"}})
            assert got.get("ok") is False and "403" in got.get("error", "")
        finally:
            await srv.close()
    asyncio.run(run())
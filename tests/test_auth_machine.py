#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""客户端密钥 + 机器名绑定测试。"""
import asyncio

from async_dashboard import AsyncDashboard
from async_dashboard.client import DashboardClient
from async_dashboard.http import AsyncHTTPServer
from async_dashboard.storage import MemoryBackend


async def _start(dash):
    srv = AsyncHTTPServer("127.0.0.1", 0, dash.api().handle)
    await srv.start()
    return srv


def _url(srv):
    return "http://127.0.0.1:%d" % srv.port_actual


def test_keystore_create_verify_revoke():
    d = AsyncDashboard(MemoryBackend())
    got = d.keys.create(name="nas", machine="nas")
    assert got["id"].startswith("c_") and got["secret"]
    doc = d.keys.verify(got["id"], got["secret"])
    assert doc and doc["machine"] == "nas"
    assert d.keys.verify(got["id"], "wrong") is None
    public = d.keys.get(got["id"])
    assert public and "secret_hash" not in public and "salt" not in public
    assert d.keys.revoke(got["id"]) is True
    assert d.keys.verify(got["id"], got["secret"]) is None


def test_client_key_publish_and_machine_forced():
    async def run():
        main = AsyncDashboard(MemoryBackend(), role="main", server_id="main",
                              token="admin-token")
        key = main.keys.create(name="nas", machine="nas-x9")
        srv = await _start(main)
        try:
            c = DashboardClient(_url(srv), client_id=key["id"],
                                client_secret=key["secret"], server_id="nas-x9")
            got = await c.publish({"domain": "task_k", "rows": [
                {"date": "2026-12-03", "metric": "m", "value_num": 1}]})
            assert got.get("ok") is True, got
            st = main.sync_status(server="nas-x9", machine="nas-x9",
                                  date="2026-12-03")
            assert st["all_synced"] is True
            fact = main.facts(server="nas-x9", machine="nas-x9")[0]
            assert fact["machine"] == "nas-x9"
        finally:
            await srv.close()
    asyncio.run(run())


def test_wrong_secret_and_cross_machine_rejected():
    async def run():
        main = AsyncDashboard(MemoryBackend(), role="main", server_id="main",
                              token="admin-token")
        key = main.keys.create(name="nas", machine="nas")
        srv = await _start(main)
        try:
            bad = DashboardClient(_url(srv), client_id=key["id"],
                                  client_secret="bad", server_id="nas")
            got = await bad.publish({"domain": "t", "rows": [
                {"date": "2026-12-03", "metric": "m", "value_num": 1}]})
            assert got.get("ok") is False and "401" in got.get("error", "")
            good = DashboardClient(_url(srv), client_id=key["id"],
                                   client_secret=key["secret"], server_id="nas")
            got = await good.publish({"server": "other", "domain": "t", "rows": [
                {"date": "2026-12-03", "metric": "m", "value_num": 1}]})
            assert got.get("ok") is False and "403" in got.get("error", "")
        finally:
            await srv.close()
    asyncio.run(run())


def test_clients_admin_endpoint():
    async def run():
        main = AsyncDashboard(MemoryBackend(), role="main", server_id="main",
                              token="admin-token")
        srv = await _start(main)
        try:
            admin = DashboardClient(_url(srv), "admin-token")
            created = await admin.post("/api/v1/clients", {"name": "box",
                                                           "machine": "box-1"})
            assert created.get("ok") and created.get("secret")
            listed = await admin.get("/api/v1/clients")
            assert listed["clients"][0]["machine"] == "box-1"
            assert "secret_hash" not in listed["clients"][0]
            del_resp = await asyncio.to_thread(
                admin._request, "DELETE", "/api/v1/clients/%s" % created["id"])
            assert del_resp.get("revoked") is True
            # 非 admin 不能管理密钥
            c = DashboardClient(_url(srv), client_id=created["id"],
                                client_secret=created["secret"])
            denied = await c.get("/api/v1/clients")
            assert denied.get("ok") is False
        finally:
            await srv.close()
    asyncio.run(run())


def test_machines_api_and_not_rendered():
    async def run():
        main = AsyncDashboard(MemoryBackend(), role="main", server_id="main",
                              token="admin-token", machine="main-m")
        key = main.keys.create(name="nas", machine="nas-m")
        srv = await _start(main)
        try:
            c = DashboardClient(_url(srv), client_id=key["id"],
                                client_secret=key["secret"], server_id="nas-m")
            # 推一个真正有内容的窗口：空标签现在按「打不开」隐藏，不会渲染
            await c.push_message(__import__("async_dashboard").Message(
                tab_id="t", panels=[__import__("async_dashboard.model", fromlist=["Panel"]).Panel(
                    id="p", label_id="t", title="远端数据", kind="markdown",
                    content="来自 nas 的数据")]))
            await c.publish({"domain": "task_m", "rows": [
                {"date": "2026-12-03", "metric": "m", "value_num": 1}]})
            admin = DashboardClient(_url(srv), "admin-token")
            got = await admin.get("/api/v1/machines")
            names = {m["machine"] for m in got["machines"]}
            assert "nas-m" in names
            html = main.render("all")
            # 机器名只作为「src: 机器名」来源标记展示，不写进 DOM 属性
            assert 'data-machine="nas-m"' not in html
            assert 'data-machine="main-m"' not in html
            assert "src: nas-m" in html and "src: main-m" not in html
        finally:
            await srv.close()
    asyncio.run(run())
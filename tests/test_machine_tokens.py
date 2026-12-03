#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按机器名发密钥：推（写）和拉（读）都要密钥。

背景：单日报开源出去后，别人可以自己跑一份（内部看），也可以把数据推到
中心服务器，或者反过来从中心拉。推/拉都要密钥，密钥**按机器名**发。
当前 NAS / DockerMate / 扣子 三台共用一把；以后可以一台一把，服务端不用改。

覆盖：
1. 仓外 secrets.json 的 ``center.machine_tokens`` 读取（字符串 / 对象 / 关掉）；
2. 环境变量覆盖、坏 JSON 直接报错；
3. 唯一密钥：写入强制落到自己机器，冒充别台 403；
4. 共用密钥：必须用 ``X-Dashboard-Server`` 指明机器，否则 400；
5. 拉数据：配了机器密钥后，远程无密钥 401，带对密钥 200，错密钥 401；
6. 网页口令门下，机器密钥可直接绕过（脚本拉数据），无密钥仍要登录；
7. CLI 从 secrets.json / ``--machine-token`` 装配到 dashboard。
"""
import argparse
import asyncio
import json

import pytest

from async_dashboard import AsyncDashboard, Message, cli, settings
from async_dashboard.client import DashboardClient
from async_dashboard.http import AsyncHTTPServer, Request
from async_dashboard.storage import MemoryBackend

_CFG_VARS = ("ASYNC_DASHBOARD_CONFIG", "COZE_SECRETS", "APP_SECRETS_FILE",
             "ASYNC_DASHBOARD_MACHINE_TOKENS", "ASYNC_DASHBOARD_TOKEN")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in _CFG_VARS:
        monkeypatch.delenv(var, raising=False)


def _secret(path, center):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"center": center}, ensure_ascii=False),
                    encoding="utf-8")
    return path


# ── 1. 配置读取 ─────────────────────────────────────────────

def test_machine_tokens_from_file(tmp_path, monkeypatch):
    cfg = _secret(tmp_path / "secrets.json", {"machine_tokens": {
        "NAS": "tok-nas",
        "DockerMate": {"token": "tok-dm"},
        "扣子": {"token": "", "enabled": True},     # 没填密钥 -> 丢掉
        "old": {"token": "tok-old", "enabled": False},  # 关掉 -> 丢掉
    }})
    monkeypatch.setenv("ASYNC_DASHBOARD_CONFIG", str(cfg))
    assert settings.machine_tokens() == {"NAS": "tok-nas", "DockerMate": "tok-dm"}


def test_machine_tokens_accept_alias_machines(tmp_path, monkeypatch):
    cfg = _secret(tmp_path / "secrets.json",
                  {"machines": {"NAS": "tok-nas"}})
    monkeypatch.setenv("ASYNC_DASHBOARD_CONFIG", str(cfg))
    assert settings.machine_tokens() == {"NAS": "tok-nas"}


def test_machine_tokens_env_overrides_and_merges(tmp_path, monkeypatch):
    cfg = _secret(tmp_path / "secrets.json",
                  {"machine_tokens": {"NAS": "file-nas", "扣子": "file-coze"}})
    monkeypatch.setenv("ASYNC_DASHBOARD_CONFIG", str(cfg))
    monkeypatch.setenv("ASYNC_DASHBOARD_MACHINE_TOKENS",
                       '{"NAS": "env-nas", "DockerMate": "env-dm"}')
    assert settings.machine_tokens() == {"NAS": "env-nas", "扣子": "file-coze",
                                         "DockerMate": "env-dm"}


def test_machine_tokens_bad_env_json_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))       # 默认路径都不存在
    monkeypatch.setenv("ASYNC_DASHBOARD_MACHINE_TOKENS", "{not-json")
    with pytest.raises(settings.SettingsError):
        settings.machine_tokens()
    assert settings.describe()["error"]             # 摘要里报错，不抛


def test_describe_shows_machine_names_not_tokens(tmp_path, monkeypatch):
    cfg = _secret(tmp_path / "secrets.json",
                  {"machine_tokens": {"NAS": "very-secret-nas"}})
    monkeypatch.setenv("ASYNC_DASHBOARD_CONFIG", str(cfg))
    got = settings.describe()
    assert got["machine_tokens"] == ["NAS"]
    assert "very-secret-nas" not in json.dumps(got, ensure_ascii=False)


# ── API 测试工具 ────────────────────────────────────────────

def _req(method="GET", path="/api/v1/state", query=None, headers=None,
         body=b"", remote="10.0.0.9"):
    return Request(method=method, path=path, query=query or {},
                   headers=headers or {}, body=body, remote=remote)


def _call(api, method="GET", path="/api/v1/state", headers=None, body=None,
          remote="10.0.0.9"):
    raw = json.dumps(body).encode() if body is not None else b""
    return asyncio.run(api.handle(_req(method, path, headers=headers, body=raw,
                                       remote=remote)))


def _rows(value=1):
    return [{"date": "2026-12-03", "metric": "m", "value_num": value}]


# ── 2. 唯一密钥：绑定机器 ───────────────────────────────────

def test_unique_token_forces_machine_on_write():
    main = AsyncDashboard(MemoryBackend(), role="main", server_id="main",
                          machine_tokens={"NAS": "tok-nas"})
    api = main.api()
    resp = _call(api, "POST", "/api/v1/publish",
                 headers={"x-dashboard-token": "tok-nas"},
                 body={"domain": "task_k", "rows": _rows()})
    assert resp.status == 201, resp.body
    facts = main.facts(server="NAS", machine="NAS")
    assert facts and facts[0]["machine"] == "NAS"

    # 拿 NAS 的密钥冒充 DockerMate：403
    resp = _call(api, "POST", "/api/v1/publish",
                 headers={"x-dashboard-token": "tok-nas"},
                 body={"server": "DockerMate", "domain": "task_k", "rows": _rows(2)})
    assert resp.status == 403, resp.body
    assert not main.facts(server="DockerMate", machine="DockerMate")


# ── 3. 共用密钥：必须指明机器 ───────────────────────────────

def test_shared_token_requires_server_header():
    main = AsyncDashboard(MemoryBackend(), role="main", server_id="main",
                          machine_tokens={"NAS": "shared",
                                          "DockerMate": "shared"})
    api = main.api()
    resp = _call(api, "POST", "/api/v1/publish",
                 headers={"x-dashboard-token": "shared"},
                 body={"domain": "task_s", "rows": _rows()})
    assert resp.status == 400, resp.body
    assert "X-Dashboard-Server" in resp.body.decode()

    resp = _call(api, "POST", "/api/v1/publish",
                 headers={"x-dashboard-token": "shared",
                          "x-dashboard-server": "NAS"},
                 body={"domain": "task_s", "rows": _rows()})
    assert resp.status == 201, resp.body
    assert main.facts(server="NAS", machine="NAS")

    resp = _call(api, "POST", "/api/v1/publish",
                 headers={"x-dashboard-token": "shared",
                          "x-dashboard-server": "unknown"},
                 body={"domain": "task_s", "rows": _rows()})
    assert resp.status == 400, resp.body


# ── 4. 拉数据要密钥 ─────────────────────────────────────────

def test_read_requires_token_when_machines_configured():
    main = AsyncDashboard(MemoryBackend(), role="main", server_id="main",
                          machine_tokens={"NAS": "tok-nas"})
    api = main.api()
    assert _call(api).status == 401                      # 远程无密钥
    assert _call(api, headers={"x-dashboard-token": "bad"}).status == 401
    assert _call(api, headers={"x-dashboard-token": "tok-nas"}).status == 200
    # Authorization: Bearer <machine-token>
    assert _call(api, headers={"authorization": "Bearer tok-nas"}).status == 200
    # 本机回环仍可用（页面渲染 / 本机脚本）
    assert _call(api, remote="127.0.0.1").status == 200


def test_no_keys_configured_keeps_open_read():
    main = AsyncDashboard(MemoryBackend(), role="main", server_id="main")
    api = main.api()
    assert _call(api).status == 200                      # 自托管内部用，保持开放
    assert _call(api, "POST", "/api/v1/publish",
                 body={"domain": "d", "rows": _rows()}).status == 401  # 写仍要本机


def test_gate_password_bypassed_by_machine_token():
    main = AsyncDashboard(MemoryBackend(), role="main", server_id="main",
                          password="human-pw",
                          machine_tokens={"NAS": "tok-nas"})
    api = main.api()
    assert _call(api).status == 401                      # 没口令也没密钥
    assert _call(api, headers={"x-dashboard-token": "tok-nas"}).status == 200
    page = _call(api, path="/")
    assert page.status == 401                            # 浏览器看页面仍要口令
    page = _call(api, path="/", headers={"x-dashboard-token": "tok-nas"})
    assert page.status == 200


# ── 5. 端到端：客户端库带密钥推 + 拉 ────────────────────────

def test_client_push_pull_with_shared_token_via_header():
    async def run():
        main = AsyncDashboard(MemoryBackend(), role="main", server_id="main",
                              machine_tokens={"NAS": "shared",
                                              "DockerMate": "shared"})
        srv = AsyncHTTPServer("127.0.0.1", 0, main.api().handle)
        await srv.start()
        try:
            url = "http://127.0.0.1:%d" % srv.port_actual
            c = DashboardClient(url, "shared", server_id="DockerMate")
            await c.push_message(Message(tab_id="t1", panels=[]))
            got = await c.publish({"domain": "task_c", "rows": _rows()})
            assert got.get("ok") is True, got
            assert main.facts(server="DockerMate", machine="DockerMate")
            # 拉：同一把密钥读状态
            state = await c.get("/api/v1/state")
            assert state.get("ok", True) is not False, state
        finally:
            await srv.close()
    asyncio.run(run())


# ── 6. CLI 装配 ─────────────────────────────────────────────

def _args(**kw):
    base = {k: None for k in cli.CONFIG_KEYS}
    base.update(config="", storage="memory", machine_token=None)
    base.update(kw)
    return argparse.Namespace(**base)


def test_cli_build_dashboard_reads_machine_tokens(tmp_path, monkeypatch):
    cfg = _secret(tmp_path / "secrets.json",
                  {"machine_tokens": {"NAS": "file-nas", "扣子": "file-coze"}})
    monkeypatch.setenv("ASYNC_DASHBOARD_CONFIG", str(cfg))
    dash = cli.build_dashboard(_args())
    assert dash.machine_tokens == {"NAS": "file-nas", "扣子": "file-coze"}

    dash = cli.build_dashboard(_args(machine_token=["NAS=cli-nas",
                                                    "DockerMate=cli-dm"]))
    assert dash.machine_tokens == {"NAS": "cli-nas", "扣子": "file-coze",
                                   "DockerMate": "cli-dm"}
    assert dash.api().machine_tokens == dash.machine_tokens

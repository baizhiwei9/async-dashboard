#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""机器名白名单：只认配好的那几台（大小写不敏感）。

背景（2026-12-05 大佬口径）：只分配了三台机器 —— NAS / 扣子(coze) / DoMate。
别人拿旧机器名（例如改名前的主机名 DH4300PLUS）或随手编个名字推上来，
**要么拒收，要么不显示**，不能污染看板。

覆盖：
1. 白名单解析：列表 / 逗号串 / 大小写归一 / 去重；
2. 不在名单里的机器写入 → 403 ``machine_not_allowed``，库里不留痕；
3. 大小写不同视为同一台（``nas`` 落库成 ``NAS``）；
4. 渲染过滤：白名单外的历史窗口不显示；
5. 本机/中心自己的名字永远放行；
6. 没配白名单时行为不变（老部署）。
"""
import asyncio
import json

import pytest

from async_dashboard import AsyncDashboard, settings
from async_dashboard.http import Request
from async_dashboard.storage import MemoryBackend

_CFG_VARS = ("ASYNC_DASHBOARD_CONFIG", "COZE_SECRETS", "APP_SECRETS_FILE",
             "ASYNC_DASHBOARD_ALLOWED_MACHINES", "ASYNC_DASHBOARD_MACHINE_TOKENS",
             "ASYNC_DASHBOARD_TOKEN")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in _CFG_VARS:
        monkeypatch.delenv(var, raising=False)


# ── 配置解析 ────────────────────────────────────────────────

def test_normalize_allowed_machines():
    assert settings.normalize_allowed_machines(["NAS", "coze", "DoMate"]) == \
        ["NAS", "coze", "DoMate"]
    assert settings.normalize_allowed_machines("NAS,coze,doMate") == \
        ["NAS", "coze", "doMate"]
    assert settings.normalize_allowed_machines(["NAS", " nas ", "NAS"]) == ["NAS"]
    assert settings.normalize_allowed_machines(None) == []


def test_canon_machine_is_case_insensitive():
    allowed = ["NAS", "coze", "DoMate"]
    assert settings.canon_machine("nas", allowed) == "NAS"
    assert settings.canon_machine("DOMATE", allowed) == "DoMate"
    assert settings.canon_machine("DH4300PLUS", allowed) == ""
    # 没配白名单：不限制，原样返回
    assert settings.canon_machine("anything", []) == "anything"


def test_allowed_machines_from_file(tmp_path, monkeypatch):
    cfg = tmp_path / "secrets.json"
    cfg.write_text(json.dumps({"center": {"allowed_machines":
                                          ["NAS", "coze", "DoMate"]}}),
                   encoding="utf-8")
    monkeypatch.setenv("ASYNC_DASHBOARD_CONFIG", str(cfg))
    assert settings.allowed_machines() == ["NAS", "coze", "DoMate"]


def test_allowed_machines_env_overrides(tmp_path, monkeypatch):
    cfg = tmp_path / "secrets.json"
    cfg.write_text(json.dumps({"center": {"allowed_machines": ["NAS"]}}),
                   encoding="utf-8")
    monkeypatch.setenv("ASYNC_DASHBOARD_CONFIG", str(cfg))
    monkeypatch.setenv("ASYNC_DASHBOARD_ALLOWED_MACHINES", "NAS, coze ,DoMate")
    assert settings.allowed_machines() == ["NAS", "coze", "DoMate"]


# ── 写入拒绝 ────────────────────────────────────────────────

def _req(method="GET", path="/api/v1/state", query=None, headers=None,
         body=b"", remote="10.0.0.9"):
    return Request(method=method, path=path, query=query or {},
                   headers=headers or {}, body=body, remote=remote)


def _call(api, method="GET", path="/api/v1/state", headers=None, body=None,
          remote="10.0.0.9"):
    raw = json.dumps(body).encode() if body is not None else b""
    return asyncio.run(api.handle(_req(method, path, headers=headers, body=raw,
                                       remote=remote)))


def _main(**kw):
    return AsyncDashboard(MemoryBackend(), role="main", server_id="main",
                          token="adm", allowed_machines=["NAS", "coze", "DoMate"],
                          **kw)


def test_write_from_unknown_machine_refused():
    main = _main()
    api = main.api()
    resp = _call(api, "POST", "/api/v1/embeds/p_bond/wm",
                 headers={"x-dashboard-token": "adm",
                          "x-dashboard-server": "DH4300PLUS"},
                 body={"kind": "html", "html": "<b>x</b>", "title": "t"})
    assert resp.status == 403, resp.body
    body = json.loads(resp.body.decode())
    assert body["error"] == "machine_not_allowed"
    assert body["machine"] == "DH4300PLUS"
    assert "NAS" in body["allowed"]
    assert not main.panel_exists("p_bond", "wm")


def test_write_from_allowed_machine_canonicalises_case():
    main = _main()
    api = main.api()
    resp = _call(api, "POST", "/api/v1/embeds/p_bond/wm",
                 headers={"x-dashboard-token": "adm",
                          "x-dashboard-server": "nas"},
                 body={"kind": "html", "html": "<b>x</b>", "title": "t"})
    assert resp.status in (200, 201), resp.body
    doc = main._panel_for("p_bond", "wm")
    assert doc and doc.get("machine") == "NAS", doc


def test_admin_without_header_uses_own_machine():
    """管理 token 直推（不带机器头）落在中心自己名下，不该被自己挡掉。"""
    main = _main()
    resp = _call(main.api(), "POST", "/api/v1/embeds/p_bond/wm2",
                 headers={"x-dashboard-token": "adm"},
                 body={"kind": "html", "html": "<b>y</b>", "title": "t"})
    assert resp.status in (200, 201), resp.body


def test_no_whitelist_keeps_open_behaviour():
    main = AsyncDashboard(MemoryBackend(), role="main", server_id="main",
                          token="adm")
    resp = _call(main.api(), "POST", "/api/v1/embeds/p_bond/wm",
                 headers={"x-dashboard-token": "adm",
                          "x-dashboard-server": "Whatever"},
                 body={"kind": "html", "html": "<b>z</b>", "title": "t"})
    assert resp.status in (200, 201), resp.body


# ── 显示过滤 ────────────────────────────────────────────────

def test_display_filters_machines_outside_whitelist():
    main = _main()
    main.put_embed("p_bond", "ok_panel", kind="html", html="<b>keep</b>",
                   title="留下来的", machine="NAS")
    main.put_embed("p_bond", "old_panel", kind="html", html="<b>gone</b>",
                   title="旧机器的", machine="DH4300PLUS")
    html = main.render("all")
    assert "留下来的" in html
    assert "旧机器的" not in html
    assert "gone" not in html


def test_display_keeps_own_machine_and_case_variant():
    main = _main()
    main.put_embed("p_bond", "a", kind="html", html="<b>A</b>", title="本机",
                   machine="main")
    main.put_embed("p_bond", "b", kind="html", html="<b>B</b>", title="小写",
                   machine="nas")
    main.put_embed("p_bond", "c", kind="html", html="<b>C</b>", title="弹",
                   machine="DoMate")
    html = main.render("all")
    for t in ("本机", "小写", "弹"):
        assert t in html, t


def test_display_without_whitelist_shows_everything():
    main = AsyncDashboard(MemoryBackend(), role="main", server_id="main")
    main.put_embed("p_bond", "x", kind="html", html="<b>X</b>", title="谁的都行",
                   machine="DH4300PLUS")
    assert "谁的都行" in main.render("all")

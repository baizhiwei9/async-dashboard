#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""issue #41 的 P0 回归：删除穿越、反代 loopback、sync 身份、稳定 id、时间比较。

每条对应 issue 里的一条编号，改坏了会在这里红。
"""
import asyncio
import io
import os
import subprocess
import sys
import zipfile

import pytest

from async_dashboard import AsyncDashboard
from async_dashboard.dashboard import _ts_of
from async_dashboard.http import MAX_BODY, Request
from async_dashboard.model import slug
from async_dashboard.sync import SyncPolicy
from async_dashboard import bundles as B

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


def _dash(tmp_path, **kw):
    root = tmp_path / "bundles"
    root.mkdir(exist_ok=True)
    return AsyncDashboard(kw.pop("storage", None) or __import__(
        "async_dashboard.storage", fromlist=["MemoryBackend"]).MemoryBackend(),
        role=kw.pop("role", "main"), server_id=kw.pop("server_id", "main"),
        bundle_root=str(root), **kw)


def _call(api, req):
    return asyncio.run(api.handle(req))


def _req(method="GET", path="/", query=None, headers=None, body=b"",
         remote="127.0.0.1"):
    return Request(method=method, path=path, query=query or {},
                   headers=headers or {}, body=body, remote=remote)


# ── #23 删除穿越：DELETE /api/v1/bundles/.. 不能碰 root 上一级 ──
def test_delete_tab_dotdot_cannot_escape(tmp_path):
    dash = _dash(tmp_path)
    sibling = tmp_path / "victim"
    sibling.mkdir()
    (sibling / "keep.txt").write_text("keep", encoding="utf-8")
    dash.put_bundle("t1", _zip({"index.html": "<h1>%s</h1>" % ("a" * 500)}))
    assert dash.bundles.delete("..", "") is False
    assert sibling.is_dir() and (sibling / "keep.txt").exists()
    got = _call(dash.api(), _req("DELETE", "/api/v1/bundles/.."))
    assert got.status in (200, 400, 401)
    assert sibling.is_dir(), "删除接口把 bundle_root 的上一级删掉了（#23）"


def test_delete_image_dotdot_rejected(tmp_path):
    dash = _dash(tmp_path)
    sibling = tmp_path / "victim"
    sibling.mkdir()
    (sibling / "keep.png").write_bytes(b"png")
    assert dash.bundles.delete_image("..", "keep.png") is False
    assert (sibling / "keep.png").exists()


# ── #24 反代 loopback：带 X-Forwarded-For 的 127.0.0.1 不算本机 ──
def test_proxy_loopback_is_not_trusted(tmp_path):
    dash = _dash(tmp_path)                     # 不配 token：只信任真本机直连
    api = dash.api()
    assert api._admin_ok(_req("POST", "/api/v1/labels")) is True
    proxied = _req("POST", "/api/v1/labels", headers={"x-forwarded-for": "203.0.113.9"})
    assert api._admin_ok(proxied) is False
    got = _call(api, _req("POST", "/api/v1/labels",
                          headers={"x-forwarded-for": "203.0.113.9"},
                          body=b'{"id":"zz","title":"x"}'))
    assert got.status == 401, "反代转进来的请求没 token 也能写（#24）"


# ── #25 sync 身份：认证为准，别因为 server_id 与密钥名不同就 403 ──
def test_sync_bound_identity_not_403(tmp_path):
    dash = _dash(tmp_path, machine_tokens={"NAS": "nas-tok", "Other": "other-tok"})
    api = dash.api()
    body = b'{"server": "nas01", "panels": [], "labels": [], "facts": []}'
    got = _call(api, _req("POST", "/api/v1/sync", body=body,
                          headers={"x-dashboard-token": "nas-tok"}))
    assert got.status == 201, "server_id 与密钥名不同就被 403 卡死（#25）"
    # 冒用另一台已知机器仍然要拒
    bad = b'{"server": "Other", "panels": [], "labels": [], "facts": []}'
    got2 = _call(api, _req("POST", "/api/v1/sync", body=bad,
                           headers={"x-dashboard-token": "nas-tok"}))
    assert got2.status == 403


# ── #29 纯中文 id 跨进程稳定 ──
def test_slug_stable_across_processes():
    code = ("import sys; sys.path.insert(0, %r);"
            "from async_dashboard.model import slug; print(slug('沪深波动'))" % HERE)
    outs = [subprocess.run([sys.executable, "-c", code], capture_output=True,
                           text=True, check=True).stdout.strip() for _ in range(2)]
    assert outs[0] == outs[1], "纯中文 id 每次进程随机（#29）"
    assert outs[0].startswith("item_")


# ── #31 since 跨时区比较 ──
def test_since_compares_epoch_not_string():
    assert _ts_of("2026-12-03T18:00:00+0800") == _ts_of("2026-12-03T10:00:00Z")
    assert _ts_of("2026-12-03T18:00:00") == _ts_of("2026-12-03T18:00:00")


# ── #34 体量上限对齐 ──
def test_max_body_matches_bundle_limit():
    assert MAX_BODY == B.MAX_ZIP, "HTTP 8MB 会把 16MB 的网页包挡在 413（#34）"


# ── #27 配额可关 ──
def test_sync_quota_can_be_unlimited():
    assert SyncPolicy(daily_limit=0).allow(5, 0)[0] is True
    assert SyncPolicy(daily_limit=2).allow(2, 0) == (False, "daily_limit")


def test_sync_daily_limit_env(tmp_path, monkeypatch):
    monkeypatch.setenv("ASYNC_DASHBOARD_SYNC_DAILY_LIMIT", "0")
    dash = _dash(tmp_path)
    assert dash.sync_policy.daily_limit == 0
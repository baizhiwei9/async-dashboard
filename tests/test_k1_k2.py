#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""两级 key：K1 = tab 页，K2 = 嵌在里面的窗口。

同一个 tab 下可以有多个 K2（股票 → 沪深300 波动率曲面、沪深300 持仓分布）；
K2 相同就是覆盖那一个窗口，不动别的窗口。
"""
import asyncio
import io
import json
import zipfile

from async_dashboard import AsyncDashboard
from async_dashboard.http import Request
from async_dashboard.storage import MemoryBackend

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


def _zip(html="<html><body>ok</body></html>"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("index.html", html)
    return buf.getvalue()


def _req(method="GET", path="/", query=None, headers=None, body=b"",
         remote="10.0.0.9"):
    return Request(method=method, path=path, query=query or {},
                   headers=headers or {}, body=body, remote=remote)


def _call(api, **kw):
    return asyncio.run(api.handle(_req(**kw)))


AUTH = {"x-dashboard-token": "tkn", "x-dashboard-server": "nas-1"}


def _dash(tmp_path):
    sent = []
    dash = AsyncDashboard(MemoryBackend(), bundle_root=str(tmp_path), token="tkn",
                          notify_sink=sent.append, duplicate_throttle=0)
    return dash, sent


def _panels(dash, tab):
    return [p for p in dash.storage.list(dash.NS_PANEL)
            if p.get("label_id") == tab]


def _push_bundle(api, tab, panel="", title="股票"):
    q = {"title": title}
    if panel:
        q["panel"] = panel
    return _call(api, method="POST", path="/api/v1/bundles/%s" % tab,
                 query=q, body=_zip(),
                 headers={**AUTH, "content-type": "application/zip"})


def _push_image(api, tab, panel="", name="a.png"):
    q = {"name": name}
    if panel:
        q["panel"] = panel
    return _call(api, method="POST", path="/api/v1/images/%s" % tab,
                 query=q, body=PNG,
                 headers={**AUTH, "content-type": "image/png"})


def test_bundle_two_windows_under_one_tab(tmp_path):
    dash, sent = _dash(tmp_path)
    api = dash.api()
    first = json.loads(_push_bundle(api, "stock", "hs300_vol").body.decode())
    second = json.loads(_push_bundle(api, "stock", "hs300_pos").body.decode())
    assert first["key"] == "stock" and first["key2"] == "hs300_vol"
    assert second["key2"] == "hs300_pos"
    assert second["exists"] is True and second["panel_exists"] is False
    assert "新增" in second["message"]
    real = [p for p in _panels(dash, "stock") if p.get("kind") == "htmlzip"]
    assert {p["id"] for p in real} == {"hs300_vol", "hs300_pos"}
    assert len(real) == 2


def test_same_panel_key_overwrites_only_that_window(tmp_path):
    dash, sent = _dash(tmp_path)
    api = dash.api()
    _push_bundle(api, "stock", "hs300_vol")
    _push_bundle(api, "stock", "hs300_pos")
    again = json.loads(_push_bundle(api, "stock", "hs300_vol").body.decode())
    assert again["exists"] is True and again["panel_exists"] is True
    assert "hs300_vol" in again["message"] and "已覆盖" in again["message"]
    ids = {p["id"] for p in _panels(dash, "stock") if p.get("kind") == "htmlzip"}
    assert ids == {"hs300_vol", "hs300_pos"}          # 不多也不少
    assert sent and "hs300_vol" in sent[-1] and "stock" in sent[-1]


def test_image_two_windows_under_one_tab(tmp_path):
    dash, sent = _dash(tmp_path)
    api = dash.api()
    one = json.loads(_push_image(api, "stock", "vol_surface", "v.png").body.decode())
    two = json.loads(_push_image(api, "stock", "vol_smile", "s.png").body.decode())
    assert one["key2"] == "vol_surface" and two["key2"] == "vol_smile"
    ids = {p["id"] for p in _panels(dash, "stock") if p.get("kind") == "image"}
    assert ids == {"vol_surface", "vol_smile"}


def test_multi_image_with_one_panel_key_rejected(tmp_path):
    dash, sent = _dash(tmp_path)
    api = dash.api()
    payload = {"panel": "one_window",
               "images": [{"name": "a.png", "b64": "iVBORw0KGgo="},
                          {"name": "b.png", "b64": "iVBORw0KGgo="}]}
    got = _call(api, method="POST", path="/api/v1/images/stock",
                headers={**AUTH, "content-type": "application/json"},
                body=json.dumps(payload).encode())
    assert got.status == 400
    assert "panel" in got.body.decode()


def test_no_panel_keeps_old_behavior(tmp_path):
    dash, sent = _dash(tmp_path)
    api = dash.api()
    got = json.loads(_push_bundle(api, "stock", "").body.decode())
    assert got["key2"] == "bundle__stock"
    assert not got.get("exists")

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""K1/K2 两级 key 的落盘与取回：**同 tab 的两个窗口不能互相删文件**。

只登记两个面板 id 是不够的——如果两个网页包都解到 ``<root>/<tab>/``，
后传的会把前传的目录整个替换掉，前一个窗口的 iframe 立刻 404。
这里按「两个窗口各自有 index.html 且内容不同」来守这条。
"""
import asyncio
import io
import json
import zipfile

from async_dashboard import AsyncDashboard
from async_dashboard.http import Request
from async_dashboard.storage import MemoryBackend

AUTH = {"x-dashboard-token": "tkn", "x-dashboard-server": "nas-1"}


def _zip(html):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("index.html", html)
        zf.writestr("style.css", "body{color:#123456}")
    return buf.getvalue()


def _dash(tmp_path):
    sent = []
    dash = AsyncDashboard(MemoryBackend(), bundle_root=str(tmp_path), token="tkn",
                          notify_sink=sent.append, duplicate_throttle=0)
    return dash, sent


def _req(method="GET", path="/", query=None, body=b"", headers=None):
    return Request(method=method, path=path, query=query or {},
                   headers=headers if headers is not None else dict(AUTH),
                   body=body, remote="10.0.0.9")


def _call(api, **kw):
    return asyncio.run(api.handle(_req(**kw)))


def _push(api, tab, key2, html):
    q = {"panel": key2} if key2 else {}
    return _call(api, method="POST", path="/api/v1/bundles/%s" % tab, query=q,
                 body=_zip(html), headers={**AUTH, "content-type": "application/zip"})


def test_two_windows_keep_their_own_files(tmp_path):
    dash, _ = _dash(tmp_path)
    api = dash.api()
    _push(api, "stock", "hs300_vol", "<html><body>VOL</body></html>")
    _push(api, "stock", "hs300_pos", "<html><body>POS</body></html>")

    vol = _call(api, path="/files/bundles/stock/hs300_vol/index.html")
    pos = _call(api, path="/files/bundles/stock/hs300_pos/index.html")
    assert vol.status == 200 and b"VOL" in vol.body
    assert pos.status == 200 and b"POS" in pos.body
    # 同一窗口里的静态资源也跟着走
    css = _call(api, path="/files/bundles/stock/hs300_vol/style.css")
    assert css.status == 200 and b"#123456" in css.body


def test_same_window_overwrites_only_itself(tmp_path):
    dash, _ = _dash(tmp_path)
    api = dash.api()
    _push(api, "stock", "hs300_vol", "<html><body>V1</body></html>")
    _push(api, "stock", "hs300_pos", "<html><body>POS</body></html>")
    _push(api, "stock", "hs300_vol", "<html><body>V2</body></html>")

    vol = _call(api, path="/files/bundles/stock/hs300_vol/index.html")
    pos = _call(api, path="/files/bundles/stock/hs300_pos/index.html")
    assert b"V2" in vol.body and b"V1" not in vol.body
    assert b"POS" in pos.body            # 另一个窗口没被动
    # 面板也只剩两个，没有多出历史副本
    panels = [p for p in dash.storage.list(dash.NS_PANEL)
              if p.get("label_id") == "stock" and p.get("kind") == "htmlzip"]
    assert {p["id"] for p in panels} == {"hs300_vol", "hs300_pos"}


def test_old_single_key_path_still_works(tmp_path):
    dash, _ = _dash(tmp_path)
    api = dash.api()
    got = json.loads(_push(api, "legacy", "", "<html><body>OLD</body></html>").body.decode())
    assert got["key2"] == "bundle__legacy"
    # 外机写入的包带 origin 段（多机同名 tab 不互相覆盖）；老 URL 仍能回退打开
    assert got["page"] == "/files/bundles/nas-1/legacy/index.html"
    page = _call(api, path="/files/bundles/legacy/index.html")
    assert page.status == 200 and b"OLD" in page.body


def test_second_window_reports_k1_exists_k2_new(tmp_path):
    dash, _ = _dash(tmp_path)
    api = dash.api()
    _push(api, "stock", "hs300_vol", "<html>1</html>")
    second = json.loads(_push(api, "stock", "hs300_pos", "<html>2</html>").body.decode())
    assert second["exists"] is True and second["panel_exists"] is False
    assert "新增" in second["message"]


def test_embed_iframe_and_html(tmp_path):
    dash, sent = _dash(tmp_path)
    api = dash.api()
    first = _call(api, method="POST", path="/api/v1/embeds/stock/hs300_vol",
                  headers={**AUTH, "content-type": "application/json"},
                  body=json.dumps({"url": "https://example.com/vol",
                                   "title": "沪深300 波动率曲面"}).encode())
    got = json.loads(first.body.decode())
    assert first.status == 200 and got["key"] == "stock" and got["key2"] == "hs300_vol"
    assert got["panel"]["kind"] == "iframe" and got["exists"] is False

    second = _call(api, method="POST", path="/api/v1/embeds/stock/hs300_pos",
                   headers={**AUTH, "content-type": "application/json"},
                   body=json.dumps({"html": "<b>持仓分布</b>", "title": "持仓"}).encode())
    two = json.loads(second.body.decode())
    assert two["panel"]["kind"] == "html" and two["exists"] is False

    # K1+K2 都相同 → 覆盖并回告
    again = _call(api, method="POST", path="/api/v1/embeds/stock/hs300_vol",
                  headers={**AUTH, "content-type": "application/json"},
                  body=json.dumps({"url": "https://example.com/vol2"}).encode())
    three = json.loads(again.body.decode())
    assert three["exists"] is True and "已覆盖" in three["message"]
    assert sent and "hs300_vol" in sent[-1]

    listed = json.loads(_call(api, path="/api/v1/embeds",
                              query={"tab": "stock"}).body.decode())
    assert {e["id"] for e in listed["embeds"]} == {"hs300_vol", "hs300_pos"}
    one = json.loads(_call(api, path="/api/v1/embeds/stock/hs300_pos").body.decode())
    assert one["embed"]["kind"] == "html"


def test_embed_rejects_bad_payload(tmp_path):
    dash, _ = _dash(tmp_path)
    api = dash.api()
    no_url = _call(api, method="POST", path="/api/v1/embeds/stock/x",
                   headers={**AUTH, "content-type": "application/json"},
                   body=json.dumps({"kind": "iframe"}).encode())
    assert no_url.status == 400
    bad = _call(api, method="POST", path="/api/v1/embeds/stock/x",
                headers={**AUTH, "content-type": "application/json"},
                body=json.dumps({"url": "javascript:alert(1)"}).encode())
    assert bad.status == 400


def test_delete_one_window_keeps_others(tmp_path):
    dash, _ = _dash(tmp_path)
    api = dash.api()
    _push(api, "stock", "a", "<html>A</html>")
    _push(api, "stock", "b", "<html>B</html>")
    got = json.loads(_call(api, method="DELETE", path="/api/v1/bundles/stock",
                           query={"panel": "a"}).body.decode())
    assert got["deleted"] is True and got["key2"] == "a"
    assert _call(api, path="/files/bundles/stock/a/index.html").status == 404
    assert _call(api, path="/files/bundles/stock/b/index.html").status == 200
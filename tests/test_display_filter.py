#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""打不开的窗口不上页面；同一个标签只留最近的一版。

守三件事：
1. 推空壳 HTML / 纯 JSON 错误页直接在入库时失败（推送端能看到 400）；
2. 渲染时同一标题 + 同一来源（日期/hash 归一）的窗口只留数据时间最新的一个；
3. 窗口背后的文件没了（图片过期清理等）就不显示；整个标签都打不开就整条隐藏。
"""
import pytest

from async_dashboard import AsyncDashboard
from async_dashboard.bundles import BundleError
from async_dashboard.render import render_dashboard
from async_dashboard.storage import MemoryBackend


def _dash():
    return AsyncDashboard(storage=MemoryBackend(), role="main", server_id="main",
                          machine="center")


def _state(tabs):
    return {"name": "t", "title": "过滤测试", "role": "main", "server_id": "main",
            "scope": "all", "revision": 1, "generated_at": "2026-12-03 10:00:00",
            "tabs": tabs}


# ── 1. 推送时拒绝打不开的入口页 ──────────────────────────────
def test_put_bundle_rejects_empty_shell():
    with pytest.raises(BundleError):
        _dash().put_bundle("bad", b"<html><head><title>x</title></head>"
                                  b"<body>   </body></html>")


def test_put_bundle_rejects_json_error_document():
    with pytest.raises(BundleError):
        _dash().put_bundle("bad", b'{"ok": false, "error": "503 upstream"}')


def test_put_bundle_accepts_image_only_page():
    info = _dash().put_bundle("ok", b"<html><body><img src='a.png'></body></html>")
    assert info["tab"] == "ok"


def test_put_bundle_rejects_raw_data_dump():
    html = ('<html><body><div class="sub">20261203_vol_surface.json'
            ' · 12-03 08:04</div><table class="kv"><tr><th>date</th>'
            '<td>2026-12-03</td></tr></table></body></html>')
    with pytest.raises(BundleError):
        _dash().put_bundle("dump", html.encode("utf-8"))


def test_put_bundle_accepts_markdown_report():
    html = ('<html><body><div class="sub">card.md · 12-03 10:47</div>'
            '<h2>结构因子日报</h2><p>正文</p></body></html>')
    info = _dash().put_bundle("rep", html.encode("utf-8"))
    assert info["tab"] == "rep"


# ── 2. 同名窗口按日保留：日期下拉里能切历史，同一天只留最近一版 ──
def test_render_keeps_daily_panels_for_date_switch():
    from datetime import timedelta
    from async_dashboard.render import _cst_today
    today = _cst_today()
    old = (today - timedelta(days=2)).strftime("%Y-%m-%d")
    new = today.strftime("%Y-%m-%d")

    def img(pid, day):
        return {"id": pid, "label_id": "tank", "title": "坦克资金流向",
                "kind": "image", "source": "/files/bundles/tank/%s.png" % day,
                "order": 1, "server_id": "main",
                "meta": {"data_time": day, "image_tab": "tank",
                         "image": "%s.png" % day}}
    tab = {"id": "tank", "title": "坦克", "order": 1, "server_id": "main",
           "machine": "main",
           "panels": [img("img__tank__sankey_flow_%s" % old, old),
                      img("img__tank__sankey_flow_%s" % new, new)]}
    html = render_dashboard(_state([tab]))
    # 两天都在库里，靠日期下拉切换；默认打开最新一天
    assert "%s.png" % new in html and "%s.png" % old in html
    assert 'data-date="%s"' % new in html and 'data-date="%s"' % old in html
    assert 'value="%s" selected' % new in html


def test_render_keeps_different_panels():
    from async_dashboard.render import _cst_today
    day = _cst_today().strftime("%Y-%m-%d")

    def img(pid, name):
        return {"id": pid, "label_id": "m", "title": "市场", "kind": "image",
                "source": "/files/bundles/m/%s" % name, "order": 1,
                "server_id": "main",
                "meta": {"data_time": day, "image_tab": "m", "image": name}}
    panels = [img("img__m__nav_%s" % day, "nav.png"),
              img("img__m__stats_%s" % day, "stats.png")]
    html = render_dashboard(_state([
        {"id": "m", "title": "市场", "order": 1, "server_id": "main",
         "machine": "main", "panels": panels}]))
    assert "nav.png" in html and "stats.png" in html


# ── 3. 文件没了就不显示；整条标签都空就隐藏 ─────────────────
def test_displayable_state_hides_missing_image_and_empty_tab():
    d = _dash()
    got = d.put_images("gone", [("chart.png", b"\x89PNG fake")])
    pid = got["panels"][0]["id"]
    assert d.panel_displayable(got["panels"][0]) is True
    d.delete_image("gone", "chart.png")
    row = d.storage.get(d.NS_PANEL, d.panel_key("gone", pid))
    # 图删了，窗口也一起撤（issue #26：不能留裂图窗口）
    assert row is None
    state = d.displayable_state(d.state("all"))
    assert all(t["id"] != "gone" for t in state["tabs"])


def test_displayable_state_keeps_working_bundle():
    d = _dash()
    d.put_bundle("rep", "<html><body><h1>日报</h1></body></html>".encode("utf-8"))
    state = d.displayable_state(d.state("all"))
    assert any(t["id"] == "rep" for t in state["tabs"])


def _zip_bytes(files):
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, body in files.items():
            zf.writestr(name, body)
    return buf.getvalue()


def test_legacy_data_dump_bundle_does_not_500_render(tmp_path):
    """老库里存着入口页是数据转储的包：恢复失败只能隐藏窗口，不能整页 500。

    2026-12-05 tvy 部署新渲染后首页 500：``displayable_state`` 调
    ``bundles.file``，磁盘清掉后按 zip_b64 恢复，``_extract_zip`` 发现入口页
    只是 JSON 数据转储而抛 BundleError，异常一路冒到 ASGI。一个坏窗口不该
    把整个看板打不开。
    """
    import base64
    import shutil
    from async_dashboard.storage import MemoryBackend
    d = AsyncDashboard(storage=MemoryBackend(), role="main", server_id="main",
                       machine="center", bundle_root=str(tmp_path))
    d.put_bundle("dump", _zip_bytes({"index.html": "<h1>原本正常</h1>"}))
    # 模拟老版本入库、入口页其实是数据转储的那份 zip_b64
    doc = dict(d.storage.get(d.NS_BUNDLE, "dump"))
    bad = ('<html><body><div class="sub">20261203_vol.json'
           ' · 12-03 08:04</div><table class="kv"><tr><th>date</th>'
           '<td>2026-12-03</td></tr></table></body></html>')
    doc.update({"zip_b64": base64.b64encode(
                    _zip_bytes({"index.html": bad})).decode("ascii"),
                "sha256": "deadbeef", "entry": "index.html", "kind": "zip"})
    d.storage.put(d.NS_BUNDLE, "dump", doc)
    shutil.rmtree(str(tmp_path / "dump"))

    panel = [p for p in d.state("all")["tabs"] if p["id"] == "dump"][0]["panels"][0]
    assert d.panel_displayable(panel) is False      # 不再抛 BundleError
    full, err = d.bundle_file("dump", "index.html")
    assert not full and "入口页" in err
    html = d.render()                               # 整页仍能渲染
    assert "dump" not in html


# ── 4. 拿到新数据后，过期的自检报错不再显示 ───────────────────
def _center_panel(pid, title, stamp, *, content="", role=None):
    meta = {"artifact": "center"}
    if role:
        meta["role"] = role
    return {"id": pid, "label_id": "center", "title": title, "kind": "html",
            "content": content, "order": 1, "server_id": "main",
            "machine": "main", "updated_at": stamp, "meta": meta}


def _center_tab(panels):
    return {"id": "center", "title": "中心 · 接入机器", "order": 1,
            "server_id": "main", "machine": "main", "panels": panels}


def test_render_hides_stale_error_after_healthy_panel():
    html = render_dashboard(_state([_center_tab([
        _center_panel("center__err", "中心不可达",
                      "2026-12-04T06:37:49+0800"),
        _center_panel("center__stats", "机器清单",
                      "2026-12-04T08:11:33+0800",
                      content="MACHINE_LIST_MARK")])]))
    assert "MACHINE_LIST_MARK" in html
    assert "中心不可达" not in html


def test_render_keeps_error_when_it_is_newer():
    html = render_dashboard(_state([_center_tab([
        _center_panel("center__err", "中心不可达",
                      "2026-12-04T08:11:33+0800",
                      content="CENTER_DOWN_MARK"),
        _center_panel("center__stats", "机器清单",
                      "2026-12-04T06:37:49+0800")])]))
    assert "CENTER_DOWN_MARK" in html


def test_render_keeps_error_when_no_healthy_panel():
    html = render_dashboard(_state([_center_tab([
        _center_panel("center__err", "中心不可达",
                      "2026-12-04T06:37:49+0800",
                      content="CENTER_DOWN_MARK")])]))
    assert "CENTER_DOWN_MARK" in html


def test_render_hides_error_marked_by_role():
    err = _center_panel("probe", "读取失败", "2026-12-04T06:37:49+0800",
                        content="PROBE_FAILED_MARK", role="error")
    ok = _center_panel("probe__ok", "读取正常", "2026-12-04T08:11:33+0800")
    html = render_dashboard(_state([_center_tab([err, ok])]))
    assert "PROBE_FAILED_MARK" not in html


# ── 5. 操作入口/提示窗口没有数据，不上页面 ───────────────────
def _stock_panel(pid, title, *, content, artifact=None):
    meta = {"task": pid.split("__", 1)[0]}
    if artifact:
        meta["artifact"] = artifact
    return {"id": pid, "label_id": "p_stock", "title": title, "kind": "html",
            "content": content, "order": 1, "server_id": "main",
            "machine": "main", "updated_at": "2026-12-04T08:48:08+0800",
            "meta": meta}


def test_render_hides_login_panel_but_keeps_data():
    tab = {"id": "p_stock", "title": "股票", "order": 1, "server_id": "main",
           "machine": "main",
           "panels": [_stock_panel("xq_watch__login", "雪球扫码登录",
                                   content="LOGIN_MARK", artifact="login"),
                      _stock_panel("report", "日报", content="REPORT_MARK")]}
    html = render_dashboard(_state([tab]))
    assert "LOGIN_MARK" not in html
    assert "REPORT_MARK" in html


def test_render_hides_login_panel_by_id_suffix():
    tab = {"id": "p_stock", "title": "股票", "order": 1, "server_id": "main",
           "machine": "main",
           "panels": [_stock_panel("xq_watch__login", "雪球扫码登录",
                                   content="LOGIN_MARK")]}
    html = render_dashboard(_state([tab]))
    assert "LOGIN_MARK" not in html


def test_render_drops_tab_with_only_login_panel():
    tab = {"id": "p_xq", "title": "雪球", "order": 1, "server_id": "main",
           "machine": "main",
           "panels": [_stock_panel("xq_watch__login", "雪球扫码登录",
                                   content="LOGIN_MARK")]}
    html = render_dashboard(_state([tab]))
    assert "LOGIN_MARK" not in html
    assert "雪球扫码登录" not in html

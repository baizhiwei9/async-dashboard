#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""渲染测试：标签、iframe、图片、图例、模板样例占位、XML 描述。"""
import json

from async_dashboard.render import render_dashboard


def _state(tabs):
    return {"name": "test", "title": "渲染测试", "role": "main", "server_id": "main",
            "scope": "all", "revision": 3, "generated_at": "2026-12-03 10:00:00",
            "tabs": tabs}


def test_iframe_image_and_tabs():
    html = render_dashboard(_state([
        {"id": "a", "title": "标签A", "order": 1, "server_id": "main", "panels": [
            {"id": "f", "title": "嵌入页", "kind": "iframe", "source": "https://x/y.html",
             "order": 1, "server_id": "main"},
            {"id": "i", "title": "图", "kind": "image", "source": "/a.png",
             "order": 2, "server_id": "main"},
        ]},
    ]))
    assert 'src="https://x/y.html"' in html
    assert 'src="/a.png"' in html
    assert 'data-tab="a"' in html
    assert "标签A" in html


def test_legend_and_template_sample():
    html = render_dashboard(_state([
        {"id": "b", "title": "标签B", "order": 2, "server_id": "main", "panels": [
            {"id": "l", "title": "图例", "kind": "legend",
             "content": json.dumps([{"label": "风险", "color": "#f00", "value": 3}]),
             "order": 1, "server_id": "main"},
            {"id": "t", "title": "模板", "kind": "template",
             "content": "<div>信号 {{signal}}</div>",
             "sample": "<div>信号 <b>BUY</b>（样例）</div>",
             "data": {}, "order": 2, "server_id": "main"},
        ]},
    ]))
    assert "风险" in html and "#f00" in html
    assert "模板样例" in html
    assert "BUY" in html


def test_empty_tab_shows_sample():
    html = render_dashboard(_state([
        {"id": "empty", "title": "空标签", "order": 1, "server_id": "main",
         "panels": [], "meta": {}},
    ]))
    assert "模板样例" in html
    assert "empty" in html


def test_xml_embed():
    xml = ('<panel><embed type="iframe" src="https://a/b.html" title="XML 页"/>'
           '<legend><item label="机会" color="#0f0" value="2"/></legend></panel>')
    html = render_dashboard(_state([
        {"id": "x", "title": "XML", "order": 1, "server_id": "main", "panels": [
            {"id": "x1", "title": "XML", "kind": "xml", "content": xml,
             "order": 1, "server_id": "main"},
        ]},
    ]))
    assert 'src="https://a/b.html"' in html
    assert "机会" in html


def test_html_escaped_in_markdown():
    html = render_dashboard(_state([
        {"id": "m", "title": "MD", "order": 1, "server_id": "main", "panels": [
            {"id": "m1", "title": "MD", "kind": "markdown",
             "content": "## 标题\n\n- a\n- b\n\n`<script>`", "order": 1,
             "server_id": "main"},
        ]},
    ]))
    assert "标题" in html and "<li>a</li>" in html
    assert "&lt;script&gt;" in html

# ── 按日归档 / 日期切换 ──

def _d(today, delta):
    from datetime import timedelta
    return today + timedelta(days=delta)


def _day(today, delta):
    from datetime import timedelta
    return (today + timedelta(days=delta)).strftime("%Y%m%d")


def _htmlzip(pid, title, data_time):
    return {"id": pid, "title": title, "kind": "htmlzip",
            "source": "/files/bundles/p_stock/%s/index.html" % pid,
            "order": 5, "server_id": "coze",
            "meta": {"data_time": data_time}}


def test_dedupe_keeps_one_per_day():
    from async_dashboard.render import _cst_today
    today = _cst_today()
    days = [_day(today, 0), _day(today, -1)]
    tabs = [{"id": "p_stock", "title": "股票", "server_id": "coze", "panels": [
        _htmlzip("structural_factor__report__%s" % d, "结构因子",
                 "%s-%s-%s 16:00" % (d[:4], d[4:6], d[6:]))
        for d in days
    ]}]
    html = render_dashboard(_state(tabs))
    # 两天各留一版，不被去重合并
    for d in days:
        assert "structural_factor__report__%s" % d in html
    assert 'class="datesel"' in html
    assert "保留最近" in html
    assert 'data-date="%s-%s-%s"' % (days[0][:4], days[0][4:6], days[0][6:]) in html
    assert "今天" in html and "昨天" in html


def test_dedupe_within_same_day_keeps_latest():
    from async_dashboard.render import _cst_today
    d = _day(_cst_today(), 0)
    tabs = [{"id": "p_stock", "title": "股票", "server_id": "coze", "panels": [
        _htmlzip("t__report__%s" % d, "报告", "2026-01-01 00:00"),
        _htmlzip("t__report__%s" % d, "报告", "2026-01-02 00:00"),
    ]}]
    html = render_dashboard(_state(tabs))
    assert html.count('id="panel-t__report__%s"' % d) == 1


def test_undated_hidden_when_dated_exists():
    from async_dashboard.render import _cst_today
    d = _day(_cst_today(), 0)
    iso = "%s-%s-%s" % (d[:4], d[4:6], d[6:])
    tabs = [{"id": "p_stock", "title": "股票", "server_id": "coze", "panels": [
        _htmlzip("vol_surface_vix__report", "波动率", iso + " 08:00"),
        _htmlzip("vol_surface_vix__report__%s" % d, "波动率", iso + " 16:00"),
    ]}]
    html = render_dashboard(_state(tabs))
    assert 'id="panel-vol_surface_vix__report"' not in html
    assert 'id="panel-vol_surface_vix__report__%s"' % d in html


def test_undated_login_panel_survives_dated():
    from async_dashboard.render import _cst_today
    d = _day(_cst_today(), 0)
    iso = "%s-%s-%s" % (d[:4], d[4:6], d[6:])
    tabs = [{"id": "p_stock", "title": "股票", "server_id": "coze", "panels": [
        _htmlzip("xq_watch__report__%s" % d, "雪球", iso + " 16:00"),
        {"id": "xq_watch__login", "title": "雪球扫码登录", "kind": "html",
         "content": "<div>扫码</div>", "order": 1, "server_id": "coze",
         "meta": {"task": "xq_watch", "artifact": "login"}},
    ]}]
    html = render_dashboard(_state(tabs))
    assert 'id="panel-xq_watch__login"' in html


def test_old_dated_panels_dropped():
    from async_dashboard.render import _cst_today
    old = _day(_cst_today(), -10)
    new = _day(_cst_today(), 0)
    tabs = [{"id": "p_stock", "title": "股票", "server_id": "coze", "panels": [
        _htmlzip("t__report__%s" % old, "报告", "2026-01-01 00:00"),
        _htmlzip("t__report__%s" % new, "报告", "2026-01-02 00:00"),
    ]}]
    html = render_dashboard(_state(tabs))
    assert "__%s" % old not in html
    assert "__%s" % new in html


def test_date_meta_preferred_over_id():
    from async_dashboard.render import _cst_today
    d = _day(_cst_today(), 0)
    iso = "%s-%s-%s" % (d[:4], d[4:6], d[6:])
    p = _htmlzip("t__report__20200101", "报告", iso + " 16:00")
    p["meta"]["date"] = iso
    html = render_dashboard(_state([{"id": "p_stock", "title": "股票",
                                     "server_id": "coze", "panels": [p]}]))
    assert 'data-date="%s"' % iso in html


def test_single_day_still_shows_datebar():
    """只有一天时也显示日期条：让用户知道在看哪天的报告、会保留一周。"""
    from async_dashboard.render import _cst_today
    d = _day(_cst_today(), 0)
    iso = "%s-%s-%s" % (d[:4], d[4:6], d[6:])
    tabs = [{"id": "p_stock", "title": "股票", "server_id": "coze", "panels": [
        _htmlzip("t__report__%s" % d, "报告", iso + " 16:00"),
    ]}]
    html = render_dashboard(_state(tabs))
    assert 'class="datesel"' in html and 'data-date="%s"' % iso in html
    assert "保留最近" in html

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
    assert 'data-type="misc"' in html and 'nav class="types"' in html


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


def test_empty_factor_tab_shows_factor_sample():
    """因子大类没有窗口时给因子专属范本样，不再拿通用样例顶。"""
    html = render_dashboard(_state([
        {"id": "p_factor", "title": "因子", "order": 1, "server_id": "main",
         "panels": [], "meta": {"section": "factor"}},
    ]))
    assert 'data-type="factor"' in html
    assert "因子模板" in html and "IC 均值" in html
    assert "这是一个标签页的样子" not in html


def test_empty_other_tab_keeps_default_sample():
    html = render_dashboard(_state([
        {"id": "p_stock", "title": "股票", "order": 1, "server_id": "main",
         "panels": [], "meta": {"section": "stock"}},
    ]))
    assert "这是一个标签页的样子" in html
    assert "因子模板" not in html


def test_tab_template_overrides_type_sample():
    """接入方自己推的 tab 范本样优先级最高。"""
    html = render_dashboard(_state([
        {"id": "p_factor", "title": "因子", "order": 1, "server_id": "main",
         "panels": [], "meta": {"section": "factor",
                                "template": "<div>自定义因子样例</div>"}},
    ]))
    assert "自定义因子样例" in html
    assert "因子模板" not in html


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


def test_markdown_font_color_and_blockquote():
    html = render_dashboard(_state([
        {"id": "m", "title": "MD", "order": 1, "server_id": "main", "panels": [
            {"id": "m1", "title": "MD", "kind": "markdown",
             "content": "> 分层说明\n\n"
                        "商品腿: <font color='red'>-3.9%</font>、"
                        "<font color='green'>**+1.0%**</font>",
             "order": 1, "server_id": "main"},
        ]},
    ]))
    assert '<span style="color:red">-3.9%</span>' in html
    assert '<span style="color:green"><b>+1.0%</b></span>' in html
    assert "<blockquote>" in html and "分层说明" in html
    assert "<font" not in html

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


def test_dedupe_keeps_digit_task_names_apart():
    """hs300 / hs500 只差数字，不能被 stem 归一成同一个窗口。"""
    from async_dashboard.render import _cst_today
    d = _day(_cst_today(), 0)
    iso = "%s-%s-%s" % (d[:4], d[4:6], d[6:])
    tabs = [{"id": "p_stock", "title": "股票", "server_id": "coze", "panels": [
        _htmlzip("hs300__report__%s" % d, "报告", iso + " 16:00"),
        _htmlzip("hs500__report__%s" % d, "报告", iso + " 16:00"),
    ]}]
    html = render_dashboard(_state(tabs))
    assert 'id="panel-hs300__report__%s"' % d in html
    assert 'id="panel-hs500__report__%s"' % d in html


def test_v5_v6_signals_not_merged():
    """v5 / v6 只差数字，不能被 stem 归一成同一个窗口。"""
    from async_dashboard.render import _cst_today
    d = _day(_cst_today(), 0)
    iso = "%s-%s-%s" % (d[:4], d[4:6], d[6:])
    tabs = [{"id": "p_stock", "title": "股票", "server_id": "coze", "panels": [
        _htmlzip("v5_signal__report__%s" % d, "信号", iso + " 16:00"),
        _htmlzip("v6_signal__report__%s" % d, "信号", iso + " 16:00"),
    ]}]
    html = render_dashboard(_state(tabs))
    assert 'id="panel-v5_signal__report__%s"' % d in html
    assert 'id="panel-v6_signal__report__%s"' % d in html


def test_undated_other_index_not_hidden():
    """hs300 的无日期旧窗口，不应被 hs500 的按日窗口当成同基名藏掉。"""
    from async_dashboard.render import _cst_today
    d = _day(_cst_today(), 0)
    iso = "%s-%s-%s" % (d[:4], d[4:6], d[6:])
    tabs = [{"id": "p_stock", "title": "股票", "server_id": "coze", "panels": [
        _htmlzip("hs300__report", "报告", iso + " 08:00"),
        _htmlzip("hs500__report__%s" % d, "报告", iso + " 16:00"),
    ]}]
    html = render_dashboard(_state(tabs))
    assert 'id="panel-hs300__report"' in html
    assert 'id="panel-hs500__report__%s"' % d in html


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


def test_login_panel_not_rendered_with_dated_report():
    """扫码登录只是操作入口，不是数据；任务停用后不该再占版面。

    2026-12-17 起雪球自选股监控（xq_watch）整块不展示（用户：内容有误、别展示），
    按日窗口也不再渲染。
    """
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
    assert 'id="panel-xq_watch__login"' not in html
    assert 'id="panel-xq_watch__report__%s"' % d not in html


def test_old_dated_panels_dropped():
    from async_dashboard.render import _cst_today
    old = _day(_cst_today(), -40)     # 展示层保留 30 天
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


# ── 远端机器窗口不能被本机任务清单误删；待产出占位不挡历史 ──

def test_foreign_machine_panels_survive_owner_task_filter():
    """p_stock 的 meta.tasks 是本机声明，不能把 DockerMate 推来的窗口滤掉。"""
    tabs = [{
        "id": "p_stock", "title": "股票", "machine": "coze", "server_id": "coze",
        "meta": {"tasks": ["longxia"]},
        "panels": [
            _htmlzip("longxia__report", "龙虾", "2026-12-03 16:33"),
            {"id": "tda_spd__report", "title": "TDA", "kind": "htmlzip",
             "source": "/files/bundles/p_stock/tda/index.html",
             "machine": "domate", "meta": {"data_time": "2026-12-03 09:00"}},
        ],
    }]
    html = render_dashboard(_state(tabs))
    assert 'id="panel-tda_spd__report"' in html
    assert "src: domate" in html
    assert "domate" in html


def test_retired_private_kept_for_foreign_split_group():
    """p_stock 里混进的远端窗口不能证明远端已升级，远端 p_private 要留着。"""
    tabs = [
        {"id": "p_stock", "title": "股票", "machine": "coze", "server_id": "coze",
         "meta": {"tasks": ["longxia"]},
         "panels": [_htmlzip("longxia__report", "龙虾", "2026-12-03 16:33"),
                    {"id": "tda_spd__report", "title": "TDA", "kind": "htmlzip",
                     "source": "/files/bundles/p_stock/tda/index.html",
                     "machine": "domate", "meta": {"data_time": "2026-12-03 09:00"}}]},
        {"id": "p_private", "title": "私有任务", "machine": "domate",
         "server_id": "", "panels": [
             {"id": "ot_unified__report", "title": "期权", "kind": "htmlzip",
              "source": "/files/bundles/p_private/ot/index.html",
              "machine": "domate", "meta": {"data_time": "2026-12-03 09:30"}}]},
    ]
    html = render_dashboard(_state(tabs))
    assert 'data-tab="p_private"' in html
    assert 'id="panel-ot_unified__report"' in html


def test_pending_placeholder_hidden_when_real_report_exists():
    """按日模板占位不能在日期下拉框里造出「今天」空页、挡住昨天报告。"""
    from async_dashboard.render import _cst_today
    today = _cst_today()
    y = _day(today, -1)
    t = _day(today, 0)
    iso_y = "%s-%s-%s" % (y[:4], y[4:6], y[6:])
    tabs = [{"id": "p_realestate", "title": "地产", "machine": "coze",
             "server_id": "coze", "panels": [
                 _htmlzip("house_page__report__%s" % y, "京沪二手房",
                          iso_y + " 16:03"),
                 {"id": "house_page__report__%s" % t, "title": "京沪二手房",
                  "kind": "template", "server_id": "coze",
                  "sample": "<div>任务还没图片产出（模板样例）</div>",
                  "data": {"task": "house_page"},
                  "meta": {"task": "house_page", "artifact": "pending"}},
             ]}]
    html = render_dashboard(_state(tabs))
    assert 'id="panel-house_page__report__%s"' % t not in html
    assert 'id="panel-house_page__report__%s"' % y in html
    assert 'data-date="%s"' % iso_y in html
    assert "模板样例" not in html


def test_data_time_fallback_marks_ingest_time():
    """老客户端没带数据时间：显示入库时间，并把 UTC 换算成东八区。"""
    tab = {"id": "m", "title": "远程", "machine": "domate", "server_id": "",
           "panels": [{"id": "x1", "title": "旧窗口", "kind": "image",
                       "source": "/a.png", "updated_at": "2026-12-03T18:09:11+0000",
                       "meta": {}}]}
    html = render_dashboard(_state([tab]))
    assert "入库时间 2026-12-04 02:09" in html


def test_tab_note_shows_latest_data_time():
    from async_dashboard.render import _cst_today
    d = _day(_cst_today(), 0)
    iso = "%s-%s-%s" % (d[:4], d[4:6], d[6:])
    tabs = [{"id": "p_stock", "title": "股票", "machine": "coze",
             "server_id": "coze", "panels": [
                 _htmlzip("a__report__%s" % d, "A", iso + " 16:03"),
                 _htmlzip("b__report__%s" % d, "B", iso + " 18:47"),
             ]}]
    html = render_dashboard(_state(tabs))
    assert "最新数据时间 %s 18:47" % iso in html


# ── 类型归档 / 远端窗口从文件名取日期 ──

def test_panel_type_rules():
    from async_dashboard.render import _panel_type
    stock = {"id": "p_stock", "meta": {"section": "stock"}}
    assert _panel_type({"title": "结构因子", "meta": {"task": "structural_factor"}},
                       stock) == "factor"
    assert _panel_type({"title": "利率三因子", "meta": {}}, stock) == "bond"
    assert _panel_type({"title": "市场融资风险扫描", "meta": {}}, stock) == "liquidity"
    assert _panel_type({"title": "分析力学量化日报", "meta": {}}, stock) == "stock"
    assert _panel_type({"title": "CN 地产周报", "meta": {}}, stock) == "realestate"
    assert _panel_type({"title": "解说 · 结构因子", "meta": {}},
                       {"id": "p_upload"}) == "factor"
    assert _panel_type({"title": "认不出", "meta": {}},
                       {"id": "p_macro_bond"}) == "macro"
    # 银行理财全景监测含中债/10Y 国债/利差，归债券而不是宏观
    assert _panel_type({"title": "银行理财全景监测 · 报告",
                        "meta": {"task": "wealth_monitor"}},
                       {"id": "p_bond"}) == "bond"
    # #78：CDS 归信用，即使父标签声明 bond 也不再落债券
    assert _panel_type({"title": "2026-12-08_cds_panel", "meta": {}},
                       {"id": "p_bond", "meta": {"section": "bond"}}) == "credit"


def test_panel_date_from_image_title_or_filename():
    """远端没给 meta.date：图片标题/文件名里的日期要能进日期下拉。"""
    from async_dashboard.render import _cst_today
    iso = _cst_today().strftime("%Y-%m-%d")
    compact = iso.replace("-", "")
    tabs = [{"id": "p_bond", "title": "债券", "machine": "domate",
             "server_id": "", "meta": {"section": "bond"}, "panels": [
                 # CDS 自 #78 起归「信用」；这条用例只验证日期抽取，
                 # 用无类型歧义的债券面板，避免把归档规则也混进来。
                 {"id": "term_premium_%s" % compact,
                  "title": "%s_term_premium" % iso, "kind": "image",
                  "source": "/files/bundles/p_bond/term_premium.png", "meta": {}},
             ]}]
    html = render_dashboard(_state(tabs))
    assert 'data-date="%s"' % iso in html
    assert 'data-type="bond"' in html
    assert "来源 domate" in html


def test_full_html_panel_isolated_in_srcdoc_iframe():
    """整页 HTML 窗口不能内联：它自带的 body 背景会把主看板刷成别的主题色。"""
    report = ('<!DOCTYPE html><html><head><style>'
              'body{margin:0;background:#f8fafc;color:#0f172a}</style></head>'
              '<body><h1>美债监控周报</h1></body></html>')
    html = render_dashboard(_state([
        {"id": "p_misc", "title": "其他", "order": 1, "server_id": "main",
         "meta": {"section": "misc"}, "panels": [
             {"id": "us_treasury", "title": "美债监控周报", "kind": "html",
              "content": report, "order": 1, "server_id": "main"},
         ]},
    ]))
    assert "<iframe srcdoc=" in html
    # 内联的 <style>/<body> 不能出现在主页面里（只在 srcdoc 属性中，已被转义）
    body_start = html.index('<article class="panel')
    assert "<style>body{margin:0;background:#f8fafc" not in html[body_start:]


def test_plain_html_fragment_still_inline():
    """普通片段（没有 <style>/<body>）继续内联，不套 iframe。"""
    html = render_dashboard(_state([
        {"id": "p_misc", "title": "其他", "order": 1, "server_id": "main",
         "meta": {"section": "misc"}, "panels": [
             {"id": "frag", "title": "小片段", "kind": "html",
              "content": "<div class=\"kpi\">48.2</div>", "order": 1,
              "server_id": "main"},
         ]},
    ]))
    assert '<div class="kpi">48.2</div>' in html
    assert "srcdoc" not in html


def test_industry_is_own_top_level_type():
    """行业要独立成一类：p_industry 的窗口落「行业」区块，不并进股票/其他。"""
    from async_dashboard.render import _panel_type, _tab_type
    tab = {"id": "p_industry", "title": "行业", "machine": "NAS",
           "meta": {"section": "industry", "tasks": ["industry_matrix"]}}
    assert _tab_type(tab) == "industry"
    assert _panel_type({"title": "行业多空分析表",
                        "meta": {"task": "industry_matrix"}}, tab) == "industry"
    assert _panel_type({"title": "行业多空分析表", "meta": {}}, tab) == "industry"
    assert _panel_type({"title": "随便什么", "meta": {}},
                       {"id": "p_industry"}) == "industry"


def test_hidden_task_key_not_rendered():
    """用户点名「错了、别展示」的任务（如雪球自选股监控）渲染层直接隐掉。"""
    from async_dashboard.render import _cst_today
    d = _cst_today().strftime("%Y%m%d")
    tabs = [{"id": "p_stock", "title": "股票", "machine": "coze",
             "server_id": "coze", "panels": [
                 _htmlzip("xq_watch__report", "雪球实盘 · 自选股监控", "2026-12-04 02:09"),
                 _htmlzip("northbound_page__report__%s" % d, "北向方向估算",
                          "2026-12-16 16:00"),
             ]}]
    html = render_dashboard(_state(tabs))
    assert "xq_watch__report" not in html
    assert "北向方向估算" in html


def test_predict_is_own_top_level_type():
    """概率回补报告独立成「预测回补」顶层 tab，不落进其他。"""
    from async_dashboard.render import TYPE_ORDER, TYPE_TITLES, _panel_type, _tab_type
    assert "predict" in TYPE_ORDER
    assert TYPE_TITLES["predict"] == "预测回补"
    tab = {"id": "p_predict", "title": "预测回补", "machine": "coze",
           "meta": {"section": "predict", "tasks": ["predict_backfill_daily"]}}
    assert _tab_type(tab) == "predict"
    assert _panel_type({"title": "涨跌概率回补调优日报",
                        "meta": {"task": "predict_backfill_daily"}}, tab) == "predict"
    assert _panel_type({"title": "涨跌概率回补调优日报", "meta": {}}, tab) == "predict"
    assert _panel_type({"title": "随便什么", "meta": {}},
                       {"id": "p_predict"}) == "predict"


def test_commodity_overview_is_own_top_level_type():
    """「大宗商品概览」独立成顶层大 tab，不再并进期货；挑选进来的项目跟标签走。"""
    from async_dashboard.render import (
        TYPE_ORDER, TYPE_TITLES, _panel_type, _tab_type)
    assert "commodity" in TYPE_ORDER
    assert TYPE_TITLES["commodity"] == "大宗商品概览"
    assert TYPE_ORDER.index("commodity") > TYPE_ORDER.index("futures")
    tab = {"id": "p_commodity", "title": "大宗商品概览", "machine": "coze",
           "meta": {"section": "commodity",
                    "tasks": ["commodity_overview", "futures_base_tech_resonance"]}}
    assert _tab_type(tab) == "commodity"
    assert _panel_type({"title": "大宗商品概览", "meta": {}}, tab) == "commodity"
    assert _panel_type({"title": "大宗商品比价与指数日报 · 2026-12-31 · 图 1",
                        "meta": {}}, tab) == "commodity"
    # 被挑进概览的期货/横截面报告跟着标签走，不被标题规则抢回期货
    assert _panel_type({"title": "期货基本面×缠论共振日报 + TSMOM 横截面对冲（20:35）"},
                       tab) == "commodity"
    assert _panel_type({"title": "横截面对冲（含股指）配对日报 · 2026-12-31"},
                       tab) == "commodity"
    # 标题兜底也认「大宗商品」，但普通期货策略仍归期货
    assert _panel_type({"title": "大宗商品概览", "meta": {}},
                       {"id": "p_other"}) == "commodity"
    assert _panel_type({"title": "有色金属基差日报", "meta": {}},
                       {"id": "p_futures", "meta": {"section": "futures"}}) == "futures"

# -*- coding: utf-8 -*-
"""表格与指标卡两种窗口的渲染契约。

它们解决的是同一件事：把结构化数据直接交给渲染器，而不是让每个项目
自己拼 HTML。框架只做排版与颜色槽，数值不换算、涨跌不推断。
"""
from __future__ import annotations

from async_dashboard.model import PANEL_KINDS, Panel
from async_dashboard.render import render_panel


def _panel(kind, data=None, **kw):
    return Panel(id="p1", label_id="t1", title="测试窗口", kind=kind,
                 data=data or {}, **kw).clean().to_row()


def test_kinds_registered():
    assert "table" in PANEL_KINDS
    assert "metrics" in PANEL_KINDS


def test_table_kind_survives_clean():
    p = Panel(id="p", label_id="t", kind="table",
              data={"columns": ["a"], "rows": [[1]]}).clean()
    assert p.kind == "table"
    assert "original_kind" not in p.meta


def test_metrics_kind_survives_clean():
    p = Panel(id="p", label_id="t", kind="metrics",
              data={"items": [{"label": "x", "value": 1}]}).clean()
    assert p.kind == "metrics"


def test_unknown_kind_still_falls_back_to_html():
    p = Panel(id="p", label_id="t", kind="sparkline").clean()
    assert p.kind == "html"
    assert p.meta.get("original_kind") == "sparkline"


def test_table_renders_header_and_rows():
    html = render_panel(_panel("table", {
        "columns": [{"key": "code", "title": "代码"}, {"key": "pct", "title": "涨跌 %"}],
        "rows": [{"code": "sh510300", "pct": "-0.19"}, {"code": "sh588000", "pct": "1.02"}],
        "caption": "ETF 盘点",
    }))
    assert '<table class="tbl">' in html
    assert "代码" in html and "涨跌 %" in html
    assert "sh510300" in html and "sh588000" in html
    assert "<caption>ETF 盘点</caption>" in html
    assert html.count("<tr>") == 3


def test_table_numeric_cell_right_aligned():
    html = render_panel(_panel("table", {"columns": ["x"], "rows": [["-0.19"], ["abc"]]}))
    assert '<td class="num">-0.19</td>' in html
    assert "<td>abc</td>" in html


def test_table_cell_tone_and_title():
    html = render_panel(_panel("table", {
        "columns": ["x"],
        "rows": [[{"v": "1.02", "tone": "up", "title": "较昨收"}],
                 [{"v": "-0.5", "tone": "down"}]],
    }))
    assert '<td class="num up" title="较昨收">1.02</td>' in html
    assert '<td class="num down">-0.5</td>' in html


def test_table_list_columns_and_rows():
    html = render_panel(_panel("table", {"columns": ["a", "b"], "rows": [[1, 2], [3, 4]]}))
    assert html.count("<tr>") == 3


def test_table_note_rendered():
    html = render_panel(_panel("table", {"columns": ["a"], "rows": [[1]], "note": "口径：收盘价"}))
    assert "口径：收盘价" in html


def test_table_without_data_shows_sample():
    html = render_panel(_panel("table", {}))
    assert "表格还没有数据" in html
    assert "模板样例" in html


def test_metrics_renders_cards():
    html = render_panel(_panel("metrics", {"items": [
        {"label": "核心成交额", "value": "563.52", "unit": "亿", "tone": "warn",
         "hint": "较昨日 +2%"},
        {"label": "活跃占比", "value": "0.86", "unit": "%"},
    ], "cols": 2}))
    assert '<div class="metrics" style="--cols:2">' in html
    assert "核心成交额" in html and "563.52" in html and "亿" in html
    assert "较昨日 +2%" in html
    assert 'class="metric warn"' in html


def test_metrics_scalar_item_falls_back_to_value():
    html = render_panel(_panel("metrics", {"items": ["7.2"]}))
    assert '<div class="metric">' in html
    assert "7.2" in html


def test_metrics_without_data_shows_sample():
    html = render_panel(_panel("metrics", {}))
    assert "指标卡还没有数据" in html


def test_existing_kinds_unaffected():
    html = render_panel(_panel("markdown", content="# 标题"))
    assert "标题" in html

def test_table_column_align_applied_to_header_and_cells():
    html = render_panel(_panel("table", {
        "columns": [{"key": "code", "title": "代码", "align": "right"},
                    {"key": "pct", "title": "涨跌", "align": "center"}],
        "rows": [{"code": "sh510300", "pct": "1.0"}],
    }))
    assert '<th class="right">代码</th>' in html
    assert '<th class="center">涨跌</th>' in html
    assert '<td class="right">sh510300</td>' in html
    assert '<td class="num center">1.0</td>' in html


def test_metrics_cols_uses_css_variable_not_inline_grid():
    html = render_panel(_panel("metrics", {"cols": 3,
                                           "items": [{"label": "x", "value": 1}]}))
    assert "--cols:3" in html
    assert "grid-template-columns" not in html


def test_table_data_is_capped_with_visible_note():
    from async_dashboard.model import DATA_MAX_TABLE_ROWS
    rows = [[i] for i in range(DATA_MAX_TABLE_ROWS + 5)]
    p = Panel(id="p", label_id="t", kind="table",
              data={"columns": ["n"], "rows": rows}).clean()
    assert len(p.data["rows"]) == DATA_MAX_TABLE_ROWS
    assert p.data["truncated_rows"] == 5
    html = render_panel(p.to_row())
    assert "还有 5 行未显示" in html


def test_table_cols_capped_with_visible_note():
    from async_dashboard.model import DATA_MAX_TABLE_COLS
    cols = ["c%d" % i for i in range(DATA_MAX_TABLE_COLS + 2)]
    row = list(range(DATA_MAX_TABLE_COLS + 2))
    p = Panel(id="p", label_id="t", kind="table",
              data={"columns": cols, "rows": [row]}).clean()
    assert len(p.data["columns"]) == DATA_MAX_TABLE_COLS
    assert p.data["truncated_cols"] == 2
    html = render_panel(p.to_row())
    assert "还有 2 列未显示" in html


def test_metrics_items_capped_with_visible_note():
    from async_dashboard.model import DATA_MAX_METRIC_ITEMS
    items = [{"label": "x%d" % i, "value": i} for i in range(DATA_MAX_METRIC_ITEMS + 3)]
    p = Panel(id="p", label_id="t", kind="metrics",
              data={"items": items}).clean()
    assert len(p.data["items"]) == DATA_MAX_METRIC_ITEMS
    html = render_panel(p.to_row())
    assert "还有 3 项未显示" in html

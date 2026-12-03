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
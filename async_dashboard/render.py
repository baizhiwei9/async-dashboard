#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""渲染器：把 state 变成一页 HTML。

约定
────
- **标签 = tab 页**，标签下的每个面板 = 一个嵌入窗口；
- 面板类型：``html`` / ``markdown`` / ``iframe`` / ``xml`` / ``image`` / ``legend`` / ``template``；
- **范本样**：标签没有任何窗口、或模板型面板没拿到数据时，在窗口顶部展示样例，
  并标一行「模板样例」。这样新接入的任务先看到"应该长什么样"，不是空白页。
- 所有文本都转义；``html`` 类型视为可信内容（由服务端自己写入）。
"""
from __future__ import annotations

import html as _html
import json
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from xml.etree import ElementTree as ET

DEFAULT_SAMPLE = """
<div class="sample-card">
  <div class="sample-title">范本样 · 这是一个标签页的样子</div>
  <div class="sample-grid">
    <div class="sample-kpi"><b>指标</b><span>48.2</span></div>
    <div class="sample-kpi"><b>变化</b><span>-1.3%</span></div>
    <div class="sample-kpi"><b>状态</b><span>观察</span></div>
  </div>
  <div class="sample-chart"><i style="height:38%"></i><i style="height:56%"></i>
    <i style="height:44%"></i><i style="height:72%"></i><i style="height:61%"></i>
    <i style="height:83%"></i><i style="height:70%"></i></div>
  <div class="sample-legend"><span><i style="background:#e05a5a"></i>风险</span>
    <span><i style="background:#4a90e2"></i>中性</span>
    <span><i style="background:#37b26c"></i>机会</span></div>
  <div class="sample-note">接入方把 tab 与窗口推给 /api/v1/messages，这里就会换成真实内容。</div>
</div>
"""

_CSS = """
:root{--bg:#0f1216;--panel:#171c22;--line:#262d36;--txt:#d7dee8;--dim:#8a95a5;
--accent:#4a90e2;--ok:#37b26c;--warn:#e0a33a;--risk:#e05a5a}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);
font:14px/1.55 -apple-system,"PingFang SC","Noto Sans SC","Microsoft YaHei",sans-serif}
header.top{display:flex;align-items:baseline;gap:14px;padding:18px 26px 12px;
border-bottom:1px solid var(--line);flex-wrap:wrap}
.brand{font-size:18px;font-weight:650;letter-spacing:.3px}
.role{font-size:12px;padding:2px 8px;border:1px solid var(--line);border-radius:999px;
color:var(--dim)}
.meta{margin-left:auto;color:var(--dim);font-size:12px}
nav.machines{display:flex;gap:10px;padding:10px 26px;border-bottom:1px solid var(--line);
flex-wrap:wrap}
nav.machines button{background:transparent;border:1px solid var(--line);color:var(--dim);
padding:5px 12px;border-radius:999px;cursor:pointer;font-size:12px}
nav.machines button.active{background:var(--panel);color:var(--txt);border-color:var(--accent)}
nav.tabs{display:flex;gap:8px;padding:12px 26px 0;overflow-x:auto;border-bottom:1px solid var(--line)}
nav.tabs button{background:transparent;border:1px solid transparent;border-bottom:none;
color:var(--dim);padding:9px 14px;border-radius:8px 8px 0 0;cursor:pointer;font-size:13px}
nav.tabs button.active{background:var(--panel);border-color:var(--line);color:var(--txt)}
nav.tabs .count{display:inline-block;margin-left:6px;font-size:11px;color:var(--dim)}
nav.subtabs{display:flex;gap:6px;margin:0 0 14px;flex-wrap:wrap}
nav.subtabs button{background:transparent;border:1px solid var(--line);color:var(--dim);
padding:5px 12px;border-radius:8px;cursor:pointer;font-size:12px}
nav.subtabs button.active{background:var(--panel);color:var(--txt);border-color:var(--accent)}
div.subpanel{display:none}
div.subpanel.active{display:block}
div.datebar{display:flex;align-items:center;gap:10px;margin:0 0 14px;flex-wrap:wrap}
div.datebar label{font-size:12px;color:var(--dim);display:flex;align-items:center;gap:8px}
div.datebar select{background:var(--panel);color:var(--txt);border:1px solid var(--line);
border-radius:8px;padding:6px 12px;font-size:13px;cursor:pointer}
div.datebar select:hover{border-color:var(--accent)}
.datehint{font-size:12px;color:var(--dim)}
div.dategroup{display:none}
div.dategroup.active{display:block}
main{padding:20px 26px 60px}
section.tab{display:none}
section.tab.active{display:block}
section.tab>h2{margin:2px 0 4px;font-size:17px}
.tab-note{color:var(--dim);font-size:12px;margin-bottom:14px}
article.panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;
margin-bottom:16px;overflow:hidden}
article.panel>header{display:flex;align-items:center;gap:8px 10px;padding:10px 14px;
border-bottom:1px solid var(--line);flex-wrap:wrap}
article.panel>header h3{margin:0;font-size:14px;font-weight:600;line-height:1.4;
flex:1 1 auto;min-width:0;overflow-wrap:anywhere}
.panel-badges{display:flex;align-items:center;gap:8px;flex-wrap:wrap;
margin-left:auto;max-width:100%}
@media (max-width:640px){
article.panel>header h3{flex:1 1 100%}
.panel-badges{margin-left:0}
}
.kind{font-size:11px;color:var(--dim);border:1px solid var(--line);border-radius:999px;
padding:1px 7px}
.src{font-size:11px;color:var(--warn);border:1px solid rgba(224,163,58,.45);
border-radius:999px;padding:1px 8px;font-weight:400;white-space:nowrap}
.zoom{font-size:11px;color:var(--accent);border:1px solid rgba(74,144,226,.5);
border-radius:999px;padding:1px 8px;text-decoration:none;white-space:nowrap}
.zoom:hover{background:rgba(74,144,226,.12)}
.dtime{font-size:11px;color:var(--dim);border:1px dashed var(--line);border-radius:999px;
padding:1px 8px;white-space:nowrap}
.fsbtn{background:transparent;border:1px solid var(--line);color:var(--dim);
padding:4px 10px;border-radius:8px;cursor:pointer;font-size:12px}
.fsbtn:hover{color:var(--txt);border-color:var(--accent)}
body.fs main{padding:10px 16px}
body.fs .panel-body iframe{height:calc(100vh - 170px)!important;min-height:480px}
.panel-body{padding:14px}
.panel-body iframe{width:100%;border:0;border-radius:6px;background:#fff}
.panel-body img{max-width:100%;border-radius:6px;display:block}
.panel-body pre.raw{white-space:pre-wrap;word-break:break-word;color:var(--dim);
font-size:12px;margin:0}
.tpl-sample{border:1px dashed var(--line);border-radius:8px;padding:14px;margin-bottom:14px;
background:rgba(74,144,226,.05)}
.tpl-sample .badge{display:inline-block;font-size:11px;color:var(--warn);
border:1px solid rgba(224,163,58,.45);border-radius:999px;padding:1px 8px;margin-bottom:8px}
.sample-card{color:var(--dim)}
.sample-title{color:var(--txt);font-size:13px;margin-bottom:10px}
.sample-grid{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:10px}
.sample-kpi{border:1px solid var(--line);border-radius:8px;padding:8px 12px;min-width:110px}
.sample-kpi b{display:block;font-size:11px;color:var(--dim);font-weight:400}
.sample-kpi span{font-size:18px}
.sample-chart{display:flex;align-items:flex-end;gap:6px;height:70px;margin:6px 0 10px}
.sample-chart i{flex:1;background:linear-gradient(180deg,#4a90e2,#2a5c94);border-radius:3px 3px 0 0}
.sample-legend{display:flex;gap:14px;font-size:12px;margin-bottom:8px}
.sample-legend i{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:5px}
.sample-note{font-size:12px}
ul.legend{list-style:none;display:flex;gap:14px;flex-wrap:wrap;margin:0;padding:0}
ul.legend li{display:flex;align-items:center;gap:6px;font-size:12px;color:var(--dim)}
ul.legend i{width:9px;height:9px;border-radius:2px;display:inline-block}
.md h1,.md h2,.md h3{margin:14px 0 6px}
.md p{margin:6px 0}
.md code{background:#0b0e12;padding:1px 5px;border-radius:4px;font-size:12px}
.md table{border-collapse:collapse;margin:8px 0}
.md th,.md td{border:1px solid var(--line);padding:5px 9px;font-size:12px}
.empty{color:var(--dim);font-size:13px}
footer{padding:18px 26px;border-top:1px solid var(--line);color:var(--dim);font-size:12px}
"""

_JS = """
(function(){
  function all(sel, root){return Array.prototype.slice.call((root||document).querySelectorAll(sel));}
  var groups = all('nav.tabbar');
  var machineBtns = all('nav.machines button');
  var multi = groups.length > 1;

  function groupOf(machine){
    for (var i=0;i<groups.length;i++){
      if (groups[i].getAttribute('data-machine') === machine) return groups[i];
    }
    return null;
  }
  function showTab(group, tabId){
    var machine = group.getAttribute('data-machine');
    all('button', group).forEach(function(b){
      b.classList.toggle('active', b.getAttribute('data-tab') === tabId);
    });
    all('section.tab').forEach(function(s){
      s.classList.toggle('active',
        s.getAttribute('data-machine') === machine &&
        s.getAttribute('data-tab') === tabId);
    });
  }
  function activateMachine(machine, tabId){
    groups.forEach(function(g){
      g.style.display = (!multi || g.getAttribute('data-machine') === machine) ? '' : 'none';
    });
    machineBtns.forEach(function(b){
      b.classList.toggle('active', b.getAttribute('data-machine') === machine);
    });
    var g = groupOf(machine) || groups[0];
    if (!g) return;
    var picked = tabId;
    if (!picked){
      var act = all('button.active', g)[0] || all('button', g)[0];
      picked = act ? act.getAttribute('data-tab') : "";
    }
    showTab(g, picked);
  }
  groups.forEach(function(g){
    all('button', g).forEach(function(b){
      b.addEventListener('click', function(){
        activateMachine(g.getAttribute('data-machine'), b.getAttribute('data-tab'));
      });
    });
  });
  machineBtns.forEach(function(b){
    b.addEventListener('click', function(){
      activateMachine(b.getAttribute('data-machine'));
    });
  });
  all('nav.subtabs').forEach(function(nav){
    // 只在本日期分组内切二级标签：不同日期各有自己的窗口组，互不干扰
    var sec = nav.parentNode;
    while (sec && sec.tagName !== 'SECTION' &&
           !(sec.classList && sec.classList.contains('dategroup'))) sec = sec.parentNode;
    var btns = all('button', nav);
    btns.forEach(function(b){
      b.addEventListener('click', function(){
        btns.forEach(function(x){x.classList.remove('active')});
        b.classList.add('active');
        all('.subpanel', sec || document).forEach(function(p){
          p.classList.toggle('active', p.getAttribute('data-sub') === b.getAttribute('data-sub'));
        });
      });
    });
  });
  all('select.datesel').forEach(function(sel){
    var sec = sel;
    while (sec && sec.tagName !== 'SECTION') sec = sec.parentNode;
    var apply = function(){
      var d = sel.value;
      all('.dategroup', sec || document).forEach(function(g){
        g.classList.toggle('active', g.getAttribute('data-date') === d);
      });
    };
    sel.addEventListener('change', apply);
    apply();
  });
  var fsbtn = document.getElementById('page-fs');
  if (fsbtn){
    var paintFs = function(){
      var on = !!document.fullscreenElement;
      fsbtn.textContent = on ? '⛶ 退出全屏' : '⛶ 全屏';
      document.body.classList.toggle('fs', on);
    };
    fsbtn.addEventListener('click', function(){
      var d = document.documentElement;
      if (!document.fullscreenElement){
        var req = d.requestFullscreen || d.webkitRequestFullscreen;
        if (req) req.call(d);
      } else {
        var ex = document.exitFullscreen || document.webkitExitFullscreen;
        if (ex) ex.call(document);
      }
    });
    document.addEventListener('fullscreenchange', paintFs);
    document.addEventListener('webkitfullscreenchange', paintFs);
  }
  if (groups.length){
    var first = groups[0].getAttribute('data-machine');
    if (typeof DEFAULT_MACHINE !== 'undefined' && groupOf(DEFAULT_MACHINE))
      first = DEFAULT_MACHINE;
    activateMachine(first);
  }
})();
"""


def esc(value: Any) -> str:
    return _html.escape(str(value if value is not None else ""))


def _md(text: str) -> str:
    """够用就行的 Markdown：标题、粗体、行内代码、列表、表格、段落。"""
    lines = str(text or "").splitlines()
    out: List[str] = []
    in_list = False
    in_table = False
    for raw in lines:
        line = esc(raw)
        if re.match(r"^\s*\|.*\|\s*$", raw):
            cells = [esc(c.strip()) for c in raw.strip().strip("|").split("|")]
            if not in_table:
                out.append("<table><tbody>")
                in_table = True
                out.append("<tr>" + "".join("<th>%s</th>" % c for c in cells) + "</tr>")
            elif not all(re.fullmatch(r":?-{2,}:?", c.strip()) for c in raw.strip().strip("|").split("|")):
                out.append("<tr>" + "".join("<td>%s</td>" % c for c in cells) + "</tr>")
            continue
        if in_table:
            out.append("</tbody></table>")
            in_table = False
        if re.match(r"^\s*[-*+]\s+", raw):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append("<li>%s</li>" % esc(re.sub(r"^\s*[-*+]\s+", "", raw)))
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        m = re.match(r"^(#{1,6})\s+(.*)$", raw)
        if m:
            n = min(len(m.group(1)), 3)
            out.append("<h%d>%s</h%d>" % (n, esc(m.group(2)), n))
            continue
        if not raw.strip():
            continue
        line = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", line)
        line = re.sub(r"`(.+?)`", r"<code>\1</code>", line)
        out.append("<p>%s</p>" % line)
    if in_list:
        out.append("</ul>")
    if in_table:
        out.append("</tbody></table>")
    return '<div class="md">%s</div>' % "".join(out)


def _legend_items(content: Any) -> List[Dict[str, str]]:
    try:
        got = json.loads(content) if isinstance(content, str) else content
    except ValueError:
        return []
    if isinstance(got, dict):
        got = got.get("items") or got.get("legend") or []
    if not isinstance(got, list):
        return []
    out = []
    for it in got:
        if isinstance(it, dict):
            out.append({"label": str(it.get("label") or it.get("name") or ""),
                        "color": str(it.get("color") or "#4a90e2"),
                        "value": str(it.get("value") if it.get("value") is not None else "")})
        elif isinstance(it, (list, tuple)) and len(it) >= 2:
            out.append({"label": str(it[0]), "color": str(it[1]), "value": ""})
    return out


def _render_legend(content: Any) -> str:
    items = _legend_items(content)
    if not items:
        return ""
    lis = []
    for it in items:
        val = " %s" % esc(it["value"]) if it["value"] else ""
        lis.append('<li><i style="background:%s"></i>%s%s</li>'
                   % (esc(it["color"]), esc(it["label"]), val))
    return '<ul class="legend">%s</ul>' % "".join(lis)


def _render_template(content: str, data: Dict[str, Any]) -> tuple:
    """返回 (html, missing)：missing=True 表示没数据，需要展示范本样。"""
    if not content:
        return "", True
    data = data or {}
    missing = [False]

    def sub(m):
        key = m.group(1).strip()
        val = data
        for part in key.split("."):
            val = val.get(part) if isinstance(val, dict) else None
        if val is None or val == "":
            missing[0] = True
            return '<span class="empty">%s</span>' % esc(key)
        return esc(val)

    body = re.sub(r"\{\{\s*([a-zA-Z0-9_.]+)\s*\}\}", sub, content)
    body = re.sub(r"\$\{\s*([a-zA-Z0-9_.]+)\s*\}", sub, body)
    if "{{" in content or "${" in content:
        return '<div class="tpl">%s</div>' % body, missing[0]
    # 没有占位符的模板按 HTML/Markdown 原样渲染
    return body, not bool(data)


def _render_xml(content: str, panel: Dict[str, Any]) -> str:
    if not content.strip():
        return ""
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return '<pre class="raw">%s</pre>' % esc(content)
    nodes = [root] if root.tag.lower() == "embed" else (list(root) or [root])
    out: List[str] = []
    for node in nodes:
        tag = node.tag.lower()
        if tag in ("panel", "embed", "window"):
            kind = (node.attrib.get("type") or node.attrib.get("kind") or "iframe").lower()
            src = node.attrib.get("src") or node.attrib.get("url") or ""
            title = node.attrib.get("title") or ""
            h = node.attrib.get("height") or ""
            if kind == "image":
                out.append('<img src="%s" alt="%s">' % (esc(src), esc(title)))
            elif kind == "legend":
                out.append(_render_legend(node.attrib.get("items") or ""))
            elif kind == "html":
                out.append(node.text or "")
            else:
                out.append('<iframe src="%s" title="%s" loading="lazy" style="height:%s">'
                           '</iframe>' % (esc(src), esc(title), esc(h or "420px")))
        elif tag == "legend":
            out.append(_render_legend([{"label": i.attrib.get("label", ""),
                                       "color": i.attrib.get("color", "#4a90e2"),
                                       "value": i.attrib.get("value", "")}
                                      for i in node]))
        elif tag == "img":
            out.append('<img src="%s">' % esc(node.attrib.get("src") or ""))
        elif tag in ("html", "body"):
            out.append("".join(ET.tostring(c, encoding="unicode", method="html")
                               for c in node))
        else:
            out.append('<pre class="raw">%s</pre>'
                       % esc(ET.tostring(node, encoding="unicode")))
    return "".join(out)


def _src_badge(machine: Any, local: str) -> str:
    """网页来自别的机器时标 ``src: 机器名``；本机页面不加这个徽标。"""
    name = str(machine or "").strip()
    if not name:
        return ""
    if local and name == local:
        return ""
    return ('<span class="src" title="网页来源机器">src: %s</span>'
            % esc(name))


def _foreign_panel_src(panel: Dict[str, Any], local: str,
                       tab_machine: str) -> str:
    """远程机器推来的每个窗口都标上 ``src``，子标签里也能看到来源。"""
    name = str(panel.get("machine") or tab_machine or "").strip()
    if not name or (local and name == local):
        return ""
    return name


_TIME_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?"
    r"(Z|[+-]\d{2}:?\d{2})?$")


def _fmt_data_time(value: Any) -> str:
    """把数据时间统一成 ``YYYY-MM-DD HH:MM``（东八区）。

    本机任务给的是 ``2026-12-04 09:30``；别的机器推上来的老客户端没有带时间，
    主站会退回入库时间（ISO，如 ``2026-12-03T18:09:11+0000``）。带时区的
    一律换算到东八区再显示，避免 UTC 的 18:09 被当成北京时间。
    """
    s = str(value or "").strip()
    if not s:
        return ""
    m = _TIME_RE.match(s)
    if not m:
        return s
    date, hh, mm, ss, tz = m.groups()
    if tz:
        try:
            if tz == "Z":
                off = timedelta(0)
            else:
                sign = -1 if tz[0] == "-" else 1
                raw = tz[1:].replace(":", "")
                off = sign * timedelta(hours=int(raw[:2]), minutes=int(raw[2:]))
            dt = datetime.strptime("%s %s:%s:%s" % (date, hh, mm, ss or "00"),
                                   "%Y-%m-%d %H:%M:%S")
            dt = (dt - off) + timedelta(hours=8)
            return dt.strftime("%Y-%m-%d %H:%M")
        except (ValueError, TypeError):
            return "%s %s:%s" % (date, hh, mm)
    return "%s %s:%s" % (date, hh, mm)


def render_panel(panel: Dict[str, Any], *, src: str = "") -> str:
    kind = str(panel.get("kind") or "html")
    title = str(panel.get("title") or panel.get("id") or "")
    source = str(panel.get("source") or "")
    content = str(panel.get("content") or "")
    sample = str(panel.get("sample") or "")
    data = panel.get("data") if isinstance(panel.get("data"), dict) else {}
    width = str(panel.get("width") or "")
    height = str(panel.get("height") or "")

    sample_html = ""
    body = ""

    def need_sample(reason: str = "") -> str:
        tpl = sample or panel.get("template") or ""
        inner = tpl or DEFAULT_SAMPLE
        note = ('<div class="tab-note">%s</div>' % esc(reason)) if reason else ""
        return ('<div class="tpl-sample"><span class="badge">模板样例</span>%s%s</div>'
                % (note, inner))

    if kind == "html":
        body = content or ""
        if not body.strip():
            sample_html = need_sample("还没有窗口内容")
    elif kind == "markdown":
        body = _md(content)
        if not content.strip():
            sample_html = need_sample("还没有窗口内容")
    elif kind in ("iframe", "htmlzip"):
        # htmlzip：source 指向 /files/bundles/<tab>/<entry>，和 iframe 走同一条渲染
        if source:
            style = []
            if height:
                style.append("height:%s" % esc(height if "px" in height or "%" in height
                                                else height + "px"))
            if width:
                style.append("width:%s" % esc(width if "px" in width or "%" in width
                                              else width + "px"))
            body = ('<iframe src="%s" title="%s" loading="lazy" '
                    'style="%s"></iframe>'
                    % (esc(source), esc(title), ";".join(style) or "height:420px"))
        else:
            sample_html = need_sample("iframe 缺少 src")
            body = '<div class="empty">iframe 窗口未提供地址</div>'
    elif kind == "image":
        if source:
            body = '<img src="%s" alt="%s" loading="lazy">' % (esc(source), esc(title))
        else:
            sample_html = need_sample("图片窗口缺少 src")
            body = '<div class="empty">图片窗口未提供地址</div>'
    elif kind == "legend":
        body = _render_legend(content or data)
        if not body:
            sample_html = need_sample("图例还没有数据")
    elif kind == "xml":
        body = _render_xml(content, panel)
        if not body.strip():
            sample_html = need_sample("XML 窗口还是空的")
    elif kind == "template":
        body, missing = _render_template(content, data)
        if missing or not body.strip():
            sample_html = need_sample("模板还没有拿到数据" if content else "模板还没有内容")
            if not body.strip():
                body = sample or DEFAULT_SAMPLE
                sample_html = ""
    else:
        body = '<pre class="raw">%s</pre>' % esc(content)

    src_html = ('<span class="src" title="网页来源机器">src: %s</span>'
                % esc(src)) if src else ""
    meta = panel.get("meta") or {}
    given_time = meta.get("data_time")
    # 推送端没带数据时间的老窗口，退回入库时间并明确标注，不拿它冒充数据时间。
    fallback = not given_time and bool(panel.get("updated_at"))
    dtime = _fmt_data_time(given_time or panel.get("updated_at"))
    dtime_html = ""
    if dtime:
        if fallback:
            dtime_html = ('<span class="dtime" title="%s">入库时间 %s</span>'
                          % (esc("推送端未带数据时间，这里显示落库时间"), esc(dtime)))
        else:
            dtime_html = ('<span class="dtime" title="%s">数据时间 %s</span>'
                          % (esc("这一格内容对应的数据生成时间"
                                 + ("（按上传时间估，推送端未带时间）"
                                    if meta.get("data_time_fallback") else "")),
                             esc(dtime)))
    zoom_html = ""
    if source and kind in ("iframe", "htmlzip", "image"):
        zoom_html = ('<a class="zoom" href="%s" target="_blank" rel="noopener" '
                     'title="在新标签打开，可整页/全屏查看">⤢ 放大</a>'
                     % esc(source))
    return """
<article class="panel kind-%s" id="panel-%s">
  <header><h3>%s</h3><span class="panel-badges">%s%s%s<span class="kind">%s</span></span></header>
  <div class="panel-body">%s%s</div>
</article>""" % (esc(kind), esc(panel.get("id")), esc(title or panel.get("id")),
                 dtime_html, src_html, zoom_html, esc(kind), sample_html, body)


def _is_window(panel: Dict[str, Any]) -> bool:
    """这个窗口是不是独立子页（K2）：网页包 / iframe / 图片 / 嵌入窗口。

    只有这种「一格一页」的窗口多到两个以上，才在 tab 里再分二级子标签；
    内联 content（html/markdown/legend/xml）仍按原来的纵向堆叠显示。
    """
    kind = str(panel.get("kind") or "")
    meta = panel.get("meta") or {}
    if kind in ("htmlzip", "iframe", "image"):
        return True
    return bool(meta.get("embed") or meta.get("bundle") or meta.get("image"))


def _render_panel_group(panels: List[Dict[str, Any]], *, local: str,
                        tab_machine: str) -> List[str]:
    """渲染同一组（同一天）窗口：多个「一格一页」窗口走二级子标签，否则纵向堆叠。"""
    blocks: List[str] = []
    if len(panels) >= 2 and all(_is_window(p) for p in panels):
        subbtns, subs = [], []
        for j, p in enumerate(panels):
            pid = str(p.get("id") or "")
            sactive = " active" if j == 0 else ""
            subbtns.append('<button data-sub="%s" class="%s">%s</button>'
                           % (esc(pid), sactive.strip(),
                              esc(p.get("title") or pid)))
            subs.append('<div class="subpanel%s" data-sub="%s">%s</div>'
                        % (sactive, esc(pid),
                           render_panel(p, src=_foreign_panel_src(
                               p, local, tab_machine))))
        blocks.append('<nav class="subtabs">%s</nav>%s'
                      % ("".join(subbtns), "".join(subs)))
    else:
        for p in panels:
            blocks.append(render_panel(p, src=_foreign_panel_src(
                p, local, tab_machine)))
    return blocks


def _drop_legacy_pending(tabs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """丢掉旧版遗留的 ``<task>__pending`` 占位。

    早期落库时「暂无产出」用 ``<task>__pending``，正式报告用 ``<task>__report``；
    主站没有删窗口的接口，任务有产出后旧的占位会一直挂在页面上。只要同一任务
    已经有正式窗口，就把占位从渲染结果里去掉（不动存储，只影响本次渲染）。
    """
    out: List[Dict[str, Any]] = []
    for tab in tabs:
        panels = list(tab.get("panels") or [])
        real = {str(p.get("id") or "").split("__")[0] for p in panels
                if not str(p.get("id") or "").endswith("__pending")}
        if real:
            panels = [p for p in panels
                      if not (str(p.get("id") or "").endswith("__pending")
                              and str(p.get("id") or "").split("__")[0] in real)]
        row = dict(tab)
        row["panels"] = panels
        out.append(row)
    return out


_STAMP_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?")


def _panel_stamp(panel: Dict[str, Any]) -> str:
    """窗口内容的时间：优先数据时间，其次落库时间，统一成可比较的字符串。"""
    meta = panel.get("meta") or {}
    for raw in (meta.get("data_time"), panel.get("updated_at")):
        s = str(raw or "").strip()
        if not s:
            continue
        m = _STAMP_RE.match(s)
        if not m:
            return s
        return "%s-%s-%s %s:%s:%s" % (m.group(1), m.group(2), m.group(3),
                                       m.group(4), m.group(5),
                                       m.group(6) or "00")
    return ""


def _panel_stem(panel: Dict[str, Any]) -> str:
    """窗口 id 去掉日期和尾部 hash：同一张日报每天推上来能归到一组。

    只去 ``__YYYYMMDD`` 和尾部 hash，**不去任务名里的数字**：``hs300`` / ``hs500``、
    ``v5`` / ``v6`` 是不同任务，去掉数字会被 ``_dedupe_panels`` 误合并成一个。
    """
    pid = str(panel.get("id") or "")
    if pid.startswith("img__"):
        pid = pid.split("__", 2)[-1]
    # 日期后缀：__YYYYMMDD（按日归档）、_YYYYMMDD / _YYYY-MM-DD（图片按日命名）
    pid = re.sub(r"__\d{8}$", "", pid)
    pid = re.sub(r"_(?:\d{8}|\d{4}-\d{2}-\d{2})$", "", pid)
    return re.sub(r"_[0-9a-f]{6,}$", "", pid)


def _panel_base_stem(panel: Dict[str, Any]) -> str:
    """按日窗口的 id 形如 ``<task>__report__20261203``，去掉日期后多出一截
    ``__``；和旧的不带日期的 ``<task>__report`` 归一到同一个基名，用来判断
    「这个窗口已经有按日版本了」。
    """
    return _panel_stem(panel).rstrip("_")


# 按日窗口在 id 末尾带 ``__YYYYMMDD``（如 ``structural_factor__report__20261203``）；
# 兼容 meta.date 里写 ISO 日期、以及老窗口只带 meta.data_time 的情况。
_DATE_ISO_RE = re.compile(r"^(20\d{2})-(\d{2})-(\d{2})")
_DATE_ID_RE = re.compile(r"__(20\d{2})(\d{2})(\d{2})$")

# 页面保留最近多少天的按日报告。用户要求「至少存一周」，展示层按 7 天窗口收口；
# 更早的窗口即使还留在主站存储里也不再渲染（主站没有删窗口的接口）。
DATE_WINDOW_DAYS = 7


def _cst_today():
    """看板的「今天」按东八区算：任务产出的 data_time 都是北京时间，主站
    可能跑在 UTC，用 UTC 算今天会在早上 8 点前把「今天」判成昨天。
    """
    return (datetime.now(timezone.utc) + timedelta(hours=8)).date()


def _norm_date(raw: Any) -> str:
    m = _DATE_ISO_RE.match(str(raw or "").strip())
    if not m:
        return ""
    return "%s-%s-%s" % m.groups()


def _panel_date(panel: Dict[str, Any]) -> str:
    """窗口属于哪一天的报告；只认显式的按日标记。

    ``meta.date`` 优先，其次窗口 id 末尾的 ``__YYYYMMDD``。**不**从 data_time
    猜：老的不带日期窗口一律当成「未按日归档」，同一标签里一旦出现按日版本
    就把它们藏掉，避免新旧两份同时出现。
    """
    meta = panel.get("meta") or {}
    got = _norm_date(meta.get("date"))
    if got:
        return got
    m = _DATE_ID_RE.search(str(panel.get("id") or ""))
    if m:
        return "%s-%s-%s" % m.groups()
    return ""


def _date_obj(raw: str):
    try:
        return datetime.strptime(str(raw or ""), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def _date_label(raw: str, today=None) -> str:
    """下拉框里的日期文案：今天 / 昨天 / MM-DD。"""
    d = _date_obj(raw)
    if d is None:
        return str(raw or "")
    today = today or _cst_today()
    if d == today:
        return "今天 %s" % d.strftime("%m-%d")
    if d == today - timedelta(days=1):
        return "昨天 %s" % d.strftime("%m-%d")
    return d.strftime("%m-%d")


def _drop_old_dated_panels(tabs: List[Dict[str, Any]],
                           days: int = DATE_WINDOW_DAYS
                           ) -> List[Dict[str, Any]]:
    """只保留最近 ``days`` 天（含今天）的按日窗口；未按日的窗口不动。"""
    cutoff = _cst_today() - timedelta(days=max(0, int(days) - 1))
    out: List[Dict[str, Any]] = []
    for tab in tabs:
        keep = []
        for p in tab.get("panels") or []:
            d = _date_obj(_panel_date(p))
            if d is None or d >= cutoff:
                keep.append(p)
        row = dict(tab)
        row["panels"] = keep
        out.append(row)
    return out


def _drop_undated_when_dated(tabs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """同一标签里已有按日版本的老窗口（不带日期）隐藏掉。

    升级前推上来的 ``<task>__report`` / ``<task>__img1`` 没有日期标记，会和
    新的 ``<task>__report__20261203`` 同时挂一页。只要同基名的按日窗口出现，
    老窗口就不再渲染；不按日归档的窗口（雪球登录入口等）基名不同，保留。
    """
    out: List[Dict[str, Any]] = []
    for tab in tabs:
        panels = list(tab.get("panels") or [])
        dated = {_panel_base_stem(p) for p in panels if _panel_date(p)}
        keep = [p for p in panels
                if _panel_date(p) or _panel_base_stem(p) not in dated]
        row = dict(tab)
        row["panels"] = keep
        out.append(row)
    return out


def _dedupe_panels(tabs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """同一个标签里，同标题 + 同来源文件 + 同一天只留最近一版。

    远端机器每天推图，文件名带日期，每推一次就多挂一个窗口；同一天里重复
    推的同名窗口没有意义。用「类型 + 标题 + 去掉日期/hash 的窗口 key + 日期」
    做去重键，保留 ``data_time``（没有就用落库时间）最新的那个。**日期不同
    不合并**：按日归档的日报要能一天一版地留着给页面上的日期下拉框切换。
    """
    out: List[Dict[str, Any]] = []
    for tab in tabs:
        panels = list(tab.get("panels") or [])
        best: Dict[tuple, int] = {}
        for idx, panel in enumerate(panels):
            key = (str(panel.get("kind") or ""),
                   " ".join(str(panel.get("title") or "").split()),
                   _panel_stem(panel),
                   _panel_date(panel))
            cur = best.get(key)
            if cur is None or _panel_stamp(panel) >= _panel_stamp(panels[cur]):
                best[key] = idx
        keep = set(best.values())
        row = dict(tab)
        row["panels"] = [p for i, p in enumerate(panels) if i in keep]
        out.append(row)
    return out


def _split_by_machine(tabs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """同一个标签里混了不同机器推来的窗口时，按机器拆成多个标签。

    标签在存储里是按 id 全局覆盖的：远端旧版机器还在推 ``p_private``，
    主站本机已经升级成 ``p_stock``/``p_macro_bond``，两边窗口会挤在同一个
    ``p_private`` 标签里。若不拆开，后面的「隐藏旧标签」逻辑会连远端窗口
    一起藏掉（用户就会觉得远端推了但页面上没有）。拆开后再按机器过滤，
    远端窗口仍能出现在它自己的机器分组里。
    """
    out: List[Dict[str, Any]] = []
    for tab in tabs:
        tab_machine = str(tab.get("machine") or tab.get("server_id") or "")
        groups: Dict[str, List[Dict[str, Any]]] = {}
        order: List[str] = []
        for panel in tab.get("panels") or []:
            meta = panel.get("meta") or {}
            machine = str(panel.get("machine") or meta.get("machine")
                          or tab_machine)
            if machine not in groups:
                groups[machine] = []
                order.append(machine)
            groups[machine].append(panel)
        if len(groups) <= 1:
            out.append(tab)
            continue
        for machine in order:
            row = dict(tab)
            # ``_split_owner`` 记住标签原本属于哪台机器；拆出来的远端组只是
            # 混进来的窗口，不能当成「这台机器也升级到新板块了」的证据。
            row["meta"] = dict(tab.get("meta") or {},
                               _split_owner=tab_machine)
            if machine:
                row["id"] = "%s@%s" % (tab.get("id") or "", machine)
                row["machine"] = machine
            row["panels"] = groups[machine]
            out.append(row)
    return out


def _drop_stale_panels(tabs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """任务没产出后，它以前推上来的窗口不再显示。

    新版板块标签在 ``meta.tasks`` 里声明本机当前有产出的任务键；窗口
    ``meta.task`` 不在这个列表里的（历史上推过、现在已停用/没产出）只在
    渲染时过滤掉。主站没有删窗口的接口，所以只能这样收口。没声明
    ``meta.tasks`` 的标签（总览/中心/远端旧版本）保持原样。

    ``meta.tasks`` 是**标签所属机器**声明的，只能管自己推上来的窗口：
    同一个标签里混着别台机器（DockerMate / sandbox）推来的窗口时，它们
    的产出清单不在这里，不能拿本机的任务表把它们一起滤掉。必须在按机器
    拆分**之前**调用，否则拆出来的远端组会被误当成「本机没产出」整组隐藏。
    """
    def _task_of(panel: Dict[str, Any]) -> str:
        got = str((panel.get("meta") or {}).get("task") or "")
        if got:
            return got
        pid = str(panel.get("id") or "")
        # 网页包/图片窗口的 id 形如 ``<task>__report`` / ``<task>__img1``，
        # put_bundle 落库时不会带任务名，只能从窗口 id 反推。
        return pid.split("__", 1)[0] if "__" in pid else ""

    out: List[Dict[str, Any]] = []
    for tab in tabs:
        declared = (tab.get("meta") or {}).get("tasks")
        if not isinstance(declared, list):
            out.append(tab)
            continue
        keep = {str(x) for x in declared}
        owner = str(tab.get("machine") or tab.get("server_id") or "")

        def _foreign(p: Dict[str, Any]) -> bool:
            meta = p.get("meta") or {}
            machine = str(p.get("machine") or meta.get("machine") or "")
            return bool(machine and owner and machine != owner)

        panels = [p for p in (tab.get("panels") or [])
                  if _foreign(p) or _task_of(p) in keep]
        if not panels:
            continue            # 整个板块都没产出：连标签一起藏掉
        row = dict(tab)
        row["panels"] = panels
        out.append(row)
    return out


def _is_pending_placeholder(panel: Dict[str, Any]) -> bool:
    """收集端注册的「还没有产出」占位（``meta.artifact=pending``）。"""
    meta = panel.get("meta") or {}
    if str(meta.get("artifact") or "") == "pending":
        return True
    return str(panel.get("id") or "").endswith("__pending")


def _drop_placeholder_panels(tabs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """板块里有真实窗口时，待产出占位不再上页面。

    收集端会给还没出图的任务注册 ``<task>__report`` 模板；升级前的收集端
    还按日注册过 ``<task>__report__YYYYMMDD``。这类占位没有真实内容，却会
    在日期下拉框里造出「今天」一个空页，把昨天的真实报告挡在默认选中项
    之外。只要同一标签里已经有真实产出，待产出占位就全部隐藏；整条标签
    都没产出时仍保留一个占位，告诉用户任务还没产出。模板里渲染真实数据
    的窗口（如中心报错）不算占位，照常显示。
    """
    out: List[Dict[str, Any]] = []
    for tab in tabs:
        panels = list(tab.get("panels") or [])
        real = [p for p in panels if not _is_pending_placeholder(p)]
        row = dict(tab)
        row["panels"] = real if real else panels
        out.append(row)
    return out


def _is_error_panel(panel: Dict[str, Any]) -> bool:
    """自检类窗口：收集端读上游失败时注册的报错（如「中心不可达」）。

    新接入端可以显式写 ``meta.role=error``；老窗口按 id 的 ``__err`` 后缀认。
    """
    meta = panel.get("meta") or {}
    if str(meta.get("role") or "") == "error":
        return True
    return str(panel.get("id") or "").endswith("__err")


def _drop_superseded_errors(tabs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """拿到新数据后，过期的报错窗口不再显示。

    中心自检先失败注册了「中心不可达」，下一次采集成功后注册了「机器清单」；
    主站没有删窗口的接口，两条会一直并存在同一个标签里，用户看到的是
    已经过时的报错。同一标签里只要有一个**更新更晚**的正常窗口，比它旧的
    报错就不再渲染；没有新数据的真实报错（整条标签只有报错）仍然保留，
    不会把故障藏起来。
    """
    out: List[Dict[str, Any]] = []
    for tab in tabs:
        panels = list(tab.get("panels") or [])
        stamps = [_panel_stamp(p) for p in panels
                  if not _is_error_panel(p) and _panel_stamp(p)]
        latest = max(stamps) if stamps else ""
        kept = [p for p in panels
                if not (_is_error_panel(p) and latest and _panel_stamp(p)
                        and _panel_stamp(p) < latest)]
        row = dict(tab)
        row["panels"] = kept
        out.append(row)
    return out


def _is_non_data_panel(panel: Dict[str, Any]) -> bool:
    """操作入口/提示类窗口：它们不是数据，不占版面。

    雪球没有登录态时收集端会注册「扫码登录」入口；任务停用后这个入口既没有
    数据、又一直提示去扫码。新接入端写 ``meta.artifact``，老窗口按 id 的
    ``__login`` 后缀认。
    """
    meta = panel.get("meta") or {}
    if str(meta.get("artifact") or "") in ("login", "notice", "instruction"):
        return True
    return str(panel.get("id") or "").endswith("__login")


def _drop_non_data_panels(tabs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """没有数据的提示窗口不再渲染；整个标签只剩提示的，连标签一起藏掉。"""
    out: List[Dict[str, Any]] = []
    for tab in tabs:
        panels = list(tab.get("panels") or [])
        kept = [p for p in panels if not _is_non_data_panel(p)]
        if panels and not kept:
            continue
        row = dict(tab)
        row["panels"] = kept
        out.append(row)
    return out


def _drop_test_tabs(tabs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """隐藏联调用的探针标签（``zz_`` 前缀），它们不是任务产出。"""
    return [t for t in tabs
            if not str(t.get("id") or "").split("@", 1)[0].startswith("zz_")]


_CANONICAL_SECTION_TABS = {"p_realestate", "p_stock", "p_futures",
                           "p_macro_bond", "p_misc"}


def _drop_retired_tabs(tabs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """旧版「私有任务」标签在改版后隐藏（主站没有删标签的接口）。

    只有同一台机器已经推了新板块标签时才隐藏它的 ``p_private``，避免远端
    还没升级的机器因为本地过滤而整组看不到。
    """
    upgraded = set()
    for tab in tabs:
        if str(tab.get("id") or "").split("@", 1)[0] in _CANONICAL_SECTION_TABS:
            machine = str(tab.get("machine") or tab.get("server_id") or "")
            owner = str((tab.get("meta") or {}).get("_split_owner") or "")
            # 按机器拆出来的远端组（owner 不是它）不能证明该机器升级了，
            # 否则远端仍推 p_private 的机器会被整组藏掉。
            if owner and machine != owner:
                continue
            upgraded.add(machine)
    out: List[Dict[str, Any]] = []
    for tab in tabs:
        base = str(tab.get("id") or "").split("@", 1)[0]
        if base == "p_private":
            machine = str(tab.get("machine") or tab.get("server_id") or "")
            if machine in upgraded:
                continue
        out.append(tab)
    return out


def render_dashboard(state: Dict[str, Any], *, title: str = "") -> str:
    # 顺序有讲究：任务表过滤（_drop_stale_panels）必须在按机器拆分之前做，
    # 它只能用标签所属机器的清单管自己推的窗口；拆分之后每组都挂着一份本机
    # 清单，远处的机器组会被整组误删（DockerMate 推的窗口就全没了）。
    tabs = _drop_test_tabs(_drop_retired_tabs(_drop_placeholder_panels(
        _drop_non_data_panels(_drop_superseded_errors(
            _drop_undated_when_dated(_dedupe_panels(
                _drop_old_dated_panels(_split_by_machine(_drop_stale_panels(
                    _drop_legacy_pending(state.get("tabs") or [])))))))))))
    role = state.get("role") or "main"
    server = state.get("server_id") or ""
    rev = state.get("revision")
    gen = state.get("generated_at") or time.strftime("%Y-%m-%d %H:%M:%S")
    scope = state.get("scope") or "all"
    page_title = title or state.get("title") or "Async Dashboard"
    local = str(state.get("machine") or server or "本机")

    # 按机器分组：本机在前，其它机器按名字排。data-machine 用不透明分组号，
    # 不把机器名写进 DOM（机器名只在分组标签里给人看，仍按「本机 / 远程」区分）。
    groups: List[Dict[str, Any]] = []
    index: Dict[str, int] = {}
    for tab in tabs:
        machine = str(tab.get("machine") or tab.get("server_id") or local)
        if machine not in index:
            index[machine] = len(groups)
            groups.append({"machine": machine, "gid": "", "tabs": []})
        groups[index[machine]]["tabs"].append(tab)
    groups.sort(key=lambda g: (0 if g["machine"] == local else 1,
                               str(g["machine"])))
    for i, g in enumerate(groups):
        g["gid"] = "m%d" % i
    multi = len(groups) > 1
    # 默认打开窗口最多的机器组（真正有数据的那组）；并列时优先远程数据组，
    # 避免主站自己的「接入说明」把数据页挡在前面。
    def _group_panels(g: Dict[str, Any]) -> int:
        return sum(len(t.get("panels") or []) for t in g["tabs"])
    default_gi = 0
    if groups:
        # 先看这组有几个标签，再看窗口数：本机任务通常分在地产/股票/宏观债券
        # 等多个标签里，应该继续作为默认页；另一台机器只推一个「私有任务」
        # 标签、窗口很多时也不能把用户的主页顶掉，它还在顶部机器栏里。
        default_gi = max(
            range(len(groups)),
            key=lambda i: (len(groups[i]["tabs"]),
                           _group_panels(groups[i]),
                           1 if groups[i]["machine"] != local else 0))
    default_gid = groups[default_gi]["gid"] if groups else ""

    machine_bar = ""
    if multi:
        bits = []
        for g in groups:
            label = "本机" if g["machine"] == local else g["machine"]
            bits.append('<button data-machine="%s">%s<span class="count">%d</span></button>'
                        % (esc(g["gid"]), esc(label), len(g["tabs"])))
        machine_bar = '<nav class="machines">%s</nav>' % "".join(bits)

    tabbars, sections = [], []
    for gi, group in enumerate(groups):
        gid = group["gid"]
        items = group["tabs"]
        btns = []
        for i, tab in enumerate(items):
            tid = tab.get("id") or ""
            panels = tab.get("panels") or []
            tab_machine = str(group.get("machine") or local)
            tab_src = _src_badge(tab_machine, local)
            tab_src_html = (" " + tab_src) if tab_src else ""
            label_template = ((tab.get("meta") or {}).get("template") or "")
            # 默认机器组的第一个 tab 高亮；初始只有这组的 section 可见
            btns.append('<button data-tab="%s" class="%s">%s<span class="count">%d</span></button>'
                        % (esc(tid), "active" if (gi == default_gi and i == 0) else "",
                           esc(tab.get("title") or tid), len(panels)))
            active = " active" if (gi == default_gi and i == 0) else ""

            blocks: List[str] = []
            if not panels:
                blocks.append('<div class="tpl-sample"><span class="badge">模板样例</span>%s</div>'
                              % (label_template or DEFAULT_SAMPLE))

            # 按日归档的窗口（id 带 __YYYYMMDD / meta.date）在标签页里分组：
            # 有两天以上时给出日期下拉框，默认打开最新一天；每天有几格可多可少。
            dated: Dict[str, List[Dict[str, Any]]] = {}
            date_order: List[str] = []
            undated: List[Dict[str, Any]] = []
            for p in panels:
                ds = _panel_date(p)
                if ds:
                    if ds not in dated:
                        dated[ds] = []
                        date_order.append(ds)
                    dated[ds].append(p)
                else:
                    undated.append(p)
            date_order.sort(reverse=True)

            # 不按日归档的窗口（雪球登录入口等）不随日期切换，一直显示。
            if undated:
                blocks.extend(_render_panel_group(undated, local=local,
                                                  tab_machine=tab_machine))
            if dated:
                today = _cst_today()
                # 哪怕目前只有一天也把日期条显示出来：用户第一次打开就能看到
                # 「按日归档、保留最近一周」，之后每天都多一个选项。
                opts = "".join(
                    '<option value="%s"%s>%s（%d）</option>'
                    % (esc(ds), " selected" if k == 0 else "",
                       esc(_date_label(ds, today)), len(dated[ds]))
                    for k, ds in enumerate(date_order))
                blocks.append(
                    '<div class="datebar"><label>报告日期 '
                    '<select class="datesel" title="切换查看不同日期收到的报告">%s'
                    '</select></label><span class="datehint">保留最近 %d 天</span></div>'
                    % (opts, DATE_WINDOW_DAYS))
                for k, ds in enumerate(date_order):
                    inner = "".join(_render_panel_group(
                        dated[ds], local=local, tab_machine=tab_machine))
                    blocks.append('<div class="dategroup%s" data-date="%s">%s</div>'
                                  % (" active" if k == 0 else "", esc(ds), inner))

            note = "%d 个窗口" % len(panels)
            if len(date_order) > 1:
                note += " · %d 天" % len(date_order)
            # 页面上直接标出这一板块最新的数据时间，用户一眼就能知道看到的
            # 是不是昨天的数（今天任务还没跑时，默认展示的就是最近一版）。
            dtimes = [_panel_stamp(p) for p in panels
                      if (p.get("meta") or {}).get("data_time")]
            if dtimes:
                note += " · 最新数据时间 %s" % _fmt_data_time(max(dtimes))
            sections.append("""
<section class="tab%s" data-tab="%s" data-machine="%s">
  <h2>%s%s</h2>
  <div class="tab-note">%s</div>
  %s
</section>""" % (active, esc(tid), esc(gid), esc(tab.get("title") or tid),
                 tab_src_html, note, "".join(blocks)))
        tabbars.append('<nav class="tabs tabbar" data-machine="%s">%s</nav>'
                       % (esc(gid), "".join(btns)))

    if not tabs:
        sections.append('<section class="tab active"><h2>还没有标签</h2>'
                        '<div class="tpl-sample"><span class="badge">模板样例</span>%s</div>'
                        '</section>' % DEFAULT_SAMPLE)

    role_txt = "主 Server · 全量" if role == "main" else "分布式 Server · 仅本机"
    return """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>%s</title><style>%s</style></head>
<body>
<header class="top">
  <div class="brand">%s</div><span class="role">%s</span>
  <div class="meta">scope=%s · rev=%s · %s</div>
  <button class="fsbtn" id="page-fs" title="整页全屏（Esc 退出）">⛶ 全屏</button>
</header>
%s
%s
<main>%s</main>
<footer>Async Dashboard %s · 数据只存「要显示什么」，业务数据留在各任务自己的库</footer>
<script>var DEFAULT_MACHINE=%s;%s</script>
</body></html>""" % (esc(page_title), _CSS, esc(page_title), esc(role_txt),
                     esc(scope), esc(rev), esc(gen),
                     machine_bar, "".join(tabbars),
                     "".join(sections), esc(state.get("version") or ""),
                     json.dumps(default_gid), _JS)
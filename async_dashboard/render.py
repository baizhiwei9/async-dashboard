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

#: 因子大类的范本样：没有窗口时先告诉接入方「因子页应该长什么样」。
#: 其它大类暂时沿用通用样例，按需再补。
FACTOR_SAMPLE = """
<div class="sample-card">
  <div class="sample-title">因子模板 · 因子页应该长这样</div>
  <div class="sample-grid">
    <div class="sample-kpi"><b>因子</b><span>动量</span></div>
    <div class="sample-kpi"><b>IC 均值</b><span>0.041</span></div>
    <div class="sample-kpi"><b>多空收益</b><span>+2.8%</span></div>
    <div class="sample-kpi"><b>拥挤度</b><span>62%</span></div>
  </div>
  <div class="sample-chart"><i style="height:42%"></i><i style="height:58%"></i>
    <i style="height:36%"></i><i style="height:74%"></i><i style="height:66%"></i>
    <i style="height:81%"></i><i style="height:55%"></i></div>
  <div class="sample-legend"><span><i style="background:#e05a5a"></i>拥挤</span>
    <span><i style="background:#4a90e2"></i>中性</span>
    <span><i style="background:#37b26c"></i>低估</span></div>
  <div class="sample-note">接入方把因子窗口（IC / 多空收益 / 轮动排名）推给
    /api/v1/messages，这里就会换成真实内容。</div>
</div>
"""

#: 实物研究站：一个大 tab，下面横向切平衡表 / 天气 / 矿端，不纵向堆页。
PHYSICAL_SAMPLE = """
<div class="sample-card">
  <div class="sample-title">范本样 · 实物研究站</div>
  <nav class="subtabs">
    <button data-sub="phys_balance" class="active">平衡表</button>
    <button data-sub="phys_weather">天气</button>
    <button data-sub="phys_mine">矿端</button>
  </nav>
  <div class="subpanel active" data-sub="phys_balance">
    <div class="sample-grid">
      <div class="sample-kpi"><b>玉米</b><span>供需平衡表</span></div>
      <div class="sample-kpi"><b>大豆</b><span>供需平衡表</span></div>
      <div class="sample-kpi"><b>精炼铜</b><span>供需平衡表</span></div>
    </div>
  </div>
  <div class="subpanel" data-sub="phys_weather">
    <div class="sample-grid">
      <div class="sample-kpi"><b>ENSO</b><span>状态跟踪</span></div>
      <div class="sample-kpi"><b>Nino-3.4</b><span>产区线索</span></div>
    </div>
  </div>
  <div class="subpanel" data-sub="phys_mine">
    <div class="sample-grid">
      <div class="sample-kpi"><b>矿端事件</b><span>披露台账</span></div>
      <div class="sample-kpi"><b>事件触发</b><span>影响路径</span></div>
    </div>
  </div>
  <div class="sample-note">接入方用数据同步模式推真实数据后，这里会换成
    平衡表 / 天气 / 矿端三个横向子 tab；没有窗口时保留本范本样。</div>
</div>
"""

TYPE_SAMPLES = {"factor": FACTOR_SAMPLE, "physical": PHYSICAL_SAMPLE}


def type_sample(type_key: str) -> str:
    """某一大类的范本样；没有专属样例时回退到通用样例。"""
    return TYPE_SAMPLES.get(str(type_key or ""), DEFAULT_SAMPLE)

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
nav.types{display:flex;gap:8px;padding:12px 26px 0;overflow-x:auto;
border-bottom:1px solid var(--line)}
nav.types button{background:transparent;border:1px solid transparent;border-bottom:none;
color:var(--dim);padding:9px 14px;border-radius:8px 8px 0 0;cursor:pointer;font-size:13px;
white-space:nowrap}
nav.types button.active{background:var(--panel);border-color:var(--line);color:var(--txt)}
nav.types .count{display:inline-block;margin-left:6px;font-size:11px;color:var(--dim)}
nav.sourcechips{display:flex;gap:6px;flex-wrap:wrap;margin:0 0 14px}
nav.sourcechips button{background:transparent;border:1px solid var(--line);color:var(--dim);
padding:5px 12px;border-radius:999px;cursor:pointer;font-size:12px}
nav.sourcechips button.active{background:var(--panel);color:var(--txt);border-color:var(--accent)}
nav.sourcechips .count{margin-left:6px;font-size:11px;color:var(--dim)}
section.type{display:none}
section.type.active{display:block}
section.type>h2{margin:2px 0 4px;font-size:17px}
div.lane{border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin-bottom:18px;
background:rgba(255,255,255,.015)}
div.lane.hidden{display:none}
div.lane-head{display:flex;align-items:baseline;gap:10px;margin:0 0 12px;flex-wrap:wrap}
div.lane-head h3{margin:0;font-size:14px;font-weight:600}
div.lane-head .lane-note{color:var(--dim);font-size:12px}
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
div.tbl-wrap{overflow-x:auto}
table.tbl{width:100%;border-collapse:collapse;font-size:13px}
table.tbl caption{caption-side:top;text-align:left;color:var(--dim);font-size:12px;
padding:0 0 6px}
table.tbl th,table.tbl td{padding:7px 10px;border-bottom:1px solid var(--line);
text-align:left;white-space:nowrap}
table.tbl th{color:var(--dim);font-weight:600;background:rgba(255,255,255,.02)}
table.tbl td.num{text-align:right;font-variant-numeric:tabular-nums}
table.tbl th.left,table.tbl td.left{text-align:left}
table.tbl th.right,table.tbl td.right{text-align:right}
table.tbl th.center,table.tbl td.center{text-align:center}
table.tbl td.up,div.metric.up .m-value{color:var(--risk)}
table.tbl td.down,div.metric.down .m-value{color:var(--ok)}
table.tbl td.warn,div.metric.warn .m-value{color:var(--warn)}
table.tbl td.muted,div.metric.muted .m-value{color:var(--dim)}
div.metrics{display:grid;grid-template-columns:repeat(var(--cols,4),minmax(140px,1fr));gap:10px}
@media (max-width:900px){div.metrics{grid-template-columns:repeat(2,minmax(120px,1fr))}}
@media (max-width:520px){div.metrics{grid-template-columns:1fr}}
div.metric{border:1px solid var(--line);border-radius:10px;padding:10px 12px;
background:rgba(255,255,255,.015)}
div.metric .m-label{font-size:12px;color:var(--dim);margin-bottom:4px}
div.metric .m-value{font-size:20px;font-weight:650;font-variant-numeric:tabular-nums}
div.metric .m-unit{font-size:12px;color:var(--dim);margin-left:4px;font-weight:400}
div.metric .m-hint{font-size:11px;color:var(--dim);margin-top:4px}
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
  function scopeOf(el, cls){
    var n = el;
    while (n && !(n.classList && n.classList.contains(cls))) n = n.parentNode;
    return n;
  }

  // 一级：按资产类型切换（地产/股票/债券/宏观/流动性/因子…），不再按机器切
  var typeBtns = all('nav.types button');
  var typeSecs = all('section.type');
  function showType(t){
    typeBtns.forEach(function(b){b.classList.toggle('active', b.getAttribute('data-type') === t);});
    typeSecs.forEach(function(s){s.classList.toggle('active', s.getAttribute('data-type') === t);});
  }
  typeBtns.forEach(function(b){
    b.addEventListener('click', function(){showType(b.getAttribute('data-type'));});
  });

  // 二级：类型内的来源筛选（全部 / 本机 / coze / NAS / domate / sandbox…）
  all('nav.sourcechips').forEach(function(nav){
    var sec = scopeOf(nav, 'type');
    if (!sec) return;
    var lanes = all('.lane', sec);
    var btns = all('button', nav);
    btns.forEach(function(b){
      b.addEventListener('click', function(){
        btns.forEach(function(x){x.classList.remove('active');});
        b.classList.add('active');
        var src = b.getAttribute('data-source');
        lanes.forEach(function(l){
          l.classList.toggle('hidden', src !== '*' && l.getAttribute('data-source') !== src);
        });
      });
    });
  });

  all('nav.subtabs').forEach(function(nav){
    // 只在当前日期分组内切二级标签，不同日期/来源互不干扰
    var scope = scopeOf(nav, 'dategroup') || scopeOf(nav, 'lane');
    var btns = all('button', nav);
    btns.forEach(function(b){
      b.addEventListener('click', function(){
        btns.forEach(function(x){x.classList.remove('active')});
        b.classList.add('active');
        all('.subpanel', scope || document).forEach(function(p){
          p.classList.toggle('active', p.getAttribute('data-sub') === b.getAttribute('data-sub'));
        });
      });
    });
  });

  // 三级：每个来源各自的日期下拉，只切换本来源的日期分组
  all('select.datesel').forEach(function(sel){
    var lane = scopeOf(sel, 'lane');
    var apply = function(){
      var d = sel.value;
      all('.dategroup', lane || document).forEach(function(g){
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

  if (typeBtns.length){
    var first = typeBtns[0].getAttribute('data-type');
    if (typeof DEFAULT_TYPE !== 'undefined'){
      var hit = typeBtns.some(function(b){return b.getAttribute('data-type') === DEFAULT_TYPE;});
      if (hit) first = DEFAULT_TYPE;
    }
    showType(first);
  }
})();
"""


def esc(value: Any) -> str:
    return _html.escape(str(value if value is not None else ""))


# 飞书卡（lark_md）惯用的 ``<font color='red'>…</font>`` 配色：看板把它转成
# 带颜色的 span，而不是被 esc 转义成一串字面量 ``<font>``（看板上看到的
# “乱码”就是它）。颜色只允许字母或 #hex，落到 style 值里是安全的；内层文本
# 仍走 esc，不放开任意 HTML。
_FONT_RE = re.compile(
    r"<font\s+color\s*=\s*['\"]?([A-Za-z]+|#[0-9A-Fa-f]{3,8})['\"]?\s*>(.*?)</font>",
    re.I)


def _inline(s: str) -> str:
    """行内样式：粗体、行内代码（输入须已转义）。"""
    s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
    s = re.sub(r"`(.+?)`", r"<code>\1</code>", s)
    return s


def _md(text: str) -> str:
    """够用就行的 Markdown：标题、粗体、行内代码、列表、表格、段落、引用、
    ``<font color=…>`` 配色。"""
    fonts = []

    def _pick(m):
        fonts.append((m.group(1).lower(), m.group(2)))
        return "\x00F%d\x00" % (len(fonts) - 1)

    text = _FONT_RE.sub(_pick, str(text or ""))
    lines = text.splitlines()
    out: List[str] = []
    in_list = False
    in_table = False
    in_quote = False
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
        if re.match(r"^\s*>\s?", raw):
            if not in_quote:
                out.append("<blockquote>")
                in_quote = True
            out.append("<p>%s</p>" % _inline(esc(re.sub(r"^\s*>\s?", "", raw))))
            continue
        if in_quote:
            out.append("</blockquote>")
            in_quote = False
        m = re.match(r"^(#{1,6})\s+(.*)$", raw)
        if m:
            n = min(len(m.group(1)), 3)
            out.append("<h%d>%s</h%d>" % (n, esc(m.group(2)), n))
            continue
        if not raw.strip():
            continue
        out.append("<p>%s</p>" % _inline(line))
    if in_list:
        out.append("</ul>")
    if in_table:
        out.append("</tbody></table>")
    if in_quote:
        out.append("</blockquote>")
    html = "".join(out)
    for i, (color, inner) in enumerate(fonts):
        html = html.replace("\x00F%d\x00" % i,
                            '<span style="color:%s">%s</span>'
                            % (color, _inline(esc(inner))))
    return '<div class="md">%s</div>' % html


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


_TONES = ("up", "down", "warn", "muted")


def _looks_number(text: str) -> bool:
    s = (text or "").replace(",", "").replace("%", "").strip()
    if not s:
        return False
    try:
        float(s)
        return True
    except ValueError:
        return False


def _cell_html(value: Any, align: str = "") -> str:
    """表格单元格：标量直出；dict 形如 {"v", "tone", "title"}。

    只决定对齐与颜色类，不换算数值、不推断涨跌——tone 由数据方给。
    """
    if isinstance(value, dict):
        text = "" if value.get("v") is None else str(value.get("v"))
        tone = str(value.get("tone") or "").lower()
        title = str(value.get("title") or "")
    else:
        text = "" if value is None else str(value)
        tone, title = "", ""
    cls = ["num"] if _looks_number(text) else []
    if align in ("left", "right", "center"):
        cls.append(align)
    if tone in _TONES:
        cls.append(tone)
    attrs = []
    if cls:
        attrs.append('class="%s"' % " ".join(cls))
    if title:
        attrs.append('title="%s"' % esc(title))
    return "<td%s>%s</td>" % ((" " + " ".join(attrs)) if attrs else "", esc(text))


def _render_table(data: Dict[str, Any]) -> str:
    """结构化表格：只排版，不加工数值。

    data = {
        "columns": [{"key","title","align"} ...] 或 ["代码", "涨跌%"],
        "rows":    [{"key": 值, ...} ...] 或 [[值, ...] ...],
        "caption": "可选表题", "note": "可选脚注",
    }
    """
    data = data if isinstance(data, dict) else {}
    cols = data.get("columns") or []
    rows = data.get("rows") or []
    if (not isinstance(cols, (list, tuple)) or not cols
            or not isinstance(rows, (list, tuple)) or not rows):
        return ""
    keys, heads, aligns = [], [], []
    for i, col in enumerate(cols):
        if isinstance(col, dict):
            keys.append(str(col.get("key") if col.get("key") is not None else i))
            heads.append(str(col.get("title") or col.get("key") or ""))
            aligns.append(str(col.get("align") or "").lower())
        else:
            keys.append(str(i))
            heads.append(str(col))
            aligns.append("")
    th = []
    for head, align in zip(heads, aligns):
        cls = ' class="%s"' % align if align in ("left", "right", "center") else ""
        th.append("<th%s>%s</th>" % (cls, esc(head)))
    body = []
    for row in rows:
        if isinstance(row, dict):
            cells = [_cell_html(row.get(k), a) for k, a in zip(keys, aligns)]
        elif isinstance(row, (list, tuple)):
            cells = [_cell_html(v, aligns[i] if i < len(aligns) else "")
                     for i, v in enumerate(row)]
        else:
            cells = [_cell_html(row, aligns[0] if aligns else "")]
        body.append("<tr>%s</tr>" % "".join(cells))
    try:
        hidden_rows = int(data.get("truncated_rows") or 0)
    except (TypeError, ValueError):
        hidden_rows = 0
    if hidden_rows > 0:
        body.append('<tr><td colspan="%d" class="muted">还有 %d 行未显示</td></tr>'
                    % (max(1, len(heads)), hidden_rows))
    # 列截断同样要给可见提示（#89 P3）：只计数不提示的话，用户会以为表就这么窄。
    try:
        hidden_cols = int(data.get("truncated_cols") or 0)
    except (TypeError, ValueError):
        hidden_cols = 0
    caption = str(data.get("caption") or "")
    note = str(data.get("note") or "")
    head = ("<caption>%s</caption>" % esc(caption)) if caption else ""
    tail = ('<div class="tab-note">%s</div>' % esc(note)) if note else ""
    if hidden_cols > 0:
        tail += '<div class="tab-note">还有 %d 列未显示</div>' % hidden_cols
    return ('<div class="tbl-wrap"><table class="tbl">%s<thead><tr>%s</tr></thead>'
            "<tbody>%s</tbody></table></div>%s" % (head, "".join(th), "".join(body), tail))


def _render_metrics(data: Dict[str, Any]) -> str:
    """指标卡网格：一张卡一个 label/value/unit/hint。

    data = {"items": [{"label","value","unit","tone","hint"}], "cols": 4}
    tone ∈ up / down / warn / muted，只映射颜色槽，语义由数据方定。
    """
    data = data if isinstance(data, dict) else {}
    items = data.get("items") or []
    if not isinstance(items, (list, tuple)) or not items:
        return ""
    cards = []
    for it in items:
        if not isinstance(it, dict):
            it = {"value": it}
        tone = str(it.get("tone") or "").lower()
        cls = "metric%s" % (" " + tone if tone in _TONES else "")
        label = str(it.get("label") or "")
        value = "" if it.get("value") is None else str(it.get("value"))
        unit = str(it.get("unit") or "")
        hint = str(it.get("hint") or "")
        cards.append(
            '<div class="%s"><div class="m-label">%s</div>'
            '<div class="m-value">%s%s</div>%s</div>'
            % (cls, esc(label), esc(value),
               ('<span class="m-unit">%s</span>' % esc(unit)) if unit else "",
               ('<div class="m-hint">%s</div>' % esc(hint)) if hint else ""))
    style = ""
    try:
        n = int(data.get("cols"))
        if 1 <= n <= 8:
            # 用自定义属性而不是内联 grid-template-columns：内联样式会压过
            # @media，窄屏就不再降列（#87 P3-2）。
            style = ' style="--cols:%d"' % n
    except (TypeError, ValueError):
        pass
    try:
        hidden_items = int(data.get("truncated_items") or 0)
    except (TypeError, ValueError):
        hidden_items = 0
    note = ('<div class="tab-note">还有 %d 项未显示</div>' % hidden_items
            if hidden_items > 0 else "")
    return '<div class="metrics"%s>%s</div>%s' % (style, "".join(cards), note)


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


#: 一整页自带 <style>/<body> 的 HTML 窗口：直接内联会把它的 body 背景、字号
#: 等全局样式灌进主看板（实测「美债监控周报」的内联 body{background:#f8fafc}
#: 把深色主页面整片刷成白色，窗口自己还是深色，看着像坏掉）。
#: 这种窗口改成 srcdoc iframe 隔离，样式不外泄。
_FULL_HTML_RE = re.compile(r"<(?:!doctype|html|body|head|style)\b", re.I)


def _isolate_html(content: str, title: str, height: str) -> str:
    """把整页 HTML 塞进 srcdoc iframe：只借沙箱渲染，不污染主页面样式。"""
    h = str(height or "").strip()
    if h and not h.endswith(("px", "%", "vh", "em", "rem")):
        h = h + "px"
    return ('<iframe srcdoc="%s" title="%s" loading="lazy" '
            'style="width:100%%;border:0;height:%s"></iframe>'
            % (_html.escape(content, quote=True), _html.escape(title, quote=True),
               _html.escape(h or "520px")))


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
        elif _FULL_HTML_RE.search(body):
            # 整页 HTML（自带 <style>/<body>）：iframe 隔离，别让它的全局
            # 样式（尤其是 body 背景）把主看板刷成另一种主题色。
            body = _isolate_html(body, title, height or "520px")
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
    elif kind == "table":
        body = _render_table(data)
        if not body.strip():
            sample_html = need_sample("表格还没有数据（data.columns / data.rows）")
    elif kind == "metrics":
        body = _render_metrics(data)
        if not body.strip():
            sample_html = need_sample("指标卡还没有数据（data.items）")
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
    # 结构化 table/metrics 默认纵向排；数据同步模式显式标 subtab 的才进
    # 二级横向 tab，避免把所有已有表格页都改成 tab 布局。
    return bool(meta.get("embed") or meta.get("bundle") or meta.get("image")
                or meta.get("subtab"))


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
# 远端机器推图和网页包时常把日期写进文件名/标题（``structural_factor_20261203``、
# ``2026-12-03_cds_panel``、``结构因子 · 2026-12-03``），老客户端又没有 meta.date。
_DATE_DASH_RE = re.compile(r"(20\d{2})-(\d{2})-(\d{2})")
_DATE_COMPACT_RE = re.compile(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)")

# 页面保留最近多少天的按日报告。用户要求「至少存一个月」，展示层按 30 天
# 窗口收口；更早的窗口即使还留在主站存储里也不再渲染（主站没有删窗口的接口）。
DATE_WINDOW_DAYS = 30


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
    """窗口属于哪一天的数据。

    优先级：``meta.date`` → 窗口 id 末尾的 ``__YYYYMMDD`` → 图片文件名/标题/
    窗口 id 里的日期（``20261203`` / ``2026-12-03``）→ ``meta.data_time``。
    老客户端（NAS / DockerMate / sandbox）不给日期，但文件名或数据时间里有；
    从里面取日期，来源日期下拉才有东西可选。**不用** ``updated_at``：入库时间
    不是数据日期，拿它充数会把旧报告标成今天。
    """
    meta = panel.get("meta") or {}
    got = _norm_date(meta.get("date"))
    if got:
        return got
    m = _DATE_ID_RE.search(str(panel.get("id") or ""))
    if m:
        return "%s-%s-%s" % m.groups()
    for raw in (meta.get("image"), panel.get("title"), panel.get("id")):
        s = str(raw or "")
        m = _DATE_DASH_RE.search(s) or _DATE_COMPACT_RE.search(s)
        if m:
            return "%s-%s-%s" % m.groups()
    return _norm_date(meta.get("data_time"))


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


# 用户明确要求「这个错了、别展示了」的任务：窗口一律不渲染。
# 2026-12-17：雪球实盘 · 自选股监控（xq_watch）—— 内容是登录占位页、任务已停用；
# 采集端删了包但老节点每次同步还会把它推回来，所以在渲染层直接隐掉。
HIDDEN_TASK_KEYS = {"xq_watch"}


def _drop_hidden_tasks(tabs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按任务键隐藏窗口（不删数据，改回 HIDDEN_TASK_KEYS 即可恢复）。"""
    out: List[Dict[str, Any]] = []
    for tab in tabs:
        panels = []
        for p in tab.get("panels") or []:
            task = str((p.get("meta") or {}).get("task") or "")
            if not task:
                pid = str(p.get("id") or "")
                task = pid.split("__", 1)[0] if "__" in pid else ""
            if task in HIDDEN_TASK_KEYS:
                continue
            panels.append(p)
        row = dict(tab)
        row["panels"] = panels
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


_CANONICAL_SECTION_TABS = {"p_realestate", "p_industry", "p_stock", "p_bond",
                           "p_macro", "p_liquidity", "p_factor", "p_futures",
                           "p_image", "p_macro_bond", "p_misc",
                           "p_physical"}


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


# ── 按资产类型组织页面（顶层不再按机器分） ──────────────────────────────
# 用户要的是「大类型 → 来源 → 日期」，机器只作为类型内的来源筛选。
TYPE_ORDER = (
    # 2026-12-07：盘中雷达推 TAB_ID="intraday"，线上已上线；仓库补齐，
    # 否则 precious-server 的 vendored 副本同步后会把线上「盘中」冲掉。
    "intraday",
    # 2026-12-17：行业单独成顶层 tab（行业多空分析表等）。采集端 precious_dashboard
    # 已注册 p_industry（section=industry, order=15）；渲染端不认这个类型时窗口会被
    # 丢进「其他」，页面顶部看不见「行业」。
    "realestate", "industry", "stock", "allocation", "bond", "credit", "macro",
    "fiscal",
              "liquidity",
              "factor", "futures",
              # 2027-01-01：用户要求「大宗商品概览」独立成顶层大 tab（与股票/
              # 期货平行），只装商品概览挑选的项目，不再混在期货策略里。
              "commodity",
              # 2027-01-02：实物研究站独立成顶层大 tab；下面用 K2 横向子 tab
              # 切平衡表 / 天气 / 矿端，不做成纵向堆叠的子页面。
              "physical",
              # 2026-12-24：涨跌概率回补调优日报独立成「预测回补」顶层 tab。
              "predict", "image", "overview", "misc")
TYPE_TITLES = {"intraday": "盘中",
               "realestate": "地产", "industry": "行业",
               "stock": "股票", "bond": "债券",
               # 2026-12-07 用户要求：信用（境内 CDS / 中债利差 / 美国信用压力）
               # 单独成顶层 tab，不再并进债券。
               "credit": "信用",
               "macro": "宏观",
               # 2026-12-07 用户要求：财政政策要能作为顶层 tab，不和债券/宏观混。
               "fiscal": "财政政策",
               # 2026-12-07 用户要求：选股类单独成「资产配置」，股票 tab 只管指数。
               "allocation": "资产配置",
               "liquidity": "流动性", "factor": "因子",
               "futures": "期货", "commodity": "大宗商品概览",
               "physical": "实物研究站",
               "predict": "预测回补",
               "image": "我的图片", "overview": "总览",
               "misc": "其他"}
TYPE_RANK = {k: i for i, k in enumerate(TYPE_ORDER)}

_SECTION_ALIASES = {
    "intraday": "intraday", "盘中": "intraday",
    "intraday_radar": "intraday",
    "realestate": "realestate", "house": "realestate", "housing": "realestate",
    "property": "realestate", "地产": "realestate",
    # 2026-12-17：行业层（industry_matrix 等）单独成 tab，不再并入股票
    "industry": "industry", "sector": "industry", "行业": "industry",
    "stock": "stock", "equity": "stock", "股票": "stock",
    "bond": "bond", "rate": "bond", "债券": "bond",
    # 2026-12-07：信用从 bond 别名里拆出，单独成 tab（中国/美国两个子页同归这里）
    "credit": "credit", "credit_cn": "credit", "credit_us": "credit",
    "信用": "credit", "信用与流动性": "credit",
    "macro": "macro", "宏观": "macro",
    # 财政政策单列（财政收支两本账、地方债/化债、专项债、土地出让、MPA 等）
    "fiscal": "fiscal", "fiscal_policy": "fiscal", "财政": "fiscal",
    "财政政策": "fiscal", "local_debt": "fiscal", "debt": "fiscal",
    "地方债": "fiscal", "two_books": "fiscal",
    "allocation": "allocation", "asset_alloc": "allocation",
    "portfolio": "allocation", "资产配置": "allocation",
    "选股": "allocation", "pick": "allocation",
    "liquidity": "liquidity", "flow": "liquidity", "流动性": "liquidity",
    "factor": "factor", "因子": "factor",
    "futures": "futures", "future": "futures",
    # 2027-01-01：commodity 不再并入 futures，独立成「大宗商品概览」顶层 tab。
    "commodity": "commodity", "commodities": "commodity",
    "commodity_overview": "commodity", "大宗商品": "commodity",
    "大宗商品概览": "commodity",
    # 2027-01-02：实物研究站（平衡表 / 天气 / 矿端）独立成顶层 tab。
    "physical": "physical", "physical_research": "physical",
    "physical_station": "physical", "实物研究站": "physical",
    "实物研究": "physical", "实物供给": "physical",
    "期货": "futures",
    # 2026-12-24：概率回补/校准报告单独成「预测回补」tab
    "predict": "predict", "predict_backfill": "predict",
    "预测回补": "predict", "回补调优": "predict",
    "image": "image", "images": "image", "upload": "image", "图片": "image",
    "overview": "overview", "总览": "overview",
    "misc": "misc", "other": "misc", "其他": "misc", "private": "misc",
}

# 任务键 → 类型。用户明确要求：结构因子、因子排名/轮动归到「因子」；
# 债券任务单独成类，不再和宏观挤在一个「宏观债券」标签里。
_TASK_TYPES = {
    "structural_factor": "factor", "factor_rotation": "factor",
    "factor_rank": "factor", "v2_factor": "factor",
    # 选股域（pick）与客户端 _section_key 同口径：都归资产配置
    "twosigma_rotation": "allocation", "sector_rotation": "allocation",
    "tda_spd": "allocation", "xi_d_rrg": "allocation",
    # 2026-12-17：行业层任务归「行业」tab
    "industry_matrix": "industry",
    "predict_backfill_daily": "predict",
    "bond_three_factor": "bond",
    "term_premium": "bond",
    # 信用线整体归「信用」tab（2026-12-07 用户要求拆分）
    "credit_weekly": "credit", "cds_weekly": "credit",
    "cn_credit_weekly": "credit", "us_credit_weekly": "credit",
    "credit_trend": "credit",
    # 银行理财全景监测主体是债券内容（中债新综合 MA20、10Y 国债、二永 5Y 利差、
    # 股债性价比），task.json 自己也声明 section=bond，归债券；宏观别抢。
    "wealth_monitor": "bond", "macro_four_dim": "macro",
    # 2026-12-05 口径：四维拆出来的三份子报告都归「财政政策」
    "macro_inner_weekly": "fiscal", "waixu_weekly": "fiscal",
    "option_risk_us_cn": "macro",
    # 财政政策：两本账、地方债/化债、MPA 月度简报
    "fiscal_two_books_weekly": "fiscal", "fiscal_daily": "fiscal",
    "local_debt_weekly": "fiscal", "mpa_briefing": "fiscal",
    "usd_repo_collateral": "liquidity", "margin_season": "liquidity",
    "crude_weekly": "futures", "smc_watch": "futures",
    # 2027-01-02：实物研究站的子任务（平衡表 / 天气 / 矿端）归「实物研究站」。
    "physical_research": "physical", "physical_station": "physical",
    # 选股类（个股名单/买点/持仓）归「资产配置」；指数与大盘留在股票
    "concept_scan": "allocation", "five_system_concept": "allocation",
    "general_growth": "allocation", "longxia": "allocation",
    "mad_weekly": "allocation", "stock_pool": "allocation",
    "wyckoff": "allocation", "analytical_mechanics": "allocation",
    "xq_watch": "allocation", "anchor_daily": "allocation",
    "unified_screener": "allocation", "limit_up_morning": "allocation",
    "limit_up_noon": "allocation", "weekly_stock_monitor": "allocation",
}

# 标题兜底规则。顺序有讲究：利率类关键词先于「因子」，否则「利率三因子」
# 会被归到因子；「融资」先于泛泛的「风险」，市场融资扫描属于流动性；
# 财政先于「宏观」与「房地产」，否则「财政两本账」会被宏观/地产抢走。
_TITLE_TYPE_RULES = (
    (("财政", "两本账", "政府性基金", "土地出让", "专项债", "化债", "mpa",
      "内需", "外需", "出口", "进口"), "fiscal"),
    # 信用先于债券：标题含「信用 / CDS」的窗口归信用 tab，不再落债券
    (("信用", "cds"), "credit"),
    (("期限溢价", "利率", "债券", "国债", "企业债", "中债"), "bond"),
    (("流动性", "资金面", "两融", "融资", "回购", "shibor", "同业"),
     "liquidity"),
    (("楼市", "地产", "二手房", "房价", "房地产", "挂牌"), "realestate"),
    # 2027-01-02：实物研究站先于「大宗商品」/「商品」规则。
    (("实物研究", "实物供给", "矿端事件"), "physical"),
    # 2027-01-01：「大宗商品」先于泛「商品」规则，避免概览/比价日报落回期货。
    (("大宗商品",), "commodity"),
    (("期货", "原油", "商品", "基差"), "futures"),
    (("预测回补", "回补调优", "回补"), "predict"),
    (("因子", "factor"), "factor"),
    (("选股", "买点", "备选池", "弃选池", "自选股", "实盘", "吸筹",
      "资产配置"), "allocation"),
    (("分析力学", "选股", "股票池", "雪球", "缠论", "威科夫", "概念轮动",
      "行业轮动", "宽基", "大盘", "个股", "股票"), "stock"),
    (("理财", "宏观", "经济", "通胀", "cpi", "ppi", "pmi", "社融", "汇率"),
     "macro"),
)


def _norm_section(raw: Any) -> str:
    key = str(raw or "").strip().lower().replace("-", "_")
    # 旧标签把债券和宏观合在 ``macro_bond``，整个标签不能归一类，
    # 留空让任务名/标题逐窗口判断。
    if not key or key == "macro_bond":
        return ""
    return _SECTION_ALIASES.get(key, "")


def _tab_type(tab: Dict[str, Any]) -> str:
    """标签本身声明的大类；老 ``p_macro_bond`` 返回空（逐窗口判断）。"""
    meta = tab.get("meta") or {}
    for key in ("section", "canonical", "type"):
        got = _norm_section(meta.get(key))
        if got:
            return got
    base = str(tab.get("id") or "").split("@", 1)[0]
    got = _norm_section(base)          # 裸 id 也认（radar 用 TAB_ID="intraday"）
    if got:
        return got
    for prefix in ("p_", "sec_"):
        if base.startswith(prefix):
            got = _norm_section(base[len(prefix):])
            if got:
                return got
    if base.startswith(("p_private", "p_misc", "sec_misc", "center")):
        return "misc"
    return ""


def _title_type(title: str) -> str:
    low = str(title or "").lower()
    for words, tkey in _TITLE_TYPE_RULES:
        if any(w in low for w in words):
            return tkey
    return ""


def _panel_type(panel: Dict[str, Any], tab: Dict[str, Any]) -> str:
    """一个窗口归哪个资产类型：meta.section → 任务键 → 标题 → 标签。"""
    meta = panel.get("meta") or {}
    got = _norm_section(meta.get("section"))
    if got:
        return got
    task = str(meta.get("task") or "").strip()
    if task in _TASK_TYPES:
        return _TASK_TYPES[task]
    tab_type = _tab_type(tab)
    # 2027-01-01：大宗商品概览是「按项目挑选」的独立大 tab，标签本身声明了
    # section=commodity 时整页窗口跟着标签走——即使标题含「期货/商品」（如
    # 期货基本面×缠论共振日报被挑进来），也不要被标题规则抢回期货。
    if tab_type == "commodity":
        return "commodity"
    if tab_type == "physical":
        return "physical"
    from_title = _title_type(str(panel.get("title") or ""))
    if from_title:
        return from_title
    if tab_type:
        return tab_type
    base = str(tab.get("id") or "").split("@", 1)[0]
    if base.startswith(("p_macro_bond", "sec_macro_bond")):
        return "macro"
    return "misc"


def _entry_machine(panel: Dict[str, Any], tab: Dict[str, Any],
                   local: str) -> str:
    meta = panel.get("meta") or {}
    return str(panel.get("machine") or meta.get("machine")
               or tab.get("machine") or tab.get("server_id") or local)


def _dedupe_entries(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """跨标签去重：同一来源、同一窗口、同一天只留最新一版。

    结构因子这类内容会同时挂在 ``p_stock`` 和历史 ``p_private`` 里；按机器
    拆标签、按类型归档以后，它们会落进同一个「因子 → 来源」车道，需要合并。
    去重键带上去掉日期/hash 的窗口基名：同一天重复推的同一窗口合并，不同
    文件名/不同任务的窗口（nav 与 stats、hs300 与 hs500）不会被误合并。
    """
    best: Dict[tuple, int] = {}
    for idx, entry in enumerate(entries):
        if entry.get("sample"):
            best[("sample", entry.get("tab_id"), idx)] = idx
            continue
        panel = entry["panel"]
        kind = str(panel.get("kind") or "")
        key = (entry["source"], kind,
               " ".join(str(panel.get("title") or "").split()),
               entry["date"], _panel_base_stem(panel))
        cur = best.get(key)
        if cur is None or _panel_stamp(panel) >= _panel_stamp(
                entries[cur]["panel"]):
            best[key] = idx
    keep = set(best.values())
    return [e for i, e in enumerate(entries) if i in keep]


def _drop_undated_entries(entries: List[Dict[str, Any]]
                          ) -> List[Dict[str, Any]]:
    """跨标签：同来源、同基名已有按日版本时，不带日期的老窗口隐藏。"""
    dated = {(e["source"], _panel_base_stem(e["panel"]))
             for e in entries if not e.get("sample") and e["date"]}
    out: List[Dict[str, Any]] = []
    for entry in entries:
        if entry.get("sample"):
            out.append(entry)
            continue
        if (not entry["date"]
                and (entry["source"], _panel_base_stem(entry["panel"]))
                in dated):
            continue
        out.append(entry)
    return out


def _render_lane(source: str, entries: List[Dict[str, Any]], *,
                 local: str) -> str:
    """一个类型里的一个来源：自己的日期下拉 + 未按日窗口 + 模板样例。"""
    samples = [e for e in entries if e.get("sample")]
    dated: Dict[str, List[Dict[str, Any]]] = {}
    date_order: List[str] = []
    undated: List[Dict[str, Any]] = []
    for entry in entries:
        if entry.get("sample"):
            continue
        if entry["date"]:
            if entry["date"] not in dated:
                dated[entry["date"]] = []
                date_order.append(entry["date"])
            dated[entry["date"]].append(entry["panel"])
        else:
            undated.append(entry["panel"])
    date_order.sort(reverse=True)

    blocks: List[str] = []
    if undated:
        blocks.extend(_render_panel_group(undated, local=local,
                                          tab_machine=source))
    if dated:
        today = _cst_today()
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
                dated[ds], local=local, tab_machine=source))
            blocks.append('<div class="dategroup%s" data-date="%s">%s</div>'
                          % (" active" if k == 0 else "", esc(ds), inner))
    for entry in samples:
        tab = entry["tab"]
        tpl = ((tab.get("meta") or {}).get("template") or "")
        blocks.append('<div class="tpl-sample"><span class="badge">模板样例</span>%s</div>'
                      % (tpl or type_sample(entry.get("type") or _tab_type(tab))))

    panels = [e["panel"] for e in entries if not e.get("sample")]
    note = "%d 个窗口" % len(panels)
    if len(date_order) > 1:
        note += " · %d 天" % len(date_order)
    if panels and not date_order:
        note += " · 未按日归档"
    dtimes = [(p.get("meta") or {}).get("data_time") for p in panels
              if (p.get("meta") or {}).get("data_time")]
    if dtimes:
        note += " · 最新数据时间 %s" % _fmt_data_time(max(dtimes))
    label = "本机" if source == local else (source or "未知来源")
    tab_ids = sorted({str(e["tab"].get("id") or "") for e in entries})
    return ('<div class="lane" data-source="%s" data-tab="%s">'
            '<div class="lane-head"><h3>来源 %s</h3>'
            '<span class="lane-note">%s</span></div>%s</div>'
            % (esc(source), esc(" ".join(tab_ids)), esc(label),
               esc(note), "".join(blocks)))


def render_dashboard(state: Dict[str, Any], *, title: str = "") -> str:
    # 顺序有讲究：任务表过滤（_drop_stale_panels）必须在按机器拆分之前做，
    # 它只能用标签所属机器的清单管自己推的窗口；拆分之后每组都挂着一份本机
    # 清单，远处的机器组会被整组误删（DockerMate 推的窗口就全没了）。
    tabs = _drop_test_tabs(_drop_retired_tabs(_drop_placeholder_panels(
        _drop_non_data_panels(_drop_superseded_errors(
            _drop_undated_when_dated(_dedupe_panels(
                _drop_old_dated_panels(_split_by_machine(_drop_hidden_tasks(
                    _drop_stale_panels(
                        _drop_legacy_pending(state.get("tabs") or []))))))))))))
    role = state.get("role") or "main"
    server = state.get("server_id") or ""
    rev = state.get("revision")
    gen = state.get("generated_at") or time.strftime("%Y-%m-%d %H:%M:%S")
    scope = state.get("scope") or "all"
    page_title = title or state.get("title") or "Async Dashboard"
    local = str(state.get("machine") or server or "本机")

    # 把窗口铺平成 entry，再按资产类型/来源归组。类型优先于机器：同一台机器
    # 的股票和债券窗口会被拆到不同大类里；同一大类里再按来源分车道。
    entries: List[Dict[str, Any]] = []
    for tab in tabs:
        tab_machine = str(tab.get("machine") or tab.get("server_id") or local)
        panels = list(tab.get("panels") or [])
        if not panels:
            entries.append({"type": _tab_type(tab) or "misc",
                            "source": tab_machine, "panel": None,
                            "tab": tab, "date": "", "sample": True,
                            "tab_id": str(tab.get("id") or "")})
            continue
        for panel in panels:
            entries.append({"type": _panel_type(panel, tab),
                            "source": _entry_machine(panel, tab, local),
                            "panel": panel, "tab": tab,
                            "date": _panel_date(panel)})
    entries = _drop_undated_entries(_dedupe_entries(entries))

    # 未知类型一律落到「其他」，保证每个窗口都有去处。
    for entry in entries:
        if entry["type"] not in TYPE_TITLES:
            entry["type"] = "misc"

    by_type: Dict[str, List[Dict[str, Any]]] = {}
    for entry in entries:
        by_type.setdefault(entry["type"], []).append(entry)
    present = sorted(by_type, key=lambda t: TYPE_RANK.get(t, 999))

    # 默认打开窗口最多的大类；并列时按 TYPE_ORDER 靠前的优先。
    default_type = present[0] if present else ""
    if present:
        default_type = max(present, key=lambda t: (
            sum(1 for e in by_type[t] if not e.get("sample")),
            -TYPE_RANK.get(t, 999)))

    type_btns: List[str] = []
    sections: List[str] = []
    for tkey in present:
        items = by_type[tkey]
        real = sum(1 for e in items if not e.get("sample"))
        type_btns.append(
            '<button data-type="%s">%s<span class="count">%d</span></button>'
            % (esc(tkey), esc(TYPE_TITLES[tkey]), real or len(items)))

        lanes: Dict[str, List[Dict[str, Any]]] = {}
        for entry in items:
            lanes.setdefault(entry["source"], []).append(entry)
        # 本机来源排最前，其余按机器名排：用户先看到自己这台，再对比远端。
        sources = sorted(lanes, key=lambda s: (0 if s == local else 1,
                                               str(s).casefold()))
        chips = ['<button data-source="*" class="active">全部'
                 '<span class="count">%d</span></button>' % (real or len(items))]
        for src in sources:
            lane_real = sum(1 for e in lanes[src] if not e.get("sample"))
            label = "本机" if src == local else (src or "未知来源")
            chips.append(
                '<button data-source="%s">%s<span class="count">%d</span></button>'
                % (esc(src), esc(label), lane_real or len(lanes[src])))
        lane_html = "".join(_render_lane(src, lanes[src], local=local)
                            for src in sources)
        note = "%d 个窗口 · %d 个来源" % (real or len(items), len(sources))
        sections.append("""
<section class="type%s" data-type="%s">
  <h2>%s</h2>
  <div class="tab-note">%s</div>
  <nav class="sourcechips">%s</nav>
  %s
</section>""" % (" active" if tkey == default_type else "", esc(tkey),
                 esc(TYPE_TITLES[tkey]), esc(note), "".join(chips),
                 lane_html))

    if not sections:
        sections.append('<section class="type active" data-type="misc">'
                        '<h2>还没有数据</h2>'
                        '<div class="tpl-sample"><span class="badge">模板样例</span>%s</div>'
                        '</section>' % DEFAULT_SAMPLE)
    type_bar = ('<nav class="types">%s</nav>' % "".join(type_btns)
                if type_btns else "")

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
<main>%s</main>
<footer>Async Dashboard %s · 数据只存「要显示什么」，业务数据留在各任务自己的库</footer>
<script>var DEFAULT_TYPE=%s;%s</script>
</body></html>""" % (esc(page_title), _CSS, esc(page_title), esc(role_txt),
                     esc(scope), esc(rev), esc(gen),
                     type_bar,
                     "".join(sections), esc(state.get("version") or ""),
                     json.dumps(default_type), _JS)

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""数据模型：标签、面板、事实、服务器。

设计原则
────────
- 只做**声明**，不做渲染、不碰数据库；序列化/校验集中在这里，API 与 Store 共用同一口径。
- 面板类型（kind）是开放集合，但内置类型有固定语义；未知类型按 ``html`` 处理并在 meta 里留原值。
- 所有字符串都有长度上限，避免一个坏 payload 把库撑爆、把响应撑爆。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional

PANEL_KINDS = (
    "html",      # 内联 HTML 片段
    "markdown",  # 内联 Markdown
    "iframe",    # 嵌入页面（source 为 URL 或 /panel/<id> 路径）
    "xml",       # XML 描述片段（<embed type="iframe" src="..."/>）
    "image",     # 图片（source 为 URL 或本地路径）
    "legend",    # 图例（content 为 JSON 列表）
    "template",  # 模板样例（content 为模板，sample 为样例）
    "htmlzip",   # HTML 压缩包：source 指向 /files/bundles/<tab>/<entry>
    "table",     # 结构化表格：data.columns + data.rows，只排版不加工
    "metrics",   # 指标卡网格：data.items[{label,value,unit,tone,hint}]
)

#: table/metrics 的 data 是第一批「体积由 data 决定」的窗口。落库前就截断，
#: 否则一张 18 万行的表会同时撑爆库、/api/v1/state 和每次渲染（#87 P2-2）。
DATA_MAX_TABLE_ROWS = 2000
DATA_MAX_TABLE_COLS = 64
DATA_MAX_METRIC_ITEMS = 200

VISIBILITIES = ("public", "private")
ROLES = ("main", "distributed")

_SLUG_RE = re.compile(r"[^a-zA-Z0-9_.\-]")
_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.\-]{0,63}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def slug(value: Any, *, fallback: str = "item", maxlen: int = 64) -> str:
    """把任意字符串规范化成稳定 id；纯中文会被压成空，回落到 fallback。

    回落**不能**用内置 ``hash()``：它按进程随机化（PYTHONHASHSEED），同一台
    机器重启后同一个中文标题会换 id，接着就是重复标签、重复窗口（issue #41
    / #29）。这里用 sha1 取固定 8 位，跨进程、跨机器都稳定。
    """
    raw = str(value or "")
    s = _SLUG_RE.sub("_", raw.strip()).strip("_.-")
    if not s or not re.search(r"[a-zA-Z0-9]", s):
        digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
        s = "%s_%s" % (fallback, digest)
    return s[:maxlen]


def as_id(value: Any, *, fallback: str = "item") -> str:
    s = str(value or "").strip()
    if _ID_RE.match(s):
        return s
    return slug(s, fallback=fallback)


def as_json(value: Any, default: Any = None) -> str:
    if value is None:
        value = default
    if value is None:
        value = {}
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)[:20000]
    except (TypeError, ValueError):
        return "{}"


def load_json(text: Any, default: Any = None) -> Any:
    if isinstance(text, (dict, list)):
        return text
    try:
        got = json.loads(text or "")
        return got
    except (TypeError, ValueError):
        return default if default is not None else {}


def norm_date(value: Any) -> str:
    s = str(value or "")[:10]
    return s if _DATE_RE.match(s) else ""


@dataclass
class Label:
    id: str
    title: str = ""
    order: int = 100
    server_id: str = ""          # "" = 全局标签，所有服务器都展示
    machine: str = ""            # 绑定机器名：只做管理，不渲染
    visibility: str = "public"
    meta: Dict[str, Any] = field(default_factory=dict)
    updated_at: str = field(default_factory=now_iso)

    def clean(self) -> "Label":
        self.id = as_id(self.id, fallback="label")
        self.title = (self.title or self.id)[:120]
        try:
            self.order = int(self.order)
        except (TypeError, ValueError):
            self.order = 100
        self.server_id = as_id(self.server_id, fallback="main") if self.server_id else ""
        self.machine = str(self.machine or "")[:64]
        if self.visibility not in VISIBILITIES:
            self.visibility = "public"
        if not isinstance(self.meta, dict):
            self.meta = {"raw": str(self.meta)[:500]}
        self.updated_at = self.updated_at or now_iso()
        return self

    def to_row(self) -> Dict[str, Any]:
        # 存进后端的仍是普通 dict：meta 保持结构化，读出来不用再解析一次字符串
        return asdict(self)

    @classmethod
    def from_row(cls, row: Any) -> "Label":
        d = dict(row)
        d["meta"] = load_json(d.get("meta"), {})
        return cls(**{k: d[k] for k in d if k in cls.__dataclass_fields__}).clean()


def _cap_panel_data(kind: str, data: Dict[str, Any]) -> Dict[str, Any]:
    """给体积随 data 增长的窗口设上限，超出部分留计数供渲染器提示。"""
    data = dict(data)
    if kind == "table":
        cols = data.get("columns")
        if isinstance(cols, (list, tuple)) and len(cols) > DATA_MAX_TABLE_COLS:
            data["columns"] = list(cols[:DATA_MAX_TABLE_COLS])
            data["truncated_cols"] = len(cols) - DATA_MAX_TABLE_COLS
        rows = data.get("rows")
        if isinstance(rows, (list, tuple)) and len(rows) > DATA_MAX_TABLE_ROWS:
            data["rows"] = list(rows[:DATA_MAX_TABLE_ROWS])
            data["truncated_rows"] = len(rows) - DATA_MAX_TABLE_ROWS
    elif kind == "metrics":
        items = data.get("items")
        if isinstance(items, (list, tuple)) and len(items) > DATA_MAX_METRIC_ITEMS:
            data["items"] = list(items[:DATA_MAX_METRIC_ITEMS])
            data["truncated_items"] = len(items) - DATA_MAX_METRIC_ITEMS
    return data


@dataclass
class Panel:
    id: str
    label_id: str
    title: str = ""
    kind: str = "html"
    order: int = 100
    source: str = ""             # iframe/image 的地址或本地路径
    content: str = ""            # html / markdown / xml / legend / template 正文
    sample: str = ""             # 模板样例；内容缺失时展示在面板顶部
    data: Dict[str, Any] = field(default_factory=dict)
    width: str = ""
    height: str = ""
    server_id: str = ""
    machine: str = ""            # 绑定机器名：只做管理，不渲染
    meta: Dict[str, Any] = field(default_factory=dict)
    updated_at: str = field(default_factory=now_iso)

    def clean(self) -> "Panel":
        self.id = as_id(self.id, fallback="panel")
        self.label_id = as_id(self.label_id, fallback="label")
        self.title = (self.title or "")[:160]
        self.kind = str(self.kind or "html").lower()[:32]
        if self.kind not in PANEL_KINDS:
            self.meta = dict(self.meta or {})
            self.meta.setdefault("original_kind", self.kind)
            self.kind = "html"
        try:
            self.order = int(self.order)
        except (TypeError, ValueError):
            self.order = 100
        self.source = str(self.source or "")[:2000]
        self.content = str(self.content or "")[:400000]
        self.sample = str(self.sample or "")[:400000]
        if not isinstance(self.data, dict):
            self.data = {"raw": str(self.data)[:2000]}
        else:
            self.data = _cap_panel_data(self.kind, self.data)
        self.width = str(self.width or "")[:32]
        self.height = str(self.height or "")[:32]
        self.server_id = as_id(self.server_id, fallback="main") if self.server_id else ""
        self.machine = str(self.machine or "")[:64]
        if not isinstance(self.meta, dict):
            self.meta = {"raw": str(self.meta)[:500]}
        self.updated_at = self.updated_at or now_iso()
        return self

    def to_row(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_row(cls, row: Any) -> "Panel":
        d = dict(row)
        d["data"] = load_json(d.get("data"), {})
        d["meta"] = load_json(d.get("meta"), {})
        return cls(**{k: d[k] for k in d if k in cls.__dataclass_fields__}).clean()


@dataclass
class Fact:
    """与 stock-dashboard PR237 / DataHub tech 仓同口径的事实行。"""
    date: str
    domain: str
    metric: str
    entity: str = "_"
    value_num: Optional[float] = None
    value_text: str = ""
    quality: str = "ok"
    source: str = ""
    server_id: str = ""
    machine: str = ""            # 绑定机器名
    updated_at: str = field(default_factory=now_iso)

    def clean(self) -> Optional["Fact"]:
        self.date = norm_date(self.date)
        self.domain = slug(self.domain, fallback="task", maxlen=32).lower()
        self.metric = slug(self.metric, fallback="metric", maxlen=64)
        self.entity = (str(self.entity or "_").strip() or "_")[:64]
        if self.value_num is not None:
            try:
                self.value_num = float(self.value_num)
            except (TypeError, ValueError):
                self.value_num = None
        self.value_text = str(self.value_text or "")[:512]
        if self.value_num is None and not self.value_text:
            return None
        if self.quality not in ("ok", "missing", "stale", "estimated"):
            self.quality = "ok"
        self.source = str(self.source or "")[:200]
        self.server_id = as_id(self.server_id, fallback="main") if self.server_id else ""
        self.machine = str(self.machine or "")[:64]
        self.updated_at = self.updated_at or now_iso()
        return self if self.date else None

    def to_row(self) -> Dict[str, Any]:
        return asdict(self)


def facts_from_pr237_payload(payload: Dict[str, Any],
                             default_server: str = "") -> List[Fact]:
    """兼容 PR237 ingest_forward 的 ``{domain, source, rows:[...]}`` 写法。"""
    domain = payload.get("domain") or payload.get("task") or "task"
    source = payload.get("source") or ""
    server = payload.get("server") or payload.get("server_id") or default_server
    out: List[Fact] = []
    for r in payload.get("rows") or []:
        if not isinstance(r, dict):
            continue
        f = Fact(
            date=r.get("date") or r.get("obs_date") or "",
            domain=domain,
            metric=r.get("metric") or r.get("metric_key") or "",
            entity=r.get("entity") or r.get("security_id") or "_",
            value_num=r.get("value_num"),
            value_text=r.get("value_text") or "",
            quality=r.get("quality") or "ok",
            source=r.get("source") or source,
            server_id=r.get("server_id") or server,
            machine=r.get("machine") or payload.get("machine") or "",
        ).clean()
        if f is not None:
            out.append(f)
    return out


def facts_from_rows(rows: List[Dict[str, Any]], domain: str, source: str = "",
                    server: str = "") -> List[Fact]:
    """兼容 DataHub 原生 rows（metric_key/security_id/obs_date）。"""
    return facts_from_pr237_payload(
        {"domain": domain, "source": source, "server": server, "rows": rows or []},
        default_server=server)


MESSAGE_MODES = ("replace", "append", "upsert")


@dataclass
class Message:
    """一次推送 = 一个 tab 页 + 若干子窗口。

    这是框架的**唯一写入单位**：任务不需要知道 dashboard 内部怎么存、怎么渲染，
    只把「要显示什么」推过来即可。

    - ``mode="replace"``：整页替换（tab 下的窗口列表以本条为准）
    - ``mode="append"``：往 tab 底下继续堆窗口（同 id 覆盖，位置保留）
    - ``mode="upsert"``：按窗口 id 合并，未提及的保留（默认）
    """
    tab_id: str
    tab_title: str = ""
    panels: List[Panel] = field(default_factory=list)
    mode: str = "upsert"
    order: int = 100
    server_id: str = ""
    machine: str = ""
    visibility: str = "public"
    template: str = ""           # tab 的范本样：没有数据时展示在顶部
    meta: Dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=now_iso)

    def clean(self) -> "Message":
        self.tab_id = as_id(self.tab_id, fallback="tab")
        self.tab_title = (self.tab_title or self.tab_id)[:120]
        if self.mode not in MESSAGE_MODES:
            self.mode = "upsert"
        try:
            self.order = int(self.order)
        except (TypeError, ValueError):
            self.order = 100
        self.server_id = as_id(self.server_id, fallback="main") if self.server_id else ""
        self.machine = str(self.machine or "")[:64]
        if self.visibility not in VISIBILITIES:
            self.visibility = "public"
        self.template = str(self.template or "")[:400000]
        if not isinstance(self.meta, dict):
            self.meta = {"raw": str(self.meta)[:500]}
        cleaned: List[Panel] = []
        for p in self.panels or []:
            if isinstance(p, Panel):
                cp = Panel(**{**p.__dict__})
            elif isinstance(p, dict):
                cp = Panel(**{k: p[k] for k in p if k in Panel.__dataclass_fields__})
            else:
                continue
            cp.label_id = self.tab_id
            cp = cp.clean()
            if cp.server_id == "":
                cp.server_id = self.server_id
            if cp.machine == "":
                cp.machine = self.machine
            cleaned.append(cp)
        self.panels = cleaned
        return self

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "Message":
        payload = dict(payload or {})
        tab = payload.get("tab") or {}
        if isinstance(tab, str):
            tab = {"id": tab}
        tab_id = payload.get("tab_id") or tab.get("id") or ""
        panels = payload.get("panels") or payload.get("windows") or []
        return cls(
            tab_id=tab_id,
            tab_title=payload.get("tab_title") or tab.get("title") or "",
            panels=[p if isinstance(p, Panel) else Panel(
                **{k: p[k] for k in p if k in Panel.__dataclass_fields__})
                for p in panels if isinstance(p, (dict, Panel))],
            mode=payload.get("mode") or "upsert",
            order=payload.get("order", tab.get("order", 100)),
            server_id=payload.get("server_id") or payload.get("server") or "",
            machine=payload.get("machine") or "",
            visibility=payload.get("visibility") or tab.get("visibility") or "public",
            template=payload.get("template") or tab.get("template") or "",
            meta=payload.get("meta") or {},
        ).clean()
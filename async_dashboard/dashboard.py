#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AsyncDashboard 基类：消息 → 标签 → 窗口。

子类只需要做两件事：

1. 选一个存储后端（默认内存，什么都不用做；要持久化就注入 ``FileBackend``/``SqliteBackend``）；
2. 覆盖 ``collect()``，把「本机有哪些标签、每个标签下有哪些窗口」注册进来。

其余（读写 API、主/分布式角色、同步、渲染、锁）都由基类提供。

    class MyDashboard(AsyncDashboard):
        def collect(self):
            for sec in load_sections():
                self.register_label(Label(id=sec["key"], title=sec["title"]))
                self.add_panel(sec["key"], id="report", kind="iframe",
                               source="/reports/%s.html" % sec["key"])
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import socket
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

from .auth import KeyStore
from .busy import DEFAULT_WRITE_RETRY_AFTER, WriteGate, normalize_retry_after
from .bundles import (DEFAULT_IMAGE_RETENTION_DAYS, PURGE_INTERVAL, BundleError,
                      BundleStore,
                      _parse_ts, html_entry_has_content, normalize_retention_days)
from .notify import DEFAULT_THROTTLE, FeishuNotifier
from .retry import RetryQueue, read_file
from .webpage import pack_webpage
from .client import DashboardClient
from .http import run_server
from .model import (Fact, Label, Message, Panel, as_id, facts_from_pr237_payload,
                    load_json, now_iso, slug)
from .sync import (DistributedTask, LedgerEntry, SyncLedger, SyncPolicy,
                   SyncTarget, _today)


def _as_dict(value: Any) -> Dict[str, Any]:
    """后端里 meta/data 可能是 dict，也可能（旧数据）是 JSON 字符串。"""
    if isinstance(value, dict):
        return value
    got = load_json(value, {})
    return got if isinstance(got, dict) else {}


def _expired(expires_at, ref=None) -> bool:
    """``expires_at``（面板 meta 里的字符串）是否已过；空/解析不了 = 不过期。"""
    ts = _parse_ts(expires_at)
    if ts is None:
        return False
    if ts.tzinfo is None:
        ts = ts.astimezone()
    base = ref or datetime.now().astimezone()
    if getattr(base, "tzinfo", None) is None:
        base = base.astimezone()
    return ts <= base


def _date_prefix(value: Any) -> str:
    """取 ``YYYY-MM-DD`` 前缀；窗口日期、data_date、data_time 都可用。"""
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", str(value or ""))
    return m.group(1) if m else ""


_ORIGIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")

_LOG = logging.getLogger(__name__)
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


def safe_label_title(title: Any, fallback: str = "") -> str:
    """自动建标签页时用的标题：去控制字符、收窄空白、长度截断。"""
    text = _CTRL_RE.sub("", str(title or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:120] or str(fallback or "")[:120]


class AsyncDashboard:
    name = "async-dashboard"
    version = "1.0.0"

    #: 服务型子类的项目表：和 docs/meta 落在同一个 state.db 里。
    #: 表名请自带项目前缀（stock_facts / precious_assets），迁移版本各项目独立。
    PROJECT = ""
    SCHEMA_SQL = ""
    MIGRATIONS: tuple = ()

    # 存储命名空间
    NS_LABEL = "labels"
    NS_PANEL = "panels"
    NS_FACT = "facts"
    NS_SERVER = "servers"
    NS_IMAGE = "images"
    NS_BUNDLE = "bundles"
    NS_META = "meta"          # 每 origin 的单调 seq、pull 游标
    NS_TOMB = "tombstones"    # 删除墓碑：{kind,key,origin,seq,deleted_at}
    NS_PENDING = "pull_pending"   # pull 方向还没取到本体的 blob（issue #55）
    NS_DATASET = "datasets"   # 数据同步模式的展示层快照（TTL 7/30 天）

    #: pull 方向一次最多拉多少条
    PULL_LIMIT = 500

    #: 单个 blob 连续失败上限；到上限标 degraded、不再自动重试（issue #55）
    BLOB_MAX_ATTEMPTS = 5
    #: 失败退避（秒）：第 1/2/3/4 次失败后各等多久再试
    BLOB_BACKOFF = (30, 120, 600, 1800)

    def __init__(self, storage=None, *, role: str = "main", server_id: str = "",
                 upstream: str = "", token: str = "", title: str = "Async Dashboard",
                 host: str = "127.0.0.1", port: int = 8790,
                 sync_timeout: float = 5.0, files_roots=None,
                 sync_targets=None, max_sync_attempts: int = 5,
                 machine: str = "", client_id: str = "", client_secret: str = "",
                 password: str = "", sync_policy=None, bundle_root: str = "",
                 image_retention_days=None, panel_retention_days=None,
                 write_retry_after=None,
                 feishu_webhook=None, duplicate_notify=True,
                 duplicate_throttle=DEFAULT_THROTTLE,
                 duplicate_daily_cap=None, notify_sink=None,
                 machine_tokens=None, sync_mode: str = "push",
                 allow_ingest: Optional[bool] = None, pull_origins=None,
                 allowed_machines=None):
        from .storage import MemoryBackend, backend_from_spec
        self.storage = storage if storage is not None and not isinstance(storage, str) \
            else backend_from_spec(storage)
        if not hasattr(self.storage, "put"):
            self.storage = MemoryBackend()
        self.role = role if role in ("main", "distributed") else "main"
        default_id = "main" if self.role == "main" else socket.gethostname()
        self.server_id = as_id(server_id or default_id, fallback="server")
        self.machine = str(machine or os.environ.get("ASYNC_DASHBOARD_MACHINE")
                           or default_id)[:64]
        self.client_id = str(client_id or "")
        self.client_secret = str(client_secret or "")
        self.upstream = str(upstream or "").rstrip("/")
        self.token = str(token or "")
        self.title = title or "Async Dashboard"
        self.host = host
        self.port = int(port)
        self.sync_timeout = float(sync_timeout)
        self.max_sync_attempts = max(1, int(max_sync_attempts or 5))
        self.password = str(password or os.environ.get("ASYNC_DASHBOARD_PASSWORD") or "")
        self.sync_policy = sync_policy if isinstance(sync_policy, SyncPolicy) else (
            SyncPolicy(**(sync_policy or {})) if isinstance(sync_policy, dict) else SyncPolicy())
        # push / pull / both：默认保持老行为（只推）；pull 需要显式开启，避免
        # 每台机器自动把别家的数据再拉回来。
        # 谁能接收 /sync：主站默认收；distributed 只有显式 allow_ingest=true 才收
        _mode_env = str(os.environ.get("ASYNC_DASHBOARD_SYNC_MODE") or "").strip()
        if sync_mode == "push" and _mode_env in ("push", "pull", "both"):
            sync_mode = _mode_env
        self.sync_mode = sync_mode if sync_mode in ("push", "pull", "both") else "push"
        _ingest_env = str(os.environ.get("ASYNC_DASHBOARD_ALLOW_INGEST") or "").lower()
        if allow_ingest is None and _ingest_env in ("1", "true", "yes", "on"):
            allow_ingest = True
        if isinstance(allow_ingest, str):
            allow_ingest = allow_ingest.strip().lower() in ("1", "true", "yes", "on")
        self.allow_ingest = (self.role == "main") if allow_ingest is None else bool(allow_ingest)
        _origins_env = os.environ.get("ASYNC_DASHBOARD_PULL_ORIGINS") or ""
        if isinstance(pull_origins, str):
            pull_origins = pull_origins.split(",")
        self.pull_origins = [str(x).strip() for x in
                             ((pull_origins or []) or _origins_env.split(","))
                             if str(x).strip()]
        self._seq_lock = threading.RLock()
        self._pull_lock = threading.RLock()
        # 每天成功几次的配额可调：默认 2；设 0 或负数表示不限（只留尝试上限）。
        # 定时任务一天推好几次时，硬配额会让第三次之后的数据永远停在 pending
        # （issue #41 / #27）。
        _limit = (os.environ.get("ASYNC_DASHBOARD_SYNC_DAILY_LIMIT") or "").strip()
        if _limit:
            try:
                self.sync_policy.daily_limit = int(_limit)
            except ValueError:
                pass
        self.files_roots = [os.path.abspath(os.path.expanduser(p))
                            for p in (files_roots or [])]
        targets = sync_targets or []
        if targets and not isinstance(targets[0], SyncTarget):
            targets = SyncTarget.parse(targets)
        self.sync_targets = list(targets)
        self.keys = KeyStore(self.storage)
        # 按机器名发的密钥：推（X-Dashboard-Token）和拉（读接口）都用它。
        # 文件里放 center.machine_tokens，CLI 启动时传进来；这个参数不改库，
        # 换机器名/拆密钥只改仓外配置，不重新签发。
        from .settings import normalize_allowed_machines, normalize_machine_tokens
        self.machine_tokens = normalize_machine_tokens(machine_tokens)
        # 机器名白名单：只认配置里那几台（大小写不敏感）。空 = 不限制。
        # 两份来源：构造参数 / 环境变量，二选一都行。
        if allowed_machines in (None, ""):
            allowed_machines = os.environ.get("ASYNC_DASHBOARD_ALLOWED_MACHINES") or []
        self.allowed_machines = normalize_allowed_machines(allowed_machines)
        # 服务端收到别家图片最多留 4 周（默认 28 天，可配，上限 28；0=关掉自动清理）
        if image_retention_days is None:
            image_retention_days = os.environ.get("ASYNC_DASHBOARD_IMAGE_RETENTION_DAYS")
        self.image_retention_days = normalize_retention_days(image_retention_days)
        # 文字/网页面板（按日归档的 markdown/html 窗口）保留期：默认 30 天，0=关掉
        if panel_retention_days is None:
            panel_retention_days = os.environ.get("ASYNC_DASHBOARD_PANEL_RETENTION_DAYS")
        try:
            pdays = (int(float(str(panel_retention_days).strip()))
                     if panel_retention_days not in (None, "") else 30)
        except (TypeError, ValueError):
            pdays = 30
        self.panel_retention_days = 0 if pdays <= 0 else min(pdays, 365)
        self.bundles = BundleStore(self.storage, bundle_root,
                                   image_retention_days=self.image_retention_days,
                                   local_machine=self.machine)
        # 写文件闸门 + 客户端重试队列：忙就回 429，客户端排进队列稍后再推
        if write_retry_after is None:
            write_retry_after = os.environ.get("ASYNC_DASHBOARD_WRITE_RETRY_AFTER")
        self.write_retry_after = normalize_retry_after(write_retry_after)
        self.write_gate = WriteGate(self.write_retry_after)
        self.retries = RetryQueue(self.storage)
        # tab key 重复写入的告知：回告 + 飞书提醒（只看 key，不按标题判同）
        if feishu_webhook is None:
            try:
                from . import settings
                feishu_webhook = (os.environ.get("ASYNC_DASHBOARD_FEISHU_WEBHOOK")
                                  or settings.feishu().get("webhook") or "")
            except Exception:                                  # noqa: BLE001
                feishu_webhook = os.environ.get("ASYNC_DASHBOARD_FEISHU_WEBHOOK") or ""
        self.feishu_webhook = str(feishu_webhook or "")
        self.duplicate_notify = bool(duplicate_notify)
        # 重复写入提醒每天最多几条：参数 > 环境变量 > 默认 5
        if duplicate_daily_cap is None:
            _cap = (os.environ.get("ASYNC_DASHBOARD_DUPLICATE_DAILY_CAP") or "").strip()
            duplicate_daily_cap = int(_cap) if _cap.lstrip("-").isdigit() else None
        self.notifier = FeishuNotifier(self.feishu_webhook,
                                       sink=notify_sink,
                                       throttle=duplicate_throttle,
                                       **({"daily_cap": duplicate_daily_cap}
                                          if duplicate_daily_cap is not None else {}))
        # 配额用尽提醒的去重状态：每个 (任务, 日期) 只发一条，跨天清账
        self._quota_lock = threading.RLock()
        self._quota_day = ""
        self._quota_alerted = set()
        self.ledger = SyncLedger(self.storage, self.server_id, self.machine)
        self.client = (DashboardClient(self.upstream, self.token,
                                       timeout=self.sync_timeout,
                                       server_id=self.server_id,
                                       client_id=self.client_id,
                                       client_secret=self.client_secret)
                       if self.upstream else None)
        self._booted = False

    # ── 生命周期 ──
    def bootstrap(self) -> "AsyncDashboard":
        if not self._booted:
            self._booted = True
            try:
                self.ensure_project_schema()
            except Exception:                                     # noqa: BLE001
                import traceback
                traceback.print_exc()
            try:
                self.collect()
            except Exception:                                     # noqa: BLE001
                # 子类取数失败不应该让服务起不来；日志交给子类
                pass
            self.touch_server({"id": self.server_id, "role": self.role,
                               "title": self.title, "url": self.upstream})
        return self

    def collect(self) -> None:
        """子类钩子：注册本机标签与窗口。"""
        return None

    # ── origin / seq / tombstone ──
    @staticmethod
    def origin_of(doc: Any, fallback: str = "") -> str:
        """文档归属机器：优先 ``origin``，旧数据退回 ``machine`` / ``server_id``。"""
        if isinstance(doc, str):
            return doc
        doc = doc if isinstance(doc, dict) else {}
        return str(doc.get("origin") or doc.get("machine")
                   or doc.get("server_id") or fallback or "")

    def _scoped_key(self, base: str, origin: str = "") -> str:
        """本机 key 保持老格式；外机文档加 ``<origin>/`` 前缀，避免同名互相覆盖。

        不把本机也改成 ``<machine>/<tab>/...``，是为了老库、老 URL、老测试都不用迁移：
        读路径同时兼容两种 key，写路径只给「不是本机」的文档加前缀。
        """
        origin = str(origin or "").strip()
        base = str(base or "")
        if (not origin or origin == self.machine
                or not _ORIGIN_RE.match(origin)):
            return base
        return "%s/%s" % (origin, base)

    def _next_seq(self, origin: str = "") -> int:
        """每个 origin 一条单调递增 seq；同一 origin 的写/删/墓碑都走它。"""
        origin = str(origin or self.machine)
        with self._seq_lock:
            cur = int((self.storage.get(self.NS_META, "seq/%s" % origin) or {})
                      .get("seq") or 0)
            cur += 1
            self.storage.put(self.NS_META, "seq/%s" % origin,
                             {"origin": origin, "seq": cur, "updated_at": now_iso()})
            return cur

    def _stamp(self, row: Dict[str, Any], origin: str = "",
               seq: Optional[int] = None) -> Dict[str, Any]:
        out = dict(row or {})
        origin = str(origin or out.get("origin") or out.get("machine") or self.machine)
        out["origin"] = origin
        out["seq"] = int(seq) if seq is not None else self._next_seq(origin)
        return out

    def _put_doc(self, ns: str, base: str, row: Dict[str, Any],
                 origin: str = "", seq: Optional[int] = None):
        row = self._stamp(row, origin, seq)
        row.setdefault("key", str(base))
        key = self._scoped_key(base, row["origin"])
        self.storage.put(ns, key, row)
        return key, row

    def _find_doc(self, ns: str, pred) -> Optional[Dict[str, Any]]:
        for doc in self.storage.list(ns):
            try:
                if pred(doc):
                    return doc
            except Exception:                                  # noqa: BLE001
                continue
        return None

    def _tombstone(self, kind: str, base: str, origin: str = "",
                   **extra) -> Dict[str, Any]:
        """写墓碑（删除本身也要能同步）；key 按 origin+kind+base 唯一。"""
        origin = str(origin or self.machine)
        if not _ORIGIN_RE.match(origin):
            origin = self.machine
        seq = self._next_seq(origin)
        row = {"kind": str(kind), "key": str(base), "origin": origin,
               "seq": seq, "deleted_at": now_iso(), **extra}
        self.storage.put(self.NS_TOMB,
                         "%s/%s/%s" % (origin, kind, base), row)
        return row

    def _delete_with_tombstone(self, ns: str, doc: Optional[Dict[str, Any]],
                               kind: str, base: str, **extra) -> bool:
        if not doc:
            return False
        origin = self.origin_of(doc, self.machine)
        # 同时尝试 scoped key 和老的无前缀 key：升级前写入的外机文档没有 origin
        # 前缀，只删 scoped key 会留下幽灵（issue #48）。
        keys = [self._scoped_key(base, origin)]
        if base not in keys:
            keys.append(base)
        ok = False
        for key in keys:
            got = self.storage.get(ns, key)
            if got and self.origin_of(got) == origin:
                ok = bool(self.storage.delete(ns, key)) or ok
        self._tombstone(kind, base, origin, **extra)
        return ok

    def _label_for(self, tab_id: str, origin: str = "") -> Dict[str, Any]:
        """按 tab id + 归属找标签；origin 为空时优先本机。"""
        tab_id = str(tab_id or "")
        origin = str(origin or "")
        local = self.storage.get(self.NS_LABEL, tab_id) or {}
        if local and (not origin or self.origin_of(local, self.machine) == origin):
            return local
        return self._find_doc(self.NS_LABEL,
                              lambda d: str(d.get("id") or "") == tab_id
                              and (not origin or self.origin_of(d) == origin)) or {}

    def _panel_for(self, tab_id: str, panel_id: str,
                   origin: str = "") -> Dict[str, Any]:
        tab_id, panel_id = str(tab_id or ""), str(panel_id or "")
        local_key = self.panel_key(tab_id, panel_id)
        local = self.storage.get(self.NS_PANEL, local_key) or {}
        if local and (not origin or self.origin_of(local, self.machine) == origin):
            return local
        return self._find_doc(self.NS_PANEL,
                              lambda d: str(d.get("label_id") or "") == tab_id
                              and str(d.get("id") or "") == panel_id
                              and (not origin or self.origin_of(d) == origin)) or {}

    def _local_tombstones(self) -> List[Dict[str, Any]]:
        return [d for d in self.storage.list(self.NS_TOMB)
                if self.origin_of(d, self.machine) == self.machine]

    def changes(self, origin: str = "", since: int = 0,
                limit: int = PULL_LIMIT) -> Dict[str, Any]:
        """增量变更：某个 origin 在 ``seq > since`` 之后的标签/窗口/事实/图片/墓碑。

        不做变更日志表：seq 直接落在每条文档上，墓碑也是文档。数据量在
        「一个看板几千行」这个量级，扫一遍比维护双写日志更不容易漏。
        """
        origin = str(origin or "")
        since = max(0, int(since or 0))
        limit = max(1, min(int(limit or self.PULL_LIMIT), 5000))
        items: List[tuple] = []
        for ns, kind in ((self.NS_LABEL, "label"), (self.NS_PANEL, "panel"),
                         (self.NS_FACT, "fact"), (self.NS_IMAGE, "image"),
                         (self.NS_BUNDLE, "bundle"), (self.NS_TOMB, "tombstone")):
            for doc in self.storage.list(ns):
                try:
                    seq = int(doc.get("seq") or 0)
                except (TypeError, ValueError):
                    seq = 0
                if origin and self.origin_of(doc) != origin:
                    continue
                if seq <= 0 and kind in ("bundle", "image"):
                    # 网页包/图片早期直接落库、没写 seq：不补就永远进不了变更流，
                    # pull 端连元数据都拿不到（issue #53）。就地补一条，幂等。
                    seq = self._backfill_seq(ns, doc)
                    if seq > 0:
                        doc = dict(doc, seq=seq)
                if seq <= since:
                    continue
                items.append((seq, kind, doc))
        items.sort(key=lambda x: (x[0], x[1]))
        page = items[:limit]
        groups: Dict[str, List[Dict[str, Any]]] = {
            "labels": [], "panels": [], "facts": [], "images": [],
            "bundles": [], "tombstones": []}
        key_of = {"label": "labels", "panel": "panels", "fact": "facts",
                  "image": "images", "bundle": "bundles", "tombstone": "tombstones"}
        for _seq, kind, doc in page:
            if kind == "bundle":           # 变更流只带元信息，zip 本体走文件同步
                doc = {k: v for k, v in doc.items() if k != "zip_b64"}
            groups[key_of[kind]].append(doc)
        cursor = page[-1][0] if page else since
        return {"origin": origin, "since": since, "cursor": cursor,
                "has_more": len(items) > len(page), "count": len(page), **groups}

    def _backfill_seq(self, ns: str, doc: Dict[str, Any]) -> int:
        """给缺 seq 的存量行补一条；补不动返回 0（issue #53）。

        ``BundleStore`` 落库的网页包/图片行没有 seq（只有 ``uploaded_at``），
        ``changes()`` 按 ``seq > since`` 过滤时会被静默丢掉——pull 端因此连
        元数据都收不到。补一次就固化在文档里，后续不会重复补。

        #47 之前的行连 ``key`` 都没有；这里按 tab/key2 / tab/name 现推，
        并把无前缀的老行删掉，避免补完后同一份包在库里有两条（#48 同类）。
        """
        base = str(doc.get("key") or "").strip("/")
        if not base:
            tab = str(doc.get("tab") or "").strip()
            if ns == self.NS_BUNDLE and tab:
                key2 = str(doc.get("key2") or "").strip()
                base = "%s/%s" % (tab, key2) if key2 else tab
            elif ns == self.NS_IMAGE and tab:
                name = str(doc.get("name") or "").strip()
                if name:
                    base = "%s/%s" % (tab, name)
        if not base:
            return 0
        origin = self.origin_of(doc, self.machine)
        scoped = self._scoped_key(base, origin)
        legacy = None
        if scoped != base:
            cand = self.storage.get(ns, base)
            if cand and self.origin_of(cand) == origin:
                legacy = cand
        seq = self._next_seq(origin)
        try:
            self.storage.put(ns, scoped,
                             dict(doc, key=base, seq=seq, origin=origin))
        except Exception:                                      # noqa: BLE001
            return 0
        if legacy is not None and int(legacy.get("seq") or 0) <= seq:
            self.storage.delete(ns, base)
        return seq

    def _touch_seq(self, ns: str, base: str, origin: str = "") -> int:
        """新写入的网页包/图片行打上 seq，保证它立刻能被 pull 端看到。"""
        key = self._scoped_key(base, str(origin or self.machine))
        doc = self.storage.get(ns, key)
        if not doc:
            return 0
        try:
            seq = int(doc.get("seq") or 0)
        except (TypeError, ValueError):
            seq = 0
        if seq > 0:
            return seq
        origin = self.origin_of(doc, origin or self.machine)
        seq = self._next_seq(origin)
        self.storage.put(ns, self._scoped_key(base, origin),
                         dict(doc, seq=seq, origin=origin))
        return seq

    # ── key ──
    def panel_key(self, tab_id: str, panel_id: str, origin: str = "") -> str:
        return self._scoped_key("%s/%s" % (tab_id, panel_id), origin)

    def fact_key(self, f: Fact, origin: str = "") -> str:
        base = "/".join((f.date, f.domain, f.entity, f.metric))
        return self._scoped_key(base, origin or getattr(f, "machine", ""))

    # ── 注册 ──
    def register_label(self, label: Any) -> Label:
        if isinstance(label, dict):
            label = Label(**{k: label[k] for k in label
                             if k in Label.__dataclass_fields__})
        if not isinstance(label, Label):
            raise TypeError("register_label 需要 Label 或 dict")
        label = label.clean()
        if not label.machine:
            label.machine = self.machine
        # server_id 留空 = 全局标签（所有服务器都展示）；子类显式给了才按机器隔离
        self._put_doc(self.NS_LABEL, label.id, label.to_row(),
                      origin=label.machine)
        return label

    def register_panel(self, panel: Any) -> Panel:
        if isinstance(panel, dict):
            panel = Panel(**{k: panel[k] for k in panel
                             if k in Panel.__dataclass_fields__})
        if not isinstance(panel, Panel):
            raise TypeError("register_panel 需要 Panel 或 dict")
        panel = panel.clean()
        if not panel.server_id:
            panel.server_id = self.server_id
        if not panel.machine:
            panel.machine = self.machine
        self._put_doc(self.NS_PANEL,
                      "%s/%s" % (panel.label_id, panel.id),
                      panel.to_row(), origin=panel.machine)
        return panel

    def add_panel(self, tab_id: str, *, id: str, kind: str = "html", **kw) -> Panel:
        kw.setdefault("server_id", self.server_id)
        return self.register_panel(Panel(id=id, label_id=tab_id, kind=kind, **kw))

    # ── HTML 压缩包：tab 是 key，zip 是 value ──
    def put_bundle(self, tab_id: str, data: bytes, *, entry: str = "index.html",
                   title: str = "", height: str = "720px",
                   panel: str = "", machine: str = "",
                   retention_days: int = 0, source: str = "",
                   data_date: str = "", data_time: str = "",
                   store_blob: bool = True) -> Dict[str, Any]:
        """收一个 zip：解包到 bundle 目录、落库，并注册一个 htmlzip 面板。

        两级 key：``tab_id`` 是大 key（K1，标签页），``panel`` 是小 key（K2，
        嵌在标签页里的那个窗口）。同一个 tab 下可以有多个 K2（比如股票 → 沪深300
        的波动率曲面、再一个沪深300 的持仓分布）；K2 相同就是覆盖那一窗，不动别的。

        不传 ``panel`` 时沿用老行为：一个 tab 只有一个 ``bundle__<tab>`` 窗口。
        同一个 tab 反复上传就是**覆盖**（报告每天更新，只留最新一版）。

        ``source`` / ``data_date``：数据源与数据日期。单 HTML 会在页面顶部注入
        一行「数据源 ｜ 数据日期」，并记进面板 meta；页面上不再出现"这张图是哪
        天的、从哪来"说不清的情况。
        """
        key2 = str(panel or "").strip()
        owner = str(machine or self.machine)
        old = self._label_for(tab_id, owner)
        # K2 落到磁盘：同 tab 下两个窗口各占一个子目录，不会互相删掉对方的文件
        info = self.bundles.put(tab_id, data, entry=entry, machine=owner,
                               key2=key2, server_id=self.server_id,
                               retention_days=retention_days,
                               source=source, data_date=data_date,
                               origin=owner, store_blob=store_blob)
        # 网页包行必须带 seq，否则进不了 /changes，pull 端永远看不到它（issue #53）
        self._touch_seq(self.NS_BUNDLE,
                        ("%s/%s" % (info["tab"], key2)) if key2 else info["tab"],
                        owner)
        tab_auto_created = not old
        if tab_auto_created:
            shown = safe_label_title(title, tab_id)
            self.register_label(Label(id=tab_id, title=shown,
                                      server_id="", machine=owner,
                                      meta={"auto_created": True}))   # 全局标签：各机器都能看到
            # 自动建页必须留痕：tab_id 拼错时客户端/日志都能看见（不打印正文）
            _LOG.warning("[bundles] 自动新建标签页 tab=%s title=%s origin=%s",
                         tab_id, shown, owner)
        pid = key2 or ("bundle__%s" % info["tab"])
        url = self.bundle_url(owner, info["tab"], key2, info["entry"])
        page = url
        # 数据产生时间由推送端带上；老客户端没带时退回包接收时间，至少不空着。
        given_time = str(data_time or "").strip()
        shown_time = given_time or str(info.get("updated_at") or "")
        self.register_panel(Panel(
            id=pid, label_id=info["tab"],
            title=title or old.get("title") or info["tab"],
            kind="htmlzip",
            source=page,
            height=height, order=5, machine=owner,
            meta={"bundle": info["tab"], "entry": info["entry"],
                  "tab_key": info["tab"], "panel_key": pid,
                  "data_time": shown_time,
                  "data_time_fallback": not bool(given_time),
                  "size": info.get("size"), "files": info.get("files"),
                  # 数据源/数据日期落到面板上：页面顶上有一行，面板上也留一份
                  "source": str(info.get("source") or ""),
                  "data_date": str(info.get("data_date") or ""),
                  # 到期时间落到面板上：清理线程还没跑时，渲染侧也能先把它滤掉
                  "expires_at": str(info.get("expires_at") or ""),
                  "retention_days": int(info.get("retention_days") or 0)}))
        info = dict(info, key=info["tab"], key2=pid, panel=pid, page=page,
                    tab_auto_created=bool(tab_auto_created))
        return info

    @staticmethod
    def _bundle_url(origin: str, tab: str, key2: str, rel: str,
                    local_machine: str = "") -> str:
        """网页包可访问 URL：外机文档带 origin 段，本机保持老路径。"""
        tab = str(tab or "")
        key2 = str(key2 or "")
        origin = str(origin or "")
        head = ("%s/%s" % (origin, tab)) if origin else tab
        if key2:
            return "/files/bundles/%s/%s/%s" % (head, key2, rel)
        return "/files/bundles/%s/%s" % (head, rel)

    def bundle_url(self, origin: str, tab: str, key2: str, rel: str) -> str:
        return self._bundle_url("" if origin in ("", self.machine) else origin,
                                tab, key2, rel)

    def origins(self) -> List[str]:
        """库里出现过的 origin（不含本机），供老 URL 回退与路由识别。"""
        out = set()
        for ns in (self.NS_LABEL, self.NS_PANEL, self.NS_BUNDLE, self.NS_IMAGE):
            for doc in self.storage.list(ns):
                o = self.origin_of(doc)
                if o and o != self.machine:
                    out.add(o)
        return sorted(out)

    def bundle_file(self, tab_id: str, rel: str, key2: str = "",
                    origin: str = ""):
        """解包后的静态文件 (绝对路径, 错误)；路径穿越在 BundleStore 里拒绝。

        本机不给 origin 时先走老路径；老路径没有，再按库里出现过的 origin
        回退一层——这样「外机写入用带 origin 的 URL」和「老链接不带 origin」
        都能打开。
        """
        full, err = self.bundles.file(tab_id, rel, key2, origin=origin)
        if not err or origin:
            return full, err
        for other in self.origins():
            full, err = self.bundles.file(tab_id, rel, key2, origin=other)
            if not err:
                return full, err
        return full, err

    def blob(self, sha: str) -> Optional[Dict[str, Any]]:
        """按 sha256 取文件本体（pull 方向，issue #53）。

        ``/changes`` 只带元数据，对端据此拿 ``sha256`` 来这里要字节：一次
        请求一份内容，多台机器/多个窗口引用同一份时天然去重。
        """
        return self.bundles.blob(sha)

    # ── 嵌入式标签：K2 = 页里的窗口，内容是一门 iframe / 内联 HTML ──
    def put_embed(self, tab_id: str, key2: str, *, kind: str = "iframe",
                  url: str = "", html: str = "", title: str = "",
                  height: str = "", width: str = "",
                  machine: str = "") -> Dict[str, Any]:
        """写一个嵌入窗口：``kind=iframe`` 收 URL，``kind=html`` 收片段。

        这是「上传」的第二种：第一种是 K1（整页，bundle/图片），这一种是
        K2（嵌在页里的那个窗口）。同 K1 下不同 K2 各自独立；K1+K2 都相同才覆盖。
        """
        key2 = str(key2 or "").strip()
        if not key2:
            raise ValueError("缺少窗口 key（K2）")
        kind = str(kind or "iframe").strip().lower()
        if kind not in ("iframe", "html", "markdown", "image"):
            raise ValueError("嵌入类型只支持 iframe/html/markdown/image：%s" % kind)
        url = str(url or "").strip()
        if kind in ("iframe", "image"):
            if not url:
                raise ValueError("%s 需要 url" % kind)
            if not url.startswith(("http://", "https://", "/")):
                raise ValueError("url 只允许 http(s):// 或站内路径：%s" % url[:80])
        if kind in ("html", "markdown") and not str(html or "").strip():
            raise ValueError("%s 需要 html 内容" % kind)
        owner = str(machine or self.machine)
        label = self._label_for(tab_id, owner)
        if not label:
            self.register_label(Label(id=tab_id, title=title or tab_id, server_id="",
                                      machine=owner))
        panel = self.register_panel(Panel(
            id=key2, label_id=tab_id,
            title=title or key2, kind=kind,
            source=url if kind in ("iframe", "image") else "",
            content=str(html or "") if kind in ("html", "markdown") else "",
            height=height, width=width, order=100, machine=owner,
            meta={"tab_key": tab_id, "panel_key": key2, "embed": True}))
        return {"tab": tab_id, "key": tab_id, "key2": key2, "panel": panel.to_row()}

    def delete_embed(self, tab_id: str, key2: str, machine: str = "") -> bool:
        doc = self._panel_for(tab_id, key2, machine)
        return self._delete_with_tombstone(self.NS_PANEL, doc, "panel",
                                           "%s/%s" % (tab_id, key2),
                                           tab=tab_id, panel=key2)

    # ── 图片：不要求 HTML，客户端产图直接推 ──
    def put_images(self, tab_id: str, files, *, title: str = "",
                   register: bool = True, order: int = 5,
                   height: str = "", panel: str = "",
                   machine: str = "", data_date: str = "",
                   blob: bool = False, raw: bool = False) -> Dict[str, Any]:
        """落一组图片并（默认）注册图片窗口。

        与 :meth:`put_bundle` 的区别：**不要求 HTML 入口页**，专门给「任务只产图」
        的客户端。窗口 source 指向 ``/files/bundles/<tab>/<name>``；分布式节点执行
        ``sync`` / ``sync-worker`` 时会先把本机图片推上主 Server（``sync_images_once``），
        主站就不会出现裂图。``register=False`` 时只落盘+登记，窗口由调用方自己注册。

        两级 key 同 :meth:`put_bundle`：``panel`` 是嵌在标签页里的小 key（K2）。
        **一次上传多张图时不能指定同一个 K2**（一个 K2 对应一个窗口），请逐张推，
        或让框架自动生成窗口 key（不传 ``panel``）。

        ``data_date`` 记这张图的数据/产生日期（不是收图时间）；历史补推时
        收图是今天、数据可能是一个月前，查看页和窗口都按它显示「哪天的图」。

        ``blob=True``（``web push`` 用）：允许收 ``.html/.htm`` 附件，按附件登记、
        **不注册图片窗口**、不打水印；回读按 ``text/html`` 原样给（issue #34）。
        ``raw=True``（归档分片/清单用）：任意扩展名按原始附件收，平铺落盘、
        不打水印、不注册图片窗口。
        """
        items = list(files.items()) if isinstance(files, dict) else list(files or [])
        if panel and len(items) > 1:
            raise ValueError("一次上传多张图不能共用一个 panel key（K2）："
                             "请逐张推，或去掉 panel 让框架生成")
        owner = str(machine or self.machine)
        info = self.bundles.put_images(tab_id, items, title=title,
                                       machine=owner,
                                       server_id=self.server_id,
                                       origin=owner,
                                       watermark=not blob and not raw,
                                       data_date=data_date, blob=blob,
                                       raw=raw)
        # 网页附件只登记附件行、不当图片窗口：渲染层按 <img> 显示会裂图，
        # 怎么用这个附件由调用方决定（issue #34）。但同一请求里的普通图片
        # 仍然要注册窗口，不能因为请求带了 blob 就整批跳过（#87 P3-1）。
        # 图片行同样要带 seq：没有 seq 的图片不会出现在 /changes 里（issue #53）
        for item in info.get("images") or []:
            self._touch_seq(self.NS_IMAGE,
                            "%s/%s" % (tab_id, item.get("name") or ""), owner)
        if not self._label_for(tab_id, owner):
            self.register_label(Label(id=tab_id, title=title or tab_id,
                                      server_id="", machine=owner))
        panels = []
        if register:
            for n, item in enumerate(info["images"]):
                if (item.get("web") or item.get("raw")
                        or str(item.get("mime") or "").startswith("text/html")):
                    continue
                digest = hashlib.sha1(item["name"].encode("utf-8")).hexdigest()[:8]
                stem = slug(os.path.splitext(item["name"])[0].replace("/", "_"))[:20]
                pid = str(panel or "").strip() or ("img__%s__%s_%s"
                                                   % (tab_id[:24], stem, digest))
                panel_obj = self.register_panel(Panel(
                    id=pid,
                    label_id=tab_id,
                    title=item.get("title") or item["name"],
                    kind="image",
                    source=self.bundle_url(owner, tab_id, "", item["name"]),
                    height=height, order=order + n, machine=owner,
                    meta={"image_tab": tab_id, "image": item["name"],
                          "tab_key": tab_id, "panel_key": pid,
                          "origin": "" if owner == self.machine else owner,
                          "size": item.get("size"),
                          "sha256": item.get("sha256"),
                          "data_date": data_date or item.get("data_date")
                          or ""}))
                panels.append(panel_obj.to_row())
        return {"tab": tab_id, "images": info["images"], "panels": panels,
                "count": info["count"]}

    def images(self, tab_id: str = "", *, origin: str = "") -> List[Dict[str, Any]]:
        return self.bundles.images(tab_id, origin=origin)

    def image_file(self, tab_id: str, name: str, origin: str = ""):
        return self.bundles.file(tab_id, name, origin=origin)

    def delete_image(self, tab_id: str, name: str, machine: str = "") -> bool:
        doc = self._find_doc(self.NS_IMAGE,
                             lambda d: str(d.get("tab") or "") == str(tab_id)
                             and str(d.get("name") or "") == str(name)
                             and (not machine or self.origin_of(d) == machine))
        if not doc:
            return False
        origin = self.origin_of(doc)
        ok = self.bundles.delete_image(tab_id, name, origin)
        self._tombstone("image", "%s/%s" % (tab_id, name), origin,
                        tab=tab_id, name=name)
        self._delete_image_panel(tab_id, name, origin)
        return bool(ok)

    def _delete_image_panel(self, tab_id: str, name: str, origin: str = "") -> int:
        """图片被删/过期后，把页面上那张图窗口一起撤掉（否则页面裂图）。"""
        removed = 0
        for doc in list(self.storage.list(self.NS_PANEL)):
            meta = _as_dict(doc.get("meta"))
            if (str(doc.get("label_id") or "") == str(tab_id)
                    and str(meta.get("image") or "") == str(name)
                    and (not origin or self.origin_of(doc) == origin)):
                self._delete_with_tombstone(self.NS_PANEL, doc, "panel",
                                            "%s/%s" % (tab_id, doc.get("id")),
                                            tab=tab_id, panel=doc.get("id"),
                                            reason="image_removed")
                removed += 1
        return removed

    def panel_exists(self, tab_id: str, panel_id: str, machine: str = "") -> bool:
        """小 key（K2）是否已经存在：``label_id + panel id`` 二级定位。"""
        if not (tab_id and panel_id):
            return False
        return bool(self._panel_for(str(tab_id), str(panel_id), machine))

    # ── tab key 重复写入：回告 + 飞书 ──
    def tab_exists(self, tab_id: str, kind: str = "") -> bool:
        """只看 tab key，**不看标题**：同名 tab 在不同机器/算法下是不同 key。

        ``kind``：``bundle``（网页包）/ ``image``（图片）/ ``message``（标签或消息）；
        留空时只要有其中任何一种就算已存在。
        """
        key = str(tab_id or "")
        if not key:
            return False
        kinds = [kind] if kind else ["bundle", "image", "message"]
        for item in kinds:
            if item == "bundle" and self.bundles.info(key):
                return True
            if item == "image" and self.bundles.images(key):
                return True
            if item == "message" and self._label_for(key):
                return True
        return False

    def _alert_sync_quota(self, domain: str, date: str, ok_today: int) -> None:
        """同步次数用满当天配额：每个 (任务, 日期) 只提醒一条。

        配额挡的是「当天再成功的次数」，数据本身已经落库、只是不再往主站推，
        所以文案是「已暂停、明天自动恢复」而不是报错。不提醒等于静默停更，
        连着提醒又变成刷屏——按天去重是这两头中间唯一说得清的口径。
        """
        if not getattr(self.notifier, "enabled", False):
            return
        day = time.strftime("%Y%m%d")
        ck = "%s|%s" % (domain or "", date or "")
        with self._quota_lock:
            if day != self._quota_day:          # 跨天清账，常驻进程里不会越攒越大
                self._quota_day = day
                self._quota_alerted.clear()
            if ck in self._quota_alerted:
                return
            self._quota_alerted.add(ck)
        try:
            self.notifier.send(
                "【看板同步配额用尽】机器 %s 的任务 %s 在 %s 已成功同步 %d 次"
                "（上限 %d），后续更新已暂停，明天自动恢复。"
                % (self.machine or "未知机器", domain or "?", date or "今天",
                   int(ok_today or 0),
                   int(getattr(self.sync_policy, "daily_limit", 0) or 0)),
                dedupe_key="quota|%s|%s" % (ck, day))
        except Exception as e:                                # noqa: BLE001
            print("[sync] 配额用尽提醒发送失败（忽略）：%s: %s"
                  % (type(e).__name__, e))

    def note_duplicate_write(self, machine: str, key: str, kind: str,
                             exists: bool, title: str = "",
                             key2: str = "") -> Dict[str, Any]:
        """写的是已有 key：回告结果（响应里带 exists）+ 发飞书（节流）。"""
        if not exists or not self.duplicate_notify:
            return {"ok": False, "skipped": "not duplicate" if not exists else "disabled"}
        got = self.notifier.notify_write(machine=str(machine or ""),
                                         key=str(key or ""),
                                         kind=str(kind or ""),
                                         title=str(title or ""),
                                         exists=True, key2=str(key2 or ""))
        return {**got, "exists": True, "key": str(key or ""),
                "key2": str(key2 or ""), "kind": str(kind or "")}

    # ── 写文件忙/重试 ──
    def write_busy(self) -> Dict[str, Any]:
        """服务端此刻在写文件吗？返回的状态直接给客户端/运维看。"""
        got = self.write_gate.status()
        got["retry_after"] = self.write_retry_after
        try:
            got["writer"] = self.bundles._writer.status()
        except Exception:                                        # noqa: BLE001
            pass
        return got

    def enqueue_retry(self, kind: str, **fields) -> Dict[str, Any]:
        """把一次「服务端忙」的推送排进本机重试队列。"""
        return self.retries.add(kind, **fields)

    def process_retries(self, limit: int = 10) -> Dict[str, Any]:
        """推到期队列：bundle 重读本地 zip，image 重读本地图；忙则按服务端时间再排。

        ``kind`` 只处理 ``bundle`` / ``image`` 两种；数据（事实行）不吃 429，
        不会进这个队列。**同批里网页包先推、图片后推**，页面先能打开。
        """
        if not self.client:
            return {"ok": False, "skipped": "no upstream", "due": 0,
                    "done": 0, "rescheduled": 0, "dead": 0}
        due = sorted(self.retries.due(),
                     key=lambda d: 0 if str(d.get("kind") or "") == "bundle" else 1)
        due = due[:max(1, int(limit))]
        out = {"ok": True, "due": len(due), "done": 0, "rescheduled": 0,
               "dead": 0, "details": []}
        for doc in due:
            rid, kind = doc.get("id"), str(doc.get("kind") or "")
            tab = str(doc.get("tab") or "")
            path = str(doc.get("file") or "")
            if kind == "bundle":
                # 队列里存的是路径：可能已被换成目录/单 HTML，重新打包再推。
                try:
                    data, meta = pack_webpage(path, str(doc.get("entry") or ""))
                except BundleError as e:
                    try:
                        data, meta = pack_webpage(path)   # 老队列写死 entry
                    except BundleError:
                        self.retries.give_up(rid, "本地文件打不开：%s（%s）"
                                             % (path, e))
                        out["dead"] += 1
                        out["details"].append({"id": rid, "kind": kind,
                                               "status": "dead",
                                               "error": "missing file"})
                        continue
                panel_id = str(doc.get("panel") or ("bundle__%s" % tab))
                panel_doc = self._panel_for(tab, panel_id) or {}
                got = self.client.push_bundle_sync(
                    tab, data, entry=meta["entry"],
                    title=str(doc.get("title") or ""),
                    panel=str(doc.get("panel") or ""),
                    retention_days=int(doc.get("retention_days") or 0),
                    data_time=str((panel_doc.get("meta") or {}).get("data_time") or ""))
            elif kind == "image":
                data = read_file(path)
                if not data:
                    self.retries.give_up(rid, "本地文件不存在：%s" % path)
                    out["dead"] += 1
                    out["details"].append({"id": rid, "kind": kind,
                                           "status": "dead",
                                           "error": "missing file"})
                    continue
                got = self.client.push_image_sync(
                    tab, str(doc.get("name") or ""), data,
                    title=str(doc.get("title") or ""),
                    # 附件行必须带上 blob，否则主站按内容把 .html 重解释成网页包
                    blob=bool(doc.get("web")
                              or str(doc.get("mime") or "").startswith("text/html")),
                    raw=bool(doc.get("raw")))
            else:
                self.retries.give_up(rid, "未知类型：%s" % kind)
                out["dead"] += 1
                continue
            if got.get("ok"):
                self.retries.done(rid)
                out["done"] += 1
                out["details"].append({"id": rid, "kind": kind, "status": "done"})
            else:
                wait = got.get("retry_after") if got.get("busy") else None
                self.retries.reschedule(rid, wait,
                                        str(got.get("error") or "upload failed"))
                out["rescheduled"] += 1
                out["details"].append({"id": rid, "kind": kind,
                                       "status": "pending",
                                       "busy": bool(got.get("busy"))})
        out["ok"] = out["dead"] == 0
        out["stats"] = self.retries.stats()
        return out

    # ── 图片保留期：服务端到期自动删 ──
    def purge_images(self, days=None) -> Dict[str, Any]:
        """立刻清理超过保留期的图片；``days`` 只用于临时覆盖默认值。

        删除要能传播：每张被清掉的图写一条 image 墓碑，主站/对端收到后一起撤。
        """
        got = self.bundles.purge_images(days)
        for item in got.get("removed_items") or []:
            tab = str(item.get("tab") or "")
            name = str(item.get("name") or "")
            if tab and name:
                origin = str(item.get("origin") or self.machine)
                self._tombstone("image", "%s/%s" % (tab, name), origin,
                                tab=tab, name=name, reason="retention")
                self._delete_image_panel(tab, name, origin)
        return got

    # ── 网页包保留期：声明了 retention_days 的到期自动删 ──
    def purge_bundles(self, now=None) -> Dict[str, Any]:
        """清理到期网页包，撤掉对应的 **K2 窗口**；**K1 标签页保留不删**。

        一次性 Blob 上传时带 ``retention_days=1``；到期后删包、删窗口。但 tab
        本身是长期存在的（地产页明天还会往它下面传新的 K2），删掉整页会让看板
        少一个入口、老链接也断。所以这里只删窗口，页面最多短暂显示「没有窗口」，
        渲染会给模板样例占位。
        """
        got = self.bundles.purge_bundles(now=now)
        # 再按文件时间扫一遍孤儿解包目录（活目录由 BundleStore 保护不删）
        try:
            days = int(getattr(self.bundles, "image_retention_days",
                               DEFAULT_IMAGE_RETENTION_DAYS) or 0)
            got["dirs"] = self.bundles.purge_bundle_dirs(days=days, now=now)
        except Exception:                                        # noqa: BLE001
            pass
        scopes = {(str(x.get("tab") or ""), str(x.get("key2") or "")):
                  str(x.get("origin") or "") for x in got.get("removed_scopes") or []}
        for item in got.get("removed_items") or []:
            tab, key2 = (item[0], item[1]) if isinstance(item, (tuple, list)) else (item, "")
            pid = str(key2 or ("bundle__%s" % tab))
            doc = self._panel_for(tab, pid)
            self._delete_with_tombstone(self.NS_PANEL, doc, "panel",
                                        "%s/%s" % (tab, pid),
                                        tab=tab, panel=pid, reason="retention")
            base = "%s/%s" % (tab, key2) if key2 else tab
            origin = scopes.get((tab, key2)) or (self.origin_of(doc) if doc else self.machine)
            self._tombstone("bundle", base, origin, tab=tab, panel=key2,
                            reason="retention")
        got["labels_kept"] = True
        return got

    # ── 文字面板保留期：按日归档的 markdown/html 窗口到期自动删 ──
    def purge_panels(self, days=None, now=None) -> Dict[str, Any]:
        """删掉超过保留期的「按日归档」文字面板（kind=markdown/html）。

        图片窗口由 :meth:`purge_images` 跟着图片一起删；htmlzip/iframe/embed/
        template 等窗口不碰。**必须带显式数据日期**（``meta.data_date`` /
        ``meta.date``）才清理；只按 ``updated_at`` 不能判断归档日期，没写日期
        的常驻窗口（如 smc_watch 最新播报）一律保留。删除写 tombstone，主站
        收到后一起撤。返回 ``removed`` 计数。
        """
        days = self.panel_retention_days if days is None else int(days or 0)
        if days <= 0:
            return {"skipped": "disabled", "removed": 0}
        cutoff = (now or time.time()) - days * 86400
        removed: List[Dict[str, Any]] = []
        # 只清文字/网页类窗口；图片、htmlzip、iframe、embed、template 以及
        # 结构化面板等一律不碰（它们的清理/更新由各自链路负责）。
        for doc in list(self.storage.list(self.NS_PANEL)):
            kind = str(doc.get("kind") or "html").lower()
            if kind not in ("html", "markdown"):
                continue
            meta = _as_dict(doc.get("meta"))
            if meta.get("keep") or meta.get("pinned"):
                continue
            raw = meta.get("data_date") or meta.get("date") or ""
            ts = _ts_of(raw)
            if not ts or ts >= cutoff:
                continue
            tab = str(doc.get("label_id") or doc.get("tab") or "")
            pid = str(doc.get("id") or "")
            if not (tab and pid):
                continue
            try:
                self._delete_with_tombstone(self.NS_PANEL, doc, "panel",
                                            "%s/%s" % (tab, pid),
                                            tab=tab, panel=pid,
                                            reason="retention")
                removed.append({"tab": tab, "panel": pid, "kind": kind})
            except Exception:                                  # noqa: BLE001
                continue
        out: Dict[str, Any] = {"removed": len(removed),
                               "days": days, "items": removed[:50]}
        vac = getattr(self.storage, "vacuum", None)
        if removed and callable(vac):
            try:
                out["vacuum"] = vac()
            except Exception as e:                             # noqa: BLE001
                out["vacuum"] = {"ok": False, "error": str(e)[:120]}
        return out

    # ── 墓碑保留期：删行记录本身也得清，不然 tombstones 表只增不减 ──
    def purge_tombstones(self, days: float = 14.0) -> Dict[str, Any]:
        """删掉超过保留期的墓碑（默认 14 天，``deleted_at`` 判定）。"""
        if not days or float(days) <= 0:
            return {"skipped": "disabled", "removed": 0}
        cutoff = time.time() - float(days) * 86400
        removed = 0
        for doc in list(self.storage.list(self.NS_TOMB)):
            ts = _ts_of(doc.get("deleted_at") or "")
            if not ts or ts >= cutoff:
                continue
            key = "%s/%s/%s" % (doc.get("origin") or "", doc.get("kind") or "",
                                doc.get("key") or "")
            try:
                if self.storage.delete(self.NS_TOMB, key):
                    removed += 1
            except Exception:                                  # noqa: BLE001
                continue
        return {"removed": removed, "days": float(days)}

    def panel_purge_worker(self, interval: float = PURGE_INTERVAL,
                           once: bool = False) -> Dict[str, Any]:
        """常驻清理线程：定期删到期文字面板 + 过期墓碑。"""
        last: Dict[str, Any] = {}
        while True:
            try:
                last = (self.purge_panels() if self.panel_retention_days > 0
                        else {"skipped": "disabled", "removed": 0})
                last["tombstones"] = self.purge_tombstones()
                last["datasets"] = self.purge_datasets()
            except Exception as e:                             # noqa: BLE001
                last = {"error": "%s: %s" % (type(e).__name__, str(e)[:120])}
            if once:
                return last
            time.sleep(max(600.0, float(interval)))

    def bundle_purge_worker(self, interval: float = PURGE_INTERVAL,
                            once: bool = False) -> Dict[str, Any]:
        """常驻清理线程：定期删到期网页包（默认只在主 Server 上开）。

        和图片清理不同，网页包没有全局开关：只有上传时声明了 ``retention_days``
        的包会过期，没声明的永远不受影响，所以这里可以一直开着。
        """
        last: Dict[str, Any] = {}
        while True:
            try:
                last = self.purge_bundles()
            except Exception as e:                            # noqa: BLE001
                last = {"error": "%s: %s" % (type(e).__name__, str(e)[:120])}
            if once:
                return last
            time.sleep(max(60.0, float(interval)))

    def image_purge_worker(self, interval: float = PURGE_INTERVAL,
                           once: bool = False) -> Dict[str, Any]:
        """常驻清理线程：先扫一遍，之后每 ``interval`` 秒扫一次。

        只有主 Server 的角色会默认开启（见 :meth:`serve`）；分散节点上的图是
        自己产出的，删本地文件没意义。``once=True`` 只跑一轮，给测试和 CLI 用。
        """
        if self.image_retention_days <= 0:
            return {"skipped": "disabled"}
        last: Dict[str, Any] = {}
        while True:
            try:
                last = self.purge_images()
            except Exception as e:                            # noqa: BLE001
                last = {"error": "%s: %s" % (type(e).__name__, str(e)[:120])}
            if once:
                return last
            time.sleep(max(60.0, float(interval)))

    def sync_images_once(self) -> Dict[str, Any]:
        """把本机登记的图片推到主 Server；同一 sha 不重复推。

        只推 ``server_id == 本机`` 的行：主 Server 收下来的别家图片不会再被回传。
        """
        if not self.client:
            return {"ok": False, "skipped": "no upstream", "pushed": 0,
                    "failed": 0, "skipped_count": 0}
        pushed = failed = unchanged = 0
        results = []
        busy, retry_after = False, 0
        for doc in self.bundles.images(server_id=self.server_id):
            tab, name = doc.get("tab"), doc.get("name")
            sha = str(doc.get("sha256") or "")
            if sha and sha == str(doc.get("synced_sha") or ""):
                unchanged += 1
                continue
            origin = self.origin_of(doc, self.machine)
            data = self.bundles.image_data(tab, name, origin=origin)
            if not data:
                failed += 1
                results.append({"tab": tab, "name": name, "ok": False,
                                "error": "local file missing"})
                continue
            got = self.client.push_image_sync(
                tab, name, data, title=doc.get("title") or "",
                date=str(doc.get("data_date") or ""),
                # .html 附件同步时同样要带 blob：主站不然会当成网页包（#87 P1-1）
                blob=bool(doc.get("web")
                          or str(doc.get("mime") or "").startswith("text/html")),
                raw=bool(doc.get("raw")))
            ok = bool(got.get("ok"))
            if ok:
                self.bundles.mark_image_synced(tab, name, sha, origin=origin)
                pushed += 1
            else:
                failed += 1
                if got.get("busy"):            # 服务端在写别的文件：等它给的时间
                    busy = True
                    retry_after = max(int(retry_after or 0),
                                      int(got.get("retry_after") or 0))
            results.append({"tab": tab, "name": name, "ok": ok,
                            "error": "" if ok else str(got.get("error")
                                                       or got.get("detail") or "")[:200]})
        return {"ok": failed == 0, "pushed": pushed, "failed": failed,
                "skipped_count": unchanged, "results": results,
                "busy": busy, "retry_after": retry_after}

    def sync_bundles_once(self) -> Dict[str, Any]:
        """把本机产出的网页包推到主 Server；同一 sha 不重复推。

        没有这一步，分布式节点虽然把 panel 同步到主站，主站却拿不到 zip，
        非本机的 tab 页打开就是「文件不存在」。只推本机登记的包，主站收下
        的别家包不会再被回传。
        """
        if not self.client:
            return {"ok": False, "skipped": "no upstream", "pushed": 0,
                    "failed": 0, "skipped_count": 0, "results": []}
        pushed = failed = unchanged = 0
        results = []
        busy, retry_after = False, 0
        for doc in self.bundles.browse():
            sid = str(doc.get("server_id") or "")
            if sid and sid != self.server_id:
                continue
            if not sid and str(doc.get("machine") or "") != self.machine:
                continue
            tab, key2 = str(doc.get("tab") or ""), str(doc.get("key2") or "")
            sha = str(doc.get("sha256") or "")
            if sha and sha == str(doc.get("synced_sha") or ""):
                unchanged += 1
                continue
            origin = self.origin_of(doc, self.machine)
            data = self.bundles.data(tab, key2, origin=origin)
            if not data:
                failed += 1
                results.append({"tab": tab, "key2": key2, "ok": False,
                                "error": "local bundle missing"})
                continue
            title = str(self._label_for(tab).get("title") or "")
            panel_doc = self._panel_for(tab, key2 or ("bundle__%s" % tab)) or {}
            push_kw = dict(
                entry=str(doc.get("entry") or "index.html"),
                title=title, panel=key2,
                retention_days=int(doc.get("retention_days") or 0),
                store_blob=bool(doc.get("store_blob", True)),
                data_time=str((panel_doc.get("meta") or {}).get("data_time") or ""))
            try:
                got = self.client.push_bundle_sync(tab, data, **push_kw)
            except TypeError:                    # 老客户端不认 store_blob
                push_kw.pop("store_blob", None)
                got = self.client.push_bundle_sync(tab, data, **push_kw)
            ok = bool(got.get("ok"))
            if ok:
                self.bundles.mark_bundle_synced(tab, key2, sha, origin=origin)
                pushed += 1
            else:
                failed += 1
                if got.get("busy"):
                    busy = True
                    retry_after = max(int(retry_after or 0),
                                      int(got.get("retry_after") or 0))
            results.append({"tab": tab, "key2": key2, "ok": ok,
                            "error": "" if ok else str(got.get("error")
                                                       or got.get("detail") or "")[:200]})
        return {"ok": failed == 0, "pushed": pushed, "failed": failed,
                "skipped_count": unchanged, "results": results,
                "busy": busy, "retry_after": retry_after}

    # ── 写消息 ──
    def write_message(self, message: Message) -> Dict[str, Any]:
        msg = message.clean() if isinstance(message, Message) else \
            Message.from_dict(message or {})
        if not msg.server_id:
            msg.server_id = self.server_id
        if not msg.machine:
            msg.machine = self.machine
        old = self._label_for(msg.tab_id, msg.machine)
        label = Label(
            id=msg.tab_id,
            title=msg.tab_title or old.get("title") or msg.tab_id,
            order=msg.order if msg.order != 100 or not old else old.get("order", 100),
            server_id=msg.server_id or old.get("server_id", ""),
            machine=msg.machine or old.get("machine", ""),
            visibility=msg.visibility if msg.visibility != "public" or not old
            else old.get("visibility", "public"),
            meta={**_as_dict(old.get("meta")), **msg.meta,
                  **({"template": msg.template} if msg.template else {})},
        ).clean()
        if msg.template:
            label.meta["template"] = msg.template
        self.register_label(label)

        existing = {p["id"]: p for p in self.panels_of(msg.tab_id,
                                                       origin=msg.machine)}
        if msg.mode == "replace":
            for pid, doc in existing.items():
                self._delete_with_tombstone(self.NS_PANEL, doc, "panel",
                                            "%s/%s" % (msg.tab_id, pid),
                                            tab=msg.tab_id, panel=pid)
            existing = {}

        added = updated = 0
        next_order = max([int(p.get("order") or 100) for p in existing.values()] + [0]) + 1
        for p in msg.panels:
            if p.server_id == "":
                p.server_id = msg.server_id
            if not p.title:
                p.title = p.id
            if p.id in existing:
                updated += 1
                base = existing[p.id]
                if p.kind == "html" and not p.content and not p.source:
                    p.content, p.source = base.get("content", ""), base.get("source", "")
                p.order = base.get("order", p.order)
            else:
                added += 1
                if p.order == 100:
                    p.order = next_order
                    next_order += 1
            self.register_panel(p)

        total = len(self.panels_of(msg.tab_id)) if msg.mode != "replace" else len(msg.panels)
        if msg.mode == "replace":
            total = len(msg.panels)
        return {"tab": msg.tab_id, "title": label.title, "added": added,
                "updated": updated, "total": total,
                "revision": self.storage.revision()}

    def publish_payload(self, payload: Dict[str, Any], *,
                        auto_sync: bool = True) -> Dict[str, Any]:
        """写事实行：兼容 PR237 的 ``{domain, source, rows}`` 与 ``{facts:[...]}``。

        写完立刻给每个 ``(domain, date)`` 记一条同步账本（pending），
        然后按 ``auto_sync`` 尝试推主 Server / 额外目标；失败留 failed 给 worker 重试。
        """
        payload = dict(payload or {})
        server = payload.get("server") or payload.get("server_id") or self.server_id
        machine = payload.get("machine") or self.machine
        facts: List[Fact] = []
        if isinstance(payload.get("facts"), list):
            for raw in payload["facts"]:
                if not isinstance(raw, dict):
                    continue
                f = Fact(
                    date=raw.get("date") or raw.get("obs_date") or "",
                    domain=raw.get("domain") or raw.get("task") or "task",
                    metric=raw.get("metric") or raw.get("metric_key") or "",
                    entity=raw.get("entity") or raw.get("security_id") or "_",
                    value_num=raw.get("value_num"), value_text=raw.get("value_text") or "",
                    quality=raw.get("quality") or "ok",
                    source=raw.get("source") or payload.get("source") or "",
                    server_id=raw.get("server_id") or server,
                ).clean()
                if f is not None:
                    facts.append(f)
        else:
            facts = facts_from_pr237_payload(payload, default_server=server)

        written = 0
        groups: Dict[tuple, int] = {}
        for f in facts:
            if not f.server_id:
                f.server_id = self.server_id
            if not f.machine:
                f.machine = machine
            base = "/".join((f.date, f.domain, f.entity, f.metric))
            self._put_doc(self.NS_FACT, base, f.to_row(), origin=f.machine)
            written += 1
            groups[(f.domain, f.date)] = groups.get((f.domain, f.date), 0) + 1

        self.touch_server({"id": server, "role": "distributed" if server != self.server_id
                           else self.role})

        ledger_state = []
        for (domain, date), n in sorted(groups.items()):
            if self.role == "main":
                # 主 Server 自己就是终点：本地写入即视为已同步（保留可查账本）
                e = self.ledger.mark_synced(domain, date, "main",
                                            detail="local(main)", rows=n,
                                            server=server, machine=machine)
            else:
                e = self.ledger.mark_pending(domain, date, rows=n,
                                             server=server, machine=machine)
                for t in self.sync_targets:
                    if t.enabled and t.name != "main":
                        self.ledger.mark_pending(domain, date, rows=n, target=t.name,
                                                 machine=machine)
            ledger_state.append(e.to_doc())

        result: Dict[str, Any] = {"written": written, "server": server,
                                  "revision": self.storage.revision(),
                                  "sync": ledger_state}
        if auto_sync and self.role != "main" and groups:
            result["sync_result"] = self.sync_pending()
        return result

    def touch_server(self, info: Dict[str, Any]) -> Dict[str, Any]:
        info = dict(info or {})
        sid = as_id(info.get("id") or info.get("server_id") or self.server_id,
                    fallback="server")
        old = self.storage.get(self.NS_SERVER, sid) or {}
        doc = {**old, **{k: v for k, v in info.items() if v not in (None, "")},
               "id": sid, "last_seen": now_iso()}
        doc.setdefault("role", "main" if sid == self.server_id else "distributed")
        self.storage.put(self.NS_SERVER, sid, doc)
        return {"server": sid, "last_seen": doc["last_seen"]}

    # ── 读 ──
    def _visible(self, doc: Dict[str, Any], scope: str) -> bool:
        if scope in ("", "all", "*"):
            return True
        sid = str(doc.get("server_id") or "")
        return sid in ("", scope)

    def tabs(self, scope: str = "all", machine: str = "") -> List[Dict[str, Any]]:
        self.bootstrap()
        out = []
        for doc in self.storage.list(self.NS_LABEL):
            if not self._visible(doc, scope):
                continue
            if machine and str(doc.get("machine") or doc.get("server_id") or "") != machine:
                continue
            out.append({k: doc.get(k) for k in
                        ("id", "title", "order", "server_id", "machine",
                         "origin", "seq", "visibility", "updated_at")}
                       | {"meta": _as_dict(doc.get("meta"))})
        out.sort(key=lambda x: (int(x.get("order") or 100), str(x.get("id"))))
        return out

    def panels_of(self, tab_id: str, scope: str = "all",
                  machine: str = "", include_expired: bool = False,
                  origin: str = "") -> List[Dict[str, Any]]:
        """某个 tab 下的窗口；**默认不返回已过期的 K2**（页面因此看不到它）。

        到期时间记在面板 meta 的 ``expires_at``（上传时写入）。真正删文件/删行的是
        :meth:`purge_bundles`，这里只是读侧过滤：即使清理线程还没跑到，过期窗口
        也不会再出现在页面上。``include_expired=True`` 留给管理/排查接口。
        """
        docs = [d for d in self.storage.list(self.NS_PANEL)
                if str(d.get("label_id") or "") == str(tab_id)]
        ref = datetime.now().astimezone()
        out = []
        for d in docs:
            if not self._visible(d, scope):
                continue
            if machine and str(d.get("machine") or d.get("server_id") or "") != machine:
                continue
            if origin and self.origin_of(d) != origin:
                continue
            meta = _as_dict(d.get("meta"))
            if not include_expired and _expired(meta.get("expires_at"), ref):
                continue
            out.append({**d, "id": str(d.get("id") or ""),
                        "data": _as_dict(d.get("data")), "meta": meta})
        out.sort(key=lambda x: (int(x.get("order") or 100), str(x.get("id"))))
        return out

    def tab(self, tab_id: str, scope: str = "all") -> Optional[Dict[str, Any]]:
        self.bootstrap()
        doc = self._label_for(tab_id)
        if not doc or not self._visible(doc, scope):
            return None
        doc = dict(doc)
        doc["meta"] = _as_dict(doc.get("meta"))
        doc["panels"] = self.panels_of(tab_id, scope,
                                       origin=self.origin_of(doc))
        return doc

    def state(self, scope: str = "all", machine: str = "") -> Dict[str, Any]:
        self.bootstrap()
        tabs = []
        for t in self.tabs(scope, machine):
            t = dict(t)
            t["panels"] = self.panels_of(t["id"], scope, machine,
                                         origin=self.origin_of(t))
            tabs.append(t)
        return {
            "name": self.name,
            "title": self.title,
            "role": self.role,
            "server_id": self.server_id,
            "machine": self.machine,
            "scope": scope,
            "upstream": self.upstream,
            "revision": self.storage.revision(),
            "generated_at": now_iso(),
            "tabs": tabs,
            # 没取到本体的文件：数量、degraded 数、前几条明细（issue #55）
            "pull_pending": self._pending_view(),
        }

    def facts(self, domain: str = "", since: str = "", limit: int = 500,
              server: str = "", date: str = "", machine: str = "") -> List[Dict[str, Any]]:
        rows = []
        for doc in self.storage.list(self.NS_FACT):
            if domain and doc.get("domain") != domain:
                continue
            if server and doc.get("server_id") not in ("", server):
                continue
            if date and str(doc.get("date") or "") != date:
                continue
            if machine and str(doc.get("machine") or doc.get("server_id") or "") != machine:
                continue
            if since and _ts_of(doc.get("updated_at")) < _ts_of(since):
                continue
            rows.append(doc)
        rows.sort(key=lambda x: (str(x.get("date") or ""), str(x.get("metric") or "")))
        return rows[-int(limit):] if limit else rows

    # ── 数据集同步（gzip JSON → 展示层，短保留） ───────────────────────────
    def local_task_keys(self) -> Set[str]:
        """接收端本机当前声明的任务键。

        优先取 ``labels.meta.tasks``（Precious 采集器就是这么声明本机任务的）。
        没有标签元数据时，子类可以覆写本方法或设置 ``self.local_tasks``。
        """
        names = {str(x) for x in (self.machine, self.server_id) if str(x)}
        out = {str(x) for x in (getattr(self, "local_tasks", None) or [])}
        try:
            tabs = self.tabs("all")
        except Exception:                                      # noqa: BLE001
            tabs = []
        for tab in tabs:
            owner = str(tab.get("machine") or tab.get("server_id") or "")
            if owner and owner not in names:
                continue
            meta = _as_dict(tab.get("meta"))
            for task in meta.get("tasks") or []:
                if str(task or "").strip():
                    out.add(str(task).strip())
        return out

    def dataset_local_day(self, task: str, data_date: str) -> bool:
        """本机是否已有该任务当天的数据（防覆写检查）。

        默认看两处本机自己的内容：展示层 dataset 快照，以及本机任务写在
        窗口 ``meta.task`` / ``meta.date``（或 data_date / data_time）里的
        当日页面。远端机器写的快照/窗口不算「本机」。
        若某个部署的原始任务库不在展示层里，子类覆写本方法去查自己的库
        即可；接口保持一致。
        """
        from .dataset_sync import is_expired
        task, data_date = str(task or ""), str(data_date or "")
        for doc in self.storage.list(self.NS_DATASET):
            if is_expired(doc):
                continue
            if (str(doc.get("machine") or "") == str(self.machine)
                    and str(doc.get("task") or "") == task
                    and str(doc.get("data_date") or "") == data_date):
                return True
        for doc in self.storage.list(self.NS_PANEL):
            meta = _as_dict(doc.get("meta"))
            if str(meta.get("task") or "") != task:
                continue
            if str(doc.get("machine") or self.origin_of(doc) or "") != str(self.machine):
                continue
            raw = (meta.get("date") or meta.get("data_date")
                   or meta.get("data_time") or "")
            if _date_prefix(raw) == data_date:
                return True
        return False

    def ingest_dataset(self, payload: Dict[str, Any], *, machine: str = "") -> Dict[str, Any]:
        """收一包数据并落展示层；不接收网页包。

        防覆写规则（按任务名 + 数据日）：

        * 本机正在声明这个任务、且本机已经有当天的本机数据 → 409，跳过；
        * 同一来源机器同一天已经有内容不同的包 → 409，不静默覆盖；
        * 同一来源机器同一天、内容 sha 相同 → 幂等 skip；
        * 本机没有该任务 / 没有当天数据 / 数据不是本机写的 → 接收。
        """
        from .dataset_sync import (DatasetError, dataset_public, expires_at_iso,
                                   is_expired, normalize_payload, snapshot_base)
        rec = normalize_payload(payload)
        machine = str(machine or self.machine)
        if not self.machine_allowed(machine):
            raise DatasetError("机器名不在白名单内：%s" % machine,
                               code="machine_not_allowed", status=403)

        task, data_date = rec["task"], rec["data_date"]
        live = [d for d in self.storage.list(self.NS_DATASET) if not is_expired(d)]
        same_task_day = [d for d in live
                         if str(d.get("task") or "") == task
                         and str(d.get("data_date") or "") == data_date]
        same_source = [d for d in same_task_day
                       if str(d.get("machine") or "") == machine]

        # 本机自己正在跑这个任务，且当天已有本机数据：不让远端覆盖。
        if task in self.local_task_keys() and self.dataset_local_day(task, data_date):
            raise DatasetError(
                "本机任务 %s 在 %s 已有当天数据；拒绝远端覆盖" % (task, data_date),
                code="local_day_exists", status=409)

        if same_source:
            if any(str(d.get("content_sha256") or "") == rec["content_sha256"]
                   for d in same_source):
                return {
                    "ok": True, "skipped": True, "reason": "duplicate",
                    "task": task, "dataset": rec["dataset"],
                    "data_date": data_date, "machine": machine,
                    "message": "同一来源机器同一天同内容，已跳过一次",
                }
            raise DatasetError(
                "来源机器 %s 的任务 %s 在 %s 已有不同内容的数据；"
                "不静默覆盖" % (machine, task, data_date),
                code="same_origin_day_conflict", status=409)

        # 同一任务的同名数据（不同机器）分别落在各 origin 下，互不覆盖；
        # 本机自己写的任务才会触发上面的 local_day_exists。
        base = snapshot_base(machine, task, rec["dataset"], data_date)
        received_at = now_iso()
        display = rec["display"]
        row = {
            "schema": rec["schema"],
            "machine": machine,
            "task": task,
            "dataset": rec["dataset"],
            "data_date": data_date,
            "columns": rec["columns"],
            "rows": rec["rows"],
            "column_count": rec["column_count"],
            "row_count": rec["row_count"],
            "truncated_cols": rec["truncated_cols"],
            "truncated_rows": rec["truncated_rows"],
            "caption": rec["caption"],
            "note": rec["note"],
            "title": rec["title"],
            "meta": rec["meta"],
            "source": rec["source"],
            "retention_days": rec["retention_days"],
            "content_sha256": rec["content_sha256"],
            "received_at": received_at,
            "expires_at": expires_at_iso(rec["expires_at_ts"]),
            "expires_at_ts": rec["expires_at_ts"],
            "display": display,
        }
        key, stored = self._put_doc(self.NS_DATASET, base, row, origin=machine)

        panel_result = None
        if display.get("enabled", True):
            table_data = {
                "columns": rec["columns"],
                "rows": rec["rows"],
                "caption": rec["caption"] or rec["title"],
                "note": rec["note"],
            }
            if rec["truncated_rows"]:
                table_data["truncated_rows"] = rec["truncated_rows"]
            if rec["truncated_cols"]:
                table_data["truncated_cols"] = rec["truncated_cols"]
            panel_meta = {
                "section": display.get("section") or "physical",
                "subtab": True,
                "sync_mode": "dataset",
                "task": task,
                "dataset": rec["dataset"],
                "data_date": data_date,
                "received_at": received_at,
                "expires_at": stored.get("expires_at"),
                "expires_at_ts": stored.get("expires_at_ts"),
                "snapshot": base,
                "machine": machine,
                "source": rec["source"],
            }
            msg = Message(
                tab_id=display["tab"],
                tab_title=display["tab_title"],
                mode="upsert",
                order=display["order"],
                server_id=machine,
                machine=machine,
                visibility=display["visibility"],
                meta={"section": display.get("section") or "physical",
                      "dataset_sync": True},
                panels=[Panel(
                    id=display["panel"],
                    label_id=display["tab"],
                    title=display["title"],
                    kind="table",
                    order=display["panel_order"],
                    data=table_data,
                    server_id=machine,
                    machine=machine,
                    meta=panel_meta,
                )],
            )
            panel_result = self.write_message(msg)

        public = dataset_public(stored, include_rows=False)
        return {
            "ok": True,
            "stored": True,
            "task": task,
            "dataset": rec["dataset"],
            "data_date": data_date,
            "machine": machine,
            "snapshot": public,
            "display": panel_result,
        }

    def list_datasets(self, *, task: str = "", dataset: str = "",
                      machine: str = "", data_date: str = "",
                      include_rows: bool = False) -> List[Dict[str, Any]]:
        from .dataset_sync import dataset_public, is_expired
        out: List[Dict[str, Any]] = []
        for doc in self.storage.list(self.NS_DATASET):
            if is_expired(doc):
                continue
            if task and str(doc.get("task") or "") != str(task):
                continue
            if dataset and str(doc.get("dataset") or "") != str(dataset):
                continue
            if machine and str(doc.get("machine") or "") != str(machine):
                continue
            if data_date and str(doc.get("data_date") or "") != str(data_date):
                continue
            out.append(dataset_public(doc, include_rows=include_rows))
        out.sort(key=lambda d: (str(d.get("task") or ""),
                                str(d.get("dataset") or ""),
                                str(d.get("data_date") or ""),
                                str(d.get("machine") or "")))
        return out

    def get_dataset(self, task: str, dataset: str, *, machine: str = "",
                    data_date: str = "", include_rows: bool = True) -> Optional[Dict[str, Any]]:
        from .dataset_sync import dataset_public, is_expired
        candidates = []
        for doc in self.storage.list(self.NS_DATASET):
            if is_expired(doc):
                continue
            if (str(doc.get("task") or "") != str(task)
                    or str(doc.get("dataset") or "") != str(dataset)):
                continue
            if machine and str(doc.get("machine") or "") != str(machine):
                continue
            if data_date and str(doc.get("data_date") or "") != str(data_date):
                continue
            candidates.append(doc)
        if not candidates:
            return None
        candidates.sort(key=lambda d: (str(d.get("data_date") or ""),
                                       str(d.get("received_at") or "")),
                        reverse=True)
        return dataset_public(candidates[0], include_rows=include_rows)

    def purge_datasets(self, now: Optional[float] = None) -> Dict[str, Any]:
        """清掉展示层里过期的 dataset 快照，以及对应的 table 窗口。"""
        from .dataset_sync import is_expired
        ref = time.time() if now is None else float(now)
        removed = 0
        panels = 0
        for doc in list(self.storage.list(self.NS_DATASET)):
            if not is_expired(doc, ref):
                continue
            base = str(doc.get("key") or "")
            origin = self.origin_of(doc)
            try:
                if self.storage.delete(self.NS_DATASET,
                                       self._scoped_key(base, origin)):
                    removed += 1
            except Exception:                                  # noqa: BLE001
                continue
            if not base:
                continue
            for panel in list(self.storage.list(self.NS_PANEL)):
                meta = _as_dict(panel.get("meta"))
                if meta.get("sync_mode") != "dataset":
                    continue
                if str(meta.get("snapshot") or "") != base:
                    continue
                try:
                    if self._delete_with_tombstone(
                            self.NS_PANEL, panel, "panel",
                            "%s/%s" % (panel.get("label_id") or "",
                                       panel.get("id") or ""),
                            tab=panel.get("label_id") or "",
                            panel=panel.get("id") or "",
                            reason="dataset_retention"):
                        panels += 1
                except Exception:                              # noqa: BLE001
                    continue
        out: Dict[str, Any] = {"datasets": removed, "panels": panels}
        vac = getattr(self.storage, "vacuum", None)
        if (removed or panels) and callable(vac):
            try:
                out["vacuum"] = vac()
            except Exception as e:                             # noqa: BLE001
                out["vacuum"] = {"ok": False, "error": str(e)[:120]}
        return out

    # ── 同步 ──
    def _is_local_doc(self, doc: Dict[str, Any]) -> bool:
        """本机自己的文档：server_id 为空（全局标签）或本机，且 machine 为空或本机。

        ``put_bundle``/``register_label`` 建的大多是全局标签（``server_id=""``），
        只按 ``server_id == self.server_id`` 过滤会把它们漏掉，客户端在主站上就
        只剩窗口没有标签。外部机器同步进来的文档 server_id 已改成来源机器，
        不会被本机再转推出去。
        """
        origin = self.origin_of(doc)
        if origin:
            return origin == self.machine
        sid = str(doc.get("server_id") or "")
        if sid not in ("", self.server_id):
            return False
        machine = str(doc.get("machine") or "")
        return machine in ("", self.machine)

    def sync_bundle(self) -> Dict[str, Any]:
        labels = [d for d in self.storage.list(self.NS_LABEL)
                  if self._is_local_doc(d)]
        panels = [d for d in self.storage.list(self.NS_PANEL)
                  if self._is_local_doc(d)]
        facts = [d for d in self.storage.list(self.NS_FACT)
                 if self._is_local_doc(d)]
        return {
            "server": {"id": self.server_id, "role": self.role,
                       "machine": self.machine, "title": self.title,
                       "url": self.upstream},
            "labels": labels,
            "panels": panels,
            "facts": facts[-5000:],
            "tombstones": self._local_tombstones(),
            "sent_at": now_iso(),
        }

    def _pages_digest(self, bundle: Dict[str, Any]) -> str:
        """页面结构的指纹：collect 每次都会刷新 updated_at，比较时必须排除它，
        否则每轮都会把一模一样的标签/窗口重推一遍。"""
        def slim(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
            out = []
            for d in rows:
                row = {k: v for k, v in d.items()
                       if k not in ("updated_at", "seq")}
                out.append(row)
            out.sort(key=lambda d: str(d.get("id") or ""))
            return out
        raw = {"labels": slim(bundle.get("labels") or []),
               "panels": slim(bundle.get("panels") or []),
               "tombstones": slim(bundle.get("tombstones") or [])}
        return hashlib.sha1(json.dumps(raw, sort_keys=True, ensure_ascii=False,
                                       default=str).encode("utf-8")).hexdigest()

    def sync_pages_once(self, *, force: bool = False) -> Dict[str, Any]:
        """把标签/窗口（页面结构）推给主 Server；结构和内容都没变就跳过。

        ``sync_bundles_once`` 只推 zip 文件，主站收不到新标签/窗口；客户端
        定时跑 ``sync_worker`` 时必须补这一步，页面才会真的出现在主站上。
        """
        if not self.client:
            return {"ok": False, "skipped": "no upstream", "failed": 0,
                    "labels": 0, "panels": 0}
        bundle = self.sync_bundle()
        digest = self._pages_digest(bundle)
        if not force and digest == getattr(self, "_pages_synced_digest", ""):
            return {"ok": True, "skipped": "unchanged", "failed": 0,
                    "labels": len(bundle["labels"]),
                    "panels": len(bundle["panels"])}
        try:
            got = self.client.sync_bundle_sync(bundle)
        except Exception as e:                                    # noqa: BLE001
            return {"ok": False, "failed": 1,
                    "error": "%s: %s" % (type(e).__name__, str(e)[:200]),
                    "labels": len(bundle["labels"]),
                    "panels": len(bundle["panels"])}
        if got.get("ok"):
            self._pages_synced_digest = digest
        return {"ok": bool(got.get("ok")), "failed": 0 if got.get("ok") else 1,
                "labels": len(bundle["labels"]),
                "panels": len(bundle["panels"]), "resp": got}

    def sync_once(self) -> Dict[str, Any]:
        if not self.client:
            return {"ok": False, "skipped": "no upstream"}
        try:
            # 先把网页包/图片推上去，再推 panels：主 Server 收到 panel 时
            # /files/bundles/... 已经能取到，非本机的 tab 页不会裂
            out: Dict[str, Any] = {"ok": True}
            if self.sync_mode in ("push", "both"):
                bundles = self.sync_bundles_once()
                images = self.sync_images_once()
                pages = self.sync_pages_once(force=True)
                out.update(bundles=bundles, images=images, pages=pages)
                out["ok"] = (bool(images.get("ok")) and bool(bundles.get("ok"))
                             and bool(pages.get("ok")))
            if self.sync_mode in ("pull", "both"):
                pulls = [self.pull_once(o) for o in (self.pull_origins or [])]
                out["pulls"] = pulls
                out["ok"] = bool(out["ok"]) and all(p.get("ok") for p in pulls)
            return out
        except Exception as e:                                    # noqa: BLE001
            return {"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:200])}

    def machines(self, date: str = "") -> Dict[str, Any]:
        """机器名管理：每台机器上有多少 tab/panel/事实、同步状态如何。

        机器名只用于管理，渲染层不会输出它。
        """
        agg: Dict[str, Dict[str, Any]] = {}

        def touch(name: Any, field: str, updated: str = "") -> None:
            key = str(name or self.machine)
            row = agg.setdefault(key, {"machine": key, "tabs": 0, "panels": 0,
                                       "facts": 0, "last_seen": ""})
            row[field] += 1
            if updated and str(updated) > row["last_seen"]:
                row["last_seen"] = str(updated)

        for d in self.storage.list(self.NS_LABEL):
            touch(d.get("machine") or d.get("server_id"), "tabs", d.get("updated_at"))
        for d in self.storage.list(self.NS_PANEL):
            touch(d.get("machine") or d.get("server_id"), "panels", d.get("updated_at"))
        for d in self.storage.list(self.NS_FACT):
            touch(d.get("machine") or d.get("server_id"), "facts", d.get("updated_at"))
        for name, row in agg.items():
            st = self.sync_status(date=date, machine=name)
            row.update({"synced": st["synced"], "pending": st["pending"],
                        "failed": st["failed"], "all_synced": st["all_synced"]})
        return {"total": len(agg),
                "machines": [agg[k] for k in sorted(agg)]}

    # ── 同步账本：当天到底同步到 Server 没有 ──
    def sync_status(self, *, date: str = "", domain: str = "",
                    status: str = "", server: str = "", machine: str = "") -> Dict[str, Any]:
        got = self.ledger.entries(server=server or self.server_id, domain=domain,
                                  date=date, status=status, machine=machine)
        counts = {s: 0 for s in ("pending", "synced", "failed", "skipped")}
        for e in got:
            counts[e.status] = counts.get(e.status, 0) + 1
        return {
            "server": server or self.server_id,
            "date": date,
            "domain": domain,
            "total": len(got),
            "pending": counts["pending"],
            "synced": counts["synced"],
            "failed": counts["failed"],
            "skipped": counts["skipped"],
            "all_synced": bool(got) and all(e.synced for e in got),
            "entries": [e.to_doc() for e in got],
        }

    @staticmethod
    def _payload_rows(facts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [{"date": f.get("date"), "metric": f.get("metric"),
                 "entity": f.get("entity"), "value_num": f.get("value_num"),
                 "value_text": f.get("value_text"),
                 "quality": f.get("quality") or "ok"} for f in facts or []]

    def sync_pending(self, *, date: str = "", domain: str = "",
                     limit: int = 50, force: bool = False,
                     machine: str = "") -> Dict[str, Any]:
        """把 pending/failed 的账本条目补推到主 Server / 额外目标。

        - 成功 → ``synced``；失败 → ``failed`` + attempts+1，等下一轮
        - 没配目标 → 保持 pending，返回 ``skipped="no target"``（不伪造成功）
        """
        entries = self.ledger.entries(server=self.server_id, date=date, domain=domain,
                                      machine=machine)
        # 当天每个 domain 已经成功推过几次：决定「还能不能再推」
        ok_by_domain: Dict[str, int] = {}
        for e in entries:
            ok_by_domain[e.domain] = ok_by_domain.get(e.domain, 0) + int(e.ok_count or 0)
        todo: List[LedgerEntry] = []
        quota: Dict[str, str] = {}
        for e in entries:
            if e.status not in ("pending", "failed"):
                continue
            if force:
                todo.append(e)
                continue
            allowed, why = self.sync_policy.allow(ok_by_domain.get(e.domain, 0), e.attempts)
            if allowed:
                todo.append(e)
                continue
            quota[e.domain] = why
            if why == "daily_limit":
                # 今天已经成功够次数了：标 skipped，不再占用尝试次数
                self.ledger.skip(e.domain, e.date, e.target, reason=why,
                                 machine=e.machine)
                # 静默停更比报错更糟：配额用尽要出声，每任务每天一条
                self._alert_sync_quota(e.domain, e.date, ok_by_domain.get(e.domain, 0))
        todo.sort(key=lambda e: (e.status != "pending", e.date, e.domain))
        todo = todo[:max(1, limit)]
        if not todo:
            return {"ok": True, "synced": 0, "failed": 0, "pending": 0,
                    "skipped": ("daily_limit" if quota else "nothing to sync"),
                    "quota": quota, "today_ok": ok_by_domain}
        has_target = bool(self.client) or any(
            t.enabled and t.url for t in self.sync_targets if t.name != "main")
        if not has_target:
            return {"ok": True, "skipped": "no target", "synced": 0, "failed": 0,
                    "pending": len(todo)}

        synced = failed = 0
        results: List[Dict[str, Any]] = []
        for e in todo:
            if e.target == "main":
                if not self.client:
                    results.append({"domain": e.domain, "date": e.date,
                                    "target": "main", "ok": False,
                                    "error": "no upstream"})
                    continue
                facts = self.facts(domain=e.domain, date=e.date,
                                   server=self.server_id, limit=5000,
                                   machine=e.machine)
                got = self.client.sync_bundle_sync({
                    "server": {"id": self.server_id, "role": self.role,
                               "title": self.title, "url": self.upstream},
                    "facts": facts, "sent_at": now_iso()})
                ok = bool(got.get("ok"))
                err = "" if ok else str(got.get("error") or got.get("detail") or "")[:300]
            else:
                target = next((t for t in self.sync_targets if t.name == e.target), None)
                if not target or not target.url:
                    self.ledger.mark_failed(e.domain, e.date, e.target,
                                            error="target url empty", rows=e.rows,
                                            machine=e.machine)
                    failed += 1
                    results.append({"domain": e.domain, "date": e.date,
                                    "target": e.target, "ok": False,
                                    "error": "target url empty"})
                    continue
                facts = self.facts(domain=e.domain, date=e.date,
                                   server=self.server_id, limit=5000,
                                   machine=e.machine)
                client = DashboardClient(target.url, target.token or self.token,
                                         timeout=self.sync_timeout,
                                         server_id=self.server_id)
                got = client.publish_sync({"domain": e.domain,
                                           "source": "async-dashboard",
                                           "server": self.server_id,
                                           "rows": self._payload_rows(facts)})
                ok = bool(got.get("ok"))
                err = "" if ok else str(got.get("error") or got.get("detail") or "")[:300]
            if ok:
                self.ledger.mark_synced(e.domain, e.date, e.target,
                                        detail="pushed", rows=e.rows,
                                        machine=e.machine)
                synced += 1
            else:
                self.ledger.mark_failed(e.domain, e.date, e.target,
                                        error=err or "unknown", rows=e.rows,
                                        machine=e.machine)
                failed += 1
            results.append({"domain": e.domain, "date": e.date,
                            "target": e.target, "ok": ok, "error": err})
        after = self.sync_status(date=date, domain=domain)
        return {"ok": failed == 0, "synced": synced, "failed": failed,
                "pending": after["pending"], "results": results}

    def task(self, key: str, date: str = "", targets=None) -> DistributedTask:
        """封装一个「写库 + 同步」的分布式 Task。"""
        return DistributedTask(self, key, date, targets)

    def sync_worker(self, interval: float = 60.0, once: bool = False,
                    date: str = "", images: bool = True,
                    images_after_pages: bool = True) -> Dict[str, Any]:
        """常驻补同步：**网页和数据先上，图片最后**。

        「先让人那头展示出来，图片不着急」落到顺序上就是：

            1. 到期重试队列（同批里 bundle 排在 image 前面）
            2. 网页包（zip / 单 HTML / Blob）—— 页面能打开靠它
            3. 标签/窗口结构 —— 新任务页没有这一步就只传到文件、主站看不到入口
            4. 事实行账本（数据）
            5. 图片 —— 默认放到最后；这一轮页面或数据还有失败就先不推图片，
               下一轮再补（``images_after_pages=False`` 取消这个让路）

        失败不放弃：当天还没成功过的任务会按退避尽快重试（可能正忙、可能超时），
        成功次数用满 ``sync_policy.daily_limit`` 之后才停手。服务端回 429（正在写
        文件）时，按它给的 ``retry_after`` 退，不硬撞。
        """
        while True:
            # 1) 到期的重试队列（服务端忙时排进来的 bundle / 图片，bundle 优先）
            retries = self.process_retries()
            # 2) 网页包先上：不打账本，每轮补推本机产出（同一 sha 自动跳过）
            bundles = self.sync_bundles_once()
            # 3) 页面结构：标签/窗口有变化才推，主站才能看到新任务的入口
            pages = self.sync_pages_once()
            # 4) 数据随后：事实行按账本补推
            got = dict(self.sync_pending(date=date, force=False))
            # 5) 图片最后：页面/数据没推完时这一轮先不推图
            pages_left = (int(bundles.get("failed") or 0)
                          + int(pages.get("failed") or 0)
                          + int(got.get("failed") or 0))
            if not images:
                images_got = {"ok": True, "skipped": "images_off", "pushed": 0,
                              "failed": 0, "skipped_count": 0, "results": []}
            elif images_after_pages and pages_left:
                images_got = {"ok": True, "skipped": "pages_pending", "pushed": 0,
                              "failed": 0, "skipped_count": 0, "results": []}
            else:
                images_got = self.sync_images_once()
            got["bundles"] = bundles
            got["pages"] = pages
            got["images"] = images_got
            got["retries"] = retries
            got["order"] = ["retries", "bundles", "pages", "data", "images"]
            if once:
                return got
            # 还有失败的就按退避快重试；全推成功了就按 interval 慢轮询
            failed = pages_left + int(images_got.get("failed") or 0)
            wait = self.sync_policy.delay(failed) if failed else float(interval)
            wait = max(1.0, min(float(interval), wait))
            if images_got.get("busy") or bundles.get("busy"):
                wait = max(wait, float(images_got.get("retry_after")
                                       or bundles.get("retry_after") or 60))
            elif self.retries.stats().get("pending"):
                soon = self.retries.next_wait()
                wait = min(wait, soon) if soon else wait
            try:
                time.sleep(max(1.0, wait))
            except KeyboardInterrupt:
                return got

    # ── 合并 / 墓碑 / pull ──
    _KIND_NS = {"label": "labels", "panel": "panels", "fact": "facts",
                "image": "images", "bundle": "bundles"}

    def _merge_doc(self, kind: str, base: str, row: Dict[str, Any],
                   origin: str, seq: Optional[int] = None) -> bool:
        """按 seq 合并一条外来文档：旧 seq 不覆盖新 seq，墓碑大的也不再复活。"""
        ns = self._KIND_NS.get(kind)
        if not ns:
            return False
        seq = int(seq if seq is not None else (row.get("seq") or 0))
        if seq <= 0:                       # 老客户端不带 seq：主站补一条本 origin 的
            seq = self._next_seq(origin)
        tomb = self.storage.get(self.NS_TOMB,
                                "%s/%s/%s" % (origin, kind, base)) or {}
        if tomb and int(tomb.get("seq") or 0) >= seq:
            return False
        existing = self.storage.get(ns, self._scoped_key(base, origin))
        legacy = None
        if origin != self.machine:
            # 升级前的外机文档是无前缀 key（没有 origin/seq/key）。不清理就会
            # 和新 scoped 文档并存：页面出现两份、墓碑也只删得掉新的（issue #48）。
            cand = self.storage.get(ns, base)
            if cand and self.origin_of(cand) == origin:
                legacy = cand
                if not existing:
                    existing = cand
        if not existing:
            existing = self._find_doc(ns, lambda d: self.origin_of(d) == origin
                                      and str(d.get("key") or "") == str(base))
        if existing and int(existing.get("seq") or 0) > seq:
            return False
        out = dict(row)
        out["origin"] = origin
        out["seq"] = seq
        out["key"] = str(base)
        if legacy is not None and int(legacy.get("seq") or 0) <= seq:
            self.storage.delete(ns, base)
        self.storage.put(ns, self._scoped_key(base, origin), out)
        return True

    def _apply_tombstone(self, raw: Dict[str, Any]) -> bool:
        """落墓碑，并按 seq 删除本机对应文档；返回是否真的删了东西。"""
        if not isinstance(raw, dict):
            return False
        kind = str(raw.get("kind") or "")
        base = str(raw.get("key") or "")
        origin = str(raw.get("origin") or "")
        if origin and not _ORIGIN_RE.match(origin):
            return False
        if not (kind in self._KIND_NS and base and origin):
            return False
        seq = int(raw.get("seq") or 0)
        old = self.storage.get(self.NS_TOMB, "%s/%s/%s" % (origin, kind, base)) or {}
        if int(old.get("seq") or 0) > seq:
            return False
        self.storage.put(self.NS_TOMB, "%s/%s/%s" % (origin, kind, base),
                         dict(raw, kind=kind, key=base, origin=origin, seq=seq))
        ns = self._KIND_NS[kind]
        # 老的无前缀 key 也要能删：升级前的外机文档没 origin 前缀（issue #48）。
        keys = [self._scoped_key(base, origin)]
        if base not in keys:
            keys.append(base)
        deleted = False
        for key in keys:
            doc = self.storage.get(ns, key)
            if (doc and self.origin_of(doc) == origin
                    and int(doc.get("seq") or 0) <= seq):
                deleted = bool(self.storage.delete(ns, key)) or deleted
        return deleted

    def ingest_sync(self, payload: Dict[str, Any], server: str,
                    pulled: bool = False) -> Dict[str, Any]:
        """接收一包同步数据（push 或 pull 共用）：按 origin + seq 合并，应用墓碑。"""
        payload = dict(payload or {})
        server = as_id(server, fallback="distributed")
        # 认证身份是唯一可信的归属：push 时 rows 里的 origin/machine 一律覆盖，
        # 避免 A 的密钥写 origin=B（issue #49）；pull 时 server 就是被拉的 origin。
        auth = str(server)
        srv = payload.get("server") if isinstance(payload.get("server"), dict) else {}
        machine = str(srv.get("machine") or "") or auth
        counts = {"labels": 0, "panels": 0, "facts": 0, "messages": 0,
                  "tombstones": 0, "stale": 0}
        groups: Dict[tuple, int] = {}
        self.touch_server(srv or {"id": server})

        for raw in payload.get("labels") or []:
            if not isinstance(raw, dict):
                continue
            lab = Label(**{k: raw[k] for k in raw if k in Label.__dataclass_fields__})
            lab.server_id = auth
            lab.machine = lab.machine or auth
            origin = auth
            if self._merge_doc("label", lab.id, lab.to_row(), origin,
                               raw.get("seq")):
                counts["labels"] += 1
            else:
                counts["stale"] += 1
        for raw in payload.get("panels") or []:
            if not isinstance(raw, dict):
                continue
            p = Panel(**{k: raw[k] for k in raw if k in Panel.__dataclass_fields__})
            p.server_id = auth
            p.machine = p.machine or auth
            origin = auth
            base = "%s/%s" % (p.label_id, p.id)
            ok = self._merge_doc("panel", base, p.to_row(), origin, raw.get("seq"))
            counts["panels" if ok else "stale"] += 1
        for raw in payload.get("messages") or []:
            msg = Message.from_dict(raw)
            if msg.tab_id:
                msg.server_id = auth
                msg.machine = auth
                self.write_message(msg)
                counts["messages"] += 1
        for raw in payload.get("facts") or []:
            if not isinstance(raw, dict):
                continue
            f = Fact(**{k: raw[k] for k in raw if k in Fact.__dataclass_fields__}).clean()
            if f is None:
                continue
            f.server_id = auth
            f.machine = f.machine or auth
            origin = auth
            base = "/".join((f.date, f.domain, f.entity, f.metric))
            ok = self._merge_doc("fact", base, f.to_row(), origin, raw.get("seq"))
            counts["facts" if ok else "stale"] += 1
            if ok:
                groups[(f.domain, f.date)] = groups.get((f.domain, f.date), 0) + 1
        for raw in payload.get("images") or []:
            if isinstance(raw, dict) and raw.get("tab") and raw.get("name"):
                base = "%s/%s" % (raw.get("tab"), raw.get("name"))
                origin = auth
                raw = dict(raw, origin=auth)
                raw.setdefault("machine", auth)
                if self._merge_doc("image", base, raw, origin, raw.get("seq")):
                    counts["images"] = counts.get("images", 0) + 1
        for raw in payload.get("bundles") or []:
            if isinstance(raw, dict) and raw.get("tab") is not None:
                base = str(raw.get("key") or "").strip("/") or (
                    "%s/%s" % (raw.get("tab"), raw.get("key2"))
                    if raw.get("key2") else str(raw.get("tab")))
                origin = auth
                raw = dict(raw, origin=auth)
                raw.setdefault("machine", auth)
                if self._merge_doc("bundle", base, raw, origin, raw.get("seq")):
                    counts["bundles"] = counts.get("bundles", 0) + 1
        for raw in payload.get("tombstones") or []:
            if isinstance(raw, dict):
                raw = dict(raw, origin=auth)
            if self._apply_tombstone(raw):
                counts["tombstones"] += 1
        if not pulled:
            for (domain, date), n in groups.items():
                self.ledger.mark_synced(domain, date, "main",
                                        detail="received from %s" % server,
                                        rows=n, server=server, machine=machine)
        return counts

    def pull_once(self, origin: str = "", limit: int = PULL_LIMIT,
                  max_pages: int = 20) -> Dict[str, Any]:
        """从上游按 ``seq`` 增量拉某个 origin 的变更并合并；游标落本机存储。"""
        if not self.client:
            return {"ok": False, "skipped": "no upstream", "pulled": 0}
        if self.sync_mode not in ("pull", "both"):
            return {"ok": False, "skipped": "sync_mode=%s" % self.sync_mode}
        # pull_once 是同步方法（sync_once/sync_worker 都在同步上下文里调），
        # 必须用同步版请求；直接调 DashboardClient.pull_changes（async def）
        # 拿到的是 coroutine，后面 .get() 会 AttributeError，整条 pull 方向
        # 每轮都失败、还被 sync_once 的 try/except 吞成 "ok: False"。
        fetch = getattr(self.client, "pull_changes_sync", None)
        if not fetch:
            return {"ok": False, "error": "client 缺少 pull_changes_sync"
                    "（pull_once 是同步调用，不能直接 await async 请求）"}
        origin = str(origin or (self.pull_origins[0] if self.pull_origins
                                else self.machine))
        cursor_key = "pull_cursor/%s" % origin
        since = int((self.storage.get(self.NS_META, cursor_key) or {}).get("seq") or 0)
        total = 0
        pages = 0
        blob_fetched = 0
        blob_failed = 0
        channel = ""
        # 跨页共享的 sha → 字节缓存：同一份内容分布在两页时也只请求一次（#55）
        cache: Dict[str, bytes] = {}
        # 本轮已失败的 sha 也跨页/跨引用共享：一个 sha 失败后本轮不再重试，
        # 也不重复累加 attempts——否则同 sha 多引用会把重试预算一轮烧光。
        bad: Set[str] = set()
        with self._pull_lock:
            # 先把上一轮没取到、且已到重试时间的 blob 补一遍（issue #55）。
            # 不补的话「结构早到、文件后到」会永远缺那几个文件。
            due = self._due_pending(origin)
            if due:
                retried = self._fetch_blobs(origin, due, cache, bad)
                blob_fetched += int(retried.get("fetched") or 0)
                blob_failed += len(retried.get("failed") or [])
                channel = str(retried.get("channel") or channel)
            while pages < max(1, int(max_pages)):
                got = fetch(origin, since, limit)
                if not got.get("ok"):
                    return {"ok": False, "origin": origin, "since": since,
                            "pulled": total, "error": got.get("error")
                            or got.get("detail") or "pull failed", "last": got}
                payload = {"server": {"id": origin, "machine": origin},
                           "labels": got.get("labels") or [],
                           "panels": got.get("panels") or [],
                           "facts": got.get("facts") or [],
                           "images": got.get("images") or [],
                           "bundles": got.get("bundles") or [],
                           "tombstones": got.get("tombstones") or []}
                self.ingest_sync(payload, origin, pulled=True)
                total += int(got.get("count") or 0)
                pages += 1
                cursor = int(got.get("cursor") or since)
                # 结构到了还得把本体拿下来（issue #53）。拿不到的进 pending 表并
                # 标 degraded，但**照常推进游标**：一个坏文件不能把整条 pull 方向
                # 停摆（issue #55 的 head-of-line blocking）。
                files = self._pull_blobs(origin, got, cache, bad)
                blob_fetched += int(files.get("fetched") or 0)
                blob_failed += len(files.get("failed") or [])
                channel = str(files.get("channel") or channel)
                since = cursor
                self.storage.put(self.NS_META, cursor_key,
                                 {"origin": origin, "seq": since,
                                  "updated_at": now_iso()})
                if not got.get("has_more"):
                    break
        pending = self.pending_blobs(origin)
        out = {"ok": True, "origin": origin, "cursor": since,
               "pulled": total, "pages": pages,
               "blobs": {"fetched": blob_fetched, "failed": blob_failed},
               "degraded": bool(blob_failed or pending),
               "pending": {"count": len(pending),
                           "degraded": sum(1 for p in pending
                                           if p.get("degraded"))}}
        if channel:
            out["blob_channel"] = channel
        return out

    def _missing_blobs(self, origin: str,
                       page: Dict[str, Any]) -> List[Dict[str, Any]]:
        """这一页里「元数据到了、本体还没有」的行（issue #53）。

        墓碑已经删掉的文档不在库里，自然不会被列进来——所以「删了的不拉」
        不用额外判断。
        """
        out: List[Dict[str, Any]] = []
        for raw in page.get("bundles") or []:
            if not isinstance(raw, dict):
                continue
            tab = str(raw.get("tab") or "")
            key2 = str(raw.get("key2") or "")
            sha = str(raw.get("sha256") or "").lower()
            if not tab or not sha:
                continue
            doc = (self.storage.get(self.NS_BUNDLE,
                                     self.bundles._doc_key(tab, key2, origin))
                   or self.storage.get(self.NS_BUNDLE,
                                       self.bundles._doc_key(tab, key2)))
            if not doc or str(doc.get("sha256") or "").lower() != sha:
                continue
            if doc.get("zip_b64"):         # 本机自己产出的，本来就有本体
                continue
            # 按「磁盘上是哪一版」判断，而不是「入口文件在不在」：新版本换了
            # 内容时旧目录还在，只看文件存在会误判成已同步（issue #55）。
            if self.bundles.extracted_sha(tab, key2, origin) == sha:
                continue
            out.append({"kind": "bundle", "tab": tab, "key2": key2, "sha": sha})
        for raw in page.get("images") or []:
            if not isinstance(raw, dict):
                continue
            tab = str(raw.get("tab") or "")
            name = str(raw.get("name") or "")
            sha = str(raw.get("sha256") or "").lower()
            if not tab or not name or not sha:
                continue
            doc = (self.storage.get(self.NS_IMAGE,
                                     self.bundles._doc_key(tab, name, origin))
                   or self.storage.get(self.NS_IMAGE,
                                       self.bundles._doc_key(tab, name)))
            if not doc or str(doc.get("sha256") or "").lower() != sha:
                continue
            data = self.bundles.image_data(tab, name, origin=origin)
            if data and hashlib.sha256(data).hexdigest() == sha:
                continue
            out.append({"kind": "image", "tab": tab, "name": name, "sha": sha})
        return out

    def _adopt_blob(self, item: Dict[str, Any], data: bytes,
                    origin: str) -> bool:
        if item.get("kind") == "bundle":
            return self.bundles.adopt_bundle(item["tab"], item.get("key2") or "",
                                             data, origin=origin)
        return self.bundles.adopt_image(item["tab"], item["name"], data,
                                        origin=origin)

    def _blob_doc(self, item: Dict[str, Any],
                  origin: str) -> Optional[Dict[str, Any]]:
        """这个 blob 现在的元数据行（没有返回 ``None``）。

        pending 里的 ``sha`` 是记账时的版本；重试前必须再看一眼当前行：
        行被墓碑删了、或已经被新版本替换，都不该再补旧字节（#56 收尾）。
        """
        tab = str(item.get("tab") or "")
        if item.get("kind") == "bundle":
            ns = self.NS_BUNDLE
            key2 = str(item.get("key2") or "")
            keys = (self.bundles._doc_key(tab, key2, origin),
                    self.bundles._doc_key(tab, key2))
        else:
            ns = self.NS_IMAGE
            name = str(item.get("name") or "")
            keys = (self.bundles._doc_key(tab, name, origin),
                    self.bundles._doc_key(tab, name))
        for key in dict.fromkeys(keys):
            doc = self.storage.get(ns, key)
            if doc:
                return doc
        return None

    def _blob_doc_gone(self, item: Dict[str, Any], origin: str) -> bool:
        """这个 blob 对应的元数据行还在不在（被墓碑删掉的不再值得重试）。"""
        return self._blob_doc(item, origin) is None

    def _fetch_blobs(self, origin: str, items: List[Dict[str, Any]],
                     cache: Dict[str, bytes],
                     bad: Optional[Set[str]] = None) -> Dict[str, Any]:
        """按 sha256 取本体并落盘；失败进 pending 表，不再掐断整轮 pull（#56）。

        ``cache`` / ``bad`` 由调用方在**整轮** pull 内共享（due retry + 每页）：
        同一个 sha 只请求一次；一个 sha 失败后本轮不再重复请求，也不重复累加
        ``attempts``——否则同 sha 多引用/跨页会把 5 次重试预算一轮烧光。
        """
        if bad is None:
            bad = set()
        fetch = getattr(self.client, "fetch_blob_sync", None)
        reason = ("client 缺少 fetch_blob_sync：对端没有 /api/v1/blobs，"
                  "只能同步结构")
        fetched = 0
        failed: List[Dict[str, Any]] = []
        for item in items:
            sha = str(item.get("sha") or "")
            if not sha:
                continue
            if sha in bad:
                failed.append(dict(item, error="同一 sha 本轮已失败"))
                continue
            # 重试前先看当前元数据行：墓碑删了 / 已被新版本替换的旧 sha，
            # 补回来也只会写旧内容，直接清账跳过（#56 收尾）。
            doc = self._blob_doc(item, origin)
            current = str((doc or {}).get("sha256") or "").lower()
            if doc is None or (current and current != sha):
                self._clear_blob_failure(origin, sha)
                continue
            if not fetch:
                failed.append(dict(item, error=reason))
                bad.add(sha)
                self._mark_blob_failure(item, origin, reason)
                continue
            data = cache.get(sha)
            if data is None:
                got = fetch(sha)
                if not got.get("ok"):
                    err = str(got.get("error") or got.get("detail") or "拉取失败")
                    failed.append(dict(item, error=err))
                    bad.add(sha)
                    self._mark_blob_failure(item, origin, err)
                    continue
                data = got.get("data") or b""
                got_sha = hashlib.sha256(data).hexdigest()
                if got_sha != sha:
                    err = "sha256 不符（截断或串包）"
                    failed.append(dict(item, error=err, got_sha=got_sha))
                    bad.add(sha)
                    self._mark_blob_failure(item, origin, err)
                    continue
                cache[sha] = data
            if not self._adopt_blob(item, data, origin):
                if self._blob_doc_gone(item, origin):
                    self._clear_blob_failure(origin, sha)   # 行已删，别再记着
                    continue
                failed.append(dict(item, error="落盘失败"))
                self._mark_blob_failure(item, origin, "落盘失败")
                continue
            self._clear_blob_failure(origin, sha)
            fetched += 1
        out = {"fetched": fetched, "failed": failed[:20]}
        if not fetch:
            out["channel"] = "unsupported"
            out["error"] = reason
        return out

    def _pull_blobs(self, origin: str, page: Dict[str, Any],
                    cache: Optional[Dict[str, bytes]] = None,
                    bad: Optional[Set[str]] = None) -> Dict[str, Any]:
        """把这一页缺的网页包/图片按 sha256 拉回来（内容寻址，issue #53）。

        ``cache`` / ``bad`` 由 ``pull_once`` 跨页共享：同一个 sha 只请求一次；
        本轮失败过的 sha 也不在后续页重复请求（issue #55）。失败不抛、不掐断，
        交给 ``_fetch_blobs`` 记 pending。
        """
        need = self._missing_blobs(origin, page)
        if not need:
            return {"ok": True, "fetched": 0, "failed": []}
        got = self._fetch_blobs(origin, need,
                                cache if cache is not None else {}, bad)
        got["ok"] = not got.get("failed")
        return got

    # ── pending blob：没取到本体的记账（issue #55）──
    @staticmethod
    def _pend_key(origin: str, sha: str) -> str:
        return "%s/%s" % (origin, sha)

    def pending_blobs(self, origin: str = "") -> List[Dict[str, Any]]:
        """还没取到本体的 blob 清单：``attempts`` / ``next_retry_at`` /
        ``degraded`` 都在里面，运维和 ``/api/v1/state`` 看这里。"""
        out = [dict(d) for d in self.storage.list(self.NS_PENDING)
               if not origin or str(d.get("origin") or "") == origin]
        out.sort(key=lambda d: str(d.get("updated_at") or ""), reverse=True)
        return out

    def _pending_view(self, origin: str = "", limit: int = 20) -> Dict[str, Any]:
        """状态里的 pending 概要：数量、degraded 数、前几条明细（issue #55）。"""
        rows = self.pending_blobs(origin)
        return {"count": len(rows),
                "degraded": sum(1 for r in rows if r.get("degraded")),
                "items": rows[:limit]}

    def _pending_retry_at(self, attempts: int) -> str:
        waits = self.BLOB_BACKOFF
        wait = waits[min(max(int(attempts or 1), 1), len(waits)) - 1]
        return datetime.fromtimestamp(time.time() + wait).astimezone().strftime(
            "%Y-%m-%dT%H:%M:%S%z")

    def _mark_blob_failure(self, item: Dict[str, Any], origin: str,
                           error: str) -> Dict[str, Any]:
        """记一次失败：累加 attempts、排下次重试；到上限标 degraded 不再自动试。"""
        sha = str(item.get("sha") or "")
        key = self._pend_key(origin, sha)
        cur = self.storage.get(self.NS_PENDING, key) or {}
        attempts = int(cur.get("attempts") or 0) + 1
        degraded = attempts >= self.BLOB_MAX_ATTEMPTS
        row = dict(cur)
        row.update({"origin": origin, "sha": sha,
                    "kind": str(item.get("kind") or ""),
                    "tab": str(item.get("tab") or ""),
                    "key2": str(item.get("key2") or ""),
                    "name": str(item.get("name") or ""),
                    "attempts": attempts,
                    "last_error": str(error)[:300],
                    "first_at": cur.get("first_at") or now_iso(),
                    "updated_at": now_iso(), "degraded": degraded,
                    "next_retry_at": ("" if degraded
                                      else self._pending_retry_at(attempts))})
        self.storage.put(self.NS_PENDING, key, row)
        return row

    def _clear_blob_failure(self, origin: str, sha: str) -> None:
        try:
            self.storage.delete(self.NS_PENDING, self._pend_key(origin, sha))
        except Exception:                                      # noqa: BLE001
            pass

    def _due_pending(self, origin: str) -> List[Dict[str, Any]]:
        """到期该补试的 pending；已 degraded 的不再自动试，等人看。"""
        now = time.time()
        out = []
        for doc in self.storage.list(self.NS_PENDING):
            if str(doc.get("origin") or "") != origin:
                continue
            if doc.get("degraded"):
                continue
            nrt = str(doc.get("next_retry_at") or "")
            if nrt and _ts_of(nrt) > now:
                continue
            sha = str(doc.get("sha") or "")
            if not sha:
                continue
            out.append({"kind": str(doc.get("kind") or ""),
                        "tab": str(doc.get("tab") or ""),
                        "key2": str(doc.get("key2") or ""),
                        "name": str(doc.get("name") or ""), "sha": sha})
        return out

    # ── 渲染与服务 ──
    def _locate_panel_file(self, panel: Dict[str, Any]) -> Tuple[str, str]:
        """窗口背后的落盘文件；定位不到返回 ``("", 原因)``。

        ``source`` 统一是 ``/files/bundles/<tab>/[<K2>/]<path>``。老数据可能
        没带 ``meta.panel_key``，所以先按 meta 猜，再按已登记的 K2 逐个试。
        """
        meta = panel.get("meta") or {}
        kind = str(panel.get("kind") or "")
        origin = self.origin_of(panel)
        origin = "" if origin == self.machine else origin
        if kind == "image":
            tab = str(meta.get("image_tab") or meta.get("tab_key") or "")
            name = str(meta.get("image") or "")
            if tab and name:
                full, err = self.bundle_file(tab, name, origin=origin)
                if not err and full:
                    return full, ""
        src = str(panel.get("source") or "")
        prefix = "/files/bundles/"
        if not src.startswith(prefix):
            return "", "没有可定位的站内文件"
        rel = src[len(prefix):]
        tab, _, tail = rel.partition("/")
        if origin and tab == origin:
            tab, _, tail = tail.partition("/")
        if not tab or not tail:
            return "", "路径不合法"
        keys: List[str] = []
        pk = str(meta.get("panel_key") or "")
        if pk:
            keys.append(pk)
        for k2 in self.bundles.keys_of(tab):
            if k2 not in keys:
                keys.append(k2)
        if "" not in keys:
            keys.append("")
        for k2 in keys:
            if k2 and not tail.startswith(k2 + "/"):
                continue
            rel = tail[len(k2) + 1:] if k2 else tail
            full, err = self.bundle_file(tab, rel, k2, origin)
            if not err and full:
                return full, ""
        return "", "文件不存在（可能已过期清理）"

    def panel_displayable(self, panel: Dict[str, Any]) -> bool:
        """这个窗口现在能不能打开；打不开的就不上页面。

        - ``htmlzip``：入口文件必须在，且不是空壳/JSON 错误页；
        - ``image``：图片必须在磁盘上有非空文件；
        - ``html`` / ``markdown``：正文不能是空白；
        - ``iframe``：得有地址；其它类型交给渲染器。
        """
        kind = str(panel.get("kind") or "html")
        content = str(panel.get("content") or "")
        source = str(panel.get("source") or "")
        if kind in ("htmlzip", "image"):
            try:
                full, _err = self._locate_panel_file(panel)
            except BundleError:
                # 旧包的入口页可能是数据文件转储，磁盘丢了想从 zip_b64 恢复时
                # 才抛 BundleError。一个坏窗口不该把整页渲染打成 500。
                return False
            if not full:
                return False
            if kind == "htmlzip":
                ok, _why = html_entry_has_content(full)
                return ok
            try:
                return os.path.getsize(full) > 0
            except OSError:
                return False
        if kind in ("html", "markdown"):
            return bool(content.strip())
        if kind == "iframe":
            return bool(source.strip())
        return True

    def machine_allowed(self, name: Any) -> bool:
        """机器名是否在白名单里（大小写不敏感）；没配白名单时全放行。

        本机自己的名字（``machine`` / ``server_id``）永远放行 —— 否则中心自己
        推的「本机」窗口会被自己挡掉。
        """
        got = str(name or "").strip()
        if not got:
            return True
        if not getattr(self, "allowed_machines", None):
            return True
        low = got.lower()
        allowed = {str(n).strip().lower() for n in self.allowed_machines}
        if low in allowed:
            return True
        own = {str(self.machine or "").strip().lower(),
               str(self.server_id or "").strip().lower()} - {""}
        return low in own

    def displayable_state(self, state: Dict[str, Any]) -> Dict[str, Any]:
        """去掉打不开的窗口；一个标签里全打不开就整条隐藏。

        同时按机器名白名单过滤：不在名单里的机器（例如改名前的旧机器）留下的
        历史窗口不再显示，等它的数据被清掉也行，留着也不碍眼。
        """
        tabs: List[Dict[str, Any]] = []
        for tab in state.get("tabs") or []:
            panels = [p for p in (tab.get("panels") or [])
                      if self.machine_allowed(p.get("machine") or p.get("origin")
                                              or tab.get("machine"))
                      and self.panel_displayable(p)]
            if not panels:
                continue
            row = dict(tab)
            row["panels"] = panels
            tabs.append(row)
        row = dict(state)
        row["tabs"] = tabs
        return row

    def render(self, scope: str = "all") -> str:
        from .render import render_dashboard
        return render_dashboard(self.displayable_state(self.state(scope)),
                                title=self.title)

    def api(self):
        from .api import DashboardAPI
        return DashboardAPI(self, token=self.token, password=self.password)

    # ── 服务型子类钩子（FastAPI 壳 create_app 调用）──
    def ensure_project_schema(self) -> int:
        """把子类声明的项目表建进同一个存储；返回本次应用的迁移数。"""
        project = str(getattr(self, "PROJECT", "") or "")
        if not project:
            return 0
        ensure = getattr(self.storage, "ensure_schema", None)
        if not callable(ensure):
            return 0
        return int(ensure(project, getattr(self, "SCHEMA_SQL", "") or "",
                          getattr(self, "MIGRATIONS", ()) or ()) or 0)

    def handle_ingest(self, payload: Dict[str, Any], *,
                      headers: Optional[Dict[str, str]] = None,
                      remote: str = "") -> Any:
        """子类钩子：处理 ``POST /api/v1/ingest`` 的 JSON。

        返回 dict 会并入 ``{"ok": true, "ts": ...}`` 信封；业务错误直接
        ``raise ApiError(status, code, message)``。默认实现返回 501。
        """
        from .errors import ApiError
        raise ApiError(501, "unavailable",
                       "%s 未实现 ingest" % (self.name,))

    def stats_snapshot(self) -> Dict[str, Any]:
        """子类钩子：``GET /api/v1/stats`` 的内容（可含 items / totals）。"""
        return {}

    def health_extra(self) -> Dict[str, Any]:
        """子类钩子：``GET /api/v1/health`` 的 ``extra`` 字段。"""
        return {}

    def purge_now(self, days: int = 30) -> Dict[str, Any]:
        """子类钩子：``POST /api/v1/purge``。默认清图片 + 到期网页包 + 面板/墓碑。"""
        return {"images": self.purge_images(days=days),
                "bundles": self.purge_bundles(now=None),
                "panels": self.purge_panels(days=days),
                "datasets": self.purge_datasets(),
                "tombstones": self.purge_tombstones()}

    def mount_routes(self, app) -> None:
        """子类钩子：注册项目独有 / 历史兼容路由（在兜底转发之前）。"""
        return None

    def serve(self, sync_every: float = 0) -> None:
        self.bootstrap()
        if self.role == "main" and self.image_retention_days > 0:
            threading.Thread(target=self.image_purge_worker, daemon=True,
                             name="image-purge").start()
        # 网页包/文字面板清理所有角色都跑（不只是 main）
        threading.Thread(target=self.bundle_purge_worker, daemon=True,
                         name="bundle-purge").start()
        threading.Thread(target=self.panel_purge_worker, daemon=True,
                         name="panel-purge").start()
        if sync_every and float(sync_every) > 0:
            threading.Thread(target=self.sync_worker,
                             args=(float(sync_every), False, ""),
                             daemon=True).start()
        run_server(self.host, self.port, self.api().handle)

    async def _image_purge_loop(self, interval: float = PURGE_INTERVAL) -> None:
        """异步版清理：先扫一遍，之后定时扫；异常吞掉不影响服务。"""
        while True:
            try:
                await asyncio.to_thread(self.purge_images)
            except Exception:                                 # noqa: BLE001
                pass
            await asyncio.sleep(max(60.0, float(interval)))

    async def _bundle_purge_loop(self, interval: float = PURGE_INTERVAL) -> None:
        """异步版网页包清理：到期包定时删，异常吞掉不影响服务。"""
        while True:
            try:
                await asyncio.to_thread(self.purge_bundles)
            except Exception:                                 # noqa: BLE001
                pass
            await asyncio.sleep(max(60.0, float(interval)))

    async def _panel_purge_loop(self, interval: float = PURGE_INTERVAL) -> None:
        """异步版文字面板 + 墓碑清理：定时扫，异常吞掉不影响服务。"""
        while True:
            try:
                if self.panel_retention_days > 0:
                    await asyncio.to_thread(self.purge_panels)
                await asyncio.to_thread(self.purge_tombstones)
                await asyncio.to_thread(self.purge_datasets)
            except Exception:                                 # noqa: BLE001
                pass
            await asyncio.sleep(max(600.0, float(interval)))

    async def serve_async(self) -> None:
        from .http import AsyncHTTPServer
        self.bootstrap()
        if self.role == "main" and self.image_retention_days > 0:
            asyncio.create_task(self._image_purge_loop())
        asyncio.create_task(self._bundle_purge_loop())
        asyncio.create_task(self._panel_purge_loop())
        srv = AsyncHTTPServer(self.host, self.port, self.api().handle)
        await srv.serve_forever()


def _ts_of(value: Any) -> float:
    """把时间戳统一成 epoch 秒，用于 ``since`` 比较。

    以前直接拿字符串比：``2026-12-03T18:00:00+0800`` 和
    ``2026-12-03T11:00:00+0000`` 是同一时刻，字符串比却判成「前 > 后」，
    跨时区的增量拉取会漏数据（issue #41 / #31）。认 ISO（带/不带时区）、
    ``YYYY-MM-DD HH:MM[:SS]``、纯数字 epoch；认不出来返回 0.0。
    """
    s = str(value or "").strip()
    if not s:
        return 0.0
    if s.replace(".", "", 1).isdigit():
        try:
            return float(s)
        except ValueError:
            return 0.0
    try:
        # Python <3.11 的 fromisoformat 不认 ``+0800``（只认 ``+08:00``），
        # 先补冒号，避免无时区 fallback 把它当成本地时间。
        iso = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2",
                     s.replace("Z", "+00:00"))
        dt = datetime.fromisoformat(iso)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(s[:len(fmt) + 2], fmt)
                break
            except ValueError:
                continue
        else:
            return 0.0
    if dt.tzinfo is None:
        dt = dt.astimezone()          # 无时区按本机时区解释（与 now_iso 一致）
    return dt.timestamp()

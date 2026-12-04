#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""同步账本与分布式 Task 封装。

为什么要有账本
──────────────
看板读的是库，但库是**不同 Task 分别写的**。只靠「写成功」不代表「已同步到主
Server」：网络会超时、主 Server 会重启、Task 会被 kill。所以每条写入都要先落一个
状态，再由同步器按状态补推：

    pending →（推送成功）→ synced
       └──（失败/超时）→ failed →（下次重试）→ synced

账本记在存储后端里（命名空间 ``sync_state``），**不是另建一套数据库**：

    server | domain | date | target | status | synced | rows | attempts |
    synced_at | last_error | updated_at

用 ``SqliteBackend`` 时另建一个同名视图 ``sync_state``，可以直接：

    SELECT date, domain, synced FROM sync_state WHERE synced = 0;

分布式 Task 的用法
────────────────────
    with dash.task("clearance_cycle", date="2026-12-03") as t:
        t.publish({"domain": "clearance_cycle", "rows": rows})   # 本地落库 + 标 pending
        t.sync()                                                 # 推主 Server，成功标 synced
        t.status()                                               # {"synced": bool, ...}
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .model import now_iso

NS_SYNC = "sync_state"
STATUSES = ("pending", "synced", "failed", "skipped")


def _today() -> str:
    return time.strftime("%Y-%m-%d")


@dataclass
class SyncPolicy:
    """同步配额与重试策略：**按成功次数限，不按尝试次数限**。

    规则（对应总服务器的口径）：

    - 总服务器**当天已有**这个任务的数据 → 最多成功 ``daily_limit`` 次（默认 2），
      再推就是覆盖更新，再多也没意义；
    - 总服务器**当天还没有**这个任务的数据 → 允许多次尝试（``empty_attempts``），
      直到成功送达一次。这样超时、网络抖动、对端重启都不会把当天的数据卡死。

    失败不计成功次数，所以「还没成功过」时可以一直重试；一旦成功过
    ``daily_limit`` 次就停手，回 ``skipped="daily_limit"``。
    """

    daily_limit: int = 2
    empty_attempts: int = 30       # 一次都没成功时，最多试这么多次（防死循环）
    filled_attempts: int = 8       # 已成功过，再覆盖更新的尝试上限
    backoff: tuple = (0.5, 1.0, 2.0, 3.0, 5.0, 10.0, 30.0, 60.0)

    def allow(self, success_today: int, attempts_today: int):
        """返回 (能不能推, 原因)。原因取值：empty / filled / unlimited / daily_limit / attempts_cap。

        ``daily_limit <= 0`` 表示**不限成功次数**（只保留尝试上限兜底）：
        每天两次的硬配额会让第三次之后的数据永久停在 pending，主站看到的是
        白天的旧快照（issue #41 / #27）。需要严格配额时显式给正数即可。
        """
        ok_today = int(success_today or 0)
        cap = self.empty_attempts if not ok_today else self.filled_attempts
        if int(attempts_today or 0) >= max(1, int(cap)):
            return False, "attempts_cap"
        limit = int(self.daily_limit or 0)
        if limit <= 0:
            return True, ("empty" if not ok_today else "unlimited")
        if ok_today >= max(1, limit):
            return False, "daily_limit"
        return True, ("empty" if not ok_today else "filled")

    def delay(self, attempts: int) -> float:
        b = list(self.backoff or (1.0,))
        return float(b[min(max(0, int(attempts)), len(b) - 1)])


@dataclass
class SyncTarget:
    """一个同步目的地。``main`` 走整包 sync；其它 url 走 PR237 的 publish payload。"""
    name: str = "main"
    url: str = ""
    token: str = ""
    kind: str = "main"          # main | publish
    enabled: bool = True

    @classmethod
    def parse(cls, raw: Any) -> List["SyncTarget"]:
        if not raw:
            return []
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                return []
        if isinstance(raw, dict):
            raw = [raw]
        out = []
        for item in raw or []:
            if isinstance(item, str):
                out.append(cls(name=item, kind="publish" if item != "main" else "main"))
            elif isinstance(item, dict):
                out.append(cls(
                    name=str(item.get("name") or "target"),
                    url=str(item.get("url") or ""),
                    token=str(item.get("token") or ""),
                    kind=str(item.get("kind") or ("main" if item.get("name") == "main"
                                                  else "publish")),
                    enabled=bool(item.get("enabled", True))))
        return out


@dataclass
class LedgerEntry:
    server: str
    machine: str = ""
    domain: str = ""
    date: str = ""
    target: str = "main"
    status: str = "pending"
    synced: bool = False
    rows: int = 0
    attempts: int = 0
    ok_count: int = 0            # 当天成功推送到该目标的次数（配额按它算）
    synced_at: str = ""
    last_error: str = ""
    detail: str = ""
    updated_at: str = field(default_factory=now_iso)

    @property
    def key(self) -> str:
        return "%s|%s|%s|%s|%s" % (self.server, self.machine, self.domain,
                                   self.date, self.target)

    def to_doc(self) -> Dict[str, Any]:
        return {
            "server": self.server, "machine": self.machine,
            "domain": self.domain, "date": self.date,
            "target": self.target, "status": self.status, "synced": self.synced,
            "rows": self.rows, "attempts": self.attempts,
            "ok_count": self.ok_count,
            "synced_at": self.synced_at, "last_error": self.last_error,
            "detail": self.detail, "updated_at": self.updated_at,
        }

    @classmethod
    def from_doc(cls, doc: Dict[str, Any]) -> "LedgerEntry":
        return cls(**{k: doc.get(k) for k in cls.__dataclass_fields__
                      if k in doc and k not in ("synced",)} | {
            "synced": bool(doc.get("synced"))}).normalized()

    def normalized(self) -> "LedgerEntry":
        self.server = str(self.server or "main")
        self.machine = str(self.machine or self.server)
        self.domain = str(self.domain or "task")
        self.date = str(self.date or "")[:10]
        self.target = str(self.target or "main")
        self.status = self.status if self.status in STATUSES else "pending"
        self.synced = bool(self.synced) or self.status == "synced"
        try:
            self.rows = int(self.rows or 0)
            self.attempts = int(self.attempts or 0)
            self.ok_count = int(self.ok_count or 0)
        except (TypeError, ValueError):
            self.rows, self.attempts, self.ok_count = 0, 0, 0
        self.last_error = str(self.last_error or "")[:500]
        self.detail = str(self.detail or "")[:500]
        self.updated_at = self.updated_at or now_iso()
        return self


class SyncLedger:
    def __init__(self, storage, server_id: str = "main", machine: str = ""):
        self.storage = storage
        self.server_id = server_id
        self.machine = machine or server_id

    # ── 写 ──
    def mark_pending(self, domain: str, date: str, rows: int = 0,
                     target: str = "main", detail: str = "",
                     server: str = "", machine: str = "") -> LedgerEntry:
        server = server or self.server_id
        e = LedgerEntry(server=server, machine=machine or self.machine,
                        domain=domain, date=date,
                        target=target, status="pending", synced=False,
                        rows=rows, detail=detail).normalized()
        old = self.storage.get(NS_SYNC, e.key)
        if old:
            prev = LedgerEntry.from_doc(old)
            e.attempts = prev.attempts
            e.ok_count = prev.ok_count
            e.synced_at = prev.synced_at
        self.storage.put(NS_SYNC, e.key, e.to_doc())
        return e

    def mark_synced(self, domain: str, date: str, target: str = "main",
                    detail: str = "", rows: Optional[int] = None,
                    server: str = "", machine: str = "") -> LedgerEntry:
        return self._update(domain, date, target, "synced", True, "", detail, rows,
                            server=server, machine=machine)

    def mark_failed(self, domain: str, date: str, target: str = "main",
                    error: str = "", rows: Optional[int] = None,
                    server: str = "", machine: str = "") -> LedgerEntry:
        return self._update(domain, date, target, "failed", False, error, "", rows,
                            server=server, machine=machine)

    def skip(self, domain: str, date: str, target: str = "main",
             reason: str = "", rows: Optional[int] = None,
             server: str = "", machine: str = "") -> LedgerEntry:
        """当天成功次数已满：标 ``skipped``。不算失败，也不增加尝试次数。"""
        return self._update(domain, date, target, "skipped", False, "", reason, rows,
                            server=server, machine=machine)

    def _update(self, domain: str, date: str, target: str, status: str,
                synced: bool, error: str, detail: str,
                rows: Optional[int], server: str = "",
                machine: str = "") -> LedgerEntry:
        server = server or self.server_id
        machine = machine or self.machine
        key = "%s|%s|%s|%s|%s" % (server, machine, domain, date, target)
        old = self.storage.get(NS_SYNC, key)
        e = LedgerEntry.from_doc(old) if old else LedgerEntry(
            server=server, machine=machine, domain=domain, date=date, target=target)
        e.status, e.synced = status, synced
        if status in ("failed", "synced"):
            e.attempts += 1
        if synced:
            e.ok_count += 1
            e.synced_at = now_iso()
            e.last_error = ""
        else:
            e.last_error = str(error or "")[:500]
        if detail:
            e.detail = detail[:500]
        if rows is not None:
            e.rows = int(rows)
        e.updated_at = now_iso()
        self.storage.put(NS_SYNC, key, e.to_doc())
        return e

    # ── 读 ──
    def entries(self, *, server: str = "", domain: str = "", date: str = "",
                status: str = "", target: str = "",
                machine: str = "") -> List[LedgerEntry]:
        out = []
        for doc in self.storage.list(NS_SYNC):
            e = LedgerEntry.from_doc(doc)
            if server and e.server != server:
                continue
            if machine and e.machine != machine:
                continue
            if domain and e.domain != domain:
                continue
            if date and e.date != date:
                continue
            if status and e.status != status:
                continue
            if target and e.target != target:
                continue
            out.append(e)
        out.sort(key=lambda x: (x.date, x.domain, x.target))
        return out

    def pending(self, *, server: str = "", limit: int = 100,
                max_attempts: int = 5, machine: str = "") -> List[LedgerEntry]:
        got = [e for e in self.entries(server=server or self.server_id,
                                       machine=machine)
               if e.status in ("pending", "failed") and e.attempts < max_attempts]
        got.sort(key=lambda x: (x.status != "pending", x.date, x.domain))
        return got[:max(1, limit)]

    def summary(self, *, server: str = "", date: str = "",
                machine: str = "") -> Dict[str, Any]:
        got = self.entries(server=server or self.server_id, date=date,
                           machine=machine)
        counts = {s: 0 for s in STATUSES}
        for e in got:
            counts[e.status] = counts.get(e.status, 0) + 1
        return {
            "server": server or self.server_id,
            "date": date,
            "total": len(got),
            "synced": counts.get("synced", 0),
            "pending": counts.get("pending", 0),
            "failed": counts.get("failed", 0),
            "skipped": counts.get("skipped", 0),
            "all_synced": bool(got) and all(e.synced for e in got),
            "entries": [e.to_doc() for e in got],
        }


class DistributedTask:
    """一个会写库、又要同步出去的 Task。

    用法：

        with dash.task("clearance_cycle") as t:
            t.publish({"domain": "clearance_cycle", "rows": rows})
            t.sync()
            print(t.status()["synced"])
    """

    def __init__(self, dash, key: str, date: str = "", targets: Optional[List[SyncTarget]] = None):
        self.dash = dash
        self.key = str(key or "task")
        self.date = str(date or "")[:10] or _today()
        self.targets = targets if targets is not None else dash.sync_targets
        self.last: Dict[str, Any] = {}

    def publish(self, payload: Dict[str, Any], *, auto_sync: bool = False) -> Dict[str, Any]:
        payload = dict(payload or {})
        payload.setdefault("domain", self.key)
        payload["date"] = self.date
        got = self.dash.publish_payload(payload, auto_sync=auto_sync)
        self.last = got
        return got

    def sync(self, *, force: bool = False) -> Dict[str, Any]:
        got = self.dash.sync_pending(domain=self.key, date=self.date,
                                     force=force)
        self.last = got
        return got

    def status(self) -> Dict[str, Any]:
        return self.dash.sync_status(date=self.date, domain=self.key)

    def close(self) -> Dict[str, Any]:
        if self.last:
            return self.last
        return self.status()

    def __enter__(self) -> "DistributedTask":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        # 任务失败不在这里吞异常；账本保持 pending，由 worker 下一轮补推
        return False


def rows_for_payload(facts: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {"rows": [{
        "date": f.get("date"), "metric": f.get("metric"), "entity": f.get("entity"),
        "value_num": f.get("value_num"), "value_text": f.get("value_text"),
        "quality": f.get("quality") or "ok",
    } for f in facts or []], "source": "async-dashboard"}
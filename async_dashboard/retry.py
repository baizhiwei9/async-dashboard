#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""客户端重试队列：服务端说「忙，等 5 分钟」时，把这次推送排进来。

为什么要有队列而不是 sleep
──────────────────────────
- 客户端是常驻的：任务还在往下跑，不能为了推一张图把主流程卡 5 分钟；
- 进程可能被重启：队列落存储后端，重启后还在，下次 ``sync-worker`` 接着推；
- 服务端可能连着忙几轮：每次重试按服务端给的 ``retry_after`` 往后退，而不是
  固定间隔硬撞。

一条记录
────────
    {"id", "kind": "bundle"|"image",
     "tab", "name", "file", "entry", "title",       # 重试时重新读本地文件
     "attempts", "next_at", "last_error", "status", "created_at"}

``status``：``pending`` / ``done`` / ``dead``（超过重试次数，或本地文件没了）。
"""
from __future__ import annotations

import os
import time
import uuid
from typing import Any, Dict, List, Optional

NS_RETRY = "retry"
DEFAULT_RETRY_DELAY = 300        # 服务端没给 retry_after 时的退避起点（5 分钟）
MAX_ATTEMPTS = 8


def _now_epoch() -> float:
    return time.time()


class RetryQueue:
    def __init__(self, storage, *, max_attempts: int = MAX_ATTEMPTS,
                 default_delay: int = DEFAULT_RETRY_DELAY):
        self.storage = storage
        self.max_attempts = max(1, int(max_attempts))
        self.default_delay = max(1, int(default_delay))

    # ── 写 ──
    def add(self, kind: str, *, tab: str = "", name: str = "", file: str = "",
            entry: str = "", title: str = "", delay: Optional[int] = None,
            error: str = "") -> Dict[str, Any]:
        """排一条重试；``delay`` 秒后再试（默认 5 分钟）。"""
        rid = uuid.uuid4().hex[:12]
        wait = self.default_delay if delay in (None, "") else max(1, int(delay))
        doc = {"id": rid, "kind": str(kind or ""), "tab": str(tab or ""),
               "name": str(name or ""), "file": str(file or ""),
               "entry": str(entry or ""), "title": str(title or ""),
               "attempts": 0, "status": "pending",
               "next_at": _now_epoch() + wait,
               "last_error": str(error or "")[:300],
               "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        self.storage.put(NS_RETRY, rid, doc)
        return doc

    def reschedule(self, rid: str, delay: Optional[int] = None,
                   error: str = "") -> Dict[str, Any]:
        """这次没推成：次数 +1，按服务端的等待时间往后退；超次数标 dead。"""
        doc = self.storage.get(NS_RETRY, str(rid or "")) or {}
        if not doc:
            return {}
        attempts = int(doc.get("attempts") or 0) + 1
        wait = self.default_delay if delay in (None, "") else max(1, int(delay))
        doc.update(attempts=attempts, last_error=str(error or "")[:300],
                   next_at=_now_epoch() + wait,
                   status="dead" if attempts >= self.max_attempts else "pending")
        self.storage.put(NS_RETRY, str(rid), doc)
        return doc

    def give_up(self, rid: str, error: str = "") -> Dict[str, Any]:
        """直接判死（本地文件没了、参数坏了），不再重试。"""
        doc = self.storage.get(NS_RETRY, str(rid or "")) or {}
        if doc:
            doc.update(status="dead", next_at=0,
                       last_error=str(error or "")[:300])
            self.storage.put(NS_RETRY, str(rid), doc)
        return doc

    def done(self, rid: str) -> Dict[str, Any]:
        doc = self.storage.get(NS_RETRY, str(rid or "")) or {}
        if doc:
            doc.update(status="done", next_at=0, last_error="")
            self.storage.put(NS_RETRY, str(rid), doc)
        return doc

    def clear(self, status: str = "") -> int:
        removed = 0
        for doc in self.storage.list(NS_RETRY):
            if status and doc.get("status") != status:
                continue
            if self.storage.delete(NS_RETRY, str(doc.get("id") or "")):
                removed += 1
        return removed

    # ── 读 ──
    def list(self, status: str = "pending") -> List[Dict[str, Any]]:
        out = []
        for doc in self.storage.list(NS_RETRY):
            if status and doc.get("status") != status:
                continue
            out.append(doc)
        out.sort(key=lambda d: float(d.get("next_at") or 0))
        return out

    def due(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        ref = _now_epoch() if now is None else float(now)
        return [d for d in self.list("pending")
                if float(d.get("next_at") or 0) <= ref]

    def stats(self) -> Dict[str, int]:
        got = {"pending": 0, "done": 0, "dead": 0}
        for doc in self.storage.list(NS_RETRY):
            key = str(doc.get("status") or "pending")
            got[key] = got.get(key, 0) + 1
        return got

    def next_wait(self) -> float:
        """离最近一条到期还差多少秒（没排队返回 0）。"""
        pend = self.list("pending")
        if not pend:
            return 0.0
        return max(0.0, float(pend[0].get("next_at") or 0) - _now_epoch())


def read_file(path: str) -> bytes:
    """重试时重新读本地文件；读不到返回空串，让调用方标 dead。"""
    try:
        if path and os.path.isfile(os.path.expanduser(path)):
            with open(os.path.expanduser(path), "rb") as f:
                return f.read()
    except OSError:
        pass
    return b""
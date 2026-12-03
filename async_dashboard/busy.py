#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""服务端写文件闸门：同一时刻只放一个写文件任务进来。

背景
────
写文件（压缩包、图片）比写几行数据重得多：解压、落盘、算 sha、注册窗口。
两个客户端同时推大图，会互相抢磁盘、把对方的写拖到超时，看起来像「服务挂了」。

约定
────
- 已经有文件在写：**立刻**回 ``429`` + ``Retry-After: <秒>``，body 里带
  ``{"ok": false, "busy": true, "retry_after": 300, "reason": "file_write_in_progress"}``；
- 拿到闸门的写任务结束后（成功或异常）都要 ``leave()``，否则会一直「忙」；
- 只挡**写文件**（bundle / image）；事实行、消息这类轻量写不挡（数据还好）；
- 客户端收到 429 不硬等，把它排进本机重试队列，按 ``retry_after`` 稍后再推。

    gate = WriteGate(300)
    if not gate.try_enter("image"):
        return busy_response(gate)
    try:
        ...
    finally:
        gate.leave()
"""
from __future__ import annotations

import threading
import time
from typing import Any, Dict

DEFAULT_WRITE_RETRY_AFTER = 300      # 默认「等 5 分钟再来」
MIN_WRITE_RETRY_AFTER = 30           # 少于 30 秒等于让客户端空转


def normalize_retry_after(value, default: int = DEFAULT_WRITE_RETRY_AFTER) -> int:
    """等待秒数归一：非法值回落默认，太小抬到 30 秒，上限一天。"""
    if value in (None, ""):
        return default
    try:
        sec = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default
    if sec <= 0:
        return default
    return max(MIN_WRITE_RETRY_AFTER, min(sec, 86400))


class WriteGate:
    """非阻塞的文件写入闸门（进程内，不跨进程）。"""

    def __init__(self, retry_after: int = DEFAULT_WRITE_RETRY_AFTER):
        self.retry_after = normalize_retry_after(retry_after)
        self._lock = threading.Lock()
        self._busy = False
        self._kind = ""
        self._since = 0.0

    # ── 进出 ──
    def try_enter(self, kind: str = "") -> bool:
        with self._lock:
            if self._busy:
                return False
            self._busy = True
            self._kind = str(kind or "")
            self._since = time.time()
            return True

    def leave(self) -> None:
        with self._lock:
            self._busy = False
            self._kind = ""
            self._since = 0.0

    # ── 查询 ──
    @property
    def busy(self) -> bool:
        with self._lock:
            return self._busy

    def status(self) -> Dict[str, Any]:
        with self._lock:
            elapsed = int(time.time() - self._since) if self._busy else 0
            return {"busy": self._busy, "kind": self._kind,
                    "retry_after": self.retry_after,
                    "elapsed": elapsed,
                    "since": (time.strftime("%Y-%m-%dT%H:%M:%S%z",
                                            time.localtime(self._since))
                              if self._busy else "")}
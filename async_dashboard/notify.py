#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""重复写入告知：客户端写的 tab key 本地已有，回告 + 发飞书。

判重口径（很重要，别改）
────────────────────────
只看 **tab 页 key**（`tab.id`），**不按标题/tab 名判同**。同一只股票在不同机器、
不同算法下算出不同结果，标题一样是正常的；它们各自是独立的 key，要能「往下加」，
不能被合并或退回。

行为
────
1. 客户端写 bundle / 图片 / 标签时，服务端先看这个 key 是否已存在；
2. 已存在 → 写入照常（覆盖或追加），但响应里带
   ``{"exists": true, "message": "本地已有该 tab key=xxx（bundle），已覆盖"}``；
3. 同时发飞书（webhook 从仓外 secrets 的 ``feishu.webhook`` 或环境变量读），内容：
   ``【看板重复写入】机器 <机器名> 向主站写 tab key=<key>（<类型>，本地已有）``；
4. 同一个 (机器, key, 类型) 默认 10 分钟内只提醒一次，避免客户端重试把飞书刷爆；
5. 同一个 (机器, key, key2, 类型) 一天最多提醒 ``daily_cap`` 条（默认 5），
   到量就静默。节流管的是「短时间内的重试」，日上限管的是「这台机器今天到底
   往这边写了几轮」——客户端一整天反复覆盖同一个 key 时，飞书不能跟着响一整天。

    notifier = FeishuNotifier("https://open.feishu.cn/open-apis/bot/v2/hook/xxx")
    notifier.notify_write(machine="nas-1", key="stock_daily", kind="bundle")
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Optional

DEFAULT_THROTTLE = 600        # 同一个 (机器, key, 类型) 的最短提醒间隔（秒）
DEFAULT_DAILY_CAP = 5         # 同一个 (机器, key, key2, 类型) 每天最多提醒几条
KIND_LABEL = {"bundle": "网页/压缩包", "image": "图片", "message": "标签/页面"}


class FeishuNotifier:
    """极简飞书机器人：POST text 消息；不发真实请求时可注入 ``sink`` 做测试。"""

    def __init__(self, webhook: str = "", *, sink: Optional[Callable] = None,
                 throttle: int = DEFAULT_THROTTLE,
                 daily_cap: int = DEFAULT_DAILY_CAP, timeout: float = 5.0):
        self.webhook = str(webhook or "").strip()
        self.sink = sink
        self.throttle = max(0, int(throttle))
        self.daily_cap = max(0, int(daily_cap))
        self.timeout = float(timeout)
        self._lock = threading.Lock()
        self._last: Dict[str, float] = {}
        self._day = ""
        self._count: Dict[str, int] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.webhook or self.sink)

    def _throttled(self, key: str) -> bool:
        if not key or self.throttle <= 0:
            return False
        now = time.time()
        with self._lock:
            last = self._last.get(key, 0.0)
            if now - last < self.throttle:
                return True
            self._last[key] = now
            return False

    def _capped(self, key: str) -> bool:
        """同一个 key 今天是不是已经提醒够了（跨天自动清零）。"""
        if not key or self.daily_cap <= 0:
            return False
        today = time.strftime("%Y-%m-%d")
        with self._lock:
            if today != self._day:
                self._day = today
                self._count.clear()
            used = self._count.get(key, 0)
            if used >= self.daily_cap:
                return True
            self._count[key] = used + 1
            return False

    def send(self, text: str, *, dedupe_key: str = "") -> Dict[str, Any]:
        """发一条文本；没配 webhook / 被节流都不算错误，返回原因。"""
        if not self.enabled:
            return {"ok": False, "skipped": "no webhook"}
        if self._throttled(dedupe_key):
            return {"ok": True, "skipped": "throttled"}
        if self._capped(dedupe_key):
            return {"ok": True, "skipped": "daily_cap"}
        body = json.dumps({"msg_type": "text",
                           "content": {"text": str(text)[:4000]}},
                          ensure_ascii=False).encode("utf-8")
        if self.sink:                                  # 测试/自定义出口
            try:
                self.sink(str(text))
                return {"ok": True, "via": "sink"}
            except Exception as e:                     # noqa: BLE001
                return {"ok": False, "error": str(e)[:200]}
        req = urllib.request.Request(
            self.webhook, data=body, method="POST",
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                raw = r.read().decode("utf-8", "replace")[:200]
            return {"ok": True, "via": "webhook", "resp": raw}
        except urllib.error.HTTPError as e:
            return {"ok": False, "error": "HTTP %s" % e.code}
        except Exception as e:                         # noqa: BLE001
            return {"ok": False, "error": "%s: %s" % (type(e).__name__,
                                                      str(e)[:160])}

    def notify_write(self, *, machine: str, key: str, kind: str,
                     title: str = "", exists: bool = True,
                     action: str = "", key2: str = "") -> Dict[str, Any]:
        """告诉用户：某台机器在往这边写一个已经存在的 key。

        ``key`` 是 tab 页 key（K1），``key2`` 是嵌在里面的窗口 key（K2，可空）。
        """
        if not exists:
            return {"ok": False, "skipped": "not duplicate"}
        label = KIND_LABEL.get(str(kind or ""), str(kind or "内容"))
        # 任务名和窗口分开写清楚：标题为空时退回窗口/标签 key，绝不拿入口
        # 文件名（index.html）冒充标题。
        name = str(title or "").strip() or str(key2 or key or "?")
        parts = ["【看板重复写入】机器 %s" % (machine or "未知机器"),
                 "任务：%s" % name[:80],
                 "标签 key=%s" % (key or "?")]
        if key2:
            parts.append("窗口 key=%s" % key2)
        parts.append("内容：%s" % label)
        if action:
            parts.append(str(action))
        text = " ｜ ".join(parts)
        return self.send(text, dedupe_key="%s|%s|%s|%s"
                         % (machine, key, key2, kind))
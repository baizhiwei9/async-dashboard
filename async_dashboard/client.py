#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""异步读写客户端。

分布式节点用它：
    read   → ``state()`` / ``tabs()`` / ``wait_events()``
    write  → ``publish()`` / ``push_message()`` / ``sync_bundle()``

同步方法（``*_sync``）给「任务落库之后顺手推一把」这种场景用，永不抛异常：
超时/连接失败只记日志并返回 ``{"ok": False, ...}``，不能把任务本身拖失败。
"""
from __future__ import annotations

import asyncio
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

from .model import Message


class DashboardClient:
    def __init__(self, base_url: str, token: str = "", *, timeout: float = 5.0,
                 server_id: str = "", client_id: str = "", client_secret: str = ""):
        self.base = str(base_url or "").rstrip("/")
        self.token = str(token or "")
        self.timeout = float(timeout)
        self.server_id = server_id
        self.client_id = str(client_id or "")
        self.client_secret = str(client_secret or "")

    # ── 同步底座 ──
    def _headers(self) -> Dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self.token:
            h["X-Dashboard-Token"] = self.token
            h["X-Ingest-Token"] = self.token  # PR237 旧字段兼容
        if self.client_id and self.client_secret:
            h["X-Dashboard-Client"] = self.client_id
            h["X-Dashboard-Secret"] = self.client_secret
            h["Authorization"] = "Bearer %s:%s" % (self.client_id, self.client_secret)
        if self.server_id:
            h["X-Dashboard-Server"] = self.server_id
        return h

    def _request(self, method: str, path: str,
                 params: Optional[Dict[str, Any]] = None,
                 body: Any = None) -> Dict[str, Any]:
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode({k: v for k, v in params.items()
                                                 if v is not None})
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method,
                                     headers=self._headers())
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                raw = r.read().decode("utf-8", "replace")
            try:
                return json.loads(raw)
            except ValueError:
                return {"ok": True, "raw": raw[:500]}
        except urllib.error.HTTPError as e:
            return self._http_error(e)
        except Exception as e:                                    # noqa: BLE001
            return {"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:200])}

    @staticmethod
    def _http_error(e) -> Dict[str, Any]:
        """HTTPError → 统一结果；429 额外给 ``busy`` / ``retry_after``。"""
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")
        except Exception:                                         # noqa: BLE001
            pass
        code = int(getattr(e, "code", 0) or 0)
        got: Dict[str, Any] = {"ok": False, "error": "HTTP %s" % code,
                               "detail": detail[:300], "http_status": code}
        if code == 429:
            body = {}
            if detail.strip().startswith("{"):
                try:
                    body = json.loads(detail)
                except ValueError:
                    body = {}
            wait = 0
            try:
                wait = int((getattr(e, "headers", {}) or {}).get("Retry-After") or 0)
            except (TypeError, ValueError):
                wait = 0
            if isinstance(body, dict):
                for key in ("busy", "reason", "message", "retry_after"):
                    if key in body:
                        got[key] = body[key]
            if not wait:
                try:
                    wait = int(got.get("retry_after") or 0)
                except (TypeError, ValueError):
                    wait = 0
            got.update(busy=True, retry_after=int(wait or 300))
        return got

    def _request_raw(self, path: str, data: bytes,
                     content_type: str = "application/zip") -> Dict[str, Any]:
        """二进制 POST（上传压缩包用），错误语义与 ``_request`` 一致。"""
        req = urllib.request.Request(self.base + path, data=data, method="POST",
                                     headers={**self._headers(),
                                              "Content-Type": content_type})
        try:
            with urllib.request.urlopen(req, timeout=max(self.timeout, 15.0)) as r:
                raw = r.read().decode("utf-8", "replace")
            try:
                return json.loads(raw)
            except ValueError:
                return {"ok": True, "raw": raw[:500]}
        except urllib.error.HTTPError as e:
            return self._http_error(e)
        except Exception as e:                                    # noqa: BLE001
            return {"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:200])}

    # ── 异步接口 ──
    async def get(self, path: str, **params) -> Dict[str, Any]:
        return await asyncio.to_thread(self._request, "GET", path, params, None)

    async def post(self, path: str, payload: Any) -> Dict[str, Any]:
        return await asyncio.to_thread(self._request, "POST", path, None, payload)

    async def state(self, scope: str = "") -> Dict[str, Any]:
        return await self.get("/api/v1/state", scope=scope or None)

    async def tabs(self, scope: str = "") -> Dict[str, Any]:
        return await self.get("/api/v1/tabs", scope=scope or None)

    async def facts(self, domain: str = "", since: str = "", limit: int = 500) -> Dict[str, Any]:
        return await self.get("/api/v1/facts", domain=domain or None,
                              since=since or None, limit=limit)

    async def wait_events(self, since: int = 0, timeout: float = 25.0) -> Dict[str, Any]:
        return await self.get("/api/v1/events", since=int(since), timeout=timeout)

    async def publish(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return await self.post("/api/v1/publish", payload)

    async def push_message(self, message: Message) -> Dict[str, Any]:
        return await self.post("/api/v1/messages", {
            "tab": {"id": message.tab_id, "title": message.tab_title,
                    "order": message.order, "visibility": message.visibility,
                    "template": message.template},
            "panels": [p.to_row() if hasattr(p, "to_row") else p for p in message.panels],
            "mode": message.mode,
            "server": message.server_id,
            "meta": message.meta,
        })

    async def sync_bundle(self, bundle: Dict[str, Any]) -> Dict[str, Any]:
        return await self.post("/api/v1/sync", bundle)

    async def register_server(self, info: Dict[str, Any]) -> Dict[str, Any]:
        return await self.post("/api/v1/servers", info)

    # ── 同步包装（任务侧用，永不抛） ──
    def publish_sync(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """落库成功后顺手转发；失败/超时只返回错误，不影响调用方。"""
        if not self.base:
            return {"ok": False, "skipped": "no url"}
        got = self._request("POST", "/api/v1/publish", None, payload)
        got.setdefault("at", time.strftime("%Y-%m-%d %H:%M:%S"))
        return got

    def push_message_sync(self, message: Message) -> Dict[str, Any]:
        if not self.base:
            return {"ok": False, "skipped": "no url"}
        return self._request("POST", "/api/v1/messages", None, {
            "tab": {"id": message.tab_id, "title": message.tab_title,
                    "order": message.order, "visibility": message.visibility,
                    "template": message.template},
            "panels": [p.to_row() if hasattr(p, "to_row") else p for p in message.panels],
            "mode": message.mode, "server": message.server_id, "meta": message.meta,
        })

    def sync_bundle_sync(self, bundle: Dict[str, Any]) -> Dict[str, Any]:
        if not self.base:
            return {"ok": False, "skipped": "no url"}
        return self._request("POST", "/api/v1/sync", None, bundle)

    def state_sync(self) -> Dict[str, Any]:
        if not self.base:
            return {"ok": False, "skipped": "no url"}
        return self._request("GET", "/api/v1/state", None, None)

    # ── HTML 压缩包：tab 是 key，zip 是 value ──
    def push_bundle_sync(self, tab: str, data: bytes, *, entry: str = "index.html",
                         title: str = "", panel: str = "",
                         retention_days: int = 0) -> Dict[str, Any]:
        """推一个网页包；``panel`` 是嵌在标签页里的窗口 key（K2）。

        ``retention_days`` 原样带给主站，保证一次性 Blob 在主站也按同样天数过期。
        """
        if not self.base:
            return {"ok": False, "skipped": "no url"}
        query = urllib.parse.urlencode({"entry": entry or "index.html",
                                        "title": title or "",
                                        "panel": panel or "",
                                        "retention_days": int(retention_days or 0)})
        path = "/api/v1/bundles/%s?%s" % (urllib.parse.quote(str(tab or ""), safe=""),
                                          query)
        return self._request_raw(path, bytes(data or b""))

    async def push_bundle(self, tab: str, data: bytes, *, entry: str = "index.html",
                          title: str = "", panel: str = "",
                          retention_days: int = 0) -> Dict[str, Any]:
        return await asyncio.to_thread(self.push_bundle_sync, tab, data,
                                       entry=entry, title=title, panel=panel,
                                       retention_days=retention_days)

    # ── 嵌入式标签：K2 窗口（iframe / 内联 HTML / 图片 URL）──
    def push_embed_sync(self, tab: str, key2: str, *, kind: str = "iframe",
                        url: str = "", html: str = "", title: str = "",
                        height: str = "", width: str = "") -> Dict[str, Any]:
        """往某个 tab 页里放一个窗口（K2）：上传的第二种，与整页上传并列。"""
        if not self.base:
            return {"ok": False, "skipped": "no url"}
        path = "/api/v1/embeds/%s/%s" % (
            urllib.parse.quote(str(tab or ""), safe=""),
            urllib.parse.quote(str(key2 or ""), safe=""))
        payload = {"kind": kind or "iframe", "url": url or "", "html": html or "",
                   "title": title or "", "height": height or "", "width": width or ""}
        return self._request("POST", path, None, payload)

    async def push_embed(self, tab: str, key2: str, **kw) -> Dict[str, Any]:
        return await asyncio.to_thread(self.push_embed_sync, tab, key2, **kw)

    # ── 图片：不要求 HTML，客户端产图直接推 ──
    def push_image_sync(self, tab: str, name: str, data: bytes, *,
                        title: str = "", panel: str = "") -> Dict[str, Any]:
        """推单张图片：body 为原始字节，文件名走 query；``panel`` 是窗口 key（K2）。"""
        if not self.base:
            return {"ok": False, "skipped": "no url"}
        import mimetypes
        ctype = mimetypes.guess_type(str(name))[0] or "application/octet-stream"
        query = urllib.parse.urlencode({"name": str(name or ""),
                                        "title": str(title or ""),
                                        "panel": panel or ""})
        path = "/api/v1/images/%s?%s" % (urllib.parse.quote(str(tab or ""), safe=""),
                                         query)
        return self._request_raw(path, bytes(data or b""), content_type=ctype)

    def push_images_sync(self, tab: str, files, *,
                         title: str = "", panel: str = "") -> Dict[str, Any]:
        """一次推多张图；逐张调 :meth:`push_image_sync`，返回汇总。

        ``panel``（K2）只对单张有意义：多张图共用一个窗口 key 会被服务端拒绝。
        """
        items = list(files.items()) if isinstance(files, dict) else list(files or [])
        results, pushed, failed, busy, retry_after = [], 0, 0, False, 0
        for name, data in items:
            got = self.push_image_sync(tab, name, data, title=title, panel=panel)
            ok = bool(got.get("ok"))
            pushed += int(ok)
            failed += int(not ok)
            if got.get("busy"):
                busy = True
                retry_after = max(retry_after, int(got.get("retry_after") or 0))
            results.append({"name": name, "ok": ok,
                            "busy": bool(got.get("busy")),
                            "error": "" if ok else str(got.get("error")
                                                       or got.get("detail") or "")[:200]})
        return {"ok": failed == 0, "pushed": pushed, "failed": failed,
                "busy": busy, "retry_after": retry_after, "results": results}

    async def push_image(self, tab: str, name: str, data: bytes, *,
                         title: str = "") -> Dict[str, Any]:
        return await asyncio.to_thread(self.push_image_sync, tab, name, data,
                                       title=title)

    async def push_images(self, tab: str, files, *,
                          title: str = "") -> Dict[str, Any]:
        return await asyncio.to_thread(self.push_images_sync, tab, files,
                                       title=title)
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""读写 API：分布式节点读、写两套接口都落在这里。

路径
────
读：
    GET  /api/v1/health
    GET  /api/v1/state?scope=all|<server>
    GET  /api/v1/tabs
    GET  /api/v1/tabs/<tab_id>
    GET  /api/v1/panels?tab=<tab_id>
    GET  /api/v1/facts?domain=&since=&limit=
    GET  /api/v1/events?since=<rev>&timeout=25      长轮询，等版本变化
    GET  /                                    渲染 HTML 看板

写（需要 token；未配 token 时只允许本机回环地址）：
    POST /api/v1/messages      一条推送 = tab + 子窗口列表（replace/append/upsert）
    POST /api/v1/tabs          upsert 标签
    POST /api/v1/panels        upsert 面板
    POST /api/v1/publish       事实行，兼容 stock-dashboard PR237 的 payload
    POST /api/v1/sync          分布式 → 主服务器整包同步
    POST /api/v1/servers       节点心跳
    GET  /api/v1/drain         按游标拉取某节点的事实行

设计约束
────────
- 主 Server：``state`` 默认全量；接收所有节点的 ``sync``/``publish``。
- 分布式 Server：``state`` 强制只看本机；``sync`` 只在自己向下游推送时用客户端，
  服务端拒绝别的节点往自己同步。
- 所有 SQLite/文件 IO 都丢到 ``asyncio.to_thread``，事件循环不被阻塞。
"""
from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import time
from typing import Any, Dict, List, Optional

from .http import Request, Response
from .model import Label, Message, Panel, facts_from_pr237_payload

API_PREFIXES = ("/api/v1", "/api")
READ_PATHS = ("/", "/dashboard", "/api/v1/health", "/api/v1/events")


def _split(path: str) -> List[str]:
    return [p for p in (path or "/").split("/") if p]


def _match(path: str) -> tuple:
    """把 ``/api/v1/tabs/<id>`` 拆成 (资源, 参数)，同时兼容带不带 /v1。"""
    parts = _split(path)
    if parts and parts[0] == "api":
        parts = parts[1:]
    if parts and parts[0] == "v1":
        parts = parts[1:]
    if not parts:
        return ("dashboard", {})
    head = parts[0]
    rest = parts[1:]
    if head == "tabs" and rest:
        return ("tab", {"tab": rest[0]})
    if head == "panels" and rest:
        return ("panel", {"panel": rest[0]})
    return (head, {})


class DashboardAPI:
    def __init__(self, dashboard, *, token: str = ""):
        self.dash = dashboard
        self.store = dashboard.storage
        self.token = str(token or "")
        self.role = dashboard.role
        self.server_id = dashboard.server_id
        self.started = time.time()

    # ── 鉴权 ──
    def _token_ok(self, req: Request) -> bool:
        if not self.token:
            return True
        got = req.header("x-dashboard-token") or req.header("x-ingest-token")
        if got and got == self.token:
            return True
        return False

    def _write_ok(self, req: Request) -> bool:
        if self.token:
            return self._token_ok(req)
        # 没配 token：只允许本机，避免裸奔在公网上
        return req.loopback

    def _read_ok(self, req: Request) -> bool:
        if not self.token or req.loopback:
            return True
        return self._token_ok(req)

    def _scope(self, req: Request) -> str:
        want = (req.query.get("scope") or req.query.get("server") or "").strip()
        if self.role != "main":
            return self.server_id
        if want in ("", "all", "*"):
            return "all"
        return want

    # ── 入口 ──
    async def handle(self, req: Request) -> Response:
        if req.method == "OPTIONS":
            return Response(status=204)
        path = req.path
        if path in ("/", "/dashboard", "/index.html"):
            return await self._render(req)
        if path.startswith("/files/"):
            return await self._file(req)
        if path in ("/api", "/api/v1"):
            return Response.json({"ok": True, "name": self.dash.name,
                                  "role": self.role, "server": self.server_id,
                                  "version": self.dash.version,
                                  "endpoints": ["/api/v1/state", "/api/v1/tabs",
                                                "/api/v1/panels", "/api/v1/facts",
                                                "/api/v1/messages", "/api/v1/publish",
                                                "/api/v1/sync", "/api/v1/drain",
                                                "/api/v1/events"]})
        if not self._read_ok(req):
            return Response.error("token 不对", 401)

        resource, extra = _match(path)
        try:
            if resource == "health":
                return await self._health()
            if resource == "state":
                return await self._state(req)
            if resource == "tabs":
                return await self._tabs(req)
            if resource == "tab":
                return await self._tab(req, extra["tab"])
            if resource == "panels":
                return await self._panels(req)
            if resource == "panel":
                return await self._panel(req, extra["panel"])
            if resource == "facts":
                return await self._facts(req)
            if resource == "events":
                return await self._events(req)
            if resource == "messages":
                return await self._post(req, self._write_message)
            if resource in ("titles", "labels"):
                return await self._post(req, self._write_label)
            if resource == "publish":
                return await self._post(req, self._publish)
            if resource == "sync":
                if req.method == "GET":
                    return await self._sync_state(req)
                if path.rstrip("/").endswith("/retry"):
                    return await self._post(req, self._retry)
                return await self._post(req, self._sync)
            if resource == "servers":
                return await self._post(req, self._server)
            if resource == "drain":
                return await self._drain(req)
        except Exception as e:                                    # noqa: BLE001
            return Response.error("%s: %s" % (type(e).__name__, str(e)[:300]), 500)
        return Response.error("没有这个接口：%s" % path, 404)

    async def _post(self, req: Request, fn) -> Response:
        if req.method != "POST":
            return Response.error("只支持 POST", 405)
        if not self._write_ok(req):
            return Response.error("写接口需要 token（X-Dashboard-Token）", 401)
        return await fn(req.json(), req)

    # ── 读 ──
    async def _health(self) -> Response:
        health = await asyncio.to_thread(self.store.health)
        return Response.json({"ok": True, "name": self.dash.name,
                              "role": self.role, "server": self.server_id,
                              "version": self.dash.version,
                              "uptime": round(time.time() - self.started, 1),
                              "storage": health})

    async def _state(self, req: Request) -> Response:
        scope = self._scope(req)
        state = await asyncio.to_thread(self.dash.state, scope)
        return Response.json(state)

    async def _tabs(self, req: Request) -> Response:
        scope = self._scope(req)
        tabs = await asyncio.to_thread(self.dash.tabs, scope)
        return Response.json({"tabs": tabs, "scope": scope,
                              "revision": await asyncio.to_thread(self.store.revision)})

    async def _tab(self, req: Request, tab_id: str) -> Response:
        got = await asyncio.to_thread(self.dash.tab, tab_id)
        if not got:
            return Response.error("没有这个标签：%s" % tab_id, 404)
        return Response.json(got)

    async def _panels(self, req: Request) -> Response:
        tab_id = (req.query.get("tab") or req.query.get("label") or "").strip()
        if not tab_id:
            return Response.error("缺少 tab 参数", 400)
        got = await asyncio.to_thread(self.dash.tab, tab_id)
        if not got:
            return Response.error("没有这个标签：%s" % tab_id, 404)
        return Response.json({"tab": tab_id, "panels": got["panels"]})

    async def _panel(self, req: Request, panel_key: str) -> Response:
        # 面板 key 允许 "tab/panel" 或单独 panel id
        if "/" in panel_key:
            tab_id, pid = panel_key.split("/", 1)
            got = await asyncio.to_thread(self.dash.tab, tab_id)
            for p in (got or {}).get("panels", []):
                if p.get("id") == pid:
                    return Response.json(p)
        return Response.error("没有这个面板：%s" % panel_key, 404)

    async def _facts(self, req: Request) -> Response:
        try:
            limit = int(req.query.get("limit") or 500)
        except ValueError:
            limit = 500
        rows = await asyncio.to_thread(
            self.dash.facts, req.query.get("domain") or "",
            req.query.get("since") or "", max(1, min(limit, 5000)))
        return Response.json({"facts": rows, "count": len(rows)})

    async def _events(self, req: Request) -> Response:
        try:
            since = int(req.query.get("since") or 0)
        except ValueError:
            since = 0
        try:
            timeout = float(req.query.get("timeout") or 25)
        except ValueError:
            timeout = 25.0
        timeout = max(1.0, min(timeout, 60.0))
        rev = await asyncio.to_thread(self.store.wait, since, timeout)
        return Response.json({"revision": rev, "changed": rev > since,
                              "role": self.role, "server": self.server_id})

    async def _file(self, req: Request) -> Response:
        """只读静态产物：限于子类配置的 files_roots，防止读到仓库里的密钥。"""
        rel = req.path[len("/files/"):].lstrip("/")
        rel = os.path.normpath(rel).lstrip("./")
        if not rel or rel.startswith("..") or os.path.isabs(rel):
            return Response.error("路径不合法", 400)
        allow = {".html", ".htm", ".png", ".jpg", ".jpeg", ".webp", ".svg",
                 ".json", ".csv", ".pdf", ".md", ".txt"}
        ext = os.path.splitext(rel)[1].lower()
        if ext not in allow:
            return Response.error("不支持的文件类型", 403)
        for root in getattr(self.dash, "files_roots", []):
            full = os.path.realpath(os.path.join(root, rel))
            if not full.startswith(os.path.realpath(root) + os.sep):
                continue
            if os.path.isfile(full) and os.path.getsize(full) <= 50 * 1024 * 1024:
                ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
                with open(full, "rb") as f:
                    body = f.read()
                return Response(status=200, body=body,
                                headers={"Content-Type": ctype,
                                         "Cache-Control": "no-cache"})
        return Response.error("文件不存在", 404)

    async def _render(self, req: Request) -> Response:
        scope = self._scope(req)
        html = await asyncio.to_thread(self.dash.render, scope)
        return Response.html(html)

    async def _drain(self, req: Request) -> Response:
        server = req.query.get("server") or self.server_id
        if self.role != "main" and server != self.server_id:
            return Response.error("只有主服务器能 drain 其他节点", 403)
        if not self._read_ok(req):
            return Response.error("token 不对", 401)
        since = req.query.get("since") or ""
        try:
            limit = int(req.query.get("limit") or 500)
        except ValueError:
            limit = 500
        rows = await asyncio.to_thread(self.dash.facts, "", since, max(1, min(limit, 5000)),
                                       server)
        return Response.json({"server": server, "since": since, "facts": rows,
                              "count": len(rows)})

    async def _sync_state(self, req: Request) -> Response:
        """同步账本：某天 / 某 domain 的数据到底同步到 Server 没有。"""
        server = req.query.get("server") or ""
        if self.role != "main":
            server = self.server_id
        got = await asyncio.to_thread(
            self.dash.sync_status,
            date=req.query.get("date") or "",
            domain=req.query.get("domain") or "",
            status=req.query.get("status") or "",
            server=server)
        return Response.json({"ok": True, "role": self.role, **got})

    async def _retry(self, payload: Any, req: Request) -> Response:
        payload = payload if isinstance(payload, dict) else {}
        date = payload.get("date") or req.query.get("date") or ""
        domain = payload.get("domain") or req.query.get("domain") or ""
        got = await asyncio.to_thread(self.dash.sync_pending,
                                      date=date, domain=domain, force=True)
        return Response.json({"ok": True, **got})

    # ── 写 ──
    async def _write_message(self, payload: Any, req: Request) -> Response:
        msg = Message.from_dict(payload if isinstance(payload, dict) else {})
        if not msg.tab_id:
            return Response.error("缺少 tab_id / tab.id", 400)
        if not msg.server_id:
            msg.server_id = req.header("x-dashboard-server") or self.server_id
        got = await asyncio.to_thread(self.dash.write_message, msg)
        return Response.json({"ok": True, **got}, 201)

    async def _write_label(self, payload: Any, req: Request) -> Response:
        payload = payload if isinstance(payload, dict) else {}
        if "label" in payload and isinstance(payload["label"], dict):
            payload = payload["label"]
        label = Label(**{k: payload[k] for k in payload
                         if k in Label.__dataclass_fields__}).clean()
        if not label.server_id:
            label.server_id = req.header("x-dashboard-server") or self.server_id
        await asyncio.to_thread(self.dash.register_label, label)
        return Response.json({"ok": True, "label": label.id}, 201)

    async def _publish(self, payload: Any, req: Request) -> Response:
        payload = payload if isinstance(payload, dict) else {}
        payload.setdefault("server", req.header("x-dashboard-server") or self.server_id)
        got = await asyncio.to_thread(self.dash.publish_payload, payload)
        return Response.json({"ok": True, **got}, 201)

    async def _sync(self, payload: Any, req: Request) -> Response:
        if self.role != "main":
            return Response.error("只有主服务器接收同步", 403)
        payload = payload if isinstance(payload, dict) else {}
        server = ((payload.get("server") or {}).get("id")
                  if isinstance(payload.get("server"), dict)
                  else payload.get("server"))
        server = server or req.header("x-dashboard-server") or "distributed"
        got = await asyncio.to_thread(self.dash.ingest_sync, payload, server)
        return Response.json({"ok": True, "server": server, **got}, 201)

    async def _server(self, payload: Any, req: Request) -> Response:
        payload = payload if isinstance(payload, dict) else {}
        got = await asyncio.to_thread(self.dash.touch_server, payload)
        return Response.json({"ok": True, **got}, 201)
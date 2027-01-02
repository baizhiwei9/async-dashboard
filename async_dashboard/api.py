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
import base64
import hmac
import json
import mimetypes
import os
import time
from typing import Any, Dict, List, Optional
from urllib.parse import unquote

from .bundles import IMAGE_EXT, WEB_EXT, BundleError, _sniff_kind
from .http import Request, Response
from .model import Label, Message, Panel, facts_from_pr237_payload

API_PREFIXES = ("/api/v1", "/api")
READ_PATHS = ("/", "/dashboard", "/api/v1/health", "/api/v1/events")


def _split(path: str) -> List[str]:
    return [p for p in (path or "/").split("/") if p]


def _query_bool(raw, default: bool = True) -> bool:
    """解析布尔（查询串/JSON 都收），字符串 "false"/"0"/"no" 一律当 False。"""
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() not in ("0", "false", "no", "off")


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
    if head == "panels" and rest[:1] == ["purge"]:
        return ("panels_purge", {})
    if head == "panels" and rest:
        return ("panel", {"panel": rest[0]})
    return (head, {})


class DashboardAPI:
    def __init__(self, dashboard, *, token: str = "", password: str = ""):
        self.dash = dashboard
        self.store = dashboard.storage
        self.token = str(token or "")
        from .settings import normalize_machine_tokens
        self.machine_tokens = normalize_machine_tokens(
            getattr(dashboard, "machine_tokens", None))
        from .gate import PageGate
        self.gate = PageGate(password)
        self.role = dashboard.role
        self.server_id = dashboard.server_id
        self.started = time.time()

    # ── 鉴权：admin token / 按机器名的密钥 / 每客户端独立密钥 ──
    def _token_given(self, req: Request) -> str:
        """请求带来的 token；``cid:secret`` 形态属于客户端密钥，不在这里认。"""
        tok = (req.header("x-dashboard-token")
               or req.header("x-ingest-token") or "").strip()
        if tok:
            return tok
        auth = req.header("authorization")
        if auth.lower().startswith("bearer "):
            val = auth[7:].strip()
            if val and ":" not in val:
                return val
        return ""

    def _admin_ok(self, req: Request) -> bool:
        if not self.token:
            # 没配 token 时只信任「真本机直连」：反代转进来的 loopback 也算远端
            # （issue #41 / #24）。
            return req.local_trusted
        got = self._token_given(req)
        return bool(got) and hmac.compare_digest(got, self.token)

    def _client_of(self, req: Request) -> Optional[dict]:
        cid = req.header("x-dashboard-client")
        secret = req.header("x-dashboard-secret")
        auth = req.header("authorization")
        if auth.lower().startswith("bearer "):
            val = auth[7:].strip()
            if ":" in val and not (cid and secret):
                cid, secret = val.split(":", 1)
            elif not secret:
                secret = val
        if not cid or not secret:
            return None
        return self.dash.keys.verify(cid, secret)

    def _machine_hits(self, req: Request) -> list:
        """这把 token 命中了哪几台机器（常数时间逐把比）。

        命中多台 = 多台机器共用一把密钥（当前 NAS/DockerMate/扣子 就是这种）。
        全量遍历而不是「查到就返回」，避免时序上泄露「前面还有几台同名」。
        """
        tok = self._token_given(req)
        if not tok or not self.machine_tokens:
            return []
        hits = []
        for name, secret in self.machine_tokens.items():
            if secret and hmac.compare_digest(tok, secret):
                hits.append(name)
        return sorted(hits)

    def _machine_of(self, req: Request):
        """返回 ``(机器名, 错误说明)``；共用密钥时用 X-Dashboard-Server 选机器。"""
        hits = self._machine_hits(req)
        if not hits:
            return "", ""
        if len(hits) == 1:
            return hits[0], ""
        claim = str(req.header("x-dashboard-server") or "").strip()
        if claim in hits:
            return claim, ""
        return "", ("这把密钥被 %d 台机器共用（%s），请用 X-Dashboard-Server "
                    "指明机器名" % (len(hits), "、".join(hits)))

    def _write_ok(self, req: Request) -> bool:
        return (self._admin_ok(req) or bool(self._client_of(req))
                or bool(self._machine_of(req)[0]))

    def _read_ok(self, req: Request) -> bool:
        # 本机直连永远可信（页面渲染、本机脚本）；完全没配密钥时自托管内部
        # 用也保持开放。一旦配了 admin token 或机器密钥，远程拉数据就必须带。
        # 反代转进来的 127.0.0.1 不算本机（issue #41 / #24）。
        if req.local_trusted:
            return True
        if not self.token and not self.machine_tokens:
            return True
        return (self._admin_ok(req) or bool(self._client_of(req))
                or bool(self._machine_of(req)[0]))

    def _writer_name(self, req: Request) -> str:
        """谁在写：客户端密钥 > 机器密钥 > X-Dashboard-Server > 本机/远端 IP。

        本机直连且没带机器头时用 dashboard 自己的机器名，否则本机上传的
        tab 会分到一个 "127.0.0.1" 组，和「本机」对不上。
        """
        client = self._client_of(req)
        if client:
            return str(client.get("machine") or client.get("id") or "")
        machine, _ = self._machine_of(req)
        if machine:
            return self._canon(name=machine)
        given = str(req.header("x-dashboard-server") or "")
        if given:
            return self._canon(name=given)
        if self._admin_ok(req):
            # 管理 token 是运维口：没指明机器时算中心自己，别落到 IP 上。
            return str(self.dash.machine or self.dash.server_id or "")
        if req.local_trusted:
            return str(self.dash.machine or self.dash.server_id)
        return str(req.remote or "")

    def _canon(self, name: str) -> str:
        """把机器名对齐到白名单里的写法；不在名单里原样返回（由拒绝逻辑判定）。"""
        from .settings import canon_machine
        got = canon_machine(name, getattr(self.dash, "allowed_machines", None) or [])
        return got or str(name or "").strip()

    def _machine_refusal(self, req: Request):
        """写操作前查机器名白名单；不在名单里返回 403，否则 ``None``。"""
        allowed = getattr(self.dash, "allowed_machines", None) or []
        if not allowed:
            return None
        name = self._writer_name(req)
        if self.dash.machine_allowed(name):
            return None
        return Response.json({
            "ok": False, "error": "machine_not_allowed",
            "machine": name, "allowed": list(allowed),
            "message": "机器名 %s 不在白名单里，只允许：%s"
                       % (name or "(空)", "、".join(allowed)),
        }, status=403)

    def _busy_response(self, kind: str = "") -> Response:
        """写文件忙：429 + Retry-After，让客户端排重试而不是硬等。"""
        st = self.dash.write_busy()
        wait = int(st.get("retry_after") or 300)
        body = {"ok": False, "busy": True, "reason": "file_write_in_progress",
                "kind": st.get("kind") or kind, "retry_after": wait,
                "message": "服务端正在写文件，%d 秒后再试" % wait}
        resp = Response.json(body, status=429)
        resp.headers["Retry-After"] = str(wait)
        return resp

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
        if path == "/login":
            return await self._login(req)
        if path.rstrip("/") in ("/api/v1/health", "/api/health"):
            return await self._health()
        # 口令门：只挡「看」；本机回环也要登录（脚本可用 token / 机器密钥 / 客户端密钥绕过）
        if self.gate.enabled and not self.gate.check(req):
            authed = ((bool(self.token) and self._admin_ok(req))
                      or bool(self._machine_hits(req))
                      or bool(self._client_of(req)))
            if not authed:
                if req.method == "GET" and (path in ("/", "/dashboard", "/index.html")
                                            or path.startswith("/files/")
                                            or path.startswith("/assets/private/")):
                    return Response.html(self.gate.login_page(), 401)
                return Response.error("需要口令：先 POST /login 拿 Cookie", 401)
        # 写操作必须能落到唯一的机器名下：多台机器共用一把密钥时，
        # 用 X-Dashboard-Server 指明是哪台，否则写入会分错组/冒充别台。
        if (req.method not in ("GET", "HEAD", "OPTIONS")
                and not (bool(self.token) and self._admin_ok(req))):
            _, problem = self._machine_of(req)
            if problem:
                return Response.error(problem, 400)
        # 机器名白名单：只认配置里的那几台（大小写不敏感）。别人拿旧机器名
        # / 随手写个名字推上来一律拒绝，别让它污染看板。
        if req.method not in ("GET", "HEAD", "OPTIONS"):
            refused = self._machine_refusal(req)
            if refused is not None:
                return refused
        if path in ("/", "/dashboard", "/index.html"):
            return await self._render(req)
        if path.startswith("/assets/private/"):
            return await self._assets_private(req)
        if path.startswith("/files/bundles/"):
            return await self._bundle_file(req)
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
                                                "/api/v1/changes",
                                                "/api/v1/bundles", "/api/v1/embeds",
                                                "/api/v1/panels/purge",
                                                "/api/v1/datasets",
                                                "/api/v1/images", "/api/v1/blobs/<sha256>",
                                                "/api/v1/write-status",
                                                "/api/v1/events",
                                                "/files/bundles/<tab>/<path>",
                                                "/assets/private/<tab>/<path>"]})
        if path.startswith("/api/v1/clients") or path.startswith("/api/clients"):
            return await self._clients(req)
        if path.startswith("/api/v1/machines") or path.startswith("/api/machines"):
            return await self._machines(req)
        if path.rstrip("/") in ("/api/v1/write-status", "/api/write-status"):
            if not self._read_ok(req):
                return Response.error("密钥/token 不对", 401)
            return Response.json({"ok": True, **self.dash.write_busy()})
        if path.startswith("/api/v1/blobs") or path.startswith("/api/blobs"):
            return await self._blobs(req)
        if path.startswith("/api/v1/images") or path.startswith("/api/images"):
            return await self._images(req)
        if path.startswith("/api/v1/embeds") or path.startswith("/api/embeds"):
            return await self._embeds(req)
        if path.startswith("/api/v1/bundles") or path.startswith("/api/bundles"):
            return await self._bundles(req)
        if path.startswith("/api/v1/datasets") or path.startswith("/api/datasets"):
            return await self._datasets(req)
        if not self._read_ok(req):
            return Response.error("密钥/token 不对", 401)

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
            if resource == "panels_purge":
                return await self._panels_purge(req)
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
            if resource == "changes":
                return await self._changes(req)
        except Exception as e:                                    # noqa: BLE001
            return Response.error("%s: %s" % (type(e).__name__, str(e)[:300]), 500)
        return Response.error("没有这个接口：%s" % path, 404)

    async def _post(self, req: Request, fn) -> Response:
        if req.method != "POST":
            return Response.error("只支持 POST", 405)
        if not self._write_ok(req):
            return Response.error("写接口需要 token（X-Dashboard-Token）", 401)
        return await fn(req.json(), req)

    # ── 数据集同步：/api/v1/datasets（POST gzip JSON；GET 反向拉取）──
    async def _datasets(self, req: Request) -> Response:
        from .dataset_sync import DatasetError, decode_dataset

        parts = _split(req.path)
        if parts and parts[0] == "api":
            parts = parts[1:]
        if parts and parts[0] == "v1":
            parts = parts[1:]
        rest = parts[1:] if parts and parts[0] == "datasets" else []

        if req.method == "POST":
            if rest == ["purge"]:
                if not self._admin_ok(req):
                    return Response.error("清理接口需要 admin token", 401)
                got = await asyncio.to_thread(self.dash.purge_datasets)
                return Response.json({"ok": True, **got})
            if rest:
                return Response.error("数据接口只支持 POST /api/v1/datasets", 404)
            if not self._write_ok(req):
                return Response.error("写接口需要 token（X-Dashboard-Token）", 401)
            busy = self.dash.write_busy()
            if busy.get("busy"):
                return self._busy_response("dataset")
            try:
                payload = decode_dataset(req.body,
                                         req.header("content-encoding") or "")
                got = await asyncio.to_thread(
                    self.dash.ingest_dataset, payload,
                    machine=self._writer_name(req))
            except DatasetError as e:
                return Response.json({
                    "ok": False, "error": e.code,
                    "message": e.message, "skipped": e.status == 409,
                }, status=e.status)
            except Exception as e:                            # noqa: BLE001
                return Response.error("%s: %s" % (type(e).__name__,
                                                  str(e)[:300]), 500)
            return Response.json(got)

        if req.method != "GET":
            return Response.error("只支持 GET / POST", 405)
        if not self._read_ok(req):
            return Response.error("密钥/token 不对", 401)
        if not rest:
            rows = await asyncio.to_thread(
                self.dash.list_datasets,
                task=req.query.get("task") or "",
                dataset=req.query.get("dataset") or "",
                machine=req.query.get("machine") or "",
                data_date=req.query.get("date") or req.query.get("data_date") or "",
                include_rows=_query_bool(req.query.get("include_rows"), False),
            )
            return Response.json({"ok": True, "datasets": rows,
                                  "count": len(rows)})
        if len(rest) == 2:
            got = await asyncio.to_thread(
                self.dash.get_dataset, rest[0], rest[1],
                machine=req.query.get("machine") or "",
                data_date=req.query.get("date") or req.query.get("data_date") or "",
                include_rows=_query_bool(req.query.get("include_rows"), True),
            )
            if not got:
                return Response.json({"ok": False, "error": "dataset_not_found",
                                      "message": "没有这份数据集"},
                                     status=404)
            return Response.json({"ok": True, "dataset": got})
        return Response.error("数据接口路径不对", 404)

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
        machine = req.query.get("machine") or ""
        state = await asyncio.to_thread(self.dash.state, scope, machine)
        return Response.json(state)

    async def _tabs(self, req: Request) -> Response:
        scope = self._scope(req)
        machine = req.query.get("machine") or ""
        tabs = await asyncio.to_thread(self.dash.tabs, scope, machine)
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

    async def _panels_purge(self, req: Request) -> Response:
        """POST /api/v1/panels/purge[?days=N] 立刻清理到期文字面板。"""
        if req.method != "POST":
            return Response.error("只支持 POST", 405)
        if not self._write_ok(req):
            return Response.error("清理需要 token（X-Dashboard-Token）", 401)
        days = req.query.get("days")
        if days in (None, ""):
            try:
                payload = req.json() if isinstance(req.json(), dict) else {}
            except Exception:                                  # noqa: BLE001
                payload = {}
            days = payload.get("days")
        try:
            days = int(float(str(days).strip())) if days not in (None, "") else None
        except (TypeError, ValueError):
            days = None
        got = await asyncio.to_thread(self.dash.purge_panels, days)
        got.update(ok=True)
        return Response.json(got)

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

    async def _bundles(self, req: Request) -> Response:
        """HTML 压缩包：**tab 是 key，zip 是 value**。

        POST   /api/v1/bundles/<tab>?panel=<K2>   body=任意 Blob（zip/gzip/HTML 原始字节，或 JSON）
        POST   /api/v1/bundles/purge              立刻清理到期的网页包（运维口）
        GET    /api/v1/bundles                    列表
        GET    /api/v1/bundles/<tab>[?panel=<K2>] 元信息
        GET    /api/v1/bundles/<tab>/download[?panel=<K2>]  下载 zip
        DELETE /api/v1/bundles/<tab>[?panel=<K2>] 删除

        两级 key：``<tab>`` 是 K1（标签页），``panel`` 是 K2（页里的嵌入窗口）。
        不传 K2 就是老行为（一个 tab 一个网页包）。

        **Blob 直接收**：body 不需要声明 Content-Type，服务端按内容识别 zip /
        gzip / HTML；认不出来的二进制返回 400。一次性 Blob（每天重传）加
        ``?retention_days=1``（最长 7 天），到期自动撤掉窗口；普通日报不传则永久保留。
        """
        parts = _split(req.path)
        rest = parts[3:] if len(parts) > 3 else []
        if rest[:1] == ["purge"]:                      # 到期网页包清理（服务端运维口）
            if req.method != "POST":
                return Response.error("只支持 POST", 405)
            if not self._write_ok(req):
                return Response.error("清理需要 token（X-Dashboard-Token）", 401)
            got = await asyncio.to_thread(self.dash.purge_bundles)
            got.update(ok=True)
            return Response.json(got)
        tab = rest[0] if rest else ""
        action = rest[1] if len(rest) > 1 else ""
        key2 = str(req.query.get("panel") or req.query.get("panel_key") or "").strip()
        if req.method == "GET":
            if not self._read_ok(req):
                return Response.error("密钥/token 不对", 401)
            if not tab:
                got = await asyncio.to_thread(self.dash.bundles.browse)
                return Response.json({"ok": True, "bundles": got, "count": len(got)})
            if action == "download":
                data = await asyncio.to_thread(self.dash.bundles.data, tab, key2,
                                               self._writer_name(req))
                if not data:
                    return Response.error("没有这个压缩包", 404)
                return Response(status=200, body=data,
                                headers={"Content-Type": "application/zip",
                                         "Content-Disposition":
                                             'attachment; filename="%s.zip"' % tab,
                                         "Cache-Control": "no-cache"})
            info = await asyncio.to_thread(self.dash.bundles.info, tab, key2,
                                            self._writer_name(req))
            if not info:
                return Response.error("没有这个压缩包", 404)
            return Response.json({"ok": True, "bundle": info})
        if not self._write_ok(req):
            return Response.error("写接口需要 token（X-Dashboard-Token）", 401)
        if not tab:
            return Response.error("缺少 tab", 400)
        if req.method == "DELETE":
            writer = self._writer_name(req)
            ok = await asyncio.to_thread(self.dash.bundles.delete, tab, key2, writer)
            base = "%s/%s" % (tab, key2) if key2 else tab
            self.dash._tombstone("bundle", base, writer or self.dash.machine,
                                 tab=tab, panel=key2)
            return Response.json({"ok": True, "deleted": ok, "key": tab,
                                  "key2": key2})
        if req.method != "POST":
            return Response.error("只支持 GET/POST/DELETE", 405)
        if not self.dash.write_gate.try_enter("bundle"):
            return self._busy_response("bundle")
        writer = self._writer_name(req)
        existed = bool(self.dash.bundles.has(tab, origin=writer))  # 只看 key，不看标题
        panel = key2
        pid_guess = panel or ("bundle__%s" % tab)
        panel_existed = self.dash.panel_exists(tab, pid_guess, writer)
        entry = req.query.get("entry") or "index.html"
        title = req.query.get("title") or ""
        data_time = req.query.get("data_time") or ""
        retention = req.query.get("retention_days") or req.query.get("ttl_days") or 0
        source = str(req.query.get("source") or "").strip()
        data_date = str(req.query.get("data_date") or req.query.get("date") or "").strip()
        store_blob = _query_bool(req.query.get("store_blob"), True)
        raw = req.body or b""
        if "json" in (req.header("content-type") or "").lower():
            payload = req.json() if isinstance(req.json(), dict) else {}
            entry = str(payload.get("entry") or entry)
            title = str(payload.get("title") or title)
            panel = str(payload.get("panel") or payload.get("panel_key") or panel)
            data_time = str(payload.get("data_time") or data_time)
            retention = (payload.get("retention_days") or payload.get("ttl_days")
                         or retention)
            source = str(payload.get("source") or source).strip()
            data_date = str(payload.get("data_date") or payload.get("date")
                            or data_date).strip()
            if "store_blob" in payload:
                store_blob = _query_bool(payload.get("store_blob"), True)
            # value 不一定是压缩包：zip 的 base64、HTML 的 base64、HTML 原文/转义都收，
            # 具体解码交给 BundleStore（zip 魔数 / base64 / html.unescape 自动识别）
            for key in ("zip_b64", "content_b64", "html_b64", "html", "content", "value"):
                if payload.get(key):
                    raw = payload.get(key)
                    break
        try:
            info = await asyncio.to_thread(self.dash.put_bundle, tab, raw,
                                           entry=entry, title=title,
                                           panel=panel, retention_days=retention,
                                           source=source, data_date=data_date,
                                           data_time=data_time,
                                           store_blob=store_blob,
                                           machine=self._writer_name(req))
        except BundleError as e:
            return Response.error(str(e), 400)
        finally:
            self.dash.write_gate.leave()
        key2 = str(info.get("key2") or "")
        body = {"ok": True, "bundle": info,
                "key": tab, "key2": key2,
                # 标签页是这次上传时凭空建的吗（客户端据此提醒 tab_id 可能拼错）
                "tab_auto_created": bool(info.get("tab_auto_created")),
                "page": info.get("page") or "/files/bundles/%s/%s"
                % (info["tab"], info["entry"])}
        if panel_existed:
            body.update(exists=True, panel_exists=True,
                        message="本地已有该 tab key=%s / 窗口 key=%s（网页包），已覆盖"
                                % (tab, key2))
        elif existed and panel:
            body.update(exists=True, panel_exists=False,
                        message="该 tab key=%s 已有内容；窗口 key=%s 是新增"
                                % (tab, key2))
        elif existed:
            body.update(exists=True,
                        message="本地已有该 tab key=%s（网页包），已覆盖" % tab)
        if existed and (panel_existed or not panel):
            # 提醒里写「任务/页面标题」，不是入口文件名（index.html）。
            # 优先用本次请求的 title；没带就回退到库里该窗口的标题；再退到
            # 窗口/标签 key。entry 只用于打包/访问，不进提醒文案。
            notify_title = str(title or "").strip()
            if not notify_title:
                panel_doc = await asyncio.to_thread(
                    self.dash._panel_for, tab, pid_guess, writer) or {}
                notify_title = str(panel_doc.get("title") or "").strip()
            body["notify"] = await asyncio.to_thread(
                self.dash.note_duplicate_write, writer, tab,
                "bundle", True, notify_title or key2 or tab, key2)
        return Response.json(body)

    async def _images(self, req: Request) -> Response:
        """图片：**不要求 HTML 入口页**，客户端产图直接推上来。

        POST   /api/v1/images/<tab>?name=<文件名>&date=<YYYY-MM-DD>   body=图片原始字节
        POST   /api/v1/images/<tab>?name=<文件名>&raw=1  原始附件（任意扩展名，跳过嗅探/JSON）
        POST   /api/v1/images/<tab>                    JSON {"images":[{"name":..,"b64":..}],"title":..}
        GET    /api/v1/images[?tab=..]                 列表（带 /files 可访问 URL、available）
        GET    /api/v1/images/<tab>                    某个 tab 下的图片
        DELETE /api/v1/images/<tab>/<文件名>           删除

        与 bundle 的区别：bundle 要求 zip 里必须有 index.html，图片只是附件；这里
        只有图片也能单独成为一页（自动注册 ``image`` 窗口）。

        服务端保留期：``POST /api/v1/images/purge`` 立即清掉超过保留期的图；
        保留天数默认 28 天（上限 28，``AsyncDashboard(image_retention_days=...)`` /
        ``ASYNC_DASHBOARD_IMAGE_RETENTION_DAYS`` / CLI ``--image-retention-days``）；
        要按日回看一个月的看板默认 28 天；面板文字保留期走
        ``POST /api/v1/panels/purge`` / ``ASYNC_DASHBOARD_PANEL_RETENTION_DAYS``。

        ``date``（或 JSON 里的 ``data_date``）记这张图的数据/产生日期，和收图时间
        分开；历史补推的图 ``uploaded_at`` 是今天但 ``data_date`` 可以是一个月前。
        GET 列表里的 ``available`` 表示服务端当前是否真能读到文件，客户端据此
        只补推缺失的图，已有且可读的不重复覆盖。
        """
        parts = _split(req.path)
        # 路径段默认不解码：客户端 quote(name, safe="") 上传，名字带中文/空格/
        # 斜杠时只有解码后才能和库里的 name 对上（#87 P2-1）。查询参数已由 HTTP 层解码。
        rest = [unquote(p) for p in parts[3:]] if len(parts) > 3 else []
        if rest[:1] == ["purge"]:                      # 保留期清理（服务端运维口）
            if req.method != "POST":
                return Response.error("只支持 POST", 405)
            if not self._write_ok(req):
                return Response.error("清理需要 token（X-Dashboard-Token）", 401)
            got = await asyncio.to_thread(self.dash.purge_images)
            got.update(ok=True, retention_days=self.dash.image_retention_days)
            return Response.json(got)
        tab = rest[0] if rest else ""
        tab = tab or str(req.query.get("tab") or "")
        if req.method == "GET":
            if not self._read_ok(req):
                return Response.error("密钥/token 不对", 401)
            # ``GET /api/v1/images/<tab>/<name>``：单文件回读，``web get`` 走这条。
            # 只看 ``rest[0]`` 会把文件名丢掉、回一个列表 JSON，网页本体永远取不回（#34）。
            if len(rest) > 1:
                name = "/".join(rest[1:])
                rows = await asyncio.to_thread(self.dash.images, tab)
                doc = next((d for d in rows
                            if str(d.get("name") or "") == name), {})
                origin = self.dash.origin_of(doc) if doc else ""
                full, err = await asyncio.to_thread(
                    self.dash.bundles._file_existing, tab, name, "", origin)
                if err or not full:
                    return Response.error("没有这个附件：%s" % name, 404)
                return await self._serve_static(
                    full, allow_raw=bool(doc.get("raw")))
            got = await asyncio.to_thread(self.dash.images, tab)
            for doc in got:
                doc["url"] = self.dash.bundle_url(self.dash.origin_of(doc),
                                                  str(doc.get("tab") or ""), "",
                                                  str(doc.get("name") or ""))
                try:
                    full, err = self.dash.bundles._file_existing(
                        str(doc.get("tab") or ""), str(doc.get("name") or ""),
                        "", self.dash.origin_of(doc))
                    doc["available"] = bool(full) and not err
                except Exception:                          # noqa: BLE001
                    doc["available"] = None
            return Response.json({"ok": True, "tab": tab, "images": got,
                                  "count": len(got),
                                  "retention_days": self.dash.image_retention_days})
        if not self._write_ok(req):
            return Response.error("写接口需要 token（X-Dashboard-Token）", 401)
        if not tab:
            return Response.error("缺少 tab", 400)
        if req.method == "DELETE":
            name = ("/".join(rest[1:]) if len(rest) > 1
                    else str(req.query.get("name") or ""))
            if not name:
                return Response.error("缺少图片名", 400)
            ok = await asyncio.to_thread(self.dash.delete_image, tab, name,
                                         self._writer_name(req))
            return Response.json({"ok": True, "deleted": bool(ok)})
        if req.method != "POST":
            return Response.error("只支持 GET/POST/DELETE", 405)
        # 兼容只有图片接口的部署：HTML / zip / gzip 走同一个 POST 也收，
        # 按网页包处理（解包、注册 htmlzip 窗口），不再回 400。要在进写闸门
        # 之前分流，否则 _bundles 再进一次闸门会被当成「忙」。
        # ``?blob=1`` 保留原来的 blob 语义（``web push`` 内联后的自包含 HTML
        # 靠它当图片附件读回），不参与网页包分流。
        # ``?raw=1`` 是原始附件模式（归档分片/清单）：任意扩展名的原始字节，
        # 跳过扩展名白名单、内容嗅探与 JSON 批量分支，平铺落盘不建窗口（#98）。
        raw_name = str(req.query.get("name") or "")
        raw_body = req.body or b""
        wants_blob = str(req.query.get("blob") or "").lower() in ("1", "true", "yes")
        wants_raw = str(req.query.get("raw") or "").lower() in ("1", "true", "yes")
        if (not wants_blob and not wants_raw and raw_name
                and os.path.splitext(raw_name)[1].lower() not in IMAGE_EXT):
            # 老节点转发 ``.html`` 附件时不会带 blob（#87 P1-1）。主站若已有同一
            # tab/name 的 text/html image 行，说明它本来就是附件，继续按附件收；
            # 否则会被当成网页包，建出 htmlzip 窗口且 web get 永远 404。
            ext = os.path.splitext(raw_name)[1].lower()
            prior = next((d for d in self.dash.bundles.images(tab)
                          if str(d.get("name") or "") == raw_name
                          and str(d.get("mime") or "").startswith("text/html")), None)
            # 新 tab / 行被 purge 后没有 prior 行，#87 仍会复发。老节点同步
            # 附件时 ``push_image_sync`` 一律带 ``Content-Type: text/html``；
            # 而 README 里的「只开图片接口的部署」推网页包用 curl --data-binary，
            # 默认不是 text/html。用请求头补上这个区分，保留两条老路径。
            html_attachment_push = (
                ext in WEB_EXT
                and (req.header("content-type") or "").lower().startswith("text/html"))
            if prior or html_attachment_push:
                wants_blob = True
        if (not wants_blob and not wants_raw
                and os.path.splitext(raw_name)[1].lower() not in IMAGE_EXT
                and _sniff_kind(raw_body) in ("zip", "gzip", "html")):
            return await self._bundles(req)
        if not self.dash.write_gate.try_enter("image"):
            return self._busy_response("image")
        writer = self._writer_name(req)
        existed = (bool(self.dash.bundles.images(tab, origin=writer))
                   or self.dash.bundles.has(tab, origin=writer))
        panel = str(req.query.get("panel") or req.query.get("panel_key") or "")
        panel_existed = (self.dash.panel_exists(tab, panel, writer)
                         if panel else False)
        title = str(req.query.get("title") or "")
        data_date = str(req.query.get("date")
                        or req.query.get("data_date") or "")
        files = []
        if wants_raw and raw_name:
            files.append((raw_name, raw_body))
        elif "json" in (req.header("content-type") or "").lower():
            payload = req.json() if isinstance(req.json(), dict) else {}
            title = str(payload.get("title") or title)
            panel = str(payload.get("panel") or payload.get("panel_key") or panel)
            data_date = str(payload.get("data_date") or payload.get("date")
                            or data_date)
            raw_items = payload.get("images")
            if raw_items is None and payload.get("name"):
                raw_items = [payload]
            if not isinstance(raw_items, list):
                return Response.error("JSON 需要 images: [{name, b64}]", 400)
            for item in raw_items:
                if not isinstance(item, dict):
                    return Response.error("images 里每项都要是对象", 400)
                name = str(item.get("name") or "")
                val = str(item.get("b64") or item.get("base64") or item.get("data")
                          or item.get("image_b64") or item.get("content_b64") or "")
                try:
                    data = base64.b64decode(val + "=" * (-len(val) % 4))
                except (ValueError, TypeError):
                    return Response.error("图片 %s 的 base64 解不开" % name, 400)
                files.append((name, data))
        else:
            name = str(req.query.get("name") or "")
            if not name:
                return Response.error("原始图片需要 ?name=文件名", 400)
            files.append((name, req.body or b""))
        try:
            got = await asyncio.to_thread(self.dash.put_images, tab, files,
                                          title=title, panel=panel,
                                          machine=self._writer_name(req),
                                          data_date=data_date,
                                          blob=wants_blob, raw=wants_raw)
        except BundleError as e:
            return Response.error(str(e), 400)
        except ValueError as e:                    # 多图共用 K2 等参数问题
            return Response.error(str(e), 400)
        finally:
            self.dash.write_gate.leave()
        key2 = panel or (got["panels"][0].get("id") if got.get("panels") else "")
        body = {"ok": True, "tab": got["tab"], "key": tab, "key2": key2,
                "count": got["count"],
                "images": got["images"], "panels": got["panels"]}
        if panel_existed:
            body.update(exists=True, panel_exists=True,
                        message="本地已有该 tab key=%s / 窗口 key=%s（图片），已覆盖"
                                % (tab, key2))
        elif existed and panel:
            body.update(exists=True, panel_exists=False,
                        message="该 tab key=%s 已有内容；窗口 key=%s 是新增"
                                % (tab, key2))
        elif existed:
            body.update(exists=True,
                        message="本地已有该 tab key=%s（图片），已覆盖/追加" % tab)
        if existed and (panel_existed or not panel):
            body["notify"] = await asyncio.to_thread(
                self.dash.note_duplicate_write, self._writer_name(req), tab,
                "image", True, title, key2)
        return Response.json(body)

    async def _embeds(self, req: Request) -> Response:
        """嵌入式标签：上传的第二种 —— K2 是页里的那个窗口。

        POST   /api/v1/embeds/<tab>/<key2>   JSON {"url"|"html", "kind", "title", "height"}
        GET    /api/v1/embeds[?tab=<tab>]    列表
        GET    /api/v1/embeds/<tab>/<key2>   单条
        DELETE /api/v1/embeds/<tab>/<key2>   删除

        与 K1 上传（bundle / image）并列：K1 是整页，这里只往页里放一个窗口。
        同 tab 下不同 key2 互不影响；tab+key2 都相同才覆盖。
        """
        parts = _split(req.path)
        rest = parts[3:] if len(parts) > 3 else []
        tab = rest[0] if rest else str(req.query.get("tab") or "")
        key2 = rest[1] if len(rest) > 1 else ""
        key2 = key2 or str(req.query.get("panel") or req.query.get("panel_key") or "")
        if req.method == "GET":
            if not self._read_ok(req):
                return Response.error("密钥/token 不对", 401)
            if tab and key2:
                doc = await asyncio.to_thread(self.dash._panel_for, tab, key2)
                if not doc:
                    return Response.error("没有这个嵌入窗口：%s/%s" % (tab, key2), 404)
                return Response.json({"ok": True, "key": tab, "key2": key2,
                                      "embed": doc})
            rows = []
            for doc in self.dash.storage.list(self.dash.NS_PANEL):
                if not (doc.get("meta") or {}).get("embed"):
                    continue
                if tab and doc.get("label_id") != tab:
                    continue
                rows.append(doc)
            rows.sort(key=lambda d: (str(d.get("label_id") or ""),
                                     int(d.get("order") or 100),
                                     str(d.get("id") or "")))
            return Response.json({"ok": True, "embeds": rows, "count": len(rows),
                                  "key": tab})
        if not self._write_ok(req):
            return Response.error("写接口需要 token（X-Dashboard-Token）", 401)
        if not tab or not key2:
            return Response.error("需要 /api/v1/embeds/<tab>/<key2>", 400)
        if req.method == "DELETE":
            ok = await asyncio.to_thread(self.dash.delete_embed, tab, key2,
                                         self._writer_name(req))
            return Response.json({"ok": True, "deleted": ok, "key": tab,
                                  "key2": key2})
        if req.method != "POST":
            return Response.error("只支持 GET/POST/DELETE", 405)
        payload = req.json() if isinstance(req.json(), dict) else {}
        url = str(payload.get("url") or req.query.get("url") or "")
        html = str(payload.get("html") or payload.get("content") or "")
        kind = str(payload.get("kind") or req.query.get("kind") or "").strip().lower()
        if not kind:
            if html:
                kind = "html"
            elif payload.get("image_url"):
                kind, url = "image", str(payload.get("image_url"))
            else:
                kind = "iframe"
        title = str(payload.get("title") or req.query.get("title") or "")
        height = str(payload.get("height") or req.query.get("height") or "")
        width = str(payload.get("width") or req.query.get("width") or "")
        existed = self.dash.panel_exists(tab, key2)
        try:
            got = await asyncio.to_thread(
                self.dash.put_embed, tab, key2, kind=kind, url=url, html=html,
                title=title, height=height, width=width,
                machine=self._writer_name(req))
        except ValueError as e:
            return Response.error(str(e), 400)
        body = {"ok": True, **got,
                "exists": existed,
                "message": "本地已有该 tab key=%s / 窗口 key=%s（嵌入），已覆盖"
                           % (tab, key2) if existed else
                           "该 tab key=%s 已新建窗口 key=%s（嵌入）" % (tab, key2)}
        if existed:
            body["notify"] = await asyncio.to_thread(
                self.dash.note_duplicate_write, self._writer_name(req), tab,
                "embed", True, title or key2, key2)
        return Response.json(body)

    STATIC_EXT = {".html", ".htm", ".css", ".js", ".mjs", ".json", ".map", ".png",
                  ".jpg", ".jpeg", ".webp", ".svg", ".gif", ".ico", ".csv", ".pdf",
                  ".txt", ".md", ".woff", ".woff2", ".ttf", ".otf"}

    async def _serve_static(self, full: str, *, allow_raw: bool = False) -> Response:
        """把一个解包出来的文件读成 200 响应（白名单/大小/Content-Type 统一在这）。

        ``allow_raw=True`` 给 ``raw=1`` 归档分片/清单这类任意扩展名的原始附件用，
        跳过扩展名白名单（仍受大小上限保护）。
        """
        ext = os.path.splitext(full)[1].lower()
        if not allow_raw and ext not in self.STATIC_EXT:
            return Response.error("不支持的文件类型", 403)
        try:
            if os.path.getsize(full) > 50 * 1024 * 1024:
                return Response.error("文件太大", 413)
            with open(full, "rb") as f:
                body = f.read()
        except OSError:
            return Response.error("读不了文件", 500)
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        return Response(status=200, body=body,
                        headers={"Content-Type": ctype, "Cache-Control": "no-cache"})

    @staticmethod
    def _private_target(rel: str) -> Optional[tuple]:
        """``…/assets/private/<task_key>/<file>`` → (task_key, file)；不是就 None。"""
        norm = str(rel or "").replace("\\", "/").lstrip("/")
        idx = norm.find("assets/private/")
        if idx < 0:
            return None
        rest = norm[idx + len("assets/private/"):]
        if "/" not in rest:
            return None
        task_key, file_rel = rest.split("/", 1)
        if not task_key or not file_rel:
            return None
        return task_key, file_rel

    async def _private_file(self, task_key: str, file_rel: str) -> Response:
        """按 ``assets/private/<task_key>/<file>`` 在解包目录里找图。

        页面里这个路径有两种写法，都要能找到：
        - 文件就在包根目录：``<tab>/<file>``；
        - 压缩包原样保留了旧目录：``<tab>/assets/private/<task_key>/<file>``。
        先找 tab 根目录那一版，再找各 K2 子窗口目录；都找不到才 404。
        """
        keys = await asyncio.to_thread(self.dash.bundles.keys_of, task_key)
        tried = keys or [""]
        candidates = [file_rel]
        nested = "assets/private/%s/%s" % (task_key, file_rel)
        if nested not in candidates:
            candidates.append(nested)
        last_err = "文件不存在"
        for k2 in tried:
            for cand in candidates:
                full, err = await asyncio.to_thread(
                    self.dash.bundle_file, task_key, cand, k2)
                if not err:
                    return await self._serve_static(full)
                last_err = err
        return Response.error(last_err, 404 if "不存在" in last_err else 400)

    async def _assets_private(self, req: Request) -> Response:
        """老页面引图路径兼容：``/assets/private/<task_key>/<文件>``。

        业务页（如 ``house_watch_chart``）在旧服务器上把图放在
        ``assets/private/<task_key>/<文件名>``；搬到本看板后目录结构不变，
        这里按 task_key 找到对应已解包的 bundle 图片直接返回。
        """
        rel = unquote(req.path[len("/assets/private/"):]).lstrip("/")
        if "/" not in rel:
            return Response.error("需要 /assets/private/<task_key>/<文件>", 400)
        task_key, file_rel = rel.split("/", 1)
        return await self._private_file(task_key, file_rel)

    async def _blobs(self, req: Request) -> Response:
        """``GET /api/v1/blobs/<sha256>``：按内容寻址取文件本体（pull 方向）。

        变更流（``/changes``）只带元数据，对端据此拿 ``sha256`` 来这里要字节：
        一次请求一份内容，多台机器/多个窗口引用同一份时天然去重，拿回去还能
        就地核 sha。只读，鉴权与其它读接口一致；没有这个接口的老对端回 404，
        pull 端据此报 ``unsupported``。
        """
        if req.method != "GET":
            return Response.error("只支持 GET", 405)
        if not self._read_ok(req):
            return Response.error("密钥/token 不对", 401)
        parts = _split(req.path)
        sha = (parts[-1] if parts else "").strip().lower()
        if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
            return Response.error("sha256 格式不对（需要 64 位十六进制）", 400)
        got = await asyncio.to_thread(self.dash.blob, sha)
        if not got:
            return Response.error("没有这个 blob", 404)
        return Response(status=200, body=got["data"],
                        headers={"Content-Type": got.get("content_type")
                                                or "application/octet-stream",
                                 "X-Content-Sha256": got["sha256"],
                                 "Cache-Control": "no-cache"})

    async def _bundle_file(self, req: Request) -> Response:
        """解包后的静态文件：``/files/bundles/<tab>/[<K2>/]<path>``。

        带 K2 时路径多一段：先按「第二段是不是已登记的 K2」判断，是就走
        ``<tab>/<key2>/<文件>``，否则仍按老路径 ``<tab>/<文件>`` 解析。

        页面里写相对路径 ``assets/private/<task_key>/<文件>`` 时，浏览器会拼成
        ``<tab>/assets/private/<task_key>/<文件>``；正常解析不到就回落到那个
        task_key 的目录里找，老页面不用改路径。
        """
        rel = unquote(req.path[len("/files/bundles/"):]).lstrip("/")
        if "/" not in rel:
            return Response.error("需要 /files/bundles/<tab>/<文件>", 400)
        origin = ""
        first, rest = rel.split("/", 1)
        if first in await asyncio.to_thread(self.dash.origins) and "/" in rest:
            origin, rel = first, rest
        tab, sub = rel.split("/", 1)
        key2 = ""
        if "/" in sub:
            head, tail = sub.split("/", 1)
            if "." not in head and await asyncio.to_thread(
                    self.dash.bundles.info, tab, head, origin):
                key2, sub = head, tail
        full, err = await asyncio.to_thread(self.dash.bundle_file, tab, sub, key2,
                                            origin)
        if err:
            target = self._private_target(sub)
            if target:
                return await self._private_file(*target)
            return Response.error(err, 404 if "不存在" in err else 400)
        return await self._serve_static(full)

    async def _file(self, req: Request) -> Response:
        """只读静态产物：限于子类配置的 files_roots，防止读到仓库里的密钥。"""
        rel = unquote(req.path[len("/files/"):]).lstrip("/")
        # 先判穿越再 normpath：``normpath("../../x")`` 仍是 ``../../x``，
        # 但接着 ``lstrip("./")`` 会把它剥成 ``x``，等于把越界请求悄悄降级成
        # 根内同名文件。所以顺序必须是「先拒，再规范化，再拒一次」。
        if not rel or rel.startswith("..") or os.path.isabs(rel):
            return Response.error("路径不合法", 400)
        rel = os.path.normpath(rel)
        if not rel or rel in (".", "..") or rel.startswith("..") or os.path.isabs(rel):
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

    async def _login(self, req: Request) -> Response:
        """口令登录：POST password=<口令> → 种 Cookie，302 回看板。"""
        if not self.gate.enabled:
            return Response(status=302, headers={"Location": "/"})
        if req.method != "POST":
            return self.gate.login_response()
        given = ""
        body = req.body.decode("utf-8", "replace")
        if "application/x-www-form-urlencoded" in (req.header("content-type") or ""):
            from urllib.parse import parse_qs
            given = (parse_qs(body).get("password") or [""])[0]
        else:
            payload = req.json()
            given = str((payload if isinstance(payload, dict) else {}).get("password") or "")
        if not self.gate.ok_password(given):
            return self.gate.login_response("口令不对")
        headers = {"Location": "/", **self.gate.cookie_header()}
        return Response(status=302, headers=headers)

    async def _render(self, req: Request) -> Response:
        scope = self._scope(req)
        html = await asyncio.to_thread(self.dash.render, scope)
        return Response.html(html)

    async def _drain(self, req: Request) -> Response:
        server = req.query.get("server") or self.server_id
        if self.role != "main" and server != self.server_id:
            return Response.error("只有主服务器能 drain 其他节点", 403)
        if not self._read_ok(req):
            return Response.error("密钥/token 不对", 401)
        since = req.query.get("since") or ""
        try:
            limit = int(req.query.get("limit") or 500)
        except ValueError:
            limit = 500
        rows = await asyncio.to_thread(self.dash.facts, "", since, max(1, min(limit, 5000)),
                                       server)
        return Response.json({"server": server, "since": since, "facts": rows,
                              "count": len(rows)})

    async def _changes(self, req: Request) -> Response:
        """增量变更（pull 方向）：按 origin + seq 取标签/窗口/事实/图片/墓碑。"""
        if req.method != "GET":
            return Response.error("只支持 GET", 405)
        try:
            since = int(req.query.get("since") or 0)
            limit = int(req.query.get("limit") or 500)
        except ValueError:
            return Response.error("since/limit 必须是整数", 400)
        got = await asyncio.to_thread(self.dash.changes,
                                      req.query.get("origin") or self.server_id,
                                      max(0, since), max(1, min(limit, 5000)))
        return Response.json({"ok": True, "server": self.server_id, **got})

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

    async def _machines(self, req: Request) -> Response:
        if not self._read_ok(req):
            return Response.error("密钥/token 不对", 401)
        rest = _split(req.path)
        mid = ""
        if len(rest) >= 3 and rest[-2] in ("machines",):
            mid = rest[-1]
        got = await asyncio.to_thread(self.dash.machines, req.query.get("date") or "")
        if mid:
            got = {"total": 1, "machines": [m for m in got["machines"]
                                            if m["machine"] == mid]}
            if not got["machines"]:
                return Response.error("没有这个机器：%s" % mid, 404)
        return Response.json({"ok": True, **got})

    async def _clients(self, req: Request) -> Response:
        if not self._admin_ok(req):
            return Response.error("只有 admin token 能管理 client 密钥", 401)
        parts = _split(req.path)
        cid = parts[3] if len(parts) >= 4 else ""
        if req.method == "GET":
            if cid:
                got = self.dash.keys.get(cid)
                return Response.json({"ok": True, "client": got}) if got else \
                    Response.error("没有这个 client", 404)
            return Response.json({"ok": True, "clients": self.dash.keys.list()})
        if req.method == "DELETE":
            if not cid:
                return Response.error("缺少 client id", 400)
            return Response.json({"ok": True, "revoked": self.dash.keys.revoke(cid)})
        payload = req.json() if isinstance(req.json(), dict) else {}
        try:
            got = self.dash.keys.create(
                name=str(payload.get("name") or ""),
                machine=str(payload.get("machine") or ""),
                client_id=str(payload.get("client_id") or ""))
        except ValueError as e:
            return Response.error(str(e), 409)
        return Response.json({"ok": True, **got, "note": "secret 只显示这一次"},
                             201)

    # ── 写 ──
    async def _write_message(self, payload: Any, req: Request) -> Response:
        msg = Message.from_dict(payload if isinstance(payload, dict) else {})
        if not msg.tab_id:
            return Response.error("缺少 tab_id / tab.id", 400)
        client = self._client_of(req)
        bound = str(client.get("machine") or client.get("id")) if client else ""
        if not bound:
            bound = self._machine_of(req)[0]          # 共用密钥时已由 handle 校验
        if bound:
            msg.server_id = bound                     # 密钥绑机器：不能写别台
            msg.machine = bound
        if not msg.server_id:
            msg.server_id = req.header("x-dashboard-server") or self.server_id
        if not msg.machine:
            msg.machine = self.server_id
        existed = bool(self.dash.storage.get(self.dash.NS_LABEL, msg.tab_id))
        got = await asyncio.to_thread(self.dash.write_message, msg)
        body = {"ok": True, **got}
        if existed:
            # replace 是「整页替换」的既定语义：日更每天覆盖同一页签属正常用法
            # （2026-12-10 主人：Precious 每日向主站同步页签 HTML）→ 仍回 exists 信息，
            # 只是不按「重复写入」发飞书；upsert / append 写已有 key 照旧提醒。
            body.update(exists=True,
                        message="本地已有该 tab key=%s（标签），已按 mode=%s 处理"
                                % (msg.tab_id, msg.mode))
            if msg.mode != "replace":
                body["notify"] = await asyncio.to_thread(
                    self.dash.note_duplicate_write, self._writer_name(req),
                    msg.tab_id, "message", True, msg.tab_title)
        return Response.json(body, 201)

    async def _write_label(self, payload: Any, req: Request) -> Response:
        payload = payload if isinstance(payload, dict) else {}
        if "label" in payload and isinstance(payload["label"], dict):
            payload = payload["label"]
        label = Label(**{k: payload[k] for k in payload
                         if k in Label.__dataclass_fields__}).clean()
        client = self._client_of(req)
        bound = str(client.get("machine") or client.get("id")) if client else ""
        if not bound:
            bound = self._machine_of(req)[0]
        if bound:
            label.server_id = bound                   # 密钥绑机器：不能写别台
        elif not label.server_id:
            label.server_id = req.header("x-dashboard-server") or self.server_id
        await asyncio.to_thread(self.dash.register_label, label)
        return Response.json({"ok": True, "label": label.id}, 201)

    async def _publish(self, payload: Any, req: Request) -> Response:
        payload = payload if isinstance(payload, dict) else {}
        client = self._client_of(req)
        if client:
            machine = str(client.get("machine") or client.get("id"))
            given = str(payload.get("server") or payload.get("machine") or "")
            if given and given != machine:
                return Response.error("client 只能写自己的机器：%s" % machine, 403)
            payload["server"] = machine
            payload["machine"] = machine
        else:
            bound = self._machine_of(req)[0]
            if bound:
                given = str(payload.get("server") or payload.get("machine") or "")
                if given and given != bound:
                    return Response.error("这把密钥只能写自己的机器：%s" % bound, 403)
                payload["server"] = bound
                payload["machine"] = bound
            else:
                payload.setdefault("server", req.header("x-dashboard-server")
                                   or self.server_id)
        got = await asyncio.to_thread(self.dash.publish_payload, payload)
        return Response.json({"ok": True, **got}, 201)

    async def _sync(self, payload: Any, req: Request) -> Response:
        # 不是只有 main 能收：peer / distributed 显式 allow_ingest=true 也能收，
        # 这样「互为服务器、互相拉」才成立；默认仍保持 main 收、distributed 拒。
        if not self.dash.allow_ingest:
            return Response.error("本机未开启接收同步（allow_ingest=false）", 403)
        payload = payload if isinstance(payload, dict) else {}
        server = ((payload.get("server") or {}).get("id")
                  if isinstance(payload.get("server"), dict)
                  else payload.get("server"))
        server = server or req.header("x-dashboard-server") or "distributed"
        # 身份以「认证结果」为准，不以 payload 里自称的 server_id 为准：
        # 节点 server_id 常常和密钥表里的机器名不一致（如 server_id=nas01、
        # 密钥名叫 NAS），严格比对会把同步永久 403 卡死（issue #41 / #25）。
        # 只有在「冒用另一台**已知**机器」时才拒，这样既不打结也不放冒充。
        known = set(self.machine_tokens or {})
        client = self._client_of(req)
        if client:
            machine = str(client.get("machine") or client.get("id"))
            if server and server != machine and server in known:
                return Response.error("client 只能同步自己的机器：%s" % machine, 403)
            server = machine
        else:
            bound = self._machine_of(req)[0]
            if bound:
                if server and server != bound and server in known:
                    return Response.error("这把密钥只能同步自己的机器：%s" % bound, 403)
                server = bound
        got = await asyncio.to_thread(self.dash.ingest_sync, payload, server)
        return Response.json({"ok": True, "server": server, **got}, 201)

    async def _server(self, payload: Any, req: Request) -> Response:
        payload = payload if isinstance(payload, dict) else {}
        got = await asyncio.to_thread(self.dash.touch_server, payload)
        return Response.json({"ok": True, **got}, 201)

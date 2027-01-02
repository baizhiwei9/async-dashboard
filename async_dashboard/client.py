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
from .webpage import flatten, flatten_path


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
    # token 一次发三个 header：我们自己的 Server 认 X-Dashboard-Token，
    # PR237 旧服务认 X-Ingest-Token，precious-server 这类只认 X-Token。
    # 多带一个 header 对我们自己的服务没有任何影响（它只读自己认识的那个）。
    TOKEN_HEADERS = ("X-Dashboard-Token", "X-Ingest-Token", "X-Token")

    def _headers(self) -> Dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self.token:
            for name in self.TOKEN_HEADERS:
                h[name] = self.token
        if self.client_id and self.client_secret:
            h["X-Dashboard-Client"] = self.client_id
            h["X-Dashboard-Secret"] = self.client_secret
            h["Authorization"] = "Bearer %s:%s" % (self.client_id, self.client_secret)
        if self.server_id:
            h["X-Dashboard-Server"] = self.server_id
        return h

    @staticmethod
    def _normalize(got: Any, kind: str = "") -> Dict[str, Any]:
        """把「只存 blob 的媒体服务」的响应映射成我们的口径。

        我们自己的 Server 一直带 ``ok``，原样返回。没有 ``ok`` 的 JSON 就按形态认：

        - 上传成功（带回地址/摘要）：``{id, task_key, filename, sha256, url_path}``
          → ``{ok:true, key, key2:"", count:1, images:[...], url_path, sha256}``
        - 列表：``{task_key, items:[...]}`` → ``{ok:true, key, tab, count, images}``

        ``kind`` 只用于错误提示（bundle/embed/image）。
        """
        if not isinstance(got, dict):
            return {"ok": False, "error": "响应不是 JSON 对象"}
        if "ok" in got:
            return got
        items = got.get("items")
        if isinstance(items, list):
            key = str(got.get("task_key") or "")
            return {"ok": True, "remote": "media-server", "key": key, "tab": key,
                    "count": len(items), "images": items, "items": items}
        if got.get("url_path") or got.get("sha256"):
            key = str(got.get("task_key") or "")
            item = dict(got)
            item.setdefault("name", str(got.get("filename") or ""))
            return {"ok": True, "remote": "media-server", "key": key, "key2": "",
                    "count": 1, "images": [item],
                    "url_path": got.get("url_path"), "sha256": got.get("sha256"),
                    "size_bytes": got.get("size_bytes")}
        return {"ok": True, **got}

    def _request(self, method: str, path: str,
                 params: Optional[Dict[str, Any]] = None,
                 body: Any = None, kind: str = "") -> Dict[str, Any]:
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
                return self._normalize(json.loads(raw), kind)
            except ValueError:
                return {"ok": True, "raw": raw[:500]}
        except urllib.error.HTTPError as e:
            return self._http_error(e, kind)
        except Exception as e:                                    # noqa: BLE001
            return {"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:200])}

    @staticmethod
    def _http_error(e, kind: str = "") -> Dict[str, Any]:
        """HTTPError → 统一结果；除 429 的 ``busy/retry_after`` 外，给可判定的标记。

        - 401 → ``auth_failed``：token 不对（或目标只认另一种 header）
        - 404 → ``unsupported``：目标服务没有这个接口（precious-server 就没有 bundles/embeds）
        - 400 且提到文件名 → ``bad_filename``：远端文件名字符白名单只收 ASCII
        """
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")
        except Exception:                                         # noqa: BLE001
            pass
        code = int(getattr(e, "code", 0) or 0)
        got: Dict[str, Any] = {"ok": False, "error": "HTTP %s" % code,
                               "detail": detail[:300], "http_status": code}
        body: Dict[str, Any] = {}
        if detail.strip().startswith("{"):
            try:
                body = json.loads(detail)
            except ValueError:
                body = {}
        if isinstance(body, dict) and isinstance(body.get("detail"), str):
            got["detail"] = body["detail"][:300]
        if code == 429:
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
        elif code == 401:
            got.update(auth_failed=True,
                       message=str(got.get("detail") or "token 不对"),
                       hint="确认 --token；只认 X-Token 的服务也能收，client 会同时发 "
                            "X-Dashboard-Token / X-Ingest-Token / X-Token")
        elif code == 404:
            got.update(unsupported=True, message="目标服务没有这个接口")
            if kind == "bundle":
                got["hint"] = ("该服务只存 blob、不解包网页包：请推自包含单 HTML，"
                               "或换 Async Dashboard 主站（/api/v1/bundles）")
            elif kind == "embed":
                got["hint"] = "该服务没有嵌入式窗口接口（/api/v1/embeds）"
            elif kind == "image":
                got["hint"] = "该服务没有图片接口，或路径应为 /api/v1/images/<task_key>"
        elif code == 400 and "文件名" in str(got.get("detail") or ""):
            got.update(bad_filename=True,
                       hint="远端文件名只收 字母数字 . _ -（≤120），请换成 ASCII 名")
        return got

    def _request_raw(self, path: str, data: bytes,
                     content_type: str = "application/zip",
                     kind: str = "",
                     headers: Optional[Dict[str, str]] = None,
                     timeout: Optional[float] = None) -> Dict[str, Any]:
        """二进制 POST（上传压缩包/图片用），错误语义与 ``_request`` 一致。"""
        req = urllib.request.Request(self.base + path, data=data, method="POST",
                                     headers={**self._headers(),
                                              "Content-Type": content_type,
                                              **(headers or {})})
        try:
            wait = self.timeout if timeout is None else float(timeout)
            with urllib.request.urlopen(req, timeout=max(wait, 15.0)) as r:
                raw = r.read().decode("utf-8", "replace")
            try:
                return self._normalize(json.loads(raw), kind)
            except ValueError:
                return {"ok": True, "raw": raw[:500]}
        except urllib.error.HTTPError as e:
            return self._http_error(e, kind)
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

    async def pull_changes(self, origin: str = "", since: int = 0,
                           limit: int = 500) -> Dict[str, Any]:
        return await self.get("/api/v1/changes", origin=origin or None,
                              since=int(since), limit=int(limit))

    def pull_changes_sync(self, origin: str = "", since: int = 0,
                          limit: int = 500) -> Dict[str, Any]:
        return self._request("GET", "/api/v1/changes",
                             {"origin": origin or None,
                              "since": int(since), "limit": int(limit)})

    def fetch_blob_sync(self, sha: str) -> Dict[str, Any]:
        """按 sha256 取文件本体（pull 方向，issue #53）。

        走 ``GET /api/v1/blobs/<sha256>``，回原始字节：``{ok, data, status}``。
        对端是老版本（没这个接口）时 404 → ``unsupported``，调用方据此把
        「取不到本体」如实报出来，而不是假装同步成功。
        """
        if not self.base:
            return {"ok": False, "skipped": "no url"}
        sha = str(sha or "").strip().lower()
        if len(sha) != 64:
            return {"ok": False, "error": "sha256 格式不对", "bad_sha": True}
        req = urllib.request.Request(self.base + "/api/v1/blobs/" + sha,
                                     method="GET", headers=self._headers())
        try:
            with urllib.request.urlopen(req, timeout=max(self.timeout, 15.0)) as r:
                return {"ok": True, "status": int(getattr(r, "status", 200) or 200),
                        "data": r.read()}
        except urllib.error.HTTPError as e:
            return self._http_error(e, "blob")
        except Exception as e:                                     # noqa: BLE001
            return {"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:200])}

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

    # ── 数据集同步：数据而不是网页，gzip JSON ─────────────────────────
    def push_dataset_sync(self, task: str, columns=None, rows=None, *,
                          dataset: str = "main", data_date: str = "",
                          title: str = "", caption: str = "", note: str = "",
                          source: str = "", retention_days: int = 7,
                          display: Optional[Dict[str, Any]] = None,
                          meta: Optional[Dict[str, Any]] = None,
                          compress: bool = True,
                          timeout: Optional[float] = None) -> Dict[str, Any]:
        """把一张表（或一组行）压缩后 POST 到主站的数据集接口。

        ``task`` 是防覆写的任务键；``dataset`` 是这张表的 key。默认显示目标
        是「实物研究站」大 tab（``p_physical``），面板用 ``task`` 作 K2 子 tab；
        调用方可用 ``display={...}`` 覆盖（tab/tab_title/panel/title/...）。

        为了不互相覆盖，同一任务同一天只接受一包；平衡表 / 天气 / 矿端应使用
        不同的 task 键（或自行保证同任务同一天只发一次）。
        """
        if not self.base:
            return {"ok": False, "skipped": "no url"}
        from .dataset_sync import DATASET_SCHEMA, encode_dataset

        payload = {
            "schema": DATASET_SCHEMA,
            "task": task,
            "dataset": dataset,
            "data_date": data_date or time.strftime("%Y-%m-%d"),
            "columns": columns,
            "rows": rows or [],
            "title": title,
            "caption": caption,
            "note": note,
            "source": source,
            "retention_days": int(retention_days or 7),
            "meta": meta or {},
            "display": display or {},
        }
        if compress:
            raw = encode_dataset(payload)
            return self._request_raw(
                "/api/v1/datasets", raw, content_type="application/json",
                kind="dataset", headers={"Content-Encoding": "gzip"},
                timeout=timeout)
        raw = json.dumps(payload, ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")
        return self._request_raw(
            "/api/v1/datasets", raw, content_type="application/json",
            kind="dataset", timeout=timeout)

    def fetch_datasets_sync(self, task: str = "", dataset: str = "",
                            machine: str = "", data_date: str = "",
                            include_rows: bool = False) -> Dict[str, Any]:
        if not self.base:
            return {"ok": False, "skipped": "no url"}
        return self._request("GET", "/api/v1/datasets", {
            "task": task or None, "dataset": dataset or None,
            "machine": machine or None, "date": data_date or None,
            "include_rows": "1" if include_rows else None,
        }, None)

    def fetch_dataset_sync(self, task: str, dataset: str, *,
                           machine: str = "", data_date: str = "",
                           include_rows: bool = True) -> Dict[str, Any]:
        if not self.base:
            return {"ok": False, "skipped": "no url"}
        path = "/api/v1/datasets/%s/%s" % (
            urllib.parse.quote(str(task or ""), safe=""),
            urllib.parse.quote(str(dataset or ""), safe=""),
        )
        return self._request("GET", path, {
            "machine": machine or None, "date": data_date or None,
            "include_rows": "1" if include_rows else None,
        }, None)

    # ── HTML 压缩包：tab 是 key，zip 是 value ──
    def push_bundle_sync(self, tab: str, data: bytes, *, entry: str = "index.html",
                         title: str = "", panel: str = "",
                         retention_days: int = 0, source: str = "",
                         data_date: str = "", data_time: str = "",
                         store_blob: bool = False) -> Dict[str, Any]:
        """推一个网页包；``panel`` 是嵌在标签页里的窗口 key（K2）。

        ``source`` / ``data_date``：数据源与数据日期，服务端会把它们写进页面
        顶部并在面板 meta 里留档 —— 推上去的每一页都能看出是哪天的数据、从
        哪个源来的。

        ``retention_days`` 原样带给主站，保证一次性 Blob 在主站也按同样天数过期。
        目标若是只存 blob 的媒体服务（没有 /api/v1/bundles），回 ``unsupported``
        并带上提示——网页包需要解包，这类服务接不了。
        """
        if not self.base:
            return {"ok": False, "skipped": "no url"}
        query = urllib.parse.urlencode({"entry": entry or "index.html",
                                        "title": title or "",
                                        "panel": panel or "",
                                        "source": source or "",
                                        "data_date": data_date or "",
                                        "data_time": data_time or "",
                                        "retention_days": int(retention_days or 0),
                                        "store_blob": "1" if store_blob else "0"})
        path = "/api/v1/bundles/%s?%s" % (urllib.parse.quote(str(tab or ""), safe=""),
                                          query)
        got = self._request_raw(path, bytes(data or b""), kind="bundle")
        if got.get("unsupported"):
            got["message"] = ("目标服务没有网页包接口（不解包 zip）："
                              "请推自包含单 HTML，或用 Async Dashboard 主站")
        return got

    async def push_bundle(self, tab: str, data: bytes, *, entry: str = "index.html",
                          title: str = "", panel: str = "",
                          retention_days: int = 0, source: str = "",
                          data_date: str = "", data_time: str = "") -> Dict[str, Any]:
        return await asyncio.to_thread(self.push_bundle_sync, tab, data,
                                       entry=entry, title=title, panel=panel,
                                       retention_days=retention_days,
                                       source=source, data_date=data_date,
                                       data_time=data_time)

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
        got = self._request("POST", path, None, payload, kind="embed")
        if got.get("unsupported"):
            got["message"] = "目标服务没有嵌入式窗口接口（/api/v1/embeds）"
        return got

    async def push_embed(self, tab: str, key2: str, **kw) -> Dict[str, Any]:
        return await asyncio.to_thread(self.push_embed_sync, tab, key2, **kw)

    # ── 图片：不要求 HTML，客户端产图直接推 ──
    def push_image_sync(self, tab: str, name: str, data: bytes, *,
                        title: str = "", panel: str = "",
                        blob: bool = False, raw: bool = False,
                        date: str = "") -> Dict[str, Any]:
        """推单张图片：body 为原始字节，文件名走 query；``panel`` 是窗口 key（K2）。

        ``blob=True`` 带 ``?blob=1``，告诉新服务「即使看内容是 HTML 也按图片
        附件存」——``web push`` 的内联自包含页依赖这个，回读/iframe 语义不变。
        ``raw=True`` 带 ``?raw=1``：任意扩展名的原始字节附件（归档分片/清单），
        服务端跳过图片扩展名白名单、内容嗅探与 JSON 分支，按附件平铺落盘。
        ``date``（``YYYY-MM-DD``）是这张图的数据/产生日期，和收图时间分开记，
        历史补推时查看页才能说清「这张图是哪天的」。

        两种服务都能收：我们的 Server 走 ``/api/v1/images/<tab>?name=``，
        precious-server 走同一路径（它的 ``<task_key>`` 就是 tab），响应由
        :meth:`_normalize` 映射成 ``{ok, key, key2, images, url_path}``。
        """
        if not self.base:
            return {"ok": False, "skipped": "no url"}
        import mimetypes
        ctype = mimetypes.guess_type(str(name))[0] or "application/octet-stream"
        if raw:
            ctype = "application/octet-stream"
        query = {"name": str(name or ""),
                 "title": str(title or ""),
                 "panel": panel or ""}
        if date:
            query["date"] = str(date)
        if blob:
            query["blob"] = "1"
        if raw:
            query["raw"] = "1"
        query = urllib.parse.urlencode(query)
        path = "/api/v1/images/%s?%s" % (urllib.parse.quote(str(tab or ""), safe=""),
                                         query)
        return self._request_raw(path, bytes(data or b""), content_type=ctype,
                                 kind="image")

    def list_images(self, tab: str = "") -> Dict[str, Any]:
        """列图片：先问我们的 Server（``/api/v1/images?tab=``），没有这个接口
        就退到媒体服务的 ``/api/v1/images/<task_key>``，两种结果都归一成
        ``{ok, key, count, images}``。"""
        got = self._request("GET", "/api/v1/images",
                            {"tab": tab} if tab else None, None, kind="image")
        if got.get("unsupported") and tab:
            got = self._request("GET", "/api/v1/images/%s"
                                % urllib.parse.quote(str(tab), safe=""), None,
                                None, kind="image")
        return got

    # ── 网页：拍平成自包含单 HTML，再当 text/html 的 blob 传 ──
    def push_web_sync(self, tab: str, value=None, *, name: str = "page.html",
                      title: str = "", path: str = "") -> Dict[str, Any]:
        """zip / 目录 / 单 HTML → 自包含单 HTML → ``POST /api/v1/images/<tab>?name=``。

        远端只存 blob、不解包 zip 时，网页只能这样上：
        先把 css/js/图片内联成 data URI，再当 ``text/html`` 传。回读就是能直接 iframe
        的页面。``report`` 里给出内联数量与缺失资源（缺失不中断，保留原引用）。

        ``path`` 给了就按目录或文件读（报告目录直接丢进来），否则用 ``value`` 的字节。
        """
        if not self.base:
            return {"ok": False, "skipped": "no url"}
        try:
            body, report = flatten_path(path) if path else flatten(value)
        except Exception as e:                                    # noqa: BLE001
            return {"ok": False, "flatten_failed": True,
                    "error": "%s: %s" % (type(e).__name__, str(e)[:200])}
        fname = str(name or "page.html")
        if not fname.lower().endswith((".html", ".htm")):
            fname += ".html"
        got = self.push_image_sync(tab, fname, body, title=title, blob=True)
        got["webpage"] = report
        got["name"] = fname
        if got.get("ok"):
            got.setdefault("url_path", "/api/v1/images/%s/%s" % (tab, fname))
            got["content_type"] = "text/html"
        return got

    def fetch_web_sync(self, tab: str, name: str, timeout: float = 60.0,
                       expect_sha256: str = "") -> Dict[str, Any]:
        """读回网页 blob：确认是 html，给长度与摘要；给了 ``expect_sha256`` 就核。

        注意：有的宿主（如 coze.site）在取回 HTML 时会往里注入分析脚本并重排格式，
        字节数/摘要与上传原文不同。这种情况标 ``injected_by_host``，不当作失败——
        页面主体没变，仍然可以直接 iframe。非 HTML 资源（图片/二进制）不受影响。
        """
        if not self.base:
            return {"ok": False, "skipped": "no url"}
        import hashlib
        path = "/api/v1/images/%s/%s" % (urllib.parse.quote(str(tab), safe=""),
                                         urllib.parse.quote(str(name), safe=""))
        req = urllib.request.Request(self.base + path, method="GET",
                                     headers=self._headers())
        try:
            with urllib.request.urlopen(req, timeout=max(timeout, 15.0)) as r:
                data = r.read()
                ctype = str(r.headers.get("Content-Type") or "")
        except urllib.error.HTTPError as e:
            return self._http_error(e, "image")
        except Exception as e:                                    # noqa: BLE001
            return {"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:200])}
        sha = hashlib.sha256(data).hexdigest()
        injected = b"Coze Coding Analytics" in data or b"code.coze.cn" in data
        out: Dict[str, Any] = {"ok": True, "key": tab, "name": name,
                               "bytes": len(data), "content_type": ctype,
                               "is_html": "html" in ctype.lower(),
                               "sha256": sha, "injected_by_host": bool(injected),
                               "html": data}
        if expect_sha256:
            out["expect_sha256"] = expect_sha256
            out["sha256_match"] = (sha == expect_sha256)
            if not out["sha256_match"]:
                out["hint"] = ("宿主会在取回 HTML 时注入分析脚本/重排格式，字节会变；"
                               "主体内容不变，可直接 iframe。要按原文核验请比对二进制资源。")
        return out

    def fetch_image_sync(self, tab: str, name: str, timeout: float = 180.0) -> Dict[str, Any]:
        """按 ``GET /api/v1/images/<tab>/<name>`` 取回原始字节（图片/附件/分片）。

        返回 ``{ok, key, name, data, bytes, sha256, content_type}``；错误语义与
        :meth:`_request` 一致（404 → ``unsupported``，401 → ``auth_failed``）。
        """
        if not self.base:
            return {"ok": False, "skipped": "no url"}
        import hashlib
        path = "/api/v1/images/%s/%s" % (urllib.parse.quote(str(tab or ""), safe=""),
                                         urllib.parse.quote(str(name or ""), safe=""))
        req = urllib.request.Request(self.base + path, method="GET",
                                     headers=self._headers())
        try:
            with urllib.request.urlopen(req, timeout=max(float(timeout), 15.0)) as r:
                data = r.read()
                ctype = str(r.headers.get("Content-Type") or "")
        except urllib.error.HTTPError as e:
            return self._http_error(e, "image")
        except Exception as e:                                    # noqa: BLE001
            return {"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:200])}
        return {"ok": True, "key": tab, "name": name, "data": data,
                "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                "content_type": ctype}

    def push_images_sync(self, tab: str, files, *,
                         title: str = "", panel: str = "") -> Dict[str, Any]:
        """一次推多张图；逐张调 :meth:`push_image_sync`，返回汇总。

        ``panel``（K2）只对单张有意义：多张图共用一个窗口 key 会被服务端拒绝。
        """
        items = list(files.items()) if isinstance(files, dict) else list(files or [])
        results, pushed, failed, busy, retry_after = [], 0, 0, False, 0
        hint = ""
        for name, data in items:
            got = self.push_image_sync(tab, name, data, title=title, panel=panel)
            ok = bool(got.get("ok"))
            pushed += int(ok)
            failed += int(not ok)
            if got.get("busy"):
                busy = True
                retry_after = max(retry_after, int(got.get("retry_after") or 0))
            row = {"name": name, "ok": ok,
                   "busy": bool(got.get("busy")),
                   "error": "" if ok else str(got.get("error")
                                              or got.get("detail") or "")[:200]}
            # 逐张保留可判定的原因，别让汇总把「文件名非法 / token 不对」吞成 HTTP 400
            for key in ("bad_filename", "auth_failed", "unsupported", "http_status"):
                if got.get(key):
                    row[key] = got[key]
            if not ok and got.get("hint") and not hint:
                hint = str(got["hint"])
            results.append(row)
        body = {"ok": failed == 0, "pushed": pushed, "failed": failed,
                "busy": busy, "retry_after": retry_after, "results": results}
        if hint:
            body["hint"] = hint
        return body

    async def push_image(self, tab: str, name: str, data: bytes, *,
                         title: str = "") -> Dict[str, Any]:
        return await asyncio.to_thread(self.push_image_sync, tab, name, data,
                                       title=title)

    async def push_images(self, tab: str, files, *,
                          title: str = "") -> Dict[str, Any]:
        return await asyncio.to_thread(self.push_images_sync, tab, files,
                                       title=title)

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""极简异步 HTTP/1.1 服务。

不引第三方依赖（运行环境没有 aiohttp/fastapi），只用 ``asyncio.start_server``：

- 每个连接一个协程，读完请求头 + ``Content-Length`` 正文再分发；
- 一次请求一次响应，``Connection: close``，不做 keep-alive（看板 API 量很小）；
- 请求体上限默认 8 MiB，防止一个坏请求把内存打满；
- 响应支持普通 bytes，也支持 ``StreamResponse``（SSE/长轮询用不上分块，但保留能力）。
"""
from __future__ import annotations

import asyncio
import json
import socket
import ssl
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, Optional, Union
from urllib.parse import parse_qs, urlsplit

MAX_HEAD = 64 * 1024
# 与 bundles.MAX_ZIP / MAX_IMAGE / webpage.MAX_PACK_FILE（16MB）对齐：8MB 时
# 16MB 的网页包从 HTTP 层就被 413，接口层再放宽也没用（issue #41 / #34）。
MAX_BODY = 16 * 1024 * 1024


@dataclass
class Request:
    method: str
    path: str
    query: Dict[str, str]
    headers: Dict[str, str]
    body: bytes
    remote: str
    version: str = "HTTP/1.1"

    def json(self) -> Any:
        if not self.body:
            return {}
        try:
            return json.loads(self.body.decode("utf-8", "replace"))
        except ValueError:
            return {}

    def header(self, name: str, default: str = "") -> str:
        return self.headers.get(name.lower(), default)

    @property
    def loopback(self) -> bool:
        host = (self.remote or "").split(":")[0]
        return host in ("127.0.0.1", "::1", "localhost")

    @property
    def proxied(self) -> bool:
        """这一跳是不是反代转进来的。

        反代（nginx/caddy/traefik，或 Cloudflare/coze 网关）把请求转给本机，
        对端地址永远是 127.0.0.1，但它带来 ``X-Forwarded-For`` / ``X-Real-IP``
        / ``Forwarded`` 之一。只按 ``remote`` 判「本机」时，任何人只要访问反代
        就等于本机，``_admin_ok`` 在没配 token 时直接放行（issue #41 / #24）。
        """
        for name in ("x-forwarded-for", "x-real-ip", "forwarded",
                     "x-forwarded-host", "cf-connecting-ip"):
            if (self.headers.get(name) or "").strip():
                return True
        return False

    @property
    def local_trusted(self) -> bool:
        """可以当「本机直连」信任：真回环，且不是反代转进来的。

        页内渲染、本机脚本走 127.0.0.1 且不带代理头 → 可信；反代来的
        必须给 token / 密钥。要显式信任反代后的环回，设
        ``ASYNC_DASHBOARD_TRUST_PROXY=1``（由调用方判断反代已做鉴权）。
        """
        import os
        if (os.environ.get("ASYNC_DASHBOARD_TRUST_PROXY") or "").strip() in ("1", "true", "yes"):
            return self.loopback
        return self.loopback and not self.proxied


@dataclass
class Response:
    status: int = 200
    body: bytes = b""
    headers: Dict[str, str] = field(default_factory=dict)

    @classmethod
    def json(cls, data: Any, status: int = 200) -> "Response":
        return cls(status=status,
                   body=json.dumps(data, ensure_ascii=False, default=str).encode("utf-8"),
                   headers={"Content-Type": "application/json; charset=utf-8"})

    @classmethod
    def html(cls, text: str, status: int = 200) -> "Response":
        return cls(status=status, body=text.encode("utf-8"),
                   headers={"Content-Type": "text/html; charset=utf-8"})

    @classmethod
    def text(cls, text: str, status: int = 200) -> "Response":
        return cls(status=status, body=text.encode("utf-8"),
                   headers={"Content-Type": "text/plain; charset=utf-8"})

    @classmethod
    def error(cls, msg: str, status: int = 400) -> "Response":
        return cls.json({"ok": False, "error": msg}, status=status)


@dataclass
class StreamResponse:
    """流式响应：给 SSE 预留。普通路由不用。"""
    status: int = 200
    headers: Dict[str, str] = field(default_factory=dict)
    chunks: Any = None           # async iterator[bytes]


Handler = Callable[[Request], Awaitable[Union[Response, StreamResponse]]]

_REASONS = {200: "OK", 201: "Created", 204: "No Content", 400: "Bad Request",
            401: "Unauthorized", 403: "Forbidden", 404: "Not Found",
            405: "Method Not Allowed", 409: "Conflict", 413: "Payload Too Large",
            429: "Too Many Requests",
            500: "Internal Server Error", 503: "Service Unavailable"}


class AsyncHTTPServer:
    def __init__(self, host: str, port: int, handler: Handler,
                 *, max_body: int = MAX_BODY, ssl_ctx: Optional[ssl.SSLContext] = None):
        self.host = host
        self.port = int(port)
        self.handler = handler
        self.max_body = int(max_body)
        self.ssl_ctx = ssl_ctx
        self._server: Optional[asyncio.AbstractServer] = None
        self._stopped = asyncio.Event() if False else None

    async def serve_forever(self) -> None:
        self._stopped = asyncio.Event()
        self._server = await asyncio.start_server(
            self._client, self.host, self.port, ssl=self.ssl_ctx, limit=MAX_HEAD)
        try:
            await self._stopped.wait()
        finally:
            self._server.close()
            await self._server.wait_closed()

    async def start(self) -> None:
        self._stopped = asyncio.Event()
        self._server = await asyncio.start_server(
            self._client, self.host, self.port, ssl=self.ssl_ctx, limit=MAX_HEAD)

    @property
    def port_actual(self) -> int:
        if not self._server or not self._server.sockets:
            return self.port
        return self._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
        if self._stopped:
            self._stopped.set()

    def stop(self) -> None:
        if self._stopped:
            self._stopped.set()

    # ── 连接处理 ──
    async def _client(self, reader: asyncio.StreamReader,
                      writer: asyncio.StreamWriter) -> None:
        peer = ""
        try:
            peer = "%s:%s" % writer.get_extra_info("peername")[:2]
        except Exception:                                        # noqa: BLE001
            peer = ""
        try:
            while True:
                try:
                    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
                except (asyncio.IncompleteReadError, asyncio.LimitOverrunError):
                    break
                except asyncio.TimeoutError:
                    break
                try:
                    req = self._parse(head, peer)
                except ValueError as e:
                    await self._write(writer, Response.error(str(e), 400))
                    break
                body_len = int(req.headers.get("content-length") or 0)
                if body_len > self.max_body:
                    await self._write(writer, Response.error("请求体过大", 413))
                    break
                if body_len:
                    try:
                        req.body = await asyncio.wait_for(reader.readexactly(body_len), 30)
                    except (asyncio.IncompleteReadError, asyncio.TimeoutError):
                        break
                try:
                    resp = await self.handler(req)
                except Exception as e:                            # noqa: BLE001
                    resp = Response.error("服务内部错误: %s: %s"
                                          % (type(e).__name__, str(e)[:200]), 500)
                await self._write(writer, resp)
                # 单请求单响应；客户端要复用连接得自己重连
                break
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:                                    # noqa: BLE001
                pass

    def _parse(self, head: bytes, peer: str) -> Request:
        text = head.decode("latin-1")
        lines = text.split("\r\n")
        while lines and not lines[-1]:
            lines.pop()
        if not lines:
            raise ValueError("空请求")
        parts = lines[0].split(" ")
        if len(parts) < 2:
            raise ValueError("请求行不合法")
        method, target = parts[0].upper(), parts[1]
        version = parts[2] if len(parts) > 2 else "HTTP/1.1"
        split = urlsplit(target)
        headers: Dict[str, str] = {}
        for line in lines[1:]:
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
        query = {k: (v[0] if v else "") for k, v in parse_qs(split.query).items()}
        return Request(method=method, path=split.path or "/", query=query,
                       headers=headers, body=b"", remote=peer, version=version)

    async def _write(self, writer: asyncio.StreamWriter,
                     resp: Union[Response, StreamResponse]) -> None:
        if isinstance(resp, StreamResponse):
            await self._write_stream(writer, resp)
            return
        body = resp.body or b""
        headers = {"Content-Length": str(len(body)),
                   "Connection": "close",
                   "Cache-Control": "no-store",
                   "Access-Control-Allow-Origin": "*",
                   "Access-Control-Allow-Headers": "Content-Type, X-Dashboard-Token, "
                                                   "X-Ingest-Token, X-Dashboard-Server",
                   "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS"}
        headers.update(resp.headers or {})
        reason = _REASONS.get(resp.status, "OK")
        buf = ["HTTP/1.1 %d %s" % (resp.status, reason)]
        buf += ["%s: %s" % (k, v) for k, v in headers.items()]
        writer.write(("\r\n".join(buf) + "\r\n\r\n").encode("latin-1"))
        if body:
            writer.write(body)
        await writer.drain()

    async def _write_stream(self, writer: asyncio.StreamWriter,
                            resp: StreamResponse) -> None:
        headers = {"Connection": "close",
                   "Cache-Control": "no-store",
                   "Access-Control-Allow-Origin": "*",
                   "Transfer-Encoding": "chunked"}
        headers.update(resp.headers or {})
        reason = _REASONS.get(resp.status, "OK")
        buf = ["HTTP/1.1 %d %s" % (resp.status, reason)]
        buf += ["%s: %s" % (k, v) for k, v in headers.items()]
        writer.write(("\r\n".join(buf) + "\r\n\r\n").encode("latin-1"))
        async for chunk in resp.chunks:
            if not chunk:
                continue
            writer.write(("%x\r\n" % len(chunk)).encode("latin-1"))
            writer.write(chunk)
            writer.write(b"\r\n")
            await writer.drain()
        writer.write(b"0\r\n\r\n")
        await writer.drain()


def run_server(host: str, port: int, handler: Handler) -> None:
    """同步入口：给 CLI / 子类 ``serve()`` 用。"""
    async def _main():
        srv = AsyncHTTPServer(host, port, handler)
        await srv.serve_forever()
    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        pass


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port
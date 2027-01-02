#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""服务型看板的统一 HTTP 壳（FastAPI）。

precious-center 与 stock-center 都用这一个 ``create_app()``：路由、鉴权、
错误信封、健康/统计/入库/清理四个标准接口完全一致，子类只实现

    PROJECT / SCHEMA_SQL / MIGRATIONS   项目表（落在同一个 state.db）
    handle_ingest(payload, ...)         收数
    stats_snapshot()                    统计
    health_extra()                      健康信息附加项
    purge_now(days)                     清理
    mount_routes(app)                   项目独有/历史路由

其余读接口（``/api/v1/state``、``/api/v1/facts``、``/api/v1/images`` …）
原样转发给 ``DashboardAPI``，所以老的分布式客户端不用改。

**FastAPI 是可选依赖**：只有服务型部署才装 ``async-dashboard[server]``，
框架核心（asyncio 版 ``serve()``）仍不依赖任何第三方包。
"""
# 注意：这里不能启用 ``from __future__ import annotations``。FastAPI 用
# 字符串注解在**模块全局**里找 ``FastAPIRequest``，而它是 create_app 内的
# 局部导入，解析失败会把 ``req`` 当成必填 query 参数（422）。
import hmac
import inspect
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence
from urllib.parse import parse_qs

from .errors import ApiError
from .http import Request as DashRequest
from .http import Response as DashResponse
from .http import StreamResponse

#: 规范接口清单（健康检查里返回，方便客户端发现能力）
CANONICAL_ENDPOINTS = [
    "/api/v1",
    "/api/v1/health",
    "/api/v1/stats",
    "/api/v1/ingest",
    "/api/v1/purge",
    "/api/v1/state",
    "/api/v1/tabs",
    "/api/v1/panels",
    "/api/v1/facts",
    "/api/v1/datasets",
    "/api/v1/images",
    "/api/v1/state",
]

#: 兼容别名 → (规范路径, 方法, 是否入库接口)
DEFAULT_ALIASES = (
    ("/v1/ingest", "/api/v1/ingest", "POST", True),
    ("/v2/ingest", "/api/v1/ingest", "POST", True),
    ("/api", "/api/v1/ingest", "POST", True),
    ("/v1/health", "/api/v1/health", "GET", False),
    ("/v1/stats", "/api/v1/stats", "GET", False),
    ("/v1/purge", "/api/v1/purge", "POST", False),
)

_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def _now() -> int:
    return int(time.time())


def _client_host(req: Any) -> str:
    return str(getattr(getattr(req, "client", None), "host", "") or "")


def _headers_of(req: Any) -> Dict[str, str]:
    return {str(k).lower(): str(v) for k, v in req.headers.items()}


def extract_token(headers: Dict[str, str]) -> str:
    """从请求头取 token：Bearer 规范形态，兼容四个历史头。

    历史头按优先级：``X-Ingest-Token`` → ``X-Dashboard-Token`` →
    ``X-API-Token`` → ``X-Token``。值里带 ``:`` 的按客户端密钥处理，不作为
    服务 token。
    """
    auth = (headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        val = auth[7:].strip()
        if val and ":" not in val:
            return val
    for name in ("x-ingest-token", "x-dashboard-token", "x-api-token", "x-token"):
        val = (headers.get(name) or "").strip()
        if val and ":" not in val:
            return val
    return ""


def _bearer_or_header(headers: Dict[str, str]) -> str:
    """健康检查里回报的鉴权方式（只为观测，不做鉴权）。"""
    auth = (headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return "bearer"
    for name in ("x-ingest-token", "x-dashboard-token", "x-api-token", "x-token"):
        if (headers.get(name) or "").strip():
            return name
    return "none"


def _merge_alias(extra: Optional[Iterable[Sequence[Any]]]) -> List[tuple]:
    seen = set()
    rows: List[tuple] = []
    for item in list(DEFAULT_ALIASES) + list(extra or []):
        path = str(item[0])
        method = str(item[2]).upper()
        if not path.startswith("/"):
            path = "/" + path
        if (path, method) in seen:
            continue
        seen.add((path, method))
        rows.append((path, str(item[1]), method, bool(item[3]) if len(item) > 3 else False))
    return rows


def create_app(dash, *, title: str = "",
               ingest_token: str = "", admin_token: str = "",
               aliases: Optional[Iterable[Sequence[Any]]] = None,
               docs_url: Optional[str] = None,
               redoc_url: Optional[str] = None):
    """给一个 ``AsyncDashboard`` 实例套统一 FastAPI 壳。

    ``admin_token`` 为空时用 ``dash.token``；``ingest_token`` 为空时也用
    ``dash.token``。没配任何 token 的部署，入库接口开放（本地开发），
    清理接口直接 503，避免裸奔删数据。
    """
    from fastapi import FastAPI, Request as FastAPIRequest
    from fastapi.responses import JSONResponse, Response as StarletteResponse
    from fastapi.responses import StreamingResponse

    app = FastAPI(title=title or getattr(dash, "title", "Async Dashboard"),
                  docs_url=docs_url, redoc_url=redoc_url)

    dash.bootstrap()
    ensure = getattr(dash, "ensure_project_schema", None)
    if callable(ensure):
        ensure()

    admin_secret = str(admin_token or getattr(dash, "token", "") or "")
    ingest_secret = str(ingest_token or admin_secret or "")
    inner = dash.api()

    def fail(status: int, code: str = "", message: str = "", detail: Any = None):
        return JSONResponse(
            ApiError(status, code, message, detail).payload(), status_code=status)

    def check_ingest(headers: Dict[str, str]) -> None:
        # ingest token 与 admin token 都收：admin 权限严格更大，允许它入库
        # 才能让「配了 INGEST_TOKEN 之外还有 DASHBOARD_TOKEN」的部署用同一把
        # 管理密钥跑日更推送（precious / stock 两端口径一致）。
        if not ingest_secret:
            return
        got = extract_token(headers)
        ok = bool(got) and (
            hmac.compare_digest(got, ingest_secret)
            or (bool(admin_secret) and hmac.compare_digest(got, admin_secret)))
        if not ok:
            raise ApiError(401, "unauthorized", "token 不对")

    def check_admin(headers: Dict[str, str], req: Any) -> None:
        if not admin_secret:
            raise ApiError(503, "unavailable", "未配置管理 token，清理接口不可用")
        got = extract_token(headers)
        if not got or not hmac.compare_digest(got, admin_secret):
            raise ApiError(401, "unauthorized", "token 不对")

    async def read_json(req: FastAPIRequest) -> Any:
        raw = await req.body()
        if len(raw) > 16 * 1024 * 1024:
            raise ApiError(413, "payload_too_large", "请求体超过 16MB")
        if not raw:
            return {}
        try:
            import json
            return json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            raise ApiError(400, "bad_request", "请求体不是合法 JSON")

    def storage_info() -> Dict[str, Any]:
        store = getattr(dash, "storage", None)
        info: Dict[str, Any] = {"backend": str(getattr(store, "name", "") or "")}
        path = getattr(store, "path", "")
        if path:
            info["path"] = str(path)
        return info

    def health_body(req: FastAPIRequest) -> Dict[str, Any]:
        headers = _headers_of(req)
        extra = getattr(dash, "health_extra", None)
        extra = extra() if callable(extra) else {}
        return {
            "ok": True,
            "name": str(getattr(dash, "name", "") or ""),
            "version": str(getattr(dash, "version", "") or ""),
            "role": str(getattr(dash, "role", "") or ""),
            "server": str(getattr(dash, "server_id", "") or ""),
            "ts": _now(),
            "auth": {"scheme": _bearer_or_header(headers),
                     "required": bool(ingest_secret)},
            "storage": storage_info(),
            "extra": extra or {},
        }

    # ── 标准接口 ──
    @app.get("/api/v1")
    async def index():
        return {"ok": True, "name": str(getattr(dash, "name", "") or ""),
                "version": str(getattr(dash, "version", "") or ""),
                "role": str(getattr(dash, "role", "") or ""),
                "ts": _now(), "endpoints": CANONICAL_ENDPOINTS}

    @app.get("/api/v1/health")
    async def health(req: FastAPIRequest):
        return health_body(req)

    @app.get("/api/v1/stats")
    async def stats():
        snap = getattr(dash, "stats_snapshot", None)
        snap = snap() if callable(snap) else {}
        if not isinstance(snap, dict):
            snap = {"result": snap}
        body = {"ok": True, "ts": _now()}
        body.update(snap)
        body.setdefault("items", [])
        body.setdefault("totals", {})
        return body

    @app.post("/api/v1/ingest")
    async def ingest(req: FastAPIRequest):
        headers = _headers_of(req)
        check_ingest(headers)
        payload = await read_json(req)
        if not isinstance(payload, dict):
            raise ApiError(400, "bad_request", "请求体必须是 JSON 对象")
        result = dash.handle_ingest(payload, headers=headers,
                                    remote=_client_host(req))
        if inspect.isawaitable(result):
            result = await result
        if not isinstance(result, dict):
            result = {"result": result}
        body = {"ok": True, "ts": _now()}
        body.update(result)
        return body

    @app.post("/api/v1/purge")
    async def purge(req: FastAPIRequest):
        headers = _headers_of(req)
        check_admin(headers, req)
        payload = await read_json(req)
        days = payload.get("days") if isinstance(payload, dict) else None
        try:
            days = int(days) if days not in (None, "") else 30
        except (TypeError, ValueError):
            raise ApiError(400, "bad_request", "days 必须是整数")
        if days < 0:
            raise ApiError(400, "bad_request", "days 不能为负")
        result = dash.purge_now(days)
        if inspect.isawaitable(result):
            result = await result
        body = {"ok": True, "ts": _now(), "days": days}
        if isinstance(result, dict):
            body.update(result)
        return body

    # ── 兼容别名：同样的处理函数 + Deprecation 头 ──
    def _deprecate(resp, successor: str):
        if isinstance(resp, dict):
            resp = JSONResponse(resp)
        resp.headers["Deprecation"] = "true"
        resp.headers["Link"] = '<%s>; rel="successor-version"' % successor
        return resp

    for alias_path, target, method, is_ingest in _merge_alias(aliases):
        if target == "/api/v1/ingest" and is_ingest:
            async def _alias_ingest(req: FastAPIRequest, _target=target):
                return _deprecate(await ingest(req), _target)
            app.add_api_route(alias_path, _alias_ingest, methods=[method],
                              include_in_schema=False)
        elif target == "/api/v1/health":
            async def _alias_health(req: FastAPIRequest, _target=target):
                return _deprecate(JSONResponse(health_body(req)), _target)
            app.add_api_route(alias_path, _alias_health, methods=[method],
                              include_in_schema=False)
        elif target == "/api/v1/stats":
            async def _alias_stats(_target=target):
                return _deprecate(JSONResponse(await stats()), _target)
            app.add_api_route(alias_path, _alias_stats, methods=[method],
                              include_in_schema=False)
        elif target == "/api/v1/purge":
            async def _alias_purge(req: FastAPIRequest, _target=target):
                return _deprecate(await purge(req), _target)
            app.add_api_route(alias_path, _alias_purge, methods=[method],
                              include_in_schema=False)

    # ── 子类独有/历史路由（必须注册在兜底转发之前）──
    mount = getattr(dash, "mount_routes", None)
    if callable(mount):
        mount(app)

    # ── 兜底：其余全部转发给 DashboardAPI（/、/dash、/login、/files、images…）──
    @app.api_route("/{path:path}",
                   methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                   include_in_schema=False)
    async def forward(req: FastAPIRequest, path: str):
        body = await req.body()
        query = {k: v[-1] for k, v in
                 parse_qs(req.url.query or "", keep_blank_values=True).items()}
        dreq = DashRequest(method=req.method, path="/" + path, query=query,
                           headers=_headers_of(req), body=body,
                           remote=_client_host(req))
        resp = await inner.handle(dreq)
        if isinstance(resp, StreamResponse):
            return StreamingResponse(resp.chunks, status_code=resp.status,
                                     headers=resp.headers)
        return StarletteResponse(content=resp.body, status_code=resp.status,
                                 headers=resp.headers)

    # ── 统一错误信封 ──
    @app.exception_handler(ApiError)
    async def _api_error(req: FastAPIRequest, exc: ApiError):
        return JSONResponse(exc.payload(), status_code=exc.status)

    @app.exception_handler(Exception)
    async def _unhandled(req: FastAPIRequest, exc: Exception):       # noqa: ARG001
        import traceback
        traceback.print_exc()
        return JSONResponse(ApiError(500, "internal", "服务内部错误").payload(),
                            status_code=500)

    return app


__all__ = ["create_app", "extract_token", "CANONICAL_ENDPOINTS", "DEFAULT_ALIASES"]

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一 API 错误码。

服务型子类（precious-center / stock-center）的 HTTP 壳共用一套错误信封::

    {"ok": false, "code": "bad_request", "error": "...", "detail": ...}

``status`` 是 HTTP 状态码，``code`` 是稳定、可编程判断的字符串。子类在
``handle_ingest()`` 里直接 ``raise ApiError(...)``，壳会转成对应响应。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

#: HTTP 状态码 → 默认错误码
DEFAULT_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "bad_request",
    409: "conflict",
    413: "payload_too_large",
    422: "bad_request",
    429: "quota_exceeded",
    500: "internal",
    501: "unavailable",
    502: "unavailable",
    503: "unavailable",
}


class ApiError(Exception):
    """带 HTTP 状态码和稳定错误码的业务异常。"""

    def __init__(self, status: int, code: str = "", message: str = "",
                 detail: Any = None):
        self.status = int(status)
        self.code = code or DEFAULT_CODES.get(self.status, "internal")
        self.message = message or self.code
        self.detail = detail
        super().__init__(self.message)

    def payload(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "ok": False,
            "code": self.code,
            "error": self.message,
        }
        if self.detail is not None:
            out["detail"] = self.detail
        return out

    def __repr__(self) -> str:                       # pragma: no cover
        return "ApiError(%d, %r, %r)" % (self.status, self.code, self.message)


__all__ = ["ApiError", "DEFAULT_CODES"]

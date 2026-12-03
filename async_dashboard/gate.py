#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""页面口令：给看板加一道「输入密码才能看」的门。

只保护**看**（`/`、`/files/*`、读 API）；写接口本来就有 admin token 与客户端密钥。
口令不落库、不存明文，cookie 里放的是 hmac 签名：

    ad_session = <ts>.<hmac_sha256(password, ts)[:32]>

用法：

    dash = MyDashboard(password="demo-pass")     # 或环境变量 ASYNC_DASHBOARD_PASSWORD
    dash.serve()

没配口令（空串）时整个门是透明代理，行为与以前完全一致。
"""
from __future__ import annotations

import hashlib
import hmac
import time
from typing import Dict

from .http import Request, Response

COOKIE_NAME = "ad_session"
_MSG = "async-dashboard:page-gate"


class PageGate:
    def __init__(self, password: str = "", *, ttl: int = 7 * 86400):
        self.password = str(password or "")
        self.ttl = max(60, int(ttl or 7 * 86400))
        self._secret = self.password.encode("utf-8")

    # ── 状态 ──
    @property
    def enabled(self) -> bool:
        return bool(self.password)

    def ok_password(self, given: str) -> bool:
        return bool(self.password) and hmac.compare_digest(
            str(given or "").encode("utf-8"), self._secret)

    # ── 签名 ──
    def _sig(self, ts: int) -> str:
        return hmac.new(self._secret, ("%s|%d" % (_MSG, ts)).encode("utf-8"),
                        hashlib.sha256).hexdigest()[:32]

    def issue(self) -> str:
        ts = int(time.time())
        return "%d.%s" % (ts, self._sig(ts))

    def valid(self, value: str) -> bool:
        if not self.enabled or not value or "." not in value:
            return False
        ts_s, sig = value.split(".", 1)
        try:
            ts = int(ts_s)
        except ValueError:
            return False
        if ts > time.time() + 60 or time.time() - ts > self.ttl:
            return False
        return hmac.compare_digest(sig, self._sig(ts))

    def check(self, req: Request) -> bool:
        if not self.enabled:
            return True
        raw = req.header("cookie")
        for part in (raw or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE_NAME and self.valid(value):
                return True
        # 允许带 ?k=<口令> 直接进（便于脚本/微信里点一次）
        return self.ok_password(req.query.get("k") or "")

    # ── 响应 ──
    def cookie_header(self) -> Dict[str, str]:
        return {"Set-Cookie": "%s=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d"
                             % (COOKIE_NAME, self.issue(), self.ttl)}

    def login_page(self, err: str = "") -> str:
        tip = ('<p class="err">%s</p>' % err) if err else ""
        return """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>需要口令</title><style>
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
background:#0f1216;color:#e6e9ef;font:15px/1.6 -apple-system,"Noto Sans CJK SC",sans-serif}
form{width:min(320px,86vw);background:#171c23;border:1px solid #242b35;border-radius:12px;
padding:24px}
h1{margin:0 0 14px;font-size:17px;font-weight:600}
input{width:100%%;box-sizing:border-box;padding:10px 12px;border-radius:8px;
border:1px solid #2b333f;background:#0f1216;color:#e6e9ef;font-size:15px;letter-spacing:2px}
button{margin-top:12px;width:100%%;padding:10px;border:0;border-radius:8px;
background:#2f6ee0;color:#fff;font-size:15px;cursor:pointer}
.err{margin:0 0 10px;color:#e05a5a;font-size:13px}
.tip{margin:12px 0 0;color:#8b94a3;font-size:12px}
</style></head><body>
<form method="post" action="/login">
<h1>请输入查看口令</h1>%s
<input type="password" name="password" autofocus autocomplete="current-password"
 placeholder="口令" required>
<button type="submit">进入</button>
<p class="tip">口令由管理员设置，浏览器会记住 7 天。</p>
</form></body></html>""" % tip

    def login_response(self, err: str = "") -> Response:
        return Response.html(self.login_page(err), 401 if err else 200)
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""客户端密钥：多个 client 同步一个 server，每个 client 一把自己的密钥。

为什么不是共享 token
────────────────────
一个主 Server 会被很多台机器（client）同步。共用一把 token 时：一台机器泄露 =
所有机器都要换；审计也说不清是谁写的。所以每个 client 一条记录：

    clients/<client_id> = {
      id, name, machine, salt, secret_hash, enabled, scopes,
      created_at, last_seen
    }

- 签发时**只显示一次明文 secret**，库里只存 `sha256(salt + secret)`；
- 校验用 `hmac.compare_digest`，防时序侧信道；
- 吊销 = `enabled=False`，不删记录，保留审计；
- `machine` 是这台 client 的机器名，写入/同步时强制对齐，防止 A 机器冒充 B。

请求头（二选一）：

    X-Dashboard-Client: c_xxx
    X-Dashboard-Secret: <secret>

    Authorization: Bearer c_xxx:<secret>
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Any, Dict, List, Optional

from .model import now_iso

NS_CLIENT = "clients"


class KeyStore:
    def __init__(self, storage):
        self.storage = storage

    @staticmethod
    def _hash(salt: str, secret: str) -> str:
        return hashlib.sha256((salt + secret).encode("utf-8")).hexdigest()

    # ── 签发 ──
    def create(self, *, name: str = "", machine: str = "",
               client_id: str = "", scopes: Optional[List[str]] = None) -> Dict[str, Any]:
        cid = client_id or ("c_" + secrets.token_hex(6))
        if self.storage.get(NS_CLIENT, cid):
            raise ValueError("client_id 已存在：%s" % cid)
        secret = secrets.token_urlsafe(24)
        salt = secrets.token_hex(8)
        doc = {
            "id": cid,
            "name": (name or cid)[:80],
            "machine": (machine or cid)[:64],
            "salt": salt,
            "secret_hash": self._hash(salt, secret),
            "enabled": True,
            "scopes": scopes or ["read", "write", "sync"],
            "created_at": now_iso(),
            "last_seen": "",
        }
        self.storage.put(NS_CLIENT, cid, doc)
        # 明文 secret 只在签发这一刻返回，库里没有
        return {"id": cid, "secret": secret, "name": doc["name"],
                "machine": doc["machine"]}

    # ── 校验 ──
    def verify(self, client_id: str, secret: str) -> Optional[Dict[str, Any]]:
        if not client_id or not secret:
            return None
        doc = self.storage.get(NS_CLIENT, client_id)
        if not doc or not doc.get("enabled", True):
            return None
        want = str(doc.get("secret_hash") or "")
        got = self._hash(str(doc.get("salt") or ""), secret)
        if not hmac.compare_digest(want, got):
            return None
        doc["last_seen"] = now_iso()
        self.storage.put(NS_CLIENT, client_id, doc)
        return doc

    # ── 管理 ──
    def get(self, client_id: str) -> Optional[Dict[str, Any]]:
        doc = self.storage.get(NS_CLIENT, client_id)
        return self._public(doc) if doc else None

    def list(self) -> List[Dict[str, Any]]:
        return [self._public(d) for d in self.storage.list(NS_CLIENT)]

    def revoke(self, client_id: str) -> bool:
        doc = self.storage.get(NS_CLIENT, client_id)
        if not doc:
            return False
        doc["enabled"] = False
        doc["revoked_at"] = now_iso()
        self.storage.put(NS_CLIENT, client_id, doc)
        return True

    def enable(self, client_id: str) -> bool:
        doc = self.storage.get(NS_CLIENT, client_id)
        if not doc:
            return False
        doc["enabled"] = True
        self.storage.put(NS_CLIENT, client_id, doc)
        return True

    @staticmethod
    def _public(doc: Dict[str, Any]) -> Dict[str, Any]:
        out = {k: v for k, v in doc.items()
               if k not in ("salt", "secret_hash")}
        out["enabled"] = bool(doc.get("enabled", True))
        return out
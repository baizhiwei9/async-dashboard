#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SQLite + MySQL 双库后端。

目标不是「以后可以换」，而是**现在同时在两个库里写、两边随时可读**：

    put / delete  → 两个库都执行成功才算成功（失败会尽力回滚）
    get / list    → 先读主库；主库缺的 key 再从另一个库补
    revision      → 两个库 revision 的最大值，主库切换时不会倒退

启动检查
--------
``DualBackend.__init__`` 会真正对两个库各做一轮 put → get → list → delete
探测（verify）。任一库连不上/少协议/写入或读回不一致，就抛
``DualBackendError``，让异步看板**起不来**。这不是启动日志里的提醒，而是
硬失败——不能支持双库就不允许带着「随时可切」的假象启动。

配置格式
--------
::

    ASYNC_DASHBOARD_STATE='dual:{"primary":"sqlite","sqlite":"sqlite:/path/precious.db","mysql":"mysql://app:pw@host:3306/precious?charset=utf8mb4","bootstrap":true}'

``bootstrap=true`` 会在启动时把当前主库的 docs 全量补到另一个库（只写
docs；项目自定义表用单独迁移脚本）。首次从 SQLite 切到 MySQL 时建议加；
之后写操作两边都走，随时把 ``primary`` 改成 ``mysql`` 再重启即可。
"""
from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Dict, List, Optional

from ..storage import StorageBackend

__all__ = ["DualBackend", "DualBackendError"]


class DualBackendError(RuntimeError):
    """双库不可用或双写不一致；启动阶段会让服务起不来。"""


class DualBackend(StorageBackend):
    name = "dual"
    supports_dual = True

    def __init__(self, backends: Dict[str, StorageBackend], *,
                 primary: str, bootstrap: bool = False, verify: bool = True):
        if not isinstance(backends, dict) or len(backends) < 2:
            raise DualBackendError("双库至少需要两个后端：sqlite 和 mysql")
        self._backends = {str(k): v for k, v in backends.items()}
        self._primary_name = str(primary or "").strip()
        if self._primary_name not in self._backends:
            raise DualBackendError("主库 %r 不在双库配置里：%s"
                                   % (self._primary_name,
                                      "、".join(sorted(self._backends))))
        self._lock = threading.RLock()
        self._verified = False
        if verify:
            self.verify()
        if bootstrap:
            self.bootstrap()

    # ── 启动硬检查 ───────────────────────────────────────
    def verify(self) -> None:
        if self._verified:
            return
        if len(self._backends) != 2:
            raise DualBackendError("双库模式只接受两个后端（sqlite + mysql）")
        probe_ns = "__dual_probe__"
        for name, be in sorted(self._backends.items()):
            missing = [m for m in ("put", "get", "list", "delete")
                       if not callable(getattr(be, m, None))]
            missing += [m for m in ("namespaces", "items")
                        if not callable(getattr(be, m, None))]
            if missing:
                raise DualBackendError(
                    "双库后端 %s 缺少协议方法 %s"
                    % (name, ",".join(missing)))
            marker = "probe-%s" % uuid.uuid4().hex
            doc = {"marker": marker, "at": time.time()}
            try:
                rev0 = int(be.revision())
                be.put(probe_ns, marker, doc)
                got = be.get(probe_ns, marker)
                listed = be.list(probe_ns, prefix=marker)
                items = be.items(probe_ns)
                namespaces = be.namespaces()
                if got != doc:
                    raise DualBackendError(
                        "双库后端 %s 写入后读回不一致" % name)
                if not listed:
                    raise DualBackendError(
                        "双库后端 %s 写入后 list 为空" % name)
                if not any(key == marker and value == doc
                           for key, value in items):
                    raise DualBackendError(
                        "双库后端 %s 写入后 items 不一致" % name)
                if probe_ns not in namespaces:
                    raise DualBackendError(
                        "双库后端 %s 没有报告探测命名空间" % name)
                if int(be.revision()) <= rev0:
                    raise DualBackendError(
                        "双库后端 %s 的 revision 没有递增" % name)
                be.delete(probe_ns, marker)
            except DualBackendError:
                raise
            except Exception as e:                            # noqa: BLE001
                raise DualBackendError(
                    "双库后端 %s 启动探测失败：%s: %s"
                    % (name, type(e).__name__, str(e)[:300])) from e
        # 表结构必须一致：核心表 docs/meta 的列、类型族、主键、可空性逐项比对。
        schemas: Dict[str, Any] = {}
        for name, be in sorted(self._backends.items()):
            fn = getattr(be, "schema", None)
            if callable(fn):
                try:
                    schemas[name] = fn()
                except Exception as e:                        # noqa: BLE001
                    raise DualBackendError(
                        "双库后端 %s 读取表结构失败：%s: %s"
                        % (name, type(e).__name__, str(e)[:300])) from e
        if schemas:
            if len(schemas) != len(self._backends):
                raise DualBackendError(
                    "双库必须两边都能报告表结构；只有：%s"
                    % "、".join(sorted(schemas)))
            names = sorted(schemas)
            base = schemas[names[0]]
            for other in names[1:]:
                if schemas[other] != base:
                    raise DualBackendError(
                        "双库表结构不一致（%s != %s）；必须同时支持 "
                        "SQLite 和 MySQL 且 docs/meta 表结构一致"
                        % (names[0], other))
        self._verified = True

    @classmethod
    def from_mapping(cls, data: Any) -> "DualBackend":
        """配置解析：必须同时给 sqlite 和 mysql，缺一个就拒绝启动。"""
        if not isinstance(data, dict):
            raise DualBackendError("dual 配置必须是 JSON 对象")
        allowed = {"sqlite", "mysql", "primary", "bootstrap"}
        unknown = sorted(set(data) - allowed)
        if unknown:
            raise DualBackendError("dual 配置不认识的键：%s"
                                   % ",".join(unknown))
        for key in ("sqlite", "mysql"):
            if not str(data.get(key) or "").strip():
                raise DualBackendError("双库配置缺少 %s" % key)
        from ..storage import backend_from_spec
        try:
            sqlite = backend_from_spec(str(data["sqlite"]))
            mysql = backend_from_spec(str(data["mysql"]))
        except DualBackendError:
            raise
        except Exception as e:                            # noqa: BLE001
            raise DualBackendError(
                "双库后端初始化失败：%s: %s"
                % (type(e).__name__, str(e)[:300])) from e
        if getattr(sqlite, "name", "") != "sqlite":
            raise DualBackendError("dual.sqlite 必须解析成 SQLite 后端，得到 %s"
                                   % getattr(sqlite, "name", "?"))
        if getattr(mysql, "name", "") != "mysql":
            raise DualBackendError("dual.mysql 必须解析成 MySQL 后端，得到 %s"
                                   % getattr(mysql, "name", "?"))
        primary = str(data.get("primary") or "sqlite").strip().lower()
        if primary not in ("sqlite", "mysql"):
            raise DualBackendError("primary 只能是 sqlite 或 mysql")
        bootstrap = data.get("bootstrap") is True or str(
            data.get("bootstrap") or "").strip().lower() in ("1", "true", "yes")
        return cls({"sqlite": sqlite, "mysql": mysql}, primary=primary,
                   bootstrap=bootstrap)

    # ── 主库切换 ─────────────────────────────────────────
    @property
    def primary_name(self) -> str:
        return self._primary_name

    def switch_primary(self, name: str) -> None:
        name = str(name or "").strip().lower()
        if name not in self._backends:
            raise DualBackendError("没有后端 %s" % name)
        with self._lock:
            self._primary_name = name

    def _order(self) -> List[str]:
        rest = sorted(k for k in self._backends if k != self._primary_name)
        return [self._primary_name] + rest

    # ── 协议 ─────────────────────────────────────────────
    def put(self, ns: str, key: str, doc: Dict[str, Any]) -> None:
        with self._lock:
            old: Dict[str, Any] = {}
            for name in self._order():
                old[name] = self._backends[name].get(ns, key)
            done: List[str] = []
            try:
                for name in self._order():
                    self._backends[name].put(ns, key, doc)
                    done.append(name)
            except Exception as e:                            # noqa: BLE001
                self._rollback_put(ns, key, old, done)
                raise DualBackendError(
                    "双库写入失败（%s）：%s: %s"
                    % (ns, type(e).__name__, str(e)[:300])) from e

    def _rollback_put(self, ns: str, key: str,
                      old: Dict[str, Any], done: List[str]) -> None:
        for name in reversed(done):
            try:
                be = self._backends[name]
                if old.get(name) is None:
                    be.delete(ns, key)
                else:
                    be.put(ns, key, old[name])
            except Exception:                                # noqa: BLE001
                continue

    def get(self, ns: str, key: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            for name in self._order():
                got = self._backends[name].get(ns, key)
                if got is not None:
                    return got
        return None

    def items(self, ns: str) -> List[tuple]:
        with self._lock:
            merged: Dict[str, Any] = {}
            for name in reversed(self._order()):
                be = self._backends[name]
                fn = getattr(be, "items", None)
                if callable(fn):
                    rows = fn(ns)
                else:
                    rows = [(str(i), d) for i, d in enumerate(be.list(ns))]
                for key, doc in rows:
                    merged[str(key)] = doc
            return [(k, merged[k]) for k in sorted(merged)]

    def list(self, ns: str, prefix: str = "") -> List[Dict[str, Any]]:
        return [doc for key, doc in self.items(ns)
                if not prefix or key.startswith(prefix)]

    def namespaces(self) -> List[str]:
        with self._lock:
            out = set()
            for name in self._order():
                be = self._backends[name]
                fn = getattr(be, "namespaces", None)
                if callable(fn):
                    out.update(str(x) for x in fn())
                else:
                    for ns in ("labels", "panels", "facts", "servers", "images",
                               "bundles", "meta", "tombstones", "pull_pending",
                               "datasets"):
                        if be.list(ns):
                            out.add(ns)
            return sorted(out)

    def delete(self, ns: str, key: str) -> bool:
        with self._lock:
            old: Dict[str, Any] = {}
            for name in self._order():
                old[name] = self._backends[name].get(ns, key)
            done: List[str] = []
            any_deleted = False
            try:
                for name in self._order():
                    deleted = bool(self._backends[name].delete(ns, key))
                    done.append(name)
                    any_deleted = any_deleted or deleted
                return any_deleted
            except Exception as e:                            # noqa: BLE001
                for name in reversed(done):
                    try:
                        be = self._backends[name]
                        if old.get(name) is not None:
                            be.put(ns, key, old[name])
                    except Exception:                            # noqa: BLE001
                        continue
                raise DualBackendError(
                    "双库删除失败（%s/%s）：%s: %s"
                    % (ns, key, type(e).__name__, str(e)[:300])) from e

    def revision(self) -> int:
        with self._lock:
            return max(int(self._backends[n].revision())
                       for n in self._backends)

    # ── 维护 ─────────────────────────────────────────────
    def bootstrap(self, *, overwrite: bool = True) -> Dict[str, Any]:
        """把主库 docs 全量补到另一个库；用于首次接 MySQL。"""
        src_name = self._primary_name
        dst_name = next(n for n in self._backends if n != src_name)
        src, dst = self._backends[src_name], self._backends[dst_name]
        copied = skipped = 0
        for ns in src.namespaces():
            fn = getattr(src, "items", None)
            rows = fn(ns) if callable(fn) else []
            for key, doc in rows:
                if not overwrite and dst.get(ns, key) is not None:
                    skipped += 1
                    continue
                dst.put(ns, key, doc)
                copied += 1
        return {"source": src_name, "target": dst_name,
                "copied": copied, "skipped": skipped}

    def vacuum(self) -> Dict[str, Any]:
        out = {}
        for name, be in self._backends.items():
            fn = getattr(be, "vacuum", None)
            if callable(fn):
                try:
                    out[name] = fn()
                except Exception as e:                       # noqa: BLE001
                    out[name] = {"ok": False,
                                 "error": "%s: %s" % (type(e).__name__,
                                                       str(e)[:120])}
        return out

    def health(self) -> Dict[str, Any]:
        with self._lock:
            children = {}
            for name, be in self._backends.items():
                try:
                    children[name] = be.health()
                except Exception as e:                       # noqa: BLE001
                    children[name] = {"backend": getattr(be, "name", name),
                                      "error": "%s: %s"
                                      % (type(e).__name__, str(e)[:160])}
            return {"backend": self.name, "primary": self._primary_name,
                    "verified": self._verified, "backends": children,
                    "revision": self.revision()}

    def close(self) -> None:
        for be in self._backends.values():
            try:
                be.close()
            except Exception:                                # noqa: BLE001
                continue

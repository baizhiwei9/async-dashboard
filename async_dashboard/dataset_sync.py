#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""数据集同步模式（dataset sync）。

与网页包/图片同步不同，这里传的是**数据**而不是渲染好的 HTML：

    client                     server
    SQLite/JSON  --gzip(JSON)-->  /api/v1/datasets
                                    │ 任务归属 + 防覆写检查
                                    ▼
                                展示层 datasets（TTL，默认 7 天、最长 30 天）
                                    │
                                    └─ table 窗口（K2 子 tab）

设计约束
--------
- 传输：一个 gzip 压缩的 JSON 流，HTTP body；服务端解开、校验、落库。
- 显示层：服务端只保存「要展示的行」与元数据，默认 7 天，最长 30 天；
  客户端的原始 SQLite 不随同步上传，也不被服务端改写。
- 防覆写：服务端按 ``task + data_date`` 检查。若本机（接收端）自己正在跑
  这个任务、且本机当天已有该任务的数据，则拒收；若本机没有该任务/没有
  当天数据/不是本机写的，则接受远端。同一来源机器同一天的重复包：
  内容相同视为幂等 skip，内容不同直接 409，不静默覆盖。
- 机器白名单沿用框架的 ``allowed_machines``；Hermes 等四台机器由部署配置
  声明，不在代码里硬编码。
"""
from __future__ import annotations

import gzip
import hashlib
import json
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from .model import DATA_MAX_TABLE_COLS, DATA_MAX_TABLE_ROWS

DATASET_SCHEMA = "dataset/1"
DATASET_NAMESPACE = "datasets"
DEFAULT_RETENTION_DAYS = 7
MAX_RETENTION_DAYS = 30

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class DatasetError(ValueError):
    """数据同步的可预期拒绝；API 层把它映射成 400/409。"""

    def __init__(self, message: str, *, code: str = "invalid_dataset",
                 status: int = 400):
        super().__init__(message)
        self.message = str(message)
        self.code = str(code)
        self.status = int(status)


def _safe_id(value: Any, field: str) -> str:
    got = str(value or "").strip()
    if not _ID_RE.match(got):
        raise DatasetError(
            "%s 只允许字母数字开头，长度 1–64，字符限 "
            "A-Z a-z 0-9 _ . -：%r" % (field, got[:80]),
            code="invalid_" + field,
        )
    return got


def _safe_date(value: Any) -> str:
    got = str(value or "").strip()[:10]
    if not _DATE_RE.match(got):
        raise DatasetError("data_date 必须是 YYYY-MM-DD：%r" % (str(value or "")[:40],),
                           code="invalid_data_date")
    try:
        datetime.strptime(got, "%Y-%m-%d")
    except ValueError:
        raise DatasetError("data_date 不是有效日期：%s" % got, code="invalid_data_date")
    return got


def _jsonable(value: Any, field: str) -> Any:
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as e:
        raise DatasetError("%s 不是可序列化 JSON：%s" % (field, str(e)[:160]),
                           code="not_json")
    return value


def _content_sha(task: str, dataset: str, data_date: str,
                 columns: Any, rows: Any) -> str:
    raw = json.dumps(
        {"task": task, "dataset": dataset, "data_date": data_date,
         "columns": columns, "rows": rows},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _normalise_display(raw: Any, *, task: str, dataset: str,
                       title: str) -> Dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    enabled = raw.get("enabled", True)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() not in ("0", "false", "no", "off")
    out = {
        "enabled": bool(enabled),
        "tab": _safe_id(raw.get("tab") or "p_physical", "display.tab"),
        "tab_title": str(raw.get("tab_title") or "实物研究站")[:120],
        "section": str(raw.get("section") or "physical")[:32],
        # 一个任务一包数据；默认用 task 作 panel key，避免多个子任务都发
        # dataset=main 时在同一个 tab 里互相覆盖。
        "panel": _safe_id(raw.get("panel") or task, "display.panel"),
        "title": str(raw.get("title") or title or dataset)[:160],
        "order": _int_or(raw.get("tab_order"), 80),
        "panel_order": _int_or(raw.get("panel_order"), 100),
        "visibility": str(raw.get("visibility") or "public")[:16],
    }
    return out


def _int_or(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(default)


def normalize_payload(payload: Any) -> Dict[str, Any]:
    """校验并规范化一次 dataset 同步。返回可直接入库的 dict。"""
    if not isinstance(payload, dict):
        raise DatasetError("body 必须是 JSON 对象")
    schema = str(payload.get("schema") or DATASET_SCHEMA)
    if schema != DATASET_SCHEMA:
        raise DatasetError("不支持的 schema：%s" % schema[:60],
                           code="unsupported_schema")
    task = _safe_id(payload.get("task"), "task")
    dataset = _safe_id(payload.get("dataset") or "main", "dataset")
    data_date = _safe_date(payload.get("data_date") or payload.get("date"))

    rows = payload.get("rows")
    if not isinstance(rows, list):
        raise DatasetError("rows 必须是数组", code="invalid_rows")
    columns = payload.get("columns")
    if not columns:
        if rows and isinstance(rows[0], dict):
            columns = list(rows[0].keys())
        elif rows and isinstance(rows[0], (list, tuple)):
            columns = ["c%d" % (i + 1) for i in range(len(rows[0]))]
        else:
            columns = []
    if not isinstance(columns, list) or not columns:
        raise DatasetError("columns 必须是非空数组（或 rows 为对象数组以便推导）",
                           code="invalid_columns")
    rows = _jsonable(rows, "rows")
    columns = _jsonable(columns, "columns")
    row_count = len(rows)
    column_count = len(columns)
    rows = rows[:DATA_MAX_TABLE_ROWS]
    columns = columns[:DATA_MAX_TABLE_COLS]
    truncated_rows = max(0, row_count - len(rows))
    truncated_cols = max(0, column_count - len(columns))

    retention = payload.get("retention_days", DEFAULT_RETENTION_DAYS)
    try:
        retention = int(retention)
    except (TypeError, ValueError):
        raise DatasetError("retention_days 必须是整数", code="invalid_retention")
    if retention < 1 or retention > MAX_RETENTION_DAYS:
        raise DatasetError("retention_days 必须在 1–%d 天之间" % MAX_RETENTION_DAYS,
                           code="invalid_retention")
    title = str(payload.get("title") or payload.get("caption") or dataset)[:160]
    display = _normalise_display(payload.get("display"), task=task,
                                 dataset=dataset, title=title)
    meta = payload.get("meta")
    if meta is None:
        meta = {}
    if not isinstance(meta, dict):
        raise DatasetError("meta 必须是对象", code="invalid_meta")
    _jsonable(meta, "meta")
    source = str(payload.get("source") or "")[:200]
    now = time.time()
    return {
        "schema": DATASET_SCHEMA,
        "task": task,
        "dataset": dataset,
        "data_date": data_date,
        "columns": columns,
        "rows": rows,
        "column_count": column_count,
        "row_count": row_count,
        "truncated_cols": truncated_cols,
        "truncated_rows": truncated_rows,
        "caption": str(payload.get("caption") or "")[:200],
        "note": str(payload.get("note") or "")[:400],
        "title": title,
        "meta": meta,
        "source": source,
        "retention_days": retention,
        "expires_at_ts": now + retention * 86400.0,
        "content_sha256": _content_sha(task, dataset, data_date, columns, rows),
        "display": display,
    }


def encode_dataset(payload: Dict[str, Any]) -> bytes:
    """客户端压缩：gzip(JSON)。"""
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"),
                     allow_nan=False).encode("utf-8")
    return gzip.compress(raw, compresslevel=6)


def decode_dataset(raw: bytes, content_encoding: str = "") -> Dict[str, Any]:
    """服务端解压：识别 Content-Encoding: gzip 或 gzip magic，兼容明文 JSON。"""
    data = bytes(raw or b"")
    if not data:
        raise DatasetError("空的 dataset body", code="empty_body")
    if "gzip" in str(content_encoding or "").lower() or data[:2] == b"\x1f\x8b":
        try:
            data = gzip.decompress(data)
        except (OSError, EOFError, ValueError) as e:
            raise DatasetError("gzip 解压失败：%s" % str(e)[:160],
                               code="bad_gzip")
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise DatasetError("JSON 解析失败：%s" % str(e)[:160], code="bad_json")


def expires_at_iso(ts: float) -> str:
    return datetime.fromtimestamp(float(ts)).astimezone().strftime(
        "%Y-%m-%dT%H:%M:%S%z")


def is_expired(doc: Dict[str, Any], now: Optional[float] = None) -> bool:
    ts = doc.get("expires_at_ts")
    try:
        return float(ts) <= (time.time() if now is None else float(now))
    except (TypeError, ValueError):
        return False


def snapshot_base(machine: str, task: str, dataset: str, data_date: str) -> str:
    """storage 里的稳定 key（不含 origin 前缀；origin 由 _put_doc 加）。"""
    return "%s/%s/%s/%s" % (_safe_id(machine, "machine"), task, dataset, data_date)


def dataset_public(doc: Dict[str, Any], *, include_rows: bool = False) -> Dict[str, Any]:
    out = {
        "id": doc.get("key") or doc.get("id") or "",
        "schema": doc.get("schema") or DATASET_SCHEMA,
        "machine": doc.get("machine") or "",
        "task": doc.get("task") or "",
        "dataset": doc.get("dataset") or "",
        "data_date": doc.get("data_date") or "",
        "columns": doc.get("columns") or [],
        "row_count": doc.get("row_count", len(doc.get("rows") or [])),
        "column_count": doc.get("column_count", len(doc.get("columns") or [])),
        "truncated_rows": doc.get("truncated_rows", 0),
        "truncated_cols": doc.get("truncated_cols", 0),
        "received_at": doc.get("received_at") or "",
        "expires_at": doc.get("expires_at") or "",
        "retention_days": doc.get("retention_days"),
        "source": doc.get("source") or "",
        "title": doc.get("title") or "",
        "caption": doc.get("caption") or "",
        "note": doc.get("note") or "",
        "content_sha256": doc.get("content_sha256") or "",
        "meta": doc.get("meta") or {},
    }
    if include_rows:
        out["rows"] = doc.get("rows") or []
    return out


__all__ = [
    "DATASET_SCHEMA", "DATASET_NAMESPACE", "DEFAULT_RETENTION_DAYS",
    "MAX_RETENTION_DAYS", "DatasetError", "normalize_payload",
    "encode_dataset", "decode_dataset", "snapshot_base",
    "dataset_public", "expires_at_iso", "is_expired",
]

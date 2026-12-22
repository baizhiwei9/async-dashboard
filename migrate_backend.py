#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""看板库搬家：把一份存储后端（sqlite / file / mysql）的 docs 全量拷到另一份。

切换数据库（SQLite → MySQL 或 SQLite → MySQL 再回切）时用：两份后端都用
``backend_from_spec`` 同一套协议，所以搬家只需要读写 ``docs`` 表：

    python3 migrate_backend.py \
        --src sqlite:/root/ghwork/precious-task/dashboard/precious.db \
        --dst 'mysql://app:pw@127.0.0.1:3306/precious?charset=utf8mb4'

    # 预演（只数数，不写）
    python3 migrate_backend.py --src ... --dst ... --dry-run

幂等：同一 (ns, key) 覆盖写（put 是 upsert）。搬完两个库的 revision 会各自变化，
客户端靠 revision 判断刷新，不用手改。
"""
from __future__ import annotations

import argparse
import json
import sys

from async_dashboard.storage import backend_from_spec


def _rows_from_sqlite(path: str):
    import sqlite3
    conn = sqlite3.connect(path, timeout=10)
    try:
        cur = conn.execute("SELECT ns, key, doc FROM docs ORDER BY ns, key")
        return [(ns, key, doc) for ns, key, doc in cur.fetchall()]
    finally:
        conn.close()


def _rows_from_mysql(be) -> list:
    rows = be.query("SELECT ns, `key` AS k, doc FROM docs ORDER BY ns, `key`")
    return [(r["ns"], r["k"], r["doc"]) for r in rows]


def _rows_from_file(path: str) -> list:
    try:
        with open(path, encoding="utf-8") as f:
            snap = json.load(f)
    except FileNotFoundError:
        return []
    data = snap.get("data") if isinstance(snap, dict) else {}
    rows = []
    for ns, items in sorted((data or {}).items()):
        for key, doc in sorted((items or {}).items()):
            rows.append((ns, key, json.dumps(doc, ensure_ascii=False)))
    return rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__ or "")
    ap.add_argument("--src", required=True, help="源：sqlite:/path.db | file:/path.json | mysql://...")
    ap.add_argument("--dst", required=True, help="目标：同上")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)

    src_spec, dst_spec = a.src, a.dst
    if not src_spec.startswith(("sqlite:", "mysql://", "mariadb://", "file:")):
        m = "sqlite:" if src_spec.endswith((".db", ".sqlite", ".sqlite3")) else "file:"
        src_spec = m + src_spec

    if src_spec.startswith("sqlite:"):
        rows = _rows_from_sqlite(src_spec[7:])
    elif src_spec.startswith("file:"):
        rows = _rows_from_file(src_spec[5:])
    else:
        rows = _rows_from_mysql(backend_from_spec(src_spec))

    sys.stdout.write(f"[migrate] 源 {len(rows)} 条（{src_spec.split('?')[0]}）\n")
    sys.stdout.flush()
    if a.dry_run:
        from collections import Counter
        sys.stdout.write("[migrate] 预演： %s\n" % dict(Counter(r[0] for r in rows)))
        return 0

    dst = backend_from_spec(dst_spec)
    n = 0
    for ns, key, doc in rows:
        try:
            obj = json.loads(doc) if isinstance(doc, str) else doc
        except ValueError:
            continue
        dst.put(ns, key, obj)
        n += 1
        if n % 50 == 0:
            sys.stdout.write(f"[migrate] {n}/{len(rows)}\n")
            sys.stdout.flush()
    sys.stdout.write(
        f"[migrate] 写入 {n} 条 → {dst_spec.split('?')[0]}；dst revision={dst.revision()}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

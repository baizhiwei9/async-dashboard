#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把「网页」拍成一个自包含单 HTML —— 只存 blob 的服务才收得下。

场景：远端不是 Async Dashboard（没有 ``/api/v1/bundles``、不解包 zip），只有一个
``POST /api/v1/images/{task_key}`` 的媒体服务。报告是「index.html + css + 图片」
一整套时，直接传 zip 上去只是一个 .zip blob，浏览器打不开；传 index.html 又缺资源。

所以先在客户端把资源都内联成 data URI（css → ``<style>``、js → 内联、
img / css url() → base64 或 svg 原文），再当成一个 ``text/html`` blob 传上去。
取回来就是一份能直接 iframe 的页面。

    flatten_zip(zip_bytes)      → (html_bytes, report)
    flatten_html(html_text)     → (html_bytes, report)
    flatten_path("/path/dir")   → (html_bytes, report)   # 目录或单文件
    flatten(value)              → 自动识别 zip / html

report 里 ``missing`` 是找不到的资源（保留原引用，不中断），``inlined`` 是内联计数。
"""
from __future__ import annotations

import base64
import io
import os
import re
import zipfile
from typing import Any, Dict, Optional, Tuple

from .bundles import (BundleError, GZIP_MAGIC, MAX_FILES, MAX_UNZIP, MAX_ZIP,
                      ZIP_MAGICS, _safe_rel)

MAX_RESOURCE = 8 * 1024 * 1024        # 单个资源上限
MAX_TOTAL = 64 * 1024 * 1024          # 内联后总大小上限
ENTRY_CANDIDATES = ("index.html", "index.htm", "report.html", "report.htm")

MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".webp": "image/webp", ".gif": "image/gif", ".ico": "image/x-icon",
        ".svg": "image/svg+xml", ".bmp": "image/bmp",
        ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf",
        ".otf": "font/otf", ".css": "text/css", ".js": "text/javascript",
        ".mjs": "text/javascript", ".json": "application/json",
        ".csv": "text/csv", ".pdf": "application/pdf"}

LINK_RE = re.compile(r"<link\b[^>]*>", re.I)
SCRIPT_RE = re.compile(r"<script\b[^>]*>.*?</script\s*>", re.I | re.S)
IMG_RE = re.compile(r"<img\b[^>]*>", re.I)
SRC_RE = re.compile(r"""(\bsrc\s*=\s*)(["'])(.*?)\2""", re.I | re.S)
HREF_RE = re.compile(r"""(\bhref\s*=\s*)(["'])(.*?)\2""", re.I | re.S)
CSS_URL_RE = re.compile(r"""url\(\s*(['"]?)([^'")]+)\1\s*\)""", re.I)


def _is_external(ref: str) -> bool:
    """http(s)、协议相对、data:、锚点、站内绝对路径 —— 都不动。"""
    ref = str(ref or "").strip()
    return (not ref or ref.startswith(("#", "data:", "http://", "https://",
                                       "//", "mailto:", "javascript:")))


def _mime_of(name: str, data: bytes = b"") -> str:
    ext = os.path.splitext(str(name or ""))[1].lower()
    return MIME.get(ext) or "application/octet-stream"


def _data_uri(name: str, data: bytes) -> str:
    mime = _mime_of(name, data)
    if mime in ("image/svg+xml", "text/css", "text/javascript"):
        # 文本类走 utf-8 原文，体积小、也便于调试
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return "data:%s;base64,%s" % (mime, base64.b64encode(data).decode("ascii"))
        return ("data:%s;charset=utf-8,%s"
                % (mime, text.replace("%", "%25").replace("#", "%23")))
    return "data:%s;base64,%s" % (mime, base64.b64encode(data).decode("ascii"))


class _Files:
    """zip 内的文件表 + 目录读取；都按相对路径取值，防穿越。"""

    def __init__(self, table: Optional[Dict[str, bytes]] = None, root: str = ""):
        self.table = {_safe_rel(k): v for k, v in (table or {}).items()}
        self.root = root

    def has(self, rel: str) -> bool:
        return bool(self.read(rel))

    def read(self, rel: str) -> Optional[bytes]:
        try:
            safe = _safe_rel(rel)
        except BundleError:
            return None
        if safe in self.table:
            return self.table[safe]
        if self.root:
            full = os.path.realpath(os.path.join(self.root, safe))
            base = os.path.realpath(self.root)
            if full.startswith(base + os.sep) and os.path.isfile(full):
                try:
                    with open(full, "rb") as f:
                        return f.read()
                except OSError:
                    return None
        return None


def _resolve(base_rel: str, ref: str) -> str:
    """相对引用按引用者所在目录解析，取不到原值。"""
    ref = str(ref or "").split("?")[0].split("#")[0].strip()
    if not ref:
        return ""
    try:
        joined = os.path.normpath(os.path.join(os.path.dirname(base_rel), ref))
        return _safe_rel(joined)
    except BundleError:
        return ""


def _inline_css(css: str, base_rel: str, files: _Files,
                report: Dict[str, Any]) -> str:
    def repl(m):
        raw = m.group(2)
        if _is_external(raw):
            return m.group(0)
        rel = _resolve(base_rel, raw)
        data = files.read(rel) if rel else None
        if data is None:
            report["missing"].append(rel or raw)
            return m.group(0)
        report["inlined"]["css_url"] += 1
        return "url(%s)" % _data_uri(rel, data)
    return CSS_URL_RE.sub(repl, css)


def flatten_html(text: str, *, entry: str = "index.html",
                 files: Optional[_Files] = None) -> Tuple[bytes, Dict[str, Any]]:
    """把一份 HTML 里的相对资源内联掉；已是单文件时通常什么都不用做。"""
    files = files or _Files()
    report: Dict[str, Any] = {"entry": entry, "flattened": False,
                              "inlined": {"css": 0, "js": 0, "img": 0, "css_url": 0},
                              "missing": [], "bytes": 0}

    def link_repl(m):
        tag = m.group(0)
        if "stylesheet" not in tag.lower():
            return tag
        href = HREF_RE.search(tag)
        if not href or _is_external(href.group(3)):
            return tag
        rel = _resolve(entry, href.group(3))
        data = files.read(rel) if rel else None
        if data is None:
            report["missing"].append(rel or href.group(3))
            return tag
        css = _inline_css(data.decode("utf-8", "replace"), rel, files, report)
        report["inlined"]["css"] += 1
        report["flattened"] = True
        return "<style>\n%s\n</style>" % css

    def script_repl(m):
        tag = m.group(0)
        src = SRC_RE.search(tag)
        if not src or _is_external(src.group(3)):
            return tag
        rel = _resolve(entry, src.group(3))
        data = files.read(rel) if rel else None
        if data is None:
            report["missing"].append(rel or src.group(3))
            return tag
        js = data.decode("utf-8", "replace").replace("</script", "<\\/script")
        kind = re.search(r"""\btype\s*=\s*["']([^"']+)["']""", tag, re.I)
        attr = ' type="%s"' % kind.group(1) if kind else ""
        report["inlined"]["js"] += 1
        report["flattened"] = True
        return "<script%s>\n%s\n</script>" % (attr, js)

    def img_repl(m):
        tag = m.group(0)
        src = SRC_RE.search(tag)
        if not src or _is_external(src.group(3)):
            return tag
        rel = _resolve(entry, src.group(3))
        data = files.read(rel) if rel else None
        if data is None:
            report["missing"].append(rel or src.group(3))
            return tag
        report["inlined"]["img"] += 1
        report["flattened"] = True
        return SRC_RE.sub(lambda mm: '%s%s%s%s' % (mm.group(1), mm.group(2),
                                                   _data_uri(rel, data), mm.group(2)),
                          tag, count=1)

    out = LINK_RE.sub(link_repl, text)
    out = SCRIPT_RE.sub(script_repl, out)
    out = IMG_RE.sub(img_repl, out)
    body = out.encode("utf-8")
    report["bytes"] = len(body)
    if len(body) > MAX_TOTAL:
        raise BundleError("内联后太大：%d > %d 字节" % (len(body), MAX_TOTAL))
    return body, report


def flatten_zip(data: bytes) -> Tuple[bytes, Dict[str, Any]]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError) as e:
        raise BundleError("不是合法 zip：%s" % e)
    table: Dict[str, bytes] = {}
    total = 0
    for info in zf.infolist():
        if info.is_dir():
            continue
        rel = _safe_rel(info.filename)
        if int(info.file_size or 0) > MAX_RESOURCE:
            raise BundleError("单个资源太大：%s" % rel)
        total += int(info.file_size or 0)
        if total > MAX_TOTAL:
            raise BundleError("解压后太大（>%d 字节）" % MAX_TOTAL)
        with zf.open(info) as src:
            table[rel] = src.read(MAX_RESOURCE + 1)
    entry = ""
    for cand in ENTRY_CANDIDATES:
        if cand in table:
            entry = cand
            break
    if not entry:
        htmls = [k for k in table if k.lower().endswith((".html", ".htm"))]
        if not htmls:
            raise BundleError("压缩包里没有入口页（index.html）")
        entry = sorted(htmls)[0]
    text = table[entry].decode("utf-8", "replace")
    body, report = flatten_html(text, entry=entry, files=_Files(table))
    report["zip_files"] = len(table)
    return body, report


def flatten_path(path: str) -> Tuple[bytes, Dict[str, Any]]:
    path = os.path.expanduser(str(path or ""))
    if os.path.isdir(path):
        table: Dict[str, bytes] = {}
        for root, _dirs, names in os.walk(path):
            for name in names:
                full = os.path.join(root, name)
                rel = _safe_rel(os.path.relpath(full, path).replace(os.sep, "/"))
                with open(full, "rb") as f:
                    table[rel] = f.read(MAX_RESOURCE + 1)
        entry = ""
        for cand in ENTRY_CANDIDATES:
            if cand in table:
                entry = cand
                break
        if not entry:
            htmls = [k for k in table if k.lower().endswith((".html", ".htm"))]
            if not htmls:
                raise BundleError("目录里没有入口页（index.html）")
            entry = sorted(htmls)[0]
        body, report = flatten_html(table[entry].decode("utf-8", "replace"),
                                    entry=entry, files=_Files(table))
        report["dir_files"] = len(table)
        return body, report
    with open(path, "rb") as f:
        data = f.read(MAX_TOTAL + 1)
    return flatten(data, entry_hint=os.path.basename(path))


def flatten(value, *, entry_hint: str = "index.html") -> Tuple[bytes, Dict[str, Any]]:
    """自动识别：zip（PK 魔数）→ 解包内联；否则当 HTML 原文。"""
    if isinstance(value, str):
        value = value.encode("utf-8")
    data = bytes(value or b"")
    if not data:
        raise BundleError("空内容")
    if data[:4] == b"PK\x03\x04":
        return flatten_zip(data)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise BundleError("既不是 zip，也不是 UTF-8 的 HTML")
    head = text[:8192]
    if "<" not in head or ">" not in head:
        raise BundleError("内容既不是 zip，也不像 HTML")
    entry = entry_hint if entry_hint.lower().endswith((".html", ".htm")) else "index.html"
    return flatten_html(text, entry=entry)


# ── 网页包打包：目录 / 单 HTML → zip（bundle push 直接吃）────────────────
MAX_PACK_FILE = 16 * 1024 * 1024      # 单个资源上限（与压缩包本体上限一致）
_HIDDEN_DIRS = {"__pycache__"}


def _pick_entry(names, entry: str = "") -> str:
    """选入口页：显式指定 > index.html/report.html > 任意 html。"""
    names = set(names)
    if entry:
        rel = _safe_rel(entry)
        if rel not in names:
            raise BundleError("压缩包里没有入口页：%s" % rel)
        return rel
    for cand in ENTRY_CANDIDATES:
        if cand in names:
            return cand
    htmls = sorted(k for k in names if k.lower().endswith((".html", ".htm")))
    if not htmls:
        raise BundleError("没有入口页（index.html / report.html）")
    return htmls[0]


def _pack_zip(table: Dict[str, bytes]) -> bytes:
    """固定时间戳打包：同一份内容每次 sha 一致，同步不会重复推。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in sorted(table):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, table[name])
    data = buf.getvalue()
    if len(data) > MAX_ZIP:
        raise BundleError("打包后太大：%d > %d 字节（可先压缩图片或拆分页面）"
                          % (len(data), MAX_ZIP))
    return data


def _walk_table(base: str, skip: Tuple[str, ...] = (),
                page: Optional[bytes] = None) -> Tuple[Dict[str, bytes], int]:
    """把一个目录下的普通文件收成 {相对路径: 字节}；跳过隐藏/软链/缓存。"""
    table: Dict[str, bytes] = {}
    if page is not None:
        table["index.html"] = page
    total = len(page or b"")
    skipped = 0
    for root, dirs, names in os.walk(base):
        dirs[:] = sorted(d for d in dirs
                         if not d.startswith(".") and d not in _HIDDEN_DIRS
                         and not os.path.islink(os.path.join(root, d)))
        for name in sorted(names):
            full = os.path.join(root, name)
            rel = _safe_rel(os.path.relpath(full, base).replace(os.sep, "/"))
            if (name.startswith(".") or os.path.islink(full)
                    or not os.path.isfile(full) or rel in skip):
                skipped += 1
                continue
            size = os.path.getsize(full)
            if size > MAX_PACK_FILE:
                raise BundleError("单个文件太大：%s（%d > %d 字节）"
                                  % (rel, size, MAX_PACK_FILE))
            if total + size > MAX_UNZIP:
                raise BundleError("目录太大：超过 %d 字节（先精简目录或拆包）"
                                  % MAX_UNZIP)
            with open(full, "rb") as f:
                table[rel] = f.read()
            total += size
            if len(table) > MAX_FILES:
                raise BundleError("文件太多：超过 %d 个（先精简目录或拆包）"
                                  % MAX_FILES)
    return table, skipped


def pack_webpage(path: str, entry: str = "") -> Tuple[bytes, Dict[str, Any]]:
    """目录 / 单 HTML / zip → 网页包 zip 字节（可直接 ``bundle push``）。

    单 HTML 会把**同目录资源一起打包**，并把页面改名 ``index.html``，
    这样报告页引用的图片/CSS/JS 不用先手工压 zip；目录则整棵打包并自动选入口；
    已经是 zip 的原样返回（不重压，sha 不变）。

    返回 ``(zip_bytes, meta)``；``meta`` 里有 ``kind`` / ``entry`` / ``files`` /
    ``bytes`` / ``skipped``，CLI 会把它一起打印出来，便于核对到底传了什么。
    """
    full = os.path.expanduser(str(path or ""))
    if not full or not os.path.exists(full):
        raise BundleError("文件不存在：%s" % path)
    if os.path.isdir(full):
        table, skipped = _walk_table(full)
        entry = _pick_entry(table, entry)
        data = _pack_zip(table)
        return data, {"kind": "dir", "entry": entry, "files": len(table),
                      "bytes": len(data), "skipped": skipped}
    if os.path.islink(full) or not os.path.isfile(full):
        raise BundleError("不是常规文件：%s" % path)
    with open(full, "rb") as f:
        raw = f.read(MAX_ZIP + 1)
    if len(raw) > MAX_ZIP:
        raise BundleError("文件太大：%d > %d 字节" % (len(raw), MAX_ZIP))
    if any(raw.startswith(m) for m in ZIP_MAGICS):
        try:
            names = [_safe_rel(n) for n in zipfile.ZipFile(io.BytesIO(raw)).namelist()
                     if not n.endswith("/")]
        except (zipfile.BadZipFile, OSError) as e:
            raise BundleError("不是合法 zip：%s" % e)
        entry = _pick_entry(names, entry)
        return raw, {"kind": "zip", "entry": entry, "files": len(names),
                     "bytes": len(raw), "skipped": 0}
    if raw.startswith(GZIP_MAGIC):
        return raw, {"kind": "gzip", "entry": _safe_rel(entry) if entry
                     else "index.html", "files": 1, "bytes": len(raw),
                     "skipped": 0}
    if os.path.splitext(full)[1].lower() not in (".html", ".htm"):
        raise BundleError("只支持 .html/.htm 文件、目录、zip 或 .gz：%s" % path)
    table, skipped = _walk_table(os.path.dirname(full) or ".",
                                 skip=("index.html", os.path.basename(full)),
                                 page=raw)
    entry = "index.html"
    data = _pack_zip(table)
    return data, {"kind": "html", "entry": entry, "files": len(table),
                  "bytes": len(data), "skipped": skipped}

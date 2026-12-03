#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HTML 压缩包（bundle）：**tab 页是 key，zip 是 value**。

任务产出的报告往往不是一个 HTML，而是 HTML + 同目录的图片/CSS。把它们打成一个
zip 传上来，服务端解包到 ``<bundle 根>/<tab>/``，页面就能用 iframe 直接打开
``/files/bundles/<tab>/index.html``——不再依赖「生成报告那台机器的本地目录」。

    POST /api/v1/bundles/<tab>     body = zip 原始字节（或 JSON {"zip_b64":...}）
    GET  /api/v1/bundles           列表
    GET  /api/v1/bundles/<tab>     元信息（大小/入口/文件数/sha256）
    GET  /api/v1/bundles/<tab>/download  下载 zip
    GET  /files/bundles/<tab>/<path>     解包后的静态文件

安全边界（都会拒绝并抛 :class:`BundleError`）：绝对路径、``..`` 穿越、非常规文件、
超过大小/文件数上限、解压后总大小超限、非白名单扩展名。
"""
from __future__ import annotations

import base64
import hashlib
import html as _html
import io
import os
import re
import shutil
import tempfile
import time
import zipfile
from typing import Any, Dict, List, Optional, Tuple

NS_BUNDLE = "bundles"
ENTRY_DEFAULT = "index.html"
MAX_ZIP = 16 * 1024 * 1024          # 压缩包本体上限
MAX_UNZIP = 64 * 1024 * 1024        # 解压后总大小上限
MAX_FILES = 500
TAB_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.\-]{0,63}$")
ALLOW_EXT = {".html", ".htm", ".css", ".js", ".mjs", ".json", ".map", ".png",
             ".jpg", ".jpeg", ".webp", ".svg", ".gif", ".ico", ".csv", ".pdf",
             ".txt", ".md", ".woff", ".woff2", ".ttf", ".otf"}


class BundleError(ValueError):
    """压缩包不合法（路径穿越、太大、缺入口页……）。"""


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _safe_rel(name: str) -> str:
    """把压缩包里的文件名规范成安全的相对路径；任何越界都抛 BundleError。

    注意不能写成 ``normpath(rel).lstrip("./")``：lstrip 是按字符集剥离，
    会把 ``../evil.html`` 剥成 ``evil.html``，穿越就被放过去了。
    """
    rel = str(name or "").replace("\\", "/").strip()
    if not rel or rel.startswith("/") or os.path.isabs(rel):
        raise BundleError("压缩包里有非法路径：%s" % name)
    rel = os.path.normpath(rel)
    if rel in (".", "..") or rel.startswith("../") or rel.startswith("..\\"):
        raise BundleError("压缩包里有非法路径：%s" % name)
    if os.path.isabs(rel):
        raise BundleError("压缩包里有非法路径：%s" % name)
    return rel


ZIP_MAGIC = b"PK\x03\x04"


def _looks_base64(text: str) -> bool:
    t = re.sub(r"\s+", "", str(text or ""))
    return len(t) >= 16 and re.fullmatch(r"[A-Za-z0-9+/=_-]+", t) is not None


def _decode_value(value) -> Tuple[bytes, str]:
    """把 value 归一成 ``(字节, "zip" | "html")``。

    value **不必是压缩包**，三种形态自动识别：

    1. 真 zip（二进制）或 zip 的 base64（转义成一个字符串传）；
    2. 单个 HTML 的 base64（转义）；
    3. 单个 HTML 原文，包括被 HTML 转义过的 ``&lt;`` 之类（按原意反转义）。

    裸 HTML 不该直接塞进 JSON，所以转义/压缩两种都能收，由这里解码。
    """
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        if raw[:4] == ZIP_MAGIC:
            return raw, "zip"
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw, "zip"
        decoded, kind = _decode_value(text)
        return (decoded, kind) if decoded else (raw, "zip")
    text = str(value or "")
    if not text.strip():
        return b"", "html"
    compact = re.sub(r"[\r\n\t ]+", "", text).replace("-", "+").replace("_", "/")
    if _looks_base64(compact):
        try:
            raw = base64.b64decode(compact + "=" * (-len(compact) % 4))
        except (ValueError, TypeError):
            raw = b""
        if raw[:4] == ZIP_MAGIC:
            return raw, "zip"
        if raw and (b"<" in raw[:4000] or b"<!doctype" in raw[:200].lower()):
            return raw, "html"
    body = text
    if "&lt;" in body or "&amp;" in body or "&#" in body:
        body = _html.unescape(body)
    return body.encode("utf-8"), "html"


def default_root(storage) -> str:
    """bundle 解包目录：优先环境变量，其次跟存储快照放一起，最后落到临时目录。"""
    env = os.environ.get("ASYNC_DASHBOARD_BUNDLES") or ""
    if env:
        return env
    path = getattr(storage, "path", "")
    if path:
        return os.path.join(os.path.dirname(os.path.abspath(path)), "bundles")
    return os.path.join(tempfile.gettempdir(), "async-dashboard-bundles")


class BundleStore:
    def __init__(self, storage, root: str = "", *, max_zip: int = MAX_ZIP,
                 max_unzip: int = MAX_UNZIP, max_files: int = MAX_FILES):
        self.storage = storage
        self.root = os.path.abspath(root or default_root(storage))
        self.max_zip = int(max_zip)
        self.max_unzip = int(max_unzip)
        self.max_files = int(max_files)
        try:
            os.makedirs(self.root, exist_ok=True)
        except OSError:
            pass

    # ── 写 ──
    def put(self, tab: str, value, entry: str = ENTRY_DEFAULT,
            machine: str = "") -> Dict[str, Any]:
        """收 HTML 内容：**zip 字节 / base64（转义）/ 单个 HTML** 自动识别。

        value 不该把裸 HTML 直接塞进 JSON，所以这里三种形态都收：
        真 zip 最省事；base64 适合走 JSON；单个 HTML 原文（含被转义过的）也行。
        """
        tab = str(tab or "").strip()
        if not TAB_RE.match(tab):
            raise BundleError("tab 名不合法（字母数字开头，≤64，允许 ._-）")
        data, kind = _decode_value(value)
        if not data:
            raise BundleError("空内容")
        if len(data) > self.max_zip:
            raise BundleError("内容太大：%d > %d 字节" % (len(data), self.max_zip))
        if kind != "zip":
            return self._put_html(tab, data, entry, machine)
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
        except (zipfile.BadZipFile, OSError) as e:
            raise BundleError("不是合法 zip：%s" % e)

        out = os.path.join(self.root, tab)
        tmp = out + ".tmp.%d" % os.getpid()
        shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp, exist_ok=True)
        total = files = 0
        try:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                rel = _safe_rel(info.filename)
                ext = os.path.splitext(rel)[1].lower()
                if ext and ext not in ALLOW_EXT:
                    raise BundleError("不支持的文件类型：%s" % rel)
                files += 1
                if files > self.max_files:
                    raise BundleError("文件太多（>%d）" % self.max_files)
                total += int(info.file_size or 0)
                if total > self.max_unzip:
                    raise BundleError("解压后太大（>%d 字节）" % self.max_unzip)
                dest = os.path.join(tmp, rel)
                os.makedirs(os.path.dirname(dest) or tmp, exist_ok=True)
                with zf.open(info) as src, open(dest, "wb") as f:
                    shutil.copyfileobj(src, f)
            entry = _safe_rel(entry or ENTRY_DEFAULT)
            if not os.path.isfile(os.path.join(tmp, entry)):
                for cand in ("index.html", "index.htm", "report.html"):
                    if os.path.isfile(os.path.join(tmp, cand)):
                        entry = cand
                        break
                else:
                    raise BundleError("压缩包里没有入口页（index.html）")
            shutil.rmtree(out, ignore_errors=True)
            os.replace(tmp, out)
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        finally:
            try:
                zf.close()
            except Exception:                                     # noqa: BLE001
                pass

        return self._save(tab, data, entry, files, machine, "zip")

    def _put_html(self, tab: str, data: bytes, entry: str,
                  machine: str) -> Dict[str, Any]:
        """单个 HTML（可能已转义）：直接写成 ``<tab>/<entry>``，不打包。"""
        entry = _safe_rel(entry or ENTRY_DEFAULT)
        if os.path.splitext(entry)[1].lower() not in (".html", ".htm"):
            raise BundleError("单文件内容必须是 HTML（entry=%s）" % entry)
        head = data[:8192]
        if b"<" not in head or b">" not in head:
            raise BundleError("内容既不是 zip，也不像 HTML")
        out = os.path.join(self.root, tab)
        tmp = out + ".tmp.%d" % os.getpid()
        shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp, exist_ok=True)
        try:
            dest = os.path.join(tmp, entry)
            os.makedirs(os.path.dirname(dest) or tmp, exist_ok=True)
            with open(dest, "wb") as f:
                f.write(data)
            shutil.rmtree(out, ignore_errors=True)
            os.replace(tmp, out)
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        return self._save(tab, data, entry, 1, machine, "html")

    def _save(self, tab: str, data: bytes, entry: str, files: int,
              machine: str, kind: str) -> Dict[str, Any]:
        doc = {"tab": tab, "entry": entry, "size": len(data), "files": files,
               "kind": kind, "sha256": hashlib.sha256(data).hexdigest(),
               "zip_b64": base64.b64encode(data).decode("ascii"),
               "machine": str(machine or ""), "uploaded_at": _now()}
        self.storage.put(NS_BUNDLE, tab, doc)
        return self.info(tab) or {}

    # ── 读 ──
    def info(self, tab: str) -> Optional[Dict[str, Any]]:
        doc = self.storage.get(NS_BUNDLE, str(tab or ""))
        if not doc:
            return None
        return {k: v for k, v in doc.items() if k != "zip_b64"}

    def data(self, tab: str) -> Optional[bytes]:
        doc = self.storage.get(NS_BUNDLE, str(tab or ""))
        if not doc or not doc.get("zip_b64"):
            return None
        try:
            return base64.b64decode(doc["zip_b64"])
        except (ValueError, TypeError):
            return None

    def browse(self) -> List[Dict[str, Any]]:
        out = []
        for doc in self.storage.list(NS_BUNDLE):
            out.append({k: v for k, v in doc.items() if k != "zip_b64"})
        out.sort(key=lambda d: str(d.get("uploaded_at") or ""), reverse=True)
        return out

    def file(self, tab: str, rel: str) -> Tuple[str, str]:
        """解包后的某个文件：返回 (绝对路径, 错误)。路径穿越一律拒绝。"""
        try:
            safe = _safe_rel(rel)
        except BundleError as e:
            return "", str(e)
        base = os.path.join(self.root, str(tab or ""))
        full = os.path.realpath(os.path.join(base, safe))
        if not full.startswith(os.path.realpath(base) + os.sep):
            return "", "路径不合法"
        if not os.path.isfile(full):
            return "", "文件不存在"
        return full, ""

    def delete(self, tab: str) -> bool:
        tab = str(tab or "")
        shutil.rmtree(os.path.join(self.root, tab), ignore_errors=True)
        return bool(self.storage.delete(NS_BUNDLE, tab))
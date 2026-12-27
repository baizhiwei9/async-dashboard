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
import json
import mimetypes
import os
import queue
import re
import shutil
import tempfile
import threading
import time
import zipfile
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from .watermark import watermark_bytes

NS_BUNDLE = "bundles"
NS_IMAGE = "images"                 # 单独登记图片：不要求 HTML 入口
ENTRY_DEFAULT = "index.html"
MAX_ZIP = 16 * 1024 * 1024          # 压缩包本体上限
MAX_UNZIP = 64 * 1024 * 1024        # 解压后总大小上限
MAX_FILES = 500
MAX_IMAGE = 16 * 1024 * 1024        # 单张图片上限
TAB_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.\-]{0,63}$")
_ORIGIN_RE = TAB_RE
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")     # 内容寻址：只认小写十六进制 sha256
ALLOW_EXT = {".html", ".htm", ".css", ".js", ".mjs", ".json", ".map", ".png",
             ".jpg", ".jpeg", ".webp", ".svg", ".gif", ".ico", ".csv", ".pdf",
             ".txt", ".md", ".woff", ".woff2", ".ttf", ".otf"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif", ".ico"}
# ``?blob=1``（``web push`` 内联后的自包含页）允许按附件收的网页扩展名：
# 只登记成附件行、不建 image 面板，回读按 ``text/html`` 原样给（issue #34）。
WEB_EXT = {".html", ".htm"}
DEFAULT_IMAGE_RETENTION_DAYS = 28   # 服务端收到别家图片的默认保留期（4 周）
# 上限 28 天（4 周）：图片最多留一个月；默认与上限统一为 4 周。
MAX_IMAGE_RETENTION_DAYS = 28
PURGE_INTERVAL = 3600                # 自动清理扫描间隔（秒）
EXTRACT_META = ".extract-meta.json"  # 解包落盘标记：记 sha，判断磁盘是否还是这一版
BODY_FILE = ".bundle-body"           # store_blob=False 时原始正文的磁盘落点（不入库）
DEFAULT_BLOB_RETENTION_DAYS = 1      # 一次性 Blob（每天重传）建议保留 1 天
MAX_BUNDLE_RETENTION_DAYS = 7        # 网页包保留天数上限：一次性 Blob 最多留一周


class BundleError(ValueError):
    """压缩包不合法（路径穿越、太大、缺入口页……）。"""


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


META_MARK = 'class="ad-data-meta"'


def _esc(text) -> str:
    return (str(text or "").replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;"))


def inject_data_meta(data: bytes, source: str = "", data_date: str = "") -> bytes:
    """在页面顶部写一行「数据源 ｜ 数据日期」。

    为什么在服务端注入而不是要求每个任务自己写：任务产出的报告 HTML 五花八门，
    有的只有图、有的只有表，靠各任务自觉加日期迟早会漏。上传入口统一注入一次，
    页面上就一定有这一行；已经有了（``ad-data-meta``）就不重复写。

    ``source``（数据源）/ ``data_date``（数据日期）都为空时原样返回。
    """
    source, data_date = str(source or "").strip(), str(data_date or "").strip()
    if not source and not data_date:
        return data
    if not data:
        return data
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data
    if META_MARK in text:
        return data
    bar = ('<div %s style="font:13px/1.6 -apple-system,BlinkMacSystemFont,'
           '\'Segoe UI\',sans-serif;color:#555;background:#f5f7fa;border-left:3px '
           'solid #4a7bd0;padding:6px 10px;margin:0 0 8px">%s%s</div>'
           % (META_MARK,
              ("数据源：%s" % _esc(source)) if source else "",
              ("　｜　数据日期：%s" % _esc(data_date)) if data_date else ""))
    lower = text.lower()
    idx = lower.find("<body")
    if idx >= 0:
        end = text.find(">", idx)
        if end >= 0:
            return (text[:end + 1] + bar + text[end + 1:]).encode("utf-8")
    return (bar + text).encode("utf-8")


def _parse_ts(value) -> Optional["datetime"]:
    """把 ``_now()`` 写出的时间戳解析回 datetime；解析不了返回 None。"""
    raw = str(value or "").strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def _find_image(out_dir: str, rel: str) -> str:
    """图片在磁盘上的真实路径：先按月份子目录找（新布局），再退回老平铺。"""
    if not out_dir or not os.path.isdir(out_dir):
        return ""
    for ent in sorted(os.listdir(out_dir), reverse=True):
        if len(ent) == 7 and ent[4] == "-":
            cand = os.path.join(out_dir, ent, rel)
            if os.path.isfile(cand):
                return cand
    flat = os.path.join(out_dir, rel)
    return flat if os.path.isfile(flat) else ""


def _month_bucket(day: str = "", fallback: Optional["datetime"] = None) -> str:
    """图片落盘用的月份目录名（``YYYY-MM``）：优先用数据日期，其次收图时间。"""
    raw = str(day or "").strip()
    m = re.match(r"^(\d{4})[-/]?(\d{2})", raw)
    if m:
        return "%s-%s" % (m.group(1), m.group(2))
    ref = fallback or datetime.now()
    return ref.strftime("%Y-%m")


def normalize_retention_days(value, default: int = DEFAULT_IMAGE_RETENTION_DAYS) -> int:
    """图片保留天数归一：非法值回落默认，负数按默认，**上限 28 天（4 周）**。

    ``0`` 是唯一能关掉自动清理的值（明确要留档时用）。默认 4 周；
    按日回看一个月的主站（如 precious）最多也是 28 天，超过的压到 28。
    """
    if value in (None, ""):
        return default
    try:
        days = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default
    if days < 0:
        return default
    return min(days, MAX_IMAGE_RETENTION_DAYS)


def normalize_bundle_retention(value, default: int = 0) -> int:
    """网页包保留天数：缺省 ``0`` = 不自动删；负数/非法回落默认，**上限一周**。

    一次性 Blob（每天重传）用 ``retention_days=1``，想留久一点最多传 7；
    传 8、30 这类值会压到 7，不会悄悄留更久。普通日报包不传（0 = 永久），
    下次同 key 上传会覆盖。
    """
    if value in (None, ""):
        return default
    try:
        days = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default
    if days < 0:
        return default
    return min(days, MAX_BUNDLE_RETENTION_DAYS)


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


ZIP_MAGICS = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")   # 普通/空/分卷
GZIP_MAGIC = b"\x1f\x8b"
MARKUP_RE = re.compile(r"<\s*/?\s*[a-zA-Z][a-zA-Z0-9:-]*(\s|/?>|$)|<!doctype\s+html",
                       re.IGNORECASE)


def html_entry_has_content(path: str, limit: int = 262144) -> Tuple[bool, str]:
    """入口页有没有能看的正文：返回 ``(ok, 原因)``。

    空壳 HTML、纯 JSON 错误文档、只有注释的页面在浏览器里就是白页/乱码。
    这类包收进来只会让看板上多一个打不开的窗口，所以：
    - 上传时直接拒掉（``BundleError``，推送端能看到失败）；
    - 渲染时再查一遍（老数据 / 文件被清理后残留的窗口不再显示）。
    """
    try:
        with open(path, "rb") as f:
            raw = f.read(limit)
    except OSError as e:
        return False, "读不到文件：%s" % e
    if not raw:
        return False, "文件是空的"
    text = raw.decode("utf-8", "replace")
    stripped = text.strip()
    # 纯 JSON：多半是把接口报错当页面推上来了（iframe 打开就是乱码）
    if stripped.startswith(("{", "[")):
        try:
            json.loads(stripped)
            return False, "内容是 JSON 而不是 HTML"
        except ValueError:
            pass
    # <head> 里的 <title>/<meta> 不算正文：只有标题的页面打开也是白页
    body = re.sub(r"(?is)<head\b.*?</head>", " ", text)
    body = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", body)
    body = re.sub(r"(?is)<!--.*?-->", " ", body)
    # 图表/图片页可能一个字没有，但有 <img>/<canvas>/<svg>/<table> 也能看
    media = re.findall(r"(?i)<(?:img|canvas|svg|video|audio|table|script)\b[^>]*"
                       r"(?:src=|>)", body)
    # 外链脚本可能在 <head> 里（例如图表库自己渲染），用全文判断
    external_script = re.search(r"(?i)<script\b[^>]*\bsrc\s*=", text)
    plain = re.sub(r"(?s)<[^>]+>", " ", body)
    plain = re.sub(r"&[a-zA-Z#0-9]+;", " ", plain)
    plain = " ".join(plain.split())
    # 只是把数据文件/日志转储成页面的「报告」：标题行写着 xxx.json / xxx.log
    # 这类数据文件名，正文只有一张 kv 表或一段 pre，没有标题/段落/图表。
    # 这种页面点开就是把 JSON 摊平给人看，没有可读结论，不该占用版面。
    sub = re.search(r'(?is)<div\s+class=["\']sub["\'][^>]*>(.*?)</div>', body)
    if sub:
        sub_text = " ".join(re.sub(r"(?s)<[^>]+>", " ", sub.group(1)).split())
        is_data_file = re.search(
            r"(?i)\.(json|csv|tsv|log|txt|xlsx?|parquet)\b", sub_text)
        has_report_body = re.search(
            r"(?is)<(h[1-6]|p|blockquote|ul|ol|figure|img|svg|canvas|"
            r"video|audio)\b", body)
        if is_data_file and not has_report_body:
            return False, "只是数据文件转储，不是可读报告"
    if plain or media or external_script:
        return True, ""
    return False, "页面没有可显示的内容"


def _looks_base64(text: str) -> bool:
    t = re.sub(r"\s+", "", str(text or ""))
    return len(t) >= 16 and re.fullmatch(r"[A-Za-z0-9+/=_-]+", t) is not None


def _sniff_head_text(head: bytes) -> str:
    """把 8192 字节嗅探窗口解成文本：只容忍窗口末尾被切开的 1~3 个残缺字节。

    窗口是按字节截断的，末尾可能正好落在多字节 UTF-8 字符中间（例如 8192
    落在汉字三字节的首字节之后）。这种情况把末尾不完整的 1~3 字节去掉再严格
    解码即可——内容本身仍是合法 UTF-8。

    但不能用 ``errors="ignore"``：那会把二进制里的非法字节悄悄丢掉、只留
    ASCII 片段，让字体、打包片段这类文件误命中 HTML 标签规则、被存成页面。
    窗口内部本来就有非法字节（真二进制、非 UTF-8 编码的页面）时这里返回空串，
    交由调用方按「无法识别的 Blob」拒收。
    """
    for cut in range(4):
        chunk = head[: len(head) - cut] if cut else head
        try:
            return chunk.decode("utf-8")
        except UnicodeDecodeError:
            continue
    return ""


def _sniff_kind(raw: bytes) -> str:
    """按内容（不是 Content-Type）判断这个 Blob 是什么：``zip``/``html``/``gzip``/``""``。

    客户端说的 ``Content-Type`` 经常是笼统的 ``application/octet-stream``，
    所以只看字节：zip 魔数、gzip 魔数，或开头能找到 HTML/SVG 标签。
    认不出来就返回空串，交给上层报「无法识别的 Blob」，而不是硬当 zip 报
    「不是合法 zip」那种误导性错误。
    """
    head = raw[:8192]
    if head[:4] in ZIP_MAGICS:
        return "zip"
    if head[:2] == GZIP_MAGIC:
        return "gzip"
    # head 是按字节截断的 8192 字节，边界可能切在多字节 UTF-8 字符中间：
    # 去掉末尾残缺的 1~3 字节再严格解码，既不误判带中文的 HTML，也不把二进制
    # 当成 html（见 _sniff_head_text）。
    text = _sniff_head_text(head)
    return "html" if MARKUP_RE.search(text) else ""


def _gunzip_limited(data: bytes, limit: int) -> bytes:
    """解 gzip 并限制解压后大小，防止压缩炸弹撑爆内存/磁盘。"""
    import zlib
    try:
        dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
        out = dec.decompress(data, limit + 1)
        if len(out) > limit or dec.unconsumed_tail:
            raise BundleError("gzip 解压后太大（>%d 字节）" % limit)
        out += dec.flush()
    except zlib.error as e:
        raise BundleError("不是合法 gzip：%s" % e)
    if len(out) > limit:
        raise BundleError("gzip 解压后太大（>%d 字节）" % limit)
    return out


def _unrecognized() -> BundleError:
    return BundleError("无法识别的 Blob：既不是 zip，也不像 HTML。"
                       "请直接上传 zip 或 HTML，不要依赖 Content-Type")


def _decode_value(value, _depth: int = 0) -> Tuple[bytes, str]:
    """把 value 归一成 ``(字节, "zip" | "html")``。

    value **不必是压缩包**，按内容自动识别：

    1. 真 zip（二进制）或 zip 的 base64（转义成一个字符串传）；
    2. gzip 包着的 zip/HTML（上传端顺手压了一层也能收）；
    3. 单个 HTML 的 base64（转义）；
    4. 单个 HTML 原文，包括被 HTML 转义过的 ``&lt;`` 之类（按原意反转义）。

    裸 HTML 不该直接塞进 JSON，所以转义/压缩两种都能收，由这里解码。
    认不出来的二进制直接抛 :class:`BundleError`，不会落到解包器报假错。
    """
    if _depth > 4:
        raise BundleError("压缩层数太多（>4 层），请直接上传 zip 或 HTML")
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        if not raw:
            return b"", "html"
        kind = _sniff_kind(raw)
        if kind in ("zip", "html"):
            return raw, kind
        if kind == "gzip":
            return _decode_value(_gunzip_limited(raw, MAX_UNZIP), _depth + 1)
        # 有些客户端会把 base64 文本当字节串发过来
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise _unrecognized()
        if _looks_base64(text):
            return _decode_value(text, _depth + 1)
        raise _unrecognized()
    text = str(value or "")
    if not text.strip():
        return b"", "html"
    compact = re.sub(r"[\r\n\t ]+", "", text).replace("-", "+").replace("_", "/")
    if _looks_base64(compact):
        try:
            raw = base64.b64decode(compact + "=" * (-len(compact) % 4))
        except (ValueError, TypeError):
            raw = b""
        kind = _sniff_kind(raw) if raw else ""
        if kind in ("zip", "html"):
            return raw, kind
        if kind == "gzip":
            return _decode_value(_gunzip_limited(raw, MAX_UNZIP), _depth + 1)
    body = text
    if "&lt;" in body or "&amp;" in body or "&#" in body:
        body = _html.unescape(body)
    raw = body.encode("utf-8")
    if _sniff_kind(raw) == "html":
        return raw, "html"
    raise _unrecognized()


def default_root(storage) -> str:
    """bundle 解包目录：优先环境变量，其次跟存储快照放一起，最后落到临时目录。"""
    env = os.environ.get("ASYNC_DASHBOARD_BUNDLES") or ""
    if env:
        return env
    path = getattr(storage, "path", "")
    if path:
        return os.path.join(os.path.dirname(os.path.abspath(path)), "bundles")
    return os.path.join(tempfile.gettempdir(), "async-dashboard-bundles")


class WriteQueue:
    """单写线程的落盘队列：并发收包只排队，不同时打磁盘。

    多个任务同时推送时，每个请求不再各自开线程抢 IO —— 全部排一队，由这一个
    空闲写线程顺序落盘（解包 / 写图片 / 删除）。``submit`` 是同步语义：调用方
    拿结果（或异常），只是写入阶段被串行化了。
    """

    def __init__(self, name: str = "bundle-writer"):
        self._q: "queue.Queue" = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self._guard = threading.Lock()
        self._pending = 0
        self._done = 0
        self._name = name

    def _ensure(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        with self._guard:
            if self._thread is None or not self._thread.is_alive():
                t = threading.Thread(target=self._run, name=self._name,
                                     daemon=True)
                t.start()
                self._thread = t

    def _run(self) -> None:
        while True:
            job = self._q.get()
            if job is None:
                self._q.task_done()
                return
            fn, args, kw, box, ev = job
            try:
                box["result"] = fn(*args, **kw)
            except BaseException as e:                          # noqa: BLE001
                box["error"] = e
            finally:
                with self._guard:
                    self._pending -= 1
                    self._done += 1
                ev.set()
                self._q.task_done()

    def submit(self, fn, *args, **kwargs):
        """排进写队列并等结果；异常原样抛给调用方。"""
        self._ensure()
        ev = threading.Event()
        box: Dict[str, Any] = {}
        with self._guard:
            self._pending += 1
        self._q.put((fn, args, kwargs, box, ev))
        ev.wait()
        if "error" in box:
            raise box["error"]
        return box.get("result")

    def status(self) -> Dict[str, Any]:
        with self._guard:
            alive = bool(self._thread and self._thread.is_alive())
            return {"pending": self._pending, "done": self._done,
                    "writer_alive": alive}


class BundleStore:
    def __init__(self, storage, root: str = "", *, max_zip: int = MAX_ZIP,
                 max_unzip: int = MAX_UNZIP, max_files: int = MAX_FILES,
                 max_image: int = MAX_IMAGE,
                 image_retention_days: int = DEFAULT_IMAGE_RETENTION_DAYS,
                 local_machine: str = ""):
        self.storage = storage
        self.local_machine = str(local_machine or "")
        self.image_retention_days = normalize_retention_days(image_retention_days)
        self.root = os.path.abspath(root or default_root(storage))
        self.max_zip = int(max_zip)
        self.max_unzip = int(max_unzip)
        self.max_files = int(max_files)
        self.max_image = int(max_image)
        self._locks: Dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        # 落盘写统一排这一个写线程（多个 task 同时推也顺序写，不抢 IO）
        self._writer = WriteQueue("bundle-writer")
        try:
            os.makedirs(self.root, exist_ok=True)
        except OSError:
            pass

    def _origin(self, origin: str = "") -> str:
        origin = str(origin or "").strip()
        if not origin or origin == self.local_machine:
            return ""
        # origin 会拼进磁盘路径；非法名一律当本机，避免 ../ 穿越
        return origin if _ORIGIN_RE.match(origin) else ""

    def _lock_for(self, tab: str, key2: str = "", origin: str = "") -> threading.Lock:
        """同一个 (origin, K1, K2) 的解包/恢复串行化，避免两个请求同时写同一个目录。"""
        key = self._doc_key(tab, key2, origin)
        with self._locks_guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = self._locks[key] = threading.Lock()
            return lock

    def _meta_path(self, out: str) -> str:
        return os.path.join(out, EXTRACT_META)

    def _read_meta(self, out: str) -> Dict[str, Any]:
        try:
            with open(self._meta_path(out), encoding="utf-8") as f:
                got = json.load(f)
            return got if isinstance(got, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write_meta(self, out: str, sha: str, entry: str, files: int) -> None:
        """落一个标记：磁盘上这一版对应哪个 sha；重启后据此判断要不要从库里恢复。"""
        try:
            os.makedirs(out, exist_ok=True)
            with open(self._meta_path(out), "w", encoding="utf-8") as f:
                json.dump({"sha256": sha, "entry": entry, "files": files,
                           "extracted_at": _now()},
                          f, ensure_ascii=False)
        except OSError:
            pass

    # ── 目录：K1=tab，K2=页面里的嵌入窗口 ──
    def _dir(self, tab: str, key2: str = "", origin: str = "") -> str:
        """解包目录：K2 为空时仍是 ``<root>/<tab>``（老数据不动）；有 K2 就再下一层。

        两级 key 必须落到磁盘上：同一个 tab 下「沪深300 波动率曲面」和
        「沪深300 持仓分布」是两个网页包，只按 tab 建目录会互相删掉对方的文件。
        """
        tab = str(tab or "").strip()
        if not TAB_RE.match(tab):
            raise BundleError("tab 名不合法（字母数字开头，≤64，允许 ._-）")
        origin = self._origin(origin)
        key2 = str(key2 or "").strip()
        if not key2:
            return os.path.join(self.root, origin, tab) if origin \
                else os.path.join(self.root, tab)
        if not TAB_RE.match(key2):
            raise BundleError("窗口 key 不合法（字母数字开头，≤64，允许 ._-）：%s" % key2)
        base = os.path.join(self.root, origin) if origin else self.root
        return os.path.join(base, tab, key2)

    def _doc_key(self, tab: str, key2: str = "", origin: str = "") -> str:
        """存储主键：本机沿用 ``tab[/key2]`` 老格式；外机加 ``<origin>/`` 前缀。"""
        tab = str(tab or "").strip()
        key2 = str(key2 or "").strip()
        base = "%s/%s" % (tab, key2) if key2 else tab
        origin = self._origin(origin)
        return "%s/%s" % (origin, base) if origin else base

    def _find_bundle(self, tab: str, key2: str = "", origin: str = ""):
        """按逻辑 key 找 bundle 文档：先本机，再任意 origin（老调用不带 origin）。"""
        key2 = str(key2 or "").strip()
        if origin:
            doc = self.storage.get(NS_BUNDLE, self._doc_key(tab, key2, origin))
            if doc:
                return doc, self._origin(origin)
        doc = self.storage.get(NS_BUNDLE, self._doc_key(tab, key2))
        if doc:
            return doc, ""
        for row in self.storage.list(NS_BUNDLE):
            if (str(row.get("tab") or "") == str(tab)
                    and str(row.get("key2") or "") == key2):
                return row, self._origin(str(row.get("origin") or ""))
        return None, ""

    # ── 写 ──
    def put(self, tab: str, value, entry: str = ENTRY_DEFAULT,
            machine: str = "", key2: str = "", server_id: str = "",
            retention_days: int = 0, source: str = "",
            data_date: str = "", origin: str = "",
            store_blob: bool = True) -> Dict[str, Any]:
        """收 HTML 内容：**zip 字节 / gzip / base64（转义）/ 单个 HTML** 自动识别。

        value 不该把裸 HTML 直接塞进 JSON，所以这里几种形态都收：
        真 zip 最省事；gzip 包一层也行；base64 适合走 JSON；单个 HTML 原文
        （含被转义过的）也行。认不出来的二进制会直接报错，不会误当 zip 解。

        ``source`` / ``data_date``：**数据源**与**数据日期**。给了就在页面顶部
        注入一行「数据源：… ｜ 数据日期：…」（``inject_data_meta``），并记进
        面板 meta，页面上因此一定看得到这期数据是哪天、从哪来。zip 包只在
        meta 里记账，不动包里的页面。

        ``key2`` 是嵌在 tab 页里的那个窗口（K2），分目录存，互不覆盖。
        内容本体（zip_b64）也写进存储（SQLite/文件快照）：容器重启、临时目录
        被清掉之后，仍能按 DB 里的这一份重新解包出来。

        ``store_blob=False`` 时不把正文（zip_b64）写进库，只在解包目录里留一份
        原始字节副本 ``.bundle-body``：库里只有元数据，磁盘仍是权威正文，pull
        端按 sha 取本体时拿到的仍是**上传时的原始字节**（内容寻址不变）。

        ``retention_days`` > 0 时记 ``expires_at``，到期由清理任务撤掉窗口；
        一次性 Blob（每天重传）传 1 即可；日报类不传（0 = 永久）。
        """
        tab = str(tab or "").strip()
        if not TAB_RE.match(tab):
            raise BundleError("tab 名不合法（字母数字开头，≤64，允许 ._-）")
        key2 = str(key2 or "").strip()
        if key2 and not TAB_RE.match(key2):
            raise BundleError("窗口 key 不合法（字母数字开头，≤64，允许 ._-）：%s" % key2)
        data, kind = _decode_value(value)
        if not data:
            raise BundleError("空内容")
        if len(data) > self.max_zip:
            raise BundleError("内容太大：%d > %d 字节" % (len(data), self.max_zip))
        if kind != "zip":
            # 单 HTML：注入「数据源 ｜ 数据日期」，inject 后的字节才是落盘/入库的那份
            data = inject_data_meta(data, source, data_date)
        owner = self._origin(origin or machine or "")

        def _write():
            with self._lock_for(tab, key2, owner):
                if kind != "zip":
                    ent, fls = self._write_html_entry(tab, key2, data, entry,
                                                      replace=True, origin=owner)
                else:
                    ent, fls = self._extract_zip(tab, key2, data, entry,
                                                 replace=True, origin=owner)
                return self._save(
                    tab, data, ent, fls, machine, kind, key2=key2,
                    server_id=server_id,
                    retention_days=normalize_bundle_retention(retention_days),
                    source=source, data_date=data_date, origin=owner,
                    store_blob=store_blob)

        return self._writer.submit(_write)

    def _extract_zip(self, tab: str, key2: str, data: bytes, entry: str,
                     *, replace: bool = True, origin: str = "") -> Tuple[str, int]:
        """解包到 ``<root>/<tab>[/<key2>]``；返回 (入口, 文件数)。

        ``replace=True`` 是上传语义：整目录替换。``False`` 是恢复语义：
        只把文件补回磁盘（不删同 tab 下的图片等其它文件）。
        """
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
        except (zipfile.BadZipFile, OSError) as e:
            raise BundleError("不是合法 zip：%s" % e)

        out = self._dir(tab, key2, origin)
        os.makedirs(os.path.dirname(out), exist_ok=True)
        tmp = tempfile.mkdtemp(prefix=".tmp-", dir=os.path.dirname(out))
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
            ok, why = html_entry_has_content(os.path.join(tmp, entry))
            if not ok:
                raise BundleError("入口页没有可显示内容（%s）" % why)
            if replace:
                shutil.rmtree(out, ignore_errors=True)
                os.replace(tmp, out)
            else:
                self._merge_tree(tmp, out)
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        finally:
            try:
                zf.close()
            except Exception:                                     # noqa: BLE001
                pass
        self._write_meta(out, hashlib.sha256(data).hexdigest(), entry, files)
        return entry, files

    def _write_html_entry(self, tab: str, key2: str, data: bytes, entry: str,
                          *, replace: bool = True, origin: str = "") -> Tuple[str, int]:
        """单个 HTML（可能已转义）：直接写成 ``<tab>[/<key2>]/<entry>``，不打包。"""
        entry = _safe_rel(entry or ENTRY_DEFAULT)
        if os.path.splitext(entry)[1].lower() not in (".html", ".htm"):
            raise BundleError("单文件内容必须是 HTML（entry=%s）" % entry)
        head = data[:8192]
        if b"<" not in head or b">" not in head:
            raise BundleError("内容既不是 zip，也不像 HTML")
        out = self._dir(tab, key2, origin)
        os.makedirs(os.path.dirname(out), exist_ok=True)
        tmp = tempfile.mkdtemp(prefix=".tmp-", dir=os.path.dirname(out))
        try:
            dest = os.path.join(tmp, entry)
            os.makedirs(os.path.dirname(dest) or tmp, exist_ok=True)
            with open(dest, "wb") as f:
                f.write(data)
            ok, why = html_entry_has_content(dest)
            if not ok:
                raise BundleError("入口页没有可显示内容（%s）" % why)
            if replace:
                shutil.rmtree(out, ignore_errors=True)
                os.replace(tmp, out)
            else:
                self._merge_tree(tmp, out)
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        self._write_meta(out, hashlib.sha256(data).hexdigest(), entry, 1)
        return entry, 1

    @staticmethod
    def _merge_tree(src: str, dst: str) -> None:
        """把 ``src`` 里的文件逐个补到 ``dst``（不删 dst 里已有的文件）。"""
        for dirpath, _dirnames, filenames in os.walk(src):
            rel_dir = os.path.relpath(dirpath, src)
            target_dir = dst if rel_dir == "." else os.path.join(dst, rel_dir)
            os.makedirs(target_dir, exist_ok=True)
            for fn in filenames:
                tmp = os.path.join(target_dir, fn + ".tmp.%d" % os.getpid())
                with open(os.path.join(dirpath, fn), "rb") as fsrc:
                    with open(tmp, "wb") as fdst:
                        shutil.copyfileobj(fsrc, fdst)
                os.replace(tmp, os.path.join(target_dir, fn))
        shutil.rmtree(src, ignore_errors=True)

    def _save(self, tab: str, data: bytes, entry: str, files: int,
              machine: str, kind: str, key2: str = "",
              server_id: str = "", retention_days: int = 0,
              source: str = "", data_date: str = "", origin: str = "",
              store_blob: bool = True) -> Dict[str, Any]:
        key2 = str(key2 or "").strip()
        owner = self._origin(origin or machine or "")
        uploaded_at = _now()
        doc = {"tab": tab, "key2": key2, "entry": entry, "size": len(data),
               "files": files,
               "kind": kind, "sha256": hashlib.sha256(data).hexdigest(),
               "machine": str(machine or ""),
               "origin": owner or self.local_machine,
               "key": "%s/%s" % (tab, key2) if key2 else tab,
               "server_id": str(server_id or ""),
               "synced_sha": "", "uploaded_at": uploaded_at,
               "source": str(source or "").strip(),
               "data_date": str(data_date or "").strip(),
               "store_blob": bool(store_blob)}
        out = self._dir(tab, key2, owner)
        body_path = os.path.join(out, BODY_FILE)
        if store_blob:
            # 默认：本体也写库（容器重启后能按库恢复）。
            doc["zip_b64"] = base64.b64encode(data).decode("ascii")
            try:
                if os.path.isfile(body_path):
                    os.remove(body_path)
            except OSError:
                pass
        else:
            # 正文只在磁盘：留一份原始字节，pull 端按 sha 取本体时与原上传字节
            # 一致（不能靠解包目录现打 zip，压缩参数/时间戳会改动 sha）。
            try:
                tmp = body_path + ".tmp.%d" % os.getpid()
                with open(tmp, "wb") as f:
                    f.write(data)
                os.replace(tmp, body_path)
            except OSError:
                # 正文落盘失败就不能声称收下了：宁可报错，也不留无正文的库行。
                raise BundleError("网页包正文落盘失败")
        if retention_days > 0:
            doc["retention_days"] = int(retention_days)
            doc["expires_at"] = (datetime.now().astimezone()
                                 + timedelta(days=int(retention_days))
                                 ).strftime("%Y-%m-%dT%H:%M:%S%z")
        self.storage.put(NS_BUNDLE, self._doc_key(tab, key2, owner), doc)
        return self.info(tab, key2, origin=owner) or {}

    # ── 从库恢复解包目录（容器重启/临时盘被清后仍能打开网页） ──
    def extracted_sha(self, tab: str, key2: str = "", origin: str = "") -> str:
        """磁盘上解包目录当前是哪一版（``.extract-meta.json`` 里的 sha）。

        没解过或目录不在返回 ``""``。pull 端判断「本体到了没有」要按这个比，
        不能只看入口文件在不在：新版本换了内容、旧目录还在，只看文件存在会把
        新版本当成已同步（issue #55）。
        """
        try:
            out = self._dir(tab, key2, origin)
        except BundleError:
            return ""
        return str(self._read_meta(out).get("sha256") or "")

    def restore(self, tab: str, key2: str = "", *, force: bool = False,
                origin: str = "", replace: bool = False) -> bool:
        """按存储里的 zip_b64 把解包目录补回来；返回是否真的重建过。

        磁盘上 ``.extract-meta.json`` 的 sha 与库里一致时直接跳过，所以正常请求
        不会反复解包；只有目录丢了（重启/换容器）才恢复一次。

        ``replace`` 默认 False 是恢复语义（只补文件，不动同目录其它产出）；
        pull 更新同 ``tab/key2`` 的新版本时要传 True：整目录替换，否则旧版本
        独有的资源文件会留在磁盘上继续可访问（issue #55）。
        """
        key2 = str(key2 or "").strip()
        owner = self._origin(origin)
        doc = self.storage.get(NS_BUNDLE, self._doc_key(tab, key2, owner))
        if not doc or not doc.get("zip_b64"):
            return False
        try:
            out = self._dir(tab, key2, owner)
        except BundleError:
            return False
        sha = str(doc.get("sha256") or "")

        def current() -> bool:
            meta = self._read_meta(out)
            return bool(sha) and str(meta.get("sha256") or "") == sha

        if not force and current():
            return False
        try:
            data = base64.b64decode(doc["zip_b64"])
        except (ValueError, TypeError):
            return False
        entry = str(doc.get("entry") or ENTRY_DEFAULT)
        with self._lock_for(tab, key2, owner):
            if not force and current():
                return False
            if str(doc.get("kind") or "") == "html":
                self._write_html_entry(tab, key2, data, entry, replace=replace,
                                       origin=owner)
            else:
                self._extract_zip(tab, key2, data, entry, replace=replace,
                                  origin=owner)
        return True

    def keys_of(self, tab: str) -> List[str]:
        """某 K1 下已登记的窗口 key（含 K2；``""`` 表示 tab 根目录那一版）。"""
        tab = str(tab or "")
        if not TAB_RE.match(tab):
            return []
        out: List[str] = []
        if self.storage.get(NS_BUNDLE, tab):
            out.append("")
        for doc in self.storage.list(NS_BUNDLE, "%s/" % tab):
            k2 = str(doc.get("key2") or "")
            if k2:
                out.append(k2)
        return out

    def mark_bundle_synced(self, tab: str, key2: str, sha: str,
                           origin: str = "") -> None:
        """记下推给主站的 sha：内容没变就不重复推。"""
        key = self._doc_key(tab, key2, origin)
        doc = self.storage.get(NS_BUNDLE, key)
        if doc and str(doc.get("sha256") or "") == str(sha or ""):
            doc["synced_sha"] = str(sha or "")
            doc["synced_at"] = _now()
            self.storage.put(NS_BUNDLE, key, doc)

    # ── 图片：不要求 HTML 入口，直接落盘、登记 ──
    def put_images(self, tab: str, items, *, title: str = "",
                   machine: str = "", server_id: str = "",
                   origin: str = "", watermark: bool = False,
                   data_date: str = "", blob: bool = False,
                   raw: bool = False) -> Dict[str, Any]:
        """收一组图片，写到 ``<root>/<tab>/<YYYY-MM>/<name>``（新图）或老平铺路径。

        与 :meth:`put` 的区别：**不要求入口页**，专门给「任务只产图」的客户端。
        同一个 tab 下按文件名覆盖、**不清空**已有 HTML/其它图片，所以图片和
        ``put`` 上传的报告包可以共用一个 tab。每张图在 ``images`` 命名空间登记
        一行，供 ``/api/v1/images`` 列表与 ``sync`` 补推使用。

        图片按月分桶（``data_date`` 优先，其次收图时间）；同一 ``tab/name`` 的
        文件 URL 仍然是 ``/files/bundles/<tab>/<name>``，读时自动找月份目录。
        ``blob=True`` 时 ``.html/.htm`` 按网页附件原样收（平铺、不加水印）。
        ``raw=True`` 时任意扩展名都按原始附件收（平铺、不加水印、不建窗口）：
        给归档分片/清单这类二进制大文件用。

        ``watermark=True``（看板收图入口默认开）时，落盘前给 PNG/JPEG 右上角
        打红色收图时间；注释里带标记，已打过的不重复打。同一 ``tab/name`` 的
        源字节 sha 没变就直接沿用上一次的结果（不重写文件、不刷新水印时间），
        这样每分钟重复收集不会产生新字节、也不会触发反复同步。

        ``data_date``（``YYYY-MM-DD``）是这张图**数据/产生日期**，与
        ``uploaded_at``（收图时间）分开记：历史补推时收图是今天、数据可能是
        一个月前，查看页按它显示「这张图是哪天的」。
        """
        tab = str(tab or "").strip()
        if not TAB_RE.match(tab):
            raise BundleError("tab 名不合法（字母数字开头，≤64，允许 ._-）")
        if isinstance(items, dict):
            items = list(items.items())
        if not items:
            raise BundleError("没有图片")
        owner = self._origin(origin or machine)
        out = os.path.join(self.root, owner, tab) if owner else os.path.join(self.root, tab)
        os.makedirs(out, exist_ok=True)
        return self._writer.submit(
            self._put_images_write, tab, items, out, owner,
            watermark=bool(watermark), data_date=str(data_date or ""),
            title=str(title or ""), machine=str(machine or ""),
            server_id=str(server_id or ""), blob=bool(blob), raw=bool(raw))

    def _put_images_write(self, tab: str, items, out: str, owner: str,
                          *, watermark: bool, data_date: str,
                          title: str, machine: str, server_id: str,
                          blob: bool = False, raw: bool = False) -> Dict[str, Any]:
        """put_images 的落盘部分：统一由写队列（单线程）顺序执行。"""
        saved: List[Dict[str, Any]] = []
        is_raw = bool(raw)
        for raw_name, data in items:
            rel = _safe_rel(raw_name)
            ext = os.path.splitext(rel)[1].lower()
            is_web = bool(blob) and ext in WEB_EXT
            if ext not in IMAGE_EXT and not is_web and not is_raw:
                raise BundleError("不支持的图片类型：%s" % rel)
            body_raw = bytes(data or b"")
            if not body_raw:
                raise BundleError("图片为空：%s" % rel)
            if len(body_raw) > self.max_image:
                raise BundleError("图片太大：%s（%d > %d 字节）"
                                  % (rel, len(body_raw), self.max_image))
            key = self._doc_key(tab, rel, owner)
            prev = self.storage.get(NS_IMAGE, key) or {}
            if is_web or is_raw:
                bucket = ""
            else:
                bucket = str(prev.get("bucket") or "") or _month_bucket(
                    data_date or prev.get("data_date") or "",
                    _parse_ts(prev.get("uploaded_at")))
            dest = os.path.join(out, bucket, rel) if bucket else os.path.join(out, rel)
            source_sha = hashlib.sha256(body_raw).hexdigest()
            # 同一张源图重复收集 / 重复转发：沿用上次结果，不重写文件，也不
            # 重新计时——否则每分钟一次收集会让水印时间和文件 sha 一直变。
            old_path = _find_image(out, rel) if not (is_web or is_raw) else (
                dest if os.path.isfile(dest) else "")
            if prev.get("source_sha256") == source_sha and old_path:
                # 内容没变，但这次带了数据日期而旧行没有：补上，别让历史图
                # 一直显示成“不知道哪天的”。
                if data_date and str(prev.get("data_date") or "") != data_date:
                    prev["data_date"] = data_date
                    self.storage.put(NS_IMAGE, key, prev)
                saved.append(prev)
                continue
            body = (watermark_bytes(body_raw)
                    if (watermark and not is_web and not is_raw) else body_raw)
            os.makedirs(os.path.dirname(dest) or out, exist_ok=True)
            tmp = dest + ".tmp.%d" % os.getpid()
            with open(tmp, "wb") as f:
                f.write(body)
            os.replace(tmp, dest)
            if old_path and os.path.realpath(old_path) != os.path.realpath(dest):
                try:
                    os.remove(old_path)
                except OSError:
                    pass
            base = "%s/%s" % (tab, rel)
            doc = {"tab": tab, "name": rel, "size": len(body),
                   "key": base, "origin": owner or self.local_machine,
                   "sha256": hashlib.sha256(body).hexdigest(),
                   "source_sha256": source_sha,
                   "title": (title or os.path.basename(rel))[:160],
                   "machine": str(machine or ""),
                   "server_id": str(server_id or ""),
                   "uploaded_at": str(prev.get("uploaded_at") or _now()),
                   "updated_at": _now(), "synced_sha": ""}
            if bucket:
                doc["bucket"] = bucket
            if is_web:
                # 网页附件：回读按 text/html 原样给，不按图片渲染、不建 image 面板。
                # ``web`` 供同步/窗口注册逐文件判断，不靠请求级 blob 一刀切（#87）。
                doc["mime"] = "text/html; charset=utf-8"
                doc["web"] = True
            if is_raw:
                # 原始附件（归档分片/清单）：任意扩展名，平铺存、不加水印、
                # 不建 image 面板；同步到主站时继续带 raw 标记。
                doc["mime"] = "application/octet-stream"
                doc["raw"] = True
            if data_date:
                doc["data_date"] = str(data_date).strip()
            self.storage.put(NS_IMAGE, key, doc)
            saved.append(doc)
        return {"tab": tab, "images": saved, "count": len(saved)}

    def images(self, tab: str = "", *, server_id: str = "",
               origin: str = "") -> List[Dict[str, Any]]:
        """登记的图片行；``tab`` 为空就是全部，``origin`` 用于只挑某台机器。"""
        out = []
        for doc in self.storage.list(NS_IMAGE):
            if tab and str(doc.get("tab") or "") != str(tab):
                continue
            if server_id and str(doc.get("server_id") or "") != server_id:
                continue
            if origin and self._origin(str(doc.get("origin") or "")) != self._origin(origin):
                continue
            out.append(doc)
        out.sort(key=lambda d: (str(d.get("tab") or ""), str(d.get("name") or "")))
        return out

    def image_data(self, tab: str, name: str, origin: str = "") -> Optional[bytes]:
        """读回图片原始字节；路径校验复用 :meth:`file`。"""
        full, err = self.file(tab, name, origin=origin)
        if err or not full:
            return None
        try:
            with open(full, "rb") as f:
                return f.read()
        except OSError:
            return None

    def mark_image_synced(self, tab: str, name: str, sha: str,
                          origin: str = "") -> None:
        """记下已同步的 sha：同一内容不重复推。"""
        key = self._doc_key(tab, name, origin)
        doc = self.storage.get(NS_IMAGE, key)
        if doc and str(doc.get("sha256") or "") == str(sha or ""):
            doc["synced_sha"] = str(sha or "")
            doc["synced_at"] = _now()
            self.storage.put(NS_IMAGE, key, doc)

    def delete_image(self, tab: str, name: str, origin: str = "") -> bool:
        """删一张图（排进写队列）；文件在月份桶或老平铺路径都清掉。"""
        return self._writer.submit(self._delete_image_do, tab, name, origin)

    def _delete_image_do(self, tab: str, name: str, origin: str = "") -> bool:
        """删一张图；``tab`` 与 ``name`` 都来自 URL，两个都要校验。

        只校验文件名不校验 tab 的话，``DELETE /api/v1/images/..`` 会去删 root
        上一级的同名文件（issue #41 / #23）。
        """
        tab = str(tab or "")
        try:
            rel = _safe_rel(name)
            base = self._dir(tab, origin=origin)   # tab 也过 TAB_RE，越界抛 BundleError
        except BundleError:
            return False
        cands = [os.path.join(base, rel)]
        try:
            for ent in os.listdir(base):
                if len(ent) == 7 and ent[4] == "-":
                    cands.append(os.path.join(base, ent, rel))
        except OSError:
            pass
        for fp in cands:
            try:
                if os.path.isfile(fp):
                    os.remove(fp)
            except OSError:
                pass
        return self.storage.delete(NS_IMAGE, self._doc_key(tab, rel, origin))

    def purge_images(self, days: Optional[int] = None,
                     now: Optional["datetime"] = None) -> Dict[str, Any]:
        """删图：排进写队列（跟写文件同一条单线程，删/写不撞车）。"""
        return self._writer.submit(self._purge_images_do, days, now)

    def _purge_images_do(self, days: Optional[int] = None,
                         now: Optional["datetime"] = None) -> Dict[str, Any]:
        """删掉超过保留期的图片（文件 + 登记行）。

        保留期默认取 ``self.image_retention_days``，可通过 ``days`` 临时覆盖；
        ``0`` 表示这次不删（自动清理被关掉）。``now`` 只给测试注入时钟用。

        返回 ``{"days", "cutoff", "scanned", "removed", "kept", "failed"}``。
        删不掉的（文件被占用等）计入 ``failed``，不抛异常——清理是后台任务，
        不能因为一张图把服务搞崩。
        """
        keep_days = normalize_retention_days(
            self.image_retention_days if days is None else days)
        if keep_days <= 0:
            return {"days": 0, "cutoff": "", "scanned": 0, "removed": 0,
                    "kept": 0, "failed": 0, "skipped": "disabled"}
        ref = now or datetime.now()
        if ref.tzinfo is None:
            ref = ref.astimezone()
        cutoff = ref - timedelta(days=keep_days)
        scanned = removed = kept = failed = 0
        items: List[Dict[str, Any]] = []
        for doc in self.storage.list(NS_IMAGE):
            scanned += 1
            ts = _parse_ts(doc.get("uploaded_at") or doc.get("updated_at"))
            if ts is None:
                kept += 1                      # 没有时间戳的旧数据不敢删
                continue
            if ts.tzinfo is None:
                ts = ts.astimezone()
            if ts >= cutoff:
                kept += 1
                continue
            try:
                ok = self._delete_image_do(
                    str(doc.get("tab") or ""),
                    str(doc.get("name") or ""),
                    str(doc.get("origin") or ""))
            except OSError:
                ok = False
            if ok:
                removed += 1
                items.append({"tab": str(doc.get("tab") or ""),
                              "name": str(doc.get("name") or ""),
                              "origin": str(doc.get("origin") or "")})
            else:
                failed += 1
        return {"days": keep_days, "removed_items": items,
                "cutoff": cutoff.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "scanned": scanned, "removed": removed, "kept": kept,
                "failed": failed}

    def purge_bundle_dirs(self, days: int = 28,
                          now: Optional["datetime"] = None) -> Dict[str, Any]:
        """按文件时间扫超期解包目录：同样排进写队列。"""
        return self._writer.submit(self._purge_bundle_dirs_do, days, now)

    def _purge_bundle_dirs_do(self, days: int = 28,
                              now: Optional["datetime"] = None) -> Dict[str, Any]:
        """按**文件时间**扫掉超期的孤儿解包目录（不依赖库里的行）。

        只删磁盘上还带 ``EXTRACT_META``、超过 ``days`` 天没动过、且**当前库
        里没有任何 bundle 行指向它**的目录——库里有行说明它仍是活窗口，不能
        因为目录时间旧就删掉。库行丢了/没写上的孤儿目录仍会被回收，磁盘不会
        一直涨。
        """
        if days <= 0:
            return {"days": 0, "removed": 0, "failed": 0}
        ref = now or datetime.now()
        cutoff = ref.timestamp() - days * 86400
        live = set()
        try:
            for doc in self.storage.list(NS_BUNDLE):
                try:
                    live.add(os.path.realpath(self._dir(
                        str(doc.get("tab") or ""),
                        str(doc.get("key2") or ""),
                        str(doc.get("origin") or ""))))
                except BundleError:
                    continue
        except Exception:                                         # noqa: BLE001
            live = set()
        removed = failed = skipped_live = 0
        for dirpath, dirnames, files in os.walk(self.root, topdown=True):
            if EXTRACT_META not in files:
                continue
            try:
                mtime = os.path.getmtime(os.path.join(dirpath, EXTRACT_META))
            except OSError:
                continue
            if mtime >= cutoff:
                dirnames[:] = []
                continue
            if os.path.realpath(dirpath) in live:
                skipped_live += 1
                dirnames[:] = []
                continue
            try:
                shutil.rmtree(dirpath)
                removed += 1
            except OSError:
                failed += 1
            dirnames[:] = []
        return {"days": int(days), "removed": removed, "failed": failed,
                "skipped_live": skipped_live}

    def purge_bundles(self, now: Optional["datetime"] = None) -> Dict[str, Any]:
        """删过期网页包：排进写队列（单线程，删/写串行）。"""
        return self._writer.submit(self._purge_bundles_do, now)

    def _purge_bundles_do(self, now: Optional["datetime"] = None) -> Dict[str, Any]:
        """删掉已过期的网页包（只有上传时声明了 ``retention_days`` 的才会过期）。

        一次性 Blob 传 ``retention_days=1``，第二天新包来之前旧包自动清掉；
        日报类不声明，仍然只按同 key 覆盖、不被这里删。
        ``now`` 只给测试注入时钟用。返回里带 ``removed_items``，供上层撤掉
        对应的 K2 窗口（K1 标签页保留，避免老链接失效）。
        """
        ref = now or datetime.now()
        if ref.tzinfo is None:
            ref = ref.astimezone()
        scanned = removed = kept = failed = 0
        items: List[Tuple[str, str]] = []
        scopes: List[Dict[str, Any]] = []
        for doc in self.storage.list(NS_BUNDLE):
            scanned += 1
            expires = _parse_ts(doc.get("expires_at"))
            if expires is None:
                days = normalize_bundle_retention(doc.get("retention_days"))
                if days <= 0:
                    kept += 1                 # 没声明保留期的包不删
                    continue
                base = _parse_ts(doc.get("uploaded_at") or doc.get("updated_at"))
                if base is None:
                    kept += 1                 # 没时间戳不敢删
                    continue
                expires = base + timedelta(days=days)
            if expires.tzinfo is None:
                expires = expires.astimezone()
            if expires > ref:
                kept += 1
                continue
            tab = str(doc.get("tab") or "")
            key2 = str(doc.get("key2") or "")
            origin = str(doc.get("origin") or "")
            try:
                ok = self._delete_do(tab, key2, origin)
            except OSError:
                ok = False
            if ok:
                removed += 1
                items.append((tab, key2))
                scopes.append({"tab": tab, "key2": key2, "origin": origin})
            else:
                failed += 1
        return {"scanned": scanned, "removed": removed, "kept": kept,
                "failed": failed, "removed_items": items,
                "removed_scopes": scopes}

    # ── 读 ──
    def info(self, tab: str, key2: str = "",
             origin: str = "") -> Optional[Dict[str, Any]]:
        doc, found = self._find_bundle(tab, key2)
        if not doc and origin:
            doc = self.storage.get(NS_BUNDLE, self._doc_key(tab, key2, origin))
        if not doc:
            return None
        return {k: v for k, v in doc.items() if k != "zip_b64"}

    def has(self, tab: str, key2: str = "", origin: str = "") -> bool:
        """这个 K1（或 K1+K2）有没有内容：判重与回告只看 key，不看标题。

        ``key2`` 为空时看的是「这个 tab 下有没有任何窗口」（含各 K2 子项），
        因为一个 tab 可以有多个 K2，判断 K1 是否已有时不能只查 tab 主键。
        """
        if key2:
            doc, _ = self._find_bundle(tab, key2)
            return bool(doc)
        tab = str(tab or "")
        for row in self.storage.list(NS_BUNDLE):
            if str(row.get("tab") or "") == tab:
                return True
        return False

    def _doc_body(self, doc: Dict[str, Any]) -> Optional[bytes]:
        """读 bundle 行的正文：优先库里的 zip_b64，其次磁盘原始字节副本。"""
        raw = doc.get("zip_b64")
        if raw:
            try:
                return base64.b64decode(raw)
            except (ValueError, TypeError):
                return None
        try:
            out = self._dir(str(doc.get("tab") or ""),
                            str(doc.get("key2") or ""),
                            str(doc.get("origin") or ""))
        except BundleError:
            return None
        body_path = os.path.join(out, BODY_FILE)
        try:
            if os.path.isfile(body_path):
                with open(body_path, "rb") as f:
                    return f.read()
        except OSError:
            return None
        return None

    @staticmethod
    def _zip_tree(src_dir: str) -> bytes:
        """把解包目录打回 zip（固定时间戳/顺序，内容不变 sha 就不变）。

        只作老数据缺原始正文时的兜底；新写入的 store_blob=False 直接保留原始
        字节副本，pull 端按 sha 自校验不会因重新压缩而变摘要。
        """
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for dirpath, dirs, files in os.walk(src_dir):
                dirs.sort()
                for fn in sorted(files):
                    if fn in (EXTRACT_META, BODY_FILE):
                        continue
                    full = os.path.join(dirpath, fn)
                    rel = os.path.relpath(full, src_dir).replace(os.sep, "/")
                    info = zipfile.ZipInfo(rel, date_time=(1980, 1, 1, 0, 0, 0))
                    info.compress_type = zipfile.ZIP_DEFLATED
                    with open(full, "rb") as f:
                        zf.writestr(info, f.read())
        return buf.getvalue()

    def data(self, tab: str, key2: str = "",
             origin: str = "") -> Optional[bytes]:
        doc, found = self._find_bundle(tab, key2)
        if not doc and origin:
            doc = self.storage.get(NS_BUNDLE, self._doc_key(tab, key2, origin))
        if not doc:
            return None
        body = self._doc_body(doc)
        if body is not None:
            return body
        # 兼容旧文件型行：磁盘没有原始字节副本时，按解包目录现打 zip 兜底。
        try:
            base = self._dir(tab, key2,
                             origin or str(doc.get("origin") or ""))
        except BundleError:
            return None
        if base and os.path.isdir(base):
            return self._zip_tree(base)
        return None

    # ── 内容寻址：按 sha256 取/收文件本体（pull 方向，issue #53） ──
    def blob(self, sha: str) -> Optional[Dict[str, Any]]:
        """按 sha256 找文件本体：先网页包、后图片，返回 ``None`` 表示没有。

        变更流（``/changes``）只带元数据、不带 ``zip_b64``，pull 端要补文件就
        按内容摘要来要：同一份内容多台机器只传一次，拿回去还能就地自校验。
        网页包优先取库里的 ``zip_b64``，文件型（store_blob=False）取磁盘原始
        字节副本 ``.bundle-body``，老数据缺正文才现场重打包兜底；图片取落盘文件。
        """
        sha = str(sha or "").strip().lower()
        if not _SHA_RE.match(sha):
            return None
        for doc in self.storage.list(NS_BUNDLE):
            if str(doc.get("sha256") or "").lower() != sha:
                continue
            data = self._doc_body(doc)
            if data is None:
                # 兼容旧文件型行：缺原始副本时用解包目录现打 zip；只有内容
                # 摘要仍等于请求的 sha 才算数（不符会被下方校验挡掉）。
                try:
                    base = self._dir(str(doc.get("tab") or ""),
                                     str(doc.get("key2") or ""),
                                     str(doc.get("origin") or ""))
                except BundleError:
                    continue
                if not base or not os.path.isdir(base):
                    continue
                data = self._zip_tree(base)
            if hashlib.sha256(data).hexdigest() != sha:
                continue
            return {"kind": "bundle", "tab": str(doc.get("tab") or ""),
                    "key2": str(doc.get("key2") or ""),
                    "origin": str(doc.get("origin") or ""), "sha256": sha,
                    "entry": str(doc.get("entry") or ENTRY_DEFAULT),
                    "data": data, "content_type": "application/zip"}
        for doc in self.storage.list(NS_IMAGE):
            if str(doc.get("sha256") or "").lower() != sha:
                continue
            tab = str(doc.get("tab") or "")
            name = str(doc.get("name") or "")
            origin = str(doc.get("origin") or "")
            data = self.image_data(tab, name, origin=origin)
            if not data or hashlib.sha256(data).hexdigest() != sha:
                continue
            return {"kind": "image", "tab": tab, "name": name,
                    "origin": origin, "sha256": sha, "data": data,
                    "content_type": (mimetypes.guess_type(name)[0]
                                     or "application/octet-stream")}
        return None

    def adopt_bundle(self, tab: str, key2: str, data: bytes, *,
                     origin: str = "") -> bool:
        """把对端拉来的 zip 收进库并解包（排进写队列，避免与写入并发）。"""
        return self._writer.submit(self._adopt_bundle_do, tab, key2, data,
                                   origin=origin)

    def _adopt_bundle_do(self, tab: str, key2: str, data: bytes, *,
                         origin: str = "") -> bool:
        """``adopt_bundle`` 的写队列实现；只补本体，不动元数据行。

        ``seq`` / ``uploaded_at`` / ``synced_sha`` 一律保持原样：pull 来的东西
        不该被当成「本机产出」再回推给上游，也不该改写对端的变更序号。
        """
        try:
            self._dir(tab, key2, origin)      # tab / K2 / origin 在这里过 TAB_RE
        except BundleError:
            return False
        body = bytes(data or b"")
        if not body or len(body) > self.max_zip:
            return False
        key = self._doc_key(tab, key2, origin)
        doc = self.storage.get(NS_BUNDLE, key)
        if not doc:
            return False
        sha = hashlib.sha256(body).hexdigest()
        if str(doc.get("sha256") or "").lower() not in ("", sha):
            return False
        owner = self._origin(doc.get("origin") or origin)
        store_blob = bool(doc.get("store_blob", True))
        doc = dict(doc, sha256=sha, size=len(body), store_blob=store_blob)
        if store_blob:
            doc["zip_b64"] = base64.b64encode(body).decode("ascii")
            self.storage.put(NS_BUNDLE, key, doc)
            # pull 是「整版替换」语义：旧版本独有、新版本没有的文件必须清掉，
            # 否则更新后旧资源仍可访问（issue #55）。push 的恢复语义不动。
            self.restore(tab, key2, force=True, origin=owner, replace=True)
            return True
        # 文件型网页包：正文只落磁盘原始字节，库里保持无 zip_b64（与上传端一致）
        doc.pop("zip_b64", None)
        entry = str(doc.get("entry") or ENTRY_DEFAULT)
        with self._lock_for(tab, key2, owner):
            try:
                if str(doc.get("kind") or "") == "html":
                    self._write_html_entry(tab, key2, body, entry,
                                           replace=True, origin=owner)
                else:
                    self._extract_zip(tab, key2, body, entry,
                                      replace=True, origin=owner)
                out = self._dir(tab, key2, owner)
                body_path = os.path.join(out, BODY_FILE)
                tmp = body_path + ".tmp.%d" % os.getpid()
                with open(tmp, "wb") as f:
                    f.write(body)
                os.replace(tmp, body_path)
            except (OSError, BundleError):
                return False
        self.storage.put(NS_BUNDLE, key, doc)
        return True

    def adopt_image(self, tab: str, name: str, data: bytes, *,
                    origin: str = "") -> bool:
        """把对端拉来的图片写进本机（pull 方向用，排进写队列）。"""
        return self._writer.submit(self._adopt_image_do, tab, name, data,
                                   origin=origin)

    def _adopt_image_do(self, tab: str, name: str, data: bytes, *,
                        origin: str = "") -> bool:
        """``adopt_image`` 的写队列实现。"""
        try:
            self._dir(tab, "", origin)
            rel = _safe_rel(name)
        except BundleError:
            return False
        key = self._doc_key(tab, rel, origin)
        doc = self.storage.get(NS_IMAGE, key)
        if not doc:
            return False
        ext = os.path.splitext(rel)[1].lower()
        if (ext not in IMAGE_EXT and ext not in WEB_EXT
                and not doc.get("raw")):
            return False
        body = bytes(data or b"")
        if not body or len(body) > self.max_image:
            return False
        sha = hashlib.sha256(body).hexdigest()
        if str(doc.get("sha256") or "").lower() not in ("", sha):
            return False
        owner = self._origin(origin)
        out = (os.path.join(self.root, owner, tab) if owner
               else os.path.join(self.root, tab))
        if doc.get("web") or doc.get("raw"):
            bucket = str(doc.get("bucket") or "")
        else:
            bucket = str(doc.get("bucket") or "") or _month_bucket(
                str(doc.get("data_date") or ""),
                _parse_ts(doc.get("uploaded_at") or doc.get("updated_at")))
        dest = os.path.join(out, bucket, rel) if bucket else os.path.join(out, rel)
        old_path = (_find_image(out, rel)
                    if not (doc.get("web") or doc.get("raw")) else "")
        os.makedirs(os.path.dirname(dest) or out, exist_ok=True)
        tmp = dest + ".tmp.%d" % os.getpid()
        with open(tmp, "wb") as f:
            f.write(body)
        os.replace(tmp, dest)
        if old_path and os.path.realpath(old_path) != os.path.realpath(dest):
            try:
                os.remove(old_path)
            except OSError:
                pass
        new_doc = dict(doc, sha256=sha, size=len(body))
        if bucket:
            new_doc["bucket"] = bucket
        self.storage.put(NS_IMAGE, key, new_doc)
        return True

    def browse(self) -> List[Dict[str, Any]]:
        out = []
        for doc in self.storage.list(NS_BUNDLE):
            out.append({k: v for k, v in doc.items() if k != "zip_b64"})
        out.sort(key=lambda d: str(d.get("uploaded_at") or ""), reverse=True)
        return out

    def file(self, tab: str, rel: str, key2: str = "",
             origin: str = "") -> Tuple[str, str]:
        """解包后的某个文件：返回 (绝对路径, 错误)。路径穿越一律拒绝。

        ``key2`` 为空就是 ``<root>/<tab>/<rel>``（老路径），有 K2 就是
        ``<root>/<tab>/<key2>/<rel>``。

        文件不在磁盘上时，先尝试从存储里的 zip_b64 恢复一次再找：网页包本体
        已经落库，容器重启丢了临时盘也能把 tab 页打开。
        """
        full, err = self._file_existing(tab, rel, key2, origin)
        if not err:
            return full, err
        if err == "文件不存在":
            try:
                restored = self.restore(tab, key2, origin=origin)
            except BundleError as e:
                # 旧包本身不合法（比如入口页是数据转储）：读文件失败而已，
                # 不能让调用方（渲染/下载）跟着 500。
                return "", str(e)
            if restored:
                return self._file_existing(tab, rel, key2, origin)
        return full, err

    def _file_existing(self, tab: str, rel: str, key2: str = "",
                       origin: str = "") -> Tuple[str, str]:
        try:
            safe = _safe_rel(rel)
        except BundleError as e:
            return "", str(e)
        try:
            base = self._dir(tab, key2, origin)
        except BundleError as e:
            return "", str(e)
        if safe == BODY_FILE:
            return "", "文件不存在"
        full = os.path.realpath(os.path.join(base, safe))
        if not full.startswith(os.path.realpath(base) + os.sep):
            return "", "路径不合法"
        if (not os.path.isfile(full)
                and os.path.splitext(safe)[1].lower() in (IMAGE_EXT | WEB_EXT)):
            # 图片按月份分桶存：``<tab>/<YYYY-MM>/<文件名>``，URL 仍是老样子
            found = _find_image(base, safe)
            if found:
                full = os.path.realpath(found)
                if not full.startswith(os.path.realpath(base) + os.sep):
                    return "", "路径不合法"
        if not os.path.isfile(full):
            return "", "文件不存在"
        return full, ""

    def delete(self, tab: str, key2: str = "", origin: str = "") -> bool:
        """删一个 K2 窗口 / 整个 tab：排进写队列（单线程，删写不撞车）。"""
        return self._writer.submit(self._delete_do, tab, key2, origin)

    def _delete_do(self, tab: str, key2: str = "", origin: str = "") -> bool:
        """删一个 K2 窗口；不给 K2 就是删整个 tab（含它下面的所有窗口目录）。

        **两条分支都必须先过 ``_dir()`` 校验**：``tab`` 是 URL 里来的，不校验
        就能用 ``DELETE /api/v1/bundles/..`` 把 root 的上一级整棵删掉
        （issue #41 / #23 实测）。``_dir()`` 用 ``TAB_RE`` 挡住空名、``..``、
        绝对路径，越界直接抛 BundleError → 这里返回 False，不动磁盘。
        """
        tab = str(tab or "")
        key2 = str(key2 or "").strip()
        owner = self._origin(origin)
        try:
            target = self._dir(tab, key2, owner)
        except BundleError:
            return False
        if key2:
            shutil.rmtree(target, ignore_errors=True)
            return bool(self.storage.delete(NS_BUNDLE,
                                            self._doc_key(tab, key2, owner)))
        shutil.rmtree(target, ignore_errors=True)
        prefix = ("%s/%s/" % (owner, tab)) if owner else ("%s/" % tab)
        for doc in self.storage.list(NS_IMAGE, prefix):
            self.storage.delete(NS_IMAGE, "%s%s" % (prefix, doc.get("name") or ""))
        for doc in self.storage.list(NS_BUNDLE, prefix):
            self.storage.delete(NS_BUNDLE,
                                self._doc_key(tab, doc.get("key2") or "", owner))
        return bool(self.storage.delete(NS_BUNDLE, self._doc_key(tab, "", owner)))

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""压缩包大文件同步：自动切片 / 上传 / 校验 / 拉回重组。

网关单请求体上限约 16MB，整包直接上传会被 413 挡住。这里把压缩包按固定
大小切片，逐片走媒体附件接口
``POST /api/v1/images/<task_key>?name=...&raw=1``：

1. 发送端流式算整包 sha256，再按 ``chunk_size`` 逐片上传；
2. 每片核对服务端返回的 sha256 / 大小，全部成功后才上传
   ``<archive>.manifest.json``（接收端只有看到清单才会开始拉）；
3. 清单上传后回读一次核对字节，确认整条链路已落库；
4. 接收端按清单逐片下载、逐片校验，最后校验总大小与整包 sha256，原子替换
   落盘，可选安全解压 ``.tar/.tar.gz/.tgz``。

分片文件名带一次推送独立的随机版本段（``<archive>.part<token><index>``），
清单记录完整文件名：同名重推失败不会覆盖旧版本的分片，旧清单仍可拉回。
``raw=1`` 是本仓服务端的原始附件模式（任意扩展名、跳过嗅探/JSON 分支）；
``precious-server`` 这类媒体服务忽略该参数，直接按文件名存原始字节。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import secrets
import shutil
import tarfile
import time
from typing import Any, Callable, Dict, List, Optional

from .client import DashboardClient

DEFAULT_TASK = "archives"
DEFAULT_CHUNK_SIZE = 8 * 1024 * 1024
MIN_CHUNK_SIZE = 256 * 1024          # 太小分片会很多
MAX_CHUNK_SIZE = 12 * 1024 * 1024    # 网关单请求约 16MB，留出余量
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,119}$")
TASK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MANIFEST_SUFFIX = ".manifest.json"
PART_SUFFIX = ".part%05d"
PART_PREFIX = ".part"
PART_TOKEN_RE = re.compile(r"^[0-9a-f]{4,8}$")
NAME_MAX = 120
PERMANENT_HTTP = (400, 401, 403, 404)


class ArchiveError(RuntimeError):
    """压缩包同步失败或参数不合法。"""


def _clean_task(task: str) -> str:
    task = str(task or "").strip()
    if not TASK_RE.match(task):
        raise ArchiveError("task_key 不合法（字母数字开头，≤64，允许 ._-）：%s" % task)
    return task


def _clean_name(name: str) -> str:
    name = str(name or "").strip()
    if not NAME_RE.match(name):
        raise ArchiveError("文件名不合法（字母数字开头，≤120，允许 ._-）：%s" % name)
    if len(name) + len(MANIFEST_SUFFIX) > 120:
        raise ArchiveError("文件名太长：需给 %s 留出位置（≤120）" % MANIFEST_SUFFIX)
    return name


def _emit(progress: Optional[Callable[[Dict[str, Any]], None]], event: Dict[str, Any]) -> None:
    if progress:
        progress(event)


def _why(got: Dict[str, Any]) -> str:
    for key in ("message", "detail", "error"):
        val = got.get(key)
        if val:
            return str(val)[:300]
    return "unknown error"


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            data = f.read(1024 * 1024)
            if not data:
                break
            h.update(data)
    return h.hexdigest()


def _with_retry(fn: Callable[[], Dict[str, Any]], *, attempts: int = 4,
                sleep: Optional[Callable[[float], None]] = None) -> Dict[str, Any]:
    """网络/5xx/429 自动重试；4xx 参数/鉴权错误不重试。"""
    wait = sleep or time.sleep
    last: Dict[str, Any] = {}
    for attempt in range(1, attempts + 1):
        got = fn()
        if got.get("ok"):
            return got
        last = got
        code = int(got.get("http_status") or 0)
        if (code in PERMANENT_HTTP or got.get("auth_failed")
                or got.get("bad_filename") or got.get("unsupported")):
            break
        if attempt >= attempts:
            break
        if got.get("busy"):
            delay = min(max(int(got.get("retry_after") or 2), 1), 30)
        else:
            delay = min(2 ** attempt, 10)
        wait(delay)
    return last


def _verify_upload(got: Dict[str, Any], name: str, size: int, sha: str) -> None:
    """核对服务端回执里的 sha256 / 大小（两种服务响应形态都兼容）。"""
    if not got.get("ok"):
        raise ArchiveError("上传 %s 失败：%s" % (name, _why(got)))
    rows = [got]
    images = got.get("images")
    if isinstance(images, list) and images and isinstance(images[0], dict):
        rows.append(images[0])
    for rec in rows:
        got_sha = str(rec.get("sha256") or "").lower()
        if got_sha and got_sha != sha:
            raise ArchiveError("%s 服务端 sha256 不一致：%s != %s" % (name, got_sha, sha))
        got_size = rec.get("size_bytes", rec.get("size"))
        if got_size is not None and str(got_size) != "":
            try:
                if int(got_size) != size:
                    raise ArchiveError("%s 服务端大小不一致：%s != %d"
                                       % (name, got_size, size))
            except (TypeError, ValueError):
                raise ArchiveError("%s 服务端返回大小无法解析：%r" % (name, got_size))


def _validate_manifest(manifest: Any, name: str) -> Dict[str, Any]:
    if not isinstance(manifest, dict):
        raise ArchiveError("清单不是 JSON 对象")
    if manifest.get("archive") != name:
        raise ArchiveError("清单 archive 不匹配：%r != %s"
                           % (manifest.get("archive"), name))
    parts = manifest.get("parts")
    if not isinstance(parts, list):
        raise ArchiveError("清单缺少 parts 列表")
    total_size = manifest.get("total_size")
    if not isinstance(total_size, int) or isinstance(total_size, bool) or total_size < 0:
        raise ArchiveError("清单 total_size 不合法")
    total_sha = str(manifest.get("total_sha256") or "").lower()
    if not SHA256_RE.match(total_sha):
        raise ArchiveError("清单 total_sha256 不合法")
    declared = 0
    for i, part in enumerate(parts):
        if not isinstance(part, dict):
            raise ArchiveError("清单第 %d 个分片不是对象" % i)
        pname = str(part.get("name") or "")
        expected = name + (PART_SUFFIX % i)
        if pname != expected:
            # 新版本分片名：<name>.part<4~8位hex token><5位序号>，兼容旧的
            # <name>.partNNNNN（远端旧清单仍可拉回）。
            idx = "%05d" % i
            prefix = name + PART_PREFIX
            mid = pname[len(prefix):-len(idx)] if (
                pname.startswith(prefix) and pname.endswith(idx)) else ""
            if not PART_TOKEN_RE.match(mid):
                raise ArchiveError("清单分片名不符合：%r != %s" % (pname, expected))
        if not NAME_RE.match(pname):
            raise ArchiveError("清单分片名不合法：%r" % pname)
        size = part.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise ArchiveError("清单分片大小不合法：%r" % pname)
        sha = str(part.get("sha256") or "").lower()
        if not SHA256_RE.match(sha):
            raise ArchiveError("清单分片 sha256 不合法：%r" % pname)
        declared += size
    if declared != total_size:
        raise ArchiveError("清单分片总大小不符：%d != %d" % (declared, total_size))
    if total_size == 0 and parts:
        raise ArchiveError("清单为空文件却带了分片")
    return manifest


def _part_token(name: str) -> str:
    """生成一次推送的分片版本段（hex）；保证分片名总长不超过 120。"""
    room = NAME_MAX - len(name) - len(PART_PREFIX) - 5
    width = max(4, min(8, room))
    return secrets.token_hex(4)[:width]


def push_archive(client: DashboardClient, path: str, *, task: str = DEFAULT_TASK,
                 name: str = "", chunk_size: int = DEFAULT_CHUNK_SIZE,
                 progress: Optional[Callable[[Dict[str, Any]], None]] = None) -> Dict[str, Any]:
    """切片上传压缩包并校验，返回清单摘要。"""
    task = _clean_task(task)
    chunk_size = int(chunk_size or 0)
    if not (MIN_CHUNK_SIZE <= chunk_size <= MAX_CHUNK_SIZE):
        raise ArchiveError("chunk_size 需在 %d~%d 字节（默认 %d）"
                           % (MIN_CHUNK_SIZE, MAX_CHUNK_SIZE, DEFAULT_CHUNK_SIZE))
    path = os.path.abspath(os.path.expanduser(str(path or "")))
    if not os.path.isfile(path):
        raise ArchiveError("找不到文件：%s" % path)
    name = _clean_name(name or os.path.basename(path))
    total_size = os.path.getsize(path)
    n_parts = (total_size + chunk_size - 1) // chunk_size if total_size else 0
    total_sha = _sha256_file(path)
    _emit(progress, {"type": "start", "archive": name, "total_size": total_size,
                     "parts": n_parts, "chunk_size": chunk_size,
                     "total_sha256": total_sha})

    token = _part_token(name)
    parts: List[Dict[str, Any]] = []
    seen = hashlib.sha256()
    actual_size = 0
    tail = b""
    with open(path, "rb") as f:
        for i in range(n_parts):
            data = f.read(chunk_size)
            if not data:
                break
            seen.update(data)
            actual_size += len(data)
            pname = name + PART_PREFIX + token + ("%05d" % i)
            psha = hashlib.sha256(data).hexdigest()
            _emit(progress, {"type": "part", "index": i + 1, "total": n_parts,
                             "name": pname, "size": len(data)})
            got = _with_retry(lambda d=data, n=pname:
                              client.push_image_sync(task, n, d, raw=True))
            _verify_upload(got, pname, len(data), psha)
            parts.append({"name": pname, "size": len(data), "sha256": psha})
        tail = f.read(1)
    if tail or actual_size != total_size or seen.hexdigest() != total_sha:
        raise ArchiveError("文件在 push 期间发生变化（大小/摘要与开始时不一致），"
                           "已中止上传清单：%s" % path)

    manifest = {
        "version": 1,
        "archive": name,
        "total_size": actual_size,
        "total_sha256": total_sha,
        "chunk_size": chunk_size,
        "parts": parts,
        "created_at": dt.datetime.now().isoformat(timespec="seconds"),
    }
    _validate_manifest(manifest, name)
    mdata = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    mname = name + MANIFEST_SUFFIX
    msha = hashlib.sha256(mdata).hexdigest()
    _emit(progress, {"type": "manifest", "name": mname, "size": len(mdata)})
    got = _with_retry(lambda: client.push_image_sync(task, mname, mdata, raw=True))
    _verify_upload(got, mname, len(mdata), msha)

    # 回读清单确认整条链路已落库
    back = _with_retry(lambda: client.fetch_image_sync(task, mname))
    if not back.get("ok"):
        raise ArchiveError("回读清单失败：%s" % _why(back))
    back_data = back.get("data") or b""
    if hashlib.sha256(back_data).hexdigest() != msha:
        raise ArchiveError("回读清单校验失败：内容与上传不一致")

    return {"ok": True, "task": task, "archive": name,
            "total_size": total_size, "total_sha256": total_sha,
            "chunk_size": chunk_size, "parts": len(parts),
            "manifest": manifest, "manifest_name": mname,
            "manifest_sha256": msha}


def _safe_extract_tar(archive_path: str, target: str) -> None:
    target_real = os.path.realpath(target)
    created = not os.path.exists(target_real)
    try:
        os.makedirs(target_real, exist_ok=True)
        with tarfile.open(archive_path, "r:*") as tf:
            for member in tf.getmembers():
                raw = str(member.name or "").replace("\\", "/")
                norm = os.path.normpath(raw)
                # `tar -czf x.tar.gz -C dir .` 会带 `.` / `./xx` 这类根目录条目，属正常
                # 打包形态；跳过根目录条目本身，其余路径再做越界校验。
                if raw in (".", "./"):
                    if member.isdir():
                        continue
                    raise ArchiveError("压缩包里有非法路径，拒绝解压：%s" % member.name)
                if (raw.startswith("/") or os.path.isabs(raw) or norm in (".", "..")
                        or norm.startswith("../")):
                    raise ArchiveError("压缩包里有越界路径，拒绝解压：%s" % member.name)
                dest = os.path.realpath(os.path.join(target_real, norm))
                if dest != target_real and not dest.startswith(target_real + os.sep):
                    raise ArchiveError("压缩包里有越界路径，拒绝解压：%s" % member.name)
                if member.issym() or member.islnk():
                    raise ArchiveError("压缩包里有链接文件，拒绝解压：%s" % member.name)
                if not (member.isfile() or member.isdir()):
                    raise ArchiveError("压缩包里有非常规文件，拒绝解压：%s" % member.name)
            if hasattr(tarfile, "data_filter"):
                tf.extractall(target_real, filter="data")
            else:
                tf.extractall(target_real)
    except ArchiveError:
        if created:
            shutil.rmtree(target_real, ignore_errors=True)
        raise
    except (tarfile.TarError, EOFError, OSError) as e:
        if created:
            shutil.rmtree(target_real, ignore_errors=True)
        raise ArchiveError("解压失败（归档已保存到 %s）：%s"
                           % (archive_path, e)) from None


def pull_archive(client: DashboardClient, name: str, dest: str = ".", *,
                 task: str = DEFAULT_TASK, extract: bool = False,
                 timeout: float = 180.0,
                 progress: Optional[Callable[[Dict[str, Any]], None]] = None) -> Dict[str, Any]:
    """按清单拉取分片，逐片与整包校验后原子落盘。"""
    task = _clean_task(task)
    name = _clean_name(name)
    mname = name + MANIFEST_SUFFIX
    got = _with_retry(lambda: client.fetch_image_sync(task, mname, timeout=timeout))
    if not got.get("ok"):
        raise ArchiveError("拿不到清单 %s：%s" % (mname, _why(got)))
    raw_manifest = got.get("data") or b""
    try:
        manifest = json.loads(raw_manifest.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise ArchiveError("清单不是合法 JSON：%s" % e) from None
    manifest = _validate_manifest(manifest, name)
    parts = manifest["parts"]
    total_size = int(manifest["total_size"])
    total_sha = str(manifest["total_sha256"]).lower()

    dest = os.path.abspath(os.path.expanduser(str(dest or ".")))
    os.makedirs(dest, exist_ok=True)
    out_path = os.path.join(dest, name)
    tmp_path = out_path + ".part"
    _emit(progress, {"type": "pull_start", "archive": name, "dest": out_path,
                     "parts": len(parts), "total_size": total_size})
    h = hashlib.sha256()
    written = 0
    try:
        with open(tmp_path, "wb") as out:
            for i, part in enumerate(parts, 1):
                pname = str(part["name"])
                _emit(progress, {"type": "pull_part", "index": i,
                                 "total": len(parts), "name": pname,
                                 "size": int(part["size"])})
                got = _with_retry(lambda n=pname:
                                  client.fetch_image_sync(task, n, timeout=timeout))
                if not got.get("ok"):
                    raise ArchiveError("下载 %s 失败：%s" % (pname, _why(got)))
                data = got.get("data") or b""
                if len(data) != int(part["size"]):
                    raise ArchiveError("%s 大小不符：%d != %d"
                                       % (pname, len(data), int(part["size"])))
                psha = hashlib.sha256(data).hexdigest()
                if psha != str(part["sha256"]).lower():
                    raise ArchiveError("%s sha256 不符：%s != %s"
                                       % (pname, psha, part["sha256"]))
                out.write(data)
                h.update(data)
                written += len(data)
        if written != total_size:
            raise ArchiveError("总大小不符：%d != %d" % (written, total_size))
        got_all = h.hexdigest()
        if got_all != total_sha:
            raise ArchiveError("整包 sha256 不符：%s != %s" % (got_all, total_sha))
        os.replace(tmp_path, out_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    result: Dict[str, Any] = {
        "ok": True, "task": task, "archive": name, "path": out_path,
        "bytes": written, "sha256": total_sha, "parts": len(parts),
        "extracted_to": "",
    }
    if extract:
        if not name.endswith((".tar", ".tar.gz", ".tgz")):
            result["extract_skipped"] = "--extract 只支持 .tar/.tar.gz/.tgz；zip 请用 unzip"
            _emit(progress, {"type": "extract_skipped",
                             "reason": result["extract_skipped"]})
        else:
            stem = name
            for suffix in (".tar.gz", ".tgz", ".tar"):
                if stem.endswith(suffix):
                    stem = stem[:-len(suffix)]
                    break
            target = os.path.join(dest, stem)
            _emit(progress, {"type": "extract", "target": target})
            _safe_extract_tar(out_path, target)
            result["extracted_to"] = target
    return result


def list_archives(client: DashboardClient, *, task: str = DEFAULT_TASK) -> Dict[str, Any]:
    """列出远端 task_key 下的文件（需要 token）。"""
    task = _clean_task(task)
    got = _with_retry(lambda: client.list_images(task))
    if not got.get("ok"):
        raise ArchiveError("列文件失败：%s" % _why(got))
    items = got.get("images")
    if not isinstance(items, list):
        items = got.get("items") if isinstance(got.get("items"), list) else []
    return {"ok": True, "task": task, "count": len(items), "images": items}


def resolve_archive_token(explicit: str = "", config_path: str = "") -> str:
    """找媒体附件接口的 token：命令行 > 环境变量 > secrets.json 的 precious_sync.secret。"""
    val = str(explicit or "").strip()
    if val:
        return val
    for key in ("ARCHIVE_SYNC_TOKEN", "PRECIOUS_API_TOKEN", "PRECIOUS_SYNC_SECRET"):
        val = (os.environ.get(key) or "").strip()
        if val:
            return val
    candidates = []
    try:
        from . import settings
        p = settings.config_path(config_path)
        if p:
            candidates.append(p)
    except Exception:                                             # noqa: BLE001
        pass
    candidates.extend(("~/.config/stock-dashboard/secrets.json",
                       "~/.config/async-dashboard/secrets.json"))
    seen = set()
    for cand in candidates:
        full = os.path.abspath(os.path.expanduser(cand))
        if full in seen:
            continue
        seen.add(full)
        try:
            with open(full, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        raw = data.get("precious_sync")
        if isinstance(raw, dict):
            val = str(raw.get("secret") or "").strip()
            if val:
                return val
    return ""

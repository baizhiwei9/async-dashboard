#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""issue #53：pull 方向只拉元数据、不拉文件本体 → 对端页面一律裂图。

这组用例覆盖 issue 正文的五条验收标准：
    1. 纯 pull 节点 pull_once() 后，bundle_file() / image_file() 能打开对端文件；
    2. blob 校验失败（sha 不符/截断）不落盘、不推进游标，下一轮重试；
    3. 同一 sha 多节点只传一次（内容寻址去重）；
    4. 老 push 路径行为不变；
    5. 墓碑删掉的文件不再拉。
另外补两条根因回归：网页包/图片行没有 seq 时 /changes 会静默丢行。
"""
import asyncio
import hashlib
import io
import json
import zipfile

from async_dashboard import AsyncDashboard
from async_dashboard.http import Request
from async_dashboard.storage import MemoryBackend


def _dash(**kw):
    kw.setdefault("role", "main")
    kw.setdefault("server_id", "A")
    kw.setdefault("machine", "A")
    return AsyncDashboard(MemoryBackend(), **kw)


def _peer(**kw):
    kw.setdefault("role", "distributed")
    kw.setdefault("server_id", "peer")
    kw.setdefault("machine", "peer")
    kw.setdefault("sync_mode", "pull")
    kw.setdefault("pull_origins", ["A"])
    return AsyncDashboard(MemoryBackend(), **kw)


def _zip(html):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("index.html", html)
    return buf.getvalue()


def _req(path, method="GET", query=None, headers=None, body=b"",
         remote="127.0.0.1"):
    return Request(method=method, path=path, query=query or {},
                   headers=headers or {}, body=body, remote=remote)


def _call(api, **kw):
    return asyncio.run(api.handle(_req(**kw)))


class Peer:
    """把上游的 /changes 与 /blobs 桥给 pull 端（不起 socket）。"""

    def __init__(self, source):
        self.src = source
        self.blob_calls = []
        self.truncate = set()          # 这些 sha 故意回半截，模拟截断/串包

    def pull_changes_sync(self, origin="", since=0, limit=500):
        return {"ok": True, **self.src.changes(origin, since, limit)}

    def fetch_blob_sync(self, sha):
        self.blob_calls.append(sha)
        resp = _call(self.src.api(), path="/api/v1/blobs/" + sha)
        if resp.status != 200:
            return {"ok": False, "http_status": resp.status,
                    "error": "HTTP %s" % resp.status}
        data = resp.body
        if sha in self.truncate:
            data = data[: max(1, len(data) // 3)]
        return {"ok": True, "data": data, "status": 200}


def _make_due(peer, sha, origin="A"):
    """把 pending 的下次重试时间拨到过去：测试里不必真等退避（issue #55）。"""
    key = "%s/%s" % (origin, sha)
    rec = dict(peer.storage.get(peer.NS_PENDING, key) or {})
    rec["next_retry_at"] = "2000-01-01T00:00:00+0800"
    peer.storage.put(peer.NS_PENDING, key, rec)


# ── 验收 1：纯 pull 节点能打开对端文件 ──────────────────────────
def test_pull_downloads_bundle_and_image_bytes(tmp_path):
    main = _dash(bundle_root=str(tmp_path / "a"))
    zip_body = _zip("<h1>hello 53</h1>")
    main.put_bundle("stock", zip_body, panel="hs300")
    main.put_images("stock", {"chart.png": b"\x89PNG-53"})

    peer = _peer(bundle_root=str(tmp_path / "b"))
    bridge = Peer(main)
    peer.client = bridge
    got = peer.pull_once("A")
    assert got["ok"], got
    assert got["blobs"]["fetched"] >= 2

    full, err = peer.bundle_file("stock", "index.html", "hs300", "A")
    assert not err, err
    assert "hello 53" in open(full, encoding="utf-8").read()

    img, err = peer.image_file("stock", "chart.png", "A")
    assert not err, err
    assert open(img, "rb").read() == b"\x89PNG-53"

    # 本体拿回来了，但元数据行仍然只留摘要（不含 zip_b64），push 侧口径不变
    doc = peer.storage.get(peer.NS_BUNDLE, "A/stock/hs300")
    assert doc and doc["sha256"] == hashlib.sha256(zip_body).hexdigest()
    stream = peer.changes("A", 0)
    assert stream["bundles"] and not any("zip_b64" in b for b in stream["bundles"])


# ── 根因回归：没有 seq 的行会被 /changes 静默丢掉 ───────────────
def test_bundle_and_image_rows_always_carry_seq():
    main = _dash(bundle_root=None)
    main.put_bundle("stock", _zip("<h1>x</h1>"), panel="hs300")
    main.put_images("stock", {"a.png": b"PNG"})

    stream = main.changes("A", 0)
    assert len(stream["bundles"]) == 1
    assert len(stream["images"]) == 1
    assert stream["bundles"][0]["seq"] > 0
    assert stream["images"][0]["seq"] > 0


def test_legacy_rows_without_seq_are_backfilled_once():
    """升级前落库的行没有 seq：/changes 要就地补一条，且不能每次换号。"""
    main = _dash(bundle_root=None)
    main.storage.put(main.NS_BUNDLE, "stock/old", {
        "tab": "stock", "key2": "old", "key": "stock/old", "origin": "A",
        "sha256": hashlib.sha256(b"PK").hexdigest(), "size": 2,
        "entry": "index.html", "files": 1, "kind": "html"})

    first = main.changes("A", 0)
    assert len(first["bundles"]) == 1
    seq = first["bundles"][0]["seq"]
    assert seq > 0
    # 补过之后固化在文档里：再查同一窗口不会又变成空、也不会换一个 seq
    second = main.changes("A", 0)
    assert [b["seq"] for b in second["bundles"]] == [seq]
    assert main.storage.get(main.NS_BUNDLE, "stock/old")["seq"] == seq


# ── 验收 2：sha 不符不落盘、不推进游标，下一轮重试 ─────────────
def test_truncated_blob_is_rejected_and_retried(tmp_path):
    main = _dash(bundle_root=str(tmp_path / "a"))
    zip_body = _zip("<h1>retry</h1>")
    main.put_bundle("stock", zip_body, panel="hs300")
    sha = hashlib.sha256(zip_body).hexdigest()

    peer = _peer(bundle_root=str(tmp_path / "b"))
    bridge = Peer(main)
    bridge.truncate.add(sha)
    peer.client = bridge

    bad = peer.pull_once("A")
    # 截断的包不落盘；但不能因此把游标卡死（issue #55）：标 degraded、游标照走
    assert bad["ok"] is True and bad["degraded"] is True
    assert bad["cursor"] > 0
    assert bad["pending"]["count"] == 1
    assert peer.bundle_file("stock", "index.html", "hs300", "A")[1]   # 仍然打不开
    doc = peer.storage.get(peer.NS_BUNDLE, "A/stock/hs300") or {}
    assert not doc.get("zip_b64")                # 半截数据没落库
    pend = peer.pending_blobs("A")
    assert pend and pend[0]["sha"] == sha and pend[0]["attempts"] == 1
    assert "sha256" in pend[0]["last_error"]

    # 下一轮对端正常返回：pending 到期后补到本体，pending 清掉
    bridge.truncate.clear()
    _make_due(peer, sha)                     # 模拟退避时间已过
    good = peer.pull_once("A")
    assert good["ok"] and good["degraded"] is False
    assert good["cursor"] > 0
    full, err = peer.bundle_file("stock", "index.html", "hs300", "A")
    assert not err and "retry" in open(full, encoding="utf-8").read()
    assert peer.pending_blobs("A") == []


# ── 验收 3：同一 sha 只传一次 ──────────────────────────────────
def test_same_sha_is_requested_once(tmp_path):
    main = _dash(bundle_root=str(tmp_path / "a"))
    zip_body = _zip("<h1>same</h1>")
    main.put_bundle("stock", zip_body, panel="hs300")
    main.put_bundle("other", zip_body)          # 同一份内容第二个 tab
    sha = hashlib.sha256(zip_body).hexdigest()

    peer = _peer(bundle_root=str(tmp_path / "b"))
    bridge = Peer(main)
    peer.client = bridge
    got = peer.pull_once("A")
    assert got["ok"], got
    assert bridge.blob_calls.count(sha) == 1     # 两次引用只请求一次
    for tab in ("stock", "other"):
        key2 = "hs300" if tab == "stock" else ""
        rel = "index.html"
        full, err = peer.bundle_file(tab, rel, key2, "A")
        assert not err and "same" in open(full, encoding="utf-8").read()


# ── 验收 4：老 push 路径行为不变 ───────────────────────────────
def test_push_path_still_sends_metadata_only():
    """老 push 路径不变：结构走 sync_bundle（不含 zip_b64），本体走 sync_bundles_once。"""
    main = _dash(bundle_root=None)
    zip_body = _zip("<h1>p</h1>")
    main.put_bundle("stock", zip_body, panel="hs300")

    pushed = []

    class PushPeer:
        def push_bundle_sync(self, tab, data, **kw):
            pushed.append((tab, data, kw))
            return {"ok": True}

    main.client = PushPeer()
    got = main.sync_bundles_once()
    assert got["ok"] and got["pushed"] == 1
    assert pushed[0][1] == zip_body               # 本体仍按原始字节上传
    assert not main.sync_bundle().get("bundles")  # 结构包不含 bundles 行（未变）
    stream = main.changes("A", 0)
    assert stream["bundles"] and all("zip_b64" not in b
                                     for b in stream["bundles"])


# ── 验收 5：墓碑删掉的文件不再拉 ───────────────────────────────
def test_tombstoned_bundle_is_not_fetched(tmp_path):
    main = _dash(bundle_root=str(tmp_path / "a"))
    main.put_bundle("stock", _zip("<h1>gone</h1>"), panel="hs300")

    peer = _peer(bundle_root=str(tmp_path / "b"))
    bridge = Peer(main)
    peer.client = bridge
    assert peer.pull_once("A")["ok"]
    before = len(bridge.blob_calls)

    # 主站删掉这个包并写墓碑
    main.bundles.delete("stock", "hs300", origin="A")
    main._tombstone("bundle", "stock/hs300", "A")
    again = peer.pull_once("A")
    assert again["ok"], again
    assert len(bridge.blob_calls) == before      # 没有为已删文件再取一次
    assert peer.storage.get(peer.NS_BUNDLE, "A/stock/hs300") is None


# ── blob 接口本身：鉴权、格式、404 ────────────────────────────
def test_blob_api_auth_and_shape(tmp_path):
    main = _dash(bundle_root=str(tmp_path), token="tkn")
    zip_body = _zip("<h1>api</h1>")
    main.put_bundle("stock", zip_body, panel="hs300")
    sha = hashlib.sha256(zip_body).hexdigest()

    ok = _call(main.api(), path="/api/v1/blobs/" + sha,
               headers={"x-dashboard-token": "tkn"})
    assert ok.status == 200
    assert ok.body == zip_body
    assert ok.headers.get("X-Content-Sha256") == sha

    anon = _call(main.api(), path="/api/v1/blobs/" + sha, remote="10.0.0.9")
    assert anon.status == 401

    assert _call(main.api(), path="/api/v1/blobs/deadbeef",
                 headers={"x-dashboard-token": "tkn"}).status == 400
    missing = "0" * 64
    assert _call(main.api(), path="/api/v1/blobs/" + missing,
                 headers={"x-dashboard-token": "tkn"}).status == 404


def test_pull_without_fetch_blob_sync_reports_honestly(tmp_path):
    """对端还是旧版（没有 /api/v1/blobs）：如实标 degraded，不假装拿到文件。"""
    main = _dash(bundle_root=str(tmp_path / "a"))
    main.put_bundle("stock", _zip("<h1>old</h1>"), panel="hs300")

    class OldPeer:
        def pull_changes_sync(self, origin="", since=0, limit=500):
            return {"ok": True, **main.changes(origin, since, limit)}

    peer = _peer(bundle_root=str(tmp_path / "b"))
    peer.client = OldPeer()
    got = peer.pull_once("A")
    # 结构照常同步（不卡死），但文件通道缺失必须明说，不能装作同步成功
    assert got["ok"] is True
    assert got["degraded"] is True
    assert got["blob_channel"] == "unsupported"
    assert got["pending"]["count"] == 1
    assert "fetch_blob_sync" in peer.pending_blobs("A")[0]["last_error"]

def test_legacy_rows_without_key_are_backfilled():
    """#47 之前的行没有 key：也要能补 seq，不能因为缺 key 被静默丢掉。"""
    main = _dash(bundle_root=None)
    main.storage.put(main.NS_BUNDLE, "stock/old", {
        "tab": "stock", "key2": "old", "origin": "A", "machine": "A",
        "sha256": hashlib.sha256(b"PK").hexdigest(), "size": 2,
        "entry": "index.html", "files": 1, "kind": "html"})
    got = main.changes("A", 0)
    assert len(got["bundles"]) == 1 and got["bundles"][0]["seq"] > 0
    assert main.storage.get(main.NS_BUNDLE, "stock/old")["key"] == "stock/old"


def test_legacy_unprefixed_remote_row_is_migrated_not_duplicated():
    """外机老行是无前缀 key：补 seq 后要迁到 <origin>/ 前缀，不能留两条。"""
    main = _dash(machine="main", server_id="main")   # 模拟主站
    main.storage.put(main.NS_BUNDLE, "stock/old", {
        "tab": "stock", "key2": "old", "machine": "A",
        "sha256": hashlib.sha256(b"PK").hexdigest(), "size": 2,
        "entry": "index.html", "files": 1, "kind": "html"})
    got = main.changes("A", 0)
    assert len(got["bundles"]) == 1 and got["bundles"][0]["seq"] > 0
    assert main.storage.get(main.NS_BUNDLE, "A/stock/old")
    assert main.storage.get(main.NS_BUNDLE, "stock/old") is None

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""issue #55：#54 的三处收尾——pending 卡游标、跨页重复拉、adopt 旧资源残留。"""
import asyncio
import hashlib
import io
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


def _zip(files):
    """files: {"index.html": b"..."} → zip 字节。"""
    if isinstance(files, str):
        files = {"index.html": files.encode("utf-8")}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, body in files.items():
            zf.writestr(name, body if isinstance(body, bytes) else body.encode())
    return buf.getvalue()


def _req(path, method="GET", headers=None):
    return Request(method=method, path=path, query={}, headers=headers or {},
                   body=b"", remote="127.0.0.1")


def _call(api, **kw):
    return asyncio.run(api.handle(_req(**kw)))


class Peer:
    def __init__(self, source):
        self.src = source
        self.blob_calls = []
        self.truncate = set()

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


# ── 1. 永久失败不再卡游标（head-of-line blocking）──
def test_permanent_blob_failure_does_not_block_cursor(tmp_path):
    main = _dash(bundle_root=str(tmp_path / "a"))
    bad_zip = _zip("<h1>bad</h1>")
    good_zip = _zip("<h1>good</h1>")
    main.put_bundle("bad", bad_zip, panel="p1")
    main.put_bundle("good", good_zip)          # seq 更大，排在后面的页
    bad_sha = hashlib.sha256(bad_zip).hexdigest()

    peer = _peer(bundle_root=str(tmp_path / "b"))
    bridge = Peer(main)
    bridge.truncate.add(bad_sha)               # 这个 sha 永远对不上
    peer.client = bridge

    got = peer.pull_once("A", limit=1, max_pages=50)
    assert got["ok"] is True                   # 结构同步照常成功
    assert got["degraded"] is True             # 但如实标出有文件没取到
    assert got["cursor"] > 0                   # 游标前进，没有被一个坏包卡住

    full, err = peer.bundle_file("good", "index.html", "", "A")
    assert not err and "good" in open(full, encoding="utf-8").read()
    assert peer.bundle_file("bad", "index.html", "p1", "A")[1]   # 坏的那个没落盘
    assert [p["sha"] for p in peer.pending_blobs("A")] == [bad_sha]


# ── 2. pending 带 attempts / next_retry，状态里能查 ──
def test_pending_records_attempts_and_next_retry(tmp_path):
    main = _dash(bundle_root=str(tmp_path / "a"))
    zip_body = _zip("<h1>x</h1>")
    main.put_bundle("stock", zip_body, panel="hs300")
    sha = hashlib.sha256(zip_body).hexdigest()

    peer = _peer(bundle_root=str(tmp_path / "b"))
    bridge = Peer(main)
    bridge.truncate.add(sha)
    peer.client = bridge

    for i in range(1, peer.BLOB_MAX_ATTEMPTS + 1):
        _make_due(peer, sha)                   # 模拟退避到期，本轮会重试
        got = peer.pull_once("A")
        assert got["degraded"] is True
        rec = peer.pending_blobs("A")[0]
        assert rec["sha"] == sha and rec["attempts"] == i
        if i < peer.BLOB_MAX_ATTEMPTS:
            assert rec["degraded"] is False
            assert rec["next_retry_at"]            # 排了下次重试时间
        else:
            assert rec["degraded"] is True
            assert rec["next_retry_at"] == ""      # 到上限不再自动试

    view = peer.state()["pull_pending"]
    assert view["count"] == 1 and view["degraded"] == 1
    assert view["items"][0]["attempts"] == peer.BLOB_MAX_ATTEMPTS
    # degraded 的不会被自动重试
    assert peer._due_pending("A") == []


# ── 3. 同 sha 跨页只请求一次 ──
def test_same_sha_across_pages_requested_once(tmp_path):
    main = _dash(bundle_root=str(tmp_path / "a"))
    zip_body = _zip("<h1>cross</h1>")
    main.put_bundle("t1", zip_body, panel="p1")
    main.put_bundle("t2", zip_body)            # 同一份内容，另一个 tab
    sha = hashlib.sha256(zip_body).hexdigest()

    peer = _peer(bundle_root=str(tmp_path / "b"))
    bridge = Peer(main)
    peer.client = bridge
    got = peer.pull_once("A", limit=1, max_pages=50)   # limit=1 保证分页
    assert got["ok"] and got["blobs"]["fetched"] == 2
    assert bridge.blob_calls.count(sha) == 1   # 跨页命中缓存，只请求一次
    for tab, key2 in (("t1", "p1"), ("t2", "")):
        full, err = peer.bundle_file(tab, "index.html", key2, "A")
        assert not err and "cross" in open(full, encoding="utf-8").read()


# ── 4. pull 更新同 key2：旧版本独有文件被清掉 ──
def test_pull_replace_removes_stale_files(tmp_path):
    main = _dash(bundle_root=str(tmp_path / "a"))
    v1 = _zip({"index.html": "<h1>v1</h1>", "old.js": "console.log(1)"})
    v2 = _zip({"index.html": "<h1>v2</h1>"})
    main.put_bundle("stock", v1, panel="hs300")

    peer = _peer(bundle_root=str(tmp_path / "b"))
    bridge = Peer(main)
    peer.client = bridge
    assert peer.pull_once("A")["ok"]
    assert not peer.bundle_file("stock", "old.js", "hs300", "A")[1]

    main.put_bundle("stock", v2, panel="hs300")        # 新版本不带 old.js
    assert peer.pull_once("A")["ok"]
    full, err = peer.bundle_file("stock", "index.html", "hs300", "A")
    assert not err and "v2" in open(full, encoding="utf-8").read()
    # 旧版本独有资源必须一起清掉，不能留在磁盘上继续可访问
    gone, err2 = peer.bundle_file("stock", "old.js", "hs300", "A")
    assert err2 == "文件不存在" and not gone


# ── 5. 失败按轮去重：同 sha 多引用/跨页不重复记 attempts（#56 收尾）──
def test_shared_sha_failure_counts_one_attempt(tmp_path):
    """6 处引用同一 sha、源端截断：一次 pull 只算 1 次失败，不直接 degraded。"""
    main = _dash(bundle_root=str(tmp_path / "a"))
    zip_body = _zip("<h1>shared</h1>")
    sha = hashlib.sha256(zip_body).hexdigest()
    for i in range(6):
        main.put_bundle("t%d" % i, zip_body)

    peer = _peer(bundle_root=str(tmp_path / "b"))
    bridge = Peer(main)
    bridge.truncate.add(sha)
    peer.client = bridge
    got = peer.pull_once("A")

    assert got["ok"] is True and got["degraded"] is True
    assert bridge.blob_calls.count(sha) == 1
    pend = peer.pending_blobs("A")
    assert len(pend) == 1
    assert pend[0]["attempts"] == 1              # 不是 6
    assert pend[0]["degraded"] is False
    assert "sha256" in pend[0]["last_error"]      # 真实原因不被“同一 sha”盖掉


def test_cross_page_shared_failure_fetched_once(tmp_path):
    """同 sha 分布在两页、失败：也只请求一次、只记 1 次 attempts。"""
    main = _dash(bundle_root=str(tmp_path / "a"))
    zip_body = _zip("<h1>cross-bad</h1>")
    sha = hashlib.sha256(zip_body).hexdigest()
    main.put_bundle("t1", zip_body, panel="p1")
    main.put_bundle("t2", zip_body)

    peer = _peer(bundle_root=str(tmp_path / "b"))
    bridge = Peer(main)
    bridge.truncate.add(sha)
    peer.client = bridge
    got = peer.pull_once("A", limit=1, max_pages=50)

    assert got["pages"] > 1
    assert bridge.blob_calls.count(sha) == 1      # 失败也跨页去重
    pend = peer.pending_blobs("A")
    assert len(pend) == 1 and pend[0]["attempts"] == 1


# ── 6. 被新版本替换的旧 sha：pending 直接清掉，不再假 degraded（#56 收尾）──
def test_superseded_pending_is_cleared(tmp_path):
    main = _dash(bundle_root=str(tmp_path / "a"))
    v1 = _zip("<h1>v1</h1>")
    v2 = _zip("<h1>v2</h1>")
    sha1 = hashlib.sha256(v1).hexdigest()
    main.put_bundle("stock", v1, panel="hs300")

    peer = _peer(bundle_root=str(tmp_path / "b"))
    bridge = Peer(main)
    bridge.truncate.add(sha1)
    peer.client = bridge
    assert peer.pull_once("A")["degraded"] is True
    assert [p["sha"] for p in peer.pending_blobs("A")] == [sha1]

    main.put_bundle("stock", v2, panel="hs300")   # 新版本，旧 sha 不再可拉
    assert peer.pull_once("A")["ok"]
    full, err = peer.bundle_file("stock", "index.html", "hs300", "A")
    assert not err and "v2" in open(full, encoding="utf-8").read()

    bridge.truncate.clear()
    _make_due(peer, sha1)                         # 退避到期，会尝试补旧 sha
    got = peer.pull_once("A")
    assert got["ok"] is True and got["degraded"] is False
    assert peer.pending_blobs("A") == []          # 旧账清掉，不再永久 degraded

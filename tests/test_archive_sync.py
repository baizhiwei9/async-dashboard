#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""压缩包分片同步：自动切片 / 上传校验 / 拉回重组 / 安全解压。"""
import asyncio
import hashlib
import io
import json
import os
import re
import tarfile
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from async_dashboard import AsyncDashboard, archive_sync, cli
from async_dashboard.archive_sync import (DEFAULT_TASK, MIN_CHUNK_SIZE,
                                          ArchiveError, list_archives,
                                          pull_archive, push_archive)
from async_dashboard.client import DashboardClient
from async_dashboard.http import AsyncHTTPServer
from async_dashboard.storage import MemoryBackend

TOKEN = "tok"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,119}$")


class _Media(BaseHTTPRequestHandler):
    store = {}
    uploaded = []
    fail_uploads = 0
    fail_part_index = None
    bad_sha_for = ""

    def log_message(self, *args):        # noqa: D401, ARG002
        return

    def _json(self, code, obj):
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _auth(self):
        if self.headers.get("X-Token") != TOKEN:
            self._json(401, {"detail": "token 不对"})
            return False
        return True

    def do_POST(self):                   # noqa: N802
        if not self._auth():
            return
        u = urllib.parse.urlparse(self.path)
        if not u.path.startswith("/api/v1/images/"):
            return self._json(404, {"detail": "Not Found"})
        task = urllib.parse.unquote(u.path.strip("/").split("/")[3])
        name = (urllib.parse.parse_qs(u.query).get("name") or [""])[0]
        size = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(size)
        if type(self).fail_uploads > 0:
            type(self).fail_uploads -= 1
            return self._json(503, {"detail": "temporarily unavailable"})
        if (type(self).fail_part_index is not None
                and name.endswith("%05d" % type(self).fail_part_index)):
            return self._json(503, {"detail": "temporarily unavailable"})
        if not NAME_RE.match(name):
            return self._json(400, {"detail": "文件名非法（字母数字 . _ -，≤120）"})
        self.store[(task, name)] = data
        self.uploaded.append((task, name))
        sha = hashlib.sha256(data).hexdigest()
        if (self.bad_sha_for
                and (name == self.bad_sha_for
                     or name.startswith(self.bad_sha_for))):
            sha = "0" * 64
        rec = {"id": len(self.uploaded), "task_key": task, "filename": name,
               "size_bytes": len(data), "sha256": sha,
               "url_path": "/api/v1/images/%s/%s" % (task, name)}
        self._json(200, rec)

    def do_GET(self):                    # noqa: N802
        if not self._auth():
            return
        u = urllib.parse.urlparse(self.path)
        parts = [urllib.parse.unquote(p)
                 for p in u.path.strip("/").split("/")]
        if len(parts) == 4 and parts[:3] == ["api", "v1", "images"]:
            task = parts[3]
            items = []
            for i, ((t, n), data) in enumerate(self.store.items(), 1):
                if t != task:
                    continue
                items.append({
                    "id": i, "task_key": task, "filename": n, "name": n,
                    "size_bytes": len(data), "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "url_path": "/api/v1/images/%s/%s" % (t, n),
                })
            return self._json(200, {"task_key": task, "items": items})
        if len(parts) == 5 and parts[:3] == ["api", "v1", "images"]:
            data = self.store.get((parts[3], parts[4]))
            if data is None:
                return self._json(404, {"detail": "Not Found"})
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        return self._json(404, {"detail": "Not Found"})


@pytest.fixture()
def media():
    _Media.store = {}
    _Media.uploaded = []
    _Media.fail_uploads = 0
    _Media.fail_part_index = None
    _Media.bad_sha_for = ""
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Media)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield "http://127.0.0.1:%d" % srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2)


def _client(base):
    return DashboardClient(base, TOKEN, timeout=30.0)


def _make_tar_gz(tmp_path, size=600 * 1024, name="bundle.tar.gz"):
    payload = os.urandom(size)
    src = tmp_path / "payload.bin"
    src.write_bytes(payload)
    arc = tmp_path / name
    with tarfile.open(arc, "w:gz") as tf:
        tf.add(str(src), arcname="payload.bin")
    return arc, payload


def test_push_pull_extract_roundtrip(media, tmp_path):
    arc, payload = _make_tar_gz(tmp_path)
    expected_sha = hashlib.sha256(arc.read_bytes()).hexdigest()
    events = []
    got = push_archive(_client(media), str(arc), chunk_size=MIN_CHUNK_SIZE,
                       task=DEFAULT_TASK, progress=events.append)
    assert got["ok"] is True and got["archive"] == "bundle.tar.gz"
    assert got["parts"] >= 2 and got["total_sha256"] == expected_sha
    assert got["total_size"] == arc.stat().st_size
    names = [n for _t, n in _Media.uploaded]
    assert names[-1] == "bundle.tar.gz.manifest.json"
    assert all(n.startswith("bundle.tar.gz.part") for n in names[:-1])
    assert [e["type"] for e in events].count("part") == got["parts"]

    out = tmp_path / "incoming"
    pulled_events = []
    res = pull_archive(_client(media), "bundle.tar.gz", dest=str(out),
                       extract=True, progress=pulled_events.append)
    assert res["ok"] is True
    assert res["sha256"] == expected_sha and res["bytes"] == arc.stat().st_size
    saved = out / "bundle.tar.gz"
    assert saved.read_bytes() == arc.read_bytes()
    assert res["extracted_to"] == str(out / "bundle")
    assert (out / "bundle" / "payload.bin").read_bytes() == payload
    types = [e["type"] for e in pulled_events]
    assert "pull_start" in types and "pull_part" in types and "extract" in types


def test_list_archives_returns_uploaded_files(media, tmp_path):
    arc, _ = _make_tar_gz(tmp_path, size=300 * 1024)
    push_archive(_client(media), str(arc), chunk_size=MIN_CHUNK_SIZE)
    got = list_archives(_client(media), task=DEFAULT_TASK)
    assert got["ok"] is True and got["count"] == len(_Media.store)
    names = {row["filename"] for row in got["images"]}
    assert "bundle.tar.gz.manifest.json" in names
    assert any(re.search(r"\.part[0-9a-f]{4,8}00000$", n) for n in names)


def test_pull_rejects_tampered_part_and_cleans_tmp(media, tmp_path):
    arc, _ = _make_tar_gz(tmp_path, size=300 * 1024)
    pushed = push_archive(_client(media), str(arc), chunk_size=MIN_CHUNK_SIZE)
    pname = pushed["manifest"]["parts"][0]["name"]
    key = (DEFAULT_TASK, pname)
    _Media.store[key] = b"tampered" + _Media.store[key][8:]
    out = tmp_path / "incoming"
    with pytest.raises(ArchiveError, match="sha256 不符"):
        pull_archive(_client(media), "bundle.tar.gz", dest=str(out))
    assert not (out / "bundle.tar.gz").exists()
    assert not (out / "bundle.tar.gz.part").exists()


def test_push_stops_when_server_sha_mismatch(media, tmp_path):
    arc, _ = _make_tar_gz(tmp_path, size=300 * 1024)
    _Media.bad_sha_for = "bundle.tar.gz.part"
    with pytest.raises(ArchiveError, match="sha256 不一致"):
        push_archive(_client(media), str(arc), chunk_size=MIN_CHUNK_SIZE)
    assert (DEFAULT_TASK, "bundle.tar.gz.manifest.json") not in _Media.store


def test_push_retries_transient_5xx(media, tmp_path, monkeypatch):
    monkeypatch.setattr(archive_sync.time, "sleep", lambda _s: None)
    arc, _ = _make_tar_gz(tmp_path, size=300 * 1024)
    _Media.fail_uploads = 1
    got = push_archive(_client(media), str(arc), chunk_size=MIN_CHUNK_SIZE)
    assert got["ok"] is True
    assert _Media.fail_uploads == 0


def test_validation_rejects_bad_inputs(media, tmp_path):
    arc, _ = _make_tar_gz(tmp_path, size=MIN_CHUNK_SIZE + 10)
    client = _client(media)
    with pytest.raises(ArchiveError, match="chunk_size"):
        push_archive(client, str(arc), chunk_size=1024)
    with pytest.raises(ArchiveError, match="chunk_size"):
        push_archive(client, str(arc), chunk_size=13 * 1024 * 1024)
    with pytest.raises(ArchiveError, match="task_key"):
        push_archive(client, str(arc), task="../bad")
    with pytest.raises(ArchiveError, match="文件名"):
        push_archive(client, str(arc), name="bad/name.tar.gz")
    with pytest.raises(ArchiveError, match="文件名"):
        push_archive(client, str(arc), name="a" * 120)
    with pytest.raises(ArchiveError, match="找不到文件"):
        push_archive(client, str(tmp_path / "missing.tar.gz"))
    with pytest.raises(ArchiveError, match="文件名"):
        pull_archive(client, "../escape.tar.gz")


def test_repush_failure_keeps_old_version_pullable(media, tmp_path, monkeypatch):
    """同名重推中途失败不能破坏远端原有可用版本（#98 P2）。"""
    monkeypatch.setattr(archive_sync.time, "sleep", lambda _s: None)
    arc, old_payload = _make_tar_gz(tmp_path, size=300 * 1024)
    old_bytes = arc.read_bytes()
    old_sha = hashlib.sha256(old_bytes).hexdigest()
    v1 = push_archive(_client(media), str(arc), chunk_size=MIN_CHUNK_SIZE)
    old_manifest = _Media.store[(DEFAULT_TASK, "bundle.tar.gz.manifest.json")]

    new_payload = os.urandom(300 * 1024)
    with tarfile.open(arc, "w:gz") as tf:
        info = tarfile.TarInfo("payload.bin")
        info.size = len(new_payload)
        tf.addfile(info, io.BytesIO(new_payload))
    _Media.fail_part_index = 1
    with pytest.raises(ArchiveError):
        push_archive(_client(media), str(arc), chunk_size=MIN_CHUNK_SIZE)

    # 旧清单原样保留，旧分片未被新内容覆盖
    assert _Media.store[(DEFAULT_TASK, "bundle.tar.gz.manifest.json")] == old_manifest
    old_names = {p["name"] for p in v1["manifest"]["parts"]}
    assert old_names <= {n for _t, n in _Media.store}
    out = tmp_path / "incoming"
    res = pull_archive(_client(media), "bundle.tar.gz", dest=str(out))
    assert res["ok"] is True and res["sha256"] == old_sha
    assert (out / "bundle.tar.gz").read_bytes() == old_bytes


def test_push_file_changed_during_push_aborts_without_manifest(media, tmp_path):
    """push 期间文件被改写：增量校验发现不一致，报错且不发布清单（#98 P2）。"""
    arc, _ = _make_tar_gz(tmp_path, size=300 * 1024)

    def progress(ev):
        if ev.get("type") == "start":
            with open(arc, "ab") as f:
                f.write(b"x" * 100)

    with pytest.raises(ArchiveError, match="发生变化"):
        push_archive(_client(media), str(arc), chunk_size=MIN_CHUNK_SIZE,
                     progress=progress)
    assert (DEFAULT_TASK, "bundle.tar.gz.manifest.json") not in _Media.store


def test_pull_extract_bad_tar_reports_archive_error(media, tmp_path, capsys):
    """损坏/伪造的 tar 解压失败要报 ArchiveError（CLI 输出 JSON 错误），不能 traceback。"""
    bad = tmp_path / "bad.tar.gz"
    bad.write_bytes(os.urandom(300 * 1024))
    push_archive(_client(media), str(bad), chunk_size=MIN_CHUNK_SIZE)
    out = tmp_path / "out"
    rc = cli.main(["archive", "pull", "bad.tar.gz", "--url", media,
                   "--token", TOKEN, "--dest", str(out), "--extract"])
    assert rc == 1
    got = json.loads(capsys.readouterr().out)
    assert got["ok"] is False and "解压失败" in got["error"]
    assert (out / "bad.tar.gz").exists()
    assert not (out / "bad").exists()


def test_push_list_pull_against_builtin_server(tmp_path):
    """端到端：本仓自带 /api/v1/images 服务端（raw 模式）push/list/pull 全链路。"""
    async def run():
        dash = AsyncDashboard(MemoryBackend(), role="main", server_id="main",
                              token=TOKEN, bundle_root=str(tmp_path / "store"))
        srv = AsyncHTTPServer("127.0.0.1", 0, dash.api().handle)
        await srv.start()
        try:
            base = "http://127.0.0.1:%d" % srv.port_actual
            client = DashboardClient(base, TOKEN, timeout=30.0)
            arc, payload = _make_tar_gz(tmp_path)
            got = await asyncio.to_thread(
                push_archive, client, str(arc), chunk_size=MIN_CHUNK_SIZE)
            assert got["ok"] is True and got["parts"] >= 2
            listed = await asyncio.to_thread(list_archives, client)
            assert listed["ok"] is True
            names = {str(r.get("name") or r.get("filename") or "")
                     for r in listed["images"]}
            assert "bundle.tar.gz.manifest.json" in names
            assert got["manifest"]["parts"][0]["name"] in names
            out = tmp_path / "incoming"
            res = await asyncio.to_thread(
                pull_archive, client, "bundle.tar.gz", dest=str(out),
                extract=True)
            assert res["ok"] is True
            assert res["sha256"] == hashlib.sha256(arc.read_bytes()).hexdigest()
            assert (out / "bundle" / "payload.bin").read_bytes() == payload
        finally:
            await srv.close()
    asyncio.run(run())


def test_extract_rejects_path_traversal(tmp_path):
    arc = tmp_path / "evil.tar.gz"
    with tarfile.open(arc, "w:gz") as tf:
        info = tarfile.TarInfo("../escape.txt")
        info.size = 1
        tf.addfile(info, io.BytesIO(b"x"))
    target = tmp_path / "out"
    with pytest.raises(ArchiveError, match="越界路径"):
        archive_sync._safe_extract_tar(str(arc), str(target))
    assert not (tmp_path / "escape.txt").exists()


def test_extract_allows_dot_root_entry(tmp_path):
    """`tar -czf x.tar.gz -C dir .` 会带 `.` 与 `./file` 条目，不应被当成越界。"""
    src = tmp_path / "payload.bin"
    src.write_bytes(b"hello")
    arc = tmp_path / "dot-root.tar.gz"
    with tarfile.open(arc, "w:gz") as tf:
        root = tarfile.TarInfo(".")
        root.type = tarfile.DIRTYPE
        tf.addfile(root)
        tf.add(str(src), arcname="./payload.bin")

    target = tmp_path / "out"
    archive_sync._safe_extract_tar(str(arc), str(target))
    assert (target / "payload.bin").read_bytes() == b"hello"


def test_cli_archive_push_pull(media, tmp_path, capsys):
    arc, payload = _make_tar_gz(tmp_path, size=300 * 1024)
    rc = cli.main(["archive", "push", str(arc), "--url", media,
                   "--token", TOKEN, "--task", "archives",
                   "--chunk-size", str(MIN_CHUNK_SIZE)])
    assert rc == 0
    pushed = json.loads(capsys.readouterr().out)
    assert pushed["ok"] is True and pushed["archive"] == "bundle.tar.gz"

    out = tmp_path / "out"
    rc = cli.main(["archive", "pull", "bundle.tar.gz", "--url", media,
                   "--token", TOKEN, "--dest", str(out), "--extract"])
    assert rc == 0
    pulled = json.loads(capsys.readouterr().out)
    assert pulled["ok"] is True
    assert (out / "bundle" / "payload.bin").read_bytes() == payload

    rc = cli.main(["archive", "list", "--url", media, "--token", TOKEN])
    assert rc == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["ok"] is True and listed["count"] == len(_Media.store)

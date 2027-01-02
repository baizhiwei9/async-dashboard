# -*- coding: utf-8 -*-
"""数据集同步模式：gzip JSON、任务归属、防覆写、短保留与横向子 tab。"""
from __future__ import annotations

import asyncio
import gzip
import json
import time

import pytest

from async_dashboard import AsyncDashboard, Label, Panel
from async_dashboard.client import DashboardClient
from async_dashboard.dataset_sync import (
    DatasetError, decode_dataset, encode_dataset, normalize_payload,
)
from async_dashboard.http import Request
from async_dashboard.render import render_dashboard
from async_dashboard.storage import MemoryBackend


def _payload(task="balance", **kw):
    got = {
        "task": task,
        "dataset": "main",
        "data_date": "2027-01-02",
        "columns": ["item", "value"],
        "rows": [["玉米", 1], ["铜", 2]],
        "title": "平衡表",
    }
    got.update(kw)
    return got


def _dash(**kw):
    kw.setdefault("machine", "main")
    kw.setdefault("server_id", "main")
    kw.setdefault("allowed_machines",
                  ["NAS", "coze", "DoMate", "Hermes"])
    return AsyncDashboard(storage=MemoryBackend(), **kw)


def _req(method, path, *, headers=None, body=b"", query=None):
    return Request(method=method, path=path, query=query or {},
                   headers=headers or {}, body=body, remote="10.0.0.9")


def _call(api, method, path, *, headers=None, body=b"", query=None):
    return asyncio.run(api.handle(_req(method, path, headers=headers,
                                       body=body, query=query)))


# ── 序列化与校验 ─────────────────────────────────────────────

def test_roundtrip_gzip_json_and_limits():
    raw = encode_dataset(_payload(retention_days=30))
    assert raw[:2] == b"\x1f\x8b"
    got = decode_dataset(raw, "gzip")
    assert got["task"] == "balance"
    rec = normalize_payload({**_payload(), "rows": [[i, i] for i in range(2100)]})
    assert rec["row_count"] == 2100
    assert len(rec["rows"]) == 2000
    assert rec["truncated_rows"] == 100
    assert rec["display"]["tab"] == "p_physical"


@pytest.mark.parametrize("raw,bad", [
    (b"", "empty_body"),
    (b"{not-json", "bad_json"),
])
def test_decode_rejects_bad_bodies(raw, bad):
    with pytest.raises(DatasetError) as e:
        decode_dataset(raw)
    assert e.value.code == bad


def test_retention_must_be_bounded():
    with pytest.raises(DatasetError) as e:
        normalize_payload(_payload(retention_days=31))
    assert e.value.code == "invalid_retention"


# ── 防覆写 / 任务归属 ───────────────────────────────────────

def test_remote_hermes_is_accepted_and_duplicate_skipped():
    d = _dash()
    got = d.ingest_dataset(_payload(), machine="Hermes")
    assert got["ok"] and got["stored"]
    # 同一来源同一天同内容：幂等 skip，不重写
    again = d.ingest_dataset(_payload(), machine="Hermes")
    assert again["ok"] and again["skipped"] and again["reason"] == "duplicate"
    assert len(d.list_datasets(task="balance", include_rows=True)) == 1


def test_same_origin_same_day_different_content_is_refused():
    d = _dash()
    d.ingest_dataset(_payload(), machine="Hermes")
    other = _payload(rows=[["玉米", 99], ["铜", 100]])
    with pytest.raises(DatasetError) as e:
        d.ingest_dataset(other, machine="Hermes")
    assert e.value.status == 409
    assert e.value.code == "same_origin_day_conflict"
    assert d.get_dataset("balance", "main", machine="Hermes", include_rows=True)["rows"][0][1] == 1


def test_local_task_with_local_day_data_blocks_remote_overwrite():
    d = _dash()
    d.ingest_dataset(_payload(), machine="main")
    d.register_label(Label(id="p_local_tasks", title="本机任务",
                           meta={"tasks": ["balance"]}, machine="main"))
    with pytest.raises(DatasetError) as e:
        d.ingest_dataset(_payload(rows=[["玉米", 3]]), machine="Hermes")
    assert e.value.code == "local_day_exists"
    assert e.value.status == 409
    # 本机没有当天数据时可以接收远端
    d2 = _dash()
    d2.register_label(Label(id="p_local_tasks", title="本机任务",
                            meta={"tasks": ["weather"]}, machine="main"))
    ok = d2.ingest_dataset(_payload(task="weather"), machine="Hermes")
    assert ok["ok"] and not ok.get("skipped")


def test_local_task_with_only_local_panel_today_also_blocks_remote():
    d = _dash()
    d.register_label(Label(id="p_local_tasks", title="本机任务",
                           meta={"tasks": ["balance"]}, machine="main"))
    d.register_panel(Panel(
        id="balance_today", label_id="p_local_tasks", title="本机平衡表",
        kind="table", machine="main", data={"columns": ["x"], "rows": [[1]]},
        meta={"task": "balance", "data_date": "2027-01-02"},
    ))
    with pytest.raises(DatasetError) as e:
        d.ingest_dataset(_payload(), machine="Hermes")
    assert e.value.code == "local_day_exists"


def test_different_machine_same_task_day_has_own_origin():
    d = _dash()
    d.ingest_dataset(_payload(rows=[["a", 1]]), machine="Hermes")
    d.ingest_dataset(_payload(rows=[["a", 2]]), machine="NAS")
    rows = d.list_datasets(task="balance")
    assert {r["machine"] for r in rows} == {"Hermes", "NAS"}


def test_retention_purges_snapshot_and_table_panel():
    d = _dash()
    d.ingest_dataset(_payload(retention_days=1), machine="Hermes")
    assert d.panels_of("p_physical", include_expired=True)
    got = d.purge_datasets(now=time.time() + 2 * 86400)
    assert got["datasets"] == 1
    assert got["panels"] == 1
    assert d.list_datasets() == []
    assert d.panels_of("p_physical", include_expired=True) == []


# ── 机器白名单 / HTTP / gzip ────────────────────────────────

def test_http_accepts_hermes_gzip_and_returns_rows_for_analysis():
    d = _dash(token="admin")
    api = d.api()
    headers = {"x-dashboard-token": "admin",
               "x-dashboard-server": "Hermes",
               "content-encoding": "gzip"}
    raw = gzip.compress(json.dumps(_payload(), ensure_ascii=False).encode("utf-8"))
    resp = _call(api, "POST", "/api/v1/datasets", headers=headers, body=raw)
    assert resp.status == 200, resp.body

    got = _call(api, "GET", "/api/v1/datasets/balance/main",
                headers={"x-dashboard-token": "admin",
                         "x-dashboard-server": "Hermes"})
    assert got.status == 200
    body = json.loads(got.body)
    assert body["dataset"]["rows"][0] == ["玉米", 1]
    assert body["dataset"]["machine"] == "Hermes"


def test_http_machine_whitelist_rejects_unknown_machine():
    d = _dash(token="admin")
    api = d.api()
    resp = _call(api, "POST", "/api/v1/datasets",
                 headers={"x-dashboard-token": "admin",
                          "x-dashboard-server": "Evil",
                          "content-encoding": "gzip"},
                 body=gzip.compress(json.dumps(_payload()).encode("utf-8")))
    assert resp.status == 403
    assert json.loads(resp.body)["error"] == "machine_not_allowed"


def test_client_pushes_gzip_with_machine_header(monkeypatch):
    captured = {}

    class FakeResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"ok": true, "stored": true}'

    def fake_urlopen(req, timeout=0):
        captured["request"] = req
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    c = DashboardClient("https://precious.example/dash", token="secret",
                        server_id="Hermes")
    got = c.push_dataset_sync("physical_balance", [{"key": "c"}], [["x"]],
                              data_date="2027-01-02", title="平衡表")
    assert got["ok"] and got["stored"]
    req = captured["request"]
    assert req.get_header("Content-encoding") == "gzip"
    assert req.get_header("X-dashboard-server") == "Hermes"
    body = json.loads(gzip.decompress(req.data).decode("utf-8"))
    assert body["schema"] == "dataset/1"
    assert body["task"] == "physical_balance"


def test_display_defaults_to_physical_big_tab_and_three_subtabs():
    d = _dash()
    for task, title in (("balance", "平衡表"), ("weather", "天气"),
                        ("mine", "矿端")):
        p = _payload(task=task, title=title)
        p["display"] = {"title": title}
        d.ingest_dataset(p, machine="Hermes")
    html = render_dashboard(d.state("all"))
    assert "实物研究站" in html
    assert 'data-type="physical"' in html
    assert html.count('class="subtabs"') == 1
    assert "平衡表" in html and "天气" in html and "矿端" in html


def test_physical_sample_shows_three_horizontal_subtabs():
    d = _dash()
    d.register_label(Label(id="p_physical", title="实物研究站",
                           meta={"section": "physical"}, machine="Hermes"))
    html = render_dashboard(d.state("all"))
    assert "范本样 · 实物研究站" in html
    assert "平衡表" in html and "天气" in html and "矿端" in html
    assert html.count('class="subtabs"') == 1

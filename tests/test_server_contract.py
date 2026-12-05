#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""服务型看板的统一 API 契约：标准路径 + 兼容别名 + 错误信封 + 兜底转发。"""
import json
import os

import pytest

from async_dashboard import AsyncDashboard, ApiError, create_app
from async_dashboard.backends.sqlite import SqliteBackend

TESTCLIENT = pytest.importorskip("fastapi.testclient").TestClient


class FakeCenter(AsyncDashboard):
    name = "fake-center"
    version = "9.9.9"
    PROJECT = "fake"
    SCHEMA_SQL = (
        "CREATE TABLE IF NOT EXISTS fake_rows ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " domain TEXT NOT NULL,"
        " payload TEXT NOT NULL);"
    )

    def handle_ingest(self, payload, *, headers=None, remote=""):
        domain = str(payload.get("domain") or "")
        rows = payload.get("rows") or []
        if not domain:
            raise ApiError(400, "bad_request", "缺少 domain")
        for row in rows:
            self.storage.execute(
                "INSERT INTO fake_rows(domain,payload) VALUES(?,?)",
                (domain, json.dumps(row, ensure_ascii=False)))
        return {"written": len(rows), "remote": remote,
                "legacy_header": bool((headers or {}).get("x-legacy"))}

    def stats_snapshot(self):
        rows = self.storage.query("SELECT COUNT(*) AS n FROM fake_rows")
        return {"items": [{"domain": "fake", "count": rows[0]["n"]}],
                "totals": {"rows": rows[0]["n"]}}

    def health_extra(self):
        return {"project": self.PROJECT}

    def purge_now(self, days=30):
        return {"purged": days}

    def mount_routes(self, app):
        @app.get("/legacy/ping")
        async def _legacy():
            return {"ok": True, "legacy": True}


@pytest.fixture()
def center(tmp_path):
    backend = SqliteBackend(str(tmp_path / "state.db"))
    dash = FakeCenter(storage=backend, token="admin-tok", title="Fake")
    app = create_app(dash, ingest_token="ingest-tok")
    return dash, TESTCLIENT(app)


def test_project_schema_created(center):
    dash, _ = center
    rows = dash.storage.query(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='fake_rows'")
    assert rows and rows[0]["name"] == "fake_rows"


def test_health_canonical_and_alias(center):
    _, cli = center
    body = cli.get("/api/v1/health").json()
    assert body["ok"] is True
    assert body["name"] == "fake-center"
    assert body["version"] == "9.9.9"
    assert body["auth"]["required"] is True
    assert body["extra"]["project"] == "fake"
    assert body["storage"]["backend"] == "sqlite"

    resp = cli.get("/v1/health")
    assert resp.status_code == 200
    assert resp.headers.get("Deprecation") == "true"
    assert resp.json()["ok"] is True


def test_ingest_auth_and_envelopes(center):
    _, cli = center
    payload = {"domain": "d1", "rows": [{"x": 1}]}

    bad = cli.post("/api/v1/ingest", json=payload)
    assert bad.status_code == 401
    assert bad.json() == {"ok": False, "code": "unauthorized", "error": "token 不对"}

    ok = cli.post("/api/v1/ingest", json=payload,
                  headers={"Authorization": "Bearer ingest-tok"})
    assert ok.status_code == 200
    body = ok.json()
    assert body["ok"] is True and body["written"] == 1 and "ts" in body

    legacy = cli.post("/api/v1/ingest", json=payload,
                      headers={"X-Ingest-Token": "ingest-tok", "X-Legacy": "1"})
    assert legacy.status_code == 200
    assert legacy.json()["legacy_header"] is True

    # admin token 权限更大，入库同样接受（管理密钥一把跑通）
    admin = cli.post("/api/v1/ingest", json=payload,
                     headers={"X-Dashboard-Token": "admin-tok"})
    assert admin.status_code == 200
    assert admin.json()["ok"] is True


def test_ingest_aliases_deprecated(center):
    _, cli = center
    for path in ("/v1/ingest", "/v2/ingest", "/api"):
        resp = cli.post(path, json={"domain": "d2", "rows": [{"x": 2}]},
                        headers={"Bearer": "x"})
        # 上面不是合法鉴权头，确认别名也走同一鉴权
        assert resp.status_code == 401
        resp = cli.post(path, json={"domain": "d2", "rows": [{"x": 2}]},
                        headers={"Authorization": "Bearer ingest-tok"})
        assert resp.status_code == 200, path
        assert resp.headers.get("Deprecation") == "true", path
    assert cli.post("/api", json={}).status_code == 401


def test_business_error_and_bad_json(center):
    _, cli = center
    resp = cli.post("/api/v1/ingest", json={"rows": []},
                    headers={"Authorization": "Bearer ingest-tok"})
    assert resp.status_code == 400
    assert resp.json()["code"] == "bad_request"

    resp = cli.post("/api/v1/ingest", content=b"{not json",
                    headers={"Authorization": "Bearer ingest-tok",
                             "Content-Type": "application/json"})
    assert resp.status_code == 400
    assert resp.json()["code"] == "bad_request"


def test_stats_and_purge(center):
    _, cli = center
    cli.post("/api/v1/ingest", json={"domain": "d", "rows": [{"x": 1}, {"x": 2}]},
             headers={"Authorization": "Bearer ingest-tok"})
    stats = cli.get("/api/v1/stats").json()
    assert stats["ok"] is True
    assert stats["totals"] == {"rows": 2}
    assert cli.get("/v1/stats").headers.get("Deprecation") == "true"

    assert cli.post("/api/v1/purge", json={"days": 7}).status_code == 401
    resp = cli.post("/api/v1/purge", json={"days": 7},
                    headers={"X-Dashboard-Token": "admin-tok"})
    assert resp.status_code == 200
    assert resp.json()["purged"] == 7
    assert cli.post("/v1/purge", json={"days": 1}).status_code == 401


def test_no_admin_token_purge_unavailable(tmp_path):
    dash = FakeCenter(storage=SqliteBackend(str(tmp_path / "s.db")))
    cli = TESTCLIENT(create_app(dash))
    resp = cli.post("/api/v1/purge", json={"days": 1})
    assert resp.status_code == 503
    assert resp.json()["code"] == "unavailable"


def test_extra_routes_and_catch_all_forward(center):
    _, cli = center
    assert cli.get("/legacy/ping").json() == {"ok": True, "legacy": True}

    index = cli.get("/api/v1").json()
    assert "/api/v1/ingest" in index["endpoints"]

    # 老路径原样交给 DashboardAPI
    old = cli.get("/api")
    assert old.status_code == 200 and old.json()["ok"] is True

    page = cli.get("/")
    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]

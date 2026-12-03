#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""settings.py 的测试：配置到底从哪读、谁的优先级高。

重点守住三件事：
1. 一份文件（与飞书同文件）能同时给出 url/token/password；
2. 环境变量压过文件；
3. 显式指定但文件不存在 -> 报错，不静默回落。
"""
import json
import os

import pytest

from async_dashboard import settings


def _secret(path, center):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"feishu": {"webhook": "https://hook"}, "center": center},
                               ensure_ascii=False), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("ASYNC_DASHBOARD_CONFIG", "COZE_SECRETS", "APP_SECRETS_FILE",
                "ASYNC_DASHBOARD_URL", "ASYNC_DASHBOARD_TOKEN",
                "ASYNC_DASHBOARD_PASSWORD", "ASYNC_DASHBOARD_CLIENT_ID",
                "ASYNC_DASHBOARD_CLIENT_SECRET"):
        monkeypatch.delenv(var, raising=False)


def test_center_read_from_explicit_config(tmp_path, monkeypatch):
    cfg = _secret(tmp_path / "secrets.json",
                  {"url": "https://center.example", "token": "t-1",
                   "password": "p-1", "dashboard_url": "https://page.example"})
    monkeypatch.setenv("ASYNC_DASHBOARD_CONFIG", str(cfg))
    sec = settings.center()
    assert sec["url"] == "https://center.example"
    assert sec["token"] == "t-1"
    assert sec["password"] == "p-1"
    assert "feishu" not in sec                       # 只读 center 段，不串味


def test_default_path_under_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    _secret(tmp_path / ".config" / "stock-dashboard" / "secrets.json",
            {"url": "https://from-home", "token": "t-2"})
    assert settings.center()["url"] == "https://from-home"


def test_env_beats_file(tmp_path, monkeypatch):
    cfg = _secret(tmp_path / "secrets.json",
                  {"url": "https://file", "token": "file-token", "password": "file-pass"})
    monkeypatch.setenv("ASYNC_DASHBOARD_CONFIG", str(cfg))
    monkeypatch.setenv("ASYNC_DASHBOARD_TOKEN", "env-token")
    monkeypatch.setenv("DASH_INGEST_URL", "https://env")
    sec = settings.center()
    assert sec["token"] == "env-token" and sec["url"] == "https://env"
    assert sec["password"] == "file-pass"              # 没被覆盖的仍走文件


def test_explicit_missing_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("COZE_SECRETS", str(tmp_path / "nope.json"))
    with pytest.raises(settings.SettingsError):
        settings.center()


def test_no_config_is_empty(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))          # 默认路径都不存在
    assert settings.center() == {}
    assert settings.get("token", "fallback") == "fallback"


def test_describe_masks_secrets(tmp_path, monkeypatch):
    cfg = _secret(tmp_path / "secrets.json",
                  {"url": "https://center.example", "token": "very-secret"})
    monkeypatch.setenv("ASYNC_DASHBOARD_CONFIG", str(cfg))
    got = settings.describe()
    assert got["path"] == str(cfg)
    assert "center" in got["sections"]
    assert got["center"]["url"] == "https://center.example"
    assert "very-secret" not in json.dumps(got, ensure_ascii=False)
    assert got["center"]["token"] == "******"
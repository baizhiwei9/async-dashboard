#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测试隔离：任何用例都不许把运维通知发到真实飞书群。

``AsyncDashboard`` 构造时 ``feishu_webhook=None`` 会自动去读环境变量
``ASYNC_DASHBOARD_FEISHU_WEBHOOK`` 或仓外配置里的 ``feishu.webhook``。
不隔离的话，像 ``test_images.py`` 这种「第二次写同一个 tab」的用例，
会把「看板重复写入」提醒真的发到群里（2026-12-04 实际发生过：
tab charts / a.png / 标题「JSON 上传」）。

这里统一把配置指到一份空的临时文件、清掉 webhook 环境变量，
测试要测通知就走 ``notify_sink`` / 自己 monkeypatch，不碰网络。
"""
import pytest


@pytest.fixture(autouse=True)
def _no_real_notify(tmp_path_factory, monkeypatch):
    # 故意不用 tmp_path：有些用例把 tmp_path 当网页目录整个打包，
    # 多出来的 secrets.json 会混进 zip 断言里。
    cfg = tmp_path_factory.mktemp("notify-isolation") / "secrets.json"
    cfg.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("ASYNC_DASHBOARD_CONFIG", str(cfg))
    # 主站生产默认强制 SQLite + MySQL 双库；单测/本地 demo 用内存库时显式放开。
    monkeypatch.setenv("ASYNC_DASHBOARD_REQUIRE_DUAL", "0")
    monkeypatch.delenv("ASYNC_DASHBOARD_FEISHU_WEBHOOK", raising=False)
    yield

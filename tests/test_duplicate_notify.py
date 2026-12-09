#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tab key 重复写入：回告「本地已有」+ 飞书提醒（只看 key，不按标题判同）。"""
import asyncio
import io
import json
import zipfile

from async_dashboard import AsyncDashboard
from async_dashboard.http import Request
from async_dashboard.notify import FeishuNotifier
from async_dashboard.storage import MemoryBackend

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


def _zip(html="<html><body>ok</body></html>") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("index.html", html)
    return buf.getvalue()


def _req(method="GET", path="/", query=None, headers=None, body=b"",
         remote="10.0.0.9"):
    return Request(method=method, path=path, query=query or {},
                   headers=headers or {}, body=body, remote=remote)


def _call(api, **kw):
    return asyncio.run(api.handle(_req(**kw)))


AUTH = {"x-dashboard-token": "tkn", "x-dashboard-server": "nas-1"}


def _dash(tmp_path, **kw):
    sent = []
    dash = AsyncDashboard(MemoryBackend(), bundle_root=str(tmp_path), token="tkn",
                          notify_sink=sent.append, duplicate_throttle=0, **kw)
    return dash, sent


def test_second_bundle_reports_exists_and_feishu(tmp_path):
    dash, sent = _dash(tmp_path)
    api = dash.api()
    first = _call(api, method="POST", path="/api/v1/bundles/stock_daily",
                  body=_zip(), query={"title": "股票"},
                  headers={**AUTH, "content-type": "application/zip"})
    assert first.status == 200
    assert "exists" not in json.loads(first.body.decode())
    assert not sent                                # 第一次写：不提醒

    second = _call(api, method="POST", path="/api/v1/bundles/stock_daily",
                   body=_zip(), query={"title": "股票"},
                   headers={**AUTH, "content-type": "application/zip"})
    body = json.loads(second.body.decode())
    assert body["exists"] is True
    assert "本地已有该 tab key=stock_daily" in body["message"]
    assert body["notify"]["exists"] is True
    assert sent and "nas-1" in sent[0] and "stock_daily" in sent[0]
    assert "看板重复写入" in sent[0]


def test_duplicate_bundle_notify_uses_title_not_entry(tmp_path):
    """重复写入提醒写任务标题，不能把入口文件名 index.html 当标题。"""
    dash, sent = _dash(tmp_path)
    api = dash.api()
    hdr = {**AUTH, "content-type": "application/zip"}
    title = "雪球实盘 · 每日简版"
    for _ in range(2):
        got = _call(api, method="POST", path="/api/v1/bundles/p_stock",
                    body=_zip(), query={"title": title, "panel": "p_stock"},
                    headers=hdr)
        assert got.status == 200
    assert len(sent) == 1
    text = sent[0]
    assert title in text
    assert "任务：" in text and "标签 key=p_stock" in text
    assert "index.html" not in text


def test_duplicate_bundle_notify_falls_back_to_panel_title(tmp_path):
    """本次请求没带 title 时，回退到库里该窗口已有标题，仍不写 index.html。"""
    dash, sent = _dash(tmp_path)
    api = dash.api()
    hdr = {**AUTH, "content-type": "application/zip"}
    _call(api, method="POST", path="/api/v1/bundles/p_stock",
          body=_zip(), query={"title": "盘中总览", "panel": "p_stock"},
          headers=hdr)
    _call(api, method="POST", path="/api/v1/bundles/p_stock",
          body=_zip(), query={"panel": "p_stock"}, headers=hdr)
    assert len(sent) == 1
    assert "任务：盘中总览" in sent[0]
    assert "index.html" not in sent[0]


def test_second_image_reports_exists(tmp_path):
    dash, sent = _dash(tmp_path)
    api = dash.api()
    hdr = {**AUTH, "content-type": "image/png"}
    first = _call(api, method="POST", path="/api/v1/images/chart",
                  query={"name": "a.png"}, body=PNG, headers=hdr)
    assert first.status == 200
    second = _call(api, method="POST", path="/api/v1/images/chart",
                   query={"name": "a.png"}, body=PNG, headers=hdr)
    body = json.loads(second.body.decode())
    assert body["exists"] is True and "图片" in body["message"]
    assert sent and "chart" in sent[0]


def test_second_message_reports_exists(tmp_path):
    dash, sent = _dash(tmp_path)
    api = dash.api()
    payload = {"tab": {"id": "sec_stock", "title": "股票"},
               "panels": [{"id": "p1", "label_id": "sec_stock",
                           "title": "图", "kind": "image",
                           "source": "/x.png"}]}
    first = _call_raw(api, payload)
    assert first["status"] == 201 and "exists" not in first["body"]
    second = _call_raw(api, payload)
    assert second["status"] == 201 and second["body"]["exists"] is True
    assert "sec_stock" in second["body"]["message"]
    assert sent and "sec_stock" in sent[0]


def _call_raw(api, payload):
    r = _req(method="POST", path="/api/v1/messages",
             headers={**AUTH, "content-type": "application/json"},
             body=json.dumps(payload).encode())
    got = asyncio.run(api.handle(r))
    return {"status": got.status, "body": json.loads(got.body.decode())}


def test_same_title_different_keys_are_not_duplicates(tmp_path):
    """判重只看 key：标题相同、key 不同 → 两次都是新写入。"""
    dash, sent = _dash(tmp_path)
    api = dash.api()
    hdr = {**AUTH, "content-type": "application/zip"}
    one = _call(api, method="POST", path="/api/v1/bundles/stock_a",
                body=_zip(), query={"title": "股票"}, headers=hdr)
    two = _call(api, method="POST", path="/api/v1/bundles/stock_b",
                body=_zip(), query={"title": "股票"}, headers=hdr)
    assert one.status == 200 and two.status == 200
    assert "exists" not in json.loads(two.body.decode())
    assert not sent
    assert dash.bundles.info("stock_a") and dash.bundles.info("stock_b")


def test_notify_throttled_per_machine_key():
    sent = []
    n = FeishuNotifier("", sink=sent.append, throttle=600)
    first = n.notify_write(machine="nas-1", key="k1", kind="bundle")
    second = n.notify_write(machine="nas-1", key="k1", kind="bundle")
    third = n.notify_write(machine="nas-2", key="k1", kind="bundle")
    assert first["ok"] and not first.get("skipped")
    assert second.get("skipped") == "throttled"
    assert third["ok"] and not third.get("skipped")
    assert len(sent) == 2


def test_notify_daily_cap_stops_after_five():
    """同一个 key 一天最多 5 条。

    节流管的是「短时间内的重试」，日上限管的是「这台机器今天到底往这边写了
    几轮」——客户端整天反复覆盖同一个 key 时，飞书不能跟着响一整天。
    """
    sent = []
    n = FeishuNotifier("", sink=sent.append, throttle=0)
    for _ in range(8):
        n.notify_write(machine="nas-1", key="xq_brief", kind="bundle")
    assert len(sent) == 5
    got = n.notify_write(machine="nas-1", key="xq_brief", kind="bundle")
    assert got.get("skipped") == "daily_cap"


def test_notify_daily_cap_counts_per_key():
    """日上限按 (机器, key, key2, 类型) 各自算，不互相挤占。"""
    sent = []
    n = FeishuNotifier("", sink=sent.append, throttle=0, daily_cap=2)
    for _ in range(3):
        n.notify_write(machine="nas-1", key="a", kind="bundle")
        n.notify_write(machine="nas-1", key="b", kind="bundle")
    assert len(sent) == 4                     # a 两条 + b 两条


def test_notify_daily_cap_zero_means_unlimited():
    """``daily_cap <= 0`` 关掉日上限，只保留节流。"""
    sent = []
    n = FeishuNotifier("", sink=sent.append, throttle=0, daily_cap=0)
    for _ in range(10):
        n.notify_write(machine="nas-1", key="a", kind="bundle")
    assert len(sent) == 10


def test_dashboard_duplicate_daily_cap_from_env(tmp_path, monkeypatch):
    """环境变量 ASYNC_DASHBOARD_DUPLICATE_DAILY_CAP 能压住重复写入提醒。"""
    monkeypatch.setenv("ASYNC_DASHBOARD_DUPLICATE_DAILY_CAP", "1")
    dash, sent = _dash(tmp_path)
    api = dash.api()
    hdr = {**AUTH, "content-type": "image/png"}
    for _ in range(3):
        _call(api, method="POST", path="/api/v1/images/chart",
              query={"name": "a.png"}, body=PNG, headers=hdr)
    assert len(sent) == 1                     # 第一次是新写不提醒，后两次只放 1 条


def test_feishu_webhook_payload(monkeypatch):
    captured = {}

    class FakeResp:
        def read(self):
            return b'{"code":0}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=5.0):
        captured["url"] = req.full_url
        captured["body"] = json.loads(req.data.decode())
        return FakeResp()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    n = FeishuNotifier("https://open.feishu.cn/open-apis/bot/v2/hook/x")
    got = n.notify_write(machine="nas-1", key="stock_daily", kind="image",
                         title="今日走势")
    assert got["ok"] is True
    assert captured["url"].endswith("/hook/x")
    text = captured["body"]["content"]["text"]
    assert "nas-1" in text and "stock_daily" in text and "今日走势" in text
    assert captured["body"]["msg_type"] == "text"


def test_settings_reads_feishu_webhook(tmp_path, monkeypatch):
    cfg = tmp_path / "secrets.json"
    cfg.write_text(json.dumps({"feishu": {"webhook": "https://hook.example/f"},
                               "center": {"url": "https://c"}}), encoding="utf-8")
    monkeypatch.setenv("ASYNC_DASHBOARD_CONFIG", str(cfg))
    monkeypatch.delenv("ASYNC_DASHBOARD_FEISHU_WEBHOOK", raising=False)
    from async_dashboard import settings
    assert settings.feishu().get("webhook") == "https://hook.example/f"
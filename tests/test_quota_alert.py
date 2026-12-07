#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""同步配额用尽提醒：每个 (任务, 日期) 只发一条，不静默也不刷屏。

配额挡的是「当天再往主站推进去的次数」，数据本身照常落库。所以这件事既不能
静默（用户以为是卡死了），又不能每轮 sync_pending 都响一遍（60 秒一轮会把
飞书刷满）——按 (任务, 日期) 去重是这两头中间说得清的一条线。
"""
from async_dashboard import AsyncDashboard
from async_dashboard.storage import MemoryBackend


def _dash(sent, **kw):
    # throttle=0：这几条用例只验「按天去重」，不该被 600 秒节流挡掉
    kw.setdefault("duplicate_throttle", 0)
    return AsyncDashboard(MemoryBackend(), role="distributed", server_id="nas",
                          notify_sink=sent.append, **kw)


def _pending(d, domain="xq_brief", date="2026-12-07"):
    """造一条「待推」的账本记录，且当天已经成功同步过一次。

    顺序有讲究：先推一次记成已同步（ok_count=1），再推一次把状态翻回 pending
    （mark_pending 会保住 ok_count）。只 mark_synced 会让条目变 synced，
    sync_pending 直接跳过它，根本走不到配额判断。
    """
    payload = {"domain": domain, "rows": [
        {"date": date, "metric": "m", "value_num": 1}]}
    d.publish_payload(payload)
    d.ledger.mark_synced(domain, date, "main", detail="seed")
    d.publish_payload(payload)


def test_quota_alert_once_per_task_day():
    """配额用尽只响一次：同一 (任务, 日期) 反复跑 sync_pending 也只发一条。"""
    sent = []
    d = _dash(sent)
    _pending(d)
    d.sync_policy.daily_limit = 1                 # 当天已成功 1 次 → 满配

    got = d.sync_pending()
    assert got["skipped"] == "daily_limit"
    assert len(sent) == 1, "配额用尽必须出声，且只出一条"
    assert "配额用尽" in sent[0] and "xq_brief" in sent[0]

    # 再跑一轮、再直接调一次：都不能重复发
    d.sync_pending()
    d._alert_sync_quota("xq_brief", "2026-12-07", 1)
    assert len(sent) == 1


def test_quota_alert_separates_tasks_and_days():
    """不同任务、不同日期各算各的：互不挤占，也不能被别人的去重键顶掉。"""
    sent = []
    d = _dash(sent)
    d._alert_sync_quota("task_a", "2026-12-07", 2)
    d._alert_sync_quota("task_b", "2026-12-07", 2)
    d._alert_sync_quota("task_a", "2026-12-06", 2)
    assert len(sent) == 3


def test_quota_alert_clears_on_new_day():
    """跨天清账：换了自然日，同一个 (任务, 日期组合) 可以再提醒一次。"""
    sent = []
    d = _dash(sent)
    d._alert_sync_quota("task_a", "2026-12-07", 2)
    assert len(sent) == 1
    d._quota_day = "20260101"                     # 模拟进程跨天
    d._alert_sync_quota("task_a", "2026-12-07", 2)
    assert len(sent) == 2


def test_quota_alert_silent_without_notifier():
    """没配 webhook 也没有 sink：不报错、不发，但 sync_pending 的结论不变。"""
    d = AsyncDashboard(MemoryBackend(), role="distributed", server_id="nas")
    _pending(d)
    d.sync_policy.daily_limit = 1
    got = d.sync_pending()
    assert got["skipped"] == "daily_limit"
    d._alert_sync_quota("xq_brief", "2026-12-07", 1)     # 不应抛异常


def test_no_quota_alert_below_limit():
    """没到配额就别响：还有额度时仍照常推进，不误报「配额用尽」。"""
    sent = []
    d = _dash(sent)
    _pending(d)
    d.sync_policy.daily_limit = 5                 # 当天 1 次 < 5 → 还有额度
    d.sync_pending()
    assert not [s for s in sent if "配额用尽" in s]


def test_attempts_cap_does_not_look_like_quota():
    """尝试次数用尽（attempts_cap）是另一码事，不能冒充配额用尽去提醒。"""
    sent = []
    d = _dash(sent)
    _pending(d)
    d.sync_policy.filled_attempts = 1
    d.ledger.mark_failed("xq_brief", "2026-12-07", "main", error="boom")
    d.sync_policy.daily_limit = 5
    d.sync_pending()
    assert not [s for s in sent if "配额用尽" in s]
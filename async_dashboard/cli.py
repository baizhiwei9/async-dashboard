#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""命令行入口：serve / render / sync / status / settings / push / demo。

    python -m async_dashboard serve  --config dashboard.json
    python -m async_dashboard serve  --storage file:/var/lib/dash/dash.json --port 8790
    python -m async_dashboard render --storage file:/var/lib/dash/dash.json -o index.html
    python -m async_dashboard sync   --config dashboard.json
    python -m async_dashboard push   --url http://main:8790 --token x --file payload.json
    python -m async_dashboard image  push --url http://main:8790 --tab t --file a.png
    python -m async_dashboard bundle push --url http://main:8790 --tab t --file r.zip
    python -m async_dashboard archive push /path/code.tar.gz --url http://main:8790 --token x
    python -m async_dashboard settings                     # 看配置从哪读、有哪些键
    python -m async_dashboard demo   --out demo.html      # 生成一页演示看板

配置文件（JSON）字段与 ``AsyncDashboard`` 参数一致：
    {"storage": "file:/var/lib/dash/dash.json", "role": "distributed",
     "server_id": "nas", "upstream": "http://main:8790", "token": "...",
     "host": "0.0.0.0", "port": 8790, "title": "我的看板"}

敏感值（token / 口令 / 客户端密钥）不写进这份文件，也不写进仓库：
统一放仓外 ``secrets.json`` 的 ``center`` 段（默认与业务仓飞书凭据同一份），
见 ``docs/DEPLOY.md`` 与 ``settings.py``。优先级：命令行 > --config > center 段。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
from typing import Any, Dict

from . import settings
from .archive_sync import (DEFAULT_CHUNK_SIZE, DEFAULT_TASK, ArchiveError,
                           list_archives, pull_archive, push_archive,
                           resolve_archive_token)
from .client import DashboardClient
from .dashboard import AsyncDashboard
from .bundles import BundleError
from .model import Label, Message, Panel
from .storage import backend_from_spec
from .webpage import pack_webpage

CONFIG_KEYS = ("storage", "role", "server_id", "upstream", "token", "host", "port",
               "title", "sync_timeout", "machine", "client_id", "client_secret",
               "password", "image_retention_days", "panel_retention_days",
               "write_retry_after",
               "machine_tokens", "sync_mode", "allow_ingest", "pull_origins",
               "allowed_machines")


def load_config(path: str) -> Dict[str, Any]:
    if not path:
        return {}
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as f:
            got = json.load(f)
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError) as e:
        print("[async-dashboard] 配置读不了：%s" % e, file=sys.stderr)
        return {}


def build_dashboard(args) -> AsyncDashboard:
    cfg = load_config(args.config)
    for k in CONFIG_KEYS:
        v = getattr(args, k, None)
        if v not in (None, ""):
            cfg[k] = v
    # 命令行 > --config > 仓外 secrets.json 的 center 段（与飞书凭据同一份）
    try:
        sec = settings.center()
    except settings.SettingsError as e:
        print("[async-dashboard] %s" % e, file=sys.stderr)
        sec = {}
    for k, sk in (("upstream", "url"), ("token", "token"), ("password", "password"),
                  ("client_id", "client_id"), ("client_secret", "client_secret"),
                  ("image_retention_days", "image_retention_days"),
                  ("panel_retention_days", "panel_retention_days"),
                  ("write_retry_after", "write_retry_after")):
        if not cfg.get(k) and sec.get(sk):
            cfg[k] = sec[sk]
    # 按机器名的密钥只从仓外 secrets.json / 环境变量来，不进命令行历史
    try:
        got_tokens = settings.machine_tokens()
    except settings.SettingsError as e:
        print("[async-dashboard] %s" % e, file=sys.stderr)
        got_tokens = {}
    if not cfg.get("machine_tokens") and got_tokens:
        cfg["machine_tokens"] = got_tokens
    if not isinstance(cfg.get("machine_tokens"), dict):
        cfg["machine_tokens"] = {}
    # 机器名白名单：命令行 > 配置文件 > 仓外 secrets.json / 环境变量
    if not cfg.get("allowed_machines"):
        try:
            got_allowed = settings.allowed_machines()
        except settings.SettingsError as e:
            print("[async-dashboard] %s" % e, file=sys.stderr)
            got_allowed = []
        if got_allowed:
            cfg["allowed_machines"] = got_allowed
    for item in getattr(args, "machine_token", None) or []:
        name, sep, val = str(item).partition("=")
        if not sep or not name.strip() or not val.strip():
            print("[async-dashboard] --machine-token 需要 NAME=TOKEN：%s" % item,
                  file=sys.stderr)
            continue
        cfg["machine_tokens"][name.strip()] = val.strip()
    origins = getattr(args, "pull_origin", None)
    if origins:
        cfg["pull_origins"] = origins
    storage = cfg.pop("storage", "memory")
    if isinstance(storage, str):
        storage = backend_from_spec(storage)
    cfg.setdefault("role", "main")
    cfg.setdefault("host", "127.0.0.1")
    cfg.setdefault("port", 8790)
    return AsyncDashboard(storage=storage, **{k: v for k, v in cfg.items()
                                              if k in CONFIG_KEYS and k != "storage"})


def seed_demo(dash: AsyncDashboard) -> None:
    """生成一页演示：覆盖所有窗口类型 + 一个空标签的范本样。"""
    dash.write_message(Message(
        tab_id="overview", tab_title="总览", order=10,
        panels=[
            Panel(id="kpi", label_id="overview", title="核心指标", kind="html", order=1,
                  content='<div class="sample-grid">'
                          '<div class="sample-kpi"><b>样本</b><span>128</span></div>'
                          '<div class="sample-kpi"><b>命中率</b><span>64.1%</span></div>'
                          '<div class="sample-kpi"><b>状态</b><span>运行中</span></div></div>'),
            Panel(id="trend", label_id="overview", title="趋势（示例 iframe）", kind="iframe",
                  order=2, source="about:blank", height="220"),
            Panel(id="legend", label_id="overview", title="图例", kind="legend", order=3,
                  content=json.dumps([{"label": "机会", "color": "#37b26c", "value": "12"},
                                      {"label": "中性", "color": "#4a90e2", "value": "31"},
                                      {"label": "风险", "color": "#e05a5a", "value": "7"}],
                                     ensure_ascii=False)),
            Panel(id="tpl", label_id="overview", title="模板型窗口", kind="template", order=4,
                  content="<div>今日信号 <b>{{signal}}</b>，置信度 {{score}}</div>",
                  sample="<div>今日信号 <b>BUY</b>，置信度 0.83（示例）</div>"),
        ]))
    dash.write_message(Message(
        tab_id="empty_tab", tab_title="待接入标签", order=20, panels=[]))
    print("[async-dashboard] demo 已写入：overview / empty_tab")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="async-dashboard")
    p.add_argument("--config", default="", help="JSON 配置文件")
    sub = p.add_subparsers(dest="cmd")

    def add_common(sp):
        sp.add_argument("--storage", default=None,
                        help="memory | file:/path.json | sqlite:/path.db")
        sp.add_argument("--role", default=None, choices=["main", "distributed"])
        sp.add_argument("--server-id", dest="server_id", default=None)
        sp.add_argument("--upstream", default=None)
        sp.add_argument("--token", default=None)
        sp.add_argument("--title", default=None)
        sp.add_argument("--machine", default=None)
        sp.add_argument("--client-id", dest="client_id", default=None)
        sp.add_argument("--client-secret", dest="client_secret", default=None)
        sp.add_argument("--password", default=None,
                        help="看板口令（配了就要登录才能看，读接口也要 Cookie）")
        sp.add_argument("--image-retention-days", dest="image_retention_days",
                        type=int, default=None,
                        help="服务端图片保留天数（默认 28，上限 28；0=关掉自动清理）")
        sp.add_argument("--panel-retention-days", dest="panel_retention_days",
                        type=int, default=None,
                        help="服务端文字面板保留天数（默认 30；0=关掉自动清理）")
        sp.add_argument("--write-retry-after", dest="write_retry_after",
                        type=int, default=None,
                        help="写文件忙时让客户端等多少秒再来（默认 300）")
        sp.add_argument("--machine-token", dest="machine_token", action="append",
                        metavar="NAME=TOKEN", default=None,
                        help="按机器名的密钥（可重复；一般放仓外 secrets.json）")
        sp.add_argument("--sync-mode", dest="sync_mode", default=None,
                        choices=["push", "pull", "both"],
                        help="push=只推主站（默认）；pull=只按 seq 拉；both=两边都跑")
        sp.add_argument("--allow-ingest", dest="allow_ingest", action="store_true",
                        default=None,
                        help="允许本机接收 /sync（distributed 做 peer 时开）")
        sp.add_argument("--pull-origin", dest="pull_origin", action="append",
                        default=None, metavar="MACHINE",
                        help="pull 的对端 origin（可重复）")

    sp = sub.add_parser("serve", help="起 API + 看板")
    add_common(sp)
    sp.add_argument("--host", default=None)
    sp.add_argument("--port", type=int, default=None)
    sp.add_argument("--demo", action="store_true", help="先写入演示标签再起服务")
    sp.add_argument("--sync-every", dest="sync_every", type=float, default=0,
                    help="服务内置补同步间隔秒数（0=不启用）")

    sp = sub.add_parser("render", help="渲染成 HTML 文件")
    add_common(sp)
    sp.add_argument("-o", "--out", default="dashboard.html")
    sp.add_argument("--scope", default="all")
    sp.add_argument("--demo", action="store_true")

    sp = sub.add_parser("sync", help="把本机数据同步到主 Server")
    add_common(sp)

    sp = sub.add_parser("sync-worker", help="常驻补同步：扫 pending/failed 账本并重推")
    add_common(sp)
    sp.add_argument("--interval", type=float, default=60.0)
    sp.add_argument("--once", action="store_true", help="只跑一轮就退出")
    sp.add_argument("--date", default="", help="只补某一天（YYYY-MM-DD）")
    sp.add_argument("--no-images", dest="no_images", action="store_true",
                    help="这一轮只上网页和数据，图片先不推（页面优先）")
    sp.add_argument("--images-now", dest="images_now", action="store_true",
                    help="不按「页面先上」让路，页面有失败也照推图片")

    sp = sub.add_parser("status", help="查同步账本：当天到底同步到 Server 没有")
    add_common(sp)
    sp.add_argument("--date", default="")
    sp.add_argument("--domain", default="")

    sp = sub.add_parser("machines", help="列出机器名（只管理，不渲染）")
    add_common(sp)
    sp.add_argument("--date", default="")

    sp = sub.add_parser("keys", help="客户端密钥：create/list/revoke")
    add_common(sp)
    sp.add_argument("action", choices=["create", "list", "revoke"])
    sp.add_argument("--name", default="")
    sp.add_argument("--key-machine", dest="key_machine", default="")
    sp.add_argument("--new-client-id", dest="new_client_id", default="")

    sp = sub.add_parser("image", help="图片：不打包、不要求 HTML，直接推到 tab")
    add_common(sp)
    sp.add_argument("action", nargs="?", default="push",
                    choices=["push", "list", "delete", "purge"])
    sp.add_argument("--url", default="", help="服务端地址（默认 ASYNC_DASHBOARD_URL）")
    sp.add_argument("--tab", default="", help="tab 页 id")
    sp.add_argument("--file", action="append", default=[],
                    help="push 时图片路径，可重复")
    sp.add_argument("--name", default="", help="单张时覆盖服务端文件名")
    sp.add_argument("--image-title", dest="image_title", default="",
                    help="图片窗口标题（默认用文件名）")
    sp.add_argument("--panel", default="",
                    help="嵌入窗口 key（K2）：同一个 tab 下可放多个不同 K2 的窗口")

    sp = sub.add_parser("bundle", help="HTML 压缩包：tab 是 key，zip 是 value")
    add_common(sp)
    sp.add_argument("action", nargs="?", default="push",
                    choices=["push", "list", "info", "download"])
    sp.add_argument("--url", default="", help="服务端地址（默认 ASYNC_DASHBOARD_URL）")
    sp.add_argument("--tab", default="", help="tab 页 id（压缩包的 key）")
    sp.add_argument("--file", default="",
                    help="push 时为 zip / 单个 HTML / 目录；download 时为保存路径")
    sp.add_argument("--entry", default="",
                    help="入口页（默认自动找 index.html/report.html）")
    sp.add_argument("--bundle-title", dest="bundle_title", default="",
                    help="面板标题（默认用 tab 名）")
    sp.add_argument("--panel", default="",
                    help="嵌入窗口 key（K2）：同一个 tab 下可放多个不同 K2 的窗口")
    sp.add_argument("--retention-days", dest="retention_days", type=int, default=0,
                    help="保留天数：一次性 Blob 传 1（最多 7），到期自动清理；0 = 永久")
    sp.add_argument("--source", default="",
                    help="数据源：写进页面顶部那行「数据源：…」，并记进面板 meta")
    sp.add_argument("--data-date", dest="data_date", default="",
                    help="数据日期：写进页面顶部那行「数据日期：…」（如 2026-12-03）")

    sp = sub.add_parser("embed", help="嵌入式标签：K2 窗口（iframe / 内联 HTML）")
    add_common(sp)
    sp.add_argument("action", nargs="?", default="push",
                    choices=["push", "list", "get", "delete"])
    sp.add_argument("--url", default="", help="服务端地址（默认 center.url）")
    sp.add_argument("--tab", default="", help="标签页 key（K1）")
    sp.add_argument("--panel", default="", help="窗口 key（K2）")
    sp.add_argument("--src", default="", help="iframe/图片地址（http(s):// 或站内路径）")
    sp.add_argument("--html", default="", help="内联 HTML 片段")
    sp.add_argument("--kind", default="", help="iframe/html/markdown/image（默认按内容推断）")
    sp.add_argument("--embed-title", dest="embed_title", default="")
    sp.add_argument("--height", default="")

    sp = sub.add_parser("web", help="网页：拍平成自包含单 HTML 再当 blob 传")
    add_common(sp)
    sp.add_argument("action", nargs="?", default="push",
                    choices=["push", "get", "list"])
    sp.add_argument("--url", default="", help="服务端地址（默认 center.url）")
    sp.add_argument("--tab", default="", help="task_key / tab（K1）")
    sp.add_argument("--file", default="", help="push 时：zip、报告目录或单 HTML")
    sp.add_argument("--name", default="page.html", help="远端文件名（默认 page.html）")
    sp.add_argument("--web-title", dest="web_title", default="")
    sp.add_argument("--out", default="", help="get 时把读回的 HTML 存到本地")
    sp.add_argument("--check", action="store_true",
                    help="get 时顺带核对 content-type 与摘要")
    sp.add_argument("--expect-sha256", dest="expect_sha256", default="",
                    help="get 时按上传返回的 sha256 核对（宿主注入会不等，会标注）")

    sp = sub.add_parser("archive", help="压缩包大文件：自动切片上传 / 校验 / 拉回重组")
    add_common(sp)
    sp.add_argument("action", nargs="?", default="push",
                    choices=["push", "pull", "list"])
    sp.add_argument("target", nargs="?", default="",
                    help="push 的本地压缩包路径 / pull 的远端压缩包名")
    sp.add_argument("--url", default="", help="服务端地址（默认 center.url / PRECIOUS_URL）")
    sp.add_argument("--task", default=DEFAULT_TASK, help="远端 task_key（默认 archives）")
    sp.add_argument("--name", default="", help="push 时覆盖远端文件名")
    sp.add_argument("--chunk-size", dest="chunk_size", type=int,
                    default=DEFAULT_CHUNK_SIZE,
                    help="分片大小字节数（默认 8MiB；网关单请求约 16MB）")
    sp.add_argument("--dest", default=".", help="pull 保存目录")
    sp.add_argument("--extract", action="store_true",
                    help="pull 后解压 .tar/.tar.gz/.tgz")

    sp = sub.add_parser("push", help="推一条消息或一批事实行")
    sp.add_argument("--url", required=True)
    sp.add_argument("--token", default="")
    sp.add_argument("--server-id", dest="server_id", default="")
    sp.add_argument("--file", required=True, help="JSON 文件（消息或事实 payload）")
    sp.add_argument("--timeout", type=float, default=5.0)

    sp = sub.add_parser("demo", help="生成演示 HTML")
    sp.add_argument("-o", "--out", default="demo.html")

    sub.add_parser("settings", help="看配置从哪读、有哪些键（值打码）")

    sp = sub.add_parser("retry", help="客户端重试队列：list/run/clear")
    add_common(sp)
    sp.add_argument("action", nargs="?", default="list",
                    choices=["list", "run", "clear"])

    args = p.parse_args(argv)
    if not args.cmd:
        p.print_help()
        return 2

    if args.cmd == "settings":
        print(json.dumps(settings.describe(), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "retry":
        dash = build_dashboard(args)
        act = args.action or "list"
        if act == "list":
            print(json.dumps({"pending": dash.retries.list("pending"),
                              "dead": dash.retries.list("dead"),
                              "stats": dash.retries.stats()},
                             ensure_ascii=False, indent=2))
            return 0
        if act == "clear":
            print(json.dumps({"removed": dash.retries.clear()},
                             ensure_ascii=False))
            return 0
        got = dash.process_retries()
        print(json.dumps(got, ensure_ascii=False, indent=2))
        return 0 if got.get("ok") else 1

    if args.cmd == "image":
        # 与 bundle 同一套取参顺序：命令行 > center 段
        sec = settings.center() if not (args.url and args.token) else {}
        url = args.url or sec.get("url", "")
        if not url:
            print("image 需要 --url（或 center.url / ASYNC_DASHBOARD_URL）",
                  file=sys.stderr)
            return 2
        client = DashboardClient(url, args.token or sec.get("token", ""),
                                 timeout=30.0, server_id=args.server_id or "",
                                 client_id=args.client_id or sec.get("client_id", ""),
                                 client_secret=args.client_secret
                                 or sec.get("client_secret", ""))
        act = args.action or "push"
        if act == "push":
            if not args.tab or not args.file:
                print("push 需要 --tab 与 --file", file=sys.stderr)
                return 2
            files = []
            for path in args.file:
                full = os.path.expanduser(path)
                with open(full, "rb") as f:
                    data = f.read()
                files.append((args.name or os.path.basename(full), data))
            got = client.push_images_sync(args.tab, files, title=args.image_title,
                                          panel=args.panel)
            if got.get("busy"):
                dash = build_dashboard(args)
                got["retry_ids"] = [
                    dash.enqueue_retry("image", tab=args.tab,
                                       name=args.name or os.path.basename(path),
                                       file=os.path.expanduser(path),
                                       title=args.image_title,
                                       delay=got.get("retry_after")).get("id")
                    for path in args.file]
                print("服务端正在写文件，已排重试：%s" % ", ".join(
                    x for x in got["retry_ids"] if x), file=sys.stderr)
        elif act == "purge":
            got = client._request("POST", "/api/v1/images/purge", None, None)
        elif act == "list":
            # 两种服务都试：我们的 Server 走 ?tab=，媒体服务走 /api/v1/images/<task_key>
            got = client.list_images(args.tab)
        else:
            if not args.tab or not args.name:
                print("delete 需要 --tab 与 --name", file=sys.stderr)
                return 2
            got = client._request(
                "DELETE", "/api/v1/images/%s/%s" % (
                    urllib.parse.quote(args.tab, safe=""),
                    urllib.parse.quote(args.name, safe="")), None, None)
        print(json.dumps(got, ensure_ascii=False, indent=2))
        return 0 if got.get("ok") else 1

    if args.cmd == "bundle":
        sec = settings.center() if not (args.url and args.token) else {}
        url = args.url or sec.get("url", "")
        if not url:
            print("bundle 需要 --url（或 center.url / ASYNC_DASHBOARD_URL）",
                  file=sys.stderr)
            return 2
        client = DashboardClient(url, args.token or sec.get("token", ""),
                                 timeout=30.0, server_id=args.server_id or "",
                                 client_id=args.client_id or sec.get("client_id", ""),
                                 client_secret=args.client_secret
                                 or sec.get("client_secret", ""))
        act = args.action or "push"
        if act == "push":
            if not args.tab or not args.file:
                print("push 需要 --tab 与 --file", file=sys.stderr)
                return 2
            try:
                data, meta = pack_webpage(os.path.expanduser(args.file),
                                          args.entry)
            except BundleError as e:
                print("打包失败：%s" % e, file=sys.stderr)
                return 2
            print("已打包 %s（%s，%d 个文件，%d 字节，跳过 %d；入口 %s）"
                  % (args.file, meta["kind"], meta["files"], meta["bytes"],
                     meta["skipped"], meta["entry"]), file=sys.stderr)
            got = client.push_bundle_sync(args.tab, data,
                                          entry=meta["entry"],
                                          title=args.bundle_title,
                                          panel=args.panel,
                                          retention_days=args.retention_days,
                                          source=args.source,
                                          data_date=args.data_date)
            if got.get("busy"):
                dash = build_dashboard(args)
                rid = dash.enqueue_retry("bundle", tab=args.tab,
                                         file=os.path.expanduser(args.file),
                                         entry=meta["entry"],
                                         title=args.bundle_title,
                                         panel=args.panel,
                                         retention_days=args.retention_days,
                                         delay=got.get("retry_after")).get("id")
                got["retry_id"] = rid
                print("服务端正在写文件，已排重试：%s" % (rid or ""),
                      file=sys.stderr)
        elif act == "list":
            got = client._request("GET", "/api/v1/bundles", None, None)
        elif act == "info":
            got = client._request("GET", "/api/v1/bundles/%s" % args.tab, None, None)
        else:
            from urllib import request as _urlreq
            if not args.tab or not args.file:
                print("download 需要 --tab 与 --file", file=sys.stderr)
                return 2
            req = _urlreq.Request(
                url.rstrip("/") + "/api/v1/bundles/%s/download" % args.tab,
                headers=client._headers())
            try:
                with _urlreq.urlopen(req, timeout=30.0) as r, \
                        open(os.path.expanduser(args.file), "wb") as f:
                    f.write(r.read())
                got = {"ok": True, "saved": args.file}
            except Exception as e:                            # noqa: BLE001
                got = {"ok": False, "error": str(e)[:200]}
        print(json.dumps(got, ensure_ascii=False, indent=2))
        return 0 if got.get("ok") else 1

    if args.cmd == "embed":
        # 上传的第二种：K1 页里的 K2 窗口（iframe / 内联 HTML）
        sec = settings.center() if not (args.url and args.token) else {}
        url = args.url or sec.get("url", "")
        if not url:
            print("embed 需要 --url（或 center.url / ASYNC_DASHBOARD_URL）",
                  file=sys.stderr)
            return 2
        client = DashboardClient(url, args.token or sec.get("token", ""),
                                 timeout=30.0, server_id=args.server_id or "",
                                 client_id=args.client_id or sec.get("client_id", ""),
                                 client_secret=args.client_secret
                                 or sec.get("client_secret", ""))
        act = args.action or "push"
        if act == "push":
            if not args.tab or not args.panel:
                print("push 需要 --tab（K1）与 --panel（K2）", file=sys.stderr)
                return 2
            kind = args.kind or ("html" if args.html else "iframe")
            got = client.push_embed_sync(args.tab, args.panel, kind=kind,
                                         url=args.src, html=args.html,
                                         title=args.embed_title, height=args.height)
        elif act == "list":
            params = {"tab": args.tab} if args.tab else None
            got = client._request("GET", "/api/v1/embeds", params, None)
        elif act == "get":
            if not args.tab or not args.panel:
                print("get 需要 --tab 与 --panel", file=sys.stderr)
                return 2
            got = client._request("GET", "/api/v1/embeds/%s/%s" % (
                urllib.parse.quote(args.tab, safe=""),
                urllib.parse.quote(args.panel, safe="")), None, None)
        else:
            if not args.tab or not args.panel:
                print("delete 需要 --tab 与 --panel", file=sys.stderr)
                return 2
            got = client._request("DELETE", "/api/v1/embeds/%s/%s" % (
                urllib.parse.quote(args.tab, safe=""),
                urllib.parse.quote(args.panel, safe="")), None, None)
        print(json.dumps(got, ensure_ascii=False, indent=2))
        return 0 if got.get("ok") else 1

    if args.cmd == "web":
        # 网页的第二种落法：远端只存 blob 时，先在本地拍平成单 HTML 再传
        sec = settings.center() if not (args.url and args.token) else {}
        url = args.url or sec.get("url", "")
        if not url:
            print("web 需要 --url（或 center.url / ASYNC_DASHBOARD_URL）",
                  file=sys.stderr)
            return 2
        client = DashboardClient(url, args.token or sec.get("token", ""),
                                 timeout=60.0, server_id=args.server_id or "",
                                 client_id=args.client_id or sec.get("client_id", ""),
                                 client_secret=args.client_secret
                                 or sec.get("client_secret", ""))
        act = args.action or "push"
        if act == "push":
            if not args.tab or not args.file:
                print("push 需要 --tab 与 --file", file=sys.stderr)
                return 2
            got = client.push_web_sync(args.tab, path=os.path.expanduser(args.file),
                                       name=args.name, title=args.web_title)
        elif act == "get":
            if not args.tab or not args.name:
                print("get 需要 --tab 与 --name", file=sys.stderr)
                return 2
            got = client.fetch_web_sync(args.tab, args.name,
                                        expect_sha256=args.expect_sha256)
            body = got.pop("html", b"") or b""
            if got.get("ok") and args.out:
                out = os.path.expanduser(args.out)
                with open(out, "wb") as f:
                    f.write(body)
                got["saved"] = out
            if args.check:
                got["html_head"] = body[:80].decode("utf-8", "replace")
        else:
            got = client.list_images(args.tab)
            rows = [i for i in (got.get("images") or [])
                    if ".htm" in str(i.get("filename") or "").lower()
                    or "html" in str(i.get("mime") or "").lower()]
            got = {"ok": got.get("ok", True), "key": args.tab, "count": len(rows),
                   "pages": rows}
        print(json.dumps(got, ensure_ascii=False, indent=2))
        return 0 if got.get("ok") else 1

    if args.cmd == "archive":
        sec = settings.center() if not (args.url and args.token) else {}
        url = args.url or sec.get("url", "") or os.environ.get("PRECIOUS_URL", "")
        if not url:
            print("archive 需要 --url（或 center.url / PRECIOUS_URL）", file=sys.stderr)
            return 2
        token = args.token or sec.get("token", "") or resolve_archive_token(config_path=args.config)
        client = DashboardClient(url, token, timeout=120.0,
                                 server_id=args.server_id or "",
                                 client_id=args.client_id or sec.get("client_id", ""),
                                 client_secret=args.client_secret
                                 or sec.get("client_secret", ""))
        def progress(ev):
            kind = ev.get("type")
            if kind == "start":
                print("文件: %s\n大小: %d 字节  分片: %d x %d 字节\n整包 sha256: %s"
                      % (ev["archive"], ev["total_size"], ev["parts"],
                         ev["chunk_size"], ev["total_sha256"]),
                      file=sys.stderr, flush=True)
            elif kind == "part":
                print("[%d/%d] %s (%d 字节) ..." % (ev["index"], ev["total"],
                                                   ev["name"], ev["size"]),
                      file=sys.stderr, flush=True)
            elif kind == "manifest":
                print("上传清单 %s (%d 字节) ..." % (ev["name"], ev["size"]),
                      file=sys.stderr, flush=True)
            elif kind == "pull_start":
                print("下载 %s -> %s (%d 分片 / %d 字节)"
                      % (ev["archive"], ev["dest"], ev["parts"], ev["total_size"]),
                      file=sys.stderr, flush=True)
            elif kind == "pull_part":
                print("[%d/%d] %s (%d 字节) ..." % (ev["index"], ev["total"],
                                                   ev["name"], ev["size"]),
                      file=sys.stderr, flush=True)
            elif kind == "extract":
                print("解压到 %s ..." % ev["target"], file=sys.stderr, flush=True)
            elif kind == "extract_skipped":
                print(ev["reason"], file=sys.stderr, flush=True)
        act = args.action or "push"
        try:
            if act == "push":
                if not args.target:
                    print("push 需要本地压缩包路径", file=sys.stderr)
                    return 2
                got = push_archive(client, args.target, task=args.task,
                                   name=args.name, chunk_size=args.chunk_size,
                                   progress=progress)
            elif act == "pull":
                remote = args.target or args.name
                if not remote:
                    print("pull 需要远端压缩包名", file=sys.stderr)
                    return 2
                got = pull_archive(client, remote, dest=args.dest, task=args.task,
                                   extract=args.extract, progress=progress)
            else:
                got = list_archives(client, task=args.task)
        except ArchiveError as e:
            print(json.dumps({"ok": False, "error": str(e)},
                             ensure_ascii=False, indent=2))
            return 1
        print(json.dumps(got, ensure_ascii=False, indent=2))
        return 0 if got.get("ok") else 1

    if args.cmd == "push":
        with open(os.path.expanduser(args.file), encoding="utf-8") as f:
            payload = json.load(f)
        sec = settings.center() if not args.token else {}
        client = DashboardClient(args.url, args.token or sec.get("token", ""),
                                 timeout=args.timeout, server_id=args.server_id)
        if isinstance(payload, dict) and ("tab" in payload or "panels" in payload):
            got = client.push_message_sync(Message.from_dict(payload))
        else:
            got = client.publish_sync(payload)
        print(json.dumps(got, ensure_ascii=False, indent=2))
        return 0 if got.get("ok") else 1

    if args.cmd == "demo":
        dash = AsyncDashboard(storage=None)
        seed_demo(dash)
        html = dash.render("all")
        with open(os.path.expanduser(args.out), "w", encoding="utf-8") as f:
            f.write(html)
        print("[async-dashboard] 已写出 %s（%d 字节）" % (args.out, len(html.encode())))
        return 0

    dash = build_dashboard(args)
    if getattr(args, "demo", False):
        seed_demo(dash)
    if args.cmd == "render":
        html = dash.render(args.scope)
        out = os.path.expanduser(args.out)
        os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
        with open(out, "w", encoding="utf-8") as f:
            f.write(html)
        print("[async-dashboard] 已写出 %s（%d 字节）" % (out, len(html.encode())))
        return 0
    if args.cmd == "sync":
        got = dash.sync_once()
        print(json.dumps(got, ensure_ascii=False, indent=2))
        return 0 if got.get("ok") else 1
    if args.cmd == "sync-worker":
        got = dash.sync_worker(interval=args.interval, once=args.once, date=args.date,
                               images=not getattr(args, "no_images", False),
                               images_after_pages=not getattr(args, "images_now", False))
        print(json.dumps(got, ensure_ascii=False, indent=2))
        return 0 if got.get("ok") else 1
    if args.cmd == "status":
        got = dash.sync_status(date=args.date, domain=args.domain,
                               machine=getattr(args, "machine", "") or "")
        print(json.dumps(got, ensure_ascii=False, indent=2))
        return 0 if (got["all_synced"] or not got["total"]) else 1
    if args.cmd == "machines":
        got = dash.machines(getattr(args, "date", "") or "")
        print(json.dumps(got, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "keys":
        if args.action == "create":
            got = dash.keys.create(name=args.name, machine=args.key_machine,
                                   client_id=args.new_client_id)
            print(json.dumps(got, ensure_ascii=False, indent=2))
            print("[async-dashboard] secret 只显示这一次，妥善保存", file=sys.stderr)
            return 0
        if args.action == "list":
            print(json.dumps({"clients": dash.keys.list()}, ensure_ascii=False, indent=2))
            return 0
        if args.action == "revoke":
            target = args.new_client_id or args.name
            if not target:
                print("revoke 需要 --client-id", file=sys.stderr)
                return 2
            print(json.dumps({"revoked": dash.keys.revoke(target)}, ensure_ascii=False))
            return 0
    if args.cmd == "serve":
        print("[async-dashboard] %s role=%s server=%s storage=%s → http://%s:%s"
              % (dash.title, dash.role, dash.server_id,
                 getattr(dash.storage, "name", "?"), dash.host, dash.port))
        dash.serve(sync_every=getattr(args, "sync_every", 0) or 0)
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
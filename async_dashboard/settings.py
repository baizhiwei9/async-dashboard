#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""中心 / 客户端配置的唯一读取入口。

为什么不写在代码里
════════════════════════════════════════════════════════════════
看板要连的中心地址、admin token、页面口令、客户端密钥，全部是敏感值。
它们只放**仓外一个 JSON 文件**（建议 0600），和飞书凭据放同一份 ——
「能发消息的地方」和「能看页面的地方」本来就是同一台机器、同一拨人维护，
分两份文件只会漂移。

配置文件查找顺序（命中即止）
════════════════════════════════════════════════════════════════
1. ``$ASYNC_DASHBOARD_CONFIG``   —— 显式指定（推荐）
2. ``$COZE_SECRETS``             —— 与业务仓 app_secrets 共用同一份
3. ``$APP_SECRETS_FILE``         —— 历史名，等价
4. ``~/.config/stock-dashboard/secrets.json``  —— 业务仓默认写入目标（含 feishu 段）
5. ``~/.config/async-dashboard/secrets.json``  —— 纯框架部署时的默认

显式指定（1~3）但文件不存在时**直接报错**，不静默回落 —— 否则你以为读的是 A，
其实读的是 B，排查事故时最要命。

读取的段
════════════════════════════════════════════════════════════════
``center``::

    {"center": {"url": "https://dash.example.com",
                "token": "...", "password": "...",
                "dashboard_url": "https://dash.example.com:8790",
                "client_id": "...", "client_secret": "...",
                "machine_tokens": {"NAS": "...", "DockerMate": "...",
                                   "扣子": "..."}}}

``machine_tokens`` 是**按机器名发的密钥**：推数据、拉数据都用这台机器自己的
密钥。三台机器的密钥可以相同（先用着），也可以各发一把（推荐）；服务端按
「密钥命中了哪几台」判断是谁，命中多台时要求请求头 ``X-Dashboard-Server``
指明机器名 —— 所以「先共用、后拆分」不需要改服务端代码。

取值优先级：环境变量 > 文件 center 段 > 调用方默认值。

环境变量（前一个为准）
──────────────────────
    url             ASYNC_DASHBOARD_URL / ASYNC_DASHBOARD_CENTER / DASH_INGEST_URL
    token           ASYNC_DASHBOARD_TOKEN / ASYNC_DASHBOARD_CENTER_TOKEN / DASH_INGEST_TOKEN
    password        ASYNC_DASHBOARD_PASSWORD
    image_retention_days  ASYNC_DASHBOARD_IMAGE_RETENTION_DAYS（服务端图片保留天数，默认 28、上限 28）
    panel_retention_days  ASYNC_DASHBOARD_PANEL_RETENTION_DAYS（服务端文字面板保留天数，默认 30，0=关掉）
    write_retry_after     ASYNC_DASHBOARD_WRITE_RETRY_AFTER（写文件忙时让客户端等多少秒，默认 300）
    client_id       ASYNC_DASHBOARD_CLIENT_ID
    client_secret   ASYNC_DASHBOARD_CLIENT_SECRET
    dashboard_url   ASYNC_DASHBOARD_DASHBOARD_URL
    machine_tokens  ASYNC_DASHBOARD_MACHINE_TOKENS（JSON 对象，如
                    {"NAS":"...","DockerMate":"...","扣子":"..."}，坏 JSON 直接报错）

命令行
════════════════════════════════════════════════════════════════
    python -m async_dashboard settings     # 从哪读、有哪些键（值一律打码）
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, List

CONFIG_ENV = "ASYNC_DASHBOARD_CONFIG"
SECTION = "center"

_DEFAULT_PATHS = ("~/.config/stock-dashboard/secrets.json",
                  "~/.config/async-dashboard/secrets.json")

_ENV_KEYS = {
    "url": ("ASYNC_DASHBOARD_URL", "ASYNC_DASHBOARD_CENTER", "DASH_INGEST_URL"),
    "token": ("ASYNC_DASHBOARD_TOKEN", "ASYNC_DASHBOARD_CENTER_TOKEN",
              "DASH_INGEST_TOKEN"),
    "password": ("ASYNC_DASHBOARD_PASSWORD",),
    "client_id": ("ASYNC_DASHBOARD_CLIENT_ID",),
    "client_secret": ("ASYNC_DASHBOARD_CLIENT_SECRET",),
    "dashboard_url": ("ASYNC_DASHBOARD_DASHBOARD_URL",),
    "image_retention_days": ("ASYNC_DASHBOARD_IMAGE_RETENTION_DAYS",),
    "panel_retention_days": ("ASYNC_DASHBOARD_PANEL_RETENTION_DAYS",),
    "write_retry_after": ("ASYNC_DASHBOARD_WRITE_RETRY_AFTER",),
}


class SettingsError(RuntimeError):
    """配置文件读不了（显式指定但不存在 / JSON 坏了）。报错里不带任何值。"""


def config_path(explicit: str = "") -> str:
    """定位配置文件；显式指定时缺失直接报错，默认路径只是「命不命中」。"""
    if explicit:
        p = os.path.abspath(os.path.expanduser(explicit))
        if not os.path.isfile(p):
            raise SettingsError("配置文件不存在：%s（显式指定）" % p)
        return p
    for var in (CONFIG_ENV, "COZE_SECRETS", "APP_SECRETS_FILE"):
        raw = (os.environ.get(var) or "").strip()
        if not raw:
            continue
        p = os.path.abspath(os.path.expanduser(raw))
        if not os.path.isfile(p):
            raise SettingsError("配置文件不存在：%s（来自 %s，不回落）" % (p, var))
        return p
    for cand in _DEFAULT_PATHS:
        p = os.path.expanduser(cand)
        if os.path.isfile(p):
            return p
    return ""


def load(path: str = "") -> Dict[str, Any]:
    """读整份配置；没有配置文件返回 {}，坏 JSON 抛 SettingsError。"""
    p = config_path(path)
    if not p:
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            got = json.load(f)
    except (OSError, ValueError) as e:
        raise SettingsError("配置文件读不了：%s（%s）" % (p, e)) from None
    return got if isinstance(got, dict) else {}


def center(path: str = "") -> Dict[str, str]:
    """center 段 + 环境变量覆盖，返回 {url, token, password, ...}（只含非空值）。"""
    data = load(path)
    raw = data.get(SECTION)
    out: Dict[str, str] = {}
    if isinstance(raw, dict):
        out = {k: str(v).strip() for k, v in raw.items()
               if isinstance(v, (str, int, float)) and str(v).strip()}
    for key, names in _ENV_KEYS.items():
        for name in names:
            val = (os.environ.get(name) or "").strip()
            if val:
                out[key] = val
                break
    return out


def feishu(path: str = "") -> Dict[str, str]:
    """``feishu`` 段（和 center 同一份文件）；用于重复写入提醒等运维通知。"""
    data = load(path)
    raw = data.get("feishu")
    out: Dict[str, str] = {}
    if isinstance(raw, dict):
        out = {k: str(v).strip() for k, v in raw.items()
               if isinstance(v, (str, int, float)) and str(v).strip()}
    webhook = (os.environ.get("ASYNC_DASHBOARD_FEISHU_WEBHOOK") or "").strip()
    if webhook:
        out["webhook"] = webhook
    return out


_MACHINE_TOKENS_ENV = "ASYNC_DASHBOARD_MACHINE_TOKENS"


def normalize_machine_tokens(raw: Any) -> Dict[str, str]:
    """把机器密钥归一成 ``{机器名: 密钥}``；空值 / ``enabled=False`` 丢掉。

    文件里允许两种写法，省得运维纠结：

        "machine_tokens": {"NAS": "tok-1", "DockerMate": {"token": "tok-2"}}

    两边（服务端 dashboard、API、CLI）都用这一个函数，避免「文件能读、代码
    不认」的漂移。
    """
    out: Dict[str, str] = {}
    if not isinstance(raw, dict):
        return out
    for name, val in raw.items():
        key = str(name or "").strip()
        if not key:
            continue
        if isinstance(val, dict):
            if val.get("enabled", True) is False:
                continue
            token = str(val.get("token") or "").strip()
        elif isinstance(val, (str, int, float)):
            token = str(val).strip()
        else:
            token = ""
        if token:
            out[key] = token
    return out


def machine_tokens(path: str = "") -> Dict[str, str]:
    """按机器名取密钥：``center.machine_tokens``（兼容 ``center.machines``）。

    环境变量 ``ASYNC_DASHBOARD_MACHINE_TOKENS`` 是 JSON 对象，同名机器覆盖
    文件里的值；写坏了直接抛 :class:`SettingsError`，不静默当没配 —— 否则
    你以为「所有机器都能推」，实际全被 401 挡住。
    """
    data = load(path)
    raw = data.get(SECTION)
    if isinstance(raw, dict):
        raw = raw.get("machine_tokens", raw.get("machines"))
    out = normalize_machine_tokens(raw)
    env = (os.environ.get(_MACHINE_TOKENS_ENV) or "").strip()
    if env:
        try:
            got = json.loads(env)
        except ValueError as e:
            raise SettingsError("%s 不是合法 JSON：%s" % (_MACHINE_TOKENS_ENV, e)) from None
        if not isinstance(got, dict):
            raise SettingsError("%s 必须是 {\"机器名\": \"密钥\"} 对象"
                                % _MACHINE_TOKENS_ENV)
        out.update(normalize_machine_tokens(got))
    return out


_ALLOWED_MACHINES_ENV = "ASYNC_DASHBOARD_ALLOWED_MACHINES"


def normalize_allowed_machines(raw: Any) -> List[str]:
    """机器名白名单：去空白、去重、保留配置里的原始大小写。

    接受 ``["NAS", "coze", "domate"]`` 或 ``"NAS,coze,domate"``。
    空列表 = 不限制（老部署行为不变）。
    """
    out: List[str] = []
    seen = set()
    items = raw
    if isinstance(raw, str):
        items = [x for x in re.split(r"[,，\s]+", raw) if x]
    if not isinstance(items, (list, tuple)):
        return out
    for it in items:
        name = str(it or "").strip()
        if not name:
            continue
        low = name.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append(name)
    return out


def canon_machine(name: Any, allowed: Any) -> str:
    """把机器名对齐到白名单里的写法（大小写不敏感）。

    返回 ``""`` 表示不在白名单；白名单为空时原样返回（不限制）。
    """
    got = str(name or "").strip()
    names = normalize_allowed_machines(allowed)
    if not got:
        return ""
    if not names:
        return got
    low = got.lower()
    for n in names:
        if n.lower() == low:
            return n
    return ""


def allowed_machines(path: str = "") -> List[str]:
    """允许出现在看板上的机器名（``center.allowed_machines`` / 环境变量）。

    环境变量 ``ASYNC_DASHBOARD_ALLOWED_MACHINES`` 用逗号分隔（也接受 JSON 数组），
    覆盖文件里的值。没配就是空列表 —— 旧部署不受影响。
    """
    data = load(path)
    raw = data.get(SECTION)
    got: Any = []
    if isinstance(raw, dict):
        got = raw.get("allowed_machines", [])
    env = (os.environ.get(_ALLOWED_MACHINES_ENV) or "").strip()
    if env:
        try:
            parsed = json.loads(env)
        except ValueError:
            parsed = env
        got = parsed
    return normalize_allowed_machines(got)

def get(key: str, default: str = "", path: str = "") -> str:
    return center(path).get(key, default)


def describe(path: str = "") -> Dict[str, Any]:
    """给 CLI / 部署文档看的摘要：路径、来源、哪些键有值（值一律打码）。"""
    try:
        p = config_path(path)
        data = load(path)
        sec = center(path)
        machines = sorted(machine_tokens(path).keys())
        err = ""
    except SettingsError as e:
        return {"path": "", "error": str(e), "keys": [], "center": {},
                "machine_tokens": []}
    raw_keys = sorted(data.keys()) if isinstance(data, dict) else []
    shown = {}
    for k, v in sorted(sec.items()):
        if k in ("url", "dashboard_url"):
            shown[k] = v
        else:
            shown[k] = ("*" * 6) if v else ""
    env = [v for names in _ENV_KEYS.values() for v in names
           if os.environ.get(v)]
    if os.environ.get(_MACHINE_TOKENS_ENV):
        env.append(_MACHINE_TOKENS_ENV)
    return {"path": p, "sections": raw_keys, "center": shown,
            "machine_tokens": machines, "env": env, "error": err}
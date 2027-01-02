#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Async Dashboard —— 异步看板框架。

一句话：**别人往这儿推一条消息（tab + 子窗口），看板就多一页。**

框架只提供五件事：

1. 消息模型 ``Message``：一个 tab 页 + 若干窗口（iframe / 图片 / 图例 / HTML / 模板样例 / XML）；
2. 读写 API：分布式节点读、写两套接口，主 Server 汇总；
3. 多进程读写锁 ``RWLock``：读并发、写互斥；
4. 可插拔存储协议 ``StorageBackend``：默认内存，**不内置数据库**；
5. 渲染器：标签页 + 窗口 + 范本样占位。

子类（stock-dashboard / precious-task）只需要选存储、覆盖 ``collect()``。
"""
from .dashboard import AsyncDashboard
from .backends.dual import DualBackend, DualBackendError
from .errors import ApiError
from .mirror import MirrorSqliteBackend, StateMirror, restore_state_db
from .model import Fact, Label, Message, Panel
from .server import create_app
from .storage import MemoryBackend, FileBackend, StorageBackend, backend_from_spec
from .client import DashboardClient
from .lock import RWLock

__version__ = "1.0.0"
__all__ = [
    "AsyncDashboard", "Label", "Panel", "Fact", "Message",
    "StorageBackend", "MemoryBackend", "FileBackend", "backend_from_spec",
    "DualBackend", "DualBackendError",
    "DashboardClient", "RWLock", "ApiError", "create_app",
    "MirrorSqliteBackend", "StateMirror", "restore_state_db", "__version__",
]

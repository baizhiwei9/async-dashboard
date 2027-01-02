# SQLite + MySQL 双库（DualBackend）

## 要解决的问题

只想「以后能换 MySQL」不够：切库时旧数据只在 SQLite、MySQL 是空的，
或者两个库已经开始漂移，主库切哪边都可能丢一段。`DualBackend` 的做法是
从现在开始：

- 所有 `put` / `delete` **同时写两个库**；
- `get` 先读当前主库，缺 key 时从另一个库补；
- `list` 合并两边（同 key 主库优先），`revision` 取两边最大值；
- 主库可以随时切换（配置 `primary` 后重启；运行期可调用 `switch_primary()`）。
- 两个库的 **表结构必须一致**：启动时逐项比对 `docs`、`meta` 的列名、列顺序、
  类型族（TEXT/VARCHAR/LONGTEXT 归为 text）、主键、可空性；不一致直接拒绝启动。

## 启动硬检查

`DualBackend.__init__` 不只是建连接，而是对每个后端做一次真实探测：

```text
revision()  →  put(probe)  →  get(probe)  →  list(probe)
            →  校验读回一致、list 非空、revision 递增
            →  delete(probe)
```

任何一步失败都会抛 `DualBackendError`。`AsyncDashboard` 构造时还会再调用
存储的 `verify()` 钩子；因此挂上双库的看板 **起不来**，不会带着「随时可切」
但实际缺一半存储的状态启动。MySQL 驱动缺失、DSN 错误、连不上、DDL 建不出，
都会在这个阶段失败。

### 主站必须双库

`role=main` 的主站默认**强制** `DualBackend`：如果启动时存储不是 SQLite +
MySQL 双库，直接抛 `DualBackendError`，不会降级到单库。`role=distributed`
的客户端和测试/一次性本地预览可以用单库；后者要显式设
`ASYNC_DASHBOARD_REQUIRE_DUAL=0`。

## 配置

```bash
ASYNC_DASHBOARD_STATE='dual:{"primary":"sqlite","sqlite":"sqlite:/var/lib/dash/precious.db","mysql":"mysql://app:pw@127.0.0.1:3306/precious?charset=utf8mb4"}'
```

可选项：

| 键 | 默认 | 含义 |
|---|---|---|
| `primary` | `sqlite` | 读取优先的主库：`sqlite` 或 `mysql` |
| `bootstrap` | `false` | 启动时把主库 `docs` 全量补到另一库 |

首次接入建议：

```bash
# 1. 先让两边都有且主库是当前数据的 SQLite
ASYNC_DASHBOARD_STATE='dual:{"primary":"sqlite",...,"bootstrap":true}' \
  python -m async_dashboard serve

# 2. 观察 MySQL 已经补齐；以后把 primary 改成 mysql 再启动
ASYNC_DASHBOARD_STATE='dual:{"primary":"mysql",...}' \
  python -m async_dashboard serve
```

`bootstrap` 只同步 `docs`（标签/窗口/事实/数据集等，即框架展示层数据），
不复制项目自定义表；项目表需要按项目自己的迁移逻辑处理。

MySQL 驱动：`pip install 'async-dashboard[mysql]'`。

## 失败语义

- **写失败**：先按主库顺序写；任何一边抛错，已写过的库会尽力恢复到写前值，
  然后抛 `DualBackendError`。跨库没有分布式事务，回滚本身也失败时状态仍可能
  漂移；此时应在日志/健康检查里排查，而不是继续切换主库。
- **读失败**：`get` 在主库读不到或抛错时继续尝试另一个库；`list` 合并两边。
- **健康检查**：`storage.health()` 返回 `backend:"dual"`、`primary`、`verified`
  和两个子后端各自的 health，便于看哪一边掉线。
- **启动**：验证不过就不允许构造 `AsyncDashboard`。

## 运行期切换

```python
dash.storage.switch_primary("mysql")
dash.storage.primary_name   # "mysql"
```

运行期切换只在当前进程生效；要重启后仍然以 MySQL 为主，把配置里的
`primary` 改成 `mysql`。切换前建议先看 `storage.health()`，并确认两边
`revision`/数据没有异常。

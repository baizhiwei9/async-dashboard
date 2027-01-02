# 数据集同步模式（dataset sync）

这是**数据同步**，不是网页包同步：客户端把本机落盘的表格序列化成
`gzip(JSON)`，POST 给主站；主站解压、校验、落「展示层」数据库，再直接
渲染成结构化 `table` 窗口。网页包（HTML）同步继续走
`/api/v1/bundles`，两条通道互不混用。

## 为什么要有这一层

网页包同步只保存渲染结果，主站拿不到行列，做不了后续的数据分析。数据集
同步把**列 + 行 + 元数据**一起送过来，主站可以：

- 用 `/api/v1/datasets` 读取结构化数据做分析；
- 直接展示成 `table` 窗口；
- 按任务名、数据日做防覆写；
- 展示层只保留 7 天（默认）到 30 天（最长），原始 SQLite 仍留在客户端。

## 传输格式

```json
{
  "schema": "dataset/1",
  "task": "physical_balance",
  "dataset": "main",
  "data_date": "2027-01-02",
  "columns": [
    {"key": "commodity", "title": "品种"},
    {"key": "ending_stocks", "title": "期末库存"}
  ],
  "rows": [["玉米", 281.36], ["铜", "—"]],
  "title": "平衡表",
  "caption": "USDA WASDE-678 · 2026/27",
  "note": "市场年与自然年不折算",
  "source": "standalone/physical_research",
  "retention_days": 7,
  "meta": {"check_date": "2027-01-02"},
  "display": {
    "enabled": true,
    "tab": "p_physical",
    "tab_title": "实物研究站",
    "section": "physical",
    "panel": "balance",
    "title": "平衡表",
    "tab_order": 80,
    "panel_order": 100
  }
}
```

- 客户端发 `Content-Encoding: gzip` 的 body（或明文 JSON 也可以）。
- 表结构沿用 table 窗口：最多 2000 行、64 列，超出部分留
  `truncated_rows` / `truncated_cols` 计数。
- `task` 是防覆写的任务键；`dataset` 是表名。**同一个任务同一天只收一包**。
  平衡表 / 天气 / 矿端应使用不同 task（例如 `physical_balance`、
  `physical_weather`、`physical_mine`）。
- `data_date` 必须是 `YYYY-MM-DD`；`retention_days` 默认 7，最长 30。

## 防覆写 / 任务归属

落盘前按 **task + data_date** 检查，规则与用户口径一致：

| 接收端的情况 | 结果 |
|---|---|
| 本机没有这个任务；或本机没有这个任务当天的数据；或数据不是本机写的 | 接收 |
| 本机声明了这个任务，当天没有本机数据 | 接收 |
| 本机声明了这个任务，且本机当天已有数据 | **409 `local_day_exists`**，不写 |
| 同一来源机器、同一任务、同一天，内容 sha 相同 | 幂等 skip（200） |
| 同一来源机器、同一任务、同一天，内容不同 | **409 `same_origin_day_conflict`** |
| 不同机器写同一任务同一天 | 各自按 origin 保存，互不覆盖 |

「本机」指接收端。默认通过 `labels.meta.tasks` 判断本机当前声明的任务；
本机当天是否有数据，默认查两处：展示层里 `machine == 本机` 的 dataset
快照，以及本机窗口的 `meta.task` + `meta.date`（或 `data_date`/`data_time`）。
若只存了原始任务库、没进展示层，可在子类覆写 `dataset_local_day()` 去查
自己的库（签名不变）。

## HTTP 接口

```text
POST /api/v1/datasets            接收 gzip JSON 或明文 JSON
GET  /api/v1/datasets            列出快照（?task=&dataset=&machine=&date=&include_rows=1）
GET  /api/v1/datasets/<task>/<dataset>
                                 取最新一份（?machine=&date=&include_rows=1）
POST /api/v1/datasets/purge      手动清过期快照（admin token）
```

POST 需要写权限；GET 需要读权限。机器名沿用 `allowed_machines` 白名单
（部署里通常是 `NAS`、`coze`、`DoMate`、`Hermes` 四台）。

## 展示

数据集默认落到一个大 tab：

- 顶层大类：`physical`，标题「实物研究站」
- K1 标签：`p_physical` / 「实物研究站」
- K2 子 tab：每个 `panel` 一张表（`meta.subtab=true`）

因此三个 task 分别推「平衡表 / 天气 / 矿端」时，会显示成「实物研究站」
大 tab 下的三个横向子 tab，而不是三张纵向堆叠的长页。

没有窗口时，`physical` 大类有专属「范本样」，也按平衡表 / 天气 / 矿端
三个横向子 tab 展示。

## 客户端

```python
from async_dashboard.client import DashboardClient

c = DashboardClient("https://precious.coze.site/dash", token="<机器密钥>",
                    server_id="Hermes")
c.push_dataset_sync(
    "physical_balance",
    columns=[{"key": "commodity", "title": "品种"}],
    rows=[["玉米"]],
    data_date="2027-01-02",
    title="平衡表",
    source="standalone/physical_research",
    display={"panel": "balance", "title": "平衡表"},
)
got = c.fetch_datasets_sync(task="physical_balance", include_rows=True)
```

服务端用标准库 HTTP 与 FastAPI 壳时，新接口都会经 `DashboardAPI` 处理；
不需要额外的路由改动。

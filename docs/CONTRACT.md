# Async Dashboard 契约 v1

这份文件是**框架对子类与任务方的唯一约定**。看完这一份就能接入，不需要读
`dashboard.py` / `api.py` 的实现。

## 一、框架边界

```
框架（async-dashboard）
├── 消息模型       Message = 一个 tab + 若干窗口
├── 读写 API       分布式读 / 写两套接口
├── 主/分布式角色  主 Server 全量；分布式只看本机
├── 多进程读写锁   读并发、写互斥
├── 存储协议       put / get / list / delete（默认内存，不内置数据库）
└── 渲染器         标签页 + 窗口 + 范本样
```

**框架不存业务数据**。任务方的指标、行情、报告仍然留在自己的库/文件里；
推给 Dashboard 的只是「要显示什么」（iframe 地址、图片地址、图例、HTML/模板）。

## 二、一条消息

```json
{
  "tab": {"id": "overview", "title": "总览", "order": 10,
          "visibility": "public", "template": "<div>范本样 {{signal}}</div>"},
  "mode": "upsert",
  "panels": [
    {"id": "trend", "title": "趋势", "kind": "iframe", "source": "/reports/trend.html",
     "height": "420px", "order": 1},
    {"id": "equity", "title": "净值", "kind": "image", "source": "/files/equity.png"},
    {"id": "legend", "title": "图例", "kind": "legend",
     "content": "[{\"label\":\"机会\",\"color\":\"#37b26c\",\"value\":12}]"},
    {"id": "note", "title": "说明", "kind": "html", "content": "<b>任意 HTML</b>"},
    {"id": "tpl", "title": "模板", "kind": "template",
     "content": "信号 {{signal}}，置信度 {{score}}",
     "sample": "信号 <b>BUY</b>，置信度 0.83（样例）",
     "data": {"signal": "HOLD", "score": 0.51}},
    {"id": "xml", "title": "XML 窗口", "kind": "xml",
     "content": "<panel><embed type=\"iframe\" src=\"https://a/b.html\"/></panel>"}
  ]
}
```

### 窗口类型

| kind | 内容字段 | 说明 |
|---|---|---|
| `html` | `content` | 内联 HTML，视为可信内容（服务端自己写入） |
| `markdown` | `content` | 简易 Markdown |
| `iframe` | `source` | 嵌入页面；`width` / `height` 可选 |
| `image` | `source` | 图片地址 |
| `legend` | `content` 或 `data` | JSON 列表 / `{"items":[...]}` |
| `xml` | `content` | `<panel><embed type="iframe" src="..."/></panel>` 或 `<legend><item .../></legend>` |
| `template` | `content` + `data` + `sample` | 占位符 `{{key}}` / `${key}`；没数据时顶部展示 `sample` |
| `table` | `data.columns` + `data.rows` | 只排版：列 `{key,title,align}`，行 dict / 数组；`align` ∈ left/right/center。**落库上限 2000 行 / 64 列**，超出显示「还有 N 行未显示」 |
| `metrics` | `data.items` + `data.cols` | 指标卡：`items[{label,value,unit,tone,hint}]`，`cols` 1–8。**上限 200 项**，超出显示「还有 N 项未显示」 |

### 三种写入模式

| mode | 行为 |
|---|---|
| `replace` | tab 下窗口以本条为准，旧窗口清空 |
| `append` | 往 tab 底下继续堆（同 id 覆盖） |
| `upsert`（默认） | 按 id 合并，本条没提到的窗口保留 |

## 三、子类接口

```python
from async_dashboard import AsyncDashboard, Label, Panel

class MyDashboard(AsyncDashboard):
    def collect(self):
        """启动/首次读取时调用：把本机标签与窗口注册进来。"""
        self.register_label(Label(id="overview", title="总览", order=10))
        self.add_panel("overview", id="trend", kind="iframe",
                       source="/reports/trend.html")
```

| 成员 | 用途 |
|---|---|
| `collect()` | 子类钩子：注册标签与窗口 |
| `register_label(label)` | 注册/更新标签；`server_id=""` 表示全局标签 |
| `register_panel(panel)` / `add_panel(tab, id=, kind=, ...)` | 注册/更新窗口 |
| `write_message(msg)` | 写一条消息（三种模式） |
| `publish_payload(payload)` | 写事实行，兼容 PR237 的 `{domain, source, rows}` |
| `tabs(scope)` / `tab(id)` / `state(scope)` | 读 |
| `sync_once()` | 分布式把本机整包同步到主 Server |
| `ingest_sync(payload, server)` | 主 Server 接收同步并落库 |
| `render(scope)` / `serve()` | 渲染 / 起服务 |

## 四、API

读接口（分布式节点读主 Server 也走这一套）：

```
GET /api/v1/health
GET /api/v1/state?scope=all|<server>
GET /api/v1/tabs
GET /api/v1/tabs/<id>
GET /api/v1/panels?tab=<id>
GET /api/v1/facts?domain=&since=&limit=
GET /api/v1/datasets?task=&dataset=&machine=&date=&include_rows=1
GET /api/v1/datasets/<task>/<dataset>
GET /api/v1/events?since=<rev>&timeout=25
GET /
```

写接口：

```
POST /api/v1/messages
POST /api/v1/tabs
POST /api/v1/panels
POST /api/v1/publish
POST /api/v1/datasets       # gzip(JSON) 数据集同步，落展示层
POST /api/v1/sync          # allow_ingest=true 的节点都能收
POST /api/v1/servers
GET  /api/v1/drain?server=&since=
GET  /api/v1/changes?origin=&since=<seq>&limit=500
```

鉴权：`X-Dashboard-Token`（旧字段 `X-Ingest-Token` 仍兼容），也可以是
`center.machine_tokens` 里按机器名配的密钥（见第十节）。
**未配置任何 token / 机器密钥时只允许本机回环地址写入**，避免裸奔在公网；
配了机器密钥后，远程读接口也要带密钥。

## 五、主 Server 与分布式 Server

| | 主 | 分布式 |
|---|---|---|
| 构造 | `role="main"` | `role="distributed"` |
| 展示 | 全量 | 只本机（`scope` 强制） |
| 接收 sync | 是 | 否（403） |
| 写后转发 | 不转发 | `upstream` 存在时转发 |
| 读主数据 | 本地 | `DashboardClient(upstream).state()` |

同步语义与 PR237 一致：

- 转发失败只返回 `{"ok": false, "error": ...}`，**不影响本地任务**；
- 默认超时 5 秒；
- 幂等键：事实行 `(date, domain, entity, metric)`，重发覆盖；
- 只推 `quality=ok` 由调用方决定（框架原样接收，不替任务过滤）。

## 六、同步账本与分布式 Task

### 为什么有账本

看板读库，库由不同 Task 分别写。**写成功 ≠ 已同步到主 Server**。所以每次写入先落
一条状态，再按状态补推：

```
pending →（推送成功）→ synced
   └──（失败/超时）→ failed →（下一轮 worker）→ synced
```

### 账本字段（命名空间 `sync_state`）

| 字段 | 说明 |
|---|---|
| `server` | 哪台机器写的 |
| `domain` | 哪个任务 |
| `date` | 哪一天 |
| `target` | 推到哪儿（`main` 或额外目标名） |
| `status` | `pending` / `synced` / `failed` / `skipped` |
| `synced` | **当天这组数据是否已同步到 Server**（布尔） |
| `rows` | 本次涉及行数 |
| `attempts` | 已尝试次数 |
| `last_error` | 最后一次失败原因 |
| `synced_at` | 成功时间 |

`SqliteBackend` 额外建同名视图，可直接 SQL：

```sql
SELECT date, domain, synced FROM sync_state WHERE synced = 0;
```

### 分布式 Task 封装

```python
with dash.task("clearance_cycle", date="2026-12-03") as t:
    t.publish({"domain": "clearance_cycle", "rows": rows})  # 本地写 + pending
    t.sync()                                                # 推主 Server
    st = t.status()      # {"total":.., "synced":.., "pending":.., "all_synced":..}
```

- `publish(..., auto_sync=False)`：只写本地 + 记 pending；
- `sync()`：推本任务当天 pending/failed；
- `status()`：查当天是否同步；
- 失败保持 pending/failed，不伪造成功，由 worker 重试。

### 补推与查询

```bash
python -m async_dashboard status --date 2026-12-03
python -m async_dashboard sync-worker --interval 60
python -m async_dashboard serve --sync-every 60
```

API：`GET /api/v1/sync?date=&domain=&status=`、`POST /api/v1/sync/retry`。
主 Server 在 `ingest_sync` 收到某节点数据后，会把该节点对应账本标成 `synced`。

## 七、存储协议

```python
class StorageBackend:
    def put(self, ns, key, doc): ...
    def get(self, ns, key): ...
    def list(self, ns, prefix=""): ...
    def delete(self, ns, key): ...
    def revision(self) -> int: ...          # 可选
    def wait(self, since, timeout) -> int:  # 可选
```

内置：`MemoryBackend`（默认）、`FileBackend`（JSON 快照 + 跨进程锁）、
`backends.sqlite.SqliteBackend`（可选）。**框架不创建数据库**，用哪种由子类决定。

命名空间约定：`labels` / `panels` / `facts` / `servers` / `sync_state`。

## 八、多进程读写锁

```python
from async_dashboard import RWLock
lock = RWLock("/var/lib/dash/state.lock")
with lock.read():  ...
with lock.write(): ...
```

- 读锁共享，多进程可同时持有；
- 写锁独占，写写/读写互斥；
- 同线程可嵌套；**读内升级写会抛 `RuntimeError`**（避免 `flock` 死锁）。

## 九、范本样

- 标签没有窗口 → 顶部展示范本样（`tab.template` 优先，其次该大类的内置样例）；
- 内置样例按大类区分：`factor`（因子）、`physical`（实物研究站）有专属样例，
  其余大类回退到通用样例；
- `template` 窗口没有 `data` → 顶部展示 `sample`；
- `iframe` 缺 `src`、图片缺地址、图例为空 → 展示样例并写明缺什么。

目的是让新接入的任务先看到「应该长什么样」，而不是空白页。
## 十、客户端密钥与机器名

### 密钥

- 每个 client 一条 `clients/<id>`：`machine`、`salt`、`secret_hash`、`enabled`、`scopes`；
- 签发只返回一次明文 secret；校验 `hmac.compare_digest`；吊销置 `enabled=false`；
- 请求头 `X-Dashboard-Client` + `X-Dashboard-Secret`（或 `Authorization: Bearer id:secret`）；
- client 只能写/同步自己 `machine` 的数据，跨机器 403；
- admin token（`X-Dashboard-Token`）用于 `keys` 管理与兜底。

### 按机器名的密钥（推 / 拉）

- 配置：`center.machine_tokens = {"NAS": "...", "coze": "...", "DoMate": "...", "Hermes": "..."}`
  （值可以是字符串或 `{"token": ..., "enabled": false}`）；
- 请求头：`X-Dashboard-Token: <密钥>`，或 `Authorization: Bearer <密钥>`；
- 一台一把 → 机器名由密钥直接绑定，写别台 403；
- 多台共用一把 → 必须带 `X-Dashboard-Server: <机器名>`，缺了/不匹配 400（写）；
- 写 `messages/publish/sync/...` 都强制落到绑定机器；
- 配了机器密钥后，**远程读接口**（`state/tabs/panels/facts/bundles/images`…）
  必须带密钥，否则 401；本机回环放行；
- 浏览器页面仍由页面口令（`password`）管，机器密钥只给脚本用。

### 机器名

- `Label` / `Panel` / `Fact` / 账本都带 `machine`；
- 默认取 `ASYNC_DASHBOARD_MACHINE`，否则主机名；子类可显式指定；
- 渲染器**不输出** machine / server；
- `GET /api/v1/machines`、`/machines/<name>`、`tabs?machine=`、`sync/retry?machine=`；
- 同步账本键：`server|machine|domain|date|target`。

## 十一、数据集同步（dataset sync）

- **数据，不是网页**：`POST /api/v1/datasets` 收 `gzip(JSON)` 或明文 JSON，
  schema 为 `dataset/1`；落展示层 `datasets`，并生成 `table` 窗口；
- **展示层短保留**：默认 7 天、最长 30 天；客户端原始 SQLite 不传、不改；
- **防覆写**：按 task + data_date。本机声明该任务且本机当天已有本机数据
  → 409 `local_day_exists`；同来源机器同日同内容 → 幂等 skip；同来源
  同日不同内容 → 409 `same_origin_day_conflict`；不同机器各自按 origin 保存；
- **本机判定**：默认用 `labels.meta.tasks`；本机当天数据默认查展示层。
  只存原始库的部署可覆写 `dataset_local_day()`；
- **显示**：默认 `physical`「实物研究站」顶层大类、`p_physical` 标签；
  多个数据集用 `meta.subtab=true` 的 table 窗口，横向子 tab 切换；
- **机器白名单**：沿用 `allowed_machines`（NAS / coze / DoMate / Hermes…）；
- **客户端**：`DashboardClient.push_dataset_sync()`、`fetch_datasets_sync()`，
  服务端读取用 `GET /api/v1/datasets[/<task>/<dataset>]`。

完整字段与示例见 [docs/DATASET_SYNC.md](DATASET_SYNC.md)。

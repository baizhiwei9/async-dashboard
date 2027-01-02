# Async Dashboard

**异步看板框架**：别人往这儿推一条消息（tab 页 + 子窗口），看板就多一页。

单日报（stock-dashboard）和 Precious（precious-task）都继承它：各自动 `collect()`
把本机标签、窗口注册进来，剩下的读写 API、主/分布式角色、同步、渲染、锁都由框架提供。

```
任务 / 脚本 ──POST /api/v1/messages──▶ 分布式 Server ──sync──▶ 主 Server
                                          │                      │
                                   只展示本机页面          全量展示 + 落自己的库
```

## 它是什么 / 不是什么

**是**：

- 消息模型：一条消息 = 一个 tab + 若干窗口（iframe / 图片 / 图例 / HTML / Markdown / 模板样例 / XML）；
- 读写 API：分布式读、写两套接口；主 Server 全量、分布式只看本机；
- 多进程读写锁：读并发、写互斥（`fcntl.flock`）；
- 可插拔存储协议：`put / get / list / delete`；默认内存实现；
- 渲染器：标签页 + 窗口 + **范本样**（没有数据时顶部展示样例）。

**不是**：

- 不是数据库。框架**不内置数据库**，业务数据留在各任务自己的库；它只存「要显示什么」。
  要持久化就注入 `FileBackend` 或可选的 `SqliteBackend`，选择权在子类。
- 不做取数、不做业务计算、不替任务判断指标。

## 30 秒跑起来

```bash
python -m async_dashboard demo -o demo.html         # 一页演示，覆盖所有窗口类型
ASYNC_DASHBOARD_REQUIRE_DUAL=0 \
  python -m async_dashboard serve --port 8790       # 空看板 + API（本地演示）
python -m async_dashboard render --storage file:/tmp/dash.json -o index.html
```

正式主站（`role=main`）默认强制 SQLite + MySQL 双库；上面的空看板是本地
演示，显式用 `ASYNC_DASHBOARD_REQUIRE_DUAL=0` 放开单库，正式环境不要带这个开关。

作为库使用：

```python
from async_dashboard import AsyncDashboard, Label, Message, Panel

class MyDashboard(AsyncDashboard):
    def collect(self):
        self.register_label(Label(id="overview", title="总览", order=10))
        # 窗口可以后补，也可以在这儿注册

dash = MyDashboard(role="distributed", server_id="nas",
                   upstream="http://main:8790", token="***")
dash.write_message(Message(tab_id="overview", mode="upsert", panels=[
    Panel(id="trend", label_id="overview", kind="iframe", source="/reports/trend.html"),
    Panel(id="legend", label_id="overview", kind="legend",
          content='[{"label":"风险","color":"#e05a5a","value":7}]'),
]))
dash.serve()
```

## 消息格式

`POST /api/v1/messages`

```json
{
  "tab": {"id": "overview", "title": "总览", "order": 10, "visibility": "public",
          "template": "<div>范本样：{{signal}}</div>"},
  "mode": "upsert",
  "panels": [
    {"id": "trend", "title": "趋势", "kind": "iframe", "source": "https://.../x.html",
     "height": "420px", "order": 1},
    {"id": "chart", "title": "净值", "kind": "image", "source": "/files/equity.png"},
    {"id": "legend", "title": "图例", "kind": "legend",
     "content": "[{\"label\":\"机会\",\"color\":\"#37b26c\",\"value\":12}]"},
    {"id": "note", "title": "说明", "kind": "html", "content": "<b>任意 HTML</b>"},
    {"id": "tpl", "title": "模板", "kind": "template",
     "content": "今日信号 {{signal}}，置信度 {{score}}",
     "sample": "今日信号 <b>BUY</b>，置信度 0.83（样例）",
     "data": {"signal": "HOLD", "score": 0.51}},
    {"id": "xml", "title": "XML 窗口", "kind": "xml",
     "content": "<panel><embed type=\"iframe\" src=\"https://a/b.html\"/></panel>"}
  ]
}
```

`mode`：

| 值 | 行为 |
|---|---|
| `replace` | tab 下的窗口以本条为准，旧窗口全部清掉 |
| `append` | 往 tab 底下继续堆（同 id 覆盖） |
| `upsert`（默认） | 按窗口 id 合并，没提到的保留 |

## API

读：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/health` | 角色/服务器/存储版本 |
| GET | `/api/v1/state?scope=all\|<server>` | 全量状态（标签 + 窗口） |
| GET | `/api/v1/tabs` | 标签列表 |
| GET | `/api/v1/tabs/<id>` | 单标签 + 窗口 |
| GET | `/api/v1/facts?domain=&since=&limit=` | 事实行 |
| GET | `/api/v1/events?since=<rev>&timeout=25` | 长轮询等版本变化 |
| GET | `/api/v1/sync?date=&domain=&status=` | 同步账本：当天数据同步到 Server 没有 |
| GET | `/api/v1/changes?origin=&since=&limit=` | 按 origin 的 seq 增量拉标签/窗口/事实/图片/墓碑 |
| GET | `/` | 渲染 HTML 看板 |

写（需要 token；未配 token 时只允许本机回环）：

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/messages` | 一条消息（tab + 窗口） |
| POST | `/api/v1/tabs` | upsert 标签 |
| POST | `/api/v1/panels` | upsert 窗口 |
| POST | `/api/v1/publish` | 事实行，兼容 PR237 的 `{domain, rows}` |
| POST | `/api/v1/sync` | 整包同步（`allow_ingest=true` 的节点都能收，不只 main） |
| POST | `/api/v1/sync/retry` | 强制重推 pending/failed |
| GET | `/api/v1/drain?server=&since=` | 按游标拉某节点的事实行 |

鉴权：`X-Dashboard-Token`（兼容旧的 `X-Ingest-Token`）。

## 主 Server / 分布式 Server

| | 主 Server | 分布式 Server |
|---|---|---|
| 角色 | `role="main"` | `role="distributed"` |
| 展示 | 全部节点的标签 | 只本机（`scope` 强制为本机） |
| 写 | 接收 `publish` / `sync` | 本地落库，顺手转发 upstream |
| 读 | 全量 | 本机；可用 `DashboardClient(upstream)` 读主 |

同步：分布式 `sync_once()` 把本机标签、窗口、事实打包 `POST /api/v1/sync`，
主 Server 落库后 `state()` 自动多出这个节点的标签。转发失败只返回错误，
**不影响本地任务**（和 PR237 的语义一致）。

## 互为服务器：origin / 墓碑 / pull

- **origin 维度**：标签、窗口、事实、网页包、图片的存储 key 都带来源机器。
  本机沿用 `tab/panel` 老 key，外机写 `A/tab/panel`；两台机器同名 tab/panel 不再互相覆盖。
- **删除传播**：删除窗口/图片/网页包会写一条 `{kind,key,origin,seq,deleted_at}` 墓碑，
  随 sync 一起发；接收方按 `seq` 合并，旧包后到也不会复活。
- **pull 方向**：`GET /api/v1/changes?origin=A&since=<seq>&limit=500` 返回
  `{labels,panels,facts,images,bundles,tombstones,cursor,has_more}`。
  `DashboardClient.pull_changes()` / `AsyncDashboard.pull_once()` 按游标增量拉。
- **谁能收**：`allow_ingest=true` 即可（`role=main` 默认开，`distributed` 需显式开）。
- **开关**：`sync_mode=push|pull|both`、`pull_origins=[...]`（CLI：
  `--sync-mode`、`--allow-ingest`、`--pull-origin`）。

## 同步账本与分布式 Task

看板读库，库是**不同 Task 分别写的**。写成功 ≠ 已同步到主 Server，所以框架内置
一本同步账本：每次写入先记 `pending`，推送成功记 `synced`，失败记 `failed`
（带尝试次数和错误），由 worker 补推。

```python
with dash.task("clearance_cycle", date="2026-12-03") as t:
    t.publish({"domain": "clearance_cycle", "rows": rows})  # 本地落库 + 标 pending
    t.sync()                                                # 推主 Server
    print(t.status())   # {"total":1, "synced":1, "pending":0, "all_synced":True, ...}
```

账本记录（命名空间 `sync_state`）：

| 字段 | 含义 |
|---|---|
| `server` / `domain` / `date` / `target` | 哪台机器、哪个任务、哪一天、推到哪儿 |
| `status` | `pending` / `synced` / `failed` / `skipped` |
| `synced` | **当天这组数据是否已同步到 Server**（布尔） |
| `attempts` / `last_error` / `synced_at` | 重试次数、最后一次错误、成功时间 |

用 `SqliteBackend` 时另建 `sync_state` 视图，可以直接 SQL：

```sql
SELECT date, domain, synced FROM sync_state WHERE synced = 0;
```

查询与补推：

```bash
python -m async_dashboard status --date 2026-12-03       # 当天同步到 Server 没有
python -m async_dashboard sync-worker --interval 60      # 常驻补推 pending/failed
python -m async_dashboard serve --sync-every 60          # 服务内置 worker
```

`sync-worker` / `serve --sync-every` 每轮还会先补推本机图片（见「图片直接推送」），
按 sha256 去重，不需要额外配置。

API：`GET /api/v1/sync?date=&domain=&status=` 查账本，`POST /api/v1/sync/retry`
强制重推；主 Server 收到 `sync` 后会把对应条目标成 `synced`。

额外目标（不止主 Server）用 `sync_targets` 配置，每个目标各记一条账本：

```python
dash = AsyncDashboard(..., sync_targets=[
    {"name": "backup", "url": "http://backup:8790/api", "token": "***"}])
```

### 同步配额与重试（`SyncPolicy`）

配额**按成功次数算，不按尝试次数算**：

| 场景 | 行为 |
|---|---|
| 总服务器当天**还没有**这个任务的数据 | 允许多次尝试（默认 30 次），直到成功送达一次；超时/在忙/对端重启都不会把当天卡死 |
| 总服务器当天**已有**数据 | 最多成功 `daily_limit` 次（默认 2），再推标 `skipped=daily_limit` |
| 失败 | 记 `failed` + `attempts+1`，不计成功次数；worker 按退避重试 |

```python
from async_dashboard.sync import SyncPolicy
dash = AsyncDashboard(..., sync_policy=SyncPolicy(daily_limit=2, empty_attempts=30))
print(dash.sync_pending(domain="clearance_cycle"))   # {"skipped": "...", "quota": {...}, "today_ok": {...}}
```

账本 `ok_count` 记当天成功推送到该目标的次数；`status="skipped"` 表示配额用完、
**不是失败**。`sync-worker` 遇到失败按 `0.5s→1s→2s→…` 退避，全部成功才回到正常轮询间隔。

## 多进程读写锁

```python
from async_dashboard import RWLock
lock = RWLock("/var/lib/dash/state.lock")
with lock.read():   # 多进程可同时读
    ...
with lock.write():  # 写写互斥、读写互斥
    ...
```

`fcntl.flock` + 进程内 RLock；读里升级写会直接报错，避免死锁。

## 存储后端

| 后端 | 用途 |
|---|---|
| `MemoryBackend` | 默认，进程内，零依赖，重启清空 |
| `FileBackend` | 单 JSON 快照 + 跨进程锁，重启不丢，数据量小 |
| `backends.sqlite.SqliteBackend` | 可选，给需要真正落库的子类 |
| `backends.mysql.MysqlBackend` | 可选，MySQL/MariaDB（`pymysql` 驱动）；规格 `mysql://user:pw@host:3306/db` |
| `backends.dual.DualBackend` | **SQLite + MySQL 双库**：两边都写、主库读；启动硬校验两边都能存取；规格见下 |

选择权在子类：`AsyncDashboard(storage=FileBackend("/var/lib/dash/dash.json"), role="distributed")`
（主站必须 dual；File/内存只给客户端/测试）。
框架本身不创建任何数据库文件。

切库（SQLite → MySQL，只改配置）：`ASYNC_DASHBOARD_STATE=mysql://app:pw@127.0.0.1:3306/precious?charset=utf8mb4`
（precious 页面的 `pages_service.sh` 从 `~/.config/stock-dashboard/db.env` 读 `PAGES_PRECIOUS_STATE`）。
搬家脚本：`python3 migrate_backend.py --src sqlite:/path/precious.db --dst 'mysql://...'`（幂等，可先 `--dry-run`）。

## SQLite + MySQL 双库（硬启动检查）

要用「两个库同时入库、都随时可读，主库随时切 MySQL」，配一个 `dual:` 规格：

```bash
ASYNC_DASHBOARD_STATE='dual:{"primary":"sqlite","sqlite":"sqlite:/var/lib/dash/precious.db","mysql":"mysql://app:pw@127.0.0.1:3306/precious?charset=utf8mb4","bootstrap":true}'
```

- `put` / `delete` 两边都执行，任一边失败会尽力回滚并抛错；
- `get` 先读主库，主库没有时再从另一个库补；`list` 是两边按 key 合并（主库优先）；
- **启动检查**：`DualBackend.__init__` 对两个库各做一轮真实的
  `put → get → list → delete + revision` 探测；任一库连不上、缺协议、
  读回不一致或 revision 不递增，直接抛 `DualBackendError`，`AsyncDashboard`
  起不来。不是告警，是硬失败；
- **表结构校验**：两个库的 `docs` / `meta` 表必须列名、列顺序、类型族、
  主键、可空性逐项一致；不一致同样启动失败；
- **主站默认强制双库**：`role=main` 时没有 dual 后端直接起不来；单库只允许
  `role=distributed` 的客户端。测试/一次性本地预览要放开单库，显式设
  `ASYNC_DASHBOARD_REQUIRE_DUAL=0`；
- `bootstrap:true` 首次启动把主库 `docs` 补到另一个库；之后随时把
  `"primary"` 改成 `"mysql"` 重启即可切主库（两边已经同写）；
- MySQL 需要 `pip install 'async-dashboard[mysql]'`（`pymysql`）；缺驱动同样启动失败。

详细约束见 [docs/DUAL_DB.md](docs/DUAL_DB.md)。

## 范本样

- 标签一个窗口都没有 → 顶部展示范本样（`meta.template` 优先，其次该大类的内置样例；
  `factor` 因子大类有专属样例，其余回退到通用样例）；
- `template` 型窗口没拿到数据 → 顶部展示 `sample`；
- `iframe` 缺 `src`、图片缺地址、图例为空 → 同样展示样例并说明原因。

这样新接入的任务先看到「应该长什么样」，而不是空白页。

## 测试

```bash
python -m pytest tests -q
```

覆盖：跨进程读写锁、三种存储后端、消息三种模式、scope 过滤、PR237 payload 兼容、
API 端到端（含鉴权 / 长轮询 / drain / 分布式同步）、渲染（iframe / 图片 / 图例 / XML / 模板样例）。

## 目录

```
async_dashboard/
├── dashboard.py     AsyncDashboard 基类
├── model.py         Label / Panel / Fact / Message
├── storage.py       StorageBackend + Memory + File
├── backends/sqlite.py  可选 SQLite
├── lock.py          多进程读写锁
├── http.py          标准库 asyncio HTTP 服务
├── api.py           读 / 写接口
├── client.py        异步 + 同步客户端
├── render.py        渲染器
└── cli.py           serve / render / sync / push / demo
```
## 客户端密钥（多 client → 一 server）

每个同步方（client）一把**自己的**密钥，不共用 token：

```bash
python -m async_dashboard keys create --name nas --machine nas
# 输出 {"id":"c_xxx","secret":"..."}，secret 只显示这一次
python -m async_dashboard keys list
python -m async_dashboard keys revoke --client-id c_xxx
```

库里只存 `sha256(salt+secret)`，校验用 `hmac.compare_digest`；吊销保留审计。
请求头：`X-Dashboard-Client` + `X-Dashboard-Secret`，或
`Authorization: Bearer <client_id>:<secret>`。admin token 仍可管理密钥。

client 只能写/同步自己 `machine` 的数据，跨机器写直接 403。

## 按机器名的密钥（推 / 拉都要）

单日报开源后有两种用法：

- **自己跑一份**：`role=main`，不接中心，内部自己看 —— 不配任何密钥时，读接口
  保持开放、写接口只允许本机回环，和单机版行为一致；
- **接中心**：把数据**推**到中心服务器，或者从中心**拉**数据。推和拉都要密钥，
  密钥**按机器名发**，只写在仓外 `secrets.json` 的 `center.machine_tokens`：

```json
{"center": {"machine_tokens": {"NAS": "<密钥>", "DockerMate": "<密钥>", "扣子": "<密钥>"}}}
```

三台机器现在可以**共用一把**（三个值写成同一个），以后也可以**一台一把**：服务端
按「这把密钥命中了哪几台机器」判断身份，拆分密钥不用改代码、不用重新签发。

| 场景 | 请求头 | 结果 |
|---|---|---|
| 一台一把 | `X-Dashboard-Token: <自己的>` | 机器名自动绑定；写别的机器 403 |
| 多台共用 | `X-Dashboard-Token: <共用>` + `X-Dashboard-Server: NAS` | 缺机器名或写了不存在的名字 → 400 |
| 拉数据 | 同上，打 `GET /api/v1/state`、`/tabs`、`/bundles`… | 远程没密钥 401；本机回环仍放行 |

`Authorization: Bearer <机器密钥>` 与 `X-Dashboard-Token` 等价。共用一把时靠
`X-Dashboard-Server` 区分，所以现有 `DashboardClient(..., token="...", server_id="NAS")`
直接可用（客户端本来就会发这个头）。

- **写**：`/messages`、`/publish`、`/sync`、bundle / image / embed 上传都会把机器名
  强制成密钥绑定的那台，冒充别台 403；
- **读**：一旦配了机器密钥，远程读接口必须带密钥（没配密钥的自托管实例不受影响）；
- **页面**：浏览器看页面仍由**页面口令**管 —— 浏览器不会带 `X-Dashboard-*` 头，
  机器密钥是给脚本推/拉用的；
- **admin**：admin token 不受影响，仍可管理 `/api/v1/clients` 等运维口。

也可以不用文件：`ASYNC_DASHBOARD_MACHINE_TOKENS='{"NAS":"..."}'`（坏 JSON 直接报错），
或 `serve --machine-token NAS=<密钥>`（可重复，一般只用于临时调试）。

## 机器名（分组展示，可查询）

tab / panel / 事实行都带 `machine`，写入时由框架自动填（`ASYNC_DASHBOARD_MACHINE`、
客户端密钥绑定的机器名，或 `X-Dashboard-Server`）

看板把 **本机标签放最前**，其它机器的标签单独分组（顶部一排机器切换）。
机器名只在分组标签里显示给人看；DOM 里用不透明的分组号（`data-machine="m0"`），
不把主机名写进属性。也可以直接查：

```bash
python -m async_dashboard machines            # 有多少台、每台多少 tab/panel/同步状态
GET /api/v1/machines
GET /api/v1/machines/<name>
GET /api/v1/tabs?machine=nas
POST /api/v1/sync/retry?machine=nas
```

### 多级看板：机器 → K1 标签 → K2 窗口

- **第一级（机器）**：只有多台机器都有内容时才出现切换条，本机默认选中；
- **第二级（K1）**：每台机器一条标签栏（`tab`）；
- **第三级（K2）**：同一个标签下若有 **≥2 个独立窗口**（网页包 / iframe / 图片 /
  嵌入），自动摊成二级子标签，点一下切一个子项目；内联内容（html/markdown/图例 /
  模板）仍按原来的纵向堆叠显示。

例：股票（本机）→ 沪深300 波动率曲面 / 沪深300 持仓分布，各是一个 K2 子标签。

## 配置：仓外一份 secrets.json（与飞书同文件）

中心地址、admin token、页面口令、客户端密钥都**不进仓库**。它们放仓外一个 JSON
（建议 `0600`），和业务仓的飞书凭据**同一份文件**——同一台机器、同一拨人维护，
分两份只会漂移：

```
~/.config/stock-dashboard/secrets.json
```

```json
{"center": {"url": "https://center.example", "token": "...", "password": "...",
            "dashboard_url": "https://page.example",
            "client_id": "", "client_secret": "",
            "machine_tokens": {"NAS": "...", "DockerMate": "...", "扣子": "..."}},
 "feishu": {"webhook": "..."}}
```

```bash
python -m async_dashboard settings     # 从哪读、有哪些段、哪些键有值（值打码）
```

查找顺序：`$ASYNC_DASHBOARD_CONFIG` → `$COZE_SECRETS` → `$APP_SECRETS_FILE` →
`~/.config/stock-dashboard/secrets.json` → `~/.config/async-dashboard/secrets.json`。
前三个是显式指定：文件不存在**直接报错**，不静默回落。
取值优先级：命令行 > `--config` > `center` 段 > 内置默认；环境变量可临时覆盖。

仓库只有 `secrets.example.json`（全空占位），完整部署说明见 `docs/DEPLOY.md`。
**服务端和客户端是同一份代码**，只差 `role=main` / `role=distributed`。

## 页面口令

给看板加一道「输入密码才能看」的门（只挡读，写接口仍走 token / 客户端密钥）：

```python
dash = MyDashboard(password="demo-pass")       # 或 ASYNC_DASHBOARD_PASSWORD / serve --password
dash.serve()
```

| 点 | 行为 |
|---|---|
| 没配口令 | 门是透明的，行为与以前完全一致 |
| 未登录访问 `/`、`/files/*` | `401` + 登录页（表单 `POST /login`） |
| 口令对 | `302` 回看板，种 `ad_session` Cookie（HttpOnly、7 天） |
| 本机回环 | **也要登录**（浏览器在本机看同样受管）；脚本可用 `X-Dashboard-Token`（admin / 机器密钥）或客户端密钥绕过 |
| 探活 | `GET /api/v1/health` 始终放行 |

Cookie 里放的是 `hmac_sha256(password, ts)`，不存明文、不落库。

## HTML 报告包（bundle）

任务报告常常是「一个 HTML + 一堆图片」，不是几行数据。约定 **tab 是 key、内容是 value**，
value 不一定是压缩包，以下几种形态都收（**按内容识别，不看 Content-Type**）：

| value 形态 | 怎么传 | 适合 |
|---|---|---|
| 任意 Blob 字节 | POST body 直接是字节，`Content-Type` 可写 `application/octet-stream` | 网页里 `fetch(url,{body:blob})` 原样上传 |
| zip 字节 | body 直接是 zip | 多文件，最省事 |
| gzip 包着的 zip/HTML | body 是 gzip 字节，收到后自动解一层再识别 | 传之前顺手压了一层 |
| base64（转义） | JSON `{"zip_b64": "..."}`、`{"content_b64": "..."}` 或 `{"html_b64": "..."}` | 只能走 JSON 的通道 |
| 单个 HTML | JSON `{"html": "<html>…"}`、`{"content": "…"}`，或原始/转义文本 | 一份 HTML，没图片 |

识别规则：zip 魔数 → 解包；`1f 8b` gzip 魔数 → 解压后再判（解压上限 64MB，防炸弹）；
开头能找到 HTML 标签（`<!doctype html>`、`<html>`、`<h1>` 这类片段都算）→ 当单个 HTML。
既不是 zip/gzip 也不像 HTML 的二进制会明确报「无法识别的 Blob」并 400，
不会再落到解包器误报「不是合法 zip」。已经 HTML 转义过的 `&lt;html&gt;` 会按原意反转义回去。

**一次性 Blob 按天过期**：上传时加 `?retention_days=1`（或 JSON 字段 `retention_days`），
服务端在元信息里记 `expires_at`，主 Server 每小时扫一次、到期删包并撤掉对应 K2 窗口
（K1 标签页保留；清理线程还没跑到时，页面也会先隐藏过期窗口）；
分布式节点同步时也把 `retention_days` 带给主站，主站那份同样到期。
保留期**最多一周**：传 8、30 会按 7 天算；不传（0）则永久保留
（日报类每天同 key 覆盖即可，不参与自动清理）。运维口 `POST /api/v1/bundles/purge`
可立刻扫一遍到期项（需要 token）。

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/bundles/<tab>` | 上传（同 tab 覆盖，只留最新一版；可带 `retention_days`） |
| POST | `/api/v1/bundles/purge` | 立刻清理到期的网页包（运维口，需要 token） |
| GET | `/api/v1/bundles` | 全部 bundle 的元信息（大小/入口/文件数/sha256/expires_at） |
| GET | `/api/v1/bundles/<tab>` | 单个元信息 |
| GET | `/api/v1/bundles/<tab>/download` | 下载原始 value |
| GET | `/files/bundles/<tab>/<path>` | 解包后的静态文件（页面 iframe 用） |
| GET | `/assets/private/<tab>/<path>` | 老页面引图路径兼容（见下） |
| DELETE | `/api/v1/bundles/<tab>` | 删掉 |

**落库可选（默认只落磁盘）**：主站收包时客户端默认传 `store_blob=False`，
解包后的原始字节副本落在解包目录的 `.bundle-body`，库里只留元数据（`sha256` /
`entry` / `store_blob=false`），不写 `zip_b64`。需要「容器重启、临时盘被清后还能
按库恢复」的包，显式传 `store_blob=True`，本体才以 `zip_b64` 存进存储（SQLite/快照），
磁盘上另写 `.extract-meta.json` 记 sha；重启后 `/files/bundles/...` 第一次访问
会按库里的这一份自动重新解包，tab 页不会变成 404。

**老页面引图路径**：业务页常写 `assets/private/<task_key>/<文件名>`（如
`house_watch_chart/house_watch_latest-2.png`）。两种写法都兼容：

- 根-相对 `/assets/private/<task_key>/<文件>` → 在该 task 的包（含各 K2 子目录）里找；
- 相对 `assets/private/<task_key>/<文件>` → 浏览器拼成 `/files/bundles/<当前tab>/...`，
  在当前包里找不到时回落到那个 task 的目录里找。

所以老页面搬过来不用改图片路径。

上传后自动注册一个 `htmlzip` 面板，`source=/files/bundles/<tab>/<entry>`，页面直接 iframe 打开：

```bash
python -m async_dashboard bundle push --url http://nas:8790 --tab sec_stock \
    --file out/report.zip --bundle-title 股票报告
python -m async_dashboard bundle push --url http://nas:8790 --tab sec_stock \
    --file out/report.html          # 单个 HTML：同目录图片/CSS/JS 自动一起打包
python -m async_dashboard bundle push --url http://nas:8790 --tab sec_stock \
    --file out/report_dir/          # 目录：整棵打包，自动找 index.html/report.html
python -m async_dashboard bundle push --url http://nas:8790 --tab daily_blob \
    --file out/today.html.gz --retention-days 1   # 一次性 Blob：第二天自动清
python -m async_dashboard bundle list --url http://nas:8790
```

`--file` 三种形态都行：**zip 原样透传**（sha 不变，不会重复推）、**单个 HTML** 会把
同目录资源一起收进来并把页面改名 `index.html`、**目录**递归打包并按 `--entry` →
`index.html`/`report.html` → 任意 html 的顺序选入口。隐藏文件、`__pycache__`、软链会跳过；
打包固定时间戳，同一内容重复推送 sha 稳定。`sync` / `sync-worker` 与重试队列用的也是
这一套，不需要额外脚本或 crontab。

安全边界：拒绝 `..`/绝对路径、非白名单扩展名、压缩包 >16MB、单文件 >16MB、文件数 >500、
解压后 >64MB、没有入口页；`/files/bundles/` 也走同一套路径校验。

## 图片直接推送（image）

**其他 client 端只产图、不产 HTML** 时用这个：不打包、不要求入口页，推上来就是
`/files/bundles/<tab>/<name>`，并自动注册一个 `image` 窗口。和 bundle 共用一个
tab 时**按文件名覆盖、不清空**已有 HTML，所以「报告 + 当天新图」可以分开推。

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/images/<tab>?name=<文件名>` | body 直接是图片字节（`Content-Type: image/png` 等） |
| POST | `/api/v1/images/<tab>` | JSON `{"images": [{"name": "a.png", "b64": "..."}], "title": "..."}` |
| GET | `/api/v1/images[?tab=..]` | 列表（含可直接访问的 `url`） |
| GET | `/api/v1/images/<tab>` | 某个 tab 下的图片 |
| DELETE | `/api/v1/images/<tab>/<文件名>` | 删除 |

```bash
# 单张 / 多张
python -m async_dashboard image push --url http://nas:8790 --tab sec_stock \
    --file out/chart.png --image-title 今日走势
python -m async_dashboard image push --url http://nas:8790 --tab sec_stock \
    --file out/a.png --file out/b.png
python -m async_dashboard image list --url http://nas:8790 --tab sec_stock
```

扩展名白名单：`.png .jpg .jpeg .webp .svg .gif .ico`；单张 ≤16MB，但没有 HTML 入口页要求。

**只开图片接口的部署也能收网页**：`POST /api/v1/images/<tab>` 收到非图片扩展名、
内容为 HTML / zip / gzip 时，自动按网页包处理（解包、注册 `htmlzip` 窗口，等同
`POST /api/v1/bundles`），不会再回「不是支持的图片格式」。所以老站点即使没有
`/api/v1/bundles`，直接往上推 `index.html` / `report.zip` 也能出页面：

```bash
curl -X POST "$BASE/api/v1/images/stock?name=index.html&title=日报" \
     -H "X-Dashboard-Token: $TOKEN" --data-binary @report/index.html
```

`web push` 内联后的自包含 HTML 靠 `?blob=1` 保留原来的 blob 语义（当图片附件存、
按 `/api/v1/images/<tab>/<name>` 读回），不会被误转成网页包。

### 两级 key：K1 是 tab 页，K2 是里面的窗口

上传不止一个 key。**K1** 是标签页（tab），**K2** 是嵌在标签页里的那个窗口：

```
股票（K1=stock）
├── 沪深300 波动率曲面（K2=hs300_vol）
└── 沪深300 持仓分布（K2=hs300_pos）
```

同名的 tab 可以有很多（不同机器、不同算法算同一只股票），所以判重只认 key：
**K1 相同、K2 不同 → 两个独立窗口，可以一直往下加；K1、K2 都相同 → 只覆盖那一个窗口。**

```bash
# 同一个 tab 下放两个窗口
python -m async_dashboard image push --url $BASE --token $TOKEN --tab stock     --panel hs300_vol --file vol_surface.png --image-title 沪深300 波动率曲面
python -m async_dashboard image push --url $BASE --token $TOKEN --tab stock     --panel hs300_pos --file pos.png --image-title 沪深300 持仓分布

python -m async_dashboard bundle push --url $BASE --token $TOKEN --tab stock     --panel hs300_report --file report.zip --entry index.html
```

HTTP 上就是多一个 query 参数 `panel=`（JSON 里叫 `panel` / `panel_key`）：

```
POST /api/v1/images/<tab>?name=a.png&panel=hs300_vol
POST /api/v1/bundles/<tab>?entry=index.html&panel=hs300_report
```

响应回显两级 key：`{"key": "stock", "key2": "hs300_vol", "exists": true, "panel_exists": true}`。
不传 `panel` 时沿用老行为（网页包固定 `bundle__<tab>`，图片按文件名生成窗口 key）。
一次上传多张图不能共用一个 K2（一个窗口一个 key），请逐张推或让框架自动生成。

**K2 落盘也分开**：解包目录是 `<bundle 根>/<K1>/<K2>/`，页面路径
`/files/bundles/<K1>/<K2>/<入口页>`。否则同 tab 的第二个网页包会把第一个的目录
整个替换掉，前一个窗口直接 404。老的单 key 路径 `/files/bundles/<tab>/<文件>`
继续可用（没有 K2 时仍解析到 `<根>/<tab>/`）。

### 上传的第二种：嵌入式标签（K2 窗口）

不是每个窗口都是「一个网页包」或「一张图」——有的就是一个外链页面或一小段 HTML。
这类走 `embed`：

```bash
# iframe：直接嵌一个地址（http(s):// 或站内 / 开头）
python -m async_dashboard embed push --url $BASE --token $TOKEN \
    --tab stock --panel hs300_vol --src https://example.com/vol --embed-title "沪深300 波动率曲面"

# 内联 HTML 片段
python -m async_dashboard embed push --url $BASE --token $TOKEN \
    --tab stock --panel hs300_pos --html "<b>持仓分布</b>"
```

```
POST   /api/v1/embeds/<tab>/<K2>    JSON {"url"} 或 {"html"}，可带 kind/title/height
GET    /api/v1/embeds[?tab=<K1>]    列出所有嵌入窗口
GET    /api/v1/embeds/<tab>/<K2>    单条
DELETE /api/v1/embeds/<tab>/<K2>    删掉这一个窗口
```

`kind` 支持 `iframe` / `html` / `markdown` / `image`；不传就按内容推断（有 html 走
`html`，有 `image_url` 走 `image`，否则 `iframe`）。URL 只允许 `http(s)://` 或站内
`/` 开头，挡住 `javascript:` 这类。K1+K2 都相同时回 `exists: true` 并照常覆盖。

### 兼容「只存 blob」的媒体服务（X-Token）

有些远端不是 Async Dashboard，而是一个只负责存文件的媒体服务（例如
`precious-server`：`POST /api/v1/images/{task_key}`）。client 对它也能直接用：

- token 一次发三个 header：`X-Dashboard-Token` / `X-Ingest-Token` / `X-Token`，
  谁认哪个都行；我们自己的 Server 只读自己认识的那个，多带一个没影响。
- 响应自动映射成我们的口径：它回 `{id, task_key, filename, sha256, url_path}`，
  client 给你 `{ok: true, key, key2: "", count: 1, images: [...], url_path, sha256}`；
  列表 `{task_key, items}` → `{ok: true, key, count, images}`。
- 错误可判定：401 → `auth_failed`，404 → `unsupported`（bundle/embed 会附
  `message`：该服务不解包网页包），400 提到文件名 → `bad_filename`（远端只收 ASCII 名）。

```bash
# 直接把图推到这个媒体服务（tab 就是它的 task_key；文件名请用 ASCII）
python -m async_dashboard image push --url https://precious.coze.site --token *** \
    --tab factor_rotation --file factor_board.png
python -m async_dashboard image list --url https://precious.coze.site --token *** --tab factor_rotation
```

它没有 `/api/v1/bundles`、`/api/v1/embeds`，所以网页包和嵌入窗口这类仍要走
Async Dashboard 主站。但**网页可以传**——先在本地拍平成自包含单 HTML 再当 blob 上：

```bash
# zip / 报告目录 / 单 HTML 都行；css、js、图片、css url() 全部内联成 data URI
python -m async_dashboard web push --url https://precious.coze.site --token *** \
    --tab factor_rotation --file /tmp/factor_page.zip --name factor_page.html
# 读回校验（给 --expect-sha256 就核摘要；宿主注入会被标注，不当失败）
python -m async_dashboard web get --url https://precious.coze.site --token *** \
    --tab factor_rotation --name factor_page.html --out page.html --check
```

`web push` 回 `{ok, url_path, sha256, size_bytes, webpage:{entry, flattened,
inlined:{css,js,img,css_url}, missing:[…]}}`；`missing` 是没找到的资源（保留原引用，
不中断）。取回时 `content_type` 为 `text/html`，可直接 iframe。

注意：有的宿主（如 `coze.site`）在**取回 HTML 时**会注入分析脚本并重排格式，字节数会
变大（实测 320,737 → 323,809），摘要也对不上。这不是上传坏了：客户端会标
`injected_by_host: true` 并给 `hint`，主体内容不变；要按原文核验请比对二进制资源
（图片/zip 这类不会被注入，md5 一致）。

### 大压缩包分片同步（archive）

网关单请求体上限约 16MB，100MB 以上的代码/数据压缩包不能整包直传。`archive`
一条命令完成**自动切片 → 上传 → 逐片校验 → 上传并回读清单**，接收端按清单
**逐片校验 → 整包校验 → 原子重组**，可选解压 tar：

```bash
# 发送端：文件仍按原样命名；默认 8MiB 一片，任务 key 是 archives
python -m async_dashboard archive push /path/to/code-20261226.tar.gz \
    --url https://precious.coze.site --token "$PRECIOUS_TOKEN"

# 接收端：先拿 <archive>.manifest.json，再逐片拉回并校验
python -m async_dashboard archive pull code-20261226.tar.gz \
    --url https://precious.coze.site --token "$PRECIOUS_TOKEN" \
    --dest /root/work/incoming --extract

# 看远端有哪些文件（需要 token）
python -m async_dashboard archive list --url https://precious.coze.site \
    --token "$PRECIOUS_TOKEN" --task archives
```

协议（走媒体服务的 `/api/v1/images/<task_key>`，分片名只含 ASCII）：

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/images/<task_key>?name=<archive>.part<token><index>&raw=1` | 原始分片字节 |
| POST | `/api/v1/images/<task_key>?name=<archive>.manifest.json&raw=1` | 最后上传的清单 |
| GET | `/api/v1/images/<task_key>/<文件名>` | 回读分片/清单 |
| GET | `/api/v1/images/<task_key>` | 列表（需 token） |

`raw=1` 是本仓服务端（`async_dashboard/api.py`）的原始附件模式：跳过图片扩展名
白名单、内容嗅探与 JSON 批量分支，任意扩展名按原样平铺落盘，不建图片窗口；
`precious-server` 这类外部媒体服务忽略该参数，按文件名存原始字节。

清单记录 `total_size` / `total_sha256` / `chunk_size` / 每个分片的
`{name, size, sha256}`。分片文件名带一次推送独立的随机 token
（`<archive>.part<token><index>`），同名重推失败不会覆盖旧版本分片，旧清单
仍可拉回；旧的 `<archive>.partNNNNN` 清单也兼容。上传每片都核对服务端回执的
sha256 与大小，push 期间会用增量 sha256/大小复算，发现文件被改写就中止且不
发布清单；清单上传后再回读一次核对；只有清单出现后接收端才会开始拉，不会把
半截包当完整包。拉回时逐片核对、整包再核，写临时文件成功后原子替换；
`--extract` 只处理 `.tar/.tar.gz/.tgz`，拒绝绝对路径、`..` 穿越、链接与
非常规文件，损坏的 tar 会报 `ArchiveError`（归档保留、解压目录清理）。

`--chunk-size` 可调（256KiB ~ 12MiB，默认 8MiB）；token 解析顺序为
`--token` > `center.token` > `ARCHIVE_SYNC_TOKEN` / `PRECIOUS_API_TOKEN` /
`PRECIOUS_SYNC_SECRET` > 仓外 `secrets.json` 的 `precious_sync.secret`。
目标服务需能按 ASCII 文件名存任意二进制（`precious-server` 的图片接口即可）。

### tab key 已存在：回告「本地已有」+ 飞书提醒

写 bundle / 图片 / 标签时，服务端只看 **tab key**（不看标题）判断是否已有：

```json
{"ok": true, "exists": true, "message": "本地已有该 tab key=stock_daily（网页包），已覆盖",
 "notify": {"ok": true, "via": "webhook"}}
```

写入照常（覆盖或追加），同时发飞书：「机器 <机器名> 向主站写 tab key=<key>」。
**同名 tab 在不同机器/算法下是不同 key**，各自独立、继续往下加，不合并。
通知默认 10 分钟节流一次；webhook 从 `feishu.webhook`（与 center 同文件）或
`ASYNC_DASHBOARD_FEISHU_WEBHOOK` 读。

### 服务端忙时：429 + Retry-After，客户端排队稍后再推

写文件是重活。服务端同一时刻只放一个写文件任务进来，其余立刻回
`429` + `Retry-After`，而不是让两个客户端互相把对方拖到超时：

```json
{"ok": false, "busy": true, "reason": "file_write_in_progress", "retry_after": 300}
```

默认让客户端等 **5 分钟**（`--write-retry-after` / `ASYNC_DASHBOARD_WRITE_RETRY_AFTER` /
`center.write_retry_after`）。只挡写文件，事实行/消息不受影响。

客户端收到 429 不硬等：`bundle push` / `image push` 自动排进本机重试队列（落存储，
重启还在），按服务端给的秒数再推；`sync-worker` 每轮先处理到期重试。
`retry list / run / clear` 可以看和催；文件没了或超过 8 次判 `dead`。
`GET /api/v1/write-status` 能查服务端此刻忙不忙。

### 网页包正文只在磁盘（默认 `store_blob=False`）

**主站收包默认只落文件**：`push_bundle_sync` 默认 `store_blob=False`（HTTP
`?store_blob=0` 或 JSON `{"store_blob": false}`），主站解包到
`<bundle_root>/<origin>/<tab>/<key2>/` 后，库里那行只有元数据（`sha256` / `entry` /
`store_blob=false`），**不写 `zip_b64`**；同时把上传的**原始字节**原子写入解包目录的
`.bundle-body`。页面用 iframe 指向 `/files/bundles/...` 这个静态文件，正文不进库、
不占库表写锁；`sync_bundles_once` / `/api/v1/blobs/<sha>` 需要本体时读这份原始字节，
摘要与 `sha256` 完全一致（不再现场重打包导致 sha 变化）。只有老数据缺原字节时才
按解包目录做固定时间戳/顺序的 zip 兜底。

需要「容器重启、临时盘被清后还能按库恢复」的包，显式传 `store_blob=True`。

**落盘写在写队列里**：`BundleStore._writer`（`WriteQueue`）是**单个写线程**，
所有解包/写图片/删除都排这一队顺序写——多个 task 同时推只排队，不会各自抢磁盘 IO。
`GET /api/v1/write-status` 的 `writer` 字段能看 `pending/done`。

**清理按文件时间也会扫**：`purge_bundle_dirs(days)` 扫 `.extract-meta.json`
超期的解包目录，但**库里仍有 bundle 行指向的活目录会跳过**（`skipped_live`），
只清理库行丢失后的孤儿目录；和按行到期删（`purge_bundles`）一起跑。

### 文字面板保留期：按日归档窗口自动清理

`kind=html/markdown` 且 `meta.data_date` / `meta.date` 超过保留期（默认 30 天）的
文字面板会被 `purge_panels` 删除并写 tombstone（`keep`/`pinned` 不动；图片、iframe、
htmlzip、embed、template、table/metrics 等不归它管；没有显式日期、只靠
`updated_at` 的常驻窗口绝不删）。墓碑默认保留 14 天后由 `purge_tombstones` 清理。

| 项 | 值 |
|---|---|
| 默认 | 30 天（`--panel-retention-days` / `ASYNC_DASHBOARD_PANEL_RETENTION_DAYS` / `center.panel_retention_days`） |
| 关掉 | 填 `0` |
| 手动清 | `POST /api/v1/panels/purge[?days=N]`（要 admin token） |

### 服务端保留期：最多 4 周，到期自动删

别人推上来的图片不长期占盘：主 Server 每小时扫一次 `images`，把超过保留期的
**文件 + 登记行一起删**。图片按月份分桶存：`<tab>/<YYYY-MM>/<文件名>`（URL 与
登记的逻辑 `name` 不变，老平铺文件照样能读、能删）。

| 项 | 值 |
|---|---|
| 默认 / 上限 | **28 天（4 周）**（配 30、90 也只按 28 算） |
| 关掉 | 填 `0`（不推荐） |
| 配置 | `--image-retention-days` > `ASYNC_DASHBOARD_IMAGE_RETENTION_DAYS` > `center.image_retention_days` |
| 手动清 | `POST /api/v1/images/purge`（要 admin token）或 `image purge` |

清理只在 `role=main` 上自动跑；本地客户端 `out/` 与账本不动。详见 `docs/DEPLOY.md`。

**分布式节点自动补推**：本机 `put_images()` / `image push` 落库后，跑
`sync`、`sync-worker` 或 `serve --sync-every N` 时会把本机图片先推到主 Server
（同一 sha256 不重复推），然后才推 panel —— 主站收到 `source=/files/bundles/...`
时文件已经在，不会裂图。Python 客户端直接用 `DashboardClient.push_images_sync()`。

**网页包同理**：`sync_bundles_once()` 每轮把本机登记的 bundle（含各 K2）按
`tab?panel=<K2>` 推到主 Server，推成功后在库里记 `synced_sha`，内容没变就不重推。
没有这一步，distributed 节点虽然同步了 panel，主站却拿不到 zip，非本机的 tab 页
打开就是「文件不存在」；有了它，主站按机器分组也能把别家的网页包正常显示。

> 走 HTTP 时受服务端 `MAX_BODY`（默认 8MB）限制：单张图片走原始字节最省；多张
> 走 JSON base64 时注意总大小。

# 部署与配置

这份文档只讲两件事：**装在哪**、**敏感配置放哪**。接口契约见 `docs/CONTRACT.md`。

## 一、安装

```bash
git clone https://github.com/baizhiwei9/async-dashboard.git
cd async-dashboard
python -m pip install -e .            # 或直接把仓库目录加进 PYTHONPATH
pytest tests -q                        # 应当全绿
```

两种部署形态，**代码完全一样**，只靠配置区分：

| 角色 | `role` | 行为 |
|---|---|---|
| 中心 Server | `main` | 收所有机器的数据，页面全量展示 |
| 客户端 / 分布式 | `distributed` | 只展示本机页面，落库后向中心同步 |

```bash
# 中心
python -m async_dashboard serve --role main --port 8790
# 客户端（同一份代码）
python -m async_dashboard serve --role distributed --port 8791
```

## 二、敏感配置：一份文件，和飞书放一起

token、页面口令、客户端密钥都**不进仓库**（本仓库是 public），只放仓外一个 JSON：

```
~/.config/stock-dashboard/secrets.json      # 默认位置，权限 600
```

业务仓（stock-dashboard / precious-task）的飞书凭据本来就在这份文件里。看板中心和它是同一台机器、同一拨人维护，所以**继续用同一个文件**，只多一个 `center` 段：

```json
{
  "feishu": { "app_id": "...", "app_secret": "...", "webhook": "...", "chat_id": "..." },
  "center": {
    "url": "https://<中心域名>",
    "token": "<中心 admin token>",
    "password": "<看板页面口令>",
    "dashboard_url": "https://<看板页面域名>",
    "client_id": "",
    "client_secret": "",
    "machine_tokens": {
      "NAS": "<NAS 这台机器的密钥>",
      "DockerMate": "<DockerMate 的密钥>",
      "扣子": "<扣子的密钥>"
    }
  }
}
```

```bash
chmod 600 ~/.config/stock-dashboard/secrets.json
```

仓库里只有 `secrets.example.json`，**所有值都是空串**；示例、文档、测试里也不要写真实口令。

### 查找顺序（命中即止）

1. `$ASYNC_DASHBOARD_CONFIG` —— 显式指定（推荐，容器挂载用）
2. `$COZE_SECRETS` —— 与业务仓 `app_secrets.py` 共用同一份
3. `$APP_SECRETS_FILE` —— 历史名，等价
4. `~/.config/stock-dashboard/secrets.json`
5. `~/.config/async-dashboard/secrets.json`

前三个是**显式指定**：文件不存在直接报错，不静默回落 —— 免得你以为读的是 A、其实读的是 B。

### 取值优先级

```
命令行参数 > --config 配置文件 > center 段 > 内置默认值
```

环境变量（`ASYNC_DASHBOARD_URL` / `ASYNC_DASHBOARD_TOKEN` / `ASYNC_DASHBOARD_PASSWORD` /
`ASYNC_DASHBOARD_CLIENT_ID` / `ASYNC_DASHBOARD_CLIENT_SECRET`）**优先于文件**，方便临时覆盖。

### 两端怎么配

| 谁 | 配什么 |
|---|---|
| 中心 Server | `center.token`（它自己的 admin token）、`center.password`（页面口令） |
| 每个客户端 | `center.url` 指向中心、`center.token` 填与中心**同一个** token；走密钥制时填 `client_id` / `client_secret` |
| 页面口令 | 谁对外发布页面，谁配 `center.password`；本机预览可以弱一点，公网必须换强口令 |

> 同一份配置、同一份代码：中心只是 `role=main`，客户端只是 `role=distributed`。不要把 token 抄进代码、`dashboard.json`、启动脚本或 CI 变量以外的任何地方。

### 按机器名的密钥（推 / 拉都要）

中心在 `center.machine_tokens` 里给每台机器发密钥；客户端推数据和拉数据都用
**自己那台**的密钥（`DashboardClient(..., token="<密钥>", server_id="<机器名>")`，
token 会自动进 `X-Dashboard-Token`，机器名进 `X-Dashboard-Server`）。三种部署方式：

1. **各发一把**（推荐）：服务端按密钥直接认出机器名，客户端不用额外配置；
2. **三台共用一把**（当前 NAS / DockerMate / 扣子 就这样）：请求必须带
   `X-Dashboard-Server` 指明是哪台，否则写接口 400；读接口仍可用（只是不知道是谁）；
3. **不接中心**：不配 `machine_tokens`，服务器读接口保持开放、写接口只允许本机回环
   —— 开源出去别人自己跑一份，不影响你。

| 动作 | 请求头 | 说明 |
|---|---|---|
| 推 | `X-Dashboard-Token: <密钥>`（+ 共用时 `X-Dashboard-Server: <机器名>`） | 写入会强制绑定到该机器，冒充别台 403 |
| 拉 | 同上，打 `GET /api/v1/state`、`/tabs`、`/bundles` … | 配了密钥后远程没密钥 401；本机回环放行 |
| 浏览器看 | —（用 `center.password` 登录） | 机器密钥只给脚本用，不进 Cookie、不进 URL |

也支持 `Authorization: Bearer <密钥>`、环境变量
`ASYNC_DASHBOARD_MACHINE_TOKENS='{"NAS":"..."}'`。密钥值可以写成字符串，或
`{"token": "...", "enabled": false}` 形式临时停用某台。

### 自检

```bash
python -m async_dashboard settings        # 从哪个文件读、有哪些段、哪些键有值（值打码）
GET /api/v1/health                        # 中心是否活着、是否需要鉴权
```

`settings` 输出里的口令/token 一律打成 `******`，不会回显明文；配了哪些机器
（`machine_tokens`）会只列机器名、不列密钥。

## 三、端口与反代

| 用途 | 默认 |
|---|---|
| 看板 + API | `127.0.0.1:8790` |
| 静态产物 `/files/...` | 同上 |

对公网发布时建议前置 Nginx/Caddy 做 TLS，并把 `Host` 绑到反代地址；页面口令与 admin token 都不是传输加密的替代品。

## 四、客户端常驻同步

```bash
python -m async_dashboard sync-worker --interval 60      # 常驻；失败退避重试
python -m async_dashboard status                        # 今天同步成功没有
```

同步账本落在存储后端，`status` 退出码 0 表示当天全部同步完成。

## 五、图片保留期（服务端自动清理）

别人推上来的图片**最多留一周**，由主 Server 自己清，不靠外部定时任务：

| 项 | 值 |
|---|---|
| 默认保留 | **7 天** |
| 上限 | **7 天**（填 8/30 这类也会被压到 7，不会悄悄留更久） |
| 关掉自动清理 | 填 `0`（不推荐；只在需要留档时用） |
| 扫描频率 | 每小时一次，启动后先扫一遍 |
| 清理范围 | 文件 + `images` 登记行一起删；没有时间戳的旧数据不删 |
| 生效角色 | `role=main`（主 Server）；分布式节点不清自己的图，删了本地文件没意义 |

配置三选一（优先级从高到低）：

```bash
python -m async_dashboard serve --role main --image-retention-days 7
ASYNC_DASHBOARD_IMAGE_RETENTION_DAYS=7          # 环境变量
```
```json
{"center": {"image_retention_days": 7}}
```

### 产物源文件保留期（`artifact_retention_days`）

```bash
ASYNC_DASHBOARD_ARTIFACT_RETENTION_DAYS=7       # 默认 7，0=关掉，上限 90
```

看面板上登记的 `meta.src_path`（源文件绝对路径，必须落在 `files_roots` 里）
和 `meta.data_date` / `meta.date`，到期就删文件并撤掉 `src_path` 字段。
`role=main` 和 `distributed` 都会跑（各自清各自机器上的那份文件）。

手动立即清理（运维口，需 admin token）：

```bash
python -m async_dashboard image purge --url https://<中心> --token <token>
curl -X POST https://<中心>/api/v1/images/purge -H "X-Dashboard-Token: <token>"
```

返回 `{ok, removed, kept, scanned, failed, days, cutoff, retention_days}`。
`GET /api/v1/images` 的响应里也带 `retention_days`，页面上看图时能知道这条规则。

> 清理只影响服务端副本：客户端自己的 `out/` 与本地账本不动。图被清掉后如果要在页面上
> 再看，需要任务重新出图或客户端再 `image push` 一次。

## 六、写文件忙：服务端回 429，客户端排队再来

写文件（bundle / 图片）比写数据重：解压、落盘、算 sha、注册窗口。两个客户端同时推大文件
会互相拖到超时，看起来像服务挂了。所以服务端加了一道**非阻塞闸门**：

| 情形 | 服务端行为 |
|---|---|
| 没有文件在写 | 正常处理 |
| 已有文件在写 | **立刻** `429` + `Retry-After: <秒>`，body：`{"ok": false, "busy": true, "reason": "file_write_in_progress", "retry_after": 300}` |
| 查状态 | `GET /api/v1/write-status` → `{"busy", "kind", "elapsed", "retry_after"}` |

等待秒数默认 **300 秒（5 分钟）**，配法同上（优先级从高到低）：

```bash
python -m async_dashboard serve --role main --write-retry-after 300
ASYNC_DASHBOARD_WRITE_RETRY_AFTER=300
```
```json
{"center": {"write_retry_after": 300}}
```

只挡**写文件**；事实行、消息这类轻量写不受影响（数据还好，不等）。

客户端不硬等，也不阻塞主流程：`bundle push` / `image push` 收到 429 会把这次推送
排进本机**重试队列**（落存储后端，重启还在），按服务端给的秒数稍后再推：

```bash
python -m async_dashboard retry list        # 还有哪些在排队 / 哪些已判死
python -m async_dashboard retry run         # 立刻把到期的推一遍
python -m async_dashboard retry clear       # 清空队列
```

`sync-worker` 每轮会先处理到期重试，再补图片与账本；图片同步遇到 429 会按
`retry_after` 退避，不硬撞。队列里的条目重试时**重新读本地文件**：文件没了直接判
`dead`（不会无限重试），超过 8 次也判 `dead`。

## 七、tab key 重复写入：回告 + 飞书提醒

客户端写网页包 / 图片 / 标签时，服务端先看 **tab 页 key** 是否已存在：

| 情形 | 行为 |
|---|---|
| key 是新的 | 正常写入 |
| key 已存在 | 写入照常（覆盖或追加），响应里带 `{"exists": true, "message": "本地已有该 tab key=…"}` |
| 同时通知 | 飞书发一条：「机器 <机器名> 向主站写 tab key=<key>（类型，本地已有）」 |

**判重只看 key，不按标题判同**：同一只股票在不同机器、不同算法下算出来的结果，标题
一样是正常的，它们各自是独立 key，允许往下加、不合并、不退回。

## 八、两级 key：K1 tab 页，K2 内嵌窗口

一个标签页底下可以有多个窗口，各自有 key：

| key | 是什么 | 例子 |
|---|---|---|
| K1 | tab 页 key | `stock` |
| K2 | 嵌在 tab 里的窗口 key（可选） | `hs300_vol`、`hs300_pos` |

- K1 相同、K2 不同：两个独立窗口，允许一直往下加（同名 tab 不合并）；
- K1、K2 都相同：只覆盖那一个窗口，别的窗口不动；
- 不传 K2：沿用老行为（网页包 `bundle__<tab>`，图片按文件名生成）；
- 一次上传多张图不能共用一个 K2，会被拒（400）。

```
POST /api/v1/images/<tab>?name=a.png&panel=<K2>
POST /api/v1/bundles/<tab>?entry=index.html&panel=<K2>
POST /api/v1/embeds/<tab>/<K2>     {"url": "https://..."} 或 {"html": "..."}
```

响应带 `key` / `key2` / `exists` / `panel_exists`，飞书提醒里也会带窗口 key。

网页包按 K2 分目录存：`<bundle 根>/<K1>/<K2>/`，页面路径
`/files/bundles/<K1>/<K2>/<入口页>`；没有 K2 时仍是 `<根>/<tab>/`（老路径不变）。
不这样分，同 tab 的第二个包会把第一个的目录替换掉，前一个窗口 404。

`embeds` 是「上传的第二种」：只往页里放一个窗口（iframe / 内联 HTML / 图片 URL），
不动整页。`kind` 支持 `iframe|html|markdown|image`；URL 必须是 `http(s)://` 或站内
`/` 开头。

## 九、对接只认 X-Token 的媒体服务

远端若不是 Async Dashboard（例如 `precious-server`，路由
`POST /api/v1/images/{task_key}`、`GET /api/v1/images/{task_key}`），client 可直接用：

- token 同时发 `X-Dashboard-Token`、`X-Ingest-Token`、`X-Token` 三个 header；
- 上传响应 `{id, task_key, filename, sha256, url_path}` 自动映射为
  `{ok, key, key2, count, images, url_path, sha256}`；列表 `{task_key, items}` 同理；
- 错误带标记：`auth_failed`（401）、`unsupported`（404，bundle/embed 附 `message`）、
  `bad_filename`（400 且提示文件名非法，远端只收 `字母数字 . _ -`，≤120）；
- `image list` 先问 `/api/v1/images?tab=`，遇到 404 自动退到 `/api/v1/images/<task_key>`。

这类服务不解包 zip，也没有 tabs/panels：会话式看板仍需 Async Dashboard 主站。
但**网页能上**——客户端先拍平成自包含单 HTML，再当 `text/html` 的 blob 传：

```bash
python -m async_dashboard web push --url https://precious.coze.site --token *** \
    --tab factor_rotation --file /tmp/factor_page.zip --name factor_page.html
python -m async_dashboard web get  --url https://precious.coze.site --token *** \
    --tab factor_rotation --name factor_page.html --out page.html --check \
    [--expect-sha256 <上传返回的 sha256>]
```

- `push` 回 `{ok, url_path, sha256, size_bytes, webpage:{entry, flattened,
  inlined:{css,js,img,css_url}, missing:[…]}}`；`missing` 只记录、不中断；
- `get` 回 `is_html` / `injected_by_host` / `sha256_match`（给了 expect 才有）：
  **宿主注入**（coze.site 会在取回 HTML 时插分析脚本并重排，实测 320,737 → 323,809）
  标 `injected_by_host: true`，不当作失败；二进制资源不受影响，md5 仍一致。

通知出口：`feishu.webhook`（仓外 secrets，和 center 同一份文件）或
`ASYNC_DASHBOARD_FEISHU_WEBHOOK`；同一个 (机器, key, 类型) 默认 **10 分钟**只提醒
一次（`duplicate_throttle`），避免客户端重试把飞书刷爆。关掉提醒：
`AsyncDashboard(duplicate_notify=False)`。
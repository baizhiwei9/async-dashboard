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
    "client_secret": ""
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

### 自检

```bash
python -m async_dashboard settings        # 从哪个文件读、有哪些段、哪些键有值（值打码）
GET /api/v1/health                        # 中心是否活着、是否需要鉴权
```

`settings` 输出里的口令/token 一律打成 `******`，不会回显明文。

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

手动立即清理（运维口，需 admin token）：

```bash
python -m async_dashboard image purge --url https://<中心> --token <token>
curl -X POST https://<中心>/api/v1/images/purge -H "X-Dashboard-Token: <token>"
```

返回 `{ok, removed, kept, scanned, failed, days, cutoff, retention_days}`。
`GET /api/v1/images` 的响应里也带 `retention_days`，页面上看图时能知道这条规则。

> 清理只影响服务端副本：客户端自己的 `out/` 与本地账本不动。图被清掉后如果要在页面上
> 再看，需要任务重新出图或客户端再 `image push` 一次。
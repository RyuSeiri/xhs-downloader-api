# XHS 小红书下载 API

基于 FastAPI 的小红书（Xiaohongshu / RedNote）作品解析与下载服务。  
支持单作品与批量提取、视频/图文/图集/Live Photo 下载、多 Cookie 池轮换、自动校验与 Playwright 浏览器登录刷新。

> 说明：小红书没有公开的稳定内容 API，页面结构与风控策略会持续变化。本项目通过"真实页面状态解析 + Cookie 池 + 限速退避 + 可选浏览器兜底"尽可能延长可用时间；任何**静态 Cookie 都不可能永久有效**，失效时请按下方"保持长期有效"章节更新登录状态。

## 相比旧版修复了什么

| 旧版问题 | 现在 |
|---|---|
| `_parse_page` 解析后不映射字段，任何情况都回落演示数据 | 正确解析 `window.__INITIAL_STATE__`（支持 `undefined`、嵌套花括号、字符串内特殊字符），真正映射作品字段 |
| 失败静默返回演示数据，调用方无法判断 | 失败返回明确的 HTTP 状态码 + `success=false` + `error_code`，不再伪造数据 |
| `.env` 中单个静态 Cookie 过期后全部失效 | 多 Cookie 池（`COOKIE` 可用换行或 `||` 分隔），失效/冷却自动轮换并持久化到 `data/cookies.json` |
| 批量/频繁请求触发 HTTP 461、406、跳登录页 | 461 立即停止并冷却，不重试；406/404 判定为 `xsec_token` 失效且不误伤 Cookie；全局限速 + 并发上限 + 指数退避 |
| 请求头错用 `Accept: application/json`、短链未解析、`index`/`skip` 被忽略 | 使用真实浏览器的文档型请求头；支持 `xhslink.com` 短链与跨域名重定向保留 Cookie；`index`/`skip` 生效 |
| `httpx` 的 `proxies=` 参数已移除、`PROXY=null` 被当成字符串 | 使用 `proxy=`，空值/`null` 统一处理；`MAX_RETRY` 真正生效 |
| 下载无重试、非流式、文件名未清理 | 流式下载 + 重试 + 临时文件原子替换 + 文件名清理 |
| `/xhs/batch` 请求体与测试脚本不一致（422） | 统一为 JSON 对象 `{"urls": [...]}`，逐项返回结果与错误 |

## 🚀 快速启动

需要 Python 3.10+。

### Windows

```bash
start.bat
```

### Linux / macOS

```bash
bash start.sh
```

### 手动启动

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
# 需要浏览器兜底或自动刷新 Cookie 时再执行（可选）
python -m playwright install chromium
python run_waitress.py
```

启动后访问：

- Swagger 文档：http://127.0.0.1:5556/docs
- 健康检查：http://127.0.0.1:5556/api/v1/health

## 🔑 保持长期有效（推荐配置）

按推荐程度排序，建议至少做到第 1、2 条：

### 1. 用浏览器登录脚本生成可自动刷新的登录态（最推荐）

```bash
python scripts/browser_login.py
```

- 会打开一个可见的 Chromium（使用持久化目录 `data/browser_profile`），在其中扫码/验证码登录。
- 检测到登录成功后自动把 Cookie 写入 `data/cookies.json`，正在运行的 API 会自动加载。
- 之后每 `COOKIE_CHECK_INTERVAL`（默认 1800 秒）后台会校验 Cookie，并尝试从这个浏览器配置里刷新最新 Cookie。
- 当平台要求重新登录（`LOGIN_REQUIRED`）时，重新运行一次本脚本即可；`data/browser_profile` 会保留登录态，通常可以维持较久。

### 2. 配置多个账号的 Cookie（多 Cookie 池）

`.env` 中的 `COOKIE` 支持多个 Cookie，用换行或 `||` 分隔：

```env
COOKIE=cookie1...
cookie2_without_newlines...
```

或

```env
COOKIE=a1=xxx; web_session=aaa || a1=yyy; web_session=bbb
```

- 同一个 `a1`（设备标识）视为同一槽位，重新登录会覆盖更新。
- 某个 Cookie 被重定向到登录页 / 返回 401 会被标记 `invalid`；触发 403/429/461 会进入冷却，冷却结束后自动恢复。
- 响应里的 `Set-Cookie`（如续期后的 `web_session`）会自动合并写回。
- 可通过 `POST /api/v1/cookies` 在线导入新 Cookie，`GET /api/v1/cookies/status` 查看池状态（不返回 Cookie 值）。

### 3. 使用稳定的国内网络出口

海外 IP 访问时，小红书常会跳转到 `www.rednote.com` 或直接要求登录。若服务器在海外，建议在 `.env` 中配置国内代理：

```env
PROXY=http://127.0.0.1:7890
# 或带认证
PROXY=http://user:pass@host:port
```

### 4. 控制请求频率，避免触发风控

- 保持 `REQUEST_INTERVAL=1.5`（或更高）、`MAX_CONCURRENCY=2`，批量单次不要超过 `BATCH_MAX_ITEMS=20`。
- 收到 `RISK_CONTROL`（HTTP 461/429）时按 `Retry-After` 等待，不要立刻重试；一个账号被强制登出前大约只有几十次读取额度，重要任务建议多准备几个账号。

### 5. 安装 Playwright 作为兜底（可选）

当普通 HTTP 请求因验证码/纯前端渲染拿不到数据时，可启用无头浏览器兜底。它也是 `scripts/browser_login.py` 和自动刷新的依赖：

```bash
pip install -r requirements.txt
python -m playwright install chromium
```

未安装 Playwright 时服务仍可正常工作，只是浏览器兜底会被跳过，日志中会有提示。

## 📡 API 一览

所有接口前缀 `/api/v1`。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 健康检查 + Cookie 池数量统计 |
| GET | `/config` | 当前配置（不含敏感信息） |
| POST | `/xhs/detail` | 提取单个作品；`download=true` 时同步下载 |
| POST | `/xhs/batch` | 批量提取，JSON：`{"urls": [...], "download": false}` |
| GET | `/cookies/status` | 查看 Cookie 池状态（公开、只读、已脱敏） |
| POST | `/cookies` | 导入 Cookie（需管理权限） |
| POST | `/cookies/refresh` | 立即校验并刷新 Cookie（需管理权限） |
| POST | `/test/echo` | 回显测试 |
| POST | `/test/xhs-demo` | 返回固定演示数据（仅验证连通性） |

### 单个作品提取

```bash
curl -X POST http://127.0.0.1:5556/api/v1/xhs/detail \
  -H "Content-Type: application/json" \
  -d '{"url": "https://www.xiaohongshu.com/explore/<作品ID>?xsec_token=<token>&xsec_source=pc_share", "download": false}'
```

请求体字段：

- `url`（必填）：作品链接或 App 分享文本，支持 `/explore/{id}`、`/discovery/item/{id}`、`/user/profile/{uid}/{id}`、`xhslink.com` / `xhslink.cn` 短链、24 位作品 ID。**请使用 App"分享 → 复制链接"得到的完整链接**，其中 `xsec_token` 必需且会过期。
- `download`：是否下载，默认 `false`。
- `index`：仅图文/图集生效，指定下载第几张，如 `[1, 3]` 或 `["1-3"]`。
- `cookie`：可选，自定义 Cookie；不传则走 Cookie 池。
- `proxy`：可选，自定义代理。
- `skip`：跳过已存在的本地文件，默认 `false`。

成功响应（`success=true`）包含 `作品ID`、`作品链接`、`作品标题`、`作品描述`、`作品类型`（视频/图文/图集）、`作品标签`、`发布时间`、点赞/评论/分享/收藏数量、`作者昵称`、`作者ID`、`作者链接`、`下载地址`、`图片地址`，Live Photo 作品还有 `动图地址`；`download=true` 时附加 `下载文件` 与 `下载状态`。

### 批量提取

```bash
curl -X POST http://127.0.0.1:5556/api/v1/xhs/batch \
  -H "Content-Type: application/json" \
  -d '{"urls": ["https://www.xiaohongshu.com/explore/<id1>?xsec_token=...", "https://www.xiaohongshu.com/explore/<id2>?xsec_token=..."]}'
```

响应包含 `data`（成功的作品列表）、`count`、`failed`、`errors`（每个失败项的错误码与原因）、`success`（全部成功时才为 `true`）。

### 导入 / 刷新 Cookie

写接口保护规则：

- 在 `.env` 设置 `ADMIN_API_KEY=你的密钥` 后，必须带请求头 `X-API-Key`；
- 未设置 `ADMIN_API_KEY` 时，只允许本机（`127.0.0.1` / `::1` / `localhost`）调用。

```bash
curl -X POST http://127.0.0.1:5556/api/v1/cookies \
  -H "Content-Type: application/json" \
  -H "X-API-Key: 你的密钥" \
  -d '{"cookie": "a1=...; web_session=...", "verify": true}'

curl -X POST http://127.0.0.1:5556/api/v1/cookies/refresh \
  -H "X-API-Key: 你的密钥"
```

### 错误码

失败时返回对应 HTTP 状态码，响应体为：

```json
{"message": "原因说明", "params": {...}, "data": null, "success": false, "error_code": "..."}
```

| HTTP | error_code | 含义与处理 |
|---|---|---|
| 400 | `INVALID_LINK` | 链接无效/短链解析失败，重新复制分享链接 |
| 404 | `NOTE_NOT_FOUND` | 作品已删除或不可见 |
| 404 | `XSEC_TOKEN_INVALID` | 链接缺少或过期的 `xsec_token`；重新复制完整链接，**不是 Cookie 问题** |
| 502 | `LOGIN_REQUIRED` | 没有可用 Cookie 或全部失效；更新 Cookie / 运行 `scripts/browser_login.py` |
| 503 | `RISK_CONTROL` | 触发风控（403/429/461）；按 `Retry-After` 等待，更换网络或账号 |
| 502 | `UPSTREAM_ERROR` | 上游超时/5xx/网络错误，已自动重试 |
| 502 | `PARSE_ERROR` | 页面已返回但未解析出数据（验证码、改版或区域限制） |
| 500 | `INTERNAL_ERROR` | 服务内部错误，查看日志 |

## 📝 配置说明（`.env`）

完整示例见 [.env.example](.env.example)。常用项：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `API_HOST` / `API_PORT` | `0.0.0.0` / `5556` | 监听地址与端口 |
| `ADMIN_API_KEY` | 空 | Cookie 写接口密钥；留空仅本机可写 |
| `COOKIE` | 空 | 一个或多个 Cookie，换行或 `||` 分隔 |
| `PROXY` | 空 | HTTP 代理，留空不使用 |
| `TIMEOUT` | `15` | 页面/接口请求超时（秒） |
| `MAX_RETRY` | `4` | 额外重试次数（总尝试至少覆盖池中每个 Cookie） |
| `REQUEST_INTERVAL` | `1.5` | 相邻上游请求最小间隔（秒） |
| `MAX_CONCURRENCY` | `2` | 同时进行的上游请求上限 |
| `RETRY_BACKOFF_BASE` / `RETRY_BACKOFF_MAX` | `1.0` / `20.0` | 退避基数与上限（秒） |
| `RISK_COOLDOWN` | `1800` | 403/429/461 后 Cookie 冷却秒数 |
| `COOKIE_COOLDOWN` | `300` | 普通失败（解析失败等）冷却秒数 |
| `BATCH_MAX_ITEMS` | `20` | 单次批量最大链接数 |
| `STATE_DIR` | `./data` | 状态目录（Cookie 池、浏览器配置） |
| `COOKIE_CHECK_INTERVAL` | `1800` | 后台校验/刷新间隔（秒），`0` 关闭 |
| `COOKIE_CHECK_DELAY` | `5` | 启动后首次后台检查延迟（秒） |
| `BROWSER_ENABLED` | `true` | 是否允许使用 Playwright |
| `BROWSER_FALLBACK` | `true` | HTTP 解析不到时用无头浏览器兜底 |
| `BROWSER_AUTO_REFRESH` | `true` | 后台检查时从浏览器登录配置刷新 Cookie |
| `BROWSER_HEADLESS` | `true` | 后台浏览器是否无头运行 |
| `BROWSER_PROFILE_DIR` | `./data/browser_profile` | 登录脚本使用的持久化浏览器目录 |
| `BROWSER_TIMEOUT` | `30` | 浏览器操作超时（秒） |
| `WORK_PATH` / `FOLDER_NAME` | `./` / `Download` | 下载根目录与子目录（文件保存到 `WORK_PATH/FOLDER_NAME/作者/标题_作品ID/`） |
| `DOWNLOAD_TIMEOUT` / `DOWNLOAD_RETRY` | `120` / `2` | 下载超时与重试 |
| `USER_AGENT` | Chrome 131 | 请求 UA，建议与浏览器版本一致 |
| `XHS_BASE_URL` / `XHS_HOME_URL` | `https://www.xiaohongshu.com` / `{base}/explore` | 上游地址 |

## 🧪 测试

```bash
pip install -r requirements-dev.txt
pytest
```

单元测试使用 `httpx.MockTransport` 模拟上游，不访问真实小红书，覆盖解析、Cookie 池、轮换/冷却/错误映射、短链、浏览器兜底、下载以及 HTTP 接口层。

服务启动后的冒烟测试：

```bash
python test_api.py
# 可选：用真实链接验证完整链路
TEST_XHS_URL="https://www.xiaohongshu.com/explore/<id>?xsec_token=..." python test_api.py
```

## ⚠️ 安全提示

- 旧版仓库提交过包含真实 Cookie 的 `.env`，且该 Cookie 已失效。现在 `.env`、`data/`、`downloads/`、`logs/` 已加入 `.gitignore`，并且 `.env` 已从 Git 跟踪中移除（本地文件保留）。如果曾经推送过旧 Cookie，请视为已泄露并在浏览器中退出该登录会话。
- `GET /api/v1/cookies/status`、`/health`、`/config` 和错误响应均不会返回 Cookie 值；请求参数中的 `cookie` 会被脱敏为 `***`。
- 本项目仅供个人学习研究使用，请遵守当地法律与平台服务条款，不要高频抓取。

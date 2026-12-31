# 🎬 如何稳定获取真实小红书数据

本项目现在会真正解析小红书页面中的 `window.__INITIAL_STATE__` 数据；**取不到时返回明确错误码，不再返回演示数据**。如果你遇到失败，可按下面的错误码和排查步骤处理。

## 先做这一步：用浏览器登录脚本生成 Cookie

```bash
pip install -r requirements.txt
python -m playwright install chromium
python scripts/browser_login.py
```

- 在弹出的浏览器中完成登录（扫码或手机号验证码）。
- 脚本检测到登录成功后会写入 `data/cookies.json`，正在运行的 API 会自动加载。
- 登录状态保存在 `data/browser_profile`，API 后台任务（默认每 30 分钟）会尝试用它刷新 Cookie；当平台要求重新登录时，重新运行本脚本即可。

不想用 Playwright 时，也可以手动把浏览器 Cookie 粘贴到 `.env` 的 `COOKIE=` 后面；多个账号的 Cookie 用换行或 `||` 分隔。手动 Cookie 同样会过期，需定期更新。

## 错误码排查表

| error_code | HTTP | 原因 | 解决办法 |
|---|---|---|---|
| `INVALID_LINK` | 400 | 不是小红书链接，或短链失效 | 使用 App「分享 → 复制链接」重新复制完整链接 |
| `XSEC_TOKEN_INVALID` | 404 | 链接缺少 `xsec_token`，或 `xsec_token` 已过期/不匹配（有时伴随 406 或 HTTP 200 的 `/404` 页面） | 重新复制**完整**分享链接（必须带 `xsec_token`）；这不是 Cookie 问题，Cookie 不会被惩罚 |
| `NOTE_NOT_FOUND` | 404 | 作品被删除、设为私密或地区不可见 | 换一个作品确认 |
| `LOGIN_REQUIRED` | 502 | Cookie 池为空、全部 Cookie 未登录/已失效，或请求被重定向到登录页 | 运行 `scripts/browser_login.py` 或通过 `POST /api/v1/cookies` 导入新 Cookie |
| `RISK_CONTROL` | 503 | 触发风控：HTTP 403 / 429 / 461（安全验证/强制登出），或海外网络异常 | 等待 `Retry-After` 秒（默认 1800）后再试；更换出口 IP/代理；增加账号分散请求 |
| `UPSTREAM_ERROR` | 502 | 网络超时、连接失败或上游 5xx | 已自动退避重试；检查网络/代理，或适当增大 `TIMEOUT`、`MAX_RETRY` |
| `PARSE_ERROR` | 502 | 页面已返回但未解析到作品数据，可能是验证码、页面改版或区域限制 | 确认已安装 Playwright（启用浏览器兜底）；更新代码；切换国内网络 |

## 常见问题

### Q: 为什么以前总是返回演示数据？

旧版 `_parse_page` 解析后没有映射字段，并且用非贪婪正则匹配嵌套 JSON，失败后无条件回落到 `_get_demo_data()`。现在解析器使用括号配对 + `undefined` 转 `null`，正确映射视频/图文/图集/Live Photo；解析失败会直接报错。

### Q: 为什么链接昨天能用今天不行了？

- `xsec_token` 有有效期，过期后页面会返回 406 或跳 `/404`，需要重新复制分享链接。
- Cookie 也会过期或被风控强制登出（HTTP 461）。使用 Cookie 池 + 浏览器登录脚本自动刷新可以显著延长可用时间，但无法保证永久有效。

### Q: 会不会越重试越容易被封？

- HTTP 461/471 不重试：立即冷却当前 Cookie 并返回 `RISK_CONTROL`。
- 406/404 不重试也不惩罚 Cookie。
- 只有网络错误、5xx、429 会在退避后重试；多 Cookie 池会按最久未使用轮换。
- 默认限速 `REQUEST_INTERVAL=1.5` 秒、并发 2；批量请控制在 20 条以内，账号少时进一步降低频率。

### Q: 海外服务器总是跳转到 rednote.com 或登录页怎么办？

配置国内 HTTP 代理：`.env` 中设置 `PROXY=http://host:port`。请求跨域名重定向时会保留 Cookie 头，但登录态本身通常与出口 IP 绑定，固定使用同一出口更稳定。

### Q: 如何确认 Cookie 池当前状态？

```bash
curl http://127.0.0.1:5556/api/v1/cookies/status
```

返回每个 Cookie 的 `status`（`active` / `cooldown` / `invalid`）、`last_ok`、`last_error`、`cooldown_remaining` 等，不包含 Cookie 值。也可以调用 `POST /api/v1/cookies/refresh` 立即校验并尝试从浏览器配置刷新（远程调用需配置 `ADMIN_API_KEY` 并带 `X-API-Key` 头）。

### Q: 能下载作品文件吗？

`POST /api/v1/xhs/detail` 请求体中设置 `"download": true`，文件保存到 `WORK_PATH/FOLDER_NAME/作者/标题_作品ID/`。`index` 可指定图集序号（如 `[1,3]` 或 `["1-3"]`），`skip: true` 跳过已下载文件。下载失败不会影响作品数据返回，结果中的 `下载状态` 会标明成功/部分成功/失败。

## 相关配置速查

| 参数 | 说明 | 示例 |
|---|---|---|
| `COOKIE` | 一个或多个 Cookie（换行或 `||` 分隔） | `a1=...; web_session=...` |
| `PROXY` | 代理地址（留空不使用） | `http://127.0.0.1:7890` |
| `ADMIN_API_KEY` | Cookie 写接口密钥；留空仅本机可写 | 随机长字符串 |
| `REQUEST_INTERVAL` | 相邻请求最小间隔（秒） | `1.5` |
| `MAX_CONCURRENCY` | 上游并发上限 | `2` |
| `MAX_RETRY` | 额外重试次数 | `4` |
| `RISK_COOLDOWN` | 风控后 Cookie 冷却秒数 | `1800` |
| `COOKIE_CHECK_INTERVAL` | 后台校验/刷新间隔（秒），0 关闭 | `1800` |
| `BROWSER_FALLBACK` | 是否用无头浏览器兜底解析 | `true` |
| `BROWSER_AUTO_REFRESH` | 是否从浏览器配置自动刷新 Cookie | `true` |
| `BATCH_MAX_ITEMS` | 单次批量最大链接数 | `20` |

完整配置见 [.env.example](.env.example)。

## ⚠️ 法律提示

- 爬取小红书数据前，请检查当地法律和小红书的服务条款
- 仅用于个人学习研究，不用于商业目的
- 遵守爬虫礼仪，控制频率，不对服务器造成压力

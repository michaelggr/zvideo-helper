# 极影视助手 · 单功能版（zvideo-helper）

把 MoviePilot v2 里的 **极影视助手（ZvideoHelper）** 插件拆出来做成的独立单功能服务，**只保留极影视助手的功能**，不再需要整套 MoviePilot。

- 极影视（ZSpace 影视）↔ 豆瓣：把极影视的「在看 / 已看」同步到豆瓣，把豆瓣评分写回极影视
- 内置 **CookieCloud 兼容服务端**（与 MoviePilot v2.2.4 的 `/cookiecloud` 接口一致），浏览器里的 CookieCloud 插件直接上传豆瓣 Cookie，配置原样沿用
- 带一个简洁的 Web 管理面板：状态、配置、立即执行、日志、Cookie 测试

## 功能（与原插件 v1.6 一一对应）

| 原插件配置/行为 | 本服务 |
| --- | --- |
| `enabled` 启用插件 | 一致 |
| `cron` 执行周期（默认 `0 0 * * *`） | **改为 `23 3 * * *`**，避开整点请求高峰（见下节） |
| `sync_douban_status` 同步在看/已看至豆瓣 | 一致 |
| `use_douban_score` 使用豆瓣评分（关闭则 TMDB） | 一致 |
| `douban_score_update_days` 评分更新周期（天） | 一致 |
| `notify` 开启通知 | 保留，改为企微群机器人 / 邮件（默认关） |
| `onlyonce` 立即运行一次 | 勾选保存即立刻运行一轮，随后自动复位 |
| `clean_cache` 清理缓存数据 | 勾选保存后先清空已处理缓存再执行 |
| `db_path` 极影视数据库路径（默认 `/zvideo/zvideo.db`） | 一致 |
| `cookie` 手动豆瓣 Cookie（留空走 CookieCloud） | 一致 |
| `plugindata.zvideohelper`（已处理条目缓存） | `/data/cache.json`，迁移时原样导入 |

## CookieCloud

- 服务端接口（与 MoviePilot v2.2.4 `app/api/servcookie.py` 兼容，支持 gzip 请求体）：
  - `POST /cookiecloud/update`：`{"uuid","encrypted","crypto_type"?}` → 存入 `/data/cookies/<uuid>.json`
  - `GET /cookiecloud/get/<uuid>`：返回 `{"encrypted": ...}`
  - `POST /cookiecloud/get/<uuid>`：`{"password"}` → 返回解密后的数据
  - 同时兼容标准路径 `/update`、`/get/<uuid>`
- 浏览器 CookieCloud 插件里的服务地址**不用改**：默认 compose 继续监听 `43000`，路径仍是 `/cookiecloud`
- 客户端：读取 `/data/cookies/<KEY>.json` → `md5(KEY-PASSWORD)[:16]` 派生的 CryptoJS 密钥解密（兼容 `legacy` 与 `aes-128-cbc-fixed`）→ 直接按 `cookie_data` 结构化汇总 `douban.com` 的 Cookie（不再用 `SimpleCookie` 解析，避免特殊字符字段被截断）
- 每次任务按「手动 Cookie > 服务端会话 > CookieCloud 种子」的优先级取 Cookie（详见下一节）

## 豆瓣登录态：服务端会话 + 低频保活（v1.1.0）

先说结论：**豆瓣没有公开的“续期 cookie”接口**。`dbcl2` 是登录时下发的凭证（浏览器里约 30 天过期），`ck` 是会话级短令牌；CookieCloud 只是把浏览器里的 Cookie 搬过来，**浏览器不开就不会更新**，它本身并不能保证续期。所以本服务做了三件事，把“每天开浏览器”降成“失效时重新登录一次”：

1. **服务端会话自持**：首次（或换号）从 CookieCloud 导入一份种子到 `/data/session.json`，之后任务只读服务端会话。CookieCloud 不可用（浏览器没开、文件被删、解密失败）时照常工作。
2. **自动吸收 Set-Cookie**：每次和豆瓣交互（搜索 / 写状态 / 保活）都会把响应里的新 Cookie（`ck`、`bid`、`ll`、`frodotk`、`dbcl2` 等）合并回会话；已有 `ck` 时不再额外访问首页。
3. **低频保活**：每天 09:23 起随机延后最多 1 小时，**仅当最近 `keepalive_interval_hours`（默认 24 小时，最小 6 小时）内没有任何豆瓣请求时**，才访问一次 `https://www.douban.com/mine/` 检查登录态（302 → `/people/<uid>/` 为有效）。也就是说通常**每天至多 1 个请求**；当天任务本身已经访问过豆瓣则完全跳过。检测到失效 → 标记失效、暂停任务、面板提示 + 可选 Webhook；检测到风控 → 冷却 6 小时不重试。浏览器重新登录后 CookieCloud 上传的新 `dbcl2` 会被自动识别并替换会话，也可以把浏览器 Cookie 整段粘贴到面板「豆瓣 Cookie」（优先于会话）。

**稳定性预期（实话）**：只要豆瓣服务端 session 不主动作废（修改密码、退出登录、触发风控），活跃访问下可维持较长时间。`dbcl2` 的 30 天是浏览器端过期时间，服务端是否仍认由豆瓣决定，本服务**不会**因本地到期就丢弃 Cookie，而是继续低频探活；面板显示的“到期/剩余天数”仅作参考，真正以「检测登录态」结果为准。真失效时没有绕过办法，只能重新登录一次（这正是豆瓣安全机制本身）。

**降低风控**：写“在看/已看”请求同样按 `query_interval` 限速并加 0~30% 随机抖动；单次任务最多 `max_queries_per_run`（默认 120）个请求，超出自动顺延到下次；风控冷却随连续触发递增（30 分钟 → 2 小时 → 6 小时 → 12 小时）；登录失效后直接暂停任务，不做无效重试。

## 相比原插件的改进

1. **修复 `malformed JSON` 崩溃**：原插件写回评分时 `JSON_EXTRACT(meta_info, ...)` 遇到任意一条非法 JSON 就整个任务失败；现在逐条解析容错 + `json_valid()` 保护。
2. **豆瓣风控保护**：识别 403 / 验证码 / `sec.douban.com` 异常页，立即中止本轮并冷却（30 分钟起逐次递增），不会继续把上千条请求打出去（原插件失败后仍会继续刷）；日志明确写出剩余条数，下次续跑。
3. **标题匹配校验**：原插件搜索后无脑取第一条结果，曾把「尸兄 第 1 季」匹配成《行尸之惧 第一季》、《灵境行者 第 1 季》匹配成《火线 第一季》。现在会归一化标题（中文数字/标点/空格），按“完全相同 > 互为包含 > 相似度 ≥ 0.75”挑选，匹配不上就跳过并记录候选，宁缺毋滥。
4. **请求节奏控制**：原插件每次固定 `sleep(10)` 且写“在看/已看”时连发不做间隔；本服务对搜索和写状态**所有**豆瓣请求统一按 `query_interval`（默认 10 秒）+ 0~30% 随机抖动限速，并支持单次任务请求上限与超额顺延。
5. **不依赖浏览器的 Cookie 会话**：服务端保存 Cookie、自动吸收 Set-Cookie、每日至多 1 次低频探活、失效/风控自动停并提醒（见上一节）。
6. **Cookie 状态可视化**：面板显示登录态（有效/失效/尚未检测）、UID、`dbcl2` 到期参考、上次豆瓣访问、上次保活结果，并可一键「检测登录态」「测试豆瓣 Cookie」。
7. **配置与缓存无损迁移**：`config.json` 与原插件配置字段同名同义，`cache.json` 与原 `plugindata` 一致。
8. **直连豆瓣**：原 MoviePilot 容器通过 `PROXY_HOST=http://192.168.0.14:7890` 走代理访问豆瓣，出口 IP 被豆瓣风控后几乎全部搜索失败；本服务默认直连（NAS 家庭宽带出口），实测搜索恢复正常。如确需代理可在 compose 里自行加 `HTTP_PROXY`/`HTTPS_PROXY`。

### 新增配置项（不影响原插件字段）

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `query_interval` | 10 | 两次豆瓣请求的基础间隔秒数（另加 0~30% 随机抖动） |
| `max_queries_per_run` | 120 | 单次任务最多发出的豆瓣请求数，0 表示不限；超出部分下次继续 |
| `keepalive_enabled` | true | 是否开启每日低频登录态保活 |
| `keepalive_interval_hours` | 24 | 保活最小间隔（小时，最小 6）；期间有过任何豆瓣访问就跳过 |
| `webhook_url` | 空 | 企微群机器人 Webhook 地址；留空则用内置默认群机器人 |
| `notify_level` | `important` | 通知级别：`all` 每次任务都推 / `important` 仅失败与异常（推荐）/ `failure` 仅失败 |
| `random_delay_minutes` | 60 | 定时任务触发后随机延后上限（分钟），避开整点请求扎堆；0 = 不随机 |
| `email_notify` | false | 是否额外发邮件（163 邮箱 SMTP） |
| `email_sender` / `email_password` / `email_receiver` | 空 | 邮件发件邮箱 / 163 客户端授权码 / 收件邮箱；也可用 `EMAIL_SENDER`、`EMAIL_PASSWORD`、`EMAIL_RECEIVER`、`EMAIL_NOTIFY` 环境变量注入（优先级高于 `config.json`） |

## 定时策略：避开整点高峰（v1.2.0）

原插件的 `cron` 是 `0 0 * * *`，即**每天零点整**发起一批豆瓣请求。整点是全网请求最扎堆的时刻，同一出口 IP 在 0 点集中搜索/写状态，很容易被豆瓣风控盯上。

v1.2.0 改为：

- 触发时刻 `23 3 * * *`（凌晨 3:23）；
- 再叠加 `random_delay_minutes=60` 的随机延后（APScheduler `jitter`，`uniform(0, 3600)` 秒）；
- 实际执行时间每天落在 **03:23 ~ 04:23** 之间且逐日不同，既避开整点，也避免形成固定行为指纹；
- 登录态保活同样是 `09:23 + jitter(0~60min)`，且当天任务若已访问过豆瓣就整次跳过。

> 踩坑记录：APScheduler 的 `jitter` 必须设在 **Trigger 实例**上（`trigger.jitter = 3600`）；
> 通过 `add_job(..., jitter=...)` 传参在 trigger 已是实例时会被**静默忽略**，随机延后形同虚设。

## 通知（v1.2.0）

复用同 NAS 上 `sw-auto-redeem` 项目已有的两套通道，配置可直接复用：

| 通道 | 实现 | 用途 |
| --- | --- | --- |
| 企微群机器人 | `POST https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...` | 推事件：任务失败、豆瓣风控中断、登录态失效/恢复 |
| 163 邮箱 SMTP | `smtplib.SMTP_SSL('smtp.163.com', 465)` | 每日汇总或与企微并行 |

- 群机器人只校验 `key`、不校验企业可信 IP，家庭宽带换 IP 不受影响；
- 通知失败只记日志，**绝不阻断主流程**；
- `notify_level=important`（默认）下，正常完成的任务不打扰，只在需要人关注时推送；
- 面板提供「发送测试通知」按钮，可分别验证企微与邮件两条链路。

环境变量注入（推荐，凭据不落 `config.json`）：

```yaml
environment:
  - EMAIL_NOTIFY=true
  - EMAIL_SENDER=a@163.com
  - EMAIL_PASSWORD=你的163客户端授权码
  - EMAIL_RECEIVER=a@b.com
  - WECOM_WEBHOOK=https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...
```

## 部署（极空间 ZSpace）

```bash
# 项目目录：/nvme12/my/data/docker/zvideo-helper
# 目录内容：Dockerfile、requirements.txt、app/、docker-compose.yml、data/
docker compose up -d --build
```

- 端口：`43000 -> 8000`（Web 管理 + CookieCloud，沿用原 MoviePilot 43000）；`23002 -> 8000`（可选，沿用原 API 端口）
- 挂载：`./data -> /data`（配置/缓存/CookieCloud 上传数据/日志）；`/zspace/zsrp/sqlite/zvideo -> /zvideo`（极影视数据库）
- 打开 `http://<NAS-IP>:43000/` 即是管理面板

## 数据目录 `/data`

| 文件 | 说明 |
| --- | --- |
| `config.json` | 配置（字段同插件 config + cookiecloud 配置） |
| `cache.json` | 已处理条目缓存（title → `do`/`collect`），等价于原 `plugindata.zvideohelper` |
| `cookies/<KEY>.json` | 浏览器 CookieCloud 插件上传的加密数据（仅首次/换号时作种子） |
| `session.json` | 服务端豆瓣会话（Cookie、登录态、dbcl2 到期参考、保活记录） |
| `state.json` | 最近运行结果 |
| `logs/app.log` | 运行日志（5MB×5 轮转） |

## 目录结构

```
zvideo-helper/
├── app/
│   ├── main.py          # Flask 入口：页面 / API / CookieCloud 服务端
│   ├── config.py        # 配置读写（含环境变量兼容）
│   ├── cookiecloud.py   # CookieCloud 服务端存储 + 客户端解密/取豆瓣 Cookie（种子/换号识别）
│   ├── session.py       # 服务端豆瓣会话持久化（/data/session.json）与登录态摘要
│   ├── douban.py        # 豆瓣搜索 / 写观影状态 / 登录态检测 / 风控识别
│   ├── zvideo.py        # 极影视数据库读写（含限速抖动与单次请求上限）
│   ├── runner.py        # 任务串行执行、低频保活、状态汇总、通知
│   ├── scheduler.py     # APScheduler 定时（含 jitter 随机延后）
│   ├── notify.py        # 企微群机器人 Webhook + 163 邮箱 SMTP 通知
│   ├── store.py         # cache.json / state.json
│   ├── logutil.py       # 日志
│   └── templates/index.html
├── Dockerfile
├── docker-compose.yml
└── requirements.txt
```

## 免责声明

本项目仅为个人自用的插件拆分版，核心逻辑来自 [MoviePilot-Plugins](https://github.com/jxxghp/MoviePilot-Plugins) 的 ZvideoHelper 插件（作者 DzAvril）与 MoviePilot 的 CookieCloud 实现，遵循原项目开源协议；请勿用于商业用途。

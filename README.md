# 极影视助手 · 单功能版（zvideo-helper）

把 MoviePilot v2 里的 **极影视助手（ZvideoHelper）** 插件拆出来做成的独立单功能服务，**只保留极影视助手的功能**，不再需要整套 MoviePilot。

- 极影视（ZSpace 影视）↔ 豆瓣：把极影视的「在看 / 已看」同步到豆瓣，把豆瓣评分写回极影视
- 内置 **CookieCloud 兼容服务端**（与 MoviePilot v2.2.4 的 `/cookiecloud` 接口一致），浏览器里的 CookieCloud 插件直接上传豆瓣 Cookie，配置原样沿用
- 带一个简洁的 Web 管理面板：状态、配置、立即执行、日志、Cookie 测试

## 功能（与原插件 v1.6 一一对应）

| 原插件配置/行为 | 本服务 |
| --- | --- |
| `enabled` 启用插件 | 一致 |
| `cron` 执行周期（默认 `0 0 * * *`） | 一致，Asia/Shanghai |
| `sync_douban_status` 同步在看/已看至豆瓣 | 一致 |
| `use_douban_score` 使用豆瓣评分（关闭则 TMDB） | 一致 |
| `douban_score_update_days` 评分更新周期（天） | 一致 |
| `notify` 开启通知 | 保留为可选 Webhook（默认关） |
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
- 每次任务开始都会重新读取最新上传的 Cookie，并访问一次豆瓣首页刷新 `ck`

## 相比原插件的改进

1. **修复 `malformed JSON` 崩溃**：原插件写回评分时 `JSON_EXTRACT(meta_info, ...)` 遇到任意一条非法 JSON 就整个任务失败；现在逐条解析容错 + `json_valid()` 保护。
2. **豆瓣风控保护**：识别 403 / 验证码 / `sec.douban.com` 异常页，立即中止本轮并进入 30 分钟冷却，不会继续把上千条请求打出去（原插件失败后仍会继续刷）；日志明确写出剩余条数，下次续跑。
3. **标题匹配校验**：原插件搜索后无脑取第一条结果，曾把「尸兄 第 1 季」匹配成《行尸之惧 第一季》、《灵境行者 第 1 季》匹配成《火线 第一季》。现在会归一化标题（中文数字/标点/空格），按“完全相同 > 互为包含 > 相似度 ≥ 0.75”挑选，匹配不上就跳过并记录候选，宁缺毋滥。
4. **请求节奏控制**：原插件每次固定 `sleep(10)`；本服务按 `query_interval`（默认 10 秒）控制两次请求的最小间隔，不再无谓多等，也可在界面调整。
5. **Cookie 状态可视化**：面板直接显示浏览器最近上传时间、CookieCloud 数据时间、是否包含 `dbcl2` 登录态，并可一键「测试豆瓣 Cookie」。
6. **配置与缓存无损迁移**：`config.json` 与原插件配置字段同名同义，`cache.json` 与原 `plugindata` 一致。
7. **直连豆瓣**：原 MoviePilot 容器通过 `PROXY_HOST=http://192.168.0.14:7890` 走代理访问豆瓣，出口 IP 被豆瓣风控后几乎全部搜索失败；本服务默认直连（NAS 家庭宽带出口），实测搜索恢复正常。如确需代理可在 compose 里自行加 `HTTP_PROXY`/`HTTPS_PROXY`。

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
| `cookies/<KEY>.json` | 浏览器 CookieCloud 插件上传的加密数据 |
| `state.json` | 最近运行结果 |
| `logs/app.log` | 运行日志（5MB×5 轮转） |

## 目录结构

```
zvideo-helper/
├── app/
│   ├── main.py          # Flask 入口：页面 / API / CookieCloud 服务端
│   ├── config.py        # 配置读写（含环境变量兼容）
│   ├── cookiecloud.py   # CookieCloud 服务端存储 + 客户端解密/取豆瓣 Cookie
│   ├── douban.py        # 豆瓣搜索 / 写观影状态 / 风控识别
│   ├── zvideo.py        # 极影视数据库读写（原插件核心逻辑）
│   ├── runner.py        # 任务串行执行、状态汇总、通知
│   ├── scheduler.py     # APScheduler 定时
│   ├── store.py         # cache.json / state.json
│   ├── logutil.py       # 日志
│   └── templates/index.html
├── Dockerfile
├── docker-compose.yml
└── requirements.txt
```

## 免责声明

本项目仅为个人自用的插件拆分版，核心逻辑来自 [MoviePilot-Plugins](https://github.com/jxxghp/MoviePilot-Plugins) 的 ZvideoHelper 插件（作者 DzAvril）与 MoviePilot 的 CookieCloud 实现，遵循原项目开源协议；请勿用于商业用途。

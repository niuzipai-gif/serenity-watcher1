# Serenity Watcher — Render 部署版

部署在 Render.com 的 Cron Job,每 6 小时自动抓取 Serenity 推文并推送到 QQ。

## 与本地版的区别

| 维度 | 本地版 (`watcher_aleabito.py`) | Render 版 (`watcher_render.py`) |
|---|---|---|
| 抓取 | aleabito API + Playwright 兜底 | aleabito API (纯 requests) |
| 翻译 | MiniMax API 直连 | MiniMax API 直连 |
| 推送 | `hermes send --to qqbot` | QQ Bot HTTP API 直连 |
| 依赖 | Python + Playwright + hermes CLI | Python + requests |
| 运行 | 电脑开机常驻 | Render 云端,电脑关机也跑 |

## 部署步骤

### 1. 推送代码到 GitHub

把 `serenity-watcher/` 目录推到一个 GitHub 仓库 (公开或私有都行)。

### 2. 在 Render 创建 Cron Job

1. 登录 https://dashboard.render.com
2. **New +** → **Cron Job**
3. 配置:
   - **Name**: `serenity-watcher`
   - **Language**: Python 3
   - **Build Command**: `pip install -r serenity-watcher/requirements.txt`
   - **Start Command**: `python serenity-watcher/watcher_render.py --once`
   - **Schedule**: `0 */6 * * *` (每 6 小时,UTC 时间)
   - **Instance Type**: Free 或 Starter ($0.05/h)

### 3. 配置环境变量

在 Render Cron Job 的 **Environment** 标签页添加:

| Key | Value |
|---|---|
| `QQ_APP_ID` | `1903996954` |
| `QQ_CLIENT_SECRET` | `jNo23qQmuoVyDE0Y` |
| `QQBOT_HOME_CHANNEL` | `D089B421F6EF72FA3260613CD170D9AE` |
| `MINIMAX_CN_API_KEY` | `sk-cp-r_68W7XvUYclRvcSpfcA8yB-...` (你的 MiniMax key) |

### 4. 测试

- **手动触发**: Render Dashboard → Cron Job → **Trigger Run**
- **看日志**: Dashboard → Logs

### 5. 本地测试 (可选)

```bash
cd "d:/AI Model/hermes/serenity-watcher"

# DRY RUN (不真推 QQ,只打印)
set WATCHER_DRY_RUN=1
python watcher_render.py --once

# 真推 (需要本地有 .env 或环境变量)
python watcher_render.py --once
```

## 注意事项

- **SQLite 持久化**: Render Cron Job 的磁盘是临时的,每次运行后 `seen_tweets.db` 会丢失。这会导致重复推送已发过的推文。
  - **解决方案 A** (推荐): 用 Render Disk (付费,Starter 套餐 $1/月)
  - **解决方案 B** (免费): 接受偶尔重复,因为 aleabito 只返回最新 80 条,6 小时内不会重复
  - **解决方案 C**: 改用 Supabase/Neon 等免费 PostgreSQL 替代 SQLite

- **QQ 频道消息长度限制**: 单条 4000 字符,超长会自动截断

- **时区**: Render Cron 用 UTC,`0 */6 * * *` 对应北京时间 06:00 / 12:00 / 18:00 / 00:00

# Serenity Watcher

Serenity (@aleabitoreddit) 推文监控 + QQ Bot 推送。

## 文件说明

| 文件 | 用途 |
|---|---|
| `watcher_render.py` | **Render 云端版** — 每 6 小时 cron,QQ Bot HTTP 直连 |
| `watcher_aleabito.py` | 本地版 — 依赖 hermes CLI + Playwright |
| `requirements.txt` | Render 版 Python 依赖 (仅 requests) |
| `RENDER_DEPLOY.md` | Render 部署完整指南 |

## Render 部署

详见 [RENDER_DEPLOY.md](./RENDER_DEPLOY.md)

快速配置:
- **Build**: `pip install -r requirements.txt`
- **Start**: `python watcher_render.py --once`
- **Schedule**: `0 */6 * * *` (每 6 小时)

环境变量:
```
QQ_APP_ID=...
QQ_CLIENT_SECRET=...
QQBOT_HOME_CHANNEL=...
MINIMAX_CN_API_KEY=...
```

## 本地测试

```bash
# DRY RUN (不真推)
WATCHER_DRY_RUN=1 python watcher_render.py --once
```

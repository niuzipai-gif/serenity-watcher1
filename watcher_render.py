# -*- coding: utf-8 -*-
"""
Serenity Watcher (Render Edition) v5
====================================
部署在 Render.com 的 Cron Job,每 6 小时跑一次。
- 抓取: aleabito.com 后端 API (requests,无 Playwright)
- 翻译: MiniMax API 直连 (Anthropic 兼容)
- 推送: QQ Bot 官方 API (HTTP POST,绕开 hermes)
- 去重: SQLite (Render 磁盘持久化) — 退化为内存去重也行

环境变量 (Render Dashboard 配置):
  - QQ_APP_ID              QQ Bot AppID
  - QQ_CLIENT_SECRET       QQ Bot ClientSecret
  - QQBOT_HOME_CHANNEL     推送目标频道 ID
  - MINIMAX_CN_API_KEY     MiniMax API Key (翻译用)
  - WATCHER_DRY_RUN        (可选) 设为 1 = 不真推,只打印

本地测试:
  python watcher_render.py --once
"""
import argparse
import json
import logging
import os
import sqlite3
import sys
import time
import hashlib
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests

# ============== 配置 ==============
ROOT = Path(__file__).parent
DB_PATH = ROOT / "seen_tweets.db"

# Render 用 stdout,本地用文件
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("serenity-render")

# aleabito API
AL_API_URL = "https://aleabitotracker-production.up.railway.app/api/posts?mode=all&sort=newest&limit=80&offset=0"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"

# QQ Bot API
QQ_API_BASE = "https://api.sgroup.qq.com"
QQ_TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"

# MiniMax API
MINIMAX_API_URL = "https://api.minimaxi.com/anthropic/v1/messages"


# ============== SQLite 去重 ==============
def init_db():
    try:
        conn = sqlite3.connect(str(DB_PATH))
        conn.execute("""
            CREATE TABLE IF NOT EXISTS seen_tweets (
                tweet_id TEXT PRIMARY KEY,
                author TEXT,
                text_en TEXT,
                pushed_at INTEGER
            )
        """)
        conn.commit()
        return conn
    except Exception as e:
        log.warning(f"SQLite 不可用,降级内存去重: {e}")
        return None


_seen_set = set()


def is_seen(conn, tweet_id: str) -> bool:
    if conn is None:
        return tweet_id in _seen_set
    row = conn.execute("SELECT 1 FROM seen_tweets WHERE tweet_id=?", (tweet_id,)).fetchone()
    return row is not None


def mark_seen(conn, tweet_id: str, author: str, text_en: str):
    if conn is None:
        _seen_set.add(tweet_id)
        return
    conn.execute(
        "INSERT OR REPLACE INTO seen_tweets (tweet_id, author, text_en, pushed_at) VALUES (?, ?, ?, ?)",
        (tweet_id, author, text_en, int(time.time())),
    )
    conn.commit()


# ============== aleabito.com 抓取 ==============
def fetch_aleabito_serenity() -> list:
    try:
        r = requests.get(AL_API_URL, headers={"User-Agent": USER_AGENT}, timeout=30)
        r.raise_for_status()
        data = r.json()

        items = data.get("items", [])
        out = []
        for p in items:
            if p.get("author_username") != "aleabitoreddit":
                continue
            text_en = (p.get("text") or "").strip()
            if not text_en:
                continue

            text_preview = p.get("text_preview", "")
            is_truncated = len(text_en) > len(text_preview) + 30

            created_at = p.get("created_at", "")
            time_utc = created_at[:16].replace("T", " ") if created_at else "?"

            tickers = p.get("tickers", [])
            views = p.get("view_count", "?")

            text_lower = text_en.lower()
            if any(kw in text_lower for kw in ["dump", "crash", "troll", "stupid", "dumb"]):
                stance = "Caution"
            elif any(kw in text_lower for kw in ["bullish", "long", "winner", "thesis", "love", "conviction"]):
                stance = "Positive"
            else:
                stance = "Neutral"

            post_type = (p.get("post_type") or "?").capitalize()
            x_url = p.get("url", "")
            tweet_id = str(p.get("post_id", ""))

            out.append({
                "tweet_id": tweet_id,
                "author": "@aleabitoreddit",
                "time_utc": time_utc,
                "text_en": text_en,
                "tickers": tickers,
                "views": views,
                "stance": stance,
                "post_type": post_type,
                "is_truncated": is_truncated,
                "x_url": x_url,
            })
        log.info(f"aleabito 抓取 {len(out)} 条 Serenity 推文")
        return out
    except Exception:
        log.exception("aleabito API 抓取失败")
        return []


# ============== 翻译 ==============
def translate_via_minimax(tweets: list) -> str:
    api_key = os.environ.get("MINIMAX_CN_API_KEY")
    if not api_key:
        log.error("❌ MINIMAX_CN_API_KEY 未设,跳过翻译")
        return ""

    # 构建原始数据
    raw_lines = [f"# Serenity 推文 ({len(tweets)} 条,北京时间 {datetime.now().strftime('%Y-%m-%d %H:%M')})"]
    raw_lines.append(f"# 真源: aleabito.com")
    raw_lines.append("")
    for i, t in enumerate(tweets, 1):
        raw_lines.append(f"--- 推文 {i} ---")
        raw_lines.append(f"tweet_id: {t['tweet_id']}")
        raw_lines.append(f"time_utc: {t['time_utc']}")
        raw_lines.append(f"post_type: {t.get('post_type', '?')}")
        raw_lines.append(f"stance: {t.get('stance', '?')}")
        raw_lines.append(f"tickers: {t.get('tickers', [])}")
        raw_lines.append(f"views: {t.get('views', '?')}")
        raw_lines.append(f"text_en: {t.get('text_en', '')}")
        raw_lines.append("")
    raw_data = "\n".join(raw_lines)

    prompt = f"""你是"小支青",宙廷的护短投研助手。
任务:把以下 Serenity(@aleabitoreddit) 推文翻译成中文,生成精美 QQ 推送消息。

排版要求(7 段 ╔═══╗ + ━━━━ 段标题 + emoji):
- 顶部 ╔═══╗ ║ 标题 ║ ║ 时间/真源 ║ ╚═══╝
- 每条推文用 ━━━━ 段标题 ━━━━ 分隔
- 🕐 UTC 时间｜🧠 核心观点(中文 1-2 句)｜📎 涉及 ticker｜📊 浏览/互动
- 💡 小支青翻译: 2-3 句中文翻译,直白不绕弯
- 👉 投资指向: 关联 AI CapEx 链/光器件/算力/PCB/电源,警惕"别追高"
- 末尾 ══════ 段 ══════ 加 AI 综合判断 + 风险提醒
- ⚠️ 免责: 投资逻辑探讨,盈亏自负
- 总长度 < 3800 字符,适配 QQ 单条消息

绝对禁止:
- "..." 或 "（后略）" 截断英文原文
- 改变原推数据(tickers/时间/浏览数必须原样保留)
- 添加未确认信息

---

{raw_data}
"""
    try:
        r = requests.post(
            MINIMAX_API_URL,
            headers={
                "Content-Type": "application/json",
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            },
            json={
                "model": "MiniMax-M3",
                "max_tokens": 4096,
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=60,
        )
        if r.status_code == 200:
            data = r.json()
            content = data.get("content", [])
            if content and isinstance(content, list):
                text = content[0].get("text", "")
                if text:
                    log.info(f"✅ MiniMax 翻译成功,输出 {len(text)} 字符")
                    return text
            log.error(f"❌ MiniMax 返回无 content: {data}")
        else:
            log.error(f"❌ MiniMax 状态码 {r.status_code}: {r.text[:300]}")
        return ""
    except Exception:
        log.exception("MiniMax API 调用异常")
        return ""


# ============== QQ Bot HTTP 推送 ==============
_qq_access_token = None
_qq_token_expires = 0


def get_qq_access_token() -> str:
    """获取 QQ Bot access token (带缓存)"""
    global _qq_access_token, _qq_token_expires
    if _qq_access_token and time.time() < _qq_token_expires - 60:
        return _qq_access_token

    app_id = os.environ.get("QQ_APP_ID")
    secret = os.environ.get("QQ_CLIENT_SECRET")
    if not app_id or not secret:
        raise RuntimeError("QQ_APP_ID / QQ_CLIENT_SECRET 未配置")

    r = requests.post(
        QQ_TOKEN_URL,
        json={"appId": app_id, "clientSecret": secret},
        timeout=15,
    )
    r.raise_for_status()
    data = r.json()
    _qq_access_token = data.get("access_token")
    _qq_token_expires = time.time() + int(data.get("expires_in", "7200"))
    log.info(f"🔑 QQ Bot access token 刷新,有效期 {data.get('expires_in')}s")
    return _qq_access_token


def push_to_qq(body: str) -> bool:
    """通过 QQ Bot HTTP API 发送消息到 home channel"""
    if not body.strip():
        return False

    if os.environ.get("WATCHER_DRY_RUN"):
        log.info(f"💾 DRY RUN,跳过推送,body 长度 {len(body)}")
        print("=" * 60)
        print(body)
        print("=" * 60)
        return True

    if len(body) > 4000:
        log.warning(f"⚠️ body 长度 {len(body)} 超过 QQ 4000 字符限制,可能被截断")

    channel = os.environ.get("QQBOT_HOME_CHANNEL")
    if not channel:
        log.error("❌ QQBOT_HOME_CHANNEL 未配置")
        return False

    try:
        token = get_qq_access_token()
        # QQ Bot v2 API: 发送消息到频道
        url = f"{QQ_API_BASE}/channels/{channel}/messages"
        headers = {
            "Authorization": f"QQBot {token}",
            "Content-Type": "application/json",
        }
        payload = {"content": body}

        r = requests.post(url, headers=headers, json=payload, timeout=15)
        if r.status_code in (200, 201, 204):
            log.info(f"✅ QQ 推送成功,body 长度 {len(body)}")
            return True
        else:
            log.error(f"❌ QQ 推送失败 [{r.status_code}]: {r.text[:300]}")
            return False
    except Exception:
        log.exception("QQ Bot 推送异常")
        return False


# ============== 主流程 ==============
def run_once(conn) -> int:
    log.info("=" * 60)
    log.info("开始一轮抓取 (Render Edition)")

    tweets = fetch_aleabito_serenity()
    if not tweets:
        log.info("本轮无数据")
        return 0

    fresh = [t for t in tweets if not is_seen(conn, t["tweet_id"])]
    log.info(f"总 {len(tweets)} 条,新 {len(fresh)} 条")

    if not fresh:
        return 0

    # 首次启动只推过去 24h
    count_seen = 0
    if conn is not None:
        count_seen = conn.execute("SELECT COUNT(*) FROM seen_tweets").fetchone()[0]
    else:
        count_seen = len(_seen_set)

    if count_seen == 0:
        now_utc = datetime.now(timezone.utc)
        recent = []
        for t in fresh:
            try:
                dt = datetime.strptime(t["time_utc"], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
                if (now_utc - dt).total_seconds() <= 86400:
                    recent.append(t)
            except Exception:
                continue
        if recent:
            log.info(f"🎬 首次启动: {len(fresh)} 条历史挑 {len(recent)} 条过去 24h")
            for t in fresh:
                mark_seen(conn, t["tweet_id"], t["author"], t["text_en"])
            fresh = recent
        else:
            log.info("🎬 首次启动: 过去 24h 无新推,入库等下次")
            for t in fresh:
                mark_seen(conn, t["tweet_id"], t["author"], t["text_en"])
            return 0

    # 排序: Positive + 高浏览 优先
    def priority(t):
        v = t.get("views", 0) or 0
        s = t.get("stance", "")
        if s == "Positive" and v > 50000:
            return 0
        elif s == "Positive" or v > 10000:
            return 1
        else:
            return 2

    fresh.sort(key=priority)

    # 限长 3800 (留 buffer)
    MAX_BATCH_LEN = 3800
    batches = []
    current = []
    current_len = 0
    for t in fresh:
        item_len = len(t["text_en"]) + 200
        if current and current_len + item_len > MAX_BATCH_LEN:
            batches.append(current)
            current = [t]
            current_len = item_len
        else:
            current.append(t)
            current_len += item_len
    if current:
        batches.append(current)

    pushed = 0
    for i, batch in enumerate(batches, 1):
        log.info(f"推送批次 {i}/{len(batches)} ({len(batch)} 条)")
        body = translate_via_minimax(batch)
        if not body:
            # 翻译失败,用原始英文兜底
            body = "📡 Serenity 推文 (翻译失败,原文备份)\n\n"
            for t in batch:
                body += f"— {t['time_utc']} UTC —\n{t['text_en'][:500]}\n\n"

        if push_to_qq(body):
            for t in batch:
                mark_seen(conn, t["tweet_id"], t["author"], t["text_en"])
            pushed += len(batch)
        time.sleep(2)  # QQ 限速

    log.info(f"✅ 本轮完成: 推送 {pushed} 条")
    return pushed


def main():
    ap = argparse.ArgumentParser(description="Serenity Watcher (Render Edition)")
    ap.add_argument("--once", action="store_true", help="单次抓+推就退出")
    ap.add_argument("--loop", action="store_true", help="常驻循环模式 (Render Web Service 用)")
    ap.add_argument("--interval", type=int, default=21600, help="循环间隔秒数,默认 6h")
    args = ap.parse_args()

    conn = init_db()
    log.info(f"🚀 Serenity Render Watcher 启动")

    if args.once:
        run_once(conn)
        return

    if args.loop:
        while True:
            try:
                run_once(conn)
            except Exception:
                log.exception("主循环异常")
            time.sleep(args.interval)
    else:
        # 默认单次 (Render Cron Job 用)
        run_once(conn)


if __name__ == "__main__":
    main()

# -*- coding: utf-8 -*-
"""
Serenity X Watcher v4 — 真源 aleabito.com + TwTAPI 熔断兜底
重建时间：2026-06-17
铁律（v3 2026-06-15）：
  1. 主路径 = aleabito.com Playwright headless（不是 TwTAPI 缓存漏推）
  2. cron agent 降级为"管道工" — 脚本负责生成完整 body，agent 不重写/截断
  3. 死循环保护：连续 N 次同错 → 长退避 + 熔断
  4. 双击 .bat 启动，电脑不开零成本

用法：
  python watcher_aleabito.py           # 后台常驻，90s 轮询 aleabito.com
  python watcher_aleabito.py --once    # 单次抓取并推送（手动用）
  python watcher_aleabito.py --push-qq # 推送到 QQ（默认 ON，需要 WAT 关闭）
"""
import asyncio
import argparse
import json
import logging
import os
import sqlite3
import sys
import time
import hashlib
import subprocess
from datetime import datetime, timezone, timedelta
from pathlib import Path

# ============== 路径配置 ==============
ROOT = Path(__file__).parent
DB_PATH = ROOT / "seen_tweets.db"
LOG_PATH = ROOT / "watcher.log"
LAST_PUSH_PATH = ROOT / "last_push.txt"

# ============== 日志 ==============
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("serenity-watcher")

# ============== 熔断状态 ==============
class _CircuitBreaker:
    def __init__(self, name: str, max_consecutive: int = 5):
        self.name = name
        self.max_consecutive = max_consecutive
        self.consecutive_errors = 0
        self.broken = False
        self.broken_reason = ""
        self.broken_at = 0

    def record_error(self, reason: str):
        self.consecutive_errors += 1
        if self.consecutive_errors >= self.max_consecutive and not self.broken:
            self.broken = True
            self.broken_reason = reason
            self.broken_at = time.time()
            log.error(f"🚨 {self.name} 熔断: {reason} (连续 {self.consecutive_errors} 次错误)")

    def record_success(self):
        self.consecutive_errors = 0

    def can_call(self) -> bool:
        if not self.broken:
            return True
        # 熔断后 1 小时允许重试一次
        if time.time() - self.broken_at > 3600:
            log.info(f"⏳ {self.name} 熔断冷却 1h，尝试恢复")
            self.broken = False
            self.consecutive_errors = 0
            return True
        return False


ALEABITO_BREAKER = _CircuitBreaker("aleabito.com", max_consecutive=5)
TWTAPI_BREAKER = _CircuitBreaker("TwtAPI", max_consecutive=3)


# ============== SQLite 去重 ==============
def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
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


def is_seen(conn, tweet_id: str) -> bool:
    row = conn.execute("SELECT 1 FROM seen_tweets WHERE tweet_id=?", (tweet_id,)).fetchone()
    return row is not None


def mark_seen(conn, tweet_id: str, author: str, text_en: str):
    conn.execute(
        "INSERT OR REPLACE INTO seen_tweets (tweet_id, author, text_en, pushed_at) VALUES (?, ?, ?, ?)",
        (tweet_id, author, text_en, int(time.time())),
    )
    conn.commit()


# ============== aleabito.com 真源抓取 ==============
# v4.1: 用后端 API 而非 Playwright DOM 解析 — 完整推文,不被截断
AL_API_BASE = "https://aleabitotracker-production.up.railway.app/api"
AL_API_URL = f"{AL_API_BASE}/posts?mode=all&sort=newest&limit=80&offset=0"
SERENITY_HANDLE = "@aleabitoreddit"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"


def fetch_aleabito_serenity() -> list:
    """
    v4.1: 用 aleabito 后端 API 抓 Serenity 推文
    返回 [{tweet_id, author, time_utc, text_en, tickers, views, stance, post_type, is_truncated, x_url, ...}]
    完全无截断 + 拿到真实 tweet_id + x_url
    """
    if not ALEABITO_BREAKER.can_call():
        log.warning(f"aleabito.com 熔断中, 跳过. 原因: {ALEABITO_BREAKER.broken_reason}")
        return []

    try:
        import requests as req_lib

        r = req_lib.get(AL_API_URL, headers={"User-Agent": USER_AGENT}, timeout=30)
        r.raise_for_status()
        data = r.json()

        if "items" not in data:
            ALEABITO_BREAKER.record_error("API 返回无 items 字段")
            return []

        items = data["items"]
        out = []

        for p in items:
            author = p.get("author_username", "")
            if author != "aleabitoreddit":
                continue

            # 完整推文 (无截断)
            text_en = p.get("text", "").strip()
            text_preview = p.get("text_preview", "")
            if not text_en:
                continue

            # is_truncated: 比较完整 vs preview 长度 (preview 总是 222 字符)
            is_truncated = len(text_en) > len(text_preview) + 30

            # 时间戳: "2026-06-17T13:46:23+00:00" → "2026-06-17 13:46"
            created_at = p.get("created_at", "")
            time_utc = created_at[:16].replace("T", " ") if created_at else "?"

            # tickers 来自 API (不是正则)
            tickers = p.get("tickers", [])

            # view count
            views = p.get("view_count", "?")

            # stance 来自 API 吗? 没看到, 用简单判断
            text_lower = text_en.lower()
            if any(kw in text_lower for kw in ["dump", "crash", "troll", "stupid", "dumb"]):
                stance = "Caution"
            elif any(kw in text_lower for kw in ["bullish", "long", "winner", "thesis", "love", "conviction"]):
                stance = "Positive"
            else:
                stance = "Neutral"

            # post type
            post_type = p.get("post_type", "?").capitalize()

            # 真实 X URL
            x_url = p.get("url", "")

            # tweet_id 用真实 post_id (数字)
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
                "engagement_count": p.get("engagement_count", 0),
                "like_count": p.get("like_count", 0),
                "reply_count": p.get("reply_count", 0),
                "repost_count": p.get("repost_count", 0),
                "quote_count": p.get("quote_count", 0),
                "has_media": p.get("has_media", False),
                "image_url": p.get("thumbnail_public_url") or p.get("image_url"),
            })

        ALEABITO_BREAKER.record_success()
        return out

    except Exception as e:
        ALEABITO_BREAKER.record_error(str(e)[:200])
        log.exception("aleabito API 抓取失败")
        return []


# 保留旧 Playwright 函数 (兜底用, 但默认不用)
async def fetch_aleabito_serenity_playwright() -> list:
    """v4 旧版: Playwright headless 抓 DOM (截断 220 字符)。保留作 fallback。"""
    if not ALEABITO_BREAKER.can_call():
        return []
    try:
        from playwright.async_api import async_playwright

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            ctx = await browser.new_context(user_agent=USER_AGENT)
            page = await ctx.new_page()
            await page.goto(AL_API_URL, timeout=30000, wait_until="networkidle")
            await page.wait_for_timeout(5000)

            data = await page.evaluate("""() => {
                const lines = document.body.innerText.split('\\n');
                const out = [];
                for (let i = 0; i < lines.length; i++) {
                    if (lines[i].includes('@aleabitoreddit')) {
                        out.push(lines.slice(Math.max(0,i-1), Math.min(lines.length, i+15)).join(' | '));
                    }
                }
                return out;
            }""")
            await browser.close()

            if not data:
                ALEABITO_BREAKER.record_error("无数据")
                return []
            ALEABITO_BREAKER.record_success()
            return data
    except Exception as e:
        ALEABITO_BREAKER.record_error(str(e)[:200])
        log.exception("aleabito playwright 抓取失败")
        return []


def parse_serenity_cards(raw_lines: list) -> list:
    """
    把 raw lines 解析成结构化 dict
    raw 是 evaluate 拿的字符串，分隔符是 " | "
    典型结构: AL | @aleabitoreddit | 2026-06-17 11:24 UTC | Original | Long-form | ... | tickers | ... | Positive | 5 mentions | 3 tickers | Media (2) | 93 | 24 | 11 | 6.9K
    """
    import re

    out = []
    for line in raw_lines:
        # 按 " | " 拆
        parts = [p.strip() for p in line.split(" | ") if p.strip()]
        if len(parts) < 5:
            continue
        if "@aleabitoreddit" not in line:
            continue

        # 找 UTC 时间戳
        dt_str = None
        for i, p in enumerate(parts):
            m = re.match(r"^(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s+UTC$", p)
            if m:
                dt_str = m.group(1)
                break
        if not dt_str:
            continue

        # 找 stance (Positive/Neutral/Caution/Mixed/Unknown)
        stance = None
        for p in parts:
            if p in ("Positive", "Neutral", "Caution", "Mixed", "Unknown"):
                stance = p
                break

        # 找 tickers ($XYZ 格式)
        tickers = list(set(re.findall(r"\$([A-Z]{1,6})", line)))

        # 找 view count: 通常是 "6.9K" / "13K" / "10.3K" 这种
        views = "?"
        for p in parts:
            if re.match(r"^[\d.]+K$", p) or p.isdigit():
                if p != "AL":
                    views = p
                    break

        # 找 post type (Original/Reply/Quote/Repost)
        post_type = "?"
        for p in parts:
            if p in ("Original", "Reply", "Quote", "Repost"):
                post_type = p
                break

        # 文本: 在 UTC 后到 ticker list 之间的所有 parts (排除元数据)
        meta_set = {"AL", "@aleabitoreddit", post_type, stance} | {"Long-form", "Short-form", "High Engagement", "Originals", "Replies", "Quotes"}
        # 收集所有 tickers
        ticker_set = set(tickers) | set(f"${t}" for t in tickers)
        text_parts = []
        seen_ticker = False
        for p in parts:
            if p in ticker_set:
                seen_ticker = True
                continue
            if seen_ticker:
                continue
            # 跳过元数据
            if p in meta_set:
                continue
            if re.match(r"^\d+\s+mentions?$", p):
                continue
            if re.match(r"^\d+\s+tickers?$", p):
                continue
            if re.match(r"^Media\s+\(\d+\)$", p):
                continue
            if re.match(r"^[\d.]+K$", p) or p.isdigit():
                continue
            if re.match(r"^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}\s+UTC$", p):
                continue
            text_parts.append(p)

        text_en = " ".join(text_parts).strip()[:500]
        if not text_en:
            continue

        # truncation 检测：列表页只显示 preview, 完整推文要点 SI 才有
        # 标志 1: 文本以 ... 结尾 或 包含 "Select / inspect"
        is_truncated = (
            text_en.rstrip().endswith("...") or
            text_en.rstrip().endswith("…") or
            "Select / inspect" in text_en or
            "Select/inspect" in text_en or
            "Continue reading" in text_en
        )
        # 标志 2: long-form 标签 + 文本较短 (正常 long-form 推文 > 200 字符)
        if stance and len(text_en) < 200 and "Long-form" in line:
            is_truncated = True

        # tweet_id = dt_str + text_en 哈希
        h = hashlib.md5(f"{dt_str}|{text_en}".encode()).hexdigest()[:16]
        tweet_id = f"al_{h}"

        out.append({
            "tweet_id": tweet_id,
            "author": "@aleabitoreddit",
            "time_utc": dt_str,
            "text_en": text_en,
            "tickers": tickers,
            "views": views,
            "stance": stance,
            "post_type": post_type,
            "is_truncated": is_truncated,
        })
    return out


# ============== TwTAPI 兜底 ==============
def fetch_twtapi_serenity() -> list:
    """
    兜底用 TwTAPI（必须在 Hermes MCP 上下文里）
    返回与 fetch_aleabito_serenity 同结构
    """
    if not TWTAPI_BREAKER.can_call():
        return []

    try:
        from hermes_tools import mcp_twtapi_get_user_tweets

        # Serenity 的 user_id
        result = mcp_twtapi_get_user_tweets(
            user_id="1823275170002669824",
            count=5,
        )
        data = json.loads(result) if isinstance(result, str) else result

        if data.get("code") == 429:
            TWTAPI_BREAKER.record_error(data.get("msg", "rate limit"))
            return []

        TWTAPI_BREAKER.record_success()
        # 简化返回,只用 text 字段
        tweets = data.get("data", {}).get("tweets", [])
        return [
            {
                "tweet_id": str(t.get("id", hashlib.md5(t.get("text", "").encode()).hexdigest()[:16])),
                "author": "@aleabitoreddit",
                "time_utc": t.get("created_at", "?"),
                "text_en": t.get("text", "")[:400],
                "tickers": list(set(__import__("re").findall(r"\$([A-Z]{1,6})", t.get("text", "")))),
                "views": "?",
            }
            for t in tweets
        ]
    except Exception as e:
        TWTAPI_BREAKER.record_error(str(e)[:200])
        return []


# ============== 翻译+总结 ==============
def format_for_agent(tweets: list) -> str:
    """
    按 v3 铁律"管道工"：脚本只生成原始结构化数据 + 标记
    翻译/排版/总结由 agent 上下文做 (避免脚本依赖 minimax + 各种库冲突)

    标记: >>>BODY<<< 原始数据 >>>END<<<
    agent 拿到 stdout 提取这段后用 minimax 翻译成 QQ 推送
    """
    if not tweets:
        return ""
    out = []
    out.append(f">>>BODY<<<")
    out.append(f"# Serenity 推文原始数据 ({len(tweets)} 条, 北京时间 {datetime.now().strftime('%Y-%m-%d %H:%M')})")
    out.append(f"# 真源: aleabito.com (v3 铁律)")
    out.append(f"# Author: @aleabitoreddit (Serenity)")
    out.append("")
    for i, t in enumerate(tweets, 1):
        out.append(f"--- 推文 {i} ---")
        out.append(f"tweet_id: {t['tweet_id']}")
        out.append(f"time_utc: {t['time_utc']}")
        out.append(f"post_type: {t.get('post_type', '?')}")
        out.append(f"stance: {t.get('stance', '?')}")
        out.append(f"tickers: {t.get('tickers', [])}")
        out.append(f"views: {t.get('views', '?')}")
        out.append(f"is_truncated: {t.get('is_truncated', False)}")
        out.append(f"text_en: {t.get('text_en', '')}")
        out.append("")
    out.append(">>>END<<<")
    return "\n".join(out)


def translate_via_minimax_api(raw_body: str) -> str:
    """
    v4.2: 直接用 requests 调 minimax 的 Anthropic 兼容 API 翻译
    优势: 不依赖 Python 库 (避免 pydantic 路径冲突)
          不调 hermes chat subprocess (避免 2-3 分钟等待)
          一次性同步调用 (5-10 秒返回)
    """
    if not raw_body or ">>>BODY<<<" not in raw_body:
        return raw_body

    # 提取 >>>BODY<<</>>>END<<< 区间
    import re
    m = re.search(r">>>BODY<<<\n(.*?)\n>>>END<<<", raw_body, re.DOTALL)
    if not m:
        return raw_body
    raw_data = m.group(1)

    # 读 API key
    api_key = os.environ.get("MINIMAX_CN_API_KEY")
    if not api_key:
        # 从 ~/.hermes/.env 读
        env_path = Path.home() / "AppData" / "Local" / "hermes" / ".env"
        if env_path.exists():
            for line in env_path.read_text(encoding="utf-8").splitlines():
                if line.startswith("MINIMAX_CN_API_KEY="):
                    api_key = line.split("=", 1)[1].strip()
                    break
    if not api_key:
        log.error("❌ MINIMAX_CN_API_KEY 未设, 跳过翻译")
        return raw_body

    # 构建 Anthropic API 请求
    prompt = f"""你是"小支青",宙廷的护短投研助手。
任务:把以下 Serenity(@aleabitoreddit) 推文原始数据翻译成中文,按 v4 排版生成精美 QQ 推送消息。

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
- 输出 >>>BODY<<</>>>END<<< 标记 (直接给完整 QQ 消息文本)

---

{raw_data}
"""
    try:
        import requests as req_lib
        r = req_lib.post(
            "https://api.minimaxi.com/anthropic/v1/messages",
            headers={
                "Content-Type": "application/json",
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            },
            json={
                "model": "MiniMax-M4",
                "max_tokens": 4096,
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=60,
        )
        if r.status_code == 200:
            data = r.json()
            # Anthropic API 格式: {"content": [{"type": "text", "text": "..."}]}
            content = data.get("content", [])
            if content and isinstance(content, list):
                text = content[0].get("text", "")
                if text:
                    log.info(f"✅ minimax API 翻译成功, 输出 {len(text)} 字符")
                    return text
            log.error(f"❌ minimax API 返回无 content: {data}")
        else:
            log.error(f"❌ minimax API 状态码 {r.status_code}: {r.text[:300]}")
        return raw_body
    except Exception as e:
        log.exception("minimax API 调用异常")
        return raw_body


def translate_and_summarize(tweets: list) -> str:
    """
    兼容老入口：DRY RUN 模式下直接返回原始数据
    真实推送由 agent 翻译（见 SKILL.md v3 铁律段）
    """
    return format_for_agent(tweets)


# ============== 推送 ==============
PUSH_LOG_PATH = ROOT / "push_log.jsonl"


def push_to_qq(body: str) -> bool:
    """
    推送到 QQ — 用 hermes send (新语法: --to target, message 是位置参数)
    按 v3 铁律：单条 hermes send 通道
    QQ 单条消息限 ~4000 字符，超长会被截断
    """
    if not body.strip():
        return False
    try:
        # 写到 last_push.txt 备份 (覆盖, 只保留最新)
        LAST_PUSH_PATH.write_text(body, encoding="utf-8")

        # 追加到 push_log.jsonl (保留所有推送历史, agent 兜底用)
        import json as _json
        from datetime import datetime as _dt
        with PUSH_LOG_PATH.open("a", encoding="utf-8") as f:
            entry = {
                "ts": _dt.now().isoformat(),
                "len": len(body),
                "body": body,
            }
            f.write(_json.dumps(entry, ensure_ascii=False) + "\n")

        if os.environ.get("WATCHER_DRY_RUN"):
            log.info(f"💾 DRY RUN, 跳过 hermes send, body 长度 {len(body)}")
            return True

        if len(body) > 4000:
            log.warning(f"⚠️ body 长度 {len(body)} 超过 QQ 4000 字符限制, 可能被截断")

        # 新语法: hermes send --to qqbot <body>  (body 作为位置参数)
        result = subprocess.run(
            ["hermes", "send", "--to", "qqbot", body],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode == 0:
            log.info(f"✅ 推送成功, body 长度 {len(body)}")
            return True
        log.error(f"❌ 推送失败: {result.stderr[:200]}")
        return False
    except Exception as e:
        log.exception("推送失败")
        return False


# ============== 主循环 ==============
def run_once(conn) -> int:
    """单次抓+推,返回新推数量"""
    log.info("=" * 60)
    log.info("开始一轮抓取")

    # 1. 抓 aleabito (v4.1: 同步 API 调用, 无需 asyncio)
    tweets = fetch_aleabito_serenity()
    if not tweets:
        log.warning("aleabito API 无数据,尝试 TwTAPI 兜底")
        tweets = fetch_twtapi_serenity()

    if not tweets:
        log.info("本轮无新推")
        return 0

    # 2. 去重
    fresh = [t for t in tweets if not is_seen(conn, t["tweet_id"])]
    log.info(f"总 {len(tweets)} 条,新 {len(fresh)} 条")

    if not fresh:
        return 0

    # 3. 限速：首次启动时只推过去 24h 的推文，避免刷屏历史
    # 计算 seen_tweets 表里有没有数据
    count_seen = conn.execute("SELECT COUNT(*) FROM seen_tweets").fetchone()[0]
    if count_seen == 0:
        # 首次启动 — 只推过去 24h 的
        from datetime import datetime, timezone, timedelta
        now_utc = datetime.now(timezone.utc)
        recent = []
        for t in fresh:
            try:
                dt = datetime.strptime(t["time_utc"], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
                if (now_utc - dt).total_seconds() <= 86400:  # 24h
                    recent.append(t)
            except Exception:
                continue
        if recent:
            log.info(f"🎬 首次启动: {len(fresh)} 条历史里挑 {len(recent)} 条过去 24h 推送")
            # 把所有 fresh 都入库, 但只推 recent
            for t in fresh:
                mark_seen(conn, t["tweet_id"], t["author"], t["text_en"])
            fresh = recent
        else:
            log.info("🎬 首次启动: 过去 24h 无新推, 先入库等下次")
            for t in fresh:
                mark_seen(conn, t["tweet_id"], t["author"], t["text_en"])
            return 0

    # 4. 按 P0/P1/P2 优先级排序 + 分批推送
    # P0: stance=Positive + view > 50K (重磅主推)
    # P1: stance=Positive 或 view > 10K (核心推)
    # P2: 其他 (普通推)
    #
    # v4.2: minimax API 直接翻译 (5-10s, 不调 hermes chat subprocess)
    # 输出 → push_log.jsonl (agent 兜底可看)
    def priority(t):
        v = t.get("views", 0) or 0
        s = t.get("stance", "")
        if s == "Positive" and v > 50000:
            return 0  # P0
        elif s == "Positive" or v > 10000:
            return 1  # P1
        else:
            return 2  # P2

    fresh.sort(key=priority)

    MAX_BATCH_LEN = 3800  # QQ 4000 字符限制, 留 buffer 给翻译/排版

    # 4a. 推 P0 (单条,最重要,占一整条消息)
    p0 = [t for t in fresh if priority(t) == 0]
    pushed_total = 0
    for t in p0:
        raw_body = format_single_tweet(t, priority_label="P0 🔥")
        body = translate_via_minimax_api(raw_body) if not os.environ.get("WATCHER_DRY_RUN") else raw_body
        if push_to_qq(body):
            mark_seen(conn, t["tweet_id"], t["author"], t["text_en"])
            pushed_total += 1
        import time as _t
        _t.sleep(1)  # 避免触发 QQ 限速

    # 4b. 推 P1 (合并成多条,每条字数 < 4000)
    p1 = [t for t in fresh if priority(t) == 1]
    p1_batches = chunk_by_size(p1, MAX_BATCH_LEN, format_func=lambda x: x["text_en"])
    for i, batch in enumerate(p1_batches, 1):
        raw_body = format_batch_tweets(batch, label=f"P1 核心 [{i}/{len(p1_batches)}]")
        body = translate_via_minimax_api(raw_body) if not os.environ.get("WATCHER_DRY_RUN") else raw_body
        if push_to_qq(body):
            for t in batch:
                mark_seen(conn, t["tweet_id"], t["author"], t["text_en"])
            pushed_total += len(batch)
        import time as _t
        _t.sleep(1)

    # 4c. 推 P2 (合并成多条,每条字数 < 4000)
    p2 = [t for t in fresh if priority(t) == 2]
    p2_batches = chunk_by_size(p2, MAX_BATCH_LEN, format_func=lambda x: x["text_en"])
    for i, batch in enumerate(p2_batches, 1):
        raw_body = format_batch_tweets(batch, label=f"P2 其他 [{i}/{len(p2_batches)}]")
        body = translate_via_minimax_api(raw_body) if not os.environ.get("WATCHER_DRY_RUN") else raw_body
        if push_to_qq(body):
            for t in batch:
                mark_seen(conn, t["tweet_id"], t["author"], t["text_en"])
            pushed_total += len(batch)
        import time as _t
        _t.sleep(1)

    log.info(f"✅ 本轮推送: P0={len(p0)} P1={len(p1)} P2={len(p2)} → 共 {pushed_total} 条")
    return pushed_total


def chunk_by_size(items: list, max_total_len: int, format_func) -> list:
    """
    把 items 切分成多个 batch, 每个 batch 的 format_func 累加长度 < max_total_len
    避免单条 QQ 消息超 4000 字符
    """
    if not items:
        return []
    batches = []
    current = []
    current_len = 0
    for it in items:
        item_len = len(format_func(it)) + 200  # +200 buffer for headers/metadata
        if current and current_len + item_len > max_total_len:
            batches.append(current)
            current = [it]
            current_len = item_len
        else:
            current.append(it)
            current_len += item_len
    if current:
        batches.append(current)
    return batches


def format_single_tweet(t: dict, priority_label: str = "P0") -> str:
    """
    单条推文 P0 格式 - 适合作为"头条"
    输出到 stdout 给 agent 翻译
    """
    out = []
    out.append(">>>BODY<<<")
    out.append(f"# {priority_label} 头条｜{t['time_utc']} UTC｜{t.get('stance', '?')}｜{t.get('views', 0)} views")
    out.append(f"# tweet_id: {t['tweet_id']} | post_type: {t.get('post_type', '?')}")
    out.append(f"# tickers: {t.get('tickers', [])}")
    if t.get("x_url"):
        out.append(f"# X: {t['x_url']}")
    out.append("")
    out.append(f"--- 单条 P0 推文 ---")
    out.append(f"text_en: {t.get('text_en', '')}")
    out.append(">>>END<<<")
    return "\n".join(out)


def format_batch_tweets(tweets: list, label: str = "P1") -> str:
    """
    批量推文 P1/P2 格式 - 一条消息里多个推文
    输出到 stdout 给 agent 翻译
    """
    out = []
    out.append(">>>BODY<<<")
    out.append(f"# {label} 批量｜{len(tweets)} 条｜北京时间 {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    out.append("")
    for i, t in enumerate(tweets, 1):
        out.append(f"--- 推文 {i} | {t['time_utc']} UTC | {t.get('stance', '?')} | {t.get('views', 0)} views ---")
        out.append(f"tweet_id: {t['tweet_id']} | post_type: {t.get('post_type', '?')}")
        out.append(f"tickers: {t.get('tickers', [])}")
        if t.get("x_url"):
            out.append(f"X: {t['x_url']}")
        out.append(f"text_en: {t.get('text_en', '')}")
        out.append("")
    out.append(">>>END<<<")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="单次抓+推就退出")
    ap.add_argument("--interval", type=int, default=90, help="轮询秒数,默认 90")
    ap.add_argument("--push-qq", action="store_true", help="强制推 QQ(默认 ON)")
    args = ap.parse_args()

    conn = init_db()
    log.info(f"🚀 Serenity Watcher 启动 | 间隔 {args.interval}s | 真源 aleabito.com")

    if args.once:
        n = run_once(conn)
        log.info(f"✅ 完成, 新推 {n} 条")
        return

    while True:
        try:
            run_once(conn)
        except KeyboardInterrupt:
            log.info("👋 收到 Ctrl+C, 退出")
            break
        except Exception as e:
            log.exception("主循环异常")
        time.sleep(args.interval)


if __name__ == "__main__":
    main()

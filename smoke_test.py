"""smoke_test v2: 真实 URL = mode=all&sort=newest"""
import asyncio
from playwright.async_api import async_playwright


async def main():
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        ctx = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
        page = await ctx.new_page()
        url = "https://aleabito.com/posts?mode=all&sort=newest"
        print(f"→ {url}")
        await page.goto(url, timeout=30000, wait_until="networkidle")
        # 等 5s 让数据填进来
        await page.wait_for_timeout(5000)
        # 找 @aleabitoreddit 卡片
        cards = await page.query_selector_all("text=@aleabitoreddit")
        print(f"→ 找到 {len(cards)} 处 @aleabitoreddit")
        if not cards:
            # 试 article
            arts = await page.query_selector_all("article")
            print(f"→ article 数量: {len(arts)}")
        # 找带 AL 头像的容器
        al_cards = await page.query_selector_all("text=AL")
        print(f"→ AL 头像: {len(al_cards)}")
        # 直接看主区域前 2000 字
        main_html = await page.evaluate("() => document.body.innerText.slice(0, 2000)")
        print("--- main text head ---")
        print(main_html)
        await browser.close()


asyncio.run(main())

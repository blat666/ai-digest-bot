import asyncio
import html
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import feedparser
import requests
from bs4 import BeautifulSoup
from deep_translator import GoogleTranslator, MyMemoryTranslator
from flask import Flask
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
CHANNEL_ID = os.getenv("CHANNEL_ID")
PORT = int(os.environ.get("PORT", 10000))

# ---- Источники RSS: название -> ссылка ----
RSS_FEEDS = {
    "Tproger AI": "https://tproger.ru/feed/",
    "Habr: ИИ": "https://habr.com/ru/rss/hubs/artificial_intelligence/all/",
    "TechCrunch AI": "https://techcrunch.com/category/artificial-intelligence/feed/",
    "VentureBeat AI": "https://venturebeat.com/category/ai/feed/",
    "The Verge AI": "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml",
    "Wired AI": "https://www.wired.com/feed/tag/ai/latest/rss",
    "SiliconANGLE": "https://siliconangle.com/feed/",
}

# ---- Настройки ----
MAX_POSTS_PER_RUN = 3
FRESH_HOURS = 24
POST_INTERVAL_MINUTES = 1

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
}

app = Flask(__name__)
seen_urls = set()


@app.route("/")
def home():
    return "Bot is running"


@app.route("/health")
def health():
    return "OK"


def clean_html(text: str) -> str:
    if not text:
        return ""
    soup = BeautifulSoup(text, "html.parser")
    cleaned = soup.get_text(" ", strip=True)
    return re.sub(r"\s+", " ", cleaned).strip()


def is_russian(text: str) -> bool:
    """Проверяет, содержит ли текст кириллицу."""
    return bool(re.search(r"[а-яА-ЯёЁ]", text))


def translate_pair(title: str, summary: str) -> tuple[str, str]:
    """Переводит заголовок и описание одним запросом с запасным переводчиком."""
    combined = f"{title}\n|||\n{summary}"
    if is_russian(combined):
        return title, summary

    translated = None

    # 1. Основной переводчик (MyMemory не банит IP серверов Render так жестко, как Google)
    try:
        translated = MyMemoryTranslator(source="en-US", target="ru-RU").translate(combined)
    except Exception as e:
        print(f"MyMemory ошибка: {e}", flush=True)

    # 2. Запасной переводчик (Google) с паузой
    if not translated:
        try:
            time.sleep(1.5)
            translated = GoogleTranslator(source="en", target="ru").translate(combined)
        except Exception as e:
            print(f"Google ошибка: {e}", flush=True)

    if translated and "|||" in translated:
        parts = translated.split("|||", 1)
        return parts[0].strip(), parts[1].strip()

    return title, summary


def extract_image_from_entry(entry, link: str) -> str | None:
    """Достаёт URL картинки из RSS-записи, а если там нет — из og:image самой статьи."""
    # 1. media_content
    media_content = entry.get("media_content", [])
    for media in media_content:
        url = media.get("url", "")
        if url and ("image" in media.get("type", "image") or url.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))):
            return url

    # 2. media_thumbnail
    media_thumb = entry.get("media_thumbnail", [])
    if media_thumb and media_thumb[0].get("url"):
        return media_thumb[0]["url"]

    # 3. enclosures
    for enc in entry.get("enclosures", []):
        if "image" in enc.get("type", "") and enc.get("href"):
            return enc["href"]

    # 4. Тег <img> внутри HTML-описания или контента в RSS
    raw_html = ""
    if entry.get("content"):
        raw_html += entry["content"][0].get("value", "")
    raw_html += entry.get("summary", "")

    if "<img" in raw_html:
        soup = BeautifulSoup(raw_html, "html.parser")
        for img in soup.find_all("img"):
            src = img.get("src", "")
            # Отсеиваем трекинговые пиксели 1x1
            if src.startswith("http") and not any(x in src.lower() for x in ["pixel", "tracker", "1x1", "avatar"]):
                return src

    # 5. Фоллбэк: парсим og:image со страницы первоисточника
    try:
        resp = requests.get(link, headers=HEADERS, timeout=7)
        if resp.status_code == 200:
            soup = BeautifulSoup(resp.text, "html.parser")
            og_img = soup.find("meta", property="og:image") or soup.find("meta", attrs={"name": "twitter:image"})
            if og_img and og_img.get("content", "").startswith("http"):
                return og_img["content"]
    except Exception as e:
        print(f"Не удалось получить og:image для {link}: {e}", flush=True)

    return None


def fetch_fresh_items():
    now = datetime.now(timezone.utc)
    threshold = now - timedelta(hours=FRESH_HOURS)
    items = []

    for source, url in RSS_FEEDS.items():
        try:
            feed = feedparser.parse(url)
            for entry in feed.entries[:15]:
                link = entry.get("link", "").strip()
                if not link or link in seen_urls:
                    continue

                published = entry.get("published_parsed") or entry.get("updated_parsed")
                if published:
                    pub_dt = datetime(*published[:6], tzinfo=timezone.utc)
                    if pub_dt < threshold:
                        continue
                    sort_key = pub_dt
                else:
                    sort_key = now

                title = clean_html(entry.get("title", ""))[:200]
                summary = clean_html(entry.get("summary", ""))[:300]

                items.append({
                    "source": source,
                    "title": title,
                    "summary": summary,
                    "link": link,
                    "entry": entry,
                    "sort_key": sort_key,
                })
        except Exception as e:
            print(f"Ошибка RSS {source}: {e}", flush=True)

    items.sort(key=lambda x: x["sort_key"], reverse=True)
    return items


async def post_news(bot: Bot):
    items = fetch_fresh_items()
    if not items:
        print("Нет свежих новостей", flush=True)
        return

    posts = items[:MAX_POSTS_PER_RUN]
    print(f"Найдено {len(items)} свежих, публикую {len(posts)}", flush=True)

    for item in posts:
        # Переводим заголовок и описание одним запросом (только если текст не на русском)
        title_ru, summary_ru = await asyncio.to_thread(
            translate_pair, item["title"], item["summary"]
        )

        # Ищем картинку только для тех постов, которые реально идут в публикацию
        image_url = await asyncio.to_thread(
            extract_image_from_entry, item["entry"], item["link"]
        )

        safe_source = html.escape(item["source"])
        safe_title = html.escape(title_ru)
        safe_summary = html.escape(summary_ru)

        text = (
            f"🤖 <b>{safe_source}</b>\n\n"
            f"<b>{safe_title}</b>\n\n"
            f"{safe_summary}\n\n"
            f'🔗 <a href="{item["link"]}">Читать полностью</a>'
        )

        sent = False
        if image_url:
            try:
                await bot.send_photo(
                    CHANNEL_ID,
                    photo=image_url,
                    caption=text,
                    parse_mode=ParseMode.HTML,
                )
                sent = True
            except Exception as e:
                print(f"Не удалось отправить фото ({image_url}), шлю текстом: {e}", flush=True)

        if not sent:
            try:
                await bot.send_message(
                    CHANNEL_ID,
                    text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
                sent = True
            except Exception as e:
                print(f"Ошибка отправки сообщения: {e}", flush=True)

        if sent:
            seen_urls.add(item["link"])
            print(f"Опубликовано ({'с фото' if image_url else 'без фото'}): {title_ru[:60]}", flush=True)

        await asyncio.sleep(3)


async def run_bot():
    try:
        print(f"Старт бота. CHANNEL_ID={CHANNEL_ID}", flush=True)
        bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
        me = await bot.get_me()
        print(f"Токен действителен: @{me.username}", flush=True)

        scheduler = AsyncIOScheduler()
        scheduler.add_job(post_news, "interval", minutes=POST_INTERVAL_MINUTES, args=[bot])
        scheduler.start()
        print("Бот запущен, планировщик работает", flush=True)

        await asyncio.Event().wait()
    except Exception as e:
        print(f"КРИТИЧЕСКАЯ ОШИБКА: {e}", flush=True)


def start_bot_thread():
    asyncio.run(run_bot())


if __name__ == "__main__":
    bot_thread = threading.Thread(target=start_bot_thread, daemon=True)
    bot_thread.start()
    app.run(host="0.0.0.0", port=PORT)

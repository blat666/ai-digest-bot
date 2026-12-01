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
from deep_translator import GoogleTranslator
from flask import Flask
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
CHANNEL_ID = os.getenv("CHANNEL_ID")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
PORT = int(os.environ.get("PORT", 10000))

# ---- Источники RSS: название -> ссылка ----
RSS_FEEDS = {
    # Новости ИИ
    "🤖 Tproger AI": "https://tproger.ru/tag/ai/feed/",
    "🤖 Habr: ИИ": "https://habr.com/ru/rss/hubs/artificial_intelligence/all/",
    "🤖 TechCrunch AI": "https://techcrunch.com/category/artificial-intelligence/feed/",
    "🤖 VentureBeat AI": "https://venturebeat.com/category/ai/feed/",
    "🤖 The Verge AI": "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml",
    "🤖 Wired AI": "https://www.wired.com/feed/tag/ai/latest/rss",
    "🤖 SiliconANGLE AI": "https://siliconangle.com/category/ai/feed/",
    # Юмор, баги и ИИ-фейлы
    "😂 ИИ-фейлы (Reddit)": "https://www.reddit.com/r/ChatGPT/top/.rss?t=day",
    "🤦‍♂️ Баги и софт (SoftwareGore)": "https://www.reddit.com/r/softwaregore/top/.rss?t=day",
    "💻 IT-юмор (ProgrammerHumor)": "https://www.reddit.com/r/ProgrammerHumor/top/.rss?t=day",
    "📰 Техно-курьёзы (The Register)": "https://www.theregister.com/offbeat/headlines.rss",
}

# ---- Настройки ----
MAX_POSTS_PER_RUN = 3
FRESH_HOURS = 24
POST_INTERVAL_MINUTES = 1

GEMINI_MODELS = [
    "gemini-3.1-flash-lite-preview",
    "gemini-3-flash-preview",
    "gemini-2.5-flash-lite",
]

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
    """Считаем текст русским, только если кириллицы больше, чем латиницы."""
    cyrillic = len(re.findall(r"[а-яА-ЯёЁ]", text))
    latin = len(re.findall(r"[a-zA-Z]", text))
    return cyrillic > latin


def _translate_with_gemini(title: str, summary: str) -> tuple[str, str] | None:
    """Переводит заголовок и описание на живой русский язык через Gemini API."""
    if not GEMINI_API_KEY:
        return None

    prompt = (
        "Переведи заголовок и краткое описание IT/ИИ-новости с английского на естественный русский язык "
        "для Telegram-канала. Сохраняй термины (LLM, API, GPU и т.д.). "
        "Верни ответ СТРОГО в две строки без лишних комментариев и кавычек:\n"
        "TITLE: <переведённый заголовок>\n"
        "SUMMARY: <переведённое описание или пусто, если его нет>\n\n"
        f"Исходный заголовок: {title}\n"
        f"Исходное описание: {summary}"
    )

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2},
    }

    for model in GEMINI_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_API_KEY}"
        try:
            resp = requests.post(url, json=payload, timeout=15)
            if resp.status_code == 200:
                data = resp.json()
                reply = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                t_ru = title
                s_ru = summary
                for line in reply.splitlines():
                    if line.startswith("TITLE:"):
                        t_ru = line.replace("TITLE:", "", 1).strip()
                    elif line.startswith("SUMMARY:"):
                        s_ru = line.replace("SUMMARY:", "", 1).strip()
                return t_ru, (s_ru if summary else "")
            if resp.status_code == 404:
                continue
            print(f"Gemini ({model}) ошибка {resp.status_code}: {resp.text[:150]}", flush=True)
        except Exception as e:
            print(f"Gemini ({model}) исключение: {e}", flush=True)

    return None


def _translate_fallback(text: str) -> str | None:
    """Запасной переводчик через GoogleTranslator."""
    if not text:
        return text
    try:
        return GoogleTranslator(source="en", target="ru").translate(text[:450])
    except Exception as e:
        print(f"Google fallback ошибка: {e}", flush=True)
        return None


def translate_pair(title: str, summary: str) -> tuple[str, str]:
    """Переводит заголовок и описание на русский."""
    if is_russian(f"{title} {summary}"):
        return title, summary

    gemini_res = _translate_with_gemini(title, summary)
    if gemini_res:
        return gemini_res

    title_ru = _translate_fallback(title) or title
    summary_ru = ""
    if summary:
        time.sleep(1)
        summary_ru = _translate_fallback(summary) or summary

    return title_ru, summary_ru


def extract_image_from_entry(entry, link: str) -> str | None:
    """Достаёт URL картинки из RSS-записи, а если там нет — из og:image самой статьи."""
    if any(domain in link for domain in ["i.redd.it", "i.imgur.com"]):
        return link

    media_content = entry.get("media_content", [])
    for media in media_content:
        url = media.get("url", "")
        if url and ("image" in media.get("type", "image") or url.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))):
            return url

    media_thumb = entry.get("media_thumbnail", [])
    if media_thumb and media_thumb[0].get("url"):
        return media_thumb[0]["url"]

    for enc in entry.get("enclosures", []):
        if "image" in enc.get("type", "") and enc.get("href"):
            return enc["href"]

    raw_html = ""
    if entry.get("content"):
        raw_html += entry["content"][0].get("value", "")
    raw_html += entry.get("summary", "")

    if "<img" in raw_html:
        soup = BeautifulSoup(raw_html, "html.parser")
        for img in soup.find_all("img"):
            src = img.get("src", "")
            if src.startswith("http") and not any(x in src.lower() for x in ["pixel", "tracker", "1x1", "avatar", "thumb"]):
                return src

    if "reddit.com" not in link:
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
            resp = requests.get(url, headers=HEADERS, timeout=10)
            feed = feedparser.parse(resp.text)

            limit = 2 if "reddit.com" in url else 15

            for entry in feed.entries[:limit]:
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

                if "reddit.com" in url:
                    summary = ""
                else:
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
    items = await asyncio.to_thread(fetch_fresh_items)
    if not items:
        print("Нет свежих новостей", flush=True)
        return

    print(f"Найдено {len(items)} свежих", flush=True)
    published_count = 0

    for item in items:
        if published_count >= MAX_POSTS_PER_RUN:
            break

        image_url = await asyncio.to_thread(
            extract_image_from_entry, item["entry"], item["link"]
        )

        if "reddit.com" in item["link"] and not image_url:
            seen_urls.add(item["link"])
            print(f"Пропущен пост Reddit без картинки: {item['title'][:50]}", flush=True)
            continue

        title_ru, summary_ru = await asyncio.to_thread(
            translate_pair, item["title"], item["summary"]
        )

        safe_source = html.escape(item["source"])
        safe_title = html.escape(title_ru)
        safe_summary = html.escape(summary_ru)

        body = f"\n\n{safe_summary}" if safe_summary else ""
        link_label = "Смотреть тред" if "reddit.com" in item["link"] else "Читать полностью"

        text = (
            f"<b>{safe_source}</b>\n\n"
            f"<b>{safe_title}</b>"
            f"{body}\n\n"
            f'🔗 <a href="{item["link"]}">{link_label}</a>'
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
            published_count += 1
            print(f"Опубликовано ({'с фото' if image_url else 'без фото'}): {title_ru[:60]}", flush=True)

        await asyncio.sleep(4)


async def run_bot():
    try:
        print(f"Старт бота. CHANNEL_ID={CHANNEL_ID}", flush=True)
        bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
        me = await bot.get_me()
        print(f"Токен действителен: @{me.username}", flush=True)

        scheduler = AsyncIOScheduler()
        scheduler.add_job(
            post_news,
            "interval",
            minutes=POST_INTERVAL_MINUTES,
            args=[bot],
            max_instances=1,
            coalesce=True,
        )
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

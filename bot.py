import asyncio
import html
import os
import re
import sqlite3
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

# ---- Источники RSS: название -> (ссылка, категория) ----
RSS_FEEDS = {
    "Tproger AI": ("https://tproger.ru/tag/ai/feed/", "news"),
    "Habr: ИИ": ("https://habr.com/ru/rss/hubs/artificial_intelligence/all/", "news"),
    "TechCrunch AI": ("https://techcrunch.com/category/artificial-intelligence/feed/", "news"),
    "VentureBeat AI": ("https://venturebeat.com/category/ai/feed/", "news"),
    "The Verge AI": ("https://www.theverge.com/rss/ai-artificial-intelligence/index.xml", "news"),
    "Wired AI": ("https://www.wired.com/feed/tag/ai/latest/rss", "news"),
    "SiliconANGLE AI": ("https://siliconangle.com/category/ai/feed/", "news"),
    "Reddit ChatGPT": ("https://www.reddit.com/r/ChatGPT/top/.rss?t=day", "fun"),
    "Reddit SoftwareGore": ("https://www.reddit.com/r/softwaregore/top/.rss?t=day", "fun"),
    "Reddit ProgrammerHumor": ("https://www.reddit.com/r/ProgrammerHumor/top/.rss?t=day", "fun"),
    "The Register Offbeat": ("https://www.theregister.com/offbeat/headlines.rss", "fun"),
}

# ---- Настройки ----
MAX_POSTS_PER_RUN = 1
FRESH_HOURS = 3
POST_INTERVAL_MINUTES = 30
DB_PATH = "history.db"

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

STOP_WORDS = {
    "как", "что", "для", "при", "или", "без", "под", "над", "про", "это", "все", "его", "она", "они",
    "the", "and", "for", "with", "that", "from", "into", "over", "after", "new", "its", "are", "was",
    "will", "can", "now", "more", "about", "how", "why", "what", "who", "says", "said",
}

app = Flask(__name__)


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS published (
                url TEXT PRIMARY KEY,
                title TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )


def is_url_seen(url: str) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute("SELECT 1 FROM published WHERE url = ?", (url,))
        return cur.fetchone() is not None


def get_recent_titles(limit: int = 40) -> list[str]:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute("SELECT title FROM published ORDER BY rowid DESC LIMIT ?", (limit,))
        return [row[0] for row in cur.fetchall() if row[0]]


def mark_as_seen(url: str, title: str):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO published (url, title) VALUES (?, ?)",
            (url, title),
        )
        conn.execute(
            "DELETE FROM published WHERE rowid NOT IN (SELECT rowid FROM published ORDER BY rowid DESC LIMIT 500)"
        )


def _tokenize(text: str) -> set[str]:
    words = re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9]{3,}", text.lower())
    return {w for w in words if w not in STOP_WORDS}


def is_duplicate_topic(new_title: str, recent_titles: list[str]) -> bool:
    new_tokens = _tokenize(new_title)
    if len(new_tokens) < 2:
        return False

    for old_title in recent_titles:
        old_tokens = _tokenize(old_title)
        if not old_tokens:
            continue
        overlap = len(new_tokens & old_tokens)
        similarity = overlap / min(len(new_tokens), len(old_tokens))
        if similarity >= 0.5:
            return True
    return False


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
    cyrillic = len(re.findall(r"[а-яА-ЯёЁ]", text))
    latin = len(re.findall(r"[a-zA-Z]", text))
    return cyrillic > latin


def _parse_gemini_reply(reply: str) -> dict:
    result = {"title": "", "body": "", "takeaway": "", "tag": "#нейросети"}
    for line in reply.splitlines():
        if line.startswith("TITLE:"):
            result["title"] = line.replace("TITLE:", "", 1).strip()
        elif line.startswith("BODY:"):
            result["body"] = line.replace("BODY:", "", 1).strip()
        elif line.startswith("TAKEAWAY:"):
            result["takeaway"] = line.replace("TAKEAWAY:", "", 1).strip()
        elif line.startswith("TAG:"):
            tag = line.replace("TAG:", "", 1).strip().split()[0]
            if tag.startswith("#"):
                result["tag"] = tag
    return result


def _rewrite_with_gemini(title: str, summary: str, category: str) -> dict | None:
    if not GEMINI_API_KEY:
        return None

    if category == "fun":
        prompt = (
            "Ты редактор популярного Telegram-канала про ИИ и технологии. "
            "Переведи на живой, ироничный русский язык заголовок смешного поста/мема про нейросети или IT-баги. "
            "Не пиши длинных объяснений — весь юмор на картинке. "
            "Верни ответ СТРОГО в 3 строки без маркдауна и кавычек:\n"
            "TITLE: <короткий цепляющий заголовок с 1 подходящим эмодзи в начале>\n"
            "BODY: <1 короткое ироничное предложение-подводка или пусто, если заголовок самодостаточен>\n"
            "TAG: #фейлы или #юмор\n\n"
            f"Исходный заголовок: {title}\n"
            f"Контекст: {summary}"
        )
    else:
        prompt = (
            "Ты автор популярного Telegram-канала про нейросети и ИИ. "
            "На основе исходных данных напиши короткий, интересный пост на естественном русском языке "
            "(если исходник на английском — переведи и адаптируй, если на русском — сделай ёмкую выжимку). "
            "Убери канцелярит и воду. Сохраняй IT-термины (LLM, API, GPU и т.д.). "
            "Верни ответ СТРОГО в 4 строки без маркдауна (без звёздочек и решёток внутри текста):\n"
            "TITLE: <цепляющий заголовок с 1 подходящим эмодзи в начале>\n"
            "BODY: <суть новости в 2 коротких предложениях>\n"
            "TAKEAWAY: <1 короткое предложение: почему это важно или как применить на практике>\n"
            "TAG: <один хештег из списка: #новости, #инструменты, #разработка, #индустрия>\n\n"
            f"Исходный заголовок: {title}\n"
            f"Исходное описание: {summary}"
        )

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.4},
    }

    for model in GEMINI_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_API_KEY}"
        try:
            resp = requests.post(url, json=payload, timeout=15)
            if resp.status_code == 200:
                data = resp.json()
                reply = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                parsed = _parse_gemini_reply(reply)
                if parsed["title"]:
                    return parsed
            elif resp.status_code != 404:
                print(f"Gemini ({model}) ошибка {resp.status_code}: {resp.text[:150]}", flush=True)
        except Exception as e:
            print(f"Gemini ({model}) исключение: {e}", flush=True)

    return None


def _translate_fallback(text: str) -> str:
    if not text or is_russian(text):
        return text
    try:
        return GoogleTranslator(source="en", target="ru").translate(text[:450]) or text
    except Exception as e:
        print(f"Google fallback ошибка: {e}", flush=True)
        return text


def format_post_content(item: dict) -> tuple[str, str]:
    rewritten = _rewrite_with_gemini(item["title"], item["summary"], item["category"])

    if rewritten:
        clean_title = rewritten["title"]
        safe_title = html.escape(clean_title)
        safe_body = html.escape(rewritten["body"])
        safe_takeaway = html.escape(rewritten["takeaway"])
        safe_tag = html.escape(rewritten["tag"])

        parts = [f"<b>{safe_title}</b>"]
        if safe_body:
            parts.append(safe_body)
        if safe_takeaway:
            parts.append(f"💡 <i>{safe_takeaway}</i>")

        link_label = "Смотреть тред" if "reddit.com" in item["link"] else "Читать источник"
        footer = f'{safe_tag} · <a href="{item["link"]}">{link_label}</a>'
        parts.append(footer)

        return clean_title, "\n\n".join(parts)

    title_ru = _translate_fallback(item["title"])
    summary_ru = _translate_fallback(item["summary"]) if item["summary"] else ""
    safe_title = html.escape(title_ru)
    safe_summary = html.escape(summary_ru)
    tag = "#юмор" if item["category"] == "fun" else "#новости"

    parts = [f"<b>{safe_title}</b>"]
    if safe_summary:
        parts.append(safe_summary)
    parts.append(f'{tag} · <a href="{item["link"]}">Источник</a>')

    return title_ru, "\n\n".join(parts)


def extract_image_from_entry(entry, link: str) -> str | None:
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

    for source, (url, category) in RSS_FEEDS.items():
        try:
            resp = requests.get(url, headers=HEADERS, timeout=10)
            feed = feedparser.parse(resp.text)

            limit = 2 if "reddit.com" in url else 10

            for entry in feed.entries[:limit]:
                link = entry.get("link", "").strip()
                if not link or is_url_seen(link):
                    continue

                published = entry.get("published_parsed") or entry.get("updated_parsed")
                if published:
                    pub_dt = datetime(*published[:6], tzinfo=timezone.utc)
                    if pub_dt < threshold:
                        continue
                    sort_key = pub_dt
                else:
                    sort_key = now

                title = clean_html(entry.get("title", ""))[:220]

                if "reddit.com" in url:
                    summary = ""
                else:
                    summary = clean_html(entry.get("summary", ""))[:450]

                items.append({
                    "source": source,
                    "category": category,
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
    recent_titles = get_recent_titles(40)
    published_count = 0

    for item in items:
        if published_count >= MAX_POSTS_PER_RUN:
            break

        if is_duplicate_topic(item["title"], recent_titles):
            mark_as_seen(item["link"], item["title"])
            print(f"Пропущен дубль темы (оригинал): {item['title'][:55]}", flush=True)
            continue

        image_url = await asyncio.to_thread(
            extract_image_from_entry, item["entry"], item["link"]
        )

        if "reddit.com" in item["link"] and not image_url:
            mark_as_seen(item["link"], item["title"])
            print(f"Пропущен пост Reddit без картинки: {item['title'][:50]}", flush=True)
            continue

        title_ru, post_text = await asyncio.to_thread(format_post_content, item)

        if is_duplicate_topic(title_ru, recent_titles):
            mark_as_seen(item["link"], title_ru)
            print(f"Пропущен дубль темы (перевод): {title_ru[:55]}", flush=True)
            continue

        sent = False
        if image_url:
            try:
                await bot.send_photo(
                    CHANNEL_ID,
                    photo=image_url,
                    caption=post_text[:1024],
                    parse_mode=ParseMode.HTML,
                )
                sent = True
            except Exception as e:
                print(f"Не удалось отправить фото ({image_url}), шлю текстом: {e}", flush=True)

        if not sent:
            try:
                await bot.send_message(
                    CHANNEL_ID,
                    post_text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
                sent = True
            except Exception as e:
                print(f"Ошибка отправки сообщения: {e}", flush=True)

        if sent:
            mark_as_seen(item["link"], title_ru)
            recent_titles.insert(0, title_ru)
            published_count += 1
            print(f"Опубликовано ({'с фото' if image_url else 'без фото'}): {title_ru[:60]}", flush=True)

        await asyncio.sleep(3)


async def run_bot():
    try:
        init_db()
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
        print(f"Бот запущен, постинг каждые {POST_INTERVAL_MINUTES} мин.", flush=True)

        await asyncio.Event().wait()
    except Exception as e:
        print(f"КРИТИЧЕСКАЯ ОШИБКА: {e}", flush=True)


def start_bot_thread():
    asyncio.run(run_bot())


if __name__ == "__main__":
    bot_thread = threading.Thread(target=start_bot_thread, daemon=True)
    bot_thread.start()
    app.run(host="0.0.0.0", port=PORT)

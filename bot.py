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


# ---- Работа с историей (SQLite) ----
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
    """Проверяет, не публиковалась ли уже новость на эту же тему из другого источника."""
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

            limit = 2 if "reddit.com" in url else 10

            for entry in feed.entries[:limit]:
                link = entry.get("link", "").strip()
                if not link or is_url_seen(link):
                    continue

                published = entry

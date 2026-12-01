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


def _rewrite_with_gemini(title: str, summary: str, category: str) -> dict | None:
    """Переводит и упаковывает пост в живой авторский формат через Gemini API."""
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
                if result["title"]:
                    return result

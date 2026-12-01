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
                t_ru, s_ru = title, summary
                for line in reply.splitlines():
                    if line.startswith("TITLE:"):

"""Публичная лента канала `t.me/s/<username>` — по ней `resolve_unknown` (app/publish/runner.py) узнаёт, ушёл ли пост
после обрыва связи с Telegram: Bot API историю канала не читает, а каналы публичные. Разбор ленты — тот же, что у
сборщика tg_web. Пост ищется по началу текста: в ленте эмодзи — картинки, переносы — `<br>`, а у нас — HTML Telegram,
поэтому сравниваются только буквы и цифры."""
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

from app.collectors.tg_web import parse_tg_web
from app.http import FetchResult
from app.textutil import strip_html

LEAD_MAX = 80     # букв и цифр начала поста для поиска: посты с одинаковым началом такой длины в канале не бывают
LEAD_MIN = 12     # первый абзац короче (например, одни эмодзи) — ищем по началу всего текста


@dataclass(frozen=True)
class FeedPost:
    id: int                  # номер сообщения в канале
    at: datetime             # время поста по Telegram, UTC
    text: str                # letters(текст)


def letters(text: str) -> str:
    """Только буквы и цифры, в нижнем регистре (NFKC)."""
    return "".join(ch for ch in unicodedata.normalize("NFKC", text).casefold() if ch.isalnum())


def lead(html: str) -> str:
    """Начало поста для поиска в ленте: первый абзац (до пустой строки) — LEAD_MAX знаков `letters`; короче LEAD_MIN —
    начало всего текста. Пустая строка — искать нечем."""
    first = letters(strip_html(re.split(r"\n\s*\n", html.strip(), maxsplit=1)[0]))
    return (first if len(first) >= LEAD_MIN else letters(strip_html(html)))[:LEAD_MAX]


def parse_feed(r: FetchResult, username: str) -> tuple[list[FeedPost] | None, str]:
    """Посты канала `username` из ответа на `t.me/s/<username>`: (посты, "") или (None, почему ленте не верим) — не
    200, увод на другую страницу (канал закрыт или переименован), ни одного поста этого канала с датой."""
    if r.status != 200:
        return None, f"ответ {r.status}"
    if urlsplit(r.url).path.rstrip("/").casefold() != f"/s/{username}".casefold():
        return None, f"увела на {r.url}"
    posts = []
    for item in parse_tg_web(r.content, r.content_type):
        channel, _, num = item.external_key.partition("/")
        if channel.casefold() == username.casefold() and num.isdigit() and item.published_at is not None:
            posts.append(FeedPost(int(num), item.published_at, letters(item.text)))
    return (posts, "") if posts else (None, "постов канала нет")

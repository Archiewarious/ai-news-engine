"""Сборщик tg_web: публичная веб-лента канала `https://t.me/s/<канал>` (адрес источника). `config` не нужен.

Элемент — сообщение `.tgme_widget_message[data-post]`: `external_key` — `data-post` («<канал>/<id>»), `url` — ссылка
даты сообщения, `text` — текст сообщения (без цитаты ответа), `title` — его первая строка (до 200 знаков),
`published_at` — `time[datetime]`, `images` — фото из `background-image`, `links` — ссылка «Forwarded from» (первой)
и ссылки из текста, кроме хэштегов (ссылки на тот же хост с параметром `q`). Сообщение без текста и без ссылок в
тексте (фото, видео, опрос без подписи) пропускается и в `found` не считается: если вёрстка поменяется и текст
перестанет находиться, опрос станет «пустым» (`found == 0`), а не «нового нет».
"""
import logging
import re
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from app.collectors.base import (ENTRY_ERRORS, CollectResult, RawItemIn, abs_http, element_links, element_text,
                                 fetch_source, parse_html, to_utc)
from app.http import Fetcher, host_key

log = logging.getLogger(__name__)

_BG_URL = re.compile(r"background-image:\s*url\(['\"]?([^'\")]+)['\"]?\)")
_TITLE_MAX = 200


def _hashtag(link: str, own_host: str) -> bool:
    parts = urlsplit(link)
    return host_key(link) == own_host and any(k == "q" for k, _ in parse_qsl(parts.query, keep_blank_values=True))


def _message(msg) -> RawItemIn | None:
    key = msg.get("data-post").strip()
    date_a = msg.cssselect("a.tgme_widget_message_date[href]")
    url = abs_http(date_a[0].get("href"), "https://t.me/") if date_a else None
    url = url or f"https://t.me/{key}"
    body = msg.cssselect(".tgme_widget_message_bubble > .tgme_widget_message_text")
    links, text = [], ""
    if body:
        own_host = host_key(url)
        links = [u for u in element_links(body[0], url, own_url=url) if not _hashtag(u, own_host)]
        text = element_text(body[0])
    if not text and not links:
        return None
    for a in msg.cssselect("a.tgme_widget_message_forwarded_from_name[href]")[:1]:
        origin = abs_http(a.get("href"), url)
        if origin and origin not in links:
            links.insert(0, origin)
    when = msg.cssselect(".tgme_widget_message_date time[datetime]") or msg.cssselect("time[datetime]")
    published = None
    if when:
        try:
            published = to_utc(datetime.fromisoformat(when[0].get("datetime")))
        except ValueError:
            published = None
    images = []
    for wrap in msg.cssselect(".tgme_widget_message_photo_wrap[style]"):
        m = _BG_URL.search(wrap.get("style"))
        img = abs_http(m.group(1), url) if m else None
        if img and img not in images:
            images.append(img)
    return RawItemIn(
        external_key=key,
        url=url,
        title=text.split("\n", 1)[0][:_TITLE_MAX],
        text=text,
        published_at=published,
        images=images,
        links=links,
    )


def parse_tg_web(data: bytes, content_type: str | None = None) -> list[RawItemIn]:
    doc = parse_html(data, content_type)
    if doc is None:
        return []
    items = []
    for msg in doc.cssselect(".tgme_widget_message[data-post]"):
        try:
            item = _message(msg)
        except ENTRY_ERRORS as e:
            log.warning("tg_web: сообщение %r пропущено: %r", msg.get("data-post"), e)
            continue
        if item is not None:
            items.append(item)
    return items


async def collect(source: Any, fetcher: Fetcher) -> CollectResult:
    r, done = await fetch_source(source, fetcher)
    if done:
        return done
    items = parse_tg_web(r.content, r.content_type)
    return CollectResult(items, r.status, r.etag, r.last_modified, found=len(items))

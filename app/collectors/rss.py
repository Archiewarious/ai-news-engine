"""Сборщик rss: RSS 2.0 и Atom через feedparser. `config` не нужен.

- Тело — байтами в `io.BytesIO`: строку feedparser сам принял бы за URL или путь к файлу и пошёл бы туда (SSRF,
  чтение локальных файлов). Кодировку определяет feedparser: Content-Type, затем `<?xml encoding>`.
- `external_key` — id записи (`<id>`/`<guid>`), без него — `canonical_url(link)`; запись без того и другого
  пропускается, как и запись, на которой разбор упал. Негодная ссылка записи (кривой порт) — `url == ""`.
- `published_at` — `published`, иначе `updated` (UTC); без даты — None.
- `text` — тело записи (`content`, иначе `summary`) обычным текстом; `links` — ссылки из тела без ссылки на саму
  запись; `images` — `<img>` из тела, `media:content`/вложения-картинки и `media:thumbnail`, кроме мелких
  (заявленная ширина < 200 px — это аватары, как в лентах релизов GitHub).
"""
import calendar
import io
import logging
from datetime import datetime, timezone
from typing import Any

import feedparser

from app.collectors.base import (ENTRY_ERRORS, CollectResult, RawItemIn, abs_http, element_images, element_links,
                                 element_text, fetch_source, parse_fragment)
from app.http import Fetcher
from app.textutil import canonical_url

log = logging.getLogger(__name__)

_MIN_THUMB_WIDTH = 200


def _date(entry) -> datetime | None:
    for key in ("published_parsed", "updated_parsed"):
        t = entry.get(key)
        if t:
            return datetime.fromtimestamp(calendar.timegm(t), timezone.utc)
    return None


def _body(entry) -> str:
    content = entry.get("content") or []
    if content and content[0].get("value"):
        return content[0]["value"]
    return entry.get("summary") or ""


def _media_images(entry, base_url: str) -> list[str]:
    out = []
    for m in entry.get("media_content") or []:
        if (m.get("medium") == "image" or (m.get("type") or "").startswith("image/")):
            out.append(abs_http(m.get("url"), base_url))
    for enc in entry.get("enclosures") or []:
        if (enc.get("type") or "").startswith("image/"):
            out.append(abs_http(enc.get("href") or enc.get("url"), base_url))
    for t in entry.get("media_thumbnail") or []:
        width = str(t.get("width") or "")
        if width.isdigit() and int(width) < _MIN_THUMB_WIDTH:
            continue
        out.append(abs_http(t.get("url"), base_url))
    return [u for u in out if u]


def _entry_item(entry, base_url: str) -> RawItemIn | None:
    url = abs_http(entry.get("link"), base_url) or ""
    key = (entry.get("id") or "").strip() or (canonical_url(url) if url else "")
    if not key:
        return None
    root = parse_fragment(_body(entry))
    images, links, body = [], [], ""
    if root is not None:
        images = element_images(root, url or base_url)
        links = element_links(root, url or base_url, own_url=url or None)
        body = element_text(root)
    for img in _media_images(entry, base_url):
        if img not in images:
            images.append(img)
    return RawItemIn(
        external_key=key,
        url=url,
        title=" ".join((entry.get("title") or "").split()),
        text=body,
        published_at=_date(entry),
        images=images,
        links=links,
    )


def parse_rss(data: bytes, base_url: str, content_type: str | None = None) -> list[RawItemIn]:
    # Без базового адреса: feedparser иначе «разрешает» и <id> как относительный URL (t3_… у Reddit).
    feed = feedparser.parse(io.BytesIO(data), response_headers={"content-type": content_type} if content_type else None)
    items = []
    for entry in feed.entries:
        try:
            item = _entry_item(entry, base_url)
        except ENTRY_ERRORS as e:
            log.warning("rss %s: запись %r пропущена: %r", base_url, entry.get("id") or entry.get("link"), e)
            continue
        if item is not None:
            items.append(item)
    return items


async def collect(source: Any, fetcher: Fetcher) -> CollectResult:
    r, done = await fetch_source(source, fetcher)
    if done:
        return done
    items = parse_rss(r.content, r.url, r.content_type)
    return CollectResult(items, r.status, r.etag, r.last_modified, found=len(items))

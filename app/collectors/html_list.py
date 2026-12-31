"""Сборщик html_list: список статей на HTML-странице по CSS-селекторам из `config` источника.

Ключи `config` (селекторы — CSS, lxml + cssselect; все, кроме `item`, ищутся внутри элемента списка):
- `item` (обязательно) — элемент списка: сама ссылка `<a>` или блок, в котором она лежит. Селектор должен
  выбирать статьи, а не разделы и категории: у блоков со ссылкой на статью и меткой раздела берите блок и
  `link` на ссылку статьи.
- `link` — ссылка статьи внутри блока; по умолчанию — сам элемент, если это `<a href>`, иначе первая `a[href]`.
- `title` — заголовок; не задан, не нашёлся или пуст — текст ссылки; пуст и он — элемент пропускается.
- `date` — дата: атрибут `datetime`, иначе текст (ISO 8601, «Oct 22, 2026», «Sept 3, 2026», «October 22, 2026»,
  «22 Oct 2026», «22 October 2026»); не разобралась — None.
- `text` — аннотация; по умолчанию пусто.

Селекторы проверяет паспорт темы (app/passport.py). `external_key` — `canonical_url(url)`; повтор той же статьи на
странице отбрасывается. Элемент без годной ссылки или заголовка пропускается и в `found` не считается: так
поломка селектора `link` или `title` видна как «пустой опрос» (`found == 0`), а не как «нового нет».
"""
import logging
import re
from datetime import datetime
from typing import Any

from app.collectors.base import (ENTRY_ERRORS, CollectResult, RawItemIn, abs_http, element_text, fetch_source,
                                 parse_html, source_config, to_utc)
from app.http import Fetcher
from app.textutil import canonical_url

log = logging.getLogger(__name__)

_DATE_FORMATS = ("%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y")
_SEPT = re.compile(r"\bSept\b", re.IGNORECASE)      # %b знает только «Sep»


def parse_date(value: str | None) -> datetime | None:
    value = _SEPT.sub("Sep", " ".join((value or "").split()))
    if not value:
        return None
    try:
        return to_utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        pass
    for fmt in _DATE_FORMATS:
        try:
            return to_utc(datetime.strptime(value, fmt))
        except ValueError:
            continue
    return None


def _first(el, selector: str | None):
    if not selector:
        return None
    found = el.cssselect(selector)
    return found[0] if found else None


def _link(el, selector: str | None):
    if selector:
        return _first(el, selector)
    if el.tag == "a" and el.get("href"):
        return el
    return _first(el, "a[href]")


def _words(el) -> str:
    return " ".join(el.text_content().split()) if el is not None else ""


def _item(el, base_url: str, config: dict) -> RawItemIn | None:
    """Статья из элемента списка или None, если нет годной ссылки или заголовка."""
    a = _link(el, config.get("link"))
    url = abs_http(a.get("href") if a is not None else None, base_url)
    if url is None:
        return None
    title = _words(_first(el, config.get("title"))) or _words(a)
    if not title:
        return None
    date_el = _first(el, config.get("date"))
    date = None
    if date_el is not None:
        date = parse_date(date_el.get("datetime")) or parse_date(date_el.text_content())
    text_el = _first(el, config.get("text"))
    return RawItemIn(
        external_key=canonical_url(url),
        url=url,
        title=title,
        text=element_text(text_el) if text_el is not None else "",
        published_at=date,
    )


def parse_html_list(data: bytes, base_url: str, config: dict, content_type: str | None = None) -> list[RawItemIn]:
    if not config.get("item"):
        raise ValueError("html_list: в config нет селектора item")
    doc = parse_html(data, content_type)
    if doc is None:
        return []
    items, seen = [], set()
    for el in doc.cssselect(config["item"]):
        try:
            item = _item(el, base_url, config)
        except ENTRY_ERRORS as e:
            log.warning("html_list %s: элемент пропущен: %r", base_url, e)
            continue
        if item is None or item.external_key in seen:
            continue
        seen.add(item.external_key)
        items.append(item)
    return items


async def collect(source: Any, fetcher: Fetcher) -> CollectResult:
    config = source_config(source)
    r, done = await fetch_source(source, fetcher)
    if done:
        return done
    items = parse_html_list(r.content, r.url, config, r.content_type)
    return CollectResult(items, r.status, r.etag, r.last_modified, found=len(items))

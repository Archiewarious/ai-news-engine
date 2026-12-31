"""Общее для сборщиков: сырой элемент, результат опроса, реестр COLLECTORS и разбор HTML-фрагментов.

Сборщик — `async def collect(source, fetcher) -> CollectResult`; `source` — строка `sources` (asyncpg Record
или dict) с полями `url`, `config` (jsonb: dict или строка JSON), `etag`, `last_modified`. Сеть — только в
`collect`, разбор — в чистых функциях модулей (их тестируют на фикстурах). Разбор получает тело ответа байтами
(`FetchResult.content`): кодировку документа определяет он сам. Сломанная запись (кривая ссылка, неожиданная
разметка) пропускается с предупреждением в лог, остальные разбираются.
"""
import codecs
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable
from urllib.parse import urljoin, urlsplit

import lxml.etree
import lxml.html

from app.http import Fetcher, FetchResult
from app.textutil import canonical_url

log = logging.getLogger(__name__)

TEXT_MAX = 100_000                     # знаков в RawItemIn.text: дальше обрезается

# Ошибки разбора одной записи: такая запись пропускается, остальные идут дальше.
ENTRY_ERRORS = (ValueError, TypeError, KeyError, IndexError, AttributeError, lxml.etree.LxmlError)


@dataclass(frozen=True)
class RawItemIn:
    """Сырой элемент источника. `url == ""` — адреса нет (запись ленты без ссылки или с негодной ссылкой).
    `text` длиннее TEXT_MAX обрезается при создании."""
    external_key: str                 # id записи из ленты, иначе canonical_url(url)
    url: str
    title: str
    text: str                         # обычный текст, абзацы — через \n
    published_at: datetime | None     # aware UTC
    images: list[str] = field(default_factory=list)
    links: list[str] = field(default_factory=list)   # ссылки из тела, без ссылки на сам элемент

    def __post_init__(self):
        if len(self.text) > TEXT_MAX:
            object.__setattr__(self, "text", self.text[:TEXT_MAX])


@dataclass(frozen=True)
class CollectResult:
    items: list[RawItemIn]
    status: int
    etag: str | None
    last_modified: str | None
    # Только page_watch: нормализованный текст страницы при ответе 200 ("" — пусто, сигнал поломки); снимок
    # и элемент изменения из него делает page_watch.save_snapshot(conn, source, page_text) при приёме.
    page_text: str | None = None
    # Сколько пригодных элементов дал источник до отбора по содержанию: rss, html_list, tg_web — разобранные
    # записи (= len(items), отбора у них нет; сломанные и без ссылки/заголовка/текста не считаются); hn — полученные
    # истории до отбора по словам и очкам; page_watch — 1, если page_text непуст, иначе 0.
    # «Пустой опрос» (источник молча сломался) — status == 200 and found == 0; 304 — не пустой.
    found: int = 0


Collector = Callable[[Any, Fetcher], Awaitable[CollectResult]]

# kind → collect. Заполняет app/collectors/__init__.py.
COLLECTORS: dict[str, Collector] = {}


def source_config(source: Any) -> dict:
    raw = source.get("config")
    if raw is None:
        return {}
    return json.loads(raw) if isinstance(raw, str) else dict(raw)


async def fetch_source(source: Any, fetcher: Fetcher) -> tuple[FetchResult, CollectResult | None]:
    """GET `source.url` с ETag/Last-Modified источника. 200 → (ответ, None); иначе готовый пустой результат
    со статусом ответа (304 — не ошибка: нового нет), валидаторы — новые, если сервер их прислал, иначе прежние."""
    r = await fetcher.get(source["url"], etag=source.get("etag"), last_modified=source.get("last_modified"),
                          language=source_config(source).get("accept_language"))
    if r.status == 200:
        return r, None
    return r, CollectResult([], r.status, r.etag or source.get("etag"),
                            r.last_modified or source.get("last_modified"))


def to_utc(dt: datetime) -> datetime:
    """Наивное время считается UTC."""
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


# --- HTML-документ из байтов ---

_BOMS = ((codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be"))
_HEADER_CHARSET = re.compile(r"charset\s*=\s*[\"']?([^;\s\"']+)", re.IGNORECASE)
_DOC_CHARSET = re.compile(rb"<\?xml[^>]*?encoding\s*=\s*[\"']([A-Za-z0-9._:-]+)"
                          rb"|<meta[^>]*?charset\s*=\s*[\"']?([A-Za-z0-9._:-]+)", re.IGNORECASE)
_XML_DECL = re.compile(r"^\s*<\?xml[^>]*\?>")


def _encoding(data: bytes, content_type: str | None) -> tuple[str, int]:
    """(кодировка, сколько байт BOM пропустить): BOM → charset из Content-Type → `<?xml encoding>` или
    `<meta charset>` в начале документа → UTF-8. Неизвестное имя кодировки пропускается."""
    for bom, name in _BOMS:
        if data.startswith(bom):
            return name, len(bom)
    names = []
    m = _HEADER_CHARSET.search(content_type or "")
    if m:
        names.append(m.group(1))
    m = _DOC_CHARSET.search(data[:4096])
    if m:
        names.append((m.group(1) or m.group(2)).decode("ascii"))
    for name in names:
        try:
            return codecs.lookup(name).name, 0
        except LookupError:
            continue
    return "utf-8", 0


def parse_html(data: bytes, content_type: str | None = None):
    """Тело ответа → корень lxml.html; пустой или негодный документ → None. Объявление `<?xml …?>` (XHTML)
    срезается после декодирования: lxml не принимает строку с объявлением кодировки."""
    encoding, skip = _encoding(data, content_type)
    return parse_html_text(data[skip:].decode(encoding, errors="replace"))


def parse_html_text(text: str):
    """Уже декодированный документ → корень lxml.html; пустой или негодный → None (см. parse_html)."""
    text = _XML_DECL.sub("", text, count=1)
    if not text.strip():
        return None
    try:
        return lxml.html.fromstring(text)
    except lxml.etree.ParserError:          # «Document is empty» — только комментарии и т. п.
        return None


# --- фрагменты ---

_BLOCK = {"p", "div", "li", "ul", "ol", "tr", "table", "blockquote", "pre", "section", "article",
          "header", "footer", "h1", "h2", "h3", "h4", "h5", "h6"}


def element_text(el) -> str:
    """Текст элемента: <br> и блочные теги — переводы строк, пробелы внутри строки схлопнуты, пустые строки
    убраны. Меняет хвосты элементов, поэтому вызывать на дереве, которое дальше не нужно как HTML."""
    for child in el.iter():
        if child.tag == "br" or child.tag in _BLOCK:
            child.tail = "\n" + (child.tail or "")
            if child.tag != "br":
                child.text = "\n" + (child.text or "")
    lines = (" ".join(line.split()) for line in el.text_content().splitlines())
    return "\n".join(line for line in lines if line)


def parse_fragment(html: str):
    """HTML-фрагмент → корневой <div>; пустой фрагмент → None."""
    if not html or not html.strip():
        return None
    return lxml.html.fragment_fromstring(html, create_parent="div")


def abs_http(href: str | None, base_url: str) -> str | None:
    """Абсолютная http(s)-ссылка без фрагмента или None (mailto:, javascript:, пустая, кривой порт или хост)."""
    if not href or not href.strip():
        return None
    try:
        parts = urlsplit(urljoin(base_url, href.strip()))
        parts.port                          # ValueError: порт не число или вне 0–65535
        host = parts.hostname
    except ValueError:                      # кривой порт или IPv6
        return None
    if parts.scheme not in ("http", "https") or not host:
        return None
    return parts._replace(fragment="").geturl()


def element_links(el, base_url: str, own_url: str | None = None) -> list[str]:
    """Уникальные http(s)-ссылки <a href> в порядке появления, без ссылки на сам элемент."""
    own_url = abs_http(own_url, base_url)
    own = canonical_url(own_url) if own_url else None
    out: list[str] = []
    seen: set[str] = set()
    for a in el.iter("a"):
        url = abs_http(a.get("href"), base_url)
        if url is None:
            continue
        key = canonical_url(url)
        if key == own or key in seen:
            continue
        seen.add(key)
        out.append(url)
    return out


_SIZE = re.compile(r"\s*(\d+)")


def _tiny(img) -> bool:
    """Пиксель-счётчик: заявленная ширина или высота ≤ 2."""
    for attr in ("width", "height"):
        m = _SIZE.match(img.get(attr) or "")
        if m and int(m.group(1)) <= 2:
            return True
    return False


def element_images(el, base_url: str) -> list[str]:
    """Картинки <img>: адрес — `data-src` (ленивая загрузка), иначе первый из `srcset`, иначе `src`.
    GIF и пиксели (ширина или высота ≤ 2) пропускаются."""
    out: list[str] = []
    for img in el.iter("img"):
        if _tiny(img):
            continue
        srcset = (img.get("srcset") or "").split(",")[0].split()
        candidates = (img.get("data-src"), srcset[0] if srcset else None, img.get("src"))
        url = next((u for u in (abs_http(c, base_url) for c in candidates) if u), None)
        if url and not urlsplit(url).path.lower().endswith(".gif") and url not in out:
            out.append(url)
    return out

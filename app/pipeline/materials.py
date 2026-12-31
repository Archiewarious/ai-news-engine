"""Материалы истории: первоисточник, его текст и картинка. Общий код шагов (`edit`, `report`, `images`) и
экспорта историй (tools/export_stories.py).

Политика первоисточника — `modules.edit.factcheck` паспорта:
- strict — факты только из official/primary; первоисточник не скачался — спасает только сырьё official;
- relaxed — первоисточником может быть и secondary, ссылка обязательна;
- off — первоисточником может быть любое сырьё; ссылка на источник остаётся.
"""
import json
import logging
import re
from urllib.parse import urljoin, urlsplit

import asyncpg
import httpx
import trafilatura

from app.collectors.base import parse_html_text
from app.db import get_setting, set_setting
from app.http import Fetcher, host_key
from app.imagecheck import readme_image
from app.passport import TRUSTS, Passport
from app.textutil import canonical_url

log = logging.getLogger(__name__)

TEXT_MAX = 60_000                    # знаков текста первоисточника в запросе
FIRST_HAND = ("official", "primary")
# Чей адрес может стать ссылкой на источник и чей текст заменяет нескачанный первоисточник — по режиму factcheck.
URL_TRUSTS = {"strict": FIRST_HAND, "relaxed": ("official", "primary", "secondary"), "off": TRUSTS}
FALLBACK_TRUSTS = {"strict": ("official",), "relaxed": ("official", "primary", "secondary"), "off": TRUSTS}
SITE_IMAGE = "site_image:"           # ключ settings + хост: og:image главной страницы (заглушка сайта)

_ITEMS = """
SELECT src.id AS source_id, src.name AS source, src.kind, src.trust, src.url AS source_url,
       r.url, r.title, r.text, r.images, r.links
FROM raw_items r JOIN sources src ON src.id = r.source_id
WHERE r.story_id = $1 ORDER BY array_position($2::text[], src.trust), r.id
"""


def extract_main_text(html: str, limit: int = TEXT_MAX) -> str:
    """Основной текст страницы (trafilatura), не длиннее limit знаков; нечего извлечь — пустая строка."""
    if not html or not html.strip():
        return ""
    text = trafilatura.extract(html, include_comments=False, include_tables=True, include_links=False,
                               include_images=False, deduplicate=False) or ""
    return text[:limit]


PAGE_MIN_WORDS = 80   # меньше слов в основном тексте — не статья: подвал (YouTube), капча, баннер (GitHub), плеер
_WORD = re.compile(r"[^\W_]+")


def real_text(text: str) -> bool:
    """Основной текст страницы похож на статью, а не на подвал, капчу или плеер: не меньше PAGE_MIN_WORDS слов.
    Про ту ли это историю, решает не этот счёт: первоисточник — сырьё official/primary самой истории или страница,
    которую нашёл и прочитал репортёр (его цитату код сверяет на странице)."""
    return len(_WORD.findall(text)) >= PAGE_MIN_WORDS


def og_image(html: str | None, base_url: str | None) -> str | None:
    doc = parse_html_text(html) if html else None
    if doc is None:
        return None
    for el in doc.cssselect('meta[property="og:image"], meta[name="og:image"]'):
        if content := (el.get("content") or "").strip():
            url = urljoin(base_url or "", content)
            return url if url.startswith(("http://", "https://")) else None
    return None


def source_image(primary_html: str | None, primary_url: str | None, raw_images: list[tuple[str, str]],
                 site_default: str | None) -> str | None:
    """og:image первоисточника, если это не заглушка сайта; иначе первая картинка сырья official/primary; иначе None.
    raw_images — пары (url, trust). Формат файла проверяется при отправке."""
    og = og_image(primary_html, primary_url)
    if og and og != site_default:
        return og
    return next((url for url, trust in raw_images if trust in FIRST_HAND), None)


async def _download(fetcher: Fetcher, url: str) -> str | None:
    try:
        r = await fetcher.get(url)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
        log.info("первоисточник %s не скачан: %s", url, e)
        return None
    return r.text if r.status == 200 else None


async def _site_image(conn: asyncpg.Connection, fetcher: Fetcher, url: str) -> str | None:
    """og:image главной страницы домена url — один раз на хост, дальше из settings."""
    key = SITE_IMAGE + host_key(url)
    cached = await get_setting(conn, key)
    if cached is not None:
        return cached.get("url")
    parts = urlsplit(url)
    home = f"{parts.scheme}://{parts.netloc}/"
    image = og_image(await _download(fetcher, home), home)
    await set_setting(conn, key, {"url": image})
    return image


async def first_hand_hosts(conn: asyncpg.Connection, slug: str) -> set[str]:
    """Хосты источников official/primary темы."""
    return {host_key(u) for u in await conn.fetchval(
        "SELECT array_agg(src.url) FROM sources src JOIN topics t ON t.id = src.topic_id"
        " WHERE t.slug = $1 AND src.trust = ANY($2::text[])", slug, list(FIRST_HAND)) or []}


async def _unconfirmed(conn: asyncpg.Connection, slug: str, url: str, items: list[dict]) -> str | None:
    """None — ссылка отбора подтверждена кодом: совпадает с адресом сырья official/primary истории или её хост —
    хост любого источника official/primary темы. Иначе — имя источника, из текста которого взята ссылка."""
    canon = canonical_url(url)
    if any(it["url"] and canonical_url(it["url"]) == canon for it in items if it["trust"] in FIRST_HAND):
        return None
    if host_key(url) in await first_hand_hosts(conn, slug):
        return None
    it = next((i for i in items if canon in {canonical_url(x) for x in json.loads(i["links"] or "[]")}),
              items[0] if items else None)
    return it["source"] if it else "нет"


async def _primary(conn: asyncpg.Connection, fetcher: Fetcher, story: asyncpg.Record, items: list[dict],
                   mode: str, slug: str) -> tuple[str, str, str | None, str | None] | None:
    """(ссылка на источник, текст первоисточника, html первоисточника для картинки, имя источника при
    неподтверждённом первоисточнике) или None — нет первоисточника. html — только у страницы, подтверждённой
    кодом как official/primary: картинки чужих пересказов не берём."""
    # page_watch: первоисточник — новое на странице (тексты изменений этой страницы в истории), а не снимок всей
    # страницы: иначе автор пишет о соседних записях.
    watched = [it for it in items if it["kind"] == "page_watch" and it["trust"] in URL_TRUSTS[mode]
               and (it["text"] or "").strip()]
    if watched:
        page = watched[0]["source_url"]
        text = "\n\n".join(it["text"].strip() for it in watched if it["source_url"] == page)
        return page, text[:TEXT_MAX], None, None
    url, unconfirmed = story["primary_url"], None
    if url:   # primary_url отбора — ссылка из текста; первоисточник ли это, решает код
        unconfirmed = await _unconfirmed(conn, slug, url, items)
        first_hand = unconfirmed is None
    else:
        it = next((i for i in items if i["url"] and i["trust"] in URL_TRUSTS[mode]), None)
        if it:
            url, first_hand = it["url"], it["trust"] in FIRST_HAND
    if url:
        html = await _download(fetcher, url)
        if real_text(text := extract_main_text(html or "")):
            return url, text, html if first_hand else None, unconfirmed
    # Страница не скачалась или на ней не статья (подвал, баннер) — текст самой записи из ленты, иначе — official.
    canon = canonical_url(url) if url else None
    same = [i for i in items if canon and i["url"] and canonical_url(i["url"]) == canon
            and i["trust"] in URL_TRUSTS[mode]]
    it = next((i for i in same + [i for i in items if i["trust"] in FALLBACK_TRUSTS[mode]]
               if (i["text"] or "").strip()), None)
    if it is None:
        return None
    return url or it["url"] or it["source_url"], it["text"][:TEXT_MAX], None, unconfirmed


async def first_hand_image(conn: asyncpg.Connection, fetcher: Fetcher, p: Passport, items: list[dict], url: str,
                           html: str | None, unconfirmed: str | None) -> str | None:
    """Картинка источника для истории (годится ли она, решает attach_images: `og_verdict`): только у подтверждённого
    первоисточника и если в order темы есть source. У репозитория GitHub — первая картинка README (интерфейс
    программы), иначе og:image страницы."""
    if not (p.enabled("images") and unconfirmed is None and "source" in p.module("images")["order"]):
        return None
    if readme := await readme_image(fetcher, url):
        return readme
    raw_images = [(u, it["trust"]) for it in items for u in json.loads(it["images"])]
    default = await _site_image(conn, fetcher, url) if og_image(html, url) else None
    return source_image(html, url, raw_images, default)

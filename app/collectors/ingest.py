"""Приём сырья: запись элементов в raw_items и опрос источников, у которых подошёл срок.

Опрос группируется по хосту (`host_key`): внутри группы источники идут по очереди, группы — параллельно, чтобы
пауза или Retry-After одного хоста не держали остальные. Сеть идёт параллельно, а запись в базу — по одной под
замком: у asyncpg-соединения не бывает двух запросов сразу.

«Пустой опрос» (источник молча сломался) — ответ 200 и `found == 0`; 304 не пустой. Пустые
опросы и ошибки подряд считает `fail_count`; на пороге из паспорта темы (`empty_polls_alert`; для пустых опросов
источника `must_not_miss` — `empty_polls_alert_must_not_miss`) уходит алерт; у источника `must_not_miss` он аварийный
(ключ `must_not_miss:…`, app/alerts.py). Пустой опрос сбрасывает ETag и Last-Modified, чтобы следующий опрос не
получил 304 и не обнулил счётчик.
"""
import asyncio
import hashlib
import json
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable

import asyncpg

from app.collectors import COLLECTORS
from app.collectors.base import CollectResult, RawItemIn, source_config
from app.collectors.page_watch import save_snapshot
from app.http import Fetcher, host_key
from app.textutil import canonical_url

log = logging.getLogger(__name__)

KEY_MAX_BYTES = 1000          # длиннее — ключ заменяется на sha256:<hex>

Alert = Callable[[str, str], Awaitable[None]]


@dataclass(frozen=True)
class PollPolicy:
    """Что опросу нужно от паспорта темы."""
    max_age: timedelta                    # старше — status='skipped'
    empty_polls_alert: int
    empty_polls_alert_must_not_miss: int
    accept_language: str = "en"           # язык страниц темы (http.accept_language); источник — свой в config

    @classmethod
    def from_passport(cls, p: Any) -> "PollPolicy":
        return cls(timedelta(hours=p.max_fresh_hours), p.empty_polls_alert, p.empty_polls_alert_must_not_miss,
                   p.accept_language)


def _key(it: RawItemIn) -> str:
    key = it.external_key
    if key and len(key.encode()) <= KEY_MAX_BYTES:
        return key
    basis = key or f"{it.title}\n{it.text}"
    return "sha256:" + hashlib.sha256(basis.encode()).hexdigest()


async def save_items(conn: asyncpg.Connection, source_id: int, items: list[RawItemIn], *, baseline: bool,
                     now: datetime, max_age: timedelta) -> int:
    """Сколько новых записано со статусом `new`. Дубли по (source_id, external_key) пропускаются; первый опрос
    (`baseline`) и элементы старше `max_age` пишутся `skipped`; дата из будущего — `now`."""
    new = 0
    for it in items:
        published = min(it.published_at, now) if it.published_at else None
        old = published is not None and published < now - max_age
        status = "skipped" if baseline or old else "new"
        inserted = await conn.fetchval(
            "INSERT INTO raw_items (source_id, external_key, url, url_canonical, title, text, published_at,"
            " images, links, status) VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9::jsonb, $10)"
            " ON CONFLICT (source_id, external_key) DO NOTHING RETURNING status",
            source_id, _key(it), it.url or None, canonical_url(it.url) if it.url else None, it.title, it.text,
            published, json.dumps(it.images, ensure_ascii=False), json.dumps(it.links, ensure_ascii=False), status)
        new += inserted == "new"
    return new


async def _store(conn, source, result: CollectResult, now: datetime, policy: PollPolicy, empty: bool) -> int:
    """Элементы, снимок page_watch и состояние источника — одной транзакцией."""
    async with conn.transaction():
        items = list(result.items)
        if result.page_text is not None:
            items += await save_snapshot(conn, source, result.page_text, now)
        await save_items(conn, source["id"], items, baseline=source["last_ok_at"] is None, now=now,
                         max_age=policy.max_age)
        if empty:                            # валидаторы сбрасываем: иначе следующий опрос получит 304 и «вылечится»
            return await conn.fetchval(
                "UPDATE sources SET etag = NULL, last_modified = NULL, last_polled_at = $2,"
                " fail_count = fail_count + 1, last_error = $3, updated_at = now() WHERE id = $1 RETURNING fail_count",
                source["id"], now, "пустой опрос: 0 элементов")
        return await conn.fetchval(
            "UPDATE sources SET etag = $2, last_modified = $3, last_polled_at = $4, last_ok_at = $4, fail_count = 0,"
            " last_error = NULL, updated_at = now() WHERE id = $1 RETURNING fail_count",
            source["id"], result.etag, result.last_modified, now)


def with_language(source: Any, language: str) -> dict:
    """Строка источника с языком страниц в config: свой `accept_language` источника, иначе язык темы. Его берут
    сборщик (Accept-Language) и метка снимка page_watch."""
    config = source_config(source)
    return {**dict(source), "config": {**config, "accept_language": config.get("accept_language") or language}}


async def _poll_one(conn, fetcher: Fetcher, source, now: datetime, alert: Alert, policy: PollPolicy,
                    lock: asyncio.Lock, collect_timeout: float) -> None:
    source = with_language(source, policy.accept_language)
    error = None
    result = None
    try:
        async with asyncio.timeout(collect_timeout):
            result = await COLLECTORS[source["kind"]](source, fetcher)
        if result.status not in (200, 304):
            error = f"HTTP {result.status}"
    except TimeoutError:
        log.warning("источник %s: сбор дольше %s с", source["name"], collect_timeout)
        error = f"таймаут сбора: дольше {collect_timeout:g} с"
    except Exception as e:                   # сломанный источник не мешает остальным
        log.warning("источник %s: %r", source["name"], e)
        error = f"{type(e).__name__}: {e}"
    empty = error is None and result.status == 200 and result.found == 0

    async with lock:
        if error is None:
            try:
                fails = await _store(conn, source, result, now, policy, empty)
            except Exception as e:
                log.exception("источник %s: запись не удалась", source["name"])
                error = f"{type(e).__name__}: {e}"
        if error is not None:                # валидаторы не трогаем: иначе следующий опрос получит 304
            try:
                fails = await conn.fetchval(
                    "UPDATE sources SET last_polled_at = $2, fail_count = fail_count + 1, last_error = $3,"
                    " updated_at = now() WHERE id = $1 RETURNING fail_count", source["id"], now, error[:1000])
            except Exception:
                log.exception("источник %s: ошибка опроса не записана", source["name"])
                return
        # Порог must_not_miss — только для пустых опросов; ошибки у всех — по общему порогу.
        limit = (policy.empty_polls_alert_must_not_miss if empty and source["must_not_miss"]
                 else policy.empty_polls_alert)
        if (error is not None or empty) and fails >= limit:
            if empty:
                key, text = "empty", f"Источник «{source['name']}» пуст {fails} опрос(ов) подряд: {source['url']}"
            else:
                key, text = "error", f"Источник «{source['name']}»: ошибка {fails} раз(а) подряд — {error}"
            # Источник «нельзя пропускать» — аварийный алерт (владельцу сразу), остальные — в сводку.
            prefix = "must_not_miss" if source["must_not_miss"] else "source"
            try:
                await alert(f"{prefix}:{source['id']}:{key}", text)
            except Exception:
                log.exception("алерт по источнику %s не отправлен", source["name"])


async def poll_due_sources(conn: asyncpg.Connection, fetcher: Fetcher, now: datetime, alert: Alert,
                           policies: dict[int, PollPolicy], max_wait: float = 15.0,
                           collect_timeout: float = 300.0) -> int:
    """Опрашивает активные источники тем из `policies`, у которых `last_polled_at + poll_minutes <= now`;
    возвращает, сколько опрошено. `alert(key, text)` — в worker это alert_once с привязанными conn, send, ttl.

    Если хост источника занят дольше `max_wait` секунд (пауза, Retry-After), группа хоста прекращается до
    следующего цикла, `last_polled_at` не трогается. Сбор одного источника дольше `collect_timeout` — ошибка."""
    rows = await conn.fetch(
        "SELECT * FROM sources WHERE active AND topic_id = ANY($2::int[]) AND (last_polled_at IS NULL"
        " OR last_polled_at + make_interval(mins => poll_minutes) <= $1) ORDER BY id", now, list(policies))
    groups: dict[str, list] = defaultdict(list)
    for r in rows:
        groups[host_key(r["url"])].append(r)
    lock = asyncio.Lock()
    polled = 0

    async def run(host: str, group: list) -> None:
        nonlocal polled
        for source in group:
            wait = fetcher.ready_in(source["url"])
            if wait > max_wait:
                log.info("хост %s занят ещё %.0f с: %d источник(ов) — в следующий цикл", host, wait,
                         len(group) - group.index(source))
                return
            await _poll_one(conn, fetcher, source, now, alert, policies[source["topic_id"]], lock, collect_timeout)
            polled += 1

    results = await asyncio.gather(*(run(h, g) for h, g in groups.items()), return_exceptions=True)
    for host, res in zip(groups, results):
        if isinstance(res, BaseException):
            log.error("опрос хоста %s упал", host, exc_info=res)
    return polled

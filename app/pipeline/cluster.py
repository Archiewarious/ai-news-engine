"""Склейка сырья `new` в истории темы.

Сырьё присоединяется к истории темы, созданной за `window`, если совпал канонический URL с сырьём истории,
`primary_url` истории есть в ссылках сырья, URL сырья есть в ссылках сырья истории или заголовки похожи
(pg_trgm, оператор `%`, сырьё из разных источников); к истории не в `collected` — только по совпадению
канонического URL. Иначе — новая история `collected`. Сырьё `page_watch` всегда становится своей
историей: у всех изменений одной страницы один URL и похожие заголовки. С `merge=False` (модуль склейки
выключен) каждое сырьё — своя история.
"""
import json
from datetime import datetime, timedelta

import asyncpg

from app.db import transition
from app.textutil import canonical_url

_FIRST_HAND = ("official", "primary")

# К истории, ушедшей дальше `collected` (отбор уже был), — только сырьё с тем же каноническим URL: иначе новое
# событие по ссылке или похожему заголовку пропало бы в уже отобранной истории. Склеенная главредом (`duplicate`) —
# сырьё идёт в основную: там его ищет автор. По заголовку не склеивается
# сырьё одного источника: «Часть 1» и «Часть 2», две модели в одной ленте — разные истории.
_MATCH = """
SELECT coalesce(duplicate_of, id) FROM (
    SELECT s.id, s.title, s.status, s.duplicate_of,
           coalesce(EXISTS (SELECT 1 FROM raw_items r WHERE r.story_id = s.id AND r.url_canonical = $5),
                    false) AS exact,
           coalesce(s.primary_url = ANY($4::text[]) OR EXISTS (
               SELECT 1 FROM raw_items r WHERE r.story_id = s.id
                 AND (r.url_canonical = $5 OR r.links ?| $6::text[])), false) AS by_url
    FROM stories s
    WHERE s.topic_id = $1 AND s.created_at >= $2
) c
WHERE exact OR (c.status = 'collected' AND (by_url OR (c.title % $3 AND NOT EXISTS (
    SELECT 1 FROM raw_items r WHERE r.story_id = c.id AND r.source_id = $7))))
ORDER BY exact DESC, by_url DESC, similarity(c.title, $3) DESC NULLS LAST, id DESC
LIMIT 1
"""


async def cluster_new_items(conn: asyncpg.Connection, topic_id: int, now: datetime, window: timedelta,
                            max_fresh: timedelta, min_similarity: float = 0.6, *, merge: bool = True) -> int:
    """Сколько сырья темы обработано (переведено в `clustered`)."""
    async with conn.transaction():
        # Порог `%` — только на эту транзакцию: соединения из пула общие.
        await conn.execute("SELECT set_config('pg_trgm.similarity_threshold', $1, true)", str(min_similarity))
        items = await conn.fetch(
            "SELECT r.id, r.source_id, r.url, r.url_canonical, r.title, r.links, s.kind, s.trust"
            " FROM raw_items r JOIN sources s ON s.id = r.source_id"
            " WHERE r.status = 'new' AND s.topic_id = $1 ORDER BY r.id", topic_id)
        done = 0
        for it in items:
            url = it["url_canonical"] or None
            title = (it["title"] or "").strip() or None
            story = None
            if merge and it["kind"] != "page_watch":
                links = json.loads(it["links"])
                links = list({*links, *(canonical_url(u) for u in links)})
                own = [u for u in {it["url"], url} if u]
                story = await conn.fetchval(_MATCH, topic_id, now - window, title, links, url, own,
                                            it["source_id"])
            if story is None:
                story = await conn.fetchval(
                    "INSERT INTO stories (topic_id, title, primary_url, fresh_until, created_at, updated_at)"
                    " VALUES ($1, $2, $3, $4, $5, $5) RETURNING id",
                    topic_id, title or it["url"] or "", it["url"] if it["trust"] in _FIRST_HAND else None,
                    now + max_fresh, now)
            done += await transition(conn, "raw_items", it["id"], "new", "clustered", story_id=story)
        return done

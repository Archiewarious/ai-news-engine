"""Фильтр сырья.

`enqueue_selection` ставит задание `select` на каждую историю `collected`, которую фильтр ещё не смотрел
(`on_topic IS NULL`). Фильтр (Haiku, Batch) решает только «по теме или шум»: `apply_select` делает шум `discarded`,
а историю по теме оставляет `collected` с `on_topic = true` (и подсказкой `urgent`) — дальше её сравнивает главред
(`app/pipeline/chief.py`). Оценки нет, судьбу истории она не решает. `_on_error` — история → `failed`, когда
задание ушло в `error` (алерт шлёт очередь заданий). Модель и effort шага — из паспорта (`models`).
"""
import json
import logging
from datetime import datetime, timedelta, timezone

import asyncpg

from app.db import transition
from app.llm.jobs import ACTIVE, HANDLERS, ON_ERROR, enqueue
from app.llm.prompts import select_params
from app.passport import TRUSTS, Passport

log = logging.getLogger(__name__)

KIND = "filter"   # вид задания фильтра; модуль и модель шага в паспорте по-прежнему `select`
DEADLINE = timedelta(minutes=60)     # срок задания фильтра
FILTER_ITEMS_MAX = 3                 # сырья в запросе фильтра: лучшие по доверию

_ITEMS = """
SELECT src.name AS source, src.kind, src.trust, src.entity, r.url, r.title, r.text, r.published_at, r.links
FROM raw_items r JOIN sources src ON src.id = r.source_id
WHERE r.story_id = $1 ORDER BY array_position($2::text[], src.trust), r.id LIMIT $3
"""


async def enqueue_selection(conn: asyncpg.Connection, p: Passport, now: datetime) -> int:
    """Сколько заданий фильтра поставлено: на истории `collected`, которых фильтр ещё не смотрел, без активного
    задания. Всегда Batch; сырьё `fast`/`must_not_miss` — срочное задание (идёт и при исчерпанном бюджете, за
    15 мин до срока — обычным запросом). Модуль select выключен — ничего."""
    if not p.enabled("select"):
        return 0
    stories = await conn.fetch(
        "SELECT s.id, s.title, bool_or(src.fast OR src.must_not_miss) AS urgent"
        " FROM stories s JOIN topics t ON t.id = s.topic_id"
        " JOIN raw_items r ON r.story_id = s.id JOIN sources src ON src.id = r.source_id"
        " WHERE t.slug = $1 AND s.status = 'collected' AND s.on_topic IS NULL AND NOT EXISTS (SELECT 1 FROM llm_jobs j"
        "   WHERE j.story_id = s.id AND j.kind = $2 AND j.status = ANY($3::text[]))"
        " GROUP BY s.id ORDER BY s.id", p.slug, KIND, list(ACTIVE))
    n = 0
    for s in stories:
        items = await _items(conn, s["id"], FILTER_ITEMS_MAX)
        jid = await enqueue(conn, KIND, story_id=s["id"], lang=None,
                            params=select_params(p, dict(s), items, today=now.astimezone(timezone.utc).date()),
                            mode=p.llm_mode(False), deadline_at=now + DEADLINE, urgent=s["urgent"])
        n += jid is not None
    return n


async def _items(conn: asyncpg.Connection, story_id: int, limit: int) -> list[dict]:
    return [{**dict(r), "links": json.loads(r["links"]),
             "published_at": r["published_at"].isoformat() if r["published_at"] else None}
            for r in await conn.fetch(_ITEMS, story_id, list(TRUSTS), limit)]


async def apply_select(conn: asyncpg.Connection, job: asyncpg.Record, out: dict) -> None:
    """Ответ фильтра → шум: `discarded` с причиной; по теме: `on_topic = true` и подсказка `urgent` (история остаётся
    `collected` и ждёт главреда). Ответ не в форме — ValueError (повтор)."""
    s = await conn.fetchrow("SELECT id, status FROM stories WHERE id = $1 FOR UPDATE", job["story_id"])
    if s is None or s["status"] != "collected":   # история уже ушла дальше
        return
    if not isinstance(out.get("on_topic"), bool):
        raise ValueError(f"фильтр: on_topic не true/false: {out.get('on_topic')!r}")
    why = " ".join(str(out.get("why") or "").split())
    if not out["on_topic"]:
        await transition(conn, "stories", s["id"], "collected", "discarded", on_topic=False, reason=f"шум: {why}")
        return
    await conn.execute("UPDATE stories SET on_topic = true, urgent = $2, updated_at = now() WHERE id = $1",
                       s["id"], bool(out.get("urgent")))


async def _on_error(conn: asyncpg.Connection, job: asyncpg.Record, error: str) -> None:
    if job["story_id"] is not None:
        await transition(conn, "stories", job["story_id"], "collected", "failed", reason=f"отбор: {error}")


HANDLERS[KIND] = apply_select
ON_ERROR[KIND] = _on_error

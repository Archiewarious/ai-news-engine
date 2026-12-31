"""Главред.

`enqueue_chief` ставит задание `chief` (Sonnet) по расписанию темы (`modules.chief.times`, UTC, перед слотами
каналов) и вне расписания — когда фильтр пометил возможно срочной историю быстрого источника (`fast`/`must_not_miss`),
которую главред ещё не видел: тогда задание обычным запросом, остальные — Batch. Главред видит всех кандидатов
(`collected`, `on_topic`) за `window_hours`, свои прошлые выборы и то, что уже вышло или в работе у конвейера.

`apply_chief` применяет ответ: склеивает упоминания одного события в одну историю (основная — с лучшим доверием
источника; остальные → `duplicate` с `duplicate_of`, их сырьё переносится в основную), записывает выбор в
`chief_picks` и в лог. Несрочного — не больше ёмкости дня (`edit.capacity`: сколько ещё напишет автор; её главред
видит во входе), остальное остаётся кандидатами. Основная история остаётся `collected`, её заберёт автор (`edit.take_chief_picks`). Срочной выбор остаётся только у
типа поста с `can_be_urgent`.

Кандидат, которого главред не взял, через `window_hours` становится `expired`: он не «застрял», а остался за бортом.
Запуск, чьё задание ушло в `error`, не повторяется (алерт шлёт очередь заданий): кандидаты попадут в следующий.
"""
import json
import logging
from datetime import datetime, time, timedelta, timezone

import asyncpg

from app.db import transition
from app.llm.jobs import ACTIVE, HANDLERS, enqueue
from app.llm.prompts import chief_params
from app.passport import TRUSTS, Passport
from app.pipeline import edit

log = logging.getLogger(__name__)

KIND = "chief"
SLOT_DEADLINE = timedelta(minutes=45)      # Batch-задание запуска по расписанию: дальше — обычным запросом
URGENT_DEADLINE = timedelta(minutes=5)
URGENT_GAP = timedelta(minutes=20)         # внеочередные запуски не чаще
CANDIDATES_MAX = 300                       # кандидатов в запросе: самые новые
ALREADY_HOURS = 168                        # что вышло или в работе: за неделю (короче — в канал идут повторы)
ALREADY_MAX = 100
ALREADY_STATUSES = ("selected", "written", "checked", "approved", "published")
FIRST_HAND = ("official", "primary")
NO_RANK = 99                               # история без сырья: доверие хуже любого

# Когда о записи заговорили. Дата без времени (полночь UTC: так сборщики читают «Oct 28, 2026») — самый поздний момент
# этого дня, но не позже, чем запись нашли мы: иначе свежая запись выглядит опоздавшей на сутки.
SEEN_AT = ("CASE WHEN r.published_at IS NULL THEN r.fetched_at"
           " WHEN (r.published_at AT TIME ZONE 'UTC')::time = '00:00'"
           " THEN least(r.fetched_at, r.published_at + interval '1 day') ELSE r.published_at END")

_URGENT = """
SELECT min(s.id) FROM stories s
WHERE s.topic_id = $1 AND s.status = 'collected' AND s.on_topic AND s.urgent AND s.created_at >= $2
  AND EXISTS (SELECT 1 FROM raw_items r JOIN sources src ON src.id = r.source_id
              WHERE r.story_id = s.id AND (src.fast OR src.must_not_miss))
  AND NOT EXISTS (SELECT 1 FROM chief_runs c WHERE c.topic_id = s.topic_id AND s.id = ANY(c.story_ids))
"""


def last_slot(times: list[str], now: datetime) -> datetime:
    """Последнее время запуска главреда не позже `now`: сегодняшние или вчерашние `times` (UTC, «ЧЧ:ММ»)."""
    now = now.astimezone(timezone.utc)
    slots = [datetime.combine(day, time.fromisoformat(t), tzinfo=timezone.utc)
             for day in (now.date() - timedelta(days=1), now.date()) for t in times]
    return max(s for s in slots if s <= now)


async def _expire(conn: asyncpg.Connection, topic_id: int, before: datetime) -> int:
    """Кандидаты старше окна, которых главред не выбирал, → `expired`."""
    ids = await conn.fetch(
        "SELECT id FROM stories s WHERE topic_id = $1 AND status = 'collected' AND on_topic AND created_at < $2"
        " AND NOT EXISTS (SELECT 1 FROM chief_picks c WHERE c.story_id = s.id)", topic_id, before)
    return sum([await transition(conn, "stories", r["id"], "collected", "expired", reason="главред: не выбрана за сутки")
                for r in ids])


async def _due(conn: asyncpg.Connection, topic_id: int, cfg: dict, now: datetime) -> tuple[str, str] | None:
    """(ключ запуска, `slot`/`urgent`) или None. Расписание: последний слот, которого ещё не было. Внеочередной:
    возможно срочная история быстрого источника, ни в одном запуске не показанная, и запусков давно не было."""
    key = last_slot(cfg["times"], now).strftime("slot:%Y-%m-%dT%H:%MZ")
    if not await conn.fetchval("SELECT EXISTS (SELECT 1 FROM chief_runs WHERE topic_id = $1 AND run_key = $2)",
                               topic_id, key):
        return key, "slot"
    last = await conn.fetchval("SELECT max(created_at) FROM chief_runs WHERE topic_id = $1", topic_id)
    if last is not None and now - last < URGENT_GAP:
        return None
    story = await conn.fetchval(_URGENT, topic_id, now - timedelta(hours=cfg["window_hours"]))
    return (f"urgent:{story}", "urgent") if story else None


async def _candidates(conn: asyncpg.Connection, topic_id: int, since: datetime) -> list[dict]:
    """Кандидаты главреда: id, заголовок, источники [(имя, доверие)] по убыванию доверия, выдержка лучшего сырья."""
    stories = await conn.fetch(
        "SELECT s.id, s.title FROM stories s WHERE s.topic_id = $1 AND s.status = 'collected' AND s.on_topic"
        " AND s.created_at >= $2 AND NOT EXISTS (SELECT 1 FROM chief_picks c WHERE c.story_id = s.id)"
        " ORDER BY s.id DESC LIMIT $3", topic_id, since, CANDIDATES_MAX)
    items: dict[int, list] = {}
    for r in await conn.fetch(
            f"SELECT r.story_id, src.name, src.trust, r.text, {SEEN_AT} AS at"
            " FROM raw_items r JOIN sources src ON src.id = r.source_id"
            " WHERE r.story_id = ANY($1::bigint[]) ORDER BY r.story_id, array_position($2::text[], src.trust), r.id",
            [s["id"] for s in stories], list(TRUSTS)):
        items.setdefault(r["story_id"], []).append(r)
    return [{"id": s["id"], "title": s["title"], "sources": [(i["name"], i["trust"]) for i in items.get(s["id"], [])],
             "excerpt": items[s["id"]][0]["text"] or "" if s["id"] in items else "",
             **_ages(items.get(s["id"], []))}
            for s in sorted(stories, key=lambda s: s["id"])]


def _ages(rows: list) -> dict:
    """Возраст события по сырью: когда впервые заговорили (любой источник) и когда вышел первоисточник."""
    return {"first_seen": min((r["at"] for r in rows), default=None),
            "first_hand": min((r["at"] for r in rows if r["trust"] in FIRST_HAND), default=None)}


async def enqueue_chief(conn: asyncpg.Connection, p: Passport, now: datetime, *, manual: bool = False) -> int:
    """1, если поставлено задание запуска главреда. Модуль chief выключен — ничего. Пока предыдущее задание не
    завершено, нового нет. Запуск по расписанию без кандидатов записывается и задания не ставит. `manual` — запуск
    сейчас по просьбе человека (`python -m app.tools.chief_run`), вне расписания, ключ `manual:<время>`."""
    if not p.enabled(KIND):
        return 0
    cfg = p.module(KIND)
    topic_id = await conn.fetchval("SELECT id FROM topics WHERE slug = $1", p.slug)
    window = timedelta(hours=cfg["window_hours"])
    if n := await _expire(conn, topic_id, now - window):
        log.info("тема %s: кандидатов без выбора главреда за %d ч: %d → expired", p.slug, cfg["window_hours"], n)
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM chief_runs c JOIN llm_jobs j ON j.id = c.job_id"
                           " WHERE c.topic_id = $1 AND j.status = ANY($2::text[]))", topic_id, list(ACTIVE)):
        return 0
    due = (f"manual:{now.astimezone(timezone.utc):%Y-%m-%dT%H:%MZ}", "slot") if manual else await _due(
        conn, topic_id, cfg, now)
    if due is None:
        return 0
    key, trigger = due
    candidates = await _candidates(conn, topic_id, now - window)
    async with conn.transaction():
        run_id = await conn.fetchval(
            "INSERT INTO chief_runs (topic_id, run_key, trigger, story_ids) VALUES ($1, $2, $3, $4)"
            " ON CONFLICT (topic_id, run_key) DO NOTHING RETURNING id",
            topic_id, key, trigger, [c["id"] for c in candidates])
        if run_id is None or not candidates:
            return 0
        # Статус и время у каждой строки: «выбрано, ещё не написано» — не «уже вышло».
        already = [dict(r) for r in await conn.fetch(
            "SELECT coalesce(nullif(btrim(s.why), ''), s.title) AS line, s.status,"
            " CASE WHEN s.status = 'published' THEN coalesce(s.published_at, s.updated_at)"
            "      ELSE coalesce((SELECT max(c.created_at) FROM chief_picks c WHERE c.story_id = s.id), s.created_at)"
            " END AS at FROM stories s WHERE s.topic_id = $1 AND s.status = ANY($2::text[]) AND s.updated_at >= $3"
            " ORDER BY s.updated_at DESC LIMIT $4",
            topic_id, list(ALREADY_STATUSES), now - timedelta(hours=ALREADY_HOURS), ALREADY_MAX)]
        picked = [dict(r) for r in await conn.fetch(
            "SELECT p.why AS title, p.loud, p.created_at AS at FROM chief_picks p JOIN chief_runs c ON c.id = p.run_id"
            " WHERE c.topic_id = $1 AND p.created_at >= $2 ORDER BY p.created_at", topic_id, now - window)]
        room = (await edit.capacity(conn, p.slug, p.module(edit.KIND)["max_written_per_day"], now)
                if p.enabled(edit.KIND) else None)
        urgent = trigger == "urgent"
        jid = await enqueue(conn, KIND, story_id=None, lang=None,
                            params=chief_params(p, candidates, already, picked, now=now, trigger=trigger,
                                                capacity=room),
                            mode=p.llm_mode(urgent), urgent=urgent,
                            deadline_at=now + (URGENT_DEADLINE if urgent else SLOT_DEADLINE))
        await conn.execute("UPDATE chief_runs SET job_id = $2 WHERE id = $1", run_id, jid)
    log.info("тема %s: запуск главреда %s, кандидатов: %d", p.slug, key, len(candidates))
    return 1


async def apply_chief(conn: asyncpg.Connection, job: asyncpg.Record, out: dict) -> None:
    """Ответ главреда → склейка событий и записи в `chief_picks`. Выбор — не больше `max_picks` (по порядку ответа);
    id вне показанных кандидатов и истории не в `collected` пропускаются; одна история — в одном выборе. Тип поста не
    из паспорта — ValueError (повтор)."""
    run = await conn.fetchrow("SELECT * FROM chief_runs WHERE job_id = $1 FOR UPDATE", job["id"])
    if run is None:
        raise ValueError(f"главред: нет запуска для задания {job['id']}")
    topic = await conn.fetchrow("SELECT slug, passport FROM topics WHERE id = $1", run["topic_id"])
    pp = json.loads(topic["passport"])
    max_picks, types = pp["modules"][KIND]["max_picks"], pp["post_types"]
    room = (await edit.capacity(conn, topic["slug"], pp["modules"][edit.KIND]["max_written_per_day"],
                                datetime.now(timezone.utc)) if pp["modules"][edit.KIND]["enabled"] else None)
    shown, used, picks, urgent_taken = set(run["story_ids"]), set(), [], False
    for pick in out.get("picks") or []:
        if pick["post_type"] not in types:
            raise ValueError(f"главред: тип {pick['post_type']!r} нет в паспорте темы")
        if len(picks) >= max_picks:
            log.info("главред, тема %s: выбор сверх %d отброшен: %s", topic["slug"], max_picks, pick["why"])
            continue
        if urgent_taken and pick["urgent"]:   # срочное идёт мимо Batch и лимитов: редкость держит код, не только промпт
            log.info("главред, тема %s: второе срочное в запуске идёт как обычное: %s", topic["slug"], pick["why"])
            pick = {**pick, "urgent": False}
        urgent = bool(pick["urgent"]) and types[pick["post_type"]]["can_be_urgent"]
        counted = room is not None and not urgent
        if counted and room <= 0:   # несрочное сверх ёмкости дня: его кандидаты остаются кандидатами следующих запусков
            log.info("главред, тема %s: выбор сверх ёмкости дня отброшен: %s", topic["slug"], pick["why"])
            continue
        ids = [i for i in dict.fromkeys(pick["ids"]) if i in shown and i not in used]
        used.update(ids)
        pick_id = await _apply_pick(conn, run, ids, pick, types[pick["post_type"]]["can_be_urgent"],
                                    timedelta(hours=pp["modules"][KIND]["window_hours"]))
        if pick_id is not None:
            picks.append(pick_id)
            urgent_taken = urgent_taken or urgent
            if counted:
                room -= 1
    skipped = [{"id": s["id"], "why_not": s["why_not"]} for s in out.get("notable_skipped") or []]
    await conn.execute("UPDATE chief_runs SET skipped = $2::jsonb WHERE id = $1",
                       run["id"], json.dumps(skipped, ensure_ascii=False))
    log.info("главред, тема %s, запуск %s: кандидатов %d, выбрано %d, не взято заметных %d", topic["slug"],
             run["run_key"], len(shown), len(picks), len(skipped))


async def _apply_pick(conn: asyncpg.Connection, run: asyncpg.Record, ids: list[int], pick: dict,
                      can_be_urgent: bool, late_after: timedelta) -> int | None:
    """Один выбор: склейка `ids` в основную историю и запись в `chief_picks`; id записи или None, если брать нечего.
    `late` — событие опоздало: о нём впервые заговорили `late_after` назад или раньше (считает код по сырью)."""
    if not ids:
        return None
    locked = {r["id"]: r["primary_url"] for r in await conn.fetch(
        "SELECT id, primary_url FROM stories WHERE id = ANY($1::bigint[]) AND status = 'collected' FOR UPDATE", ids)}
    ids = [i for i in ids if i in locked]
    if not ids:
        return None
    trust = {r["story_id"]: r for r in await conn.fetch(
        "SELECT r.story_id, min(array_position($2::text[], src.trust)) AS rank, bool_or(src.trust = ANY($3::text[])) AS fh"
        " FROM raw_items r JOIN sources src ON src.id = r.source_id WHERE r.story_id = ANY($1::bigint[])"
        " GROUP BY r.story_id", ids, list(TRUSTS), list(FIRST_HAND))}
    rank = {i: trust[i]["rank"] if i in trust else NO_RANK for i in ids}
    main = min(ids, key=lambda i: (rank[i], i))
    others = sorted((i for i in ids if i != main), key=lambda i: (rank[i], i))
    if others:
        await conn.execute("UPDATE raw_items SET story_id = $1, updated_at = now() WHERE story_id = ANY($2::bigint[])",
                           main, others)
        for other in others:
            await transition(conn, "stories", other, "collected", "duplicate", duplicate_of=main,
                             reason=f"главред: то же событие, что история {main}")
    primary = locked[main] or next((locked[i] for i in others if locked[i]), None)
    urgent = bool(pick["urgent"]) and can_be_urgent
    why = " ".join(str(pick["why"]).split())
    await conn.execute("UPDATE stories SET urgent = $2, primary_url = $3, why = $4, updated_at = now() WHERE id = $1",
                       main, urgent, primary, why)   # why — «Почему интересно» в карточке владельцу, от главреда
    ages = await conn.fetchrow(
        f"SELECT count(*) AS n, min({SEEN_AT}) AS seen,"
        f" min({SEEN_AT}) FILTER (WHERE src.trust = ANY($2::text[])) AS hand"
        " FROM raw_items r JOIN sources src ON src.id = r.source_id WHERE r.story_id = $1", main, list(FIRST_HAND))
    n_items = ages["n"]
    late = ages["seen"] is not None and datetime.now(timezone.utc) - ages["seen"] >= late_after
    first_hand = any(trust[i]["fh"] for i in ids if i in trust)
    research = " ".join(str(pick.get("research") or "").split())   # вопрос читателя для репортёра; пусто — не нужен
    log.info("главред: история %s (склеено историй %d, источников %d, первоисточник %s): %s, %s%s%s — %s%s", main,
             len(ids), n_items, "есть" if first_hand else "нужен: " + (pick["primary_needed"] or "не назван"),
             pick["post_type"], "громко" if pick["loud"] else "тихо", ", срочное" if urgent else "",
             ", опоздало" if late else "", why, f"; вопрос репортёру: {research}" if research else "")
    return await conn.fetchval(
        "INSERT INTO chief_picks (run_id, story_id, merged_ids, sources, post_type, loud, urgent, first_hand, why,"
        " primary_needed, angle, late, first_seen_at, first_hand_at, research)"
        " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15) RETURNING id",
        run["id"], main, others, n_items, pick["post_type"], bool(pick["loud"]), urgent, first_hand, why,
        " ".join(str(pick["primary_needed"]).split()), " ".join(str(pick.get("angle") or "").split()), late,
        ages["seen"], ages["hand"], research)


HANDLERS[KIND] = apply_chief

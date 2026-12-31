"""Ёмкость дня на теме demo с modules.edit, report и chief, лимит автора — 3 истории в сутки.

Случай, из которого вырос лимит: главред выбрал 15 историй, автор написал три; в `selected` — 16, у 519, 538 и 582
свежесть прошла;
репортёр собрал досье семи историям, ни одна не написана; лимит съели срочная 700 и задержанная 581; главред
отклонял свежее как «уже вышедшее», хотя то лежало в очереди."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from app.passport import load_passport, sync_passport
from app.pipeline import edit
from app.pipeline.chief import apply_chief, enqueue_chief
from tests.db.test_primary import PAGE, FakeFetcher
from tests.db.test_edit import URL, jobs, st, story
from tests.demo_topic import DEFAULTS, DEMO_YAML, write_topic

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def p(tmp_path):
    p = load_passport(write_topic(tmp_path, DEMO_YAML.replace(
        "modules:\n", "modules:\n  edit: {enabled: true, max_written_per_day: 3}\n  report: {enabled: true}\n"
                      "  chief: {enabled: true}\n", 1)), DEFAULTS)
    edit.PASSPORTS[p.slug] = p
    return p


async def picked(conn, p, title, *, at=NOW - timedelta(hours=1), fresh=timedelta(hours=24), question="",
                 urgent=False, score=10) -> int:
    """История `selected` по выбору главреда в `at`, свежая до at + fresh; question — вопрос репортёру."""
    sid = await story(conn, p, title=title, urgent=urgent, score=score)
    tid = await conn.fetchval("select topic_id from stories where id = $1", sid)
    run = await conn.fetchval("insert into chief_runs (topic_id, run_key, trigger) values ($1, $2, 'slot')"
                              " returning id", tid, f"slot:{sid}")
    await conn.execute("insert into chief_picks (run_id, story_id, sources, post_type, loud, urgent, first_hand, why,"
                       " created_at) values ($1, $2, 1, 'recipe', true, $3, true, $4, $5)", run, sid, urgent, title, at)
    await conn.execute("update stories set fresh_until = $2, dossier = $3::jsonb where id = $1", sid, at + fresh,
                       json.dumps({"question": question}, ensure_ascii=False) if question else None)
    return sid


async def edit_job(conn, sid, at, status="done") -> None:
    await conn.execute("insert into llm_jobs (kind, story_id, model, mode, status, deadline_at, created_at)"
                       " values ('edit', $1, 'claude-opus-5-5', 'batch', $2, $3, $3)", sid, status, at)


async def test_stale_selected_expire_before_author_and_reporter(conn, p):
    """519, 538, 582: выбраны давно, свежесть прошла — `expired`, без репортёра и без места в лимите."""
    stale = [await picked(conn, p, f"Старое {n}", at=NOW - timedelta(hours=40), question="Сколько стоит?")
             for n in (519, 538, 582)]
    fresh = await picked(conn, p, "Свежее 768")
    assert await edit.enqueue_edits(conn, p, FakeFetcher({URL: PAGE}), NOW) == 1
    for sid in stale:
        s = await st(conn, sid)
        assert s["status"] == "expired" and "свежесть прошла" in s["reason"]
        assert await jobs(conn, sid, "report") == [] and await jobs(conn, sid, "edit") == []
    assert len(await jobs(conn, fresh, "edit")) == 1


async def test_reporter_only_within_capacity_new_picks_first(conn, p):
    """Шесть выбранных с вопросом репортёру, ёмкость 3: репортёр — только трём, новым выборам первыми."""
    sids = [await picked(conn, p, f"Выбор {i}", at=NOW - timedelta(hours=6 - i), question=f"Вопрос {i}?")
            for i in range(6)]
    assert await edit.enqueue_edits(conn, p, FakeFetcher({URL: PAGE}), NOW) == 0     # ждут досье
    with_reporter = [sid for sid in sids if await jobs(conn, sid, "report")]
    assert with_reporter == sids[3:]                                                  # новые выборы первыми
    assert await edit.enqueue_edits(conn, p, FakeFetcher({URL: PAGE}), NOW) == 0
    assert sum([len(await jobs(conn, sid, "report")) for sid in sids]) == 3          # место держат, пока работают


async def test_urgent_and_old_revisions_do_not_eat_capacity(conn, p):
    """Срочная 700 и правка истории прошлого дня лимит не тратят; начатая сегодня несрочная — тратит."""
    urgent = await picked(conn, p, "Срочное 700", urgent=True)
    await edit_job(conn, urgent, NOW - timedelta(hours=11))
    yesterday = await picked(conn, p, "Вчерашнее 496", at=NOW - timedelta(hours=20))
    await edit_job(conn, yesterday, NOW - timedelta(hours=14))
    await edit_job(conn, yesterday, NOW - timedelta(hours=2))                         # правка владельца сегодня
    today = await picked(conn, p, "Сегодняшнее 692")
    await edit_job(conn, today, NOW - timedelta(hours=10))
    await conn.execute("update stories set status = 'written', fact_card = '{}' where id = any($1::bigint[])",
                       [urgent, yesterday, today])
    assert await edit.written_today(conn, "demo", NOW) == 1
    queue = [await picked(conn, p, f"В очереди {i}") for i in range(3)]
    assert await edit.capacity(conn, "demo", 3, NOW) == 0                              # 1 начата + 3 ждут ≥ 3
    assert await edit.enqueue_edits(conn, p, FakeFetcher({URL: PAGE}), NOW) == 2
    assert [bool(await jobs(conn, sid, "edit")) for sid in queue] == [True, True, False]
    late = await picked(conn, p, "Срочное 843", urgent=True)
    assert await edit.enqueue_edits(conn, p, FakeFetcher({URL: PAGE}), NOW) == 1      # срочное — сверх лимита
    assert await jobs(conn, late, "edit")


async def test_chief_picks_not_more_than_capacity(conn, p):
    """Ёмкость 1: второй несрочный выбор отброшен (кандидаты остаются кандидатами), срочный — сверх."""
    await sync_passport(conn, p)
    for i in range(2):   # apply_chief считает ёмкость по часам: свежесть очереди — с запасом
        await picked(conn, p, f"В очереди {i}", fresh=timedelta(days=3650))
    tid = await conn.fetchval("select id from topics where slug = 'demo'")
    cands = []
    for title in ("Gemini 4 Carbon", "Расход токенов", "Срочная модель"):
        cands.append(await conn.fetchval(
            "insert into stories (topic_id, status, title, on_topic, created_at) values ($1, 'collected', $2, true, $3)"
            " returning id", tid, title, NOW - timedelta(hours=1)))
    run = await conn.fetchval("insert into chief_runs (topic_id, run_key, trigger, story_ids) values ($1, 'slot:t',"
                              " 'slot', $2) returning id", tid, cands)
    jid = await conn.fetchval("insert into llm_jobs (kind, model, mode, deadline_at) values ('chief',"
                              " 'claude-sonnet-5-5', 'batch', $1) returning id", NOW)
    await conn.execute("update chief_runs set job_id = $2 where id = $1", run, jid)
    pick = {"post_type": "recipe", "loud": True, "urgent": False, "why": "w", "angle": "a", "primary_needed": ""}
    await apply_chief(conn, {"id": jid}, {"picks": [{**pick, "ids": [cands[0]], "why": "Gemini"},
                                                    {**pick, "ids": [cands[1]], "why": "токены"},
                                                    {**pick, "ids": [cands[2]], "why": "срочно", "urgent": True}],
                                          "notable_skipped": []})
    chosen = {r["story_id"] for r in await conn.fetch("select story_id from chief_picks where run_id = $1", run)}
    assert chosen == {cands[0], cands[2]}
    assert (await st(conn, cands[1]))["status"] == "collected"


async def test_chief_request_shows_capacity_and_queue_status(conn, p):
    """Главред видит ёмкость и что выбранное ещё не вышло (519 «S-1 уже разобран» лежал в `selected`)."""
    await sync_passport(conn, p)
    queued = await picked(conn, p, "Разбор S-1 (519)", at=NOW - timedelta(hours=20))
    await conn.execute("update stories set why = 'Разбор S-1' where id = $1", queued)
    out = await picked(conn, p, "Вышло 692")
    await conn.execute("update stories set status = 'published', published_at = $2 where id = $1", out,
                       NOW - timedelta(hours=3))
    tid = await conn.fetchval("select id from topics where slug = 'demo'")
    await conn.execute("insert into stories (topic_id, status, title, on_topic, created_at) values"
                       " ($1, 'collected', 'Кандидат', true, $2)", tid, NOW - timedelta(hours=1))
    assert await enqueue_chief(conn, p, NOW, manual=True) == 1
    req = await conn.fetchval("select request from llm_jobs where kind = 'chief' order by id desc limit 1")
    msg = json.loads(req)["messages"][0]["content"]
    assert "сегодня напишет ещё 2" in msg                                             # 3 − одна в очереди
    assert "- выбрано, ещё не написано 29.10 16:00 UTC: Разбор S-1" in msg
    assert "- вышло 30.10 09:00 UTC: Вышло 692" in msg

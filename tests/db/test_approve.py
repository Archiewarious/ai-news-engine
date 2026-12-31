"""Одобрение и отказ истории на тестовой теме demo с четырьмя языками и Threads."""
import asyncio
from datetime import UTC, datetime, timedelta

import asyncpg

from app.passport import load_passport, sync_passport
from app.pipeline.story import approve_story, reject_story
from tests.db.conftest import DSN
from tests.db.test_schedule_story import LANGS, topic, topic_yaml
from tests.demo_topic import DEFAULTS, write_topic

NOW = datetime(2026, 11, 2, 5, 0, tzinfo=UTC)


async def checked(conn, tid: int, *, fresh_until=NOW + timedelta(days=3), dropped: tuple = ()) -> int:
    sid = await conn.fetchval(
        "insert into stories (topic_id, status, title, post_type, score, fresh_until)"
        " values ($1, 'checked', 'Борщ', 'recipe', 8, $2) returning id", tid, fresh_until)
    await conn.executemany("insert into drafts (story_id, lang, status, telegram_html)"
                           " values ($1, $2, $3, 'текст')",
                           [(sid, lang, "dropped" if lang in dropped else "passed") for lang in LANGS])
    return sid


async def count_publications(conn, sid: int) -> int:
    return await conn.fetchval("select count(*) from publications p join drafts d on d.id = p.draft_id"
                               " where d.story_id = $1", sid)


async def test_approve_schedules(conn, tmp_path):
    sid = await checked(conn, await topic(conn, tmp_path), dropped=("es",))
    assert await approve_story(conn, sid, "1", NOW)
    s = await conn.fetchrow("select status, approved_by from stories where id = $1", sid)
    assert (s["status"], s["approved_by"]) == ("approved", "1")
    st = dict(await conn.fetch("select lang, status from drafts where story_id = $1", sid))
    assert st == {"uk": "approved", "ru": "approved", "es": "dropped", "en": "approved"}
    assert await count_publications(conn, sid) == 6


async def test_double_approve_is_noop(conn, tmp_path):            # 
    sid = await checked(conn, await topic(conn, tmp_path))
    assert await approve_story(conn, sid, "1", NOW)
    n = await count_publications(conn, sid)
    assert not await approve_story(conn, sid, "1", NOW)
    assert await count_publications(conn, sid) == n


async def test_approve_after_expiry_is_noop(conn, tmp_path):
    sid = await checked(conn, await topic(conn, tmp_path), fresh_until=NOW - timedelta(minutes=1))
    assert not await approve_story(conn, sid, "1", NOW)
    assert await count_publications(conn, sid) == 0
    assert await conn.fetchval("select status from stories where id = $1", sid) == "expired"


async def test_approve_sends_alerts_after_commit(conn, tmp_path):
    """Срочное сверх дневного лимита — алерт из Scheduled.alerts уходит через alert_once."""
    tid = await topic(conn, tmp_path, frequency="{max_per_day: 1, max_loud_per_day: 1}")
    sent = []

    async def send(text):
        sent.append(text)
    for _ in range(2):
        sid = await checked(conn, tid)
        await conn.execute("update stories set urgent = true where id = $1", sid)
        assert await approve_story(conn, sid, "1", NOW, send=send)
    assert len(sent) == 1 and "сверх лимита" in sent[0]


async def test_reject_saves_feedback(conn, tmp_path):
    sid = await checked(conn, await topic(conn, tmp_path))
    assert await reject_story(conn, sid, "1", "boring", None)
    assert await conn.fetchval("select status from stories where id = $1", sid) == "rejected"
    assert set(await conn.fetchval("select array_agg(distinct status) from drafts where story_id = $1", sid)) \
        == {"rejected"}
    fb = await conn.fetchrow("select reason_code, text from feedback where story_id = $1", sid)
    assert (fb["reason_code"], fb["text"]) == ("boring", None)
    assert not await reject_story(conn, sid, "1", "custom", "второй раз")
    assert await conn.fetchval("select count(*) from feedback where story_id = $1", sid) == 1
    assert not await approve_story(conn, sid, "1", NOW)


async def test_parallel_approvals_get_different_times(tmp_path):
    """Два соединения одновременно одобряют две истории одной темы: замок каналов в schedule_story выстраивает их
    в очередь, и у второй в каждом канале своё planned_at. Данные закоммичены — в конце удаляются."""
    if not DSN:
        import pytest
        pytest.skip("TEST_DATABASE_URL не задан")
    setup = await asyncpg.connect(DSN)
    a, b = await asyncpg.connect(DSN), await asyncpg.connect(DSN)
    tid = None
    try:
        tid = await sync_passport(setup, load_passport(write_topic(tmp_path, topic_yaml()), DEFAULTS))
        s1, s2 = await checked(setup, tid), await checked(setup, tid)
        assert await asyncio.gather(approve_story(a, s1, "1", NOW), approve_story(b, s2, "2", NOW)) == [True, True]
        rows = await setup.fetch(
            "select p.channel_id, array_agg(p.planned_at) as at from publications p join drafts d on d.id = p.draft_id"
            " where d.story_id = any($1::bigint[]) group by p.channel_id", [s1, s2])
        assert len(rows) == 8
        for r in rows:
            assert len(r["at"]) == 2 and None not in r["at"] and r["at"][0] != r["at"][1]
    finally:
        await a.close()
        await b.close()
        if tid is not None:
            for q in ("delete from publications where channel_id in (select id from channels where topic_id = $1)","delete from drafts where story_id in (select id from stories where topic_id = $1)",
                      "delete from stories where topic_id = $1", "delete from sources where topic_id = $1",
                      "delete from channels where topic_id = $1", "delete from topics where id = $1"):
                await setup.execute(q, tid)
        await setup.close()

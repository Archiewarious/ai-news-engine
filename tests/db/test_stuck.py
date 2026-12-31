"""Алерт «Застряло»: ожидание решения владельца — не поломка, и напоминаний о нём нет."""
from datetime import UTC, datetime, timedelta

from app import worker
from app.http import Fetcher
from tests.db.test_schedule_story import topic

NOW = datetime(2026, 11, 2, 20, 0, tzinfo=UTC)
OLD = NOW - timedelta(hours=7)


class Pool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        conn = self.conn

        class Ctx:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *exc):
                return False
        return Ctx()


async def story(conn, tid, status, card_sent_at=None) -> int:
    sid = await conn.fetchval("insert into stories (topic_id, status, title, post_type, fresh_until, card_sent_at)"
                              " values ($1, $2, 'T', 'recipe', $3, $4) returning id",
                              tid, status, NOW + timedelta(days=3), card_sent_at)
    await conn.execute("insert into drafts (story_id, lang, status, telegram_html) values ($1, 'uk', 'passed', 'x')", sid)
    await conn.execute("update stories set updated_at = $2 where id = $1", sid, OLD)
    await conn.execute("update drafts set updated_at = $2 where story_id = $1", sid, OLD)
    return sid


async def run(conn) -> list[str]:
    out = []

    async def send(text):
        out.append(text)

    w = worker.Worker(Pool(conn), Fetcher(None, {}), None, send=send)
    await w.stuck(NOW)
    return out


async def test_waiting_for_owner_is_not_stuck(conn, tmp_path):
    tid = await topic(conn, tmp_path)
    await story(conn, tid, "checked", card_sent_at=OLD)
    await story(conn, tid, "checked", card_sent_at=OLD)
    alerts = await run(conn)
    assert alerts == []                                   # ни «застряло», ни «ждут решения»


async def test_checked_without_card_is_stuck(conn, tmp_path):
    tid = await topic(conn, tmp_path)
    await story(conn, tid, "checked")
    alerts = await run(conn)
    assert any("Застряло: stories в статусе checked" in a for a in alerts)


async def test_drafts_of_closed_stories_are_not_stuck(conn, tmp_path):
    """Черновики `passed` историй, которые устарели или отклонены, давали «Застряло: drafts passed — 76» каждые 6
    часов. Черновики в «застряло» не смотрим: их состояние — состояние истории."""
    tid = await topic(conn, tmp_path)
    for status in ("expired", "discarded", "rejected"):
        await story(conn, tid, status)
    assert await run(conn) == []


async def test_ai_pause_silences_stories(conn, tmp_path, monkeypatch):
    """Пауза ИИ: истории и черновики стоят из-за неё — ни «застряло»."""
    tid = await topic(conn, tmp_path)
    await story(conn, tid, "checked")
    await story(conn, tid, "checked", card_sent_at=OLD)
    out = []

    async def send(text):
        out.append(text)

    monkeypatch.setenv("AI_PAUSED", "1")
    w = worker.Worker(Pool(conn), Fetcher(None, {}), None, send=send)
    await w.stuck(NOW)
    assert out == []


async def test_candidate_waiting_for_chief_is_not_stuck(conn, tmp_path):
    """Кандидат главреда (`collected` + `on_topic`) ждёт запуска главреда, а через сутки станет `expired`."""
    tid = await topic(conn, tmp_path)
    waiting = await story(conn, tid, "collected")
    await conn.execute("delete from drafts where story_id = $1", waiting)     # у кандидата черновиков нет
    await conn.execute("update stories set on_topic = true where id = $1", waiting)
    assert await run(conn) == []
    await conn.execute("update stories set on_topic = null, updated_at = $2 where id = $1", waiting, OLD)   # фильтр молчит
    got = await run(conn)
    assert any("stories" in t and "collected" in t for t in got), got

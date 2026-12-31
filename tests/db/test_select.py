"""Фильтр сырья и перепроверка старой схемы на тестовой теме demo: типы recipe/howto,
веса {chef: 1.5, other: 0.8}."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from app.llm.jobs import ON_ERROR, apply_result
from app.passport import load_passport, sync_passport
from app.pipeline.select import apply_select, enqueue_selection
from tests.db.test_jobs import REFUSAL, ok_message
from tests.demo_topic import DEFAULTS, DEMO_DIR, DEMO_YAML, write_topic

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=timezone.utc)
P = load_passport(DEMO_DIR, DEFAULTS)
CHEF = "https://chef.example.com/feed.xml"           # official, chef, fast, must_not_miss
FORUM = "https://forum.example.org/recipes"          # idea, other


def out(**kw) -> dict:
    return {"on_topic": True, "urgent": False, "why": "про борщ", **kw}


@pytest.fixture
async def tid(conn):
    return await sync_passport(conn, P)


async def story(conn, tid, source_url, title="Борщ", status="collected", url="https://x.example/1") -> int:
    sid = await conn.fetchval(
        "insert into stories (topic_id, status, title, created_at) values ($1, $2, $3, $4) returning id",
        tid, status, title, NOW)
    src = await conn.fetchval("select id from sources where topic_id = $1 and url = $2", tid, source_url)
    await conn.execute(
        "insert into raw_items (source_id, external_key, url, url_canonical, title, text, links, status, story_id)"
        " values ($1, $2, $3, $3, $4, 'текст', '[\"https://chef.example.com/orig\"]', 'clustered', $5)",
        src, f"k{sid}", url, title, sid)
    return sid


async def job_for(conn, sid, kind="filter"):
    return await conn.fetchrow("select * from llm_jobs where story_id = $1 and kind = $2", sid, kind)


async def st(conn, sid):
    return await conn.fetchrow("select * from stories where id = $1", sid)


# --- фильтр: по теме или шум ---

async def test_enqueue_modes_and_urgent(conn, tid):
    plain = await story(conn, tid, FORUM)
    fast = await story(conn, tid, CHEF, title="Суп")
    assert await enqueue_selection(conn, P, NOW) == 2
    a, b = await job_for(conn, plain), await job_for(conn, fast)
    assert (a["mode"], a["urgent"], a["deadline_at"]) == ("batch", False, NOW + timedelta(minutes=60))
    assert (b["mode"], b["urgent"]) == ("batch", True)
    assert json.loads(a["request"])["model"] == "claude-haiku-5-5"
    assert await enqueue_selection(conn, P, NOW) == 0                   # активное задание уже есть


async def test_enqueue_only_unfiltered_collected(conn, tid):
    seen = await story(conn, tid, FORUM, title="Уже смотрели")
    await conn.execute("update stories set on_topic = true where id = $1", seen)
    gone = await story(conn, tid, FORUM, title="Ушла дальше", status="selected")
    old = await story(conn, tid, FORUM, title="Кандидат старой схемы")
    await conn.execute("update stories set post_type = 'recipe', score = 9 where id = $1", old)
    assert await enqueue_selection(conn, P, NOW) == 1                   # фильтр смотрит и записи старой схемы
    assert await job_for(conn, old) and not await job_for(conn, seen) and not await job_for(conn, gone)


async def test_enqueue_skips_disabled_module(conn, tmp_path):
    p = load_passport(write_topic(tmp_path, DEMO_YAML.replace("modules:\n", "modules:\n  select: {enabled: false}\n", 1)),
                      DEFAULTS)
    tid = await sync_passport(conn, p)
    await story(conn, tid, FORUM)
    assert await enqueue_selection(conn, p, NOW) == 0


async def test_request_has_no_recent_list_and_no_scale(conn, tid):
    await story(conn, tid, FORUM, title="Взятый ранее", status="selected")
    sid = await story(conn, tid, CHEF, title="Борщ")
    await enqueue_selection(conn, P, NOW)
    req = json.loads((await job_for(conn, sid))["request"])
    assert "Взятый ранее" not in req["messages"][0]["content"] and "Уже взятые" not in req["messages"][0]["content"]
    assert set(req["output_config"]["format"]["schema"]["properties"]) == {"on_topic", "urgent", "why"}


async def test_noise_is_discarded(conn, tid):
    sid = await story(conn, tid, FORUM)
    await enqueue_selection(conn, P, NOW)
    await apply_result(conn, await job_for(conn, sid), ok_message(json.dumps(out(on_topic=False, why="реклама\nкурса"))))
    s = await st(conn, sid)
    assert (s["status"], s["on_topic"], s["reason"]) == ("discarded", False, "шум: реклама курса")
    assert s["score"] is None and s["post_type"] is None
    assert (await job_for(conn, sid))["status"] == "done" and await enqueue_selection(conn, P, NOW) == 0


async def test_on_topic_stays_collected_for_chief(conn, tid):
    sid = await story(conn, tid, CHEF)
    other = await story(conn, tid, FORUM, title="Суп")
    await enqueue_selection(conn, P, NOW)
    await apply_select(conn, await job_for(conn, sid), out(urgent=True))
    await apply_select(conn, await job_for(conn, other), out())
    s = await st(conn, sid)
    assert (s["status"], s["on_topic"], s["urgent"]) == ("collected", True, True)   # urgent — подсказка главреду
    assert (s["score"], s["post_type"], s["why"]) == (None, None, None)              # оценки и типа у фильтра нет
    assert (await st(conn, other))["urgent"] is False
    assert await enqueue_selection(conn, P, NOW) == 0                    # дважды не фильтруем


async def test_story_moved_on_is_not_touched(conn, tid):
    sid = await story(conn, tid, FORUM)
    await enqueue_selection(conn, P, NOW)
    await conn.execute("update stories set status = 'selected' where id = $1", sid)
    await apply_select(conn, await job_for(conn, sid), out(on_topic=False))
    assert (await st(conn, sid))["status"] == "selected"


@pytest.mark.parametrize("bad", [{"on_topic": "yes"}, {"on_topic": None}])
async def test_malformed_answer_retried(conn, tid, bad):
    sid = await story(conn, tid, FORUM)
    await enqueue_selection(conn, P, NOW)
    await apply_result(conn, await job_for(conn, sid), ok_message(json.dumps(out(**bad))))
    job = await job_for(conn, sid)
    assert (job["status"], job["attempts"]) == ("queued", 1)
    assert (await st(conn, sid))["on_topic"] is None


async def test_error_fails_story(conn, tid):
    assert "filter" in ON_ERROR
    sid = await story(conn, tid, FORUM)
    await enqueue_selection(conn, P, NOW)
    await apply_result(conn, await job_for(conn, sid), ok_message("", stop_reason="refusal", stop_details=REFUSAL))
    s = await st(conn, sid)
    assert s["status"] == "failed" and "refusal" in s["reason"]
    assert await enqueue_selection(conn, P, NOW) == 0                   # задание в error — не ставится снова

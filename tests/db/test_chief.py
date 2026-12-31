"""Главред на тестовой теме demo: типы recipe (can_be_urgent) и howto, источники chef (official,
fast) и forum (idea)."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from app.llm.jobs import apply_result
from app.passport import load_passport, sync_passport
from app.pipeline.chief import apply_chief, enqueue_chief
from tests.db.test_jobs import ok_message
from tests.demo_topic import DEFAULTS, DEMO_YAML, write_topic

NOW = datetime(2026, 10, 27, 6, 0, tzinfo=timezone.utc)        # последний слот главреда — 03:00 UTC
CHEF = "https://chef.example.com/feed.xml"                      # official, fast, must_not_miss
FORUM = "https://forum.example.org/recipes"                     # idea


def yaml(extra: str = "") -> str:
    return DEMO_YAML.replace("modules:\n", "modules:\n  chief: {enabled: true%s}\n" % extra, 1)


@pytest.fixture
async def p(conn, tmp_path):
    p = load_passport(write_topic(tmp_path, yaml()), DEFAULTS)
    await sync_passport(conn, p)
    return p


async def tid_of(conn) -> int:
    return await conn.fetchval("select id from topics where slug = 'demo'")


async def story(conn, source_url, title="Борщ", *, on_topic=True, urgent=False, age_h=2, status="collected",
                url=None) -> int:
    tid = await tid_of(conn)
    sid = await conn.fetchval(
        "insert into stories (topic_id, status, title, on_topic, urgent, created_at)"
        " values ($1, $2, $3, $4, $5, $6) returning id", tid, status, title, on_topic, urgent,
        NOW - timedelta(hours=age_h))
    await add_item(conn, sid, source_url, title, url)
    return sid


async def add_item(conn, sid, source_url, title, url=None) -> None:
    src = await conn.fetchval("select id from sources where url = $1", source_url)
    n = await conn.fetchval("select count(*) from raw_items")
    await conn.execute(
        "insert into raw_items (source_id, external_key, url, url_canonical, title, text, status, story_id)"
        " values ($1, $2, $3, $3, $4, $5, 'clustered', $6)", src, f"k{n}", url or f"https://x.example/{n}", title,
        f"Текст: {title}", sid)


async def job(conn):
    return await conn.fetchrow("select * from llm_jobs where kind = 'chief' order by id desc limit 1")


def pick(ids, **kw) -> dict:
    return {"ids": ids, "post_type": "recipe", "loud": True, "urgent": False, "why": "главное блюдо дня",
            "angle": "чем интересно", "primary_needed": "", **kw}


async def answer(conn, p, picks, skipped=()):
    """Ставит запуск (если ещё не стоит) и применяет ответ главреда."""
    await enqueue_chief(conn, p, NOW)
    j = await job(conn)
    await apply_chief(conn, j, {"picks": picks, "notable_skipped": list(skipped)})
    return j


async def st(conn, sid):
    return await conn.fetchrow("select * from stories where id = $1", sid)


# --- постановка запуска ---

async def test_slot_run_enqueued_once(conn, p):
    a = await story(conn, FORUM, "Борщ")
    b = await story(conn, CHEF, "Суп")
    await story(conn, FORUM, "Шум", on_topic=False, status="discarded")        # не по теме
    await story(conn, FORUM, "Не смотрели", on_topic=None)                     # фильтр ещё не смотрел
    assert await enqueue_chief(conn, p, NOW) == 1
    j = await job(conn)
    assert (j["mode"], j["urgent"], j["story_id"], j["deadline_at"]) == ("batch", False, None, NOW + timedelta(minutes=45))
    req = json.loads(j["request"])
    assert req["model"] == "claude-sonnet-5-5"
    user = req["messages"][0]["content"]
    assert f"{a} | Cooking forum (idea) | Борщ" in user and f"{b} | Chef blog (official) | Суп" in user
    assert "Шум" not in user and "Не смотрели" not in user and "историй: 2" in user
    run = await conn.fetchrow("select * from chief_runs")
    assert (run["run_key"], run["trigger"], run["job_id"]) == ("slot:2026-10-27T03:00Z", "slot", j["id"])
    assert sorted(run["story_ids"]) == [a, b]
    assert await enqueue_chief(conn, p, NOW) == 0                              # задание активно
    await conn.execute("update llm_jobs set status = 'done'")
    assert await enqueue_chief(conn, p, NOW) == 0                              # слот уже был
    assert await enqueue_chief(conn, p, NOW + timedelta(hours=3, minutes=30)) == 1   # следующий слот — 09:00


async def test_slot_without_candidates_is_recorded_without_job(conn, p):
    assert await enqueue_chief(conn, p, NOW) == 0
    assert await job(conn) is None and await conn.fetchval("select count(*) from chief_runs") == 1


async def test_disabled_module_does_nothing(conn, tmp_path):
    off = load_passport(write_topic(tmp_path, DEMO_YAML), DEFAULTS)
    await sync_passport(conn, off)
    await story(conn, FORUM)
    assert await enqueue_chief(conn, off, NOW) == 0 and await conn.fetchval("select count(*) from chief_runs") == 0


async def test_old_candidates_expire_and_picked_do_not(conn, p):
    fresh = await story(conn, FORUM, "Свежее")
    old = await story(conn, FORUM, "Старое", age_h=30)
    chosen = await story(conn, CHEF, "Выбранное когда-то", age_h=30)
    run = await conn.fetchval("insert into chief_runs (topic_id, run_key, trigger) values ($1, 'k', 'slot') returning id",
                              await tid_of(conn))
    await conn.execute("insert into chief_picks (run_id, story_id, sources, post_type, loud, urgent, first_hand, why)"
                       " values ($1, $2, 1, 'recipe', true, false, true, 'x')", run, chosen)
    await enqueue_chief(conn, p, NOW)
    assert (await st(conn, old))["status"] == "expired" and "главред" in (await st(conn, old))["reason"]
    assert (await st(conn, chosen))["status"] == "collected" and (await st(conn, fresh))["status"] == "collected"
    user = json.loads((await job(conn))["request"])["messages"][0]["content"]
    assert "Свежее" in user and "Старое" not in user and "Выбранное когда-то" not in user


async def test_request_lists_already_out_and_own_picks(conn, p):
    await story(conn, FORUM, "Новое")
    out = await story(conn, CHEF, "Опубликованное", status="published")
    await conn.execute("update stories set published_at = $2 where id = $1", out, NOW - timedelta(hours=1))
    wip = await story(conn, CHEF, "Изменение: changelog", status="checked")
    await conn.execute("update stories set why = 'Шеф выпустил борщ' where id = $1", wip)
    await story(conn, CHEF, "Отброшенное", status="discarded")
    # Повторы в каналах приходили через 57–92 ч после первого поста: главред видит вышедшее за неделю.
    three = await story(conn, CHEF, "Вышло три дня назад", status="published")
    await conn.execute("update stories set published_at = $2, updated_at = $2 where id = $1", three,
                       NOW - timedelta(days=3))
    await story(conn, CHEF, "Давно вышло", status="published")
    await conn.execute("update stories set updated_at = $1 where title = 'Давно вышло'", NOW - timedelta(days=8))
    await enqueue_chief(conn, p, NOW)
    user = json.loads((await job(conn))["request"])["messages"][0]["content"]
    assert "- вышло 27.10 05:00 UTC: Опубликованное" in user and "- у владельца 27.10 04:00 UTC: Шеф выпустил борщ" in user
    assert "- вышло 24.10 06:00 UTC: Вышло три дня назад" in user and "за неделю" in user
    assert "Изменение: changelog" not in user and "Отброшенное" not in user and "Давно вышло" not in user


# --- внеочередной запуск (срочное) ---

async def test_urgent_run_for_fast_source(conn, p):
    await conn.execute("insert into chief_runs (topic_id, run_key, trigger, created_at)"
                       " values ($1, 'slot:2026-10-27T03:00Z', 'slot', $2)", await tid_of(conn), NOW - timedelta(hours=1))
    await story(conn, FORUM, "Слух", urgent=True)                              # не быстрый источник
    assert await enqueue_chief(conn, p, NOW) == 0
    hot = await story(conn, CHEF, "Новая модель", urgent=True)
    assert await enqueue_chief(conn, p, NOW) == 1
    j = await job(conn)
    assert (j["mode"], j["urgent"], j["deadline_at"]) == ("sync", True, NOW + timedelta(minutes=5))
    run = await conn.fetchrow("select * from chief_runs where job_id = $1", j["id"])
    assert (run["run_key"], run["trigger"]) == (f"urgent:{hot}", "urgent") and hot in run["story_ids"]
    assert "Внеочередной запуск" in json.loads(j["request"])["messages"][0]["content"]
    await conn.execute("update llm_jobs set status = 'done'")
    await conn.execute("update chief_runs set created_at = $1 where job_id = $2", NOW, j["id"])
    assert await enqueue_chief(conn, p, NOW + timedelta(hours=1)) == 0         # эта история главреду уже показана


async def test_urgent_runs_not_more_often_than_gap(conn, p):
    await conn.execute("insert into chief_runs (topic_id, run_key, trigger, created_at)"
                       " values ($1, 'slot:2026-10-27T03:00Z', 'slot', $2)", await tid_of(conn), NOW - timedelta(minutes=10))
    await story(conn, CHEF, "Новая модель", urgent=True)
    assert await enqueue_chief(conn, p, NOW) == 0
    assert await enqueue_chief(conn, p, NOW + timedelta(minutes=15)) == 1


# --- применение ответа ---

async def test_merge_event_into_main_story(conn, p):
    forum = await story(conn, FORUM, "Анонс борща на форуме")
    chef = await story(conn, CHEF, "Борщ от шефа", url="https://chef.example.com/borsch")
    forum2 = await story(conn, FORUM, "Ещё про борщ")
    other = await story(conn, FORUM, "Суп дня")
    await conn.execute("update stories set primary_url = 'https://chef.example.com/borsch' where id = $1", chef)
    await answer(conn, p, [pick([forum, chef, forum2], primary_needed="")],
                 skipped=[{"id": other, "why_not": "нишево"}])
    assert (await st(conn, chef))["status"] == "collected"                      # основная — с лучшим доверием
    for sid in (forum, forum2):
        s = await st(conn, sid)
        assert (s["status"], s["duplicate_of"]) == ("duplicate", chef) and "главред" in s["reason"]
    assert await conn.fetchval("select count(*) from raw_items where story_id = $1", chef) == 3   # источники вместе
    assert await conn.fetchval("select count(*) from raw_items where story_id = any($1)", [forum, forum2]) == 0
    row = await conn.fetchrow("select * from chief_picks")
    assert (row["story_id"], sorted(row["merged_ids"]), row["sources"], row["post_type"], row["loud"],
            row["first_hand"], row["why"]) == (chef, sorted([forum, forum2]), 3, "recipe", True, True,
                                               "главное блюдо дня")
    run = await conn.fetchrow("select * from chief_runs")
    assert json.loads(run["skipped"]) == [{"id": other, "why_not": "нишево"}]
    assert (await st(conn, other))["status"] == "collected"                    # не выбранная ждёт следующего запуска


async def test_primary_url_taken_from_merged_when_main_has_none(conn, p):
    a = await story(conn, CHEF, "Борщ от шефа")
    b = await story(conn, FORUM, "Борщ на форуме")
    await conn.execute("update stories set primary_url = 'https://chef.example.com/b' where id = $1", b)
    await answer(conn, p, [pick([a, b])])
    assert (await st(conn, a))["primary_url"] == "https://chef.example.com/b"


async def test_no_first_hand_is_recorded(conn, p):
    a = await story(conn, FORUM, "Борщ на форуме")
    await answer(conn, p, [pick([a], loud=False, primary_needed="страница шефа с рецептом")])
    row = await conn.fetchrow("select * from chief_picks")
    assert (row["first_hand"], row["loud"], row["primary_needed"]) == (False, False, "страница шефа с рецептом")


async def test_urgent_only_for_can_be_urgent_type(conn, p):
    a = await story(conn, CHEF, "Новый рецепт", urgent=True)
    b = await story(conn, CHEF, "Совет по ножам", urgent=True)
    await answer(conn, p, [pick([a], urgent=True), pick([b], post_type="howto", urgent=True)])
    assert (await st(conn, a))["urgent"] is True
    assert (await st(conn, b))["urgent"] is False                              # howto срочным не бывает: код снимает
    assert [r["urgent"] for r in await conn.fetch("select urgent from chief_picks order by id")] == [True, False]


async def test_one_urgent_per_run(conn, p):   # срочное идёт мимо Batch и лимитов: в запуске не больше одного
    a, b = await story(conn, CHEF, "Обвал рынка"), await story(conn, CHEF, "Новая модель")
    await answer(conn, p, [pick([a], urgent=True), pick([b], urgent=True)])
    assert (await st(conn, a))["urgent"] is True and (await st(conn, b))["urgent"] is False
    assert [r["urgent"] for r in await conn.fetch("select urgent from chief_picks order by id")] == [True, False]


async def test_picks_capped_and_ids_checked(conn, tmp_path):
    p = load_passport(write_topic(tmp_path, yaml(", max_picks: 2")), DEFAULTS)
    await sync_passport(conn, p)
    s = [await story(conn, FORUM, f"Борщ {i}") for i in range(4)]
    await enqueue_chief(conn, p, NOW)
    late = await story(conn, FORUM, "Появилась после запроса")
    await conn.execute("update stories set status = 'discarded' where id = $1", s[3])
    await apply_chief(conn, await job(conn), {"notable_skipped": [], "picks": [
        pick([s[3]]),                               # ушла дальше — брать нечего, в лимит не считается
        pick([s[0], 9_999_999]),                    # чужой id пропущен
        pick([late]),                               # не была в запросе
        pick([s[0], s[1]]),                         # s[0] уже занят первым выбором: остаётся s[1]
        pick([s[2]])]})                             # сверх max_picks = 2
    rows = await conn.fetch("select story_id from chief_picks order by id")
    assert [r["story_id"] for r in rows] == [s[0], s[1]]
    assert (await st(conn, s[2]))["status"] == "collected" and (await st(conn, late))["status"] == "collected"


async def test_unknown_post_type_is_retried(conn, p):
    a = await story(conn, FORUM)
    await enqueue_chief(conn, p, NOW)
    j = await job(conn)
    await apply_result(conn, j, ok_message(json.dumps({"picks": [pick([a], post_type="news")], "notable_skipped": []})))
    j = await job(conn)
    assert (j["status"], j["attempts"]) == ("queued", 1)
    assert await conn.fetchval("select count(*) from chief_picks") == 0 and (await st(conn, a))["status"] == "collected"


async def test_answer_through_queue_and_next_run_sees_own_picks(conn, p):
    a = await story(conn, CHEF, "Борщ от шефа")
    b = await story(conn, FORUM, "Суп на форуме")
    await enqueue_chief(conn, p, NOW)
    await apply_result(conn, await job(conn), ok_message(json.dumps(
        {"picks": [pick([a], why="борщ от шефа — главное"), pick([b], loud=False, post_type="howto")],
         "notable_skipped": []})))
    j = await job(conn)
    assert j["status"] == "done" and j["cost_usd"] is not None
    later = NOW + timedelta(hours=6)                                           # слот 09:00
    c = await story(conn, FORUM, "Новый пост про борщ")
    assert await enqueue_chief(conn, p, later) == 1
    user = json.loads((await job(conn))["request"])["messages"][0]["content"]
    assert "UTC, со звуком: борщ от шефа — главное" in user and "UTC, тихо: " in user
    assert "Борщ от шефа" not in user.split("Кандидаты за")[1] and f"{c} | " in user    # выбранные — не кандидаты
    assert "Суп на форуме" not in user.split("Кандидаты за")[1]


async def test_worker_task_enqueues_for_enabled_topic(conn, p):
    from app import worker
    from app.http import Fetcher
    from tests.db.test_stuck import Pool
    await story(conn, FORUM)
    w = worker.Worker(Pool(conn), Fetcher(None, {}), None)
    w.topics = {1: p}
    await w.chief(NOW)
    assert await job(conn) is not None


async def test_manual_run_outside_schedule(conn, p):
    await story(conn, FORUM)
    assert await enqueue_chief(conn, p, NOW) == 1                              # слот 03:00
    await conn.execute("update llm_jobs set status = 'done'")
    assert await enqueue_chief(conn, p, NOW) == 0                              # слот уже был
    assert await enqueue_chief(conn, p, NOW, manual=True) == 1
    run = await conn.fetchrow("select * from chief_runs order by id desc limit 1")
    assert (run["run_key"], run["trigger"]) == ("manual:2026-10-27T06:00Z", "slot")
    assert await enqueue_chief(conn, p, NOW, manual=True) == 0                 # задание активно


async def test_age_late_angle_and_why_for_card(conn, p):
    old = await story(conn, FORUM, "Старая новость", age_h=2)
    fresh = await story(conn, CHEF, "Свежая новость")
    # «опоздало» код считает от настоящего времени — и кандидаты должны быть в окне главреда от него же
    await conn.execute("update stories set created_at = $1", datetime.now(timezone.utc) - timedelta(hours=2))
    await conn.execute("update raw_items set published_at = $2 where story_id = $1", old,
                       datetime.now(timezone.utc) - timedelta(hours=40))
    await conn.execute("update raw_items set published_at = $2 where story_id = $1", fresh,
                       datetime.now(timezone.utc) - timedelta(hours=3))
    await enqueue_chief(conn, p, datetime.now(timezone.utc))
    user = json.loads((await job(conn))["request"])["messages"][0]["content"]
    assert "возраст: впервые заговорили 40 ч назад; первоисточник вышел нет" in user
    assert "возраст: впервые заговорили 3 ч назад; первоисточник вышел 3 ч назад" in user
    await apply_chief(conn, await job(conn), {"notable_skipped": [], "picks": [
        pick([old], angle="разбор: что в документе", why="Цифры из документа"), pick([fresh])]})
    rows = {r["story_id"]: r for r in await conn.fetch("select * from chief_picks")}
    assert (rows[old]["late"], rows[old]["angle"]) == (True, "разбор: что в документе")
    assert rows[old]["first_seen_at"] is not None and rows[old]["first_hand_at"] is None
    assert (rows[fresh]["late"], rows[fresh]["first_hand_at"] is not None) == (False, True)
    assert (await st(conn, old))["why"] == "Цифры из документа"             # «Почему интересно» в карточке — от главреда


async def test_date_without_time_is_not_late(conn, p):
    """Случай 538: Claude Blog даёт дату без времени — 28.10 00:00 UTC, запись найдена в 15:55, выбрана
    29.10 в 09:06. Код считал 33 ч и «опоздало», на деле записи 17 ч: дата без времени — не раньше, чем
    мы нашли запись."""
    now = datetime.now(timezone.utc)
    sid = await story(conn, CHEF, "Introducing artifacts for legal work")
    found = now - timedelta(hours=17)
    await conn.execute("update stories set created_at = $2 where id = $1", sid, now - timedelta(hours=2))
    await conn.execute("update raw_items set published_at = $2, fetched_at = $3 where story_id = $1", sid,
                       found.replace(hour=0, minute=0, second=0, microsecond=0), found)
    await enqueue_chief(conn, p, now)
    user = json.loads((await job(conn))["request"])["messages"][0]["content"]
    assert "впервые заговорили 17 ч назад" in user
    await apply_chief(conn, await job(conn), {"notable_skipped": [], "picks": [pick([sid])]})
    assert await conn.fetchval("select late from chief_picks where story_id = $1", sid) is False


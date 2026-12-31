"""Автор и проверка поста с базой (тема demo с modules.edit, языки [uk, en], тип recipe — дедлайн 240 мин): автор → 2
строки
`drafts`, читатели и фактчекер, одна правка автора, Batch и sync, «не прошло», правка владельца."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from app.db import get_setting
from app.http import FetchResult
from app.llm.jobs import ON_ERROR, apply_result
from app.passport import load_passport, sync_passport
from app.pipeline import check, edit
from tests.db.test_primary import CHEF, PAGE, FakeFetcher
from tests.db.test_jobs import ok_message
from tests.demo_topic import DEFAULTS, DEMO_YAML, write_topic

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=timezone.utc)
URL = "https://chef.example.com/borsch"
POST = {
    "uk": (f"<b>🍲 Борщ за 40 хвилин без зайвого посуду</b>\n\nКухар варить буряк окремо, тому колір лишається "
           f"яскравим. Капусту він кладе в самому кінці, і вона не розварюється.\n\nПовний рецепт із фото кожного "
           f"кроку та списком продуктів на чотири порції — <a href=\"{URL}\">на сайті кухаря</a>."),
    "en": (f"<b>🍲 Borscht in 40 minutes with fewer pots</b>\n\nThe chef boils the beets on their own, so the colour "
           f"stays bright. The cabbage goes in at the very end and keeps its bite.\n\nThe full recipe with a photo of "
           f"every step and a shopping list for four — <a href=\"{URL}\">on the chef's site</a>."),
}
CLAIM = {"claim": "свёклу варят 40 минут", "status": "confirmed", "quote": "Свёклу варить 40 минут", "url": URL,
         "link": URL, "why": ""}


def answer(card: dict | None = None, skip: str = "", **posts) -> object:
    return ok_message(json.dumps({"skip": skip, "posts": {} if skip else {**POST, **posts}, "card": card or {}},
                                 ensure_ascii=False))


def facts(*claims, mismatch=()) -> object:
    return ok_message(json.dumps({"claims": list(claims or [CLAIM]), "mismatch": list(mismatch)}, ensure_ascii=False))


def readers(stumbles: str = "нигде") -> object:
    return ok_message(json.dumps({"uk": {"retell": "Кухар варить борщ за 40 хвилин", "stumbles": stumbles},
                                  "en": {"retell": "A chef cooks borscht in 40 minutes", "stumbles": "нигде"}},
                                 ensure_ascii=False))


@pytest.fixture
def p(tmp_path):
    p = load_passport(write_topic(tmp_path, DEMO_YAML.replace("modules:\n", "modules:\n  edit: {enabled: true}\n", 1)),
                      DEFAULTS)
    edit.PASSPORTS[p.slug] = p
    return p


async def story(conn, p, *, urgent=False, score=8, title="Борщ") -> int:
    tid = await sync_passport(conn, p)
    src = await conn.fetchval("select id from sources where topic_id = $1 and url = $2", tid, CHEF)
    sid = await conn.fetchval(
        "insert into stories (topic_id, status, title, post_type, urgent, score, primary_url, created_at)"
        " values ($1, 'selected', $2, 'recipe', $3, $4, $5, $6) returning id", tid, title, urgent, score, URL, NOW)
    await conn.execute(
        "insert into raw_items (source_id, external_key, url, url_canonical, title, text, status, story_id)"
        " values ($1, $2, $3, $3, 'Борщ', 'анонс борща', 'clustered', $4)", src, f"k{sid}", URL, sid)
    return sid


async def jobs(conn, sid, kind):
    return await conn.fetch("select * from llm_jobs where story_id = $1 and kind = $2 order by id", sid, kind)


async def st(conn, sid):
    return await conn.fetchrow("select * from stories where id = $1", sid)


async def fact_of(conn, sid) -> dict:
    return json.loads((await st(conn, sid))["fact_card"])


async def drafts(conn, sid):
    return {r["lang"]: r for r in await conn.fetch("select * from drafts where story_id = $1", sid)}


async def written(conn, p, sid, post=None) -> None:
    """История прошла автора: поставлен и применён его первый ответ."""
    await edit.enqueue_edits(conn, p, FakeFetcher({URL: PAGE}), NOW)
    await apply_result(conn, (await jobs(conn, sid, "edit"))[0], post or answer())


async def to_owner(conn, p, pages=None) -> int:
    """Проверка ссылок кодом перед ботом (этап links → checked)."""
    return await edit.finish_links(conn, p, FakeFetcher({URL: PAGE} if pages is None else pages))


async def checked(conn, sid, fc=None, rd=None) -> None:
    """Ответы последних заданий фактчекера и читателей."""
    await apply_result(conn, (await jobs(conn, sid, "factcheck"))[-1], fc or facts())
    await apply_result(conn, (await jobs(conn, sid, "read"))[-1], rd or readers())


async def test_author_then_check_then_revision_then_owner(conn, p):
    sid = await story(conn, p)
    f = FakeFetcher({URL: PAGE})
    assert await edit.enqueue_edits(conn, p, f, NOW) == 1
    assert await edit.enqueue_edits(conn, p, f, NOW) == 0                # задание уже есть
    (job,) = await jobs(conn, sid, "edit")
    assert (job["mode"], job["lang"], job["deadline_at"]) == ("batch", None, NOW + timedelta(minutes=240))
    req = json.loads(job["request"])
    assert req["model"] == "claude-opus-5-6" and "Свёклу варить 40 минут" in req["messages"][0]["content"]
    await apply_result(conn, job, answer())
    d = await drafts(conn, sid)
    assert set(d) == {"uk", "en"} and all(x["status"] == "written" for x in d.values())
    assert d["uk"]["telegram_html"] == POST["uk"]                         # у каналов demo подписи нет
    assert json.loads(d["en"]["check_report"]) == {"code_checks": [], "link_checks": []}
    s = await st(conn, sid)
    assert s["status"] == "written" and json.loads(s["fact_card"])["stage"] == "check"
    (fj,), (rj,) = await jobs(conn, sid, "factcheck"), await jobs(conn, sid, "read")
    assert fj["mode"] == rj["mode"] == "batch"
    assert "Свёклу варить 40 минут" in json.loads(fj["request"])["messages"][0]["content"]
    reader_user = json.loads(rj["request"])["messages"][0]["content"]
    assert "Свёклу" not in reader_user and "<a href" not in reader_user and "на сайті кухаря" in reader_user
    await apply_result(conn, fj, facts())
    assert len(await jobs(conn, sid, "edit")) == 1                       # ждём читателей
    await apply_result(conn, rj, readers("«без зайвого посуду» — перечитав"))
    fact = await fact_of(conn, sid)
    assert fact["stage"] == "revise" and fact["problems"] == [] and fact["key_phrase"] == "Свёклу варить 40 минут"
    assert fact["factcheck"]["claims"][0]["code_ok"] is True
    first, second = await jobs(conn, sid, "edit")
    user = json.loads(second["request"])["messages"][0]["content"]
    assert "[uk] споткнулся: «без зайвого посуду» — перечитав" in user and "- замечаний нет" in user
    assert json.loads(user.split("<previous>\n")[1].split("\n</previous>")[0]) == {"posts": POST, "card": {}}
    assert edit._MATERIALS.search(json.loads(first["request"])["messages"][0]["content"]).group(0) in user
    await apply_result(conn, second, answer())                                           # автор оставил как есть
    assert (await fact_of(conn, sid))["stage"] == "links" and (await st(conn, sid))["status"] == "written"
    assert await to_owner(conn, p) == 1
    s, d = await st(conn, sid), await drafts(conn, sid)
    assert s["status"] == "checked" and all(x["status"] == "passed" for x in d.values())
    fact = json.loads(s["fact_card"])
    assert fact["failed"] == [] and fact["readers"]["uk"]["retell"] == "Кухар варить борщ за 40 хвилин"
    assert fact["links_removed"] == [] and d["uk"]["telegram_html"] == POST["uk"]
    assert len(await jobs(conn, sid, "factcheck")) == 1                                  # без повторной проверки


async def test_revised_post_rechecked_then_owner_with_mark(conn, p):
    """Правка изменила пост — проверка ещё раз; нерешённое после неё — владельцу с пометкой, все языки вместе."""
    sid = await story(conn, p)
    await written(conn, p, sid)
    await checked(conn, sid, facts(CLAIM, {**CLAIM, "claim": "капуста в начале", "status": "unconfirmed",
                                           "why": "в источнике — в конце"}))
    assert "факт «капуста в начале»: в источнике — в конце" in json.loads(
        (await jobs(conn, sid, "edit"))[1]["request"])["messages"][0]["content"]
    shorter = POST["uk"].replace(" Капусту він кладе в самому кінці, і вона не розварюється.", "")
    await apply_result(conn, (await jobs(conn, sid, "edit"))[1], answer(uk=shorter))
    fact = await fact_of(conn, sid)
    assert fact["stage"] == "recheck" and "factcheck" not in fact and "problems" not in fact
    assert (await drafts(conn, sid))["uk"]["telegram_html"] == shorter
    await checked(conn, sid, facts(CLAIM, {**CLAIM, "quote": "Свёклу жарить 10 минут"}), readers())
    await to_owner(conn, p)
    s, d = await st(conn, sid), await drafts(conn, sid)
    fact = json.loads(s["fact_card"])
    assert s["status"] == "checked" and all(x["status"] == "passed" for x in d.values())
    assert fact["failed"] == ["факт «свёклу варят 40 минут»: на странице по ссылке код не нашёл цитату-опору"]
    assert len(await jobs(conn, sid, "edit")) == 2 and len(await jobs(conn, sid, "factcheck")) == 2   # одна правка


async def test_problems_from_code_and_versions_reach_revision(conn, p):
    sid = await story(conn, p)
    no_link = POST["en"].replace(f'<a href="{URL}">on the chef\'s site</a>', "on the chef's site")
    card = {lang: {"kicker": "k", "big": "15 хв", "caption": "c", "sub": "", "source": "s", "bars": []}
            for lang in ("uk", "en")}
    await written(conn, p, sid, answer(card, en=no_link))
    assert json.loads((await drafts(conn, sid))["en"]["check_report"])["code_checks"] == [
        f"нет ссылки на первоисточник {URL}"]
    await checked(conn, sid, facts(mismatch=["en: нет слова «окремо»"]))
    assert (await fact_of(conn, sid))["problems"] == [
        "версии расходятся: en: нет слова «окремо»", "карточка UK: числа 15 нет в тексте поста",
        "карточка EN: числа 15 нет в тексте поста", f"EN: нет ссылки на первоисточник {URL}"]


async def test_urgent_goes_sync(conn, p):
    sid = await story(conn, p, urgent=True)
    await written(conn, p, sid)
    (job,) = await jobs(conn, sid, "edit")
    assert job["mode"] == "sync" and job["urgent"]
    assert (await jobs(conn, sid, "factcheck"))[0]["mode"] == (await jobs(conn, sid, "read"))[0]["mode"] == "sync"


async def test_daily_limit_and_no_primary(conn, p):
    for i in range(p.module("edit")["max_written_per_day"] + 1):
        await story(conn, p, title=f"Борщ {i}")
    assert await edit.enqueue_edits(conn, p, FakeFetcher({URL: PAGE}), NOW) == 8
    assert await edit.enqueue_edits(conn, p, FakeFetcher({URL: PAGE}), NOW) == 0   # лимит суток
    tid = await sync_passport(conn, p)
    sid = await conn.fetchval("insert into stories (topic_id, status, title, post_type, urgent) values"
                              " ($1, 'selected', 'Слух', 'recipe', true) returning id", tid)
    await edit.enqueue_edits(conn, p, FakeFetcher(), NOW)
    assert (await st(conn, sid))["status"] == "discarded"


async def test_author_skip_discards_without_checks(conn, p):
    """Интересного поста из материалов не выходит — история не выходит, проверку не зовут."""
    sid = await story(conn, p)
    await written(conn, p, sid, answer(skip="переименовали  кнопку"))
    s = await st(conn, sid)
    assert s["status"] == "discarded" and s["reason"] == "не вышла: автор — переименовали кнопку"
    assert await jobs(conn, sid, "factcheck") == [] and await drafts(conn, sid) == {}


async def test_bad_answer_retried_and_errors(conn, p):
    sid = await story(conn, p)
    await edit.enqueue_edits(conn, p, FakeFetcher({URL: PAGE}), NOW)
    job = (await jobs(conn, sid, "edit"))[0]
    await apply_result(conn, job, answer(en=""))
    job = await conn.fetchrow("select * from llm_jobs where id = $1", job["id"])
    assert job["status"] == "queued" and "нет поста en" in job["error"]
    await ON_ERROR["edit"](conn, job, "сломалось")
    assert (await st(conn, sid))["status"] == "failed"


async def test_check_errors_go_on_with_mark(conn, p):
    """Фактчекер не ответил — правка идёт по читателям, владельцу — с пометкой; правка не удалась — прошлый текст."""
    sid = await story(conn, p)
    await written(conn, p, sid)
    await ON_ERROR["factcheck"](conn, (await jobs(conn, sid, "factcheck"))[0], "refusal: x")
    await apply_result(conn, (await jobs(conn, sid, "read"))[0], readers())
    fact = await fact_of(conn, sid)
    assert fact["stage"] == "revise" and fact["problems"] == ["фактчекер не ответил (refusal: x)"]
    await ON_ERROR["edit"](conn, (await jobs(conn, sid, "edit"))[1], "refusal: y")
    await to_owner(conn, p)
    s = await st(conn, sid)
    assert s["status"] == "checked" and json.loads(s["fact_card"])["failed"] == [
        "правка автора не удалась (refusal: y), текст — до правки", "фактчекер не ответил (refusal: x)"]


async def test_bad_check_answers_retried(conn, p):
    sid = await story(conn, p)
    await written(conn, p, sid)
    for kind, bad in (("factcheck", {"mismatch": []}), ("read", {"uk": {"retell": " ", "stumbles": ""}})):
        job = (await jobs(conn, sid, kind))[0]
        await apply_result(conn, job, ok_message(json.dumps(bad)))
        assert (await conn.fetchval("select status from llm_jobs where id = $1", job["id"])) == "queued"


async def test_empty_factcheck_retried_once_sync(conn, p):
    """Пустой ответ фактчекера (Batch: заглушка с пустыми полями) — один повтор обычным запросом; снова пустой —
    проверка идёт без фактчекера, с пометкой."""
    sid = await story(conn, p)
    await written(conn, p, sid)
    empty = ok_message(json.dumps({"claims": [{"claim": "", "status": "confirmed", "quote": "", "url": "", "link": "",
                                               "why": ""}], "mismatch": []}))
    (job,) = await jobs(conn, sid, "factcheck")
    assert job["mode"] == "batch"
    await apply_result(conn, job, empty)
    (job,) = await jobs(conn, sid, "factcheck")
    assert (job["status"], job["mode"], job["attempts"]) == ("queued", "sync", 1)
    await apply_result(conn, job, empty)
    assert (await jobs(conn, sid, "factcheck"))[0]["status"] == "done"
    await apply_result(conn, (await jobs(conn, sid, "read"))[0], readers())
    fact = await fact_of(conn, sid)
    assert fact["stage"] == "revise" and fact["problems"] == ["фактчекер не ответил (пустой ответ)"]


async def test_revision_not_longer_than_before(conn, p):
    """Правка с пределом длины по языкам; вышла длиннее — одна попытка сократить; снова длиннее — на этом языке текст
    до правки (496: RU 969 → 1042, ES 1027 при 1024)."""
    sid = await story(conn, p)
    await written(conn, p, sid)
    await checked(conn, sid)
    n_uk, n_en = edit.post_len(p, "uk", POST["uk"]), edit.post_len(p, "en", POST["en"])
    first = (await jobs(conn, sid, "edit"))[1]
    assert f"не больше: uk {n_uk}, en {n_en}." in json.loads(first["request"])["messages"][0]["content"]
    assert (await fact_of(conn, sid))["limits"] == {"uk": n_uk, "en": n_en}
    longer = POST["uk"] + " Пояснення."
    fixed_en = POST["en"].replace(" with fewer pots", "")
    await apply_result(conn, first, answer(uk=longer, en=fixed_en))
    shorten = (await jobs(conn, sid, "edit"))[2]                                 # одна попытка сократить
    user = json.loads(shorten["request"])["messages"][0]["content"]
    assert f"Правка вышла длиннее, чем можно: uk {n_uk + 11} при пределе {n_uk}" in user
    assert json.loads(user.split("<previous>\n")[1].split("\n</previous>")[0])["posts"] == {"uk": longer, "en": fixed_en}
    assert (await drafts(conn, sid))["uk"]["telegram_html"] == POST["uk"]       # черновики ещё не тронуты
    await apply_result(conn, shorten, answer(uk=longer, en=fixed_en))           # снова длиннее
    d, fact = await drafts(conn, sid), await fact_of(conn, sid)
    assert d["uk"]["telegram_html"] == POST["uk"] and d["en"]["telegram_html"] == fixed_en
    assert fact["stage"] == "recheck" and "limits" not in fact and "shortened" not in fact
    assert len(await jobs(conn, sid, "edit")) == 3                              # больше попыток нет


def test_length_limits_cap_caption(p):
    long = "я" * 1100
    assert edit.length_limits(p, {"uk": long, "en": "abc"}, owner=False) == {"uk": 1024, "en": 3}
    assert edit.length_limits(p, {"uk": long, "en": "abc"}, owner=True) == {"uk": 1024, "en": 1024}


async def test_owner_instruction_rewrites_all_languages(conn, p):
    sid = await story(conn, p)
    await written(conn, p, sid)
    await checked(conn, sid)
    await apply_result(conn, (await jobs(conn, sid, "edit"))[1], answer())
    await to_owner(conn, p)
    assert (await st(conn, sid))["status"] == "checked"
    assert await edit.instruct(conn, p, sid, "uk", "короче", NOW) is None
    s = await st(conn, sid)
    assert s["status"] == "written" and json.loads(s["fact_card"])["stage"] == "owner"
    job = (await jobs(conn, sid, "edit"))[-1]
    content = json.loads(job["request"])["messages"][0]["content"]
    assert "Владелец канала прочитал пост на UK и написал: «короче»" in content
    assert (job["mode"], job["urgent"]) == ("sync", True)                     # владелец ждёт: не Batch, как срочное
    await apply_result(conn, job, answer(uk=POST["uk"].replace(" з фото кожного кроку", "")))   # и снова проверка
    assert (await fact_of(conn, sid))["stage"] == "recheck"
    fc, rd = (await jobs(conn, sid, "factcheck"))[-1], (await jobs(conn, sid, "read"))[-1]
    assert (fc["mode"], fc["urgent"], rd["mode"], rd["urgent"]) == ("sync", True, "sync", True)
    await checked(conn, sid)
    await to_owner(conn, p)
    assert (await st(conn, sid))["status"] == "checked" and len(await jobs(conn, sid, "edit")) == 3
    assert await edit.instruct(conn, p, 10**9, "uk", "x", NOW) == "история уже не на модерации"


async def test_late_answers_ignored(conn, p):
    sid = await story(conn, p)
    await edit.enqueue_edits(conn, p, FakeFetcher({URL: PAGE}), NOW)
    job = (await jobs(conn, sid, "edit"))[0]
    await conn.execute("update stories set status = 'rejected' where id = $1", sid)
    await edit.apply_edit(conn, job, json.loads(answer().content[0].text))
    assert await drafts(conn, sid) == {}
    sid = await story(conn, p, title="Борщ 2")
    await written(conn, p, sid)
    await conn.execute("update stories set status = 'rejected' where id = $1", sid)
    await check.apply_read(conn, (await jobs(conn, sid, "read"))[0], json.loads(readers().content[0].text))
    assert "readers" not in await fact_of(conn, sid)


async def test_pause_sends_nothing_to_api(conn, p, monkeypatch):
    """AI_PAUSED: ни пакет, ни обычный запрос, ни разбор пакета; задания и открытый пакет ждут в базе, после
    снятия паузы всё идёт как обычно."""
    from app.llm.jobs import poll_batches, run_sync, submit_batch
    from tests.db.test_jobs import FakeAnthropic
    sid = await story(conn, p)
    await edit.enqueue_edits(conn, p, FakeFetcher({URL: PAGE}), NOW)
    (job,) = await jobs(conn, sid, "edit")
    client = FakeAnthropic()
    bid = await submit_batch(conn, client, NOW)                      # пакет ушёл до паузы
    assert bid and client.batches
    client.finish(bid, {str(job["id"]): answer()})
    monkeypatch.setenv("AI_PAUSED", "1")
    await conn.execute("update llm_jobs set status = 'queued', batch_id = null where id = $1", job["id"])
    assert await submit_batch(conn, client, NOW) is None
    assert await run_sync(conn, client, NOW + timedelta(days=30)) == 0
    assert await poll_batches(conn, client) == 0
    assert len(client.batches) == 1 and client.created == []
    assert (await conn.fetchval("select status from llm_jobs where id = $1", job["id"])) == "queued"
    monkeypatch.delenv("AI_PAUSED")
    assert await submit_batch(conn, client, NOW)                      # пауза снята — задание уходит


async def test_chief_pick_becomes_selected(conn, p):
    sid = await story(conn, p)
    await conn.execute("update stories set status = 'collected', post_type = null, score = null where id = $1", sid)
    tid = await conn.fetchval("select topic_id from stories where id = $1", sid)
    run = await conn.fetchval("insert into chief_runs (topic_id, run_key, trigger) values ($1, 'slot:x', 'slot')"
                              " returning id", tid)
    await conn.execute("insert into chief_picks (run_id, story_id, sources, post_type, loud, urgent, first_hand, why)"
                       " values ($1, $2, 1, 'recipe', true, false, true, 'вкусно')", run, sid)
    assert await edit.take_chief_picks(conn, p, datetime.now(timezone.utc)) == 1
    s = await st(conn, sid)
    assert (s["status"], s["post_type"], s["score"], s["urgent"]) == ("selected", "recipe", 10, False)
    picked = await conn.fetchval("select created_at from chief_picks where story_id = $1", sid)
    assert s["fresh_until"] == picked + timedelta(hours=720)
    assert await edit.take_chief_picks(conn, p, datetime.now(timezone.utc)) == 0
    assert await edit.enqueue_edits(conn, p, FakeFetcher({URL: PAGE}), datetime.now(timezone.utc)) == 1


async def test_primary_date_goes_to_author_not_into_post(conn, p):
    """Дату первоисточника автор получает во входе и пишет сам, где это звучит естественно; код её не клеит."""
    sid = await story(conn, p)
    await conn.execute("update raw_items set published_at = '2026-10-26 18:00+00' where story_id = $1", sid)
    await written(conn, p, sid)
    user = json.loads((await jobs(conn, sid, "edit"))[0]["request"])["messages"][0]["content"]
    assert "Первоисточник опубликован: 2026-10-26" in user
    assert (await drafts(conn, sid))["uk"]["telegram_html"] == POST["uk"]


async def bare_story(conn, p, *, links: list[str], created_at=NOW) -> int:
    """Выбранная главредом история без primary_url: одно сырьё с форума (idea) и ссылки в его тексте."""
    tid = await sync_passport(conn, p)
    forum = await conn.fetchval("select id from sources where topic_id = $1 and trust = 'idea'", tid)
    sid = await conn.fetchval(
        "insert into stories (topic_id, status, title, post_type, score, created_at)"
        " values ($1, 'selected', 'Борщ без лишней посуды', 'recipe', 10, $2) returning id", tid, created_at)
    await conn.execute(
        "insert into raw_items (source_id, external_key, url, url_canonical, title, text, links, status, story_id)"
        " values ($1, $2, 'https://forum.example.org/t/1', 'https://forum.example.org/t/1', 'Новый борщ',"
        " 'шеф выложил рецепт', $3, 'clustered', $4)", forum, f"k{sid}", json.dumps(links), sid)
    run = await conn.fetchval("insert into chief_runs (topic_id, run_key, trigger) values ($1, $2, 'slot')"
                              " returning id", tid, f"slot:{sid}")
    await conn.execute("insert into chief_picks (run_id, story_id, sources, post_type, loud, urgent, first_hand, why,"
                       " primary_needed) values ($1, $2, 1, 'recipe', false, false, false, 'вкусно',"
                       " 'страница borsch на сайте шефа')", run, sid)
    return sid


async def test_505_aggregator_link_on_official_host_is_not_primary(conn, p):
    """Случай 505: единственная ссылка поста с форума — на сайт официального источника (чужой гайд). Код её
    первоисточником не делает; первоисточник ищет репортёр, а он у темы выключен — истории нет."""
    guide = "https://chef.example.com/guides/kvas-for-restaurants"
    sid = await bare_story(conn, p, links=[guide, "https://chef.example.com/"])
    assert await edit.enqueue_edits(conn, p, FakeFetcher({guide: PAGE, URL: PAGE}), NOW) == 0
    s = await st(conn, sid)
    assert (s["status"], s["primary_url"]) == ("discarded", None)
    assert s["reason"] == ("редактор: нет первоисточника (главред просил: страница borsch на сайте шефа; "
                           "репортёр выключен)")


async def test_official_record_page_without_article_falls_back_to_feed_text(conn, p):
    """Сырьё official, но по его адресу — подвал или баннер (YouTube, GitHub): автор пишет по тексту записи из
    ленты, а не по подвалу."""
    sid = await story(conn, p)
    footer = "<html><body><footer>Info Presse Kontakt Datenschutz © 2026</footer></body></html>"
    await edit.enqueue_edits(conn, p, FakeFetcher({URL: footer}), NOW)
    user = json.loads((await jobs(conn, sid, "edit"))[0]["request"])["messages"][0]["content"]
    assert f'<primary url="{URL}">\nанонс борща\n</primary>' in user and "Datenschutz" not in user


async def test_links_checked_before_owner(conn, p):
    """Перед ботом код убирает ссылки: на непрочитанную страницу, без подтверждения фактчекера, нерабочую и сверх
    трёх; текст ссылки остаётся. Убрана ссылка на первоисточник — «не прошло»."""
    sid = await story(conn, p)
    extra = (' Ще <a href="https://forum.example.org/t/9">на форумі</a> і <a href="https://chef.example.com/kvas">'
             'про квас</a>.')
    await written(conn, p, sid, answer(uk=POST["uk"] + extra))
    report_uk = json.loads((await drafts(conn, sid))["uk"]["check_report"])
    assert len(report_uk["link_checks"]) == 2 and "forum.example.org/t/9" in report_uk["link_checks"][0]
    await checked(conn, sid)
    fact = await fact_of(conn, sid)
    assert len(fact["links"]) == 4 and all(x in fact["problems"] for x in fact["links"])
    feedback = json.loads((await jobs(conn, sid, "edit"))[1]["request"])["messages"][0]["content"]
    assert "UK: ссылка https://forum.example.org/t/9 — этой страницы нет среди прочитанных" in feedback
    await apply_result(conn, (await jobs(conn, sid, "edit"))[1], answer(uk=POST["uk"] + extra))   # не исправил
    fact = await fact_of(conn, sid)
    assert fact["stage"] == "links" and fact["failed"] == []                # ссылки — не «не прошло», их уберёт код
    assert await to_owner(conn, p) == 1
    s, d = await st(conn, sid), await drafts(conn, sid)
    assert s["status"] == "checked" and d["uk"]["telegram_html"] == POST["uk"] + " Ще на форумі і про квас."
    fact = json.loads(s["fact_card"])
    assert [x["url"] for x in fact["links_removed"]] == ["https://forum.example.org/t/9",
                                                          "https://chef.example.com/kvas"]
    assert fact["failed"] == []

    # Первоисточник отвечает 404 (свежая статья первые часы бывает 404): ссылку не снимает ни один
    # ответ сайта, владельцу — пометка; перед отправкой её перепроверит публикатор.
    sid = await story(conn, p, title="Борщ 2")
    await written(conn, p, sid)
    await checked(conn, sid)
    await apply_result(conn, (await jobs(conn, sid, "edit"))[-1], answer())
    await to_owner(conn, p, {})
    s, d = await st(conn, sid), await drafts(conn, sid)
    assert all(f'<a href="{URL}">' in d[lang]["telegram_html"] for lang in ("uk", "en"))
    fact = json.loads(s["fact_card"])
    assert fact["links_removed"] == [] and fact["failed"] == ["первоисточник не открылся при проверке: ответ 404"]

    class Down:                                                              # сервер первоисточника лежит
        async def get(self, url, etag=None, last_modified=None, language=None):
            return FetchResult(503, "", url, None, None, b"", None)
    sid = await story(conn, p, title="Борщ 3")
    await written(conn, p, sid)
    await checked(conn, sid)
    await apply_result(conn, (await jobs(conn, sid, "edit"))[-1], answer())
    await edit.finish_links(conn, p, Down())
    s, d = await st(conn, sid), await drafts(conn, sid)
    assert all(f'<a href="{URL}">' in d[lang]["telegram_html"] for lang in ("uk", "en"))
    fact = json.loads(s["fact_card"])
    assert fact["links_removed"] == [] and fact["failed"] == ["первоисточник не открылся при проверке: ответ 503"]


async def test_primary_link_not_confirmed_stays_with_note(conn, p):
    """Фактчекер не нашёл на странице первоисточника того, что сказано рядом со ссылкой: автору — замечание, ссылка
    остаётся, владельцу — пометка в «не прошло»."""
    sid = await story(conn, p)
    await written(conn, p, sid)
    await checked(conn, sid, facts({**CLAIM, "link": ""}))
    fact = await fact_of(conn, sid)
    assert fact["links"] == [f"ссылка {URL}: фактчекер не нашёл на её странице того, что сказано в посте рядом с "
                             "ней — поставь ссылку на слова, которые там написаны, или убери её"]
    await apply_result(conn, (await jobs(conn, sid, "edit"))[-1], answer())
    await to_owner(conn, p)
    fact = await fact_of(conn, sid)
    assert fact["links_removed"] == []
    assert fact["failed"] == ["рядом со ссылкой на первоисточник утверждение без опоры (какое — фактчекер не назвал)"]


async def test_505_overstated_claim_keeps_primary_link_in_all_languages(conn, p):
    """Случай 505: UK завышает рядом со ссылкой на первоисточник, правка не исправила. Ссылка остаётся во всех языках,
    в «не прошло» — утверждение."""
    sid = await story(conn, p)
    await written(conn, p, sid)
    claim = "Більшість кухарів варить буряк окремо"
    await checked(conn, sid, facts({**CLAIM, "claim": claim, "status": "unconfirmed", "quote": "",
                                    "why": "автор пише «багато», а не «більшість»"}))
    await apply_result(conn, (await jobs(conn, sid, "edit"))[-1], answer())
    await to_owner(conn, p)
    fact, d = await fact_of(conn, sid), await drafts(conn, sid)
    assert all(f'<a href="{URL}">' in d[lang]["telegram_html"] for lang in ("uk", "en"))
    assert fact["links_removed"] == []
    assert f"рядом со ссылкой на первоисточник утверждение без опоры: {claim}" in fact["failed"]


async def test_primary_not_found_discards_with_reason(conn, p):
    sid = await bare_story(conn, p, links=["https://forum.example.org/t/2"])
    assert await edit.enqueue_edits(conn, p, FakeFetcher(), NOW) == 0
    s = await st(conn, sid)
    assert s["status"] == "discarded"
    assert "нет первоисточника" in s["reason"] and "страница borsch на сайте шефа" in s["reason"]


async def test_late_pick_fresh_from_pick_time(conn, p):
    """Опоздавшее событие: история создана 5 суток назад, но свежесть — от выбора главреда (howto — 48 ч)."""
    sid = await bare_story(conn, p, links=[], created_at=datetime.now(timezone.utc) - timedelta(days=5))
    await conn.execute("update stories set status = 'collected', score = null, post_type = null where id = $1", sid)
    await conn.execute("update chief_picks set post_type = 'howto' where story_id = $1", sid)
    assert await edit.take_chief_picks(conn, p, datetime.now(timezone.utc)) == 1
    s = await st(conn, sid)
    picked = await conn.fetchval("select created_at from chief_picks where story_id = $1", sid)
    assert s["fresh_until"] == picked + timedelta(hours=48) and s["fresh_until"] > datetime.now(timezone.utc)


async def test_chief_brief_reaches_author_and_revision(conn, p):
    """Угол главреда доходит до автора.
    Угол, «зачем» и «опоздало» — в запросе автора и в его правке."""
    sid = await bare_story(conn, p, links=[])
    await conn.execute("update stories set primary_url = $2 where id = $1", sid, URL)
    await conn.execute("update chief_picks set angle = 'Когда это пригодится на практике', why = 'Шеф поднял лимит',"
                       " late = true where story_id = $1", sid)
    await written(conn, p, sid)
    first = json.loads((await jobs(conn, sid, "edit"))[0]["request"])["messages"][0]["content"]
    assert "Задание главреда:\n- угол: Когда это пригодится на практике\n- чем интересно читателю: Шеф поднял лимит" \
        in first and "- опоздало:" in first
    await checked(conn, sid)
    revision = json.loads((await jobs(conn, sid, "edit"))[1]["request"])["messages"][0]["content"]
    assert "- угол: Когда это пригодится на практике" in revision and "<previous>" in revision


async def test_one_explanation_passes_second_and_unsupported_do_not(conn, p):
    """Одна фраза о том, что новость значит для читателя, из подтверждённого факта — не «не прошло» (фактчекер вырезал
    «зачем»). Вторая такая фраза и объяснение без опоры — замечания правке."""
    sid = await story(conn, p)
    await written(conn, p, sid)
    explain = {**CLAIM, "claim": "можно сварить борщ без лишней посуды", "status": "explanation", "link": ""}
    await checked(conn, sid, fc=facts(CLAIM, explain, {**explain, "claim": "и сэкономить время"},
                                      {**explain, "claim": "так советуют врачи", "quote": "врачи советуют"}))
    problems = (await fact_of(conn, sid))["problems"]
    assert problems == ["объяснение «и сэкономить время»: объяснений больше одного — оставь одно, это вычеркни",
                        "объяснение «так советуют врачи»: цитату-опору код не нашёл в источнике"]


REDDIT_505 = ("I use four settings to control how hard Claude Code thinks. " * 12).strip()


async def own_post_story(conn, p, kind: str, text: str = REDDIT_505, trust: str = "idea",
                         title: str = "Four ways to control how hard Claude Code thinks, and when I use each one") -> int:
    """Совет (howto с author_post_is_primary) без сырья official/primary: один пост из ленты источника вида kind."""
    tid = await sync_passport(conn, p)
    src = await conn.fetchval("insert into sources (topic_id, kind, url, name, trust, poll_minutes) values"
                              " ($1, $2, $3, $4, $5, 60) on conflict (topic_id, url) do update set trust = $5"
                              " returning id", tid, kind, f"https://{kind}.example/{trust}", f"Лента {kind}", trust)
    sid = await conn.fetchval("insert into stories (topic_id, status, title, post_type, score) values"
                              " ($1, 'selected', $2, 'howto', 10) returning id", tid, title)
    await conn.execute(
        "insert into raw_items (source_id, external_key, url, url_canonical, title, text, status, story_id)"
        " values ($1, $2, $3, $3, $4, $5, 'clustered', $6)", src, f"k{sid}", f"https://{kind}.example/{sid}",
        title, text, sid)
    return sid


@pytest.fixture
def own(tmp_path):
    yaml = DEMO_YAML.replace("modules:\n", "modules:\n  edit: {enabled: true}\n", 1).replace(
        "кухне.\"}", "кухне.\", author_post_is_primary: true}")
    p = load_passport(write_topic(tmp_path, yaml), DEFAULTS)
    edit.PASSPORTS[p.slug] = p
    return p


async def test_505_tip_primary_is_authors_own_post(conn, own):
    """Случай 505: совет из поста на Reddit, первоисточник «нашёл» репортёр — статью компании, и пост
    вышел как «пишет Anthropic». Первоисточник совета — пост самого автора, репортёр его не ищет."""
    sid = await own_post_story(conn, own, "rss")
    assert await edit.enqueue_edits(conn, own, FakeFetcher(), NOW) == 1
    assert await jobs(conn, sid, "report") == []
    assert (await st(conn, sid))["primary_url"] == f"https://rss.example/{sid}"
    user = json.loads((await jobs(conn, sid, "edit"))[0]["request"])["messages"][0]["content"]
    assert f'<primary url="https://rss.example/{sid}">\n{REDDIT_505}\n</primary>' in user
    assert "Первоисточник — пост того, чей это совет, проект или разработка" in user and "не подтверждено" not in user
    assert f"- https://rss.example/{sid}" in user                                    # ссылка — на пост автора


async def test_own_post_text_from_page_when_feed_has_only_start(conn, own):
    sid = await own_post_story(conn, own, "html_list", text="Four ways to control thinking…")
    await edit.enqueue_edits(conn, own, FakeFetcher({f"https://html_list.example/{sid}": PAGE}), NOW)
    user = json.loads((await jobs(conn, sid, "edit"))[0]["request"])["messages"][0]["content"]
    assert "Свёклу варить 40 минут" in user


async def test_retelling_channel_is_not_authors_post(conn, own):
    """Пересказ в Telegram-канале — не слова автора: первоисточника нет (репортёр у темы выключен)."""
    sid = await own_post_story(conn, own, "tg_web")
    assert await edit.enqueue_edits(conn, own, FakeFetcher(), NOW) == 0
    assert (await st(conn, sid))["status"] == "discarded"


async def test_same_fact_as_recent_post_is_marked_already(conn, p):
    """Случаи 581, 692, 700 — три поста об одном за полчаса, в dry_run проверку похожих постов никто не
    делал. Вторая история с тем же фактом идёт владельцу с «не прошло: уже было»; отклонённая и давняя —
    не в счёт."""
    long = {**CLAIM, "quote": "Свёклу варить 40 минут, капусту класть в конце."}
    first = await story(conn, p, title="Борщ 692")
    await written(conn, p, first)
    await checked(conn, first, facts(long))
    await apply_result(conn, (await jobs(conn, first, "edit"))[-1], answer())
    await to_owner(conn, p)
    assert (await fact_of(conn, first))["failed"] == []

    second = await story(conn, p, title="Борщ 581")
    await written(conn, p, second)
    await checked(conn, second, facts(long))
    await apply_result(conn, (await jobs(conn, second, "edit"))[-1], answer())
    await to_owner(conn, p)
    assert (await fact_of(conn, second))["failed"] == [
        f"уже было: история {first} (checked) «Борщ 692» — тот же факт: «Свёклу варить 40 минут, капусту класть в "
        "конце.»"]

    await conn.execute("update stories set status = 'rejected' where id = any($1::bigint[])", [first, second])
    third = await story(conn, p, title="Борщ снова")
    await written(conn, p, third)
    await checked(conn, third, facts(long))
    await apply_result(conn, (await jobs(conn, third, "edit"))[-1], answer())
    await to_owner(conn, p)
    assert (await fact_of(conn, third))["failed"] == []


async def test_owner_revision_passes_soft_cap_not_hard(conn, p):
    """«Исправить» у несрочной истории после потолка несрочного висело до 00:00 UTC: правка и её проверка ставились с
    urgent истории. Теперь они идут, пока не достигнут жёсткий потолок, как срочное."""
    from decimal import Decimal

    from app import worker
    from app.llm.jobs import HardCap
    from app.http import Fetcher as RealFetcher
    from tests.db.test_jobs import FakeAnthropic
    from tests.db.test_stuck import Pool
    sid = await story(conn, p)
    await written(conn, p, sid)
    await checked(conn, sid)
    await apply_result(conn, (await jobs(conn, sid, "edit"))[1], answer())
    await to_owner(conn, p)
    assert await edit.instruct(conn, p, sid, "uk", "короче", NOW) is None
    owner_job = (await jobs(conn, sid, "edit"))[-1]
    paid = await conn.fetchval("insert into llm_jobs (kind, model, mode, status, deadline_at, cost_usd, updated_at)"
                               " values ('read', 'claude-sonnet-5-5', 'sync', 'done', $1, 2.0, $1) returning id",
                               datetime.now(timezone.utc))
    client = FakeAnthropic()
    client.sync_reply = answer(uk=POST["uk"].replace(" з фото кожного кроку", ""))
    cap = HardCap(Decimal("3"), urgent_reserve=Decimal("0.75"))
    w = worker.Worker(Pool(conn), RealFetcher(None, {}), None, client, cap=cap, send=lambda text: _noop())
    await w.run_sync(datetime.now(timezone.utc))                             # потолок несрочного: 2.0 + 0.5 ≥ 2.25
    assert (await conn.fetchrow("select status from llm_jobs where id = $1", owner_job["id"]))["status"] == "done"
    await conn.execute("update llm_jobs set cost_usd = 2.6 where id = $1", paid)   # жёсткий: 2.6 + 0.5 ≥ 3
    sent = len(client.created)
    await w.run_sync(datetime.now(timezone.utc))
    assert len(client.created) == sent and (await jobs(conn, sid, "factcheck"))[-1]["status"] == "queued"


async def _noop():
    return None


async def test_blog_retelling_is_not_authors_post(conn, own):
    """Пересказ чужого в блоге (Simon Willison, «Quoting …») — не слова автора совета: первоисточник ищет репортёр
    (здесь он выключен — истории нет). Свой проект в том же блоге («… on My Conference Badge») — первоисточник."""
    retold = await own_post_story(conn, own, "rss", trust="secondary", title="Quoting Terk Terkowitz")
    mine = await own_post_story(conn, own, "rss", trust="secondary", title="Game Boy Color on My Conference Badge")
    assert await edit.enqueue_edits(conn, own, FakeFetcher(), NOW) == 1
    assert (await st(conn, retold))["status"] == "discarded" and await jobs(conn, mine, "edit")


async def test_integration_own_post_only_when_author_speaks_of_himself(conn, tmp_path):
    """Интеграция (author_post_first_person): пост «I’m … building eda-agent» — первоисточник, анонс продукта —
    ищет репортёр (здесь выключен: истории нет)."""
    yaml = DEMO_YAML.replace("modules:\n", "modules:\n  edit: {enabled: true}\n", 1).replace(
        "кухне.\"}", "кухне.\", author_post_first_person: true}")
    p = load_passport(write_topic(tmp_path, yaml), DEFAULTS)
    edit.PASSPORTS[p.slug] = p
    mine = await own_post_story(conn, p, "rss", title="Claude Code drives Altium Designer",
                                text="I’m an electronics design engineer building eda-agent. " + REDDIT_505)
    other = await own_post_story(conn, p, "html_list", title="Altium Designer now works with Claude Code",
                                 text="Altium announced an official connector. " + REDDIT_505.replace("I use", "use"))
    assert await edit.enqueue_edits(conn, p, FakeFetcher(), NOW) == 1
    user = json.loads((await jobs(conn, mine, "edit"))[0]["request"])["messages"][0]["content"]
    assert "Первоисточник — пост того, чей это совет, проект или разработка" in user
    assert (await st(conn, other))["status"] == "discarded"



async def test_dead_primary_at_check_is_passed_to_publisher(conn, p):
    """Первоисточник ответил проверке ссылок 404 — публикатору это передаётся меткой
    primary_wait «статьи не было» (потом 503 или 403-заглушка не «ожила», пост уйдёт только при 2xx). Сервер лежит
    (503) — не мёртвый ответ, метки нет."""
    sids = {}
    for title, fetcher in (("404", FakeFetcher({})), ("503", Down503())):
        sid = sids[title] = await story(conn, p, title=f"Борщ {title}")
        await written(conn, p, sid)
        await checked(conn, sid)
        await apply_result(conn, (await jobs(conn, sid, "edit"))[-1], answer())
        await edit.finish_links(conn, p, fetcher)
    wait = await get_setting(conn, f"primary_wait:{sids['404']}")
    assert wait["gone"] is True and datetime.fromisoformat(wait["since"])
    assert await get_setting(conn, f"primary_wait:{sids['503']}") is None


class Down503:
    async def get(self, url, etag=None, last_modified=None, language=None):
        return FetchResult(503, "", url, None, None, b"", None)

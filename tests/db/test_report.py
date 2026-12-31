"""Репортёр с базой (тема demo с modules.edit и modules.report): вопрос главреда → задание `report` → досье → проверка
цитат по страницам → редактор с досье; «не нашёл», ответ без поиска и упавший репортёр — пост по первоисточнику."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from anthropic.types import Message

from app.llm.jobs import ON_ERROR, apply_result
from app.passport import load_passport, sync_passport
from app.pipeline import edit
from app.pipeline.chief import apply_chief
from tests.db.test_primary import PAGE, FakeFetcher
from tests.db.test_edit import URL, answer, bare_story, jobs, st, story
from tests.demo_topic import DEFAULTS, DEMO_YAML, write_topic

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=timezone.utc)
BENCH = "https://bench.example.org/borsch"
BENCH_PAGE = "<html><body><article><p>Борщ шефа набрал 9 баллов из 10 на слепой дегустации.</p></article></body></html>"
QUESTION = "Борщ шефа вкуснее магазинного?"


@pytest.fixture
def p(tmp_path):
    p = load_passport(write_topic(tmp_path, DEMO_YAML.replace(
        "modules:\n", "modules:\n  edit: {enabled: true}\n  report: {enabled: true}\n  chief: {enabled: true}\n", 1)),
        DEFAULTS)
    edit.PASSPORTS[p.slug] = p
    return p


def dossier(found=True, searches=2, items=None, primary=None) -> Message:
    items = [{"fact": "9 из 10 на дегустации", "who": "Bench", "url": BENCH, "quote": "набрал 9 баллов из 10",
              "rumor": False},
             {"fact": "выдумка", "who": "Bench", "url": BENCH, "quote": "набрал 10 баллов из 10", "rumor": False}
             ] if items is None else items
    text = json.dumps({"answer": "Да: 9 из 10 на слепой дегустации", "found": found, "items": items}
                      | ({"primary": primary} if primary is not None else {}), ensure_ascii=False)
    return Message.model_validate({
        "id": "msg_r", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5",
        "content": [{"type": "text", "text": "Ищу."}]
                   + [{"type": "server_tool_use", "id": f"srvtoolu_{i}", "name": "web_search", "input": {"query": "борщ"}}
                      for i in range(searches)] + [{"type": "text", "text": text}],
        "stop_reason": "end_turn", "stop_sequence": None,
        "usage": {"input_tokens": 1000, "output_tokens": 100,
                  "server_tool_use": {"web_search_requests": searches, "web_fetch_requests": 1}}})


async def asked(conn, p, question=QUESTION) -> int:
    sid = await story(conn, p)
    await conn.execute("update stories set dossier = $2::jsonb where id = $1", sid,
                       json.dumps({"question": question}, ensure_ascii=False))
    return sid


def pages() -> FakeFetcher:
    return FakeFetcher({URL: PAGE, BENCH: BENCH_PAGE})


async def test_question_reporter_then_editor_with_checked_dossier(conn, p):
    sid = await asked(conn, p)
    f = pages()
    assert await edit.enqueue_edits(conn, p, f, NOW) == 0                 # сначала репортёр
    (rj,) = await jobs(conn, sid, "report")
    req = json.loads(rj["request"])
    assert (rj["mode"], rj["model"], req["output_config"]["effort"]) == ("batch", "claude-sonnet-5-5", "high")
    assert f"Вопрос главреда: {QUESTION}" in req["messages"][0]["content"]
    assert "Свёклу варить 40 минут" in req["messages"][0]["content"]       # начало первоисточника
    calls = len(f.calls)
    assert await edit.enqueue_edits(conn, p, f, NOW) == 0 and len(f.calls) == calls   # ждёт, страницы не качает
    assert await jobs(conn, sid, "edit") == []

    await apply_result(conn, rj, dossier())
    d = json.loads((await st(conn, sid))["dossier"])
    assert d["question"] == QUESTION and d["found"] and len(d["items"]) == 2 and "kept" not in d
    assert float((await jobs(conn, sid, "report"))[0]["cost_usd"]) > 0.01   # поиски в цене

    assert await edit.enqueue_edits(conn, p, f, NOW) == 1
    d = json.loads((await st(conn, sid))["dossier"])
    assert [x["quote"] for x in d["kept"]] == ["набрал 9 баллов из 10"]
    assert [(x["quote"], x["why"]) for x in d["dropped"]] == [("набрал 10 баллов из 10", "цитаты нет на странице")]
    (ej,) = await jobs(conn, sid, "edit")
    user = json.loads(ej["request"])["messages"][0]["content"]
    assert f"Досье репортёра. Вопрос читателя: {QUESTION}" in user and f"Ссылка: {BENCH}" in user
    assert "набрал 10 баллов" not in user and "</materials>\n\nСсылки для поста" in user

    await apply_result(conn, ej, answer())                                   # фактчекер видит те же материалы
    (rv,) = await jobs(conn, sid, "factcheck")
    assert f"Ссылка: {BENCH}" in json.loads(rv["request"])["messages"][0]["content"]


async def test_not_found_writes_from_primary(conn, p):
    sid = await asked(conn, p)
    await edit.enqueue_edits(conn, p, pages(), NOW)
    (rj,) = await jobs(conn, sid, "report")
    await apply_result(conn, rj, dossier(found=False))
    assert await edit.enqueue_edits(conn, p, pages(), NOW) == 1
    d = json.loads((await st(conn, sid))["dossier"])
    assert (d["found"], d["items"], d["kept"], d["dropped"]) == (False, [], [], [])
    (ej,) = await jobs(conn, sid, "edit")
    assert "Досье репортёра" not in json.loads(ej["request"])["messages"][0]["content"]


async def test_answer_without_search_is_retried(conn, p):
    sid = await asked(conn, p)
    await edit.enqueue_edits(conn, p, pages(), NOW)
    (rj,) = await jobs(conn, sid, "report")
    await apply_result(conn, rj, dossier(searches=0))
    rj = (await jobs(conn, sid, "report"))[0]
    assert (rj["status"], rj["attempts"]) == ("queued", 1) and "не искал" in rj["error"]
    assert "items" not in json.loads((await st(conn, sid))["dossier"])


async def test_found_without_good_items_is_retried(conn, p):
    """Случай с живого прогона: found=true, один пустой пункт, пустой ответ — это сломанный ответ, а не «не нашёл»."""
    sid = await asked(conn, p)
    await edit.enqueue_edits(conn, p, pages(), NOW)
    (rj,) = await jobs(conn, sid, "report")
    await apply_result(conn, rj, dossier(items=[{"fact": "", "who": "", "url": "", "quote": "", "rumor": False}]))
    rj = (await jobs(conn, sid, "report"))[0]
    assert (rj["status"], rj["attempts"]) == ("queued", 1) and "found без годных пунктов" in rj["error"]


async def test_reporter_error_then_editor_without_dossier(conn, p):
    sid = await asked(conn, p)
    await edit.enqueue_edits(conn, p, pages(), NOW)
    (rj,) = await jobs(conn, sid, "report")
    await conn.execute("update llm_jobs set status = 'error' where id = $1", rj["id"])
    await ON_ERROR["report"](conn, rj, "refusal: cyber")
    assert json.loads((await st(conn, sid))["dossier"])["error"] == "refusal: cyber"
    assert await edit.enqueue_edits(conn, p, pages(), NOW) == 1
    assert len(await jobs(conn, sid, "report")) == 1


async def test_no_question_or_module_off_goes_straight_to_editor(conn, p, tmp_path):
    sid = await story(conn, p)
    assert await edit.enqueue_edits(conn, p, pages(), NOW) == 1 and await jobs(conn, sid, "report") == []
    off = load_passport(write_topic(tmp_path / "off", DEMO_YAML.replace("modules:\n", "modules:\n  edit: {enabled: true}\n",
                                                                         1)), DEFAULTS)
    sid2 = await asked(conn, off)
    assert await edit.enqueue_edits(conn, off, pages(), NOW) == 1 and await jobs(conn, sid2, "report") == []


async def test_late_answer_ignored(conn, p):
    sid = await asked(conn, p)
    await edit.enqueue_edits(conn, p, pages(), NOW)
    (rj,) = await jobs(conn, sid, "report")
    await conn.execute("update stories set status = 'discarded' where id = $1", sid)
    await apply_result(conn, rj, dossier())
    assert "items" not in json.loads((await st(conn, sid))["dossier"])


async def test_chief_research_reaches_dossier(conn, p):
    sid = await story(conn, p)
    await conn.execute("update stories set status = 'collected', post_type = null, on_topic = true where id = $1", sid)
    tid = await sync_passport(conn, p)
    jid = await conn.fetchval("insert into llm_jobs (kind, model, mode, deadline_at, request) values"
                              " ('chief', 'claude-sonnet-5-5', 'batch', now(), '{}') returning id")
    await conn.execute("insert into chief_runs (topic_id, run_key, trigger, story_ids, job_id) values"
                       " ($1, 'slot:x', 'slot', $2, $3)", tid, [sid], jid)
    pick = {"ids": [sid], "post_type": "recipe", "loud": True, "urgent": False, "why": "вкусно", "angle": "угол",
            "primary_needed": "", "research": f"  {QUESTION} "}
    await apply_chief(conn, {"id": jid}, {"picks": [pick], "notable_skipped": []})
    assert await conn.fetchval("select research from chief_picks where story_id = $1", sid) == QUESTION
    assert await edit.take_chief_picks(conn, p, datetime.now(timezone.utc)) == 1
    assert json.loads((await st(conn, sid))["dossier"]) == {"question": QUESTION}
    sid2 = await story(conn, p)                                            # выбор без вопроса — без досье
    await conn.execute("update stories set status = 'collected' where id = $1", sid2)
    await conn.execute("insert into chief_picks (run_id, story_id, sources, post_type, loud, urgent, first_hand, why)"
                       " select id, $1, 1, 'recipe', false, false, true, 'x' from chief_runs where job_id = $2",
                       sid2, jid)
    await edit.take_chief_picks(conn, p, datetime.now(timezone.utc))
    assert (await st(conn, sid2))["dossier"] is None


async def test_urgent_reporter_goes_sync(conn, p):
    sid = await story(conn, p, urgent=True)
    await conn.execute("update stories set dossier = $2::jsonb where id = $1", sid, json.dumps({"question": "?"}))
    await edit.enqueue_edits(conn, p, pages(), NOW)
    (rj,) = await jobs(conn, sid, "report")
    assert rj["mode"] == "sync" and rj["urgent"] and rj["deadline_at"] == NOW + timedelta(minutes=240)


async def test_second_pass_critic_sees_new_dossier(conn, p):
    """Случай с живого прогона: история прошла редактора второй раз (ручной выбор) — критик видит материалы этого
    прохода."""
    sid = await story(conn, p)
    await edit.enqueue_edits(conn, p, pages(), NOW)
    (first,) = await jobs(conn, sid, "edit")
    await conn.execute("update llm_jobs set status = 'done' where id = $1", first["id"])
    await conn.execute("update stories set dossier = $2::jsonb where id = $1", sid, json.dumps({"question": QUESTION}))
    await edit.enqueue_edits(conn, p, pages(), NOW)
    (rj,) = await jobs(conn, sid, "report")
    await apply_result(conn, rj, dossier())
    await edit.enqueue_edits(conn, p, pages(), NOW)
    second = (await jobs(conn, sid, "edit"))[1]
    await apply_result(conn, second, answer())
    (rv,) = await jobs(conn, sid, "factcheck")
    assert f"Ссылка: {BENCH}" in json.loads(rv["request"])["messages"][0]["content"]


DOC = "https://sec.example/s1.htm"
DOC_PAGE = ("<html><body>" + "<p>Prospectus summary.</p>" * 50 + "<table><tr><td>Quarterly Consolidated Statements of "
            "Operations</td></tr><tr><td>Operating income (loss)</td><td>(1,667)</td><td>974</td></tr></table>"
            "<p>we generated operating income of $1.0 billion for the three months ended June 30, 2026</p></body></html>")


def looked(found=False, items=None, look=True) -> Message:
    text = json.dumps({"answer": "В прочитанной части нет", "found": found, "items": items or [],
                       "look_in": [{"url": DOC, "terms": ["operating income", "three months ended June 30, 2026"]}]
                       if look else []}, ensure_ascii=False)
    return Message.model_validate({
        "id": "msg_l", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5",
        "content": [{"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "s1"}},
                    {"type": "text", "text": text}],
        "stop_reason": "end_turn", "stop_sequence": None,
        "usage": {"input_tokens": 1000, "output_tokens": 100, "server_tool_use": {"web_search_requests": 1, "web_fetch_requests": 0}}})


def final(quote="we generated operating income of $1.0 billion for the three months ended June 30, 2026") -> Message:
    text = json.dumps({"answer": "Да, во II квартале операционная прибыль $974 млн", "found": True, "look_in": [],
                       "items": [{"fact": "операционная прибыль", "who": "S-1", "url": DOC, "quote": quote,
                                  "rumor": False}]}, ensure_ascii=False)
    return Message.model_validate({                                         # второй шаг — без инструментов
        "id": "msg_f", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5",
        "content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "stop_sequence": None,
        "usage": {"input_tokens": 1000, "output_tokens": 100}})


async def test_long_document_second_step_by_fragments(conn, p):
    sid = await asked(conn, p)
    f = FakeFetcher({URL: PAGE, DOC: DOC_PAGE})
    await edit.enqueue_edits(conn, p, f, NOW)
    (first,) = await jobs(conn, sid, "report")
    await apply_result(conn, first, looked())
    d = json.loads((await st(conn, sid))["dossier"])
    assert "items" not in d and d["first"]["found"] is False and d["look_in"][0]["url"] == DOC
    assert await edit.enqueue_edits(conn, p, f, NOW) == 0                  # второй шаг репортёра, редактор ждёт
    second = (await jobs(conn, sid, "report"))[1]
    req = json.loads(second["request"])
    assert "tools" not in req and "(1,667) 974" in req["messages"][0]["content"]
    assert await edit.enqueue_edits(conn, p, f, NOW) == 0
    await apply_result(conn, second, final())                               # без поиска — и это нормально
    d = json.loads((await st(conn, sid))["dossier"])
    assert "first" not in d and d["found"] and d["answer"].startswith("Да")
    assert await edit.enqueue_edits(conn, p, f, NOW) == 1
    d = json.loads((await st(conn, sid))["dossier"])
    assert len(d["kept"]) == 1
    (ej,) = await jobs(conn, sid, "edit")
    assert f"Ссылка: {DOC}" in json.loads(ej["request"])["messages"][0]["content"]


async def test_long_document_nothing_matched_keeps_first_answer(conn, p):
    sid = await asked(conn, p)
    f = FakeFetcher({URL: PAGE, DOC: "<html><body><p>Другое</p></body></html>"})
    await edit.enqueue_edits(conn, p, f, NOW)
    (first,) = await jobs(conn, sid, "report")
    await apply_result(conn, first, looked())
    assert await edit.enqueue_edits(conn, p, f, NOW) == 1                  # фрагментов нет — сразу редактор
    d = json.loads((await st(conn, sid))["dossier"])
    assert (d["found"], d["items"], d["fragments"]) == (False, [], []) and "first" not in d
    assert len(await jobs(conn, sid, "report")) == 1


async def test_long_document_second_step_error_keeps_first(conn, p):
    sid = await asked(conn, p)
    f = FakeFetcher({URL: PAGE, DOC: DOC_PAGE, BENCH: BENCH_PAGE})
    await edit.enqueue_edits(conn, p, f, NOW)
    (first,) = await jobs(conn, sid, "report")
    item = {"fact": "9 из 10", "who": "Bench", "url": BENCH, "quote": "набрал 9 баллов из 10", "rumor": False}
    await apply_result(conn, first, looked(found=True, items=[item]))
    await edit.enqueue_edits(conn, p, f, NOW)
    second = (await jobs(conn, sid, "report"))[1]
    await conn.execute("update llm_jobs set status = 'error' where id = $1", second["id"])
    await ON_ERROR["report"](conn, second, "refusal")
    d = json.loads((await st(conn, sid))["dossier"])
    assert "error" not in d and "first" not in d and d["items"] == [item]
    assert await edit.enqueue_edits(conn, p, f, NOW) == 1


# Случай 519: у истории без сырья official/primary первоисточником стала исходящая ссылка агрегатора на
# хост официального источника — музыкальный клип на YouTube. Теперь первоисточник ищет репортёр, код проверяет страницу.
CLIP = "https://chef.example.com/video?v=ndkSzDT0rhY"
FOOTER = "<html><body><footer>Info Presse Kontakt Datenschutz Impressum © 2026 Google LLC</footer></body></html>"
FOUND = {"url": URL, "quote": "Свёклу варить 40 минут"}


def clip_pages() -> FakeFetcher:
    return FakeFetcher({URL: PAGE, BENCH: BENCH_PAGE, CLIP: FOOTER})


async def test_519_primary_found_by_reporter_not_aggregator_link(conn, p):
    sid = await bare_story(conn, p, links=[CLIP])
    f = clip_pages()
    assert await edit.enqueue_edits(conn, p, f, NOW) == 0
    s = await st(conn, sid)
    assert (s["status"], s["primary_url"]) == ("selected", None)            # ссылку агрегатора код не взял
    (rj,) = await jobs(conn, sid, "report")
    user = json.loads(rj["request"])["messages"][0]["content"]
    assert "Вопрос главреда: нет — нужен только первоисточник" in user and "Первоисточник: не найден" in user
    assert "Главред просил: страница borsch на сайте шефа" in user and CLIP in user
    assert json.loads(s["dossier"]) == {"primary_search": "страница borsch на сайте шефа"}
    assert await edit.enqueue_edits(conn, p, f, NOW) == 0 and len(await jobs(conn, sid, "report")) == 1   # ждёт

    await apply_result(conn, rj, dossier(found=False, items=[], primary=FOUND))
    assert await edit.enqueue_edits(conn, p, f, NOW) == 1
    s = await st(conn, sid)
    assert s["primary_url"] == URL and json.loads(s["dossier"])["primary_check"] == {"url": URL}
    (ej,) = await jobs(conn, sid, "edit")
    user = json.loads(ej["request"])["messages"][0]["content"]
    assert f'<primary url="{URL}">' in user and "Первоисточник нашёл репортёр" in user
    assert user.endswith(f"первая — первоисточник:\n- {URL}")               # в пост — только прочитанное


async def test_519_reporter_answers_with_clip_or_nothing_story_dropped(conn, p):
    for primary, why in (({"url": CLIP, "quote": "Info Presse"}, "на странице нет статьи"),
                         ({"url": "", "quote": ""}, "репортёр не нашёл первоисточник"),
                         ({**FOUND, "quote": "Свёклу варить 10 минут"}, "цитаты репортёра на странице нет")):
        sid = await bare_story(conn, p, links=[CLIP])
        await edit.enqueue_edits(conn, p, clip_pages(), NOW)
        await apply_result(conn, (await jobs(conn, sid, "report"))[0], dossier(found=False, items=[], primary=primary))
        assert await edit.enqueue_edits(conn, p, clip_pages(), NOW) == 0
        s = await st(conn, sid)
        assert s["status"] == "discarded" and why in s["reason"] and "нет первоисточника" in s["reason"]
        assert await jobs(conn, sid, "edit") == []


async def test_primary_search_and_question_in_one_reporter_job(conn, p):
    sid = await bare_story(conn, p, links=[CLIP])
    await conn.execute("update stories set dossier = $2::jsonb where id = $1", sid,
                       json.dumps({"question": QUESTION}, ensure_ascii=False))
    f = clip_pages()
    assert await edit.enqueue_edits(conn, p, f, NOW) == 0
    (rj,) = await jobs(conn, sid, "report")
    user = json.loads(rj["request"])["messages"][0]["content"]
    assert f"Вопрос главреда: {QUESTION}" in user and "Первоисточника в материалах нет" in user
    await apply_result(conn, rj, dossier(primary=FOUND))
    assert await edit.enqueue_edits(conn, p, f, NOW) == 1
    assert len(await jobs(conn, sid, "report")) == 1
    user = json.loads((await jobs(conn, sid, "edit"))[0]["request"])["messages"][0]["content"]
    assert f"Ссылка: {BENCH}" in user and user.endswith(f"- {URL}\n- {BENCH}")


async def test_reporter_error_during_primary_search_drops_story(conn, p):
    sid = await bare_story(conn, p, links=[CLIP])
    await edit.enqueue_edits(conn, p, clip_pages(), NOW)
    (rj,) = await jobs(conn, sid, "report")
    await conn.execute("update llm_jobs set status = 'error' where id = $1", rj["id"])
    await ON_ERROR["report"](conn, rj, "refusal: cyber")
    assert await edit.enqueue_edits(conn, p, clip_pages(), NOW) == 0
    s = await st(conn, sid)
    assert s["status"] == "discarded" and "репортёр не ответил (refusal: cyber)" in s["reason"]

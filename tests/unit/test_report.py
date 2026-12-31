"""Репортёр без базы: поле research главреда, запрос и схема досье, разбор ответа, проверка цитат по страницам,
блок досье в материалах редактора, строка в карточке владельца."""
import asyncio
import json
from datetime import date
from pathlib import Path

from app.bot.cards import report_line
from app.llm.prompts import report_params
from app.llm.schemas import chief_schema, report_schema
from app.passport import load_passport
from app.pipeline import report
from app.pipeline import check
from app.pipeline.edit import materials
from tests.db.test_primary import FakeFetcher
from tests.demo_topic import DEFAULTS, DEMO_DIR

P = load_passport(DEMO_DIR, DEFAULTS)
URL = "https://chef.example.com/borsch"
BENCH = "https://bench.example.org/borsch"
PAGE = ("<html><body><article><h1>Тест борщей</h1><p>" + "Вода. " * 300 + "Борщ шефа набрал 9 баллов из 10 на слепой "
        "дегустации. " + "Ещё вода. " * 300 + "</p></article></body></html>")


def item(url=BENCH, quote="Борщ шефа набрал 9 баллов из 10", **kw) -> dict:
    return {"fact": "9 из 10 на дегустации", "who": "Bench", "url": url, "quote": quote, "rumor": False, **kw}


def test_chief_has_research_and_dossier_schema():
    pick = chief_schema(["recipe"])["properties"]["picks"]["items"]
    assert "research" in pick["required"]
    s = report_schema()
    assert s["required"] == ["answer", "found", "items", "look_in", "primary"]
    assert s["properties"]["primary"]["required"] == ["url", "quote"]
    assert s["properties"]["look_in"]["items"]["required"] == ["url", "terms"]
    assert s["properties"]["items"]["items"]["required"] == ["fact", "who", "url", "quote", "rumor"]


def test_report_params_tools_direct_and_question():
    req = report_params(P, "recipe", "Борщ шефа вкуснее магазинного?", "МАТЕРИАЛЫ", today=date(2026, 10, 27))
    assert (req["model"], req["output_config"]["effort"]) == ("claude-sonnet-5-5", "high")
    assert req["output_config"]["format"]["schema"] == report_schema()
    tools = {t["name"]: t for t in req["tools"]}
    assert set(tools) == {"web_search", "web_fetch"}
    assert all(t["allowed_callers"] == ["direct"] for t in tools.values())     # без dynamic filtering
    assert tools["web_fetch"]["max_content_tokens"] == 30_000
    user = req["messages"][0]["content"]
    assert "Вопрос главреда: Борщ шефа вкуснее магазинного?" in user and "Сегодня: 2026-10-27" in user
    assert user.endswith("МАТЕРИАЛЫ")
    system = req["system"][0]["text"]
    assert system.startswith("Ты — репортёр") and "Первый шаг — всегда поиск" in system
    assert "одной таблице одного измерителя" in system and "Первоисточник важнее пересказа" in system


def test_brief_cuts_primary_and_keeps_links():
    items = [{"source": "Форум", "trust": "idea", "url": "https://forum.example.org/1", "title": "т", "text": "я" * 5000,
              "links": json.dumps(["https://a.example/1"])}]
    m = materials({"id": 5, "title": "Борщ"}, URL, "п" * 9000, items, None, False)
    b = report.brief(m)
    assert b.startswith("История #5: Борщ\nПервоисточник: " + URL)
    assert "п" * report.PRIMARY_CHARS in b and "п" * (report.PRIMARY_CHARS + 1) not in b
    assert "я" * 800 in b and "я" * 1000 not in b and "Ссылки в тексте: https://a.example/1" in b
    assert "<materials>" not in b and "</materials>" not in b


def test_items_of_found_false_and_bad_items():
    assert report.items_of({"answer": "нет", "found": False, "items": [item()]}) == []
    out = {"answer": "да", "found": True,
           "items": [item(), item(url="ftp://x"), item(quote="  "), item(quote="я" * 500)] + [item()] * 5}
    got = report.items_of(out)
    assert len(got) == report.ITEMS_MAX and all(x["url"] == BENCH for x in got)


def test_searches_counted():
    assert report.searches({"usage": {"server_tool_use": {"web_search_requests": 2}}}) == 2
    assert report.searches({"usage": {}, "content": [{"type": "server_tool_use", "name": "web_search"},
                                                     {"type": "server_tool_use", "name": "web_fetch"}]}) == 1
    assert report.searches({"usage": {"server_tool_use": None}, "content": [{"type": "text"}]}) == 0


def test_verify_keeps_found_drops_missing_and_down():
    f = FakeFetcher({BENCH: PAGE, "https://other.example/x": "<html><body><p>Другое</p></body></html>"})
    kept, dropped = asyncio.run(report.verify(f, [
        item(quote="«Борщ шефа набрал 9 баллов из 10»"),               # кавычки не важны, как у проверки редактора
        item(url="https://other.example/x"), item(url="https://gone.example/x")]))
    assert [k["url"] for k in kept] == [BENCH]
    assert kept[0]["excerpt"].startswith("Вода.") and "9 баллов из 10" in kept[0]["excerpt"]
    assert len(kept[0]["excerpt"]) < 2000
    assert [d["why"] for d in dropped] == ["цитаты нет на странице", "страница не скачалась"]


def test_verify_falls_back_to_page_without_tags():
    """trafilatura не берёт текст вне основной статьи (и сдаётся на огромных страницах) — ищем по всей странице."""
    page = "<html><body><table><tr><td>Operating income</td><td>$974 million</td></tr></table></body></html>"
    kept, _ = asyncio.run(report.verify(FakeFetcher({BENCH: page}), [item(quote="Operating income $974 million")]))
    assert len(kept) == 1


def test_quote_on_page_survives_line_layout():
    """S-1: строки в своих тегах — после снятия тегов «short- term», «billion .»."""
    page = ('<font>we had raised an aggregate of $141.1 billion of capital and had cash of $112.4 billion and short-'
            '</font><font> term investments of $19.3 billion</font><font>.</font>')
    q = "raised an aggregate of $141.1 billion of capital and had cash of $112.4 billion and short-term investments of" \
        " $19.3 billion."
    kept, _ = asyncio.run(report.verify(FakeFetcher({BENCH: page}), [item(quote=q)]))
    assert len(kept) == 1
    assert not report.quote_on_page("raised $141.2 billion", "raised $141.1 billion")
    assert not report.quote_on_page("| Compute | 433 | 2,522 |", "Compute 433 2,522")   # строка таблицы — не цитата


def test_dossier_block_inside_materials_and_quote_check_sees_it():
    m = materials({"id": 5, "title": "Борщ"}, URL, "Свёклу варить 40 минут", [], None, False)
    kept = [{**item(), "excerpt": "Вода. Борщ шефа набрал 9 баллов из 10 на слепой дегустации."}]
    out = report.with_dossier(m, "Вкуснее магазинного?", kept)
    assert out.endswith("\n</materials>") and out.count("</materials>") == 1
    assert "Досье репортёра. Вопрос читателя: Вкуснее магазинного?" in out
    assert "[досье репортёра] Bench (доверие: найдено репортёром, цитата проверена кодом)" in out
    claims = [{"claim": "9 из 10", "status": "confirmed", "url": BENCH, "quote": "на слепой дегустации"},
              {"claim": "40 минут", "status": "confirmed", "url": URL, "quote": "Свёклу варить 40 минут"}]
    assert all(c["code_ok"] for c in check.verified({"claims": claims}, out)["claims"])   # цитата досье — по адресу
    assert report.with_dossier(m, "Вопрос", []) == m                      # не нашёл — материалы как есть
    assert "(доверие: слух)" in report.with_dossier(m, "В", [{**kept[0], "rumor": True}])


def test_card_report_line():
    def line(**d):
        return report_line({"dossier": json.dumps(d)})
    assert report_line({"dossier": None}) is None and line(question="") is None
    q = "Репортёр: "
    assert line(question="Вкуснее?", answer="Да, 9 из 10", items=[item(), item()], kept=[item()], dropped=[item()]) \
        == q + "Да, 9 из 10 (цитат подтверждено 1 из 2)"
    assert line(question="Вкуснее?", answer="Нет", items=[], kept=[], dropped=[]) == q + "интересного не нашёл"
    assert line(question="Вкуснее?", items=[item()], kept=[], dropped=[item()]) \
        == q + "интересного не нашёл (не подтвердились цитаты: 1)"
    assert line(question="Вкуснее?", error="refusal") == q + "не сработал, пост — по первоисточнику"
    assert line(question="<b>?</b>") == "Репортёр: не запускался"


def test_report_module_off_by_default_and_model_from_defaults():
    assert not P.enabled("report") and P.models["report"] == {"model": "claude-sonnet-5-5", "effort": "high"}


def test_llm_mode_switch(tmp_path):
    from tests.demo_topic import DEMO_YAML, write_topic
    assert (P.llm_mode(False), P.llm_mode(True)) == ("batch", "sync")
    off = load_passport(write_topic(tmp_path, DEMO_YAML.replace("modules:\n", "modules:\n  batch: {enabled: false}\n",
                                                                1)), DEFAULTS)
    assert (off.llm_mode(False), off.llm_mode(True)) == ("sync", "sync")
    ai = load_passport(Path(__file__).resolve().parents[2] / "topics" / "ai", DEFAULTS)
    assert ai.llm_mode(False) == "batch"                                    # Batch возвращён перед live


def test_fragments_best_spans_by_distinct_terms():
    """S-1: «operating income» встречается сотни раз — выше куски, где рядом и период, и таблица."""
    doc = ("Our operating income grew. " + "filler " * 400 + "Quarterly Consolidated Statements of Operations Three "
           "Months Ended June 30, 2026 Operating income (loss) (1,667) 974 " + "filler " * 400
           + "operating income again. " + "filler " * 400)
    got = report.fragments(doc, ["Operating income (loss)", "Three Months Ended", "June 30, 2026", "Quarterly"])
    assert "(1,667) 974" in got[0] or any("(1,667) 974" in g for g in got)
    assert len(got) <= report.FRAGMENTS_MAX and all(len(g) <= report.FRAG_BEFORE + report.FRAG_AFTER for g in got)
    assert report.fragments(doc, ["нет такого"]) == [] and report.fragments(doc, []) == []
    text = " ".join(f"w{i}" for i in range(20_000))                       # совпадений больше, чем кусков
    many = report.fragments(text, ["w1"])
    starts = [text.find(m) for m in many]
    assert len(many) == report.FRAGMENTS_MAX and starts == sorted(starts)
    assert all(a + len(m) <= b for a, m, b in zip(starts, many, starts[1:]))   # без перекрытий, по порядку


def test_fragments_rare_heading_beats_frequent_words():
    """По счёту «сколько разных слов» побеждал связный текст, где часто встречаются «operating
    income» и «June 30, 2026», а квартальная таблица (строка 974 — в 1 600 знаках под заголовком) не попадала."""
    prose = "We discuss operating income and the three months ended June 30, 2026 and compute. " * 3
    doc = ((prose + "filler " * 400) * 12 + "Quarterly Results of Operations The following table sets forth "
           + "Revenue $ 376 $ 787 " * 70 + "Operating income (loss) (935) (1,200) (1,667) 974 " + "filler " * 400)
    got = report.fragments(doc, ["Quarterly Results of Operations", "operating income", "June 30, 2026", "compute"])
    assert any("(1,667) 974" in g for g in got)


def test_looks_of_cleans_and_caps():
    out = {"look_in": [{"url": "https://sec.example/s1.htm", "terms": [" operating  income ", "", "x" * 200] + ["t"] * 20},
                       {"url": "ftp://x", "terms": ["a"]}, {"url": "https://b.example", "terms": []},
                       {"url": "https://c.example", "terms": ["c"]}, {"url": "https://d.example", "terms": ["d"]}]}
    looks = report.looks_of(out)
    assert [x["url"] for x in looks] == ["https://sec.example/s1.htm", "https://c.example"]
    assert looks[0]["terms"][0] == "operating income" and len(looks[0]["terms"]) == report.TERMS_MAX
    assert report.looks_of({}) == []


def test_followup_without_tools():
    frags = [{"url": BENCH, "text": "Operating income (loss) (1,667) 974"}]
    follow = report.followup_text({"answer": "нет", "found": False, "items": []}, frags)
    req = report_params(P, "recipe", "В плюсе?", "М", today=date(2026, 10, 28), followup=follow)
    assert "tools" not in req and f'<fragment url="{BENCH}">' in req["messages"][0]["content"]
    assert "Твой прошлый ответ" in req["messages"][0]["content"] and "look_in пустой" in follow
    assert "tools" in report_params(P, "recipe", "В плюсе?", "М", today=date(2026, 10, 28))

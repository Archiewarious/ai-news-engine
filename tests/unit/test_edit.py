"""Текст поста без базы: схемы ответов, запросы автора, читателей и фактчекера, разбор ответов, технические проверки."""
import json
from datetime import date
from pathlib import Path

from app.llm.prompts import author_params, factcheck_params, reader_params
from app.llm.schemas import FACTCHECK_SCHEMA, author_schema, reader_schema
from app.passport import load_passport
from app.pipeline import check
from app.pipeline.checks import date_words, tech_issues
from app.pipeline.edit import answer_errors, materials, quote_found
from tests.demo_topic import DEFAULTS, DEMO_DIR, write_topic

ROOT = Path(__file__).resolve().parents[2]
P = load_passport(DEMO_DIR, DEFAULTS)
URL = "https://chef.example.com/borsch"
TEXT = (f"<b>🍲 Борщ за 40 хвилин без зайвого посуду</b>\n\nКухар варить буряк окремо, тому колір лишається "
        f"яскравим. Повний рецепт — <a href=\"{URL}\">на сайті кухаря</a>.\n\n@demo_uk")


def test_schemas():
    s = author_schema(["uk", "en"])
    assert s["required"] == ["skip", "posts", "card"] and s["additionalProperties"] is False
    assert s["properties"]["posts"]["required"] == ["uk", "en"]
    assert FACTCHECK_SCHEMA["required"] == ["claims", "mismatch"]
    assert FACTCHECK_SCHEMA["properties"]["claims"]["items"]["properties"]["status"]["enum"] == [
        "confirmed", "explanation", "unconfirmed", "rumor"]
    r = reader_schema(["uk", "en"])
    assert r["required"] == ["uk", "en"] and r["properties"]["uk"]["required"] == ["retell", "stumbles"]


def test_author_params_first_and_revision(tmp_path):
    topic = write_topic(tmp_path)
    (topic / "prompts" / "channel.md").write_text("# Канал\n\nДемо-кухня.", encoding="utf-8")
    (topic / "prompts" / "samples.md").write_text("# Образцы\n\n<example>пост</example>", encoding="utf-8")
    p = load_passport(topic, DEFAULTS)
    mat = "<materials>\nИстория #5: Борщ\n</materials>"
    req = author_params(p, "recipe", mat, date(2026, 10, 26))
    assert req["model"] == "claude-opus-5-6" and req["output_config"]["effort"] == "high"
    assert req["output_config"]["format"]["schema"] == author_schema(["uk", "en"])
    assert not {"temperature", "top_p", "top_k"} & req.keys()
    system = [b["text"] for b in req["system"]]
    assert system[0].startswith("Ты — журналист") and system[1].startswith("# Канал") and system[2].startswith(
        "# Образцы")
    assert all(b.get("cache_control") for b in req["system"][1:])
    user = req["messages"][0]["content"]
    assert "Языки: uk, en" in user and mat in user and "Задание главреда" not in user
    assert "Тип поста: recipe — Рецепт: блюдо, ингредиенты, шаги. Длина — около 600 знаков." in user
    assert "Первоисточник опубликован: 2026-10-26" in user and "<previous>" not in user
    prev = {"posts": {"uk": "x", "en": "y"}, "card": None}
    user = author_params(p, "recipe", mat, None, prev, "Читатели: …")["messages"][0]["content"]
    assert "дата неизвестна" in user and json.dumps(prev, ensure_ascii=False) in user and user.endswith("Читатели: …")
    assert [b["text"] for b in author_params(P, "recipe", mat, None)["system"]] == [system[0]]   # без файлов темы


def test_author_gets_chief_brief_and_type():
    """Угол, «зачем» и «опоздало» главреда доходят до автора (угол 692 «когда это пригодится
    на практике» до поста не дошёл), тип — с описанием из шаблона темы и своей длиной."""
    p = load_passport(ROOT / "topics" / "ai", DEFAULTS)
    brief = {"angle": "Что изменилось в лимите размера запроса и когда это пригодится на практике.",
             "why": "Anthropic подняла максимальный размер запроса для Messages API.", "late": False}
    user = author_params(p, "news", "<materials>М</materials>", None, brief=brief)["messages"][0]["content"]
    assert ("Задание главреда:\n- угол: Что изменилось в лимите размера запроса и когда это пригодится на практике.\n"
            "- чем интересно читателю: Anthropic подняла максимальный размер запроса для Messages API.\n"
            "Первоисточник опубликован") in user
    assert "Тип поста: news — Релиз, новая функция, изменение тарифов или лимитов, новая модель. Длина — около 300" \
           " знаков." in user                                    # из паспорта, без подсказки сравнивать с Claude
    assert "формат — из карточки" not in user and "Сравнение с тем" not in user
    tip = author_params(p, "tip", "", None, brief={**brief, "late": True, "why": ""})["messages"][0]["content"]
    assert "Тип поста: tip — Совет, приём, лайфхак инженера. Длина — около 500 знаков." in tip
    assert "- опоздало: о событии говорят больше суток" in tip and "чем интересно читателю" not in tip


def test_check_params():
    req = factcheck_params(P, "<materials>М</materials>", {"uk": TEXT, "en": "post"}, date(2026, 10, 26))
    user = req["messages"][0]["content"]
    assert user.startswith("Первоисточник опубликован: 2026-10-26\n\n<materials>М</materials>")
    assert f'<post lang="uk">\n{TEXT}\n</post>' in user
    assert req["output_config"]["format"]["schema"] == FACTCHECK_SCHEMA and req["model"] == "claude-opus-5-6"
    assert req["system"][0]["text"].startswith("Ты — фактчекер")
    req = reader_params(P, {"uk": TEXT, "en": "post"})
    user = req["messages"][0]["content"]
    assert "<materials>" not in user and "<b>" not in user and "<a href" not in user   # как в ленте, без источника
    assert "на сайті кухаря" in user and req["model"] == "claude-sonnet-5-5" and req["output_config"]["effort"] == "low"
    assert req["output_config"]["format"]["schema"] == reader_schema(["uk", "en"])


def test_pilot_prompts_short_and_channel_rules():
    """Цель автора короткая; правила владельца, которые остались, — в цели, канале и фактчекере, не в коде."""
    author = " ".join((ROOT / "prompts" / "author.md").read_text(encoding="utf-8").split())
    channel = (ROOT / "topics" / "ai" / "prompts" / "channel.md").read_text(encoding="utf-8")
    assert len(author) < 2500 and len(channel) < 600
    assert "на «ты»" in author and "tú" in channel and "ИИ был его инструментом" in author
    assert "в заголовке" in (ROOT / "prompts" / "factcheck.md").read_text(encoding="utf-8")
    p = load_passport(ROOT / "topics" / "ai", DEFAULTS)
    system = "\n".join(b["text"] for b in author_params(p, "news", "", None)["system"])
    assert "Новости ИИ: украинский" in system and system.count("<example>") == 2
    assert p.enabled("edit") and p.enabled("batch")


def test_materials_block():
    s = {"id": 5, "title": "Борщ"}
    items = [{"source": "Форум", "trust": "idea", "url": None, "title": "т", "text": "я" * 5000,
              "links": json.dumps(["https://a.example/1"])}]
    m = materials(s, URL, "Текст страницы", items, "Форум", True)
    assert m.startswith("<materials>\nИстория #5: Борщ") and m.endswith("</materials>")
    assert f'<primary url="{URL}">\nТекст страницы\n</primary>' in m
    assert "не подтверждено" in m and "это его слова" in m and "я" * 2000 in m and "я" * 2001 not in m
    assert "Ссылки в тексте: https://a.example/1" in m


def test_answer_errors():
    good = {"skip": "", "posts": {"uk": "x", "en": "y"}, "card": {}}
    assert answer_errors(P, good) == []
    assert answer_errors(P, {**good, "posts": {"uk": "x", "en": " "}}) == ["нет поста en"]
    assert answer_errors(P, {"skip": "нового тут нет", "posts": {}}) == []          # отказ — постов не нужно
    card = {"kicker": "k", "big": "40 хв", "caption": "c", "sub": "", "source": "s", "bars": []}
    assert answer_errors(P, {**good, "card": {"uk": card, "en": {**card, "big": ""}}}) == [
        "карточка: главное (big) заполнено не на всех языках"]


def test_verified_claims_and_key_phrase():
    """Цитата фактчекера ищется в тексте по адресу утверждения; адреса нет среди источников — где угодно в
    материалах. Для скриншота — подтверждённая цитата первоисточника."""
    bench = "https://bench.example.org/borsch"
    items = [{"source": "Тест", "trust": "secondary", "url": bench, "title": "т",
              "text": "По тесту кухни борщ набрал 9 из 10.", "links": "[]"},
             {"source": "Форум", "trust": "idea", "url": None, "title": "ф", "text": "капусту класть сразу",
              "links": "[]"}]
    mat = materials({"id": 5, "title": "Борщ"}, URL, "Свёклу варить «40 минут», капусту — в конце.", items,
                    None, False)
    out = check.verified({"claims": [
        {"claim": "40 минут", "status": "confirmed", "quote": "свёклу   варить «40 минут»", "url": URL, "why": ""},
        {"claim": "9 из 10", "status": "confirmed", "quote": "борщ набрал 9 из 10", "url": bench + "/", "why": ""},
        {"claim": "сразу", "status": "confirmed", "quote": "капусту класть сразу", "url": URL, "why": ""},
        {"claim": "соль", "status": "confirmed", "quote": "капусту класть сразу", "url": "https://x.example/", "why": ""},
        {"claim": "слух", "status": "rumor", "quote": "капусту класть сразу", "url": "", "why": "форум"},
        {"claim": " ", "status": "confirmed", "quote": "", "url": "", "why": ""}],     # пустая заглушка — отброшена
        "mismatch": ["en: 45 минут"]}, mat)
    assert [c["code_ok"] for c in out["claims"]] == [True, True, False, True, False]
    assert out["mismatch"] == ["en: 45 минут"]
    assert check.key_phrase(out["claims"], URL, "Свёклу варить «40 минут», капусту — в конце.") == \
        "свёклу   варить «40 минут»"
    assert check.key_phrase(out["claims"], URL, "") is None


def test_quote_found_ignores_marks_and_ellipsis():
    mat = "Он сказал: «Это — лучший борщ», а потом добавил соль. Цена — 5 $."
    assert quote_found('это - "лучший борщ"', mat) and quote_found("Он сказал… добавил соль", mat)
    assert not quote_found("лучший суп", mat) and not quote_found("", mat) and not quote_found("…", mat)


def test_quote_with_ellipsis_needs_every_part():   # половина выдумана — цитаты нет
    mat = "Свёклу варить 40 минут отдельно, а капусту класть в самом конце."
    assert quote_found("Свёклу варить 40 минут … капусту класть в самом конце", mat)
    assert not quote_found("Свёклу варить 40 минут … и посолить сахаром", mat)
    assert not quote_found("Варить два часа... капусту класть в самом конце", mat)


def test_quote_found_ignores_invisible_and_icon_chars():
    """Иконка шрифта (Co), мягкий перенос и нулевой пробел (Cf), лигатуры и полноширинные знаки (NFKC) не мешают."""
    mat = "October 28, 2026\ue09a\nWe\u2019ve raised the maxi\u00admum re\u200bquest size: \ufb01les up to \uff11\uff12\uff18 MB"
    assert quote_found("October 28, 2026\nWe’ve raised the maximum request size: files up to 128 MB", mat)
    assert quote_found("2026 We've raised", mat) and not quote_found("2026We've", mat)


RN = "https://platform.claude.com/docs/en/release-notes/overview"


def test_explanation_needs_fact_and_adds_nothing():
    """Факты и объяснения раздельно. 581: «тяжёлые документы проще отправить разом» —
    объяснение из факта о 128 МБ, проходит. 692: «через Amazon Bedrock и Google Cloud это не работает» — источник говорит
    только «on the first-party Claude API», этих сервисов не называет: фраза остаётся неподтверждённой — и как
    unconfirmed фактчекера, и как «объяснение» (имён нет в материалах). Объяснение без опоры в источнике — тоже нет."""
    fact = "We’ve raised the maximum request size for the Messages API and the Token Counting API from 32 MB to 128 MB"
    record = f"Запись от 2026-10-28:\n{fact} on the first-party Claude API."   # первоисточник page_watch
    mat = materials({"id": 692, "title": "Claude Platform release notes: We’ve raised the maximum request size"}, RN,
                    record, [], None, False)
    out = check.verified({"claims": [
        {"claim": "Тяжёлые документы и картинки проще отправить разом", "status": "explanation", "quote": fact,
         "url": RN, "link": "", "why": ""},
        {"claim": "Через Amazon Bedrock и Google Cloud это не работает", "status": "explanation", "quote": fact, "url": RN,
         "link": "", "why": ""},
        {"claim": "Через Amazon Bedrock и Google Cloud это не работает", "status": "unconfirmed", "quote": "", "url": "",
         "link": "", "why": "источник говорит только о first-party Claude API"},
        {"claim": "Так проще работать", "status": "explanation", "quote": "лимит поднят до 1 ГБ", "url": RN,
         "link": "", "why": ""}], "mismatch": []}, mat)
    assert [c["code_ok"] for c in out["claims"]] == [True, False, False, False]
    assert out["claims"][1]["why"] == "в объяснении то, чего нет в материалах: Amazon, Bedrock, Google, Cloud"


def test_581_factcheck_quotes_found():
    """Случай 581: после даты в release notes стоит U+E09A, фактчекер цитирует без неё. Две
    верные цитаты из семи код не находил, и ссылку на первоисточник убирали."""
    data = json.loads((Path(__file__).parent / "fixtures" / "cases" / "factcheck_581.json").read_text("utf-8"))
    assert "October 28, 2026\ue09a\nWe’ve raised" in data["materials"]
    out = check.verified(data["out"], data["materials"])
    assert [c["status"] for c in out["claims"]] == ["confirmed"] * 7
    assert all(c["code_ok"] for c in out["claims"])


def test_tech_issues_only_telegram_limits():
    assert tech_issues(TEXT, URL) == []
    assert tech_issues(TEXT, "https://other.example/") == ["нет ссылки на первоисточник https://other.example/"]
    assert tech_issues("<b>x", None) == ["HTML: не закрыт <b>"]
    assert tech_issues("я" * 1025, None) == ["длина 1025 знаков — подпись к картинке в Telegram не длиннее 1024"]
    long_title = "<b>" + "Очень длинный заголовок " * 10 + "</b>\n\nтекст без эмодзи"
    assert tech_issues(long_title, None) == []                     # стиль и длина заголовка — не дело кода


def test_feedback_lists_readers_and_problems():
    fact = {"readers": {"uk": {"retell": "Кухар варить борщ", "stumbles": "нигде"},
                        "en": {"retell": "A chef", "stumbles": "«fewer pots» — непонятно"}},
            "problems": ["факт «40 минут»: в источнике 30"]}
    text = " ".join(check.feedback(P, fact).split())
    assert "[uk] пересказ: Кухар варить борщ" in text and "[en] споткнулся: «fewer pots» — непонятно" in text
    assert "- факт «40 минут»: в источнике 30" in text and "верни прошлый ответ без изменений" in text
    assert "- замечаний нет" in check.feedback(P, {**fact, "problems": []})


def test_date_words():
    today = date(2026, 10, 27)
    assert [date_words(date(2026, 10, 26), x, today) for x in ("uk", "ru", "es", "en")] == [
        "26 жовтня", "26 октября", "26 de octubre", "October 26"]
    assert [date_words(date(2025, 3, 1), x, today) for x in ("ru", "es", "en")] == [
        "1 марта 2025", "1 de marzo de 2025", "March 1, 2025"]


def test_same_fact_on_snapshot_posts():
    """«Это уже было» на утверждениях фактчекера: 581 повторяет 692 (лимит 128 МБ)
    и 700 (API аналитики) — фактчекеры цитировали одно место release notes. 692 и 700 — разные записи той же страницы,
    496, 547, 564, 704 — ни с кем."""
    from app.pipeline.edit import same_fact
    claims = json.loads((Path(__file__).parent / "fixtures" / "cases" / "claims.json").read_text("utf-8"))
    pairs = {(a, b) for a in claims for b in claims if a != b and a != "_note" != b
             and same_fact(claims[a], claims[b])}
    assert pairs == {("581", "692"), ("692", "581"), ("581", "700"), ("700", "581")}
    assert same_fact(claims["692"], claims["581"]).startswith("We’ve raised the maximum request size")


def test_own_post_on_snapshot():
    """Совет и проект: пост из ленты — первоисточник, только если человек пишет о своём.
    Советы и проекты с форума — посты авторов (свои); из блогов своё только там, где автор в заголовке говорит о себе,
    а «Quoting …», отчёты и прочие пересказы — нет: их первоисточник ищет репортёр."""
    from app.pipeline.edit import own_post
    rows = json.loads((Path(__file__).parent / "fixtures" / "cases" / "own_posts.json")
                      .read_text("utf-8"))["rows"]
    picked = {r["story_id"]: own_post(r) for r in rows if r["post_type"] in ("tip", "showcase")}
    assert picked == {482: True, 496: True, 501: True, 505: True, 657: True, 730: True, 742: True}
    blogs = {r["title"] for r in rows if r["trust"] == "secondary" and own_post(r)}
    assert blogs == {"An arcade game on my conference badge", "Was I wrong about open models?"}
    assert not own_post({"kind": "rss", "trust": "idea", "url": "https://habr.example/1",
                         "title": "[Перевод] Как Codemode меняет работу ИИ‑агентов"})
    assert not own_post({"kind": "tg_web", "trust": "idea", "url": "https://t.me/x/1", "title": "Я сделал бота"})
    pilot = load_passport(ROOT / "topics" / "ai", DEFAULTS).post_types
    assert [n for n, t in pilot.items() if t.author_post_is_primary] == ["tip", "showcase"]
    assert [n for n, t in pilot.items() if t.author_post_first_person] == ["integration"]


def test_integration_by_its_author_is_own_post():
    """Интеграция от человека — пост о своём, если автор в заголовке или первых 300 знаках говорит о себе; анонс
    продукта — нет, его первоисточник ищет репортёр. «I’m an electronics design engineer…
    building eda-agent» — свой пост."""
    from app.pipeline.edit import own_post
    rows = json.loads((Path(__file__).parent / "fixtures" / "cases" / "own_posts.json")
                      .read_text("utf-8"))["rows"]
    eda = next(r for r in rows if r["story_id"] == 571)
    text = ("I’m an electronics design engineer and for the last months I’ve been building eda-agent, an open-source "
            "MCP server with ~600 tools for Altium Designer.")
    assert eda["post_type"] == "integration" and own_post({**eda, "text": text}, first_person=True)
    assert own_post({**eda, "title": "Claude Code drives Altium Designer", "text": text}, first_person=True)
    announcement = {**eda, "title": "Altium Designer now works with Claude Code",
                    "text": "Altium announced an official MCP connector for Claude: " + "boards and parts. " * 20
                            + "Our team built it in a week."}           # «our» — дальше первых 300 знаков
    assert not own_post(announcement, first_person=True) and own_post(announcement)   # совет из Reddit — был бы свой
    assert not own_post({**announcement, "trust": "secondary", "text": "We’re launching the connector"} | {
        "kind": "tg_web"}, first_person=True)


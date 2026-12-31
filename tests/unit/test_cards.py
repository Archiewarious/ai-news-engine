"""Карточка истории для модерации: одно сообщение — пост, сведения под чертой, кнопки, строки решения."""
import json
from datetime import UTC, date, datetime, timedelta

from app.alerts import digest_parts, is_emergency
from app.bot.cards import (CAPTION_MAX, DIVIDER, approved_footers, card_keyboard, card_langs, compose, headline,
                           info_lines, failed_human, is_loud, preview_lang, reasons_keyboard, rejected_footers, report_line, sound)
from app.textutil import visible_len

NOW = datetime(2026, 11, 2, 7, 0, tzinfo=UTC)
POST = "<b>🍲 Борщ за 20 минут</b>\n\nСвёкла, капуста, мясо — и всё.\n\n@borsch_ru"


def passport(**min_loud) -> str:
    """Снимок паспорта с каналами Telegram uk/ru (порог 8, если не задан) и неактивным es и каналом Threads."""
    chans = [{"lang": lang, "platform": "telegram", "active": True, "min_loud_score": min_loud.get(lang, 8)}
             for lang in ("uk", "ru")]
    chans += [{"lang": "es", "platform": "telegram", "active": False, "min_loud_score": 0},
              {"lang": "en", "platform": "threads", "active": True, "min_loud_score": 0}]
    return json.dumps({"channels": chans})


def story(**kw) -> dict:
    fact = {"stage": "done", "readers": {"ru": {"retell": "Повар варит борщ за 20 минут", "stumbles": "нигде"}}}
    return {"id": 7, "topic_name": "Demo <кухня>", "post_type": "recipe", "urgent": False, "score": 8,
            "why": "редкий рецепт", "title": "Borscht in 20 minutes", "primary_url": "https://chef.example.com/a?x=1&y=2",
            "passport": passport(), "fact_card": json.dumps(fact), **kw}


def drafts(**texts) -> list[dict]:
    """drafts(ru="текст", en=None) — None означает «не прошёл проверку»."""
    return [{"lang": lang, "status": "dropped" if html is None else "passed", "telegram_html": html}
            for lang, html in texts.items()]


def test_card_post_first_then_info_under_divider():
    text = compose(POST, info_lines(story(late=True, source_day=date(2026, 10, 27)), "ru"))
    head, _, info = text.partition(DIVIDER)
    assert head.rstrip() == POST                              # пост — ровно как в канале, без правок
    lines = info.strip().splitlines()
    assert lines[0] == "Demo &lt;кухня&gt; · recipe · со звуком · опоздали"
    assert lines[1] == "Читатель понял: Повар варит борщ за 20 минут"   # пересказ на языке карточки
    assert lines[2] == "Почему: редкий рецепт"
    assert lines[3] == 'Первоисточник: <a href="https://chef.example.com/a?x=1&amp;y=2">chef.example.com</a> · 27.10.2026'
    assert len(lines) == 4 and "Borscht" not in text           # заголовок источника не повторяем
    assert info_lines(story(primary_url="https://www.anthropic.com/news/x"))[-1].text.count(">anthropic.com<") == 1


def test_card_info_flags_and_sound():
    assert "срочно" in info_lines(story(urgent=True))[0].text
    assert sound(story()) == "со звуком" and sound(story(score=7)) == "тихо" and sound(story(score=None)) == "тихо"
    assert sound(story(urgent=True)) == "срочно, со звуком"      # звук срочного — как у любой истории
    assert sound(story(score=7, urgent=True)) == "срочно, тихо" and not is_loud(story(score=7, urgent=True))
    assert sound(story(score=7, urgent=True, loud_override=True)) == "срочно, со звуком"
    assert sound(story(score=7, loud_override=True)) == "со звуком" and is_loud(story(score=7, loud_override=True))
    assert sound(story(loud_override=False)) == "тихо" and not is_loud(story(loud_override=False))   # выбор владельца
    assert sound(story(urgent=True, loud_override=False)) == "срочно, тихо"
    assert sound(story(score=7, passport=passport(ru=7))) == "со звуком в RU, в остальных тихо"
    lines = info_lines(story(fact_card=json.dumps({"stage": "done", "failed": ["UK: длина 5000 знаков"]})), "ru")
    assert [x.text for x in lines[1:3]] == ["⚠️ длина поста вне нормы", "Почему: редкий рецепт"]
    assert all("Читатель" not in x.text for x in info_lines(story(fact_card=None), "ru"))   # без проверки
    assert all("Читатель" not in x.text for x in info_lines(story(), "en"))                 # пересказа на EN нет


def test_failed_checks_in_plain_words():
    sample = ["форма «numbers» — как у одного из двух последних постов канала (numbers, qa): выбери другую",
              "UK: длина 700 знаков, потолок 600", "RU: длина 900 знаков, потолок 600",
              "факт «варить 40 минут»: в источнике 30 минут", "версии расходятся: en добавляет цену",
              "карточка RU: числа 12 нет в тексте поста", "фактчекер не ответил (refusal: x)", "что-то новое"]
    text = failed_human(sample)
    assert text == ("похожа по построению на недавний пост; длина поста вне нормы; не подтверждено: «варить 40 минут»; "
                    "версии на языках расходятся; на картинке цифры, которых нет в тексте; "
                    "фактчекер не ответил, факты не проверены; автопроверка нашла замечание")
    assert "numbers" not in text and "потолок" not in text


def test_why_is_chief_reason_even_after_rewrite():
    fact = {"stage": "done", "by_owner": True, "angle": "старый угол редактора"}
    assert any(x.text == "Почему: редкий рецепт" for x in info_lines(story(fact_card=json.dumps(fact))))


def test_card_reporter_one_line():
    d = {"question": "Вкуснее?", "answer": "Да, 9 из 10", "items": [{}, {}], "kept": [{}]}
    assert report_line({"dossier": json.dumps(d)}) == "Репортёр: Да, 9 из 10 (цитат подтверждено 1 из 2)"
    assert report_line({"dossier": None}) is None and report_line({"dossier": json.dumps({"question": ""})}) is None
    lines = [x.text for x in info_lines(story(dossier=json.dumps(d)))]
    assert sum(x.startswith("Репортёр:") for x in lines) == 1


def test_caption_limit_drops_info_by_priority_and_never_cuts_post():
    full = info_lines(story(why="очень интересно " * 12, dossier=json.dumps(
        {"question": "?", "answer": "ответ " * 20, "kept": [{}], "items": [{}]})), "ru")
    core = [x for x in full if x.rank in (0, 2, 3)]                      # тема·звук, пересказ, первоисточник
    core_room = visible_len(compose(POST, core)) - visible_len(POST)
    for room in (400, core_room + 5, core_room - 30, 60, 0):
        post = POST + "я" * (CAPTION_MAX - len(POST) - room)
        text = compose(post, full)
        assert text is not None and visible_len(text) <= CAPTION_MAX and text.startswith(post)   # пост цел
    tight = compose(POST + "я" * (CAPTION_MAX - len(POST) - core_room - 5), full)
    assert "Demo" in tight and "Читатель понял" in tight and "Первоисточник" in tight
    assert "Репортёр" not in tight and "Почему" not in tight             # сначала ушли репортёр и «почему»
    assert DIVIDER not in compose(POST + "я" * (CAPTION_MAX - len(POST)), full)   # места нет — один пост
    assert compose(POST + "я" * CAPTION_MAX, full) is None                          # сам пост не влез — не режем


def test_caption_why_shortened_before_dropped():
    lines = info_lines(story(why="слово " * 40), "ru")
    full = compose(POST, lines, limit=10_000)
    text = compose(POST, lines, limit=visible_len(full) - 40)        # длинное «почему» не влезает, короткое — да
    why = next(x for x in text.splitlines() if x.startswith("Почему"))
    assert why.endswith("…") and len(why) < 90 and "Первоисточник" in text and "Читатель понял" in text


def test_caption_footer_kept_and_fallback():
    footers = approved_footers([("ru", datetime(2026, 11, 2, 7, 0, tzinfo=UTC), True),
                                ("uk", datetime(2026, 11, 2, 7, 0, tzinfo=UTC), True),
                                ("es", datetime(2026, 11, 2, 15, 0, tzinfo=UTC), True),
                                ("en", datetime(2026, 11, 3, 6, 0, tzinfo=UTC), True)], "Europe/Kyiv",
                               NOW - timedelta(hours=3))
    assert footers == ["✅ Одобрено · выйдет (по вашему времени): RU сегодня 09:00; UA сегодня 09:00; ES сегодня 17:00; "
                       "EN завтра 08:00", "✅ Одобрено"]
    soon = approved_footers([("ru", NOW + timedelta(hours=9), True), ("en", NOW + timedelta(minutes=10), False),
                             ("es", NOW + timedelta(days=3), False)], "Europe/Kyiv", NOW)[0]
    assert "RU сегодня 18:00" in soon and "EN сразу, тихо" in soon and "ES 05.11 09:00, тихо" in soon
    text = compose(POST, info_lines(story()), footers)
    assert text.endswith(footers[0]) and "Demo" in text
    nearly_full = POST + "я" * (CAPTION_MAX - len(POST) - 40)
    assert compose(nearly_full, info_lines(story()), footers).endswith("\n\n✅ Одобрено")   # длинная строка не влезла
    assert compose(POST + "я" * (CAPTION_MAX - len(POST) - 5), [], footers) is None       # даже короткая — нет
    assert rejected_footers("скучно <зевота>")[0] == "❌ Отклонено: скучно &lt;зевота&gt;"
    assert approved_footers([], "Europe/Kyiv", NOW) == ["✅ Одобрено"]


def test_text_card_limit_is_message_size():
    long = POST + "я" * 3000
    assert compose(long, info_lines(story())) is None and "Demo" in compose(long, info_lines(story()), limit=4096)


def test_card_languages_owner_first_dropped_skipped():
    ds = drafts(en="x", es=None, uk="y", ru="z")
    assert card_langs(ds, ("ru", "uk")) == ["ru", "uk", "en"] and preview_lang(ds, ("ru", "uk")) == "ru"
    assert preview_lang(drafts(ru=None, uk="x"), ("ru", "uk")) == "uk" and preview_lang([], ("ru",)) is None
    assert card_langs([{"lang": "ru", "status": "passed", "telegram_html": ""}], ("ru",)) == []


def test_card_keyboard_actions_and_languages():
    kb = card_keyboard(7, "ru", ["ru", "uk", "es", "en"])
    assert [[b.text for b in row] for row in kb.inline_keyboard] == [
        ["✅ Публиковать", "✏️ Исправить", "❌ Отказаться"], ["• RU", "UA", "ES", "EN"]]
    assert [[b.callback_data for b in row] for row in kb.inline_keyboard] == [
        ["ap:7:ru", "ed:7:ru", "rj:7:ru"], ["lg:7:ru", "lg:7:uk", "lg:7:es", "lg:7:en"]]
    assert len(card_keyboard(7, "ru", ["ru"]).inline_keyboard) == 1             # один язык — переключать нечего
    quiet = card_keyboard(7, "uk", ["ru", "uk"], loud=False).inline_keyboard[-1][0]
    assert (quiet.text, quiet.callback_data) == ("🔕 Тихо", "sd:7:uk")
    assert card_keyboard(7, "uk", ["ru", "uk"], loud=True).inline_keyboard[-1][0].text == "🔔 Со звуком"
    assert len(card_keyboard(7, "uk", ["ru", "uk"]).inline_keyboard) == 2       # loud=None: без переключателя
    reasons = reasons_keyboard(7, "uk")
    assert [b.text for row in reasons.inline_keyboard for b in row] == [
        "Скучно", "Ошибка факта", "Не наша тема", "Уже было", "✍️ Своими словами", "← Назад"]
    assert reasons.inline_keyboard[0][0].callback_data == "rr:7:boring:uk"
    assert all(len(b.callback_data) <= 64 for row in reasons.inline_keyboard for b in row)


def test_headline_first_line_without_markup():
    assert headline("<b>🌍 Genie 4 &amp; мир</b>\n\nТекст") == "🌍 Genie 4 & мир"
    assert headline("<b>" + "слово " * 30 + "</b>").endswith("…") and headline("") == ""


def test_digest_groups_repeats_and_splits_without_losing():
    [(text, ids)] = digest_parts([(1, "a", "Источник A упал"), (2, "b", "Паспорт"), (3, "a", "Источник A упал снова")],
                                 "Сводка (2):")
    assert text.startswith("Сводка (2):") and "• Источник A упал снова (×2)" in text and ids == [1, 3, 2]
    assert "• Паспорт" in text and "(×" not in text.split("• Паспорт")[1]
    parts = digest_parts([(i, str(i), "алерт " * 30) for i in range(60)], "Сводка (60):")
    assert len(parts) > 1 and all(len(t) <= 4000 for t, _ in parts)
    assert sorted(i for _, ids in parts for i in ids) == list(range(60)) and "… и ещё" not in "".join(t for t, _ in parts)
    assert parts[0][0].startswith("Сводка") and not parts[1][0].startswith("Сводка")
    assert all(f"• {'алерт ' * 30}".strip() in t for t, ids in parts for _ in ids)
    [(long, _)] = digest_parts([(1, "k", "я" * 5000)])
    assert len(long) == 4000 and long.endswith("…") and digest_parts([]) == []


def test_emergency_keys():
    for key in ("budget100:2026-11", "worker_heartbeat", "pub_failed:5", "pub_unknown:1", "llm_api_account:401",
                "hardcap:сутки:2026-10-30", "must_not_miss:3:empty"):
        assert is_emergency(key)
    for key in ("budget80:2026-11", "stuck:stories:written", "source:3:x", "passport:ai", "llm_job:9",
                "urgent_over_limit:4", "not_out:7"):
        assert not is_emergency(key)

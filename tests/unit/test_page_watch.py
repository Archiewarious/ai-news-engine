"""Наблюдатель страниц page_watch без базы: нормализация, что нового на странице, сетевая часть collect.

Фикстуры вымышлены, но повторяют разметку настоящих страниц: справка с меню и оглавлением, цены с таблицей, release
notes. Тела скриптов — метка `cwTrimmedScript`: она не должна попасть в текст.
"""
import json
from datetime import date
from pathlib import Path

import httpx
import pytest

from app.collectors import COLLECTORS
from app.collectors.page_watch import (NEWS_MAX, TITLE_CHARS, Change, canon_text, collect, edit_fragments, entry_date,
                                      news_text, news_title, normalize_page, page_changes, page_news, save_snapshot,
                                      words_changed)
from app.http import Fetcher

FIX = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


def page(*lines: str) -> str:
    body = "".join(f"<p>{line}</p>" for line in lines)
    return f"<html><body><nav><a href='/'>Home</a></nav><main>{body}</main></body></html>"


# --- normalize_page ----------------------------------------------------------------------------------

def test_relative_update_time_does_not_change_text():
    a = normalize_page(page("Plans", "Updated 5 minutes ago", "Pro costs $20"), "main")
    b = normalize_page(page("Plans", "Updated 2 hours ago", "Pro costs $20"), "main")
    assert a == b == "Plans\nPro costs $20"


@pytest.mark.parametrize("line", [
    "Updated 5 minutes ago", "updated 1 hour ago", "Last updated 3 days ago", "Updated about 2 hours ago",
    "Updated over a week ago", "Updated an hour ago", "Updated yesterday", "Updated this week", "Updated just now",
    "Edited 10 minutes ago", "5 minutes ago", "an hour ago",
])
def test_builtin_volatile_lines_removed(line):
    assert normalize_page(page("Plans", line), "main") == "Plans"


def test_volatile_phrase_removed_inside_line_and_ordinary_ago_kept():
    text = normalize_page(page("Release notes · Updated 3 days ago", "Two years ago we launched Pro"), "main")
    assert text == "Release notes ·\nTwo years ago we launched Pro"


def test_config_volatile_drops_matching_lines():
    html = page("Latest news: something", "Plans", "Visitors today: 1234")
    assert normalize_page(html, "main", volatile=[r"^Latest news", r"Visitors today"]) == "Plans"


def test_selector_takes_only_matches_without_scripts_and_menus():
    html = ("<html><body><nav>Menu</nav><div class='x'>One<script>var s = 1;</script><style>p{}</style>"
            "<nav>Inner menu</nav></div><div class='x'>Two</div><footer>Footer</footer></body></html>")
    assert normalize_page(html, "div.x") == "One\nTwo"


def test_selector_without_matches_gives_empty_text():
    assert normalize_page(page("Plans"), "article.missing") == ""


@pytest.mark.parametrize("html", ["", "   ", '<?xml version="1.0" encoding="utf-8"?>', "<!-- only comment -->"])
def test_empty_or_declaration_only_body_gives_empty_text(html):
    assert normalize_page(html, "main") == "" == normalize_page(html)


def test_exclude_removes_blocks_before_extraction_for_selector_and_trafilatura():
    html = "<html><body><main><p>Plans</p><div class='promo'>Buy now!</div><p>Pro costs $20</p></main></body></html>"
    assert normalize_page(html, "main", exclude=[".promo"]) == "Plans\nPro costs $20"
    assert "Buy now" in normalize_page(html, "main")
    long = "<p>" + "Pro plan details are described here. " * 20 + "</p>"
    promo = "<div class='promo'><p>" + "Special offer inside, hurry up. " * 20 + "</p></div>"
    html2 = f"<html><body><article>{long}{promo}{long}</article></body></html>"
    assert "Special offer" in normalize_page(html2, None)
    assert "Special offer" not in normalize_page(html2, None, exclude=[".promo"])


def test_table_cells_are_separated():
    html = "<main><table><tr><th>Plan</th><th>Price</th></tr><tr><td>Pro</td><td>$20</td></tr></table></main>"
    assert normalize_page(html, "main") == "Plan | Price\nPro | $20"


def test_help_center_fixture_main_text_without_menu_and_scripts():
    text = normalize_page(fixture("help_center.html"), None)
    assert len(text) > 1500
    assert "Example Mini 5 launch" in text and "October 7, 2026" in text
    for noise in ("cwTrimmedScript", "How to get support", "All Collections", "On this page", "Privacy Policy",
                  "Updated this week"):
        assert noise not in text


def test_pricing_fixture_by_selector_keeps_prices():
    # trafilatura на странице цен теряет карточки тарифов, поэтому ей нужен селектор (config.selector)
    text = normalize_page(fixture("pricing.html"), "main")
    lines = text.splitlines()
    assert "$17" in lines and "Per month with annual subscription discount ($200 billed up front). " \
                              "$20 if billed monthly." in lines
    assert "cwTrimmedScript" not in text and "{" not in text
    assert "" not in lines and all(line == line.strip() for line in lines)
    assert "Shared folders | No | Yes | Yes | Yes" in lines      # строка таблицы целиком: какое «Yes» к какому тарифу


# --- что нового на странице --------------------------------------------------------------------------

TODAY = date(2026, 10, 29)
RELEASE_NOTES = (FIX / "cases" / "release_notes.txt").read_text(encoding="utf-8")


def test_entry_date_lines():
    assert entry_date("October 29, 2026\ue09a") == date(2026, 10, 29)      # иконка шрифта после даты
    assert entry_date("2026-10-29") == date(2026, 10, 29) and entry_date("Sept 3, 2026") == date(2026, 9, 3)
    assert entry_date("October 2026") is None and entry_date("We launched it on October 29, 2026.") is None


def test_changes_are_added_lines_with_entry_date_without_context():
    old = "Notes\nOctober 20, 2026\nOld news.\nMore old news."
    new = "Notes\nOctober 29, 2026\nFresh news.\nOctober 20, 2026\nOld news.\nMore old news."
    assert page_changes(old, new) == [Change("Fresh news.", date(2026, 10, 29), None)]
    assert page_changes("a\nb", "a") == [] and page_changes("a", "a") == []       # удалённое — не новость


def test_rewording_of_old_entry_is_not_news_and_old_entry_change_is_marked():
    old = ("June 18, 2026\nSDKs now support the new tool version; see the tool’s Compatibility section.\n"
           "October 28, 2026\nLimit raised to 64 MB on the API.")
    new = ("June 18, 2026\nSDKs now support the new tool version; see the tool’s API support section.\n"
           "October 28, 2026\nLimit raised to 128 MB on the API.")
    changes = page_changes(old, new)
    assert [(c.entry, c.was is not None) for c in changes] == [(date(2026, 6, 18), True), (date(2026, 10, 28), True)]
    assert page_news(changes, date(2026, 6, 19)) == changes               # свежая запись: любое изменение — новость
    assert page_news(changes, TODAY) == [Change("Limit raised to 128 MB on the API.", date(2026, 10, 28),
                                                "Limit raised to 64 MB on the API.")]
    wording = page_changes("June 2, 2026\nIt is available to all users.", "June 2, 2026\nIt’s available to all users.")
    assert wording and page_news(wording, TODAY) == []                # формулировка старой записи, числа те же
    later = page_news(changes, date(2026, 11, 30))                       # та же правка лимита месяц спустя
    assert [(c.line, c.old_entry) for c in later] == [("Limit raised to 128 MB on the API.", True)]
    assert news_text(later) == ("Правка записи от 2026-10-28:\nубрано: «64»; добавлено: «128»\n"
                                "стало: Limit raised to 128 MB on the API.\n(было: Limit raised to 64 MB on the API.)")


@pytest.mark.parametrize("old, new", [
    ("October 30, 2026\nClaude Design is in beta for Enterprise plans.",                       # свежая запись
     "October 30, 2026\nClaude Design is generally available for Enterprise plans."),
    ("Plans\nThe Max plan includes Claude Code for all members.",                              # без дат
     "Plans\nThe Max plan includes Claude Code and Cowork for all members."),
    ("Plans\nClaude Design is available on Pro, Max, Team and Enterprise plans.",              # без дат
     "Plans\nClaude Design is available on Free, Pro, Max, Team and Enterprise plans."),
])
def test_any_change_in_fresh_entry_or_undated_page_is_news(old, new):
    """Порог в WORDS_CHANGED слов — только для старой записи: в свежей и на странице без дат любое изменение после
    canon_line — новость, решает фильтр."""
    [c] = page_news(page_changes(old, new), date(2026, 10, 31))
    assert (c.line, c.was, c.old_entry) == (new.splitlines()[1], old.splitlines()[1], False)
    assert max(words_changed(c.was, c.line)) < 3                          # в старой записи было бы правкой формулировки


def test_words_changed_counts_added_and_removed():
    assert words_changed("see the Compatibility section", "see the API support section") == (2, 1)
    assert words_changed("Every plan has usage limits", "Every plan has usage limits.") == (0, 0)


def test_undated_price_change_is_news_with_old_line():
    news = page_news(page_changes("Plans\nPro | $20 | month", "Plans\nPro | $25 | month\nMax | $100 | month"), TODAY)
    assert news_text(news) == ("Новое на странице:\nубрано: «$20»; добавлено: «$25»\nстало: Pro | $25 | month\n"
                               "(было: Pro | $20 | month)\nMax | $100 | month")
    assert news_title("Pricing", news) == "Pricing: убрано «$20»; добавлено «$25»"


def test_news_text_groups_by_entry_and_is_capped():
    news = [Change("a", date(2026, 10, 29), None), Change("b", date(2026, 10, 29), None),
            Change("c", date(2026, 10, 28), None)]
    assert news_text(news) == "Запись от 2026-10-29:\na\nb\n\nЗапись от 2026-10-28:\nc"
    big = news_text([Change("y" * 100, None, None)] * 1000)
    assert len(big) <= NEWS_MAX + 20 and big.endswith("… (обрезано)")


def test_581_link_wording_in_june_entry_is_not_news():
    """Случай 581: в записи от 18 июня «Compatibility section» → «API support section». Раньше это стало новостью, а
    первоисточником — вся страница: о двух верхних записях вышло три поста."""
    old = RELEASE_NOTES.replace("API support section", "Compatibility section")
    changes = page_changes(old, RELEASE_NOTES)
    assert [(c.entry, c.line.endswith("API support section.")) for c in changes] == [(date(2026, 6, 18), True)]
    assert page_news(changes, TODAY) == []


def test_581_new_entry_is_only_its_lines():
    """Новая запись release notes — только её строки и дата, без соседних записей и контекста."""
    lines = RELEASE_NOTES.splitlines()
    start, end = lines.index("October 29, 2026\ue09a"), lines.index("October 28, 2026\ue09a")
    old = "\n".join(lines[:start] + lines[end:])
    news = page_news(page_changes(old, RELEASE_NOTES), TODAY)
    assert [c.line for c in news] == lines[start + 1:end] and {c.entry for c in news} == {TODAY}
    text = news_text(news)
    assert text.startswith("Запись от 2026-10-29:\nWe’ve launched the Usage and Cost API in beta")
    assert "128 MB" not in text and "Private tunnels" not in text


# Случаи с живых страниц (880–894; адреса и соседние записи опущены). Сегодня — 31.10: записи старше 24.10 — «правка
# записи».
TODAY_31 = date(2026, 10, 31)


def news_of(old: str, new: str) -> str:
    return news_text(page_news(page_changes(old, new), TODAY_31))


def test_880_added_phrase_and_limit_in_table_are_changes():
    """880: в абзац добавили «and set workspace limits» (три слова), в таблице лимитов 1,000 → 4,000."""
    old = ("October 20, 2026\nYou can view your organization’s rate limits in the Claude Console, or read the configured"
           " limits programmatically with the Rate Limits API.\nModel | RPM | ITPM | OTPM\n"
           "Claude Opus 5.5 | 1,000 | 450,000 | 90,000")
    new = (old.replace("configured limits", "configured limits and set workspace limits")
           .replace("| 1,000 |", "| 4,000 |"))
    assert news_of(old, new) == (
        "Правка записи от 2026-10-20:\n"
        "добавлено: «and set workspace limits»\n"
        "стало: You can view your organization’s rate limits in the Claude Console, or read the configured limits and set"
        " workspace limits programmatically with the Rate Limits API.\n"
        "(было: You can view your organization’s rate limits in the Claude Console, or read the configured limits"
        " programmatically with the Rate Limits API.)\n"
        "убрано: «1,000»; добавлено: «4,000»\n"
        "стало: Claude Opus 5.5 | 4,000 | 450,000 | 90,000\n(было: Claude Opus 5.5 | 1,000 | 450,000 | 90,000)")


def test_892_split_line_is_change_and_old_line_shown_once():
    """892: «Every plan has usage limits.» и «Most accounts have a limit…» вместо одной строки — изменение, решает
    фильтр; прежняя строка в тексте один раз."""
    old = "Usage limits\nEvery plan has usage limits that reset every five hours, and some plans also have a weekly limit."
    new = ("Usage limits\nEvery plan has usage limits.\nMost accounts have a limit that resets every five hours, and some"
           " plans also have a weekly limit.")
    assert news_of(old, new) == (
        "Новое на странице:\nубрано: «that reset every five hours, and some plans also have a weekly limit»\n"
        "стало: Every plan has usage limits.\n(было: Every plan has usage limits that reset every five hours, and some"
        " plans also have a weekly limit.)\nубрано: «Every plan has usage limits», «reset»; добавлено: «Most accounts"
        " have a limit», «resets»\nстало: Most accounts have a limit that resets every five hours, and some plans also"
        " have a weekly limit.")


ENTERPRISE = ("On Enterprise plans, Claude Design, Claude Slides, and Claude Docs are in beta and off by default until an"
              " owner turns them on. Learn more")
MEMORY = "Memory is on by default for Free, Pro, and Max plans and off by default for Team and Enterprise organizations."


@pytest.mark.parametrize("head, entry", [("June 2, 2026", "Правка записи от 2026-06-02:"),
                                         ("Feature availability", "Новое на странице:")])
def test_887_edit_itself_comes_first_in_title_and_text(head, entry):
    """887:
    из фразы про Enterprise убрано «and off by default until an owner turns them on», фраза о Memory убрана из абзаца.
    Сначала сама правка — главред видит 260 знаков текста, фильтр 800; обе строки в тексте элемента."""
    paragraph = "Memory is available on all plans. {}You can turn it off in settings."
    old = f"{head}\n{ENTERPRISE}\n{paragraph.format(MEMORY + ' ')}"
    new = f"{head}\n{ENTERPRISE.replace(' and off by default until an owner turns them on', '')}\n{paragraph.format('')}"
    news = page_news(page_changes(old, new), TODAY_31)
    text = news_text(news)
    assert text.startswith(f"{entry}\nубрано: «and off by default until an owner turns them on»\nстало: On Enterprise")
    assert "убрано: «and off by default until an owner turns them on»" in text[:260]
    assert f"убрано: «{MEMORY.rstrip('.')}»" in text[:800]
    assert text.endswith(f"стало: Memory is available on all plans. You can turn it off in settings.\n"
                         f"(было: Memory is available on all plans. {MEMORY} You can turn it off in settings.)")
    assert news_title("Feature availability", news) == ("Feature availability: убрано «and off by default until an"
                                                        " owner turns them on»")


def test_edit_fragments_by_words():
    assert edit_fragments("Claude Design is in beta for Enterprise plans.",
                          "Claude Design is generally available for Enterprise plans.") == (["in beta"],
                                                                                            ["generally available"])
    assert edit_fragments("available on Pro, Max, Team and Enterprise plans.",
                          "available on Free, Pro, Max, Team and Enterprise plans.") == ([], ["Free"])
    assert edit_fragments("Opus 5.5 | 1,000 | 450,000", "Opus 5.5 | 4,000 | 450,000") == (["1,000"], ["4,000"])
    assert edit_fragments("It works.", "It works!") == ([], [])                     # только знак — правки слов нет


def test_long_edit_title_is_capped():
    long = " ".join(f"word{i}" for i in range(60))
    title = news_title("Notes", [Change(f"Start {long} end.", None, "Start end.")])
    assert len(title) == len("Notes: ") + TITLE_CHARS and title.endswith("…") and title.startswith("Notes: добавлено «")


@pytest.mark.parametrize("new", [
    "Plans\nPro\u00a0costs $20 per month",                 # 893: неразрывный пробел
    "Plans\nPro costs\u200b $20 per month",                # 894: нулевой пробел
    "Plans \nPro costs $20 per month   \n\n",             # хвостовые пробелы и пустые строки
])
def test_893_894_invisible_spaces_are_not_a_change(new):
    old = "Plans\nPro costs $20 per month"
    assert page_changes(old, new) == [] and canon_text(new) == canon_text(old)


def test_whole_line_removed_is_not_news():
    assert page_changes("Notes\nOctober 1, 2026\nOld entry.\nAnother line.", "Notes\nOctober 1, 2026\nOld entry.") == []


async def test_save_snapshot_requires_transaction():
    class Conn:
        def is_in_transaction(self):
            return False
    with pytest.raises(RuntimeError):
        await save_snapshot(Conn(), {"id": 1}, "text")


# --- collect (сеть) ----------------------------------------------------------------------------------

def make_fetcher(handler) -> Fetcher:
    async def no_sleep(_):
        return None
    return Fetcher(httpx.AsyncClient(transport=httpx.MockTransport(handler)), {}, clock=lambda: 1000.0,
                   sleep=no_sleep)


def source(config=None, etag=None) -> dict:
    # min_chars: 1 — страницы тестов короткие; порог по умолчанию (200) проверяет отдельный тест
    return {"id": 1, "kind": "page_watch", "url": "https://example.com/pricing", "name": "Pricing",
            "config": json.dumps({"min_chars": 1, **(config or {})}), "etag": etag, "last_modified": None}


def test_registered_in_collectors():
    assert COLLECTORS["page_watch"] is collect


async def test_collect_returns_normalized_text_and_no_items():
    html = page("Plans", "Updated 5 minutes ago", "Pro costs $20", "Visitors: 7")
    fetcher = make_fetcher(lambda req: httpx.Response(200, text=html, headers={"ETag": '"v2"'}))
    res = await collect(source({"selector": "main", "volatile": ["^Visitors"]}), fetcher)
    assert res.status == 200 and res.items == [] and res.etag == '"v2"'
    assert res.page_text == "Plans\nPro costs $20"


async def test_collect_empty_text_drops_validators():
    # пусто — сигнал «источник молча сломался»: ETag не запоминаем, иначе следующий опрос получит 304 и не заметит
    fetcher = make_fetcher(lambda req: httpx.Response(200, text=page("Plans"), headers={"ETag": '"v2"'}))
    res = await collect(source({"selector": "article.missing"}), fetcher)
    assert res.page_text == "" and res.items == [] and res.etag is None and res.last_modified is None


@pytest.mark.parametrize("status", [304, 404, 500])
async def test_collect_not_200_gives_no_text(status):
    fetcher = make_fetcher(lambda req: httpx.Response(status, text=""))
    res = await collect(source({"selector": "main"}, etag='"v1"'), fetcher)
    assert res.status == status and res.items == [] and res.page_text is None


async def test_collect_found_is_one_for_text_and_zero_for_empty():
    ok = make_fetcher(lambda req: httpx.Response(200, text=page("Plans")))
    assert (await collect(source({"selector": "main"}), ok)).found == 1
    empty = make_fetcher(lambda req: httpx.Response(200, text=page("Plans")))
    assert (await collect(source({"selector": "article.missing"}), empty)).found == 0
    gone = make_fetcher(lambda req: httpx.Response(304))
    assert (await collect(source({"selector": "main"}), gone)).found == 0


async def test_collect_text_shorter_than_min_chars_is_empty_poll():
    fetcher = make_fetcher(lambda req: httpx.Response(200, text=page("Plans"), headers={"ETag": '"v2"'}))
    res = await collect(source({"selector": "main", "min_chars": 50}), fetcher)
    assert (res.page_text, res.found, res.etag) == ("", 0, None)
    res = await collect(source({"selector": "main", "min_chars": 5}), fetcher)
    assert (res.page_text, res.found) == ("Plans", 1)
    default = source({"selector": "main"})
    default["config"] = json.dumps({"selector": "main"})            # без min_chars: действует порог 200
    assert (await collect(default, fetcher)).page_text == ""


def test_snapshot_tag_for_en_is_unchanged_and_language_changes_it():
    """Язык страниц — из паспорта (http.accept_language, config.accept_language источника). Метка снимка для «en» та
    же, что была в ветке с константой Accept-Language: en, — второго перебазового снимка после деплоя нет."""
    import hashlib
    from app.collectors.page_watch import NORMALIZE_VERSION, _config_tag
    branch = {"selector": "main", "volatile": [], "exclude": [], "min_chars": 200, "accept_language": "en"}
    tag = f"{NORMALIZE_VERSION}:" + hashlib.sha256(json.dumps(branch, sort_keys=True, ensure_ascii=False).encode()
                                                   ).hexdigest()[:8]
    assert _config_tag({"selector": "main"}) == _config_tag({"selector": "main", "accept_language": "en"}) == tag
    assert _config_tag({"selector": "main", "accept_language": "uk"}) != tag


async def test_source_language_goes_to_accept_language():
    seen = []

    def handler(request):
        seen.append(request.headers["Accept-Language"])
        return httpx.Response(200, text=page("Ціни"))
    await collect(source({"accept_language": "uk"}), make_fetcher(handler))
    await collect(source(), make_fetcher(handler))
    assert seen == ["uk", "en"]


import pytest

from app.textutil import canonical_url, detect_lang, numbers_in, phrase_in_text, strip_html, visible_len


@pytest.mark.parametrize("raw,canon", [
    ("https://WWW.Anthropic.com/news/claude/?utm_source=x&ref=y#top", "https://anthropic.com/news/claude?ref=y"),
    ("http://example.com/a/", "https://example.com/a"),
])
def test_canonical_url(raw, canon):
    assert canonical_url(raw) == canon


@pytest.mark.parametrize("text,lang", [
    ("Anthropic додала нові ліміти для плану Max, і це стосується всіх.", "uk"),
    ("Anthropic добавила новые лимиты для плана Max, и это касается всех.", "ru"),
    ("Anthropic añadió nuevos límites al plan Max, y afecta a todos los usuarios.", "es"),
    ("Anthropic added new limits to the Max plan, and it affects everyone.", "en"),
    ("Claude 5", None),                      # слишком коротко/неоднозначно
])
def test_detect_lang(text, lang):
    assert detect_lang(text) == lang


def test_numbers_in_normalizes():
    assert numbers_in("Дали $200 и 1,5 млн токенов, версия 2.1.3, 7 октября") == {"200", "1500000", "2.1.3", "7"}


def test_numbers_in_scales_k_thousand_million():
    assert numbers_in("200K, 200 000, 200 тыс., 200 тисяч, 0.2M") == {"200000"}
    assert numbers_in("1,5 млн і 1.5M") == {"1500000"}
    assert numbers_in("5 MB, 10 min, Claude 4 Max") == {"5", "10", "4"}


def test_strip_html_and_visible_len():
    html = '<b>Новое</b> в <a href="https://x.com/?a=1&amp;b=2">API</a> &amp; SDK'
    assert strip_html(html) == "Новое в API & SDK"
    assert visible_len(html) == len("Новое в API & SDK")


@pytest.mark.parametrize("raw,canon", [
    ("http://example.com:8080/a", "https://example.com:8080/a"),
    ("https://example.com:443/a", "https://example.com/a"),
    ("http://example.com:80/a", "https://example.com/a"),
    ("https://example.com/p?b=2&flag&a=1&utm_medium=x", "https://example.com/p?a=1&b=2&flag"),
])
def test_canonical_url_port_and_query(raw, canon):
    assert canonical_url(raw) == canon


RU_TECH = ("Вышел Claude Code 2.1: MCP-серверы теперь подключаются из GitHub Actions, а Opus 5.5 "
           "запускается через workflow claude-code-action, подробности "
           "https://docs.anthropic.com/en/docs/claude-code/github-actions")
UK_TECH = ("Вийшов Claude Code 2.1: MCP-сервери тепер підключаються з GitHub Actions, а Opus 5.5 "
           "запускається через workflow claude-code-action, деталі "
           "https://docs.anthropic.com/en/docs/claude-code/github-actions")


@pytest.mark.parametrize("text,lang", [
    (RU_TECH, "ru"),                         # ~60% латиницы в названиях и ссылке
    (UK_TECH, "uk"),
    ("Clément released a new tracker for the community, and it is free to use.", "en"),
    ("The Pokémon team shipped an update to the app with new features for players.", "en"),
    ("The meetup moved from Los Angeles to Las Vegas, and the team stayed near Del Mar for a week.", "en"),
])
def test_detect_lang_hard_cases(text, lang):
    assert detect_lang(text) == lang


@pytest.mark.parametrize("text,nums", [
    ("1 000", {"1000"}),
    ("1\u00a0000", {"1000"}),
    ("1\u202f000", {"1000"}),
    ("1,000", {"1000"}),
    ("1.000", {"1000"}),
    ("10 000 000", {"10000000"}),
    ("1,5", {"1.5"}),
    ("0,500", {"0.500"}),
    ("2.1.3", {"2.1.3"}),
    ("09", {"9"}),
    ("в 2025 300 человек", {"2025", "300"}),
])
def test_numbers_in_thousands(text, nums):
    assert numbers_in(text) == nums


def test_visible_len_counts_utf16_units():
    assert visible_len("<b>ок 👍</b>") == 3 + 2


def test_phrase_found_in_page_text():
    assert phrase_in_text("soup costs  $5", "Today SOUP costs\n$5 for everyone")
    assert phrase_in_text("chef’s soup", "the chef's soup")
    assert not phrase_in_text("soup costs $6", "Soup costs $5") and not phrase_in_text("", "x")

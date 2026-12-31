"""Разметка Telegram (`checks.html_problems`): общий код `tech_issues`."""
from app.pipeline.checks import html_problems

URL = "https://chef.example.com/borsch?a=1&b=2"
HREF = "https://chef.example.com/borsch?a=1&amp;b=2"
POST = f'<b>🍲 Борщ за 200 минут</b>\n\nСвёклу варят отдельно.\n\nРецепт — <a href="{HREF}">на сайте повара</a>.'


def problems(html: str) -> list[str]:
    return html_problems(html)[0]


def test_clean_post_and_hrefs_unescaped():
    assert html_problems(POST) == ([], [URL])
    assert html_problems('<a href="https://a.example/">a</a> <a href="https://b.example/">b</a>')[1] == [
        "https://a.example/", "https://b.example/"]


def test_escaped_text_passes():
    assert problems("Цена &lt;$200 &amp; скидка &quot;вкусно&quot; &#8212; &#x2014;") == []


def test_unescaped_text_fails():
    assert problems("Цена <$200") == ["HTML: неэкранированный «<» или «>» в тексте (нужно &lt; / &gt;)"]
    assert problems("2 > 1") == ["HTML: неэкранированный «<» или «>» в тексте (нужно &lt; / &gt;)"]
    assert problems("соль & перец") == ["HTML: неэкранированный «&» (нужно &amp;)"]


def test_raw_ampersand_in_href_fails():
    assert problems(f'<a href="{URL}">рецепт</a>') == ["ссылка: неэкранированный «&» (нужно &amp;)"]


def test_named_entities_only_basic():
    assert problems("соль&nbsp;и перец") == ["HTML: сущность &nbsp; — Telegram её не знает, поставьте сам символ"]
    assert problems("&mdash; да") == ["HTML: сущность &mdash; — Telegram её не знает, поставьте сам символ"]


def test_disallowed_tags_and_attributes_fail():
    assert problems("<script>x</script>") == ["HTML: тег <script> не разрешён (только b, i, a, code, blockquote)"]
    assert problems("<u>подчёркнуто</u>") == ["HTML: тег <u> не разрешён (только b, i, a, code, blockquote)"]
    assert problems("<tg-spoiler>x</tg-spoiler>") == [
        "HTML: тег <tg-spoiler> не разрешён (только b, i, a, code, blockquote)"]
    assert problems('<b class="x">x</b>') == ["HTML: у <b> не бывает атрибутов"]
    assert problems('<a href="https://a.example/" target="_blank">a</a>') == [
        'HTML: у <a> должен быть только href="…"']
    assert problems("<blockquote expandable>x</blockquote>") == []


def test_nested_link_and_tags_in_code_fail():
    assert problems(f'<a href="{HREF}">x <a href="{HREF}">y</a></a>') == ["HTML: <a> внутри <a> не разрешён"]
    assert problems("<code><b>x</b></code>") == ["HTML: внутри <code> теги не разрешены"]
    assert problems("<code>x</code>") == []


def test_unclosed_or_crossed_tags_fail():
    assert problems("<b>жирный") == ["HTML: не закрыт <b>"]
    assert problems("<b><i>x</b></i>") == ["HTML: </b> без пары или теги пересекаются", "HTML: не закрыт <b>"]
    assert problems("</i> x") == ["HTML: </i> без пары или теги пересекаются"]


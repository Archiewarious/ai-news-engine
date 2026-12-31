"""Что код проверяет и правит в тексте поста: технические пределы Telegram (`tech_issues`: разметка, длина
сообщения, ссылка на первоисточник; текст код не оценивает), ссылки поста, подпись канала и дата первоисточника словами.

HTML — по правилам Telegram: теги только b, i, a, code, blockquote, все закрыты и вложены правильно; `<`, `>` и `&`
вне тегов и сущностей — провал, в том числе `&` в адресе ссылки; `<a>` внутри `<a>` и любые теги внутри `<code>` —
провал; именованные сущности — только `&lt; &gt; &amp;
&quot;` (прочие Telegram не понимает), числовые — любые.
"""
import html as htmllib
import re

from app.textutil import canonical_url, visible_len

ALLOWED_TAGS = frozenset({"b", "i", "a", "code", "blockquote"})
NAMED_ENTITIES = frozenset({"lt", "gt", "amp", "quot"})

_TAG = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9-]*)((?:\s+[^<>]*)?)>")
_ENTITY = re.compile(r"&(#[0-9]+|#[xX][0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]*);")
_HREF = re.compile(r'''^\s+href\s*=\s*"([^"]*)"\s*$''')



def split_signature(html: str, signature: str | None) -> tuple[str, bool]:
    """(текст без подписи в конце, подпись была на месте). У канала без подписи — (текст, True)."""
    body = html.rstrip()
    if not signature:
        return body, True
    if body.endswith(signature):
        return body[:-len(signature)].rstrip(), True
    return body, False


def with_signature(html: str, signature: str | None) -> str:
    """Текст поста с подписью канала в конце через пустую строку; подпись, которую написал сам писатель, не
    дублируется."""
    body, _ = split_signature(html, signature)
    return f"{body}\n\n{signature}" if signature else body


# Дата первоисточника в строке со ссылкой: «в анонсе Anthropic, 26 октября»; год — только
# если он не текущий. Месяцы — в родительном падеже (es — с «de», en — «October 26»).
MONTHS = {
    "uk": ("січня", "лютого", "березня", "квітня", "травня", "червня", "липня", "серпня", "вересня", "жовтня",
           "листопада", "грудня"),
    "ru": ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября",
           "декабря"),
    "es": ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre",
           "noviembre", "diciembre"),
    "en": ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December"),
}


def date_words(day, lang: str, today) -> str:
    """Дата словами на языке канала: «26 октября», «26 de octubre», «October 26»; другой год — с годом."""
    month = MONTHS[lang][day.month - 1]
    text = {"es": f"{day.day} de {month}", "en": f"{month} {day.day}"}.get(lang, f"{day.day} {month}")
    if day.year != today.year:
        text += {"es": f" de {day.year}", "en": f", {day.year}"}.get(lang, f" {day.year}")
    return text


def _entities(text: str, where: str) -> list[str]:
    """Неэкранированный `&` и именованные сущности, которых Telegram не знает."""
    out = []
    for m in re.finditer("&", text):
        e = _ENTITY.match(text, m.start())
        if e is None:
            out.append(f"{where}: неэкранированный «&» (нужно &amp;)")
        elif not e.group(1).startswith("#") and e.group(1) not in NAMED_ENTITIES:
            out.append(f"{where}: сущность {e.group(0)} — Telegram её не знает, поставьте сам символ")
    return list(dict.fromkeys(out))


def html_problems(html: str) -> tuple[list[str], list[str]]:
    """(замечания к разметке, адреса href после разбора сущностей)."""
    problems, hrefs, stack = [], [], []
    rest, pos = [], 0
    for m in _TAG.finditer(html):
        rest.append(html[pos:m.start()])
        pos = m.end()
        closing, name, attrs = m.group(1), m.group(2).lower(), m.group(3)
        if "code" in stack and not (closing and name == "code"):
            problems.append("HTML: внутри <code> теги не разрешены")
            continue
        if name not in ALLOWED_TAGS:
            problems.append(f"HTML: тег <{name}> не разрешён (только b, i, a, code, blockquote)")
            continue
        if closing:
            if not stack or stack[-1] != name:
                problems.append(f"HTML: </{name}> без пары или теги пересекаются")
            else:
                stack.pop()
            continue
        if name == "a":
            if "a" in stack:
                problems.append("HTML: <a> внутри <a> не разрешён")
            href = _HREF.match(attrs)
            if href is None:
                problems.append("HTML: у <a> должен быть только href=\"…\"")
            else:
                problems += _entities(href.group(1), "ссылка")
                hrefs.append(htmllib.unescape(href.group(1)))
        elif attrs.strip() and not (name == "blockquote" and attrs.strip() == "expandable"):
            problems.append(f"HTML: у <{name}> не бывает атрибутов")
        stack.append(name)
    rest.append(html[pos:])
    text = "".join(rest)
    if stack:
        problems.append("HTML: не закрыт " + ", ".join(f"<{t}>" for t in stack))
    if "<" in text or ">" in text:
        problems.append("HTML: неэкранированный «<» или «>» в тексте (нужно &lt; / &gt;)")
    problems += _entities(text, "HTML")
    return list(dict.fromkeys(problems)), hrefs


CAPTION_MAX = 1024   # подпись к картинке в Telegram; длиннее — публикатор шлёт текст отдельным сообщением после фото


def tech_issues(html: str, primary_url: str | None) -> list[str]:
    """Технические пределы Telegram для поста (с подписью канала): разметка, подпись к картинке, ссылка на
    первоисточник. Текст код не оценивает."""
    problems, hrefs = html_problems(html)
    if (n := visible_len(html)) > CAPTION_MAX:
        problems.append(f"длина {n} знаков — подпись к картинке в Telegram не длиннее {CAPTION_MAX}")
    if primary_url and canonical_url(primary_url) not in {canonical_url(h) for h in hrefs}:
        problems.append(f"нет ссылки на первоисточник {primary_url}")
    return problems


POST_LINKS_MAX = 3   # ссылок в посте: от одной до трёх, главная — первоисточник
_A_HREF = re.compile(r'<a\s+href\s*=\s*"([^"]*)"\s*>(.*?)</a>', re.S)


def post_links(html: str) -> list[str]:
    """Адреса ссылок поста по порядку, без повторов (сущности в адресе разобраны)."""
    return list(dict.fromkeys(htmllib.unescape(m.group(1)) for m in _A_HREF.finditer(html)))


def link_issues(body: str, allowed: set[str]) -> list[str]:
    """Ссылки поста (без подписи канала): только на прочитанные страницы истории (`allowed` — канонические
    адреса первоисточника и досье репортёра) и не больше POST_LINKS_MAX."""
    hrefs = post_links(body)
    out = [f"ссылка {h} — этой страницы нет среди прочитанных (первоисточник и досье репортёра): убери ссылку, "
           "текст оставь" for h in hrefs if canonical_url(h) not in allowed]
    if len(hrefs) > POST_LINKS_MAX:
        out.append(f"ссылок {len(hrefs)} — нужно от одной до {POST_LINKS_MAX}, главная — первоисточник")
    return out


def drop_links(html: str, bad: set[str]) -> str:
    """Пост без ссылок на адреса из `bad` (канонические): тег <a> убран, текст ссылки остался."""
    return _A_HREF.sub(lambda m: m.group(2) if canonical_url(htmllib.unescape(m.group(1))) in bad else m.group(0),
                       html)

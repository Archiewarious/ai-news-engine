"""Текстовые утилиты: канонический URL, язык по буквам, числа, видимая длина."""
import html as htmllib
import re
import unicodedata
from decimal import Decimal
from urllib.parse import parse_qsl, quote_plus, urlsplit, urlunsplit

_TRACKING = {"fbclid", "gclid"}
_QUOTES = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', " ": " ", " ": " "})


def _norm_phrase(text: str) -> str:
    return " ".join(text.translate(_QUOTES).split()).casefold()


def phrase_in_text(phrase: str, text: str) -> bool:
    """Фраза дословно есть в тексте (без учёта регистра, пробелов и вида кавычек); пустая — нет."""
    p = _norm_phrase(phrase)
    return bool(p) and p in _norm_phrase(text)


_ICON, _INVISIBLE = "Co", frozenset({"Cf", "Cn"})


def comparable(text: str) -> str:
    """Текст для сверки цитаты с источником: NFKC (лигатуры, полноширинные знаки, неразрывные пробелы, «…»), без
    невидимых символов (Cf: мягкий перенос, нулевой пробел, теги Unicode; Cn — неназначенные) и с пробелом вместо
    символа частной области (Co: иконка шрифта — на странице release notes после каждой даты стоит U+E09A, которой
    в цитате модели нет)."""
    return "".join(" " if (cat := unicodedata.category(ch)) == _ICON else "" if cat in _INVISIBLE else ch
                   for ch in unicodedata.normalize("NFKC", text))


def canonical_url(url: str) -> str:
    """https, хост в нижнем регистре и без www., порт — только если не 80/443, без хвостового /,
    фрагмента и меток utm_*/fbclid/gclid; параметры отсортированы по имени, флаг без значения — без «=»."""
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower().removeprefix("www.")
    if parts.port and parts.port not in (80, 443):
        host = f"{host}:{parts.port}"
    query = sorted(((k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                    if not k.lower().startswith("utm_") and k.lower() not in _TRACKING), key=lambda kv: kv[0])
    qs = "&".join(quote_plus(k) + (f"={quote_plus(v)}" if v else "") for k, v in query)
    return urlunsplit(("https", host, parts.path.rstrip("/"), qs, ""))


_UK_ONLY = set("іїєґ")
_RU_ONLY = set("ыэъё")
_ES_ONLY_MARKS = set("ñ¿¡")
_ES_ACCENTS = set("áéíóú")
_ES_WORDS = {"el", "los", "las", "que", "para", "una", "con", "del", "por", "es", "en", "de", "la"}
_EN_WORDS = {"the", "and", "of", "to", "is", "for", "with", "on", "in", "that"}


def detect_lang(text: str) -> str | None:
    """uk/ru/es/en по буквам; меньше 20 букв или смесь признаков uk и ru — None.

    Кириллица — если кириллических букв ≥ 10 и они > 25% всех букв (латинские названия и ссылки
    в русском/украинском посте не перетягивают его в en). Латиница: `ñ¿¡` → es; иначе считаются
    испанские и английские служебные слова: es, если (es ≥ 2 и es > en) или (есть `áéíóú`, es ≥ 1
    и es ≥ en), иначе en — «Clément», «Los Angeles», «Del Mar» в английском тексте не дают es."""
    low = text.lower()
    letters = [ch for ch in low if ch.isalpha()]
    if len(letters) < 20:
        return None
    cyrillic = sum("а" <= ch <= "я" or ch in "ёіїєґ" for ch in letters)
    if cyrillic >= 10 and cyrillic * 4 > len(letters):
        chars = set(letters)
        has_uk, has_ru = bool(chars & _UK_ONLY), bool(chars & _RU_ONLY)
        if has_uk and has_ru:
            return None
        return "uk" if has_uk else "ru"
    chars = set(low)
    if chars & _ES_ONLY_MARKS:
        return "es"
    words = re.findall(r"[a-zñáéíóúü]+", low)
    es = sum(w in _ES_WORDS for w in words)
    en = sum(w in _EN_WORDS for w in words)
    if (es >= 2 and es > en) or (chars & _ES_ACCENTS and es >= 1 and es >= en):
        return "es"
    return "en"


_SPACED_THOUSANDS = re.compile(r"(?<![\d.,])[1-9]\d{0,2}(?:[ \u00a0\u202f]\d{3})+(?!\d)")


def _norm_number(token: str) -> str:
    groups = re.split(r"[.,]", token)
    seps = set(re.findall(r"[.,]", token))
    if (len(seps) == 1 and groups[0][0] != "0" and len(groups[0]) <= 3
            and all(len(g) == 3 for g in groups[1:])):
        return str(int("".join(groups)))                  # 1,000 / 1.000 / 1.000.000 — тысячи
    if not seps:
        return str(int(token))                            # 09 → 9
    return token.replace(",", ".")                        # 1,5 → 1.5; 2.1.3 как есть


def numbers_in(text: str) -> set[str]:
    """Числа текста в нормальной форме: разделители тысяч склеиваются, десятичная запятая → точка,
    ведущие нули у целых отбрасываются.

    Тысячи — группы через пробел (обычный, U+00A0, U+202F), «,» или «.», если первая группа 1–3 цифры
    без ведущего нуля, а все следующие — ровно по 3 цифры и разделитель один: «1 000», «1,000»,
    «1.000» → «1000». Поэтому «1.000» всегда тысяча, а не версия; «1,500» — 1500, а не 1.5. Это
    осознанно: карточка фактов и текст разбираются этой же функцией, одинаковая запись даёт одно
    и то же число. Иначе склейки нет: «1,5» → «1.5», «0,500» → «0.500», «2.1.3» как есть."""
    text = _SPACED_THOUSANDS.sub(lambda m: re.sub(r"\D", "", m.group()), text)
    return {_scaled(_norm_number(m.group(1)), m.group(2) or m.group(3)) for m in _NUMBER.finditer(text)}


# Множители после числа: «200K», «200 тыс.», «1,5 млн», «2M» — чтобы 200K и 200 000 были одним числом.
# Короткие (k, M, bn, mil) — только целым словом: «5 MB», «5 min» не множители; длинные — с любым окончанием.
_SCALES = {"k": 3, "mil": 3, "тыс": 3, "тис": 3, "thousand": 3,
           "m": 6, "mln": 6, "млн": 6, "million": 6, "millón": 6, "millones": 6, "миллион": 6, "мільйон": 6,
           "b": 9, "bn": 9, "млрд": 9, "billion": 9, "миллиард": 9, "мільярд": 9}
_NUMBER = re.compile(r"(\d+(?:[.,]\d+)*)(?:\s?(?:(k|m|b|bn|mln|mil)(?!\w)"
                     r"|(тыс|тис|млн|млрд|thousand|million|billion|millón|millones|миллиард|миллион|мільярд|мільйон)\w*))?",
                     re.I)


def _scaled(number: str, suffix: str | None) -> str:
    """Число с множителем → целое («200K» → «200000», «1.5 млн» → «1500000»); версия «2.1.3» и без множителя —
    как есть."""
    if not suffix or number.count(".") > 1:
        return number
    value = Decimal(number) * 10 ** _SCALES[suffix.lower()]
    return str(int(value)) if value == value.to_integral_value() else format(value.normalize(), "f")


def strip_html(html: str) -> str:
    return htmllib.unescape(re.sub(r"<[^>]*>", "", html))


def visible_len(html: str) -> int:
    """Видимая длина в единицах UTF-16, как считает Telegram: эмодзи вне BMP — 2."""
    return len(strip_html(html).encode("utf-16-le")) // 2

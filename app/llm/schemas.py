"""JSON-схемы ответов Claude (structured outputs, `output_config.format`). Типы постов — из паспорта темы.

Числовые ограничения (minimum/maximum) structured outputs не поддерживают: диапазоны проверяет код.
"""


def select_schema() -> dict:
    """Ответ фильтра: по теме или шум, подсказка «возможно срочное», причина (по-русски). Оценки нет."""
    return {
        "type": "object",
        "properties": {
            "on_topic": {"type": "boolean"},
            "urgent": {"type": "boolean"},
            "why": {"type": "string"},
        },
        "required": ["on_topic", "urgent", "why"],
        "additionalProperties": False,
    }


def chief_schema(post_types: list[str]) -> dict:
    """Ответ главреда: выбранные истории (id склеиваемых историй, тип поста темы, звук, срочность, чем интересно,
    какой первоисточник нужен, вопрос читателя для репортёра) и заметные истории, которые он не взял. Число историй
    ограничивает код."""
    ints = {"type": "array", "items": {"type": "integer"}}
    string = {"type": "string"}
    pick = _object({"ids": ints, "post_type": {"type": "string", "enum": list(post_types)},
                    "loud": {"type": "boolean"}, "urgent": {"type": "boolean"}, "why": string,
                    "angle": string, "primary_needed": string, "research": string})
    skipped = _object({"id": {"type": "integer"}, "why_not": string})
    return _object({"picks": {"type": "array", "items": pick}, "notable_skipped": {"type": "array", "items": skipped}})


def _object(properties: dict) -> dict:
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


_STRINGS = {"type": "array", "items": {"type": "string"}}


def _card_schema(langs: list[str]) -> dict:
    """Тексты картинки-карточки на каждом языке темы (app/postcard.py). Правила — в описаниях полей, а не в промпте
    автора: промпт короткий (tests/unit/test_edit.py). Числа карточки те же, что в посте (`edit.card_issues`)."""
    def text(desc: str) -> dict:
        return {"type": "string", "description": desc}
    bar = _object({"label": text("до 16 знаков"), "value": {"type": "number", "description": "длина полосы, в одних "
                                                            "единицах у всех полос"}, "text": text("подпись значения")})
    lang_card = _object({
        "kicker": text("что это, 2–4 слова, до 40 знаков"),
        "big": text("главное крупно: цифра с единицей или название, до 24 знаков, только то, что есть в посте; "
                    "нет цифры или названия, ради которых стоит смотреть на картинку, — пустая строка на всех языках"),
        "caption": text("одна строка под главным, до 60 знаков, не повторяет заголовок поста"),
        "sub": text("вторая строка мельче, до 100 знаков, или пустая; с полосами не нужна"),
        "source": text("кто это сказал, до 50 знаков; дату ставит код"),
        "bars": {"type": "array", "items": bar, "description": "две-три полосы «было / стало», только если в материалах "
                 "два числа одного измерителя; иначе пустой массив"}})
    return _object({lang: lang_card for lang in langs})


def author_schema(langs: list[str]) -> dict:
    """Ответ автора: `skip` — почему интересного поста не выходит (пустая строка — пост есть), пост и тексты
    картинки-карточки на каждом языке темы."""
    return _object({"skip": {"type": "string"}, "posts": _object({lang: {"type": "string"} for lang in langs}),
                    "card": _card_schema(langs)})


def report_schema() -> dict:
    """Досье репортёра: ответ на вопрос главреда, нашёл ли интересное, 0–4 пункта с адресом, цитатой и тем, кто
    получил данные, `look_in` — где в длинных документах коду искать фрагменты (адрес и слова) и `primary` —
    первоисточник, если его просили найти (адрес и цитата с него; не просили или не нашёл — пустые строки). Число
    пунктов, адресов и слов ограничивает код."""
    string = {"type": "string"}
    item = _object({"fact": string, "who": string, "url": string, "quote": string, "rumor": {"type": "boolean"}})
    look = _object({"url": string, "terms": {"type": "array", "items": string}})
    return _object({"answer": string, "found": {"type": "boolean"}, "items": {"type": "array", "items": item},
                    "look_in": {"type": "array", "items": look}, "primary": _object({"url": string, "quote": string})})


# Фактчекер: утверждения поста с опорой (дословная цитата и адрес источника; цитату подтверждает код), ссылка поста на
# словах утверждения (цитата тогда — со страницы этой ссылки) и расхождения версий на других языках с первой.
# explanation — объяснение автора, что факт значит для читателя: его опора — цитата факта, из которого оно следует.
_CLAIM = _object({"claim": {"type": "string"},
                  "status": {"type": "string", "enum": ["confirmed", "explanation", "unconfirmed", "rumor"]},
                  "quote": {"type": "string"}, "url": {"type": "string"}, "link": {"type": "string"},
                  "why": {"type": "string"}})
FACTCHECK_SCHEMA = _object({"claims": {"type": "array", "items": _CLAIM}, "mismatch": _STRINGS})


def reader_schema(langs: list[str]) -> dict:
    """Читатели поста (не видели источника): на каждом языке — пересказ другу и где споткнулся."""
    return _object({lang: _object({"retell": {"type": "string"}, "stumbles": {"type": "string"}}) for lang in langs})

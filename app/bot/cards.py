"""Карточка истории для модерации: одно сообщение на историю. Без базы и без сети.

Сверху пост ровно как в канале, под чертой — сведения о нём (тема · тип · звук, оценки критика, «почему» от главреда,
репортёр, первоисточник), под сообщением кнопки. Фото-карточка: подпись ≤ 1024 знаков; не влезает — сведения
сокращаются по приоритету, текст поста не режется никогда. Дальше действия владельца дописывают в то же сообщение
строку внизу («Одобрено: выйдет …», «Отклонено: …»). callback_data всех кнопок несёт язык, который показан сейчас, —
по нему сообщение собирается заново без состояния в базе.
"""
import html
import json
import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import NamedTuple
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.config import LANGS
from app.textutil import strip_html, visible_len

CAPTION_MAX = 1024     # подпись к фото
MSG_MAX = 4096         # текстовое сообщение
DIVIDER = "─────────"
LANG_LABEL = {"uk": "UA"}   # флаг страны, а не код языка: так привычнее владельцу


def label(lang: str) -> str:
    return LANG_LABEL.get(lang, lang.upper())


WHY_MAX = 150        # «почему» — одна строка
WHY_SHORT = 70       # она же, когда места мало
RETELL_MAX = 300     # пересказ читателя в карточке
CLAIM_MAX = 80       # неподтверждённое утверждение в строке «не прошло»


def _one_line(text: str, limit: int = WHY_MAX) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0].rstrip(",;:—") + "…"


def sound(story: Mapping) -> str:
    """Как пойдёт пост: по min_loud_score активных каналов Telegram из снимка паспорта или по выбору владельца;
    срочное — с пометкой «срочно» впереди (звук у него решает главред)."""
    return ("срочно, " if story["urgent"] else "") + _sound(story)


def _sound(story: Mapping) -> str:
    if story.get("loud_override") is not None:   # выбор владельца кнопкой на карточке
        return "со звуком" if story["loud_override"] else "тихо"
    chans = [c for c in json.loads(story["passport"])["channels"] if c["active"] and c["platform"] == "telegram"]
    loud = [label(c["lang"]) for c in chans if (story["score"] or 0) >= c["min_loud_score"]]
    if len(loud) == len(chans):
        return "со звуком"
    return f"со звуком в {', '.join(loud)}, в остальных тихо" if loud else "тихо"


def report_line(story: Mapping) -> str | None:
    """Что нашёл репортёр (ответ и сколько цитат подтвердил код) или «не нашёл» — одной строкой; вопроса главреда
    нет — репортёра не было, None."""
    raw = story.get("dossier")
    d = json.loads(raw) if isinstance(raw, str) else raw or {}
    if not d.get("question"):
        return None
    if d.get("kept"):
        return (f"Репортёр: {html.escape(_one_line(str(d.get('answer') or ''), 120))} (цитат подтверждено "
                f"{len(d['kept'])} из {len(d.get('items') or [])})")
    if "error" in d:
        return "Репортёр: не сработал, пост — по первоисточнику"
    if "kept" not in d:
        return "Репортёр: не запускался"
    dropped = len(d.get("dropped") or [])
    return "Репортёр: интересного не нашёл" + (f" (не подтвердились цитаты: {dropped})" if dropped else "")


def is_loud(story: Mapping) -> bool:
    """Выйдет ли история со звуком хотя бы в одном канале — состояние переключателя на карточке."""
    return _sound(story) != "тихо"


# Что сказала автопроверка — по-человечески: служебные тексты проверок (названия форм, пороги) владельцу ни к чему.
_FAILED = [
    (r"форма «", "похожа по построению на недавний пост"),
    (r"критик не ответил", "критик не ответил, пост не проверен"),
    (r"фактчекер не ответил", "фактчекер не ответил, факты не проверены"),
    (r"читатели не ответили", "читатели не ответили"),
    (r"версии расходятся", "версии на языках расходятся"),
    (r"автор отказался", "на правке автор отказался от поста"),
    (r"правк[ау].*(не удалась|не удалось)|уже падало", "правка не удалась, текст прежний"),
    (r"карточка \w+: числа", "на картинке цифры, которых нет в тексте"),
    (r"факт «|адреса «|цитаты «", "факт не подтверждён источником"),
    (r"нет ссылки", "нет ссылки на первоисточник"),
    (r"нет подписи", "нет подписи канала"),
    (r"язык:", "язык текста не тот"),
    (r"длина|короткий пост|длиннее цели", "длина поста вне нормы"),
    (r"HTML|неэкранированный|сущность", "ошибка разметки"),
    (r"стоп-лист", "в тексте запретная фраза"),
    (r"стена|плотный абзац|длинное предложение|цифр в", "текст тяжело читать"),
    (r"заголовок", "заголовок не по правилам канала"),
]


def failed_human(items: Sequence[str]) -> str:
    """Провалы проверок одной строкой на понятном языке, без повторов; незнакомое — общим словом."""
    out: list[str] = []
    for item in items:
        claim = re.match(r"факт «(.+?)»", str(item))   # утверждение без опоры у фактчекера — само утверждение
        text = (f"не подтверждено: «{_one_line(claim.group(1), CLAIM_MAX)}»" if claim else
                next((t for rx, t in _FAILED if re.search(rx, str(item))), "автопроверка нашла замечание"))
        if text not in out:
            out.append(text)
    return "; ".join(out)


class Line(NamedTuple):
    text: str                # HTML
    rank: int                # чем больше, тем раньше строка уходит, когда не хватает места
    short: str | None = None  # покороче вместо удаления


def info_lines(story: Mapping, lang: str | None = None) -> list[Line]:
    """Сведения о посте на языке lang, по строке, в порядке показа. Ключи story: topic_name, post_type, urgent,
    score, passport, why, fact_card, dossier, primary_url; late (опоздали) и source_day (дата первоисточника) — если
    известны."""
    raw = story.get("fact_card")
    fact = json.loads(raw) if isinstance(raw, str) else raw or {}
    meta = (f"{html.escape(str(story['topic_name']))} · {html.escape(str(story['post_type']))} · {sound(story)}"
            + (" · опоздали" if story.get("late") else ""))
    lines = [Line(meta, 0)]
    if fact.get("failed"):
        lines.append(Line("⚠️ " + html.escape(failed_human(fact["failed"])), 1))
    # как пост понял читатель, который не видел источника (проверка)
    reader = (fact.get("readers") or {}).get(lang) if lang else None
    if isinstance(reader, dict) and (retell := str(reader.get("retell") or "").strip()):
        lines.append(Line(f"Читатель понял: {html.escape(_one_line(retell, RETELL_MAX))}", 2,
                          f"Читатель понял: {html.escape(_one_line(retell, WHY_MAX))}"))
    if why := story.get("why"):
        lines.append(Line(f"Почему: {html.escape(_one_line(str(why)))}", 4,
                          f"Почему: {html.escape(_one_line(str(why), WHY_SHORT))}"))
    if report := report_line(story):
        lines.append(Line(report, 5))
    if url := story.get("primary_url"):
        host = (urlsplit(url).hostname or url).removeprefix("www.")
        day = story.get("source_day")
        lines.append(Line(f'Первоисточник: <a href="{html.escape(url, quote=True)}">{html.escape(host)}</a>'
                          + (f" · {day:%d.%m.%Y}" if isinstance(day, date) else ""), 3))
    return lines


def compose(post: str, lines: Sequence[Line] = (), footer: str | Sequence[str] = "",
            limit: int = CAPTION_MAX) -> str | None:
    """Пост, под чертой сведения, внизу `footer`, не длиннее `limit` видимых знаков. Не помещается — сведения
    сокращаются: сначала уходят строки с большим rank (покороче, если есть короткий вариант), потом строка
    footer заменяется следующей из списка. Пост не режется: даже с самым коротким footer не влез — None."""
    footers = [footer] if isinstance(footer, str) else list(footer)
    steps: list[tuple[str, int]] = []
    for i in sorted(range(len(lines)), key=lambda i: -lines[i].rank):
        if lines[i].short:
            steps.append(("short", i))
        steps.append(("drop", i))
    for foot in footers or [""]:
        texts: dict[int, str] = {i: l.text for i, l in enumerate(lines)}
        for step in [None, *steps]:
            if step is not None:
                kind, i = step
                if kind == "short":
                    texts[i] = lines[i].short
                else:
                    texts.pop(i, None)
            body = post + (f"\n\n{DIVIDER}\n" + "\n".join(texts[i] for i in sorted(texts)) if texts else "")
            body += f"\n\n{foot}" if foot else ""
            if visible_len(body) <= limit:
                return body
    return None


def _order(drafts: list[Mapping], owner_langs: tuple[str, ...]) -> list[str]:
    langs = {d["lang"] for d in drafts}
    return [x for x in owner_langs[:1] if x in langs] + [x for x in LANGS if x in langs and x not in owner_langs[:1]]


def card_langs(drafts: list[Mapping], owner_langs: tuple[str, ...]) -> list[str]:
    """Языки с текстом поста (не отброшенные) — в порядке карточки: язык владельца первым."""
    live = [d for d in drafts if d["status"] not in ("dropped", "rejected") and d["telegram_html"]]
    return _order(live, owner_langs)


def preview_lang(drafts: list[Mapping], owner_langs: tuple[str, ...]) -> str | None:
    """Язык поста, который карточка показывает первым — как он выйдет в канал."""
    return next(iter(card_langs(drafts, owner_langs)), None)


def headline(post_html: str, limit: int = 60) -> str:
    """Первая непустая строка поста без разметки — заголовок для /list."""
    first = next((x.strip() for x in html.unescape(strip_html(post_html)).splitlines() if x.strip()), "")
    return _one_line(first, limit)


# ----------------------------------------------------------------------------- кнопки

def card_keyboard(story_id: int, shown: str, langs: Sequence[str], loud: bool | None = None) -> InlineKeyboardMarkup:
    """Ряд 1: Публиковать / Исправить / Отказаться; ряд 2: языки (показанный — с точкой); ряд 3: переключатель звука
    (loud None — без переключателя)."""
    rows = [[InlineKeyboardButton(text="✅ Публиковать", callback_data=f"ap:{story_id}:{shown}"),
             InlineKeyboardButton(text="✏️ Исправить", callback_data=f"ed:{story_id}:{shown}"),
             InlineKeyboardButton(text="❌ Отказаться", callback_data=f"rj:{story_id}:{shown}")]]
    if len(langs) > 1:
        rows.append([InlineKeyboardButton(text=("• " if x == shown else "") + label(x),
                                          callback_data=f"lg:{story_id}:{x}") for x in langs])
    if loud is not None:
        rows.append([InlineKeyboardButton(text="🔔 Со звуком" if loud else "🔕 Тихо",
                                          callback_data=f"sd:{story_id}:{shown}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


REASONS = {"boring": "скучно", "facts": "ошибка факта", "offtopic": "не наша тема", "stale": "уже было"}
REASON_BUTTON = {"boring": "Скучно", "facts": "Ошибка факта", "offtopic": "Не наша тема", "stale": "Уже было"}


def reasons_keyboard(story_id: int, shown: str) -> InlineKeyboardMarkup:
    """Причины отказа вместо кнопок карточки; «Назад» возвращает карточку."""
    btn = [InlineKeyboardButton(text=REASON_BUTTON[code], callback_data=f"rr:{story_id}:{code}:{shown}")
           for code in REASONS]
    return InlineKeyboardMarkup(inline_keyboard=[
        btn[:2], btn[2:],
        [InlineKeyboardButton(text="✍️ Своими словами", callback_data=f"rc:{story_id}:{shown}")],
        [InlineKeyboardButton(text="← Назад", callback_data=f"lg:{story_id}:{shown}")]])


def back_keyboard(story_id: int, shown: str, text: str = "Отмена") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=text, callback_data=f"lg:{story_id}:{shown}")]])


# ----------------------------------------------------------------------------- строки внизу

SOON = timedelta(minutes=15)   # публикация не позже — «сразу»


def approved_footers(slots: Sequence[tuple[str, datetime, bool]], tz: str, now: datetime) -> list[str]:
    """«✅ Одобрено · выйдет (время владельца): RU сегодня 18:00, UA завтра 09:00, EN сразу, тихо» и запасной
    «✅ Одобрено». Все времена — по часовому поясу владельца; тихие помечены."""
    zone = ZoneInfo(tz)
    today = now.astimezone(zone).date()
    parts = []
    for lang, at, loud in slots:
        local = at.astimezone(zone)
        if at - now <= SOON:
            when = "сразу"
        else:
            day = {0: "сегодня", 1: "завтра"}.get((local.date() - today).days, f"{local:%d.%m}")
            when = f"{day} {local:%H:%M}"
        parts.append(f"{label(lang)} {when}" + ("" if loud else ", тихо"))
    return ([f"✅ Одобрено · выйдет (по вашему времени): {'; '.join(parts)}"] if parts else []) + ["✅ Одобрено"]


def rejected_footers(reason: str) -> list[str]:
    return [f"❌ Отклонено: {html.escape(_one_line(reason, 200))}", "❌ Отклонено"]


EDIT_ASK = "✏️ Напишите, что поменять, следующим сообщением: оно уйдёт редактору комментарием, новая карточка заменит эту."
EDIT_SENT = "✏️ Правка принята: переписываю, новая карточка заменит эту."
REJECT_ASK = "❌ Напишите причину отказа следующим сообщением."
REPLACED = "заменено"
